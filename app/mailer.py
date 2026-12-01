"""Cold mailing per user: CSV of HR contacts -> personalized drafts -> user reviews ->
paced sending from THEIR Gmail with 2 follow-ups, auto-stop on reply or bounce.

Deliverability rules baked in (break these and Gmail sends you to spam or suspends you):
- Daily cap (default 40, hard max 60) with warm-up: 15 on day 1, +5/day up to the cap
- Weekdays inside the user's send window, in their timezone; 1–3 min random gap between sends
- Plain text, one attachment, an easy opt-out line, follow-ups threaded as replies
"""
import csv
import imaplib
import io
import json
import random
import re
import smtplib
import threading
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from . import auth, db, profiles, tailor
from .config import MAIL_DAILY_CAP

FOLLOWUP_DAYS = [3, 4]          # follow-up 1 at +3d, follow-up 2 at +4d after that (= day 7)
EMAIL_RX = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")


def utcnow():
    return datetime.now(timezone.utc)


def _ts(t=None) -> str:
    """UTC timestamp string used in the sends table (sorts correctly as text on both DBs)."""
    return (t or utcnow()).strftime("%Y-%m-%d %H:%M:%S")


def _user(uid: int) -> dict:
    u = db.one("SELECT id, email, profile_yaml, settings_json, campaign FROM users WHERE id=?", (uid,))
    u["settings"] = json.loads(u.pop("settings_json") or "{}")
    return u


def creds(user: dict) -> tuple[str, str]:
    s = profiles.get_settings(user)
    return s.get("gmail_address", ""), auth.decrypt(s.get("gmail_app_password_enc", ""))


# ---------- import ----------

def import_csv(user_id: int, raw: bytes) -> dict:
    text = raw.decode("utf-8-sig", errors="ignore")
    reader = csv.DictReader(io.StringIO(text))
    added, skipped = 0, []
    existing = db.one("SELECT COUNT(*) n FROM contacts WHERE user_id=?", (user_id,))["n"]
    for row in reader:
        if existing + added >= 2000:
            skipped.append("limit of 2000 contacts reached")
            break
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        email = (row.get("email") or row.get("e-mail") or row.get("mail") or "").lower()
        if not EMAIL_RX.match(email):
            skipped.append(email or str(row)[:40])
            continue
        company = row.get("company") or row.get("organization") or email.split("@")[1].split(".")[0].title()
        if db.one("SELECT id FROM contacts WHERE user_id=? AND email=?", (user_id, email)):
            skipped.append(f"{email} (duplicate)")
            continue
        db.execute("INSERT INTO contacts (user_id, email, name, company, role) VALUES (?,?,?,?,?)",
                   (user_id, email, row.get("name") or row.get("first name") or "", company,
                    row.get("role") or row.get("position") or ""))
        added += 1
    return {"added": added, "skipped": skipped}


# ---------- drafting ----------

def _first(name):
    return (name or "").split()[0].title() if name else ""


def _an(w):
    return ("an " if w[:1].lower() in "aeiou" else "a ") + w


def _fallback(p, c):
    hi = f"Hi {_first(c['name'])}," if c["name"] else "Hi,"
    head = (p.get("headlines") or ["professional"])[0]
    role = c["role"] or head
    city = (p.get("contact", {}).get("location") or "").split(",")[0].strip()
    facts = [f for f in p.get("summary_facts", []) if f][:3]
    snap = "\n".join(f"- {f}" for f in facts)
    sign = "\n".join(x for x in [p["name"], p["contact"].get("phone", ""), p["contact"].get("portfolio", "") or
                                 p["contact"].get("linkedin", "")] if x)
    subj = f"{role}: {p['name']}" + (f" ({city})" if city else "")
    body = f"""{hi}

I'm {p['name']}, {_an(head)}{' based in ' + city if city else ''}. I'm reaching out to ask whether {c['company']} is hiring for {_an(role)} role.
{(chr(10) + 'Quick snapshot:' + chr(10) + snap + chr(10)) if snap else ''}
My resume is attached. If there's a fit, I'd love a 15-minute call. If not, a pointer to the right person would mean a lot.

Thanks,
{sign}

(Not relevant? Reply "no" and I won't follow up.)"""
    return subj, body


def draft(user: dict, contact_id: int):
    c = db.one("SELECT * FROM contacts WHERE id=? AND user_id=?", (contact_id, user["id"]))
    p = profiles.require_profile(user)
    subj, body = _fallback(p, c)
    if tailor._claude():
        import yaml
        data = tailor._ask_json(f"""Write a cold email from a job seeker to an HR/recruiter. Rules:
- Use ONLY facts from the PROFILE. No invented numbers, skills or claims.
- 90–130 words, plain text, warm and direct, no fluff, no "I hope this email finds you well".
- Ask whether {c['company']} is hiring for {c['role'] or 'a role matching the profile'} and for a 15-minute call.
- Mention the resume is attached. End with the sender's name and contact link, then this exact line:
(Not relevant? Reply "no" and I won't follow up.)
- Subject under 9 words, specific, no clickbait.
Recipient name: {c['name'] or '(unknown — use "Hi,")'}  Company: {c['company']}
PROFILE:
{yaml.safe_dump({k: p.get(k) for k in ('name', 'headlines', 'summary_facts', 'experience', 'projects', 'contact')}, sort_keys=False)}
Return JSON: {{"subject": "...", "body": "..."}}""", 900)
        if isinstance(data, dict) and data.get("subject") and data.get("body"):
            subj, body = data["subject"].strip(), data["body"].strip()
    db.execute("UPDATE contacts SET subject=?, body=? WHERE id=?", (subj, body, contact_id))


def resume_for(user: dict, role: str) -> str:
    """Tailored one-page PDF per distinct role (role title as a mini-JD). Returns a file id.
    Reuses one already built for the same role in this campaign (stored on the contact rows)."""
    from . import pipeline
    p = profiles.require_profile(user)
    prev = db.one("""SELECT resume_pdf FROM contacts WHERE user_id=? AND LOWER(COALESCE(role,''))=? AND resume_pdf IS NOT NULL
                     ORDER BY id DESC LIMIT 1""", (user["id"], (role or "").lower()))
    if prev and db.get_file(user["id"], prev["resume_pdf"]):
        return prev["resume_pdf"]
    head = (p.get("headlines") or [""])[0]
    return pipeline.build(p, user["id"], role or head, role or head, "outreach")["pdf"]


# ---------- sending ----------

def _followup_body(step, c, p):
    hi = f"Hi {_first(c['name'])}," if c["name"] else "Hi,"
    if step == 1:
        return f"{hi}\n\nBumping this up in case it got buried. I'd be glad to share more about my work if {c['company']} has anything open.\n\nThanks,\n{p['name']}"
    return f"{hi}\n\nLast note from me. If there's a better person to talk to about roles at {c['company']}, I'd really appreciate a pointer.\n\nThanks again,\n{p['name']}"


def send_one(user: dict, c: dict) -> None:
    addr, pw = creds(user)
    p = profiles.require_profile(user)
    step = c["step"]
    msg = EmailMessage()
    msg["From"] = f"{p['name']} <{addr}>"
    msg["To"] = c["email"]
    domain = addr.split("@")[-1] or "gmail.com"
    if step == 0:
        msg["Subject"] = c["subject"]
        msg.set_content(c["body"])
        fid = c["resume_pdf"] or resume_for(user, c["role"])
        if not c["resume_pdf"]:
            db.execute("UPDATE contacts SET resume_pdf=? WHERE id=?", (fid, c["id"]))
        f = db.get_file(user["id"], fid)
        msg.add_attachment(f["data"], maintype="application", subtype="pdf", filename=f["name"])
    else:
        msg["Subject"] = "Re: " + c["subject"]
        msg["In-Reply-To"] = msg["References"] = c["message_id"]
        msg.set_content(_followup_body(step, c, p))
    mid = make_msgid(domain=domain)
    msg["Message-ID"] = mid
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
        s.login(addr, pw)
        s.send_message(msg)
    nxt = None if step >= 2 else (utcnow() + timedelta(days=FOLLOWUP_DAYS[step])).isoformat()
    db.execute("""UPDATE contacts SET step=?, status=?, last_sent_at=?, next_send_at=?,
                  message_id=COALESCE(message_id, ?) WHERE id=?""",
               (step + 1, "done" if step >= 2 else "sent", utcnow().isoformat(), nxt, mid if step == 0 else None, c["id"]))
    db.execute("INSERT INTO sends (user_id, contact_id, step, subject, ok, sent_at) VALUES (?,?,?,?,1,?)",
               (user["id"], c["id"], step, msg["Subject"], _ts()))


def sent_today(user: dict) -> int:
    tz = ZoneInfo(profiles.get_settings(user)["timezone"])
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return db.one("SELECT COUNT(*) n FROM sends WHERE user_id=? AND ok=1 AND sent_at >= ?",
                  (user["id"], _ts(start)))["n"]


def today_cap(user: dict) -> int:
    cap = min(int(profiles.get_settings(user).get("mail_daily_cap") or MAIL_DAILY_CAP), 60)
    first = db.one("SELECT MIN(sent_at) t FROM sends WHERE user_id=? AND ok=1", (user["id"],))["t"]
    days = 0 if not first else (utcnow().replace(tzinfo=None) - datetime.strptime(first[:19], "%Y-%m-%d %H:%M:%S")).days
    return min(cap, 15 + 5 * days)


def in_window(user: dict, t=None) -> bool:
    s = profiles.get_settings(user)
    t = t or datetime.now(ZoneInfo(s["timezone"]))
    hm = f"{t.hour:02d}:{t.minute:02d}"
    return t.weekday() < 5 and s["send_start"] <= hm < s["send_end"]


# ---------- reply / bounce detection ----------

def check_inbox(user: dict) -> dict:
    addr, pw = creds(user)
    active = db.rows("SELECT id, email FROM contacts WHERE user_id=? AND status IN ('queued','sent')", (user["id"],))
    if not active or not pw:
        return {"replied": 0, "bounced": 0}
    replied = bounced = 0
    since = (utcnow() - timedelta(days=30)).strftime("%d-%b-%Y")
    with imaplib.IMAP4_SSL("imap.gmail.com") as im:
        im.login(addr, pw)
        im.select("INBOX", readonly=True)
        for c in active:
            typ, data = im.search(None, f'(FROM "{c["email"]}" SINCE {since})')
            if typ == "OK" and data and data[0].split():
                db.execute("UPDATE contacts SET status='replied', next_send_at=NULL WHERE id=?", (c["id"],))
                replied += 1
                continue
            typ, data = im.search(None, f'(FROM "mailer-daemon" BODY "{c["email"]}" SINCE {since})')
            if typ == "OK" and data and data[0].split():
                db.execute("UPDATE contacts SET status='bounced', next_send_at=NULL WHERE id=?", (c["id"],))
                bounced += 1
    return {"replied": replied, "bounced": bounced}


def verify_gmail(addr: str, pw: str):
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20) as s:
            s.login(addr, pw.replace(" ", ""))
    except smtplib.SMTPAuthenticationError:
        raise HTTPException(400, "Gmail rejected that. Use an App Password (Google Account > Security > 2-Step Verification > App passwords), not your normal password.")
    except Exception as e:
        raise HTTPException(400, f"Couldn't reach Gmail: {str(e)[:120]}")


# ---------- scheduled run ----------
# Locally a thread calls run_due() every minute. On Vercel a cron hits /api/cron/mail (every 5 min).

def tick(user: dict) -> str:
    addr, pw = creds(user)
    if not (addr and pw):
        return "Gmail not connected"
    last = db.one("SELECT last_inbox_at FROM users WHERE id=?", (user["id"],))["last_inbox_at"] or 0
    if time.time() - last > 900:   # inbox scan at most every 15 min
        try:
            check_inbox(user)
            db.execute("UPDATE users SET last_inbox_at=? WHERE id=?", (time.time(), user["id"]))
        except Exception as e:
            return f"inbox check failed: {str(e)[:80]}"
    if not in_window(user):
        return "outside send window"
    if sent_today(user) >= today_cap(user):
        return "daily cap reached"
    c = db.one("""SELECT * FROM contacts WHERE user_id=? AND status IN ('queued','sent') AND next_send_at <= ?
                  ORDER BY step DESC, next_send_at LIMIT 1""", (user["id"], utcnow().isoformat()))
    if not c:
        return "nothing due"
    try:
        send_one(user, c)
        return f"sent step {c['step']} to {c['email']}"
    except Exception as e:
        db.execute("INSERT INTO sends (user_id, contact_id, step, subject, ok, error, sent_at) VALUES (?,?,?,?,0,?,?)",
                   (user["id"], c["id"], c["step"], c["subject"], str(e)[:300], _ts()))
        if "auth" in str(e).lower() or "535" in str(e):
            db.execute("UPDATE users SET campaign='off' WHERE id=?", (user["id"],))
            return "Gmail login failed, campaign paused"
        return f"send failed: {str(e)[:80]}"


def run_due(budget_s: float = 240) -> dict:
    """One pass over every user with an active campaign: at most one email each (keeps sends spread out)."""
    t0, out = time.time(), {}
    users = db.rows("SELECT id FROM users WHERE campaign='on'")
    random.shuffle(users)
    for r in users:
        if time.time() - t0 > budget_s:
            out["_note"] = "time budget hit; remaining users run next pass"
            break
        try:
            status = tick(_user(r["id"]))
        except Exception as e:
            status = f"error: {str(e)[:80]}"
        db.execute("UPDATE users SET mail_status=? WHERE id=?", (f"{utcnow():%d %b %H:%M} UTC · {status}", r["id"]))
        out[r["id"]] = status
    return out


_stop = threading.Event()


def _local_worker():
    while not _stop.is_set():
        try:
            res = run_due()
            pause = random.randint(60, 180) if any(str(v).startswith("sent") for v in res.values()) else 60
        except Exception as e:
            print("mail worker:", e)
            pause = 60
        _stop.wait(pause)


def start_worker():
    threading.Thread(target=_local_worker, daemon=True).start()

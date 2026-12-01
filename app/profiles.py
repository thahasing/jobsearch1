"""Per-user master profile + settings: import from resume, validate, defaults."""
import io
import json
import re

import yaml
from fastapi import HTTPException

from . import auth, db, tailor
from .config import DATA, MAX_SEARCH_QUERIES_PER_USER, load_default_boards

TEMPLATE = (DATA / "profile_template.yaml").read_text()


# ---------- profile ----------

def get_profile(user: dict) -> dict | None:
    return yaml.safe_load(user["profile_yaml"]) if user.get("profile_yaml") else None


def require_profile(user: dict) -> dict:
    p = get_profile(user)
    if not p:
        raise HTTPException(400, "Set up your profile first (Profile tab → upload your resume)")
    blocking = [w for w in validate(p) if "placeholder" in w or "name is missing" in w]
    if blocking:
        raise HTTPException(400, "Fix your profile first: " + "; ".join(blocking))
    return p


def normalize(p: dict) -> dict:
    """Fill ids/defaults so a hand-edited or imported profile always works."""
    if not isinstance(p, dict):
        raise HTTPException(400, "Profile must be a YAML mapping")
    p.setdefault("contact", {})
    p.setdefault("headlines", [])
    p.setdefault("summary_facts", [])
    p.setdefault("experience", [])
    p.setdefault("projects", [])
    p.setdefault("education", [])
    p.setdefault("certifications", [])
    p.setdefault("skills", {})
    p.setdefault("languages_spoken", [])
    for i, e in enumerate(p["experience"] or []):
        e.setdefault("id", f"job{i + 1}")
        for k in ("company", "title", "location", "start", "end"):
            e[k] = str(e.get(k) or "")
        e["bullets"] = [b if isinstance(b, dict) else {"text": str(b)} for b in (e.get("bullets") or [])]
        for j, b in enumerate(e["bullets"]):
            b.setdefault("id", f"{e['id']}b{j + 1}")
            b["text"] = str(b.get("text") or "")
    for i, pr in enumerate(p["projects"] or []):
        pr.setdefault("id", f"p{i + 1}")
        pr.setdefault("tech", [])
        pr["text"] = str(pr.get("text") or "")
        pr["name"] = str(pr.get("name") or f"Project {i + 1}")
    for ed in p["education"] or []:
        ed["year"] = str(ed.get("year") or "")
        ed.setdefault("school", ""); ed.setdefault("degree", "")
    if isinstance(p["skills"], list):
        p["skills"] = {"Skills": p["skills"]}
    p["skills"] = {str(k): [str(s) for s in (v or [])] for k, v in p["skills"].items()}
    if not p["headlines"] and p["experience"]:
        p["headlines"] = [p["experience"][0]["title"]]
    name = str(p.get("name") or "").strip()
    d = p.setdefault("application_defaults", {})
    if name:
        d.setdefault("first_name", name.split()[0])
        d.setdefault("last_name", name.split()[-1] if len(name.split()) > 1 else "")
    return p


def validate(p: dict) -> list[str]:
    problems = []
    if not str(p.get("name") or "").strip() or p.get("name") == "Your Name":
        problems.append("name is missing")
    if not re.match(r"[^@\s]+@[^@\s]+\.\w+", str(p.get("contact", {}).get("email", ""))) or "example.com" in str(p["contact"].get("email")):
        problems.append("contact.email is missing")
    if not p.get("experience") and not p.get("projects"):
        problems.append("add at least one experience or project")
    if not any(p.get("skills", {}).values()):
        problems.append("skills are empty, and the scorer can only credit listed skills")
    if not p.get("headlines"):
        problems.append("add at least one headline (a job title you can claim)")
    placeholders = ("Company Name", "Your Title", "Your strongest achievement", "Project Name", "University Name",
                    "Built dashboards used by the sales team weekly", "+91 90000 00000", "linkedin.com/in/yourname")
    if any(ph in yaml.safe_dump(p) for ph in placeholders):
        problems.append("template placeholder text is still in the profile, so replace or delete it")
    return problems


def save_profile(user_id: int, text: str) -> dict:
    try:
        p = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise HTTPException(400, f"YAML error: {str(e)[:200]}")
    p = normalize(p)
    out = yaml.safe_dump(p, sort_keys=False, allow_unicode=True, width=120)
    db.execute("UPDATE users SET profile_yaml=? WHERE id=?", (out, user_id))
    # profile changed -> old scores are stale
    db.execute("UPDATE user_jobs SET max_score=NULL WHERE user_id=?", (user_id,))
    _default_settings_from_profile(user_id, p)
    return {"ok": True, "warnings": validate(p), "yaml": out}


def extract_text(filename: str, raw: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        from pypdf import PdfReader
        return "\n".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(raw)).pages)
    if name.endswith(".docx"):
        from docx import Document
        d = Document(io.BytesIO(raw))
        return "\n".join(par.text for par in d.paragraphs)
    if name.endswith((".txt", ".md")):
        return raw.decode("utf-8", errors="ignore")
    raise HTTPException(400, "Upload a PDF, DOCX or TXT resume")


IMPORT_PROMPT = """Convert this resume into the YAML schema below. RULES:
- Copy facts EXACTLY from the resume. Never invent skills, numbers, dates, employers or claims.
- One bullet per achievement, keep the original wording (light cleanup only). Most impressive bullet first in each role.
- headlines: 2-4 job titles this person can honestly claim based on the resume.
- summary_facts: 2-4 short true statements drawn from the resume.
- skills: group every skill/tool/technology mentioned anywhere in the resume into sensible categories.
- Missing fields: leave as empty string or empty list.
Return ONLY the YAML, no code fences.

SCHEMA EXAMPLE:
{template}

RESUME TEXT:
{text}"""


def _heuristic(text: str) -> str:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    email = re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", text)
    phone = re.search(r"\+?\d[\d\s-]{8,}\d", text)
    linked = re.search(r"linkedin\.com/in/[\w-]+", text, re.I)
    # empty skeleton (never template placeholders: those would leak into real resumes)
    p = {"name": lines[0] if lines else "", "contact": {"location": ""}, "headlines": [], "summary_facts": [],
         "experience": [], "projects": [], "education": [], "certifications": [], "skills": {}, "languages_spoken": ["English"]}
    p["contact"].update({"email": email.group(0) if email else "", "phone": phone.group(0) if phone else "",
                         "linkedin": linked.group(0) if linked else ""})
    from . import scorer
    found = sorted(scorer.find_terms(text))
    if found:
        p["skills"] = {"Skills": found}
    out = yaml.safe_dump(p, sort_keys=False, allow_unicode=True, width=120)
    return out + "\n# ---- Your resume text (no AI key on this server, so fill the sections above from this) ----\n" + \
        "\n".join("# " + l for l in lines[:120])


def import_resume(user_id: int, filename: str, raw: bytes) -> dict:
    text = extract_text(filename, raw)
    if len(text.strip()) < 50:
        raise HTTPException(400, "Couldn't read text from that file (scanned image?). Try a DOCX or a text-based PDF.")
    out = None
    if tailor._claude():
        c = tailor._claude()
        from .config import CLAUDE_MODEL
        msg = c.messages.create(model=CLAUDE_MODEL, max_tokens=6000, messages=[
            {"role": "user", "content": IMPORT_PROMPT.format(template=TEMPLATE, text=text[:20000])}])
        out = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        out = re.sub(r"^```(?:yaml)?\s*|\s*```$", "", out)
        try:
            normalize(yaml.safe_load(out))
        except Exception:
            out = None
    if not out:
        out = _heuristic(text)
        db.execute("UPDATE users SET profile_yaml=? WHERE id=?", (out, user_id))
        return {"yaml": out, "ai": False, "warnings": ["Imported basics only. Fill in experience and skills from your resume text at the bottom."]}
    res = save_profile(user_id, out)
    return {"yaml": res["yaml"], "ai": True, "warnings": res["warnings"]}


# ---------- settings ----------

DEFAULT_SETTINGS = {
    "title_keywords": [],
    "exclude_title_keywords": ["senior", "sr.", "staff", "principal", "director", "head", "vp"],
    "location_keywords": [],
    "search_queries": [],
    "boards": {"greenhouse": [], "lever": [], "ashby": []},
    "timezone": "Asia/Kolkata",
    "send_start": "09:30", "send_end": "18:00",
    "mail_daily_cap": 40,
    "gmail_address": "", "gmail_app_password_enc": "",
}


def get_settings(user: dict) -> dict:
    s = {**DEFAULT_SETTINGS, **(user.get("settings") or {})}
    s["boards"] = {**DEFAULT_SETTINGS["boards"], **(s.get("boards") or {})}
    return s


def public_settings(user: dict) -> dict:
    s = get_settings(user)
    s["gmail_connected"] = bool(s.get("gmail_address") and s.get("gmail_app_password_enc"))
    s.pop("gmail_app_password_enc", None)
    s["default_boards"] = {k: v for k, v in load_default_boards().items() if k in ("greenhouse", "lever", "ashby")}
    return s


def save_settings(user: dict, new: dict) -> dict:
    s = get_settings(user)
    clean_list = lambda v: [str(x).strip() for x in (v or []) if str(x).strip()][:50]
    for k in ("title_keywords", "exclude_title_keywords", "location_keywords"):
        if k in new:
            s[k] = [x.lower() for x in clean_list(new[k])]
    if "search_queries" in new:
        s["search_queries"] = clean_list(new["search_queries"])[:MAX_SEARCH_QUERIES_PER_USER]
    if "boards" in new:
        s["boards"] = {k: [x.lower() for x in clean_list((new["boards"] or {}).get(k))] for k in ("greenhouse", "lever", "ashby")}
    for k in ("timezone", "send_start", "send_end"):
        if new.get(k):
            s[k] = str(new[k])
    if "mail_daily_cap" in new:
        s["mail_daily_cap"] = max(1, min(int(new["mail_daily_cap"] or 40), 60))   # hard ceiling protects their Gmail
    if "gmail_address" in new:
        s["gmail_address"] = str(new["gmail_address"]).strip()
    if new.get("gmail_app_password"):
        s["gmail_app_password_enc"] = auth.encrypt(str(new["gmail_app_password"]).replace(" ", ""))
    from zoneinfo import ZoneInfo
    try:
        ZoneInfo(s["timezone"])
    except Exception:
        raise HTTPException(400, "Unknown timezone, use e.g. Asia/Kolkata")
    db.execute("UPDATE users SET settings_json=? WHERE id=?", (json.dumps(s), user["id"]))
    user["settings"] = s
    return public_settings(user)


def _default_settings_from_profile(user_id: int, p: dict):
    """First import: seed filters from the profile so discovery works with zero setup."""
    u = db.one("SELECT settings_json FROM users WHERE id=?", (user_id,))
    s = json.loads(u["settings_json"] or "{}")
    if s.get("title_keywords"):
        return
    heads = set()
    for h in p.get("headlines", []):
        w = h.lower().split()
        heads.add(" ".join(w))
        if len(w) > 2:
            heads.add(" ".join(w[-2:]))   # "ai data engineer" also matches "data engineer"
    heads = sorted(heads)
    city = (p.get("contact", {}).get("location") or "").split(",")[0].strip()
    locs = [x.lower() for x in [city, "remote"] if x]
    if city.lower() in ("bengaluru", "bangalore"):
        locs += ["bengaluru", "bangalore", "india"]
    s.update({"title_keywords": heads, "location_keywords": sorted(set(locs)),
              "search_queries": [f"{h} {city}".strip() for h in p.get("headlines", [])[:MAX_SEARCH_QUERIES_PER_USER]]})
    db.execute("UPDATE users SET settings_json=? WHERE id=?", (json.dumps({**DEFAULT_SETTINGS, **s}), user_id))

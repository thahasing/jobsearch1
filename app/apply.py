"""Apply assistant: opens the job in a real browser, fills the standard fields and uploads the
tailored resume, then STOPS. You answer custom questions and click Submit yourself.
(Wrong auto-answers to knockout questions are permanent, so submit stays human.)

Only works when the app runs on your own computer (HOSTED=0). Run: python -m app.apply <user_id> <job_id>
"""
import sys
from pathlib import Path

from . import ats, db
from .config import STATE

APPLY_SUFFIX = {"lever": "/apply", "ashby": "/application"}

FIELD_JS = """
() => [...document.querySelectorAll('input, textarea')].filter(el => {
  const t = (el.type || '').toLowerCase();
  return !['hidden','submit','button','checkbox','radio'].includes(t) && el.offsetParent !== null || t === 'file';
}).map((el, i) => {
  el.setAttribute('data-jp', i);
  let label = '';
  if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) label = l.innerText; }
  if (!label) { const l = el.closest('label, .field, .application-question, [class*=field]'); if (l) label = l.innerText; }
  return {i, type: (el.type||'').toLowerCase(), desc: [label, el.name, el.id, el.placeholder, el.getAttribute('aria-label')].join(' ').toLowerCase().slice(0, 200), filled: !!el.value};
})
"""


def answers(p: dict) -> list[tuple[list[str], str]]:
    c, d = p.get("contact", {}), p.get("application_defaults", {}) or {}
    first, last = d.get("first_name", p["name"].split()[0]), d.get("last_name", p["name"].split()[-1])
    clean = lambda v: "" if "TODO" in str(v) else str(v)
    url = lambda v: ("https://" + v) if v and not v.startswith("http") else v
    return [
        (["first name", "first_name", "firstname", "given name"], first),
        (["last name", "last_name", "lastname", "family name", "surname"], last),
        (["full name", "your name", "name"], p["name"]),
        (["email"], clean(c.get("email"))),
        (["phone", "mobile"], clean(c.get("phone"))),
        (["linkedin"], url(clean(c.get("linkedin")))),
        (["github"], url(clean(c.get("github")))),
        (["portfolio", "website", "personal site"], url(clean(c.get("portfolio")))),
        (["current location", "location", "city"], d.get("current_location", c.get("location", ""))),
        (["current company", "current employer", "org"], (p.get("experience") or [{}])[0].get("company", "")),
        (["notice period"], d.get("notice_period", "")),
        (["years of experience", "total experience"], d.get("years_experience", "")),
    ]


def run(user_id: int, job_id: int):
    import yaml
    from playwright.sync_api import sync_playwright

    j = db.one("""SELECT j.*, uj.resume_pdf, uj.resume_docx FROM jobs j
                  JOIN user_jobs uj ON uj.job_id=j.id AND uj.user_id=? WHERE j.id=?""", (user_id, job_id))
    u = db.one("SELECT profile_yaml FROM users WHERE id=?", (user_id,))
    if not j or not u or not u["profile_yaml"]:
        sys.exit(f"job {job_id} / profile not found")
    a = j["ats"] or ats.detect(j["url"])
    rule = ats.rule(a)
    fid = j["resume_docx"] if rule["format"] == "docx" else j["resume_pdf"]
    f = db.get_file(user_id, fid) if fid else None
    if not f:
        sys.exit("Tailor the resume first (button in the dashboard).")
    import tempfile
    resume = str(Path(tempfile.mkdtemp()) / f["name"])
    Path(resume).write_bytes(f["data"])
    url = j["url"].rstrip("/") + APPLY_SUFFIX.get(a, "") if a in APPLY_SUFFIX and not j["url"].rstrip("/").endswith(APPLY_SUFFIX[a]) else j["url"]
    p = yaml.safe_load(u["profile_yaml"])
    rules = answers(p)

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(str(STATE / f"browser-profile-u{user_id}"), headless=False,
                                                    viewport={"width": 1280, "height": 900})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded")
        page.wait_for_timeout(2500)
        if a == "greenhouse":  # some boards hide the form behind an Apply button
            btn = page.get_by_role("button", name="Apply")
            if btn.count():
                btn.first.click()
                page.wait_for_timeout(1000)
        filled, uploaded = [], False
        for f in page.evaluate(FIELD_JS):
            el = page.locator(f'[data-jp="{f["i"]}"]')
            try:
                if f["type"] == "file":
                    if not uploaded and ("resume" in f["desc"] or "cv" in f["desc"] or f["desc"].strip() == ""):
                        el.set_input_files(resume)
                        uploaded = True
                    continue
                if f["filled"]:
                    continue
                for keys, val in rules:
                    if val and any(k in f["desc"] for k in keys):
                        # 'name' alone must not hit 'company name' / 'first name' etc.
                        if keys == ["full name", "your name", "name"] and any(x in f["desc"] for x in ("first", "last", "company", "user")):
                            continue
                        el.fill(val)
                        filled.append(keys[0])
                        break
            except Exception:
                continue
        if not uploaded:  # fall back to the first file input on the page
            fi = page.locator('input[type="file"]')
            if fi.count():
                fi.first.set_input_files(resume)
                uploaded = True
        db.execute("UPDATE user_jobs SET status='autofilled' WHERE user_id=? AND job_id=?", (user_id, job_id))
        print(f"Filled: {', '.join(filled) or 'nothing'} | resume uploaded: {uploaded}")
        print("Answer the remaining questions, review, and click SUBMIT yourself. Close the window when done.")
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        ctx.close()


if __name__ == "__main__":
    run(int(sys.argv[1]), int(sys.argv[2]))

"""JD -> tailored, scored, one-page PDF + DOCX — per user."""
import json
import re

from . import ats, db, discovery, profiles, render, scorer, tailor
from .config import OUTPUT, TARGET_SCORE


def user_dir(user_id: int):
    return OUTPUT / f"u{user_id}"


def build(p: dict, user_id: int, jd: str, title: str = "", company: str = "", url: str = "") -> dict:
    t = tailor.tailor(p, jd, title)
    r = t["resume"]
    langs = [l for l in p.get("languages_spoken", []) if l.lower() != "english"]
    r["show_languages"] = bool(langs) and bool(re.search(r"multilingual|indic|bilingual|language skills|" +
                                                         "|".join(map(re.escape, langs)), jd, re.I))
    kw = scorer.jd_keywords(jd, t["extra_keywords"])
    kw_has = lambda s: any(scorer.has_term(s, k) or s.lower() == k for k in kw)
    out = render.one_page(r, kw_has, f"{company}_{title}".strip("_") or "custom", user_dir(user_id))
    # store in the DB (serverless hosts have no persistent disk); values below are file ids
    out["pdf"] = db.save_file(user_id, out["pdf"], "application/pdf")
    out["docx"] = db.save_file(user_id, out["docx"], "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    final = scorer.score(tailor.resume_text(out["resume"]), jd, title, t["extra_keywords"])
    a = ats.detect(url)
    rule = ats.rule(a)
    return {
        "score": final["score"], "max_score": t["max_score"], "target_met": final["score"] >= TARGET_SCORE,
        "keyword_coverage": final["keyword_coverage"], "title_match": final["title_match"],
        "matched": final["matched"], "gaps": t["gaps"], "ats": a, "ats_rule": rule,
        "recommended_file": out["docx"] if rule["format"] == "docx" else out["pdf"],
        "pdf": out["pdf"], "docx": out["docx"], "pages": out["pages"], "font": out["font"],
        "trimmed_items": out["trimmed"], "log": t["log"], "rejected_edits": t["rejected_edits"],
        "verdict": verdict(final["score"], t["max_score"]),
    }


def verdict(s, mx):
    if s >= TARGET_SCORE:
        return f"Ready: passes the {TARGET_SCORE}% bar."
    if mx < TARGET_SCORE:
        return f"Your true profile tops out at {mx:.0f}% for this JD. The gaps are real skills you'd need. Apply only if it's a stretch you can defend, or skip."
    return "Below target. Add true details to your profile (or ask the admin to enable the AI key)."


def build_for_job(user: dict, job_id: int) -> dict:
    p = profiles.require_profile(user)
    j = db.one("SELECT * FROM jobs WHERE id=? AND (added_by IS NULL OR added_by=?)", (job_id, user["id"]))
    if not j:
        from fastapi import HTTPException
        raise HTTPException(404, "Job not found")
    res = build(p, user["id"], j["description"] or "", j["title"], j["company"], j["url"])
    upsert(user["id"], job_id, score=res["score"], max_score=res["max_score"], resume_pdf=res["pdf"],
           resume_docx=res["docx"], gaps=json.dumps(res["gaps"]), status="tailored")
    return res


def upsert(user_id: int, job_id: int, **fields):
    db.insert_ignore("user_jobs", {"user_id": user_id, "job_id": job_id})
    if fields:
        cols = ", ".join(f"{k}=?" for k in fields)
        db.execute(f"UPDATE user_jobs SET {cols}, updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND job_id=?",
                   (*fields.values(), user_id, job_id))


def list_jobs(user: dict, min_score: float = 0, status: str = "") -> list[dict]:
    """Jobs matching this user's filters, with their own scores. Ceiling scores are computed lazily."""
    p = profiles.get_profile(user)
    if not p:
        return []
    s = profiles.get_settings(user)
    jobs = db.rows("""SELECT j.id, j.source, j.company, j.title, j.location, j.url, j.ats, j.description, j.added_by,
                             uj.max_score, uj.score, COALESCE(uj.status,'new') status, uj.resume_pdf, uj.resume_docx, uj.gaps
                      FROM jobs j LEFT JOIN user_jobs uj ON uj.job_id=j.id AND uj.user_id=?
                      WHERE j.added_by IS NULL OR j.added_by=?
                      ORDER BY j.created_at DESC LIMIT 3000""", (user["id"], user["id"]))
    out = []
    for j in jobs:
        if j["added_by"] is None and not discovery.keep(j, s):
            continue
        if j["max_score"] is None and p:
            j["max_score"] = scorer.max_score(p, j["description"] or "", j["title"])["score"]
            upsert(user["id"], j["id"], max_score=j["max_score"])
        if (j["max_score"] or 0) < min_score or (status and j["status"] != status):
            continue
        j.pop("description")
        out.append(j)
    out.sort(key=lambda j: -(j["max_score"] or 0))
    return out[:500]

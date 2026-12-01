"""Tailor the master profile to a JD — reorder + rephrase only, never invent.

Flow: extract JD keywords -> pick headline/bullets/projects/skills -> (Claude rewrite) ->
guard against fabrication -> score -> retry with missing-but-true keywords until >= target.
"""
import json
import re

import yaml

from . import scorer
from .config import ANTHROPIC_API_KEY, CLAUDE_MODEL, TARGET_SCORE

_client = None


def _claude():
    global _client
    if not ANTHROPIC_API_KEY:
        return None
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
    return _client


def _ask_json(prompt: str, max_tokens=4000) -> dict | list | None:
    c = _claude()
    if not c:
        return None
    msg = c.messages.create(model=CLAUDE_MODEL, max_tokens=max_tokens,
                            messages=[{"role": "user", "content": prompt}])
    txt = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}|\[.*\]", txt, re.S)
    return json.loads(m.group(0)) if m else None


# ---------- fabrication guard ----------

def _numbers(s: str) -> set[str]:
    return set(re.findall(r"\d+(?:\.\d+)?%?", s or ""))


def safe_text(new: str, source: str, allowed_terms: set[str], profile_txt: str) -> bool:
    """New text may only use skills from the profile and numbers from its source/profile."""
    for t in scorer.find_terms(new):
        if t not in allowed_terms:
            return False
    if not _numbers(new) <= (_numbers(source) | _numbers(profile_txt)):
        return False
    return True


# ---------- deterministic baseline (works without an API key) ----------

def _weight(text: str, kw: dict) -> float:
    return sum(w for k, w in kw.items() if scorer.has_term(text, k))


def _best_headline(p, job_title, kw):
    heads = p.get("headlines") or ["Engineer"]
    tt = set(scorer.title_tokens(job_title))
    return max(heads, key=lambda h: (len(tt & set(scorer.title_tokens(h))), _weight(h, kw)))


def baseline(p: dict, jd: str, job_title: str, kw: dict) -> dict:
    exp = []
    for e in p.get("experience", []):
        bls = e.get("bullets", [])
        # first bullet in profile.yaml is your headline achievement: pinned on top, never trimmed
        bl = bls[:1] + sorted(bls[1:], key=lambda b: -_weight(b["text"], kw))
        exp.append({**{k: e[k] for k in ("id", "company", "title", "location", "start", "end")},
                    "bullets": [{"src": b["id"], "text": b["text"],
                                 "w": _weight(b["text"], kw) + (100 if i == 0 else 0)} for i, b in enumerate(bl)]})
    projects = sorted(p.get("projects", []), key=lambda pr: -_weight(pr["text"] + " " + " ".join(pr.get("tech", [])), kw))
    skills = {}
    for cat, items in (p.get("skills") or {}).items():
        skills[cat] = sorted(items, key=lambda s: -(1 if any(scorer.has_term(s, k) or s.lower() == k for k in kw) else 0))
    skills = dict(sorted(skills.items(), key=lambda kv: -sum(1 for s in kv[1] if any(scorer.has_term(s, k) for k in kw))))
    matched_skills = [s for items in skills.values() for s in items if any(scorer.has_term(s, k) or s.lower() == k for k in kw)]
    headline = _best_headline(p, job_title, kw)
    facts = p.get("summary_facts", [])
    summary = f"{headline} with hands-on experience in {', '.join(matched_skills[:6]) or ', '.join(list(skills.values())[0][:4])}. " + \
              ". ".join(facts[:2]) + "."
    return {"name": p["name"], "contact": p.get("contact", {}), "headline": headline, "summary": summary,
            "experience": exp,
            "projects": [{"id": pr["id"], "name": pr["name"], "tech": pr.get("tech", []), "text": pr["text"],
                          "w": _weight(pr["text"] + " " + " ".join(pr.get("tech", [])), kw)} for pr in projects],
            "skills": skills, "education": p.get("education", []), "certifications": p.get("certifications", []),
            "languages": p.get("languages_spoken", [])}


# ---------- LLM rewrite ----------

PROMPT = """You are tailoring a resume to a job description. HARD RULES:
1. Use ONLY facts, skills, tools and numbers present in MASTER PROFILE. Never add a skill, tool, metric, employer, or claim that is not there.
2. You may rephrase bullets to mirror the JD's exact wording for skills the profile genuinely has, and reorder by relevance.
3. Each rewritten bullet must cite the id of the profile bullet it came from ("src"). One output bullet per source bullet. Keep each bullet under 30 words, start with a strong verb.
4. headline must be copied exactly from the profile's headlines list.
5. summary: 2 sentences, max 45 words, only profile facts. Weave in these JD keywords the profile truly has: {must_use}
6. Return JSON only.

JOB TITLE: {title}

JOB DESCRIPTION:
{jd}

MASTER PROFILE (YAML):
{profile}

{feedback}
Return exactly:
{{"headline": "...", "summary": "...",
  "experience": [{{"id": "<experience id>", "bullets": [{{"src": "<bullet id>", "text": "..."}}]}}],
  "projects": [{{"id": "<project id>", "text": "..."}}]}}"""


def llm_rewrite(p, jd, title, base, must_use, feedback=""):
    data = _ask_json(PROMPT.format(must_use=", ".join(must_use) or "(none)", title=title, jd=jd[:12000],
                                   profile=yaml.safe_dump(p, sort_keys=False, allow_unicode=True), feedback=feedback))
    if not isinstance(data, dict):
        return base, ["LLM returned nothing usable; kept baseline"]
    allowed = scorer.profile_terms(p)
    ptxt = scorer.profile_text(p)
    src_text = {b["id"]: b["text"] for e in p["experience"] for b in e["bullets"]}
    src_proj = {pr["id"]: pr for pr in p.get("projects", [])}
    rejected = []
    out = json.loads(json.dumps(base))

    if data.get("headline") in (p.get("headlines") or []):
        out["headline"] = data["headline"]
    if data.get("summary") and safe_text(data["summary"], " ".join(p.get("summary_facts", [])), allowed, ptxt):
        out["summary"] = data["summary"].strip()
    elif data.get("summary"):
        rejected.append(f"summary: {data['summary'][:80]}…")

    kw = scorer.jd_keywords(jd)
    by_id = {e["id"]: e for e in out["experience"]}
    for e in data.get("experience", []) or []:
        tgt = by_id.get(e.get("id"))
        if not tgt:
            continue
        new_bullets, used = [], set()
        for b in e.get("bullets", []) or []:
            src = b.get("src")
            if src not in src_text or src in used:
                continue
            used.add(src)
            text = (b.get("text") or "").strip()
            pin = 100 if tgt["bullets"] and tgt["bullets"][0]["src"] == src else 0
            if text and safe_text(text, src_text[src], allowed, ptxt):
                new_bullets.append({"src": src, "text": text, "w": _weight(text, kw) + pin})
            else:
                rejected.append(f"{src}: {text[:80]}…")
                new_bullets.append({"src": src, "text": src_text[src], "w": _weight(src_text[src], kw) + pin})
        new_bullets.sort(key=lambda b: -(b["w"] >= 100))  # keep pinned bullet first
        # keep any source bullets the model dropped, at the end (renderer trims by weight)
        for b in tgt["bullets"]:
            if b["src"] not in used:
                new_bullets.append(b)
        tgt["bullets"] = new_bullets

    proj_by_id = {pr["id"]: pr for pr in out["projects"]}
    for pr in data.get("projects", []) or []:
        tgt = proj_by_id.get(pr.get("id"))
        text = (pr.get("text") or "").strip()
        if tgt and text:
            source = src_proj[tgt["id"]]["text"] + " " + " ".join(src_proj[tgt["id"]].get("tech", []))
            if safe_text(text, source, allowed, ptxt):
                tgt["text"] = text
                tgt["w"] = _weight(text + " " + " ".join(tgt["tech"]), kw)
            else:
                rejected.append(f"{tgt['id']}: {text[:80]}…")
    return out, rejected


# ---------- extraction ----------

def llm_keywords(jd: str) -> list[str]:
    data = _ask_json("List the hard skills, tools, technologies and domain keywords an ATS would screen for in this "
                     "job description. Short canonical terms, max 30. JSON array of strings only.\n\n" + jd[:12000], 800)
    return [str(x) for x in data] if isinstance(data, list) else []


def resume_text(r: dict) -> str:
    parts = [r["name"], r["headline"], r["summary"], "Experience"]
    for e in r["experience"]:
        parts += [e["title"], e["company"]] + [b["text"] for b in e["bullets"]]
    parts.append("Projects")
    for pr in r["projects"]:
        parts += [pr["name"], " ".join(pr["tech"]), pr["text"]]
    parts.append("Skills")
    for cat, items in r["skills"].items():
        parts += [cat] + items
    parts.append("Education")
    for ed in r["education"]:
        parts += [ed["school"], ed["degree"]]
    parts += [r["contact"].get("email", "")]
    return "\n".join(parts)


def tailor(p: dict, jd: str, title: str = "", rounds: int = 3) -> dict:
    extra = llm_keywords(jd) if _claude() else []
    kw = scorer.jd_keywords(jd, extra)
    ceiling = scorer.max_score(p, jd, title, extra)
    allowed = scorer.profile_terms(p)
    must_use = [k for k in kw if k in allowed or scorer.has_term(scorer.profile_text(p), k)]

    res = baseline(p, jd, title, kw)
    sc = scorer.score(resume_text(res), jd, title, extra)
    log, rejected_all = [f"baseline {sc['score']}"], []
    if _claude():
        feedback = ""
        for i in range(rounds):
            cand, rejected = llm_rewrite(p, jd, title, res, must_use, feedback)
            rejected_all += rejected
            csc = scorer.score(resume_text(cand), jd, title, extra)
            log.append(f"round {i + 1}: {csc['score']}" + (f" ({len(rejected)} unsafe edits reverted)" if rejected else ""))
            if csc["score"] >= sc["score"]:
                res, sc = cand, csc
            if sc["score"] >= TARGET_SCORE or sc["score"] >= ceiling["score"] - 0.5:
                break
            still = [m for m in sc["missing"] if m in must_use]
            feedback = f"PREVIOUS ATTEMPT SCORED {sc['score']}. These JD keywords are TRUE in the profile but missing from the resume text — work them in: {', '.join(still)}"
    gaps = [m for m in ceiling["missing"]]  # JD wants, profile doesn't have
    return {"resume": res, "score": sc, "max_score": ceiling["score"], "gaps": gaps, "log": log,
            "rejected_edits": rejected_all[:20], "extra_keywords": extra}

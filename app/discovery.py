"""Job discovery from legit sources only.

- Greenhouse / Lever / Ashby public board APIs (no key, no scraping, no ban risk)
- JSearch (RapidAPI) — Google Jobs index: pulls LinkedIn, Naukri, Glassdoor, company sites, etc.
- Adzuna India API
LinkedIn / Naukri / Wellfound are NOT scraped directly: their ToS forbid it and they ban accounts.
"""
import html
import re

import httpx

from . import ats, db
from .config import ADZUNA_APP_ID, ADZUNA_APP_KEY, RAPIDAPI_KEY, load_default_boards

UA = {"User-Agent": "Mozilla/5.0 JobPilot/1.0"}


def _strip_html(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<li[^>]*>", "• ", s, flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n", s).strip()


def fetch_greenhouse(client, slug):
    r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
    r.raise_for_status()
    for j in r.json().get("jobs", []):
        yield {"source": "greenhouse", "external_id": str(j["id"]), "company": slug,
               "title": j.get("title", ""), "location": (j.get("location") or {}).get("name", ""),
               "url": j.get("absolute_url", ""), "description": _strip_html(j.get("content", "")),
               "posted_at": j.get("updated_at", "")}


def fetch_lever(client, slug):
    r = client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
    r.raise_for_status()
    for j in r.json():
        cats = j.get("categories") or {}
        desc = "\n".join([j.get("descriptionPlain", "")] +
                         [f"{l.get('text','')}\n{_strip_html(l.get('content',''))}" for l in j.get("lists", [])] +
                         [j.get("additionalPlain", "")])
        yield {"source": "lever", "external_id": j["id"], "company": slug, "title": j.get("text", ""),
               "location": cats.get("location", "") or ", ".join(cats.get("allLocations", []) or []),
               "url": j.get("hostedUrl", ""), "description": desc.strip(), "posted_at": str(j.get("createdAt", ""))}


def fetch_ashby(client, slug):
    r = client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    r.raise_for_status()
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location", "") or ""
        if j.get("isRemote"):
            loc += " (Remote)"
        yield {"source": "ashby", "external_id": j["id"], "company": slug, "title": j.get("title", ""),
               "location": loc, "url": j.get("jobUrl", ""),
               "description": j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml", "")),
               "posted_at": j.get("publishedAt", "")}


def fetch_jsearch(client, query):
    if not RAPIDAPI_KEY:
        return
    r = client.get("https://jsearch.p.rapidapi.com/search",
                   params={"query": query, "country": "in", "date_posted": "week", "num_pages": "2"},
                   headers={"X-RapidAPI-Key": RAPIDAPI_KEY, "X-RapidAPI-Host": "jsearch.p.rapidapi.com"})
    r.raise_for_status()
    for j in r.json().get("data", []):
        url = j.get("job_apply_link") or j.get("job_google_link") or ""
        yield {"source": f"jsearch:{(j.get('job_publisher') or '').lower()}", "external_id": j.get("job_id", ""),
               "company": j.get("employer_name", ""), "title": j.get("job_title", ""),
               "location": ", ".join(filter(None, [j.get("job_city"), j.get("job_country")])) +
                           (" (Remote)" if j.get("job_is_remote") else ""),
               "url": url, "description": j.get("job_description", ""),
               "posted_at": j.get("job_posted_at_datetime_utc", "")}


def fetch_adzuna(client, query):
    if not (ADZUNA_APP_ID and ADZUNA_APP_KEY):
        return
    what, _, where = query.rpartition(" ")
    r = client.get("https://api.adzuna.com/v1/api/jobs/in/search/1",
                   params={"app_id": ADZUNA_APP_ID, "app_key": ADZUNA_APP_KEY, "what": what or query,
                           "where": where, "results_per_page": 50, "max_days_old": 7})
    r.raise_for_status()
    for j in r.json().get("results", []):
        yield {"source": "adzuna", "external_id": str(j.get("id")), "company": (j.get("company") or {}).get("display_name", ""),
               "title": j.get("title", ""), "location": (j.get("location") or {}).get("display_name", ""),
               "url": j.get("redirect_url", ""), "description": j.get("description", ""), "posted_at": j.get("created", "")}


def keep(job: dict, s: dict) -> bool:
    """Does this job match a user's filters?"""
    t = (job.get("title") or "").lower()
    loc = (job.get("location") or "").lower() + " " + (job.get("description") or "")[:400].lower()
    tk = s.get("title_keywords") or []
    if tk and not any(k in t for k in tk):
        return False
    if any(re.search(rf"(?<![a-z]){re.escape(k)}(?![a-z])", t) for k in s.get("exclude_title_keywords") or []):
        return False
    lk = s.get("location_keywords") or []
    return any(k in loc for k in lk) if lk else True


def save(job: dict) -> bool:
    if not job.get("url"):
        return False
    job["ats"] = job["source"] if job["source"] in ("greenhouse", "lever", "ashby") else ats.detect(job["url"])
    if db.one("SELECT id FROM jobs WHERE url=?", (job["url"],)):
        return False
    db.execute("""INSERT INTO jobs (source, external_id, company, title, location, url, ats, description, posted_at)
                  VALUES (?,?,?,?,?,?,?,?,?)""",
               (job["source"], job["external_id"], job["company"], job["title"], job["location"],
                job["url"], job["ats"], job["description"], job["posted_at"]))
    return True


def _targets(users: list[dict]):
    """Union of default boards + each user's boards and search queries."""
    from . import profiles
    d = load_default_boards()
    boards = {k: set(d.get(k) or []) for k in ("greenhouse", "lever", "ashby")}
    queries, filters = set(), []
    for u in users:
        s = profiles.get_settings(u)
        for k in boards:
            boards[k] |= set(s["boards"].get(k) or [])
        queries |= set(s.get("search_queries") or [])
        filters.append(s)
    return boards, queries, filters


def run(users: list[dict]) -> dict:
    """Fetch for these users. Only jobs matching at least one user's filters are stored."""
    boards, queries, filters = _targets(users)
    report = {"new": 0, "seen": 0, "kept": 0, "errors": []}
    sources = [(fetch_greenhouse, s) for s in boards["greenhouse"]] + \
              [(fetch_lever, s) for s in boards["lever"]] + \
              [(fetch_ashby, s) for s in boards["ashby"]] + \
              [(fetch_jsearch, q) for q in queries] + [(fetch_adzuna, q) for q in queries]
    with httpx.Client(timeout=30, headers=UA, follow_redirects=True) as client:
        for fn, arg in sources:
            try:
                for job in fn(client, arg) or []:
                    report["seen"] += 1
                    if any(keep(job, f) for f in filters):
                        report["kept"] += 1
                        report["new"] += save(job)
            except Exception as e:  # one bad board shouldn't kill the run
                report["errors"].append(f"{fn.__name__}({arg}): {type(e).__name__}: {str(e)[:120]}")
    return report


def check_boards(user: dict) -> list[dict]:
    boards, _, _ = _targets([user])
    out = []
    with httpx.Client(timeout=20, headers=UA) as client:
        for kind, fn in (("greenhouse", fetch_greenhouse), ("lever", fetch_lever), ("ashby", fetch_ashby)):
            for slug in sorted(boards[kind]):
                try:
                    n = sum(1 for _ in fn(client, slug))
                    out.append({"board": kind, "slug": slug, "ok": True, "jobs": n})
                except Exception as e:
                    out.append({"board": kind, "slug": slug, "ok": False, "error": str(e)[:100]})
    return out

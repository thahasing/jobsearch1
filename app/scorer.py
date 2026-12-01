"""ATS match scorer.

There is no hidden 'ATS score' inside Workday/Greenhouse — they parse, and recruiters filter
by keywords. So we score what decides that filter:
  85%  weighted coverage of the JD's hard-skill keywords
  10%  job-title match
   5%  parse-safety / structure checks
`max_score` = the best score your TRUE profile can reach for that JD. If it's under 85,
the job needs skills you don't have — the app tells you instead of faking them.
"""
import re
from collections import Counter

# canonical term -> aliases (all lowercase). Extend freely.
TERMS = {
    "python": [], "sql": [], "golang": ["go lang", "go language"], "java": [], "scala": [],
    "javascript": ["js"], "typescript": ["ts"], "c++": ["cpp"], "r language": [" r programming"],
    "bash": ["shell scripting"], "postgresql": ["postgres", "psql"], "mysql": [], "mongodb": ["mongo"],
    "redis": [], "elasticsearch": ["elastic search"], "snowflake": [], "bigquery": ["big query"],
    "redshift": [], "databricks": [], "hive": [], "hadoop": [], "spark": ["pyspark", "apache spark"],
    "kafka": [], "airflow": ["apache airflow"], "dbt": [], "airbyte": [], "flink": [],
    "etl": ["elt", "extract transform load"], "data pipelines": ["data pipeline", "pipelines"],
    "data warehousing": ["data warehouse", "dwh"], "data modeling": ["data modelling", "dimensional modeling"],
    "data lake": ["lakehouse"], "data quality": [], "data governance": [], "big data": [],
    "aws": ["amazon web services"], "gcp": ["google cloud"], "azure": [], "eks": [], "lambda": ["aws lambda"],
    "s3": [], "ec2": [], "glue": ["aws glue"], "terraform": [], "docker": [], "kubernetes": ["k8s"],
    "ci/cd": ["cicd", "ci cd"], "git": ["github", "gitlab"], "linux": [], "kvm": [], "openvz": [],
    "machine learning": ["ml"], "deep learning": [], "nlp": ["natural language processing"],
    "computer vision": ["cv models"], "llm": ["llms", "large language model", "large language models", "genai", "generative ai"],
    "rag": ["retrieval augmented generation", "retrieval-augmented generation"], "langgraph": [], "langchain": [],
    "pydantic": [], "vector databases": ["vector database", "vector db", "pinecone", "weaviate", "pgvector", "faiss"],
    "mcp": ["model context protocol"], "a2a": ["agent-to-agent", "agent to agent"], "ai agents": ["agentic", "agents"],
    "prompt engineering": [], "fine-tuning": ["fine tuning", "finetuning"], "statistics": ["statistical"],
    "information retrieval": [], "pytorch": [], "tensorflow": [], "scikit-learn": ["sklearn", "scikit learn"],
    "pandas": [], "numpy": [], "a/b testing": ["ab testing", "experimentation"],
    "fastapi": [], "django": [], "flask": [], "rails": ["ruby on rails"], "react": ["reactjs", "react.js"],
    "next.js": ["nextjs"], "node.js": ["nodejs", "node"], "rest apis": ["rest api", "restful", "apis"],
    "microservices": [], "graphql": [],
    "tableau": [], "power bi": ["powerbi"], "looker": [], "metabase": [], "qlik sense": ["qlik"],
    "posthog": [], "mixpanel": [], "amplitude": [], "google analytics": ["ga4"], "excel": ["ms excel"],
    "pivot tables": ["pivot table"], "excel macros": ["vba", "macros"], "dax": [],
    "jira": [], "testrail": [], "zoho crm": [], "salesforce": [], "workday": [], "klaviyo": [], "gumloop": [],
    "data structures": [], "algorithms": [], "system design": [], "low-level design": ["lld", "low level design"],
    "distributed systems": [], "agile": ["scrum"], "stakeholder management": ["stakeholders"],
    "requirements gathering": ["requirement gathering", "business requirements"], "dashboards": ["dashboard", "reporting"],
    "kpis": ["kpi", "metrics"], "sql optimization": ["query optimization"], "testing": ["qa", "test automation"],
}

# Map profile skill labels to canonical terms when they differ
PROFILE_ALIASES = {"rest apis": "rest apis", "next.js": "next.js", "llm": "llm"}

SENIORITY = {"senior", "sr", "junior", "jr", "lead", "staff", "principal", "intern", "trainee",
             "associate", "i", "ii", "iii", "1", "2", "3", "-", "–", "&", "and", "of", "the"}


def _rx(term: str):
    t = re.escape(term.strip())
    return re.compile(rf"(?<![a-z0-9+#]){t}(?![a-z0-9+#])", re.I)


_PATTERNS = {canon: [_rx(canon)] + [_rx(a) for a in aliases] for canon, aliases in TERMS.items()}


def find_terms(text: str) -> Counter:
    text = text or ""
    found = Counter()
    for canon, pats in _PATTERNS.items():
        n = sum(len(p.findall(text)) for p in pats)
        if n:
            found[canon] = n
    return found


def jd_keywords(jd: str, extra: list[str] | None = None) -> dict[str, float]:
    """keyword -> weight. Repeated terms weigh more (capped)."""
    counts = find_terms(jd)
    kw = {k: 1 + min(n - 1, 2) * 0.5 for k, n in counts.items()}
    for e in extra or []:  # LLM-extracted terms not in the dictionary
        e = e.strip().lower()
        if e and e not in kw and not find_terms(e):
            if _rx(e).search(jd or ""):
                kw[e] = 1.0
        elif e and find_terms(e):
            for c in find_terms(e):
                kw.setdefault(c, 1.0)
    # generic soft terms shouldn't dominate
    for soft in ("dashboards", "kpis", "testing", "git", "rest apis", "ai agents", "data pipelines"):
        if soft in kw:
            kw[soft] = min(kw[soft], 0.75)
    return kw


def has_term(text: str, term: str) -> bool:
    pats = _PATTERNS.get(term) or [_rx(term)]
    return any(p.search(text or "") for p in pats)


def title_tokens(title: str) -> list[str]:
    toks = re.findall(r"[a-z0-9/+.]+", (title or "").lower())
    return [t for t in toks if t not in SENIORITY and len(t) > 1]


def score(resume_text: str, jd: str, job_title: str = "", extra: list[str] | None = None) -> dict:
    kw = jd_keywords(jd, extra)
    total = sum(kw.values()) or 1.0
    matched = {k: w for k, w in kw.items() if has_term(resume_text, k)}
    missing = sorted([k for k in kw if k not in matched], key=lambda k: -kw[k])
    kw_cov = sum(matched.values()) / total if kw else 1.0

    tt = title_tokens(job_title)
    title_cov = (sum(1 for t in tt if re.search(rf"\b{re.escape(t)}\b", resume_text, re.I)) / len(tt)) if tt else 1.0

    low = resume_text.lower()
    checks = {
        "email": bool(re.search(r"[\w.+-]+@[\w-]+\.[\w.]+", resume_text)),
        "experience_section": "experience" in low,
        "education_section": "education" in low,
        "skills_section": "skills" in low,
    }
    fmt = sum(checks.values()) / len(checks)

    s = round(100 * (0.85 * kw_cov + 0.10 * title_cov + 0.05 * fmt), 1)
    return {"score": s, "keyword_coverage": round(100 * kw_cov, 1), "title_match": round(100 * title_cov, 1),
            "format": checks, "matched": sorted(matched), "missing": missing, "jd_keywords": kw}


def profile_text(p: dict) -> str:
    parts = [p.get("name", ""), " ".join(p.get("headlines", [])), " ".join(p.get("summary_facts", []))]
    for e in p.get("experience", []):
        parts += [e["title"], e["company"]] + [b["text"] for b in e.get("bullets", [])]
    for pr in p.get("projects", []):
        parts += [pr["name"], pr["text"], " ".join(pr.get("tech", []))]
    for cat, items in (p.get("skills") or {}).items():
        parts += [cat] + list(items)
    parts += ["experience education skills", p.get("contact", {}).get("email", "")]
    return "\n".join(parts)


def profile_terms(p: dict) -> set[str]:
    """Every canonical term the profile can legitimately claim."""
    terms = set(find_terms(profile_text(p)))
    for items in (p.get("skills") or {}).values():
        for s in items:
            terms.add(s.lower())
    return terms


def max_score(p: dict, jd: str, job_title: str = "", extra=None) -> dict:
    """Ceiling: score if the resume contained everything true in the profile + the job title as headline."""
    txt = profile_text(p)
    # headline can always honestly echo the closest real title; credit title tokens present in profile headlines/titles only
    return score(txt, jd, job_title, extra)

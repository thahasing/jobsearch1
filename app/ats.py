"""Detect which ATS a job uses from its URL / page HTML, plus per-ATS resume rules."""
import re

# (regex on URL or HTML, ats key)
SIGNATURES = [
    (r"greenhouse\.io", "greenhouse"),
    (r"lever\.co", "lever"),
    (r"ashbyhq\.com", "ashby"),
    (r"myworkdayjobs\.com|myworkdaysite\.com|workday\.com", "workday"),
    (r"icims\.com", "icims"),
    (r"taleo\.net|oraclecloud\.com/hcmUI|\.oracle\.com.*recruit", "taleo_oracle"),
    (r"successfactors\.(com|eu)|sapsf\.com|jobs\.sap\.com", "successfactors"),
    (r"smartrecruiters\.com", "smartrecruiters"),
    (r"jobvite\.com", "jobvite"),
    (r"bamboohr\.com", "bamboohr"),
    (r"workable\.com", "workable"),
    (r"recruitee\.com", "recruitee"),
    (r"zohorecruit\.(com|in)|zoho\.com/recruit", "zoho_recruit"),
    (r"darwinbox\.(in|com)", "darwinbox"),
    (r"keka\.com", "keka"),
    (r"freshteam\.com", "freshteam"),
    (r"teamtailor\.com", "teamtailor"),
    (r"linkedin\.com/jobs", "linkedin_easy_apply"),
    (r"naukri\.com", "naukri"),
    (r"wellfound\.com|angel\.co", "wellfound"),
    (r"instahyre\.com", "instahyre"),
]

# What each ATS's parser handles well. Our template is already single-column, no tables,
# no header/footer text, standard section names — these rules pick the upload format and flag extras.
RULES = {
    "greenhouse":      {"format": "pdf",  "autofill": True,  "notes": "Parses PDF well. Keywords + knockout questions drive recruiter filters."},
    "lever":           {"format": "pdf",  "autofill": True,  "notes": "Parses PDF well. Recruiters search by keyword; match JD wording exactly."},
    "ashby":           {"format": "pdf",  "autofill": True,  "notes": "Clean PDF parsing. Often has AI-assisted screening on JD keywords."},
    "workday":         {"format": "docx", "autofill": False, "notes": "Parser breaks on columns/tables/headers. DOCX is safest. Needs an account per company."},
    "icims":           {"format": "docx", "autofill": False, "notes": "Older parser. DOCX, plain section names, dates as 'Mon YYYY'."},
    "taleo_oracle":    {"format": "docx", "autofill": False, "notes": "Weakest parser. DOCX only, no symbols in headings, exact JD keywords matter."},
    "successfactors":  {"format": "docx", "autofill": False, "notes": "DOCX preferred. Fill profile fields manually; parsing is partial."},
    "smartrecruiters": {"format": "pdf",  "autofill": False, "notes": "PDF OK. Keyword ranking on skills section."},
    "jobvite":         {"format": "docx", "autofill": False, "notes": "DOCX safer."},
    "zoho_recruit":    {"format": "docx", "autofill": False, "notes": "DOCX safer; parses skills section into tags."},
    "darwinbox":       {"format": "pdf",  "autofill": False, "notes": "PDF OK. Common at Indian enterprises."},
    "keka":            {"format": "pdf",  "autofill": False, "notes": "PDF OK. Common at Indian startups."},
    "linkedin_easy_apply": {"format": "pdf", "autofill": False, "notes": "Apply manually with the tailored PDF (automation risks a ban)."},
    "naukri":          {"format": "docx", "autofill": False, "notes": "Apply manually; keep Naukri profile keywords in sync with the resume."},
    "wellfound":       {"format": "pdf",  "autofill": False, "notes": "Apply manually; short note to founder helps a lot."},
}
DEFAULT_RULE = {"format": "pdf", "autofill": False, "notes": "Unknown ATS: upload PDF; keep DOCX ready."}


def detect(url: str = "", html: str = "") -> str:
    hay = f"{url or ''}\n{(html or '')[:200000]}".lower()
    for pattern, key in SIGNATURES:
        if re.search(pattern, hay):
            return key
    return "unknown"


def rule(ats: str) -> dict:
    return RULES.get(ats, DEFAULT_RULE)

import os
import secrets
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"                      # shipped config: companies.yaml, profile_template.yaml
# Everything that must survive a redeploy (database, encryption key, resumes) lives in STATE.
# Locally that's ./data; on a server point DATA_DIR at the persistent volume (e.g. /data).
ON_VERCEL = bool(os.getenv("VERCEL"))
# Vercel's filesystem is read-only except /tmp (and wiped between instances): state lives in Postgres there.
STATE = Path(os.getenv("DATA_DIR") or ("/tmp/jobpilot" if ON_VERCEL else ROOT / "data"))
STATE.mkdir(parents=True, exist_ok=True)
OUTPUT = STATE / "output" if (os.getenv("DATA_DIR") or ON_VERCEL) else ROOT / "output"
OUTPUT.mkdir(parents=True, exist_ok=True)


def _load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


_load_env()

# ---- operator-level settings (whoever runs the server) ----
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "")
ADZUNA_APP_ID = os.getenv("ADZUNA_APP_ID", "")
ADZUNA_APP_KEY = os.getenv("ADZUNA_APP_KEY", "")
MAIL_DAILY_CAP = int(os.getenv("MAIL_DAILY_CAP", "40"))
TARGET_SCORE = int(os.getenv("TARGET_SCORE", "85"))
# HOSTED=1 when deployed on a server: the browser autofill can't open on a remote machine, so it's disabled
HOSTED = os.getenv("HOSTED", "1" if ON_VERCEL else "0") == "1"
# Protects the scheduled endpoints (/api/cron/*). Vercel Cron sends it as "Authorization: Bearer <CRON_SECRET>".
CRON_SECRET = os.getenv("CRON_SECRET", "")
ALLOW_SIGNUP = os.getenv("ALLOW_SIGNUP", "1") == "1"
MAX_SEARCH_QUERIES_PER_USER = int(os.getenv("MAX_SEARCH_QUERIES_PER_USER", "3"))


SETUP_ERRORS: list[str] = []


def _secret() -> str:
    """Server secret for encrypting users' Gmail app passwords. Generated once, kept in data/."""
    s = os.getenv("SECRET_KEY")
    if s:
        return s
    if ON_VERCEL:
        # a generated key would differ per serverless instance and break every saved Gmail password,
        # so on Vercel it must come from the environment. Don't crash: the app shows a setup page instead.
        SETUP_ERRORS.append("SECRET_KEY is not set. Generate one with: openssl rand -base64 48")
        return "missing-secret-key"
    f = STATE / ".secret_key"
    if not f.exists():
        f.write_text(secrets.token_urlsafe(48))
        f.chmod(0o600)
    return f.read_text().strip()


SECRET_KEY = _secret()
if ON_VERCEL and not (os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL")):
    SETUP_ERRORS.append("DATABASE_URL is not set. Add Neon Postgres under Storage (it sets this for you). "
                        "Without it every user and resume would vanish between requests.")


def load_default_boards() -> dict:
    return yaml.safe_load((DATA / "companies.yaml").read_text())

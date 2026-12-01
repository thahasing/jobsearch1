# JobPilot

A multi-user job-hunting app. Anyone can sign up, upload their resume, and get:
- **Job discovery**: company job boards (Greenhouse, Lever, Ashby) plus LinkedIn / Naukri / Glassdoor listings via Google Jobs, filtered to their roles and locations
- **ATS detection**: 20+ systems detected from the application URL, and the right file format for each
- **Tailored resumes**: rewritten to match the job description, scored, pushed to 85%+, **always one page**, PDF + DOCX. Built only from the user's own profile, so the app never invents skills or numbers.
- **Apply assistant**: fills the standard fields and uploads the resume; the user submits (local mode only)
- **Cold email**: CSV of HR contacts → AI drafts → review → paced sending from the user's own Gmail, with follow-ups and auto-stop on reply

## Run on your laptop
```bash
cd jobpilot
chmod +x run.sh && ./run.sh          # installs everything, opens http://localhost:8000
```
Put your API keys in `.env` (see `.env.example`) and restart. Locally it uses a SQLite file; set `DATABASE_URL` to use Postgres. Every user creates an account in the app.

## Deploy on Vercel
1. Push this folder to GitHub, then import it at vercel.com/new. FastAPI is detected automatically (`app/main.py`).
2. **Storage → add Neon Postgres** to the project. It sets `DATABASE_URL` for you.
3. **Environment variables:**
   - `SECRET_KEY` (required): `openssl rand -base64 48`. Never change it once users exist.
   - `CRON_SECRET` (required for scheduled jobs): `openssl rand -hex 24`
   - `ANTHROPIC_API_KEY`: resume import, smart tailoring, email drafts
   - optional: `RAPIDAPI_KEY` (LinkedIn/Naukri listings via JSearch), `ALLOW_SIGNUP=0` to close sign-ups
4. Redeploy. Open `/healthz` and look for `{"ok":true}`.
5. **Cold-mail sender:** Vercel Hobby crons run once a day at most, so point a free external cron (e.g. cron-job.org) at
   `https://<your-domain>/api/cron/mail` every 5 minutes with header `Authorization: Bearer <CRON_SECRET>`.
   On Vercel Pro you can add `{"path": "/api/cron/mail", "schedule": "*/5 * * * *"}` to `vercel.json` instead.
   The daily job pull (`/api/cron/discover`) is already in `vercel.json`.

What changes on Vercel: data lives in Postgres, resumes are stored in the database, PDFs are rendered in pure Python, and the browser autofill is off (it only works when you run JobPilot on your own machine).

## How the score works
85% job-description keyword coverage + 10% title match + 5% parse-safety. **Ceiling** = the best a user's true profile can reach for that job. If the ceiling is under 85, the job needs skills the user doesn't have, and the app says so instead of faking them.

## Files
- `data/companies.yaml`: default job boards for everyone (users add their own in Settings)
- `data/profile_template.yaml`: profile format
- `examples/thahasin_profile.yaml`: a filled example. Paste it into the Profile tab to use it.

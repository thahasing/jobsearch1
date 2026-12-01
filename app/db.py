"""Database: Postgres when DATABASE_URL is set (Vercel/Neon), SQLite file otherwise (local).

Queries are written once with `?` placeholders; they're translated for Postgres.
"""
import os
import sqlite3
import threading
from contextlib import contextmanager

from .config import STATE

DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
DB_PATH = STATE / "jobpilot.db"

_ID = "SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
_BLOB = "BYTEA" if PG else "BLOB"

SCHEMA = [
    f"""CREATE TABLE IF NOT EXISTS users (
      id {_ID}, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
      profile_yaml TEXT, settings_json TEXT DEFAULT '{{}}',
      campaign TEXT DEFAULT 'off', mail_status TEXT,
      last_inbox_at DOUBLE PRECISION DEFAULT 0, last_discover_at DOUBLE PRECISION DEFAULT 0,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP)""",
    "CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id INTEGER, expires_at TEXT)",
    f"""CREATE TABLE IF NOT EXISTS jobs (
      id {_ID}, source TEXT, external_id TEXT, company TEXT, title TEXT, location TEXT,
      url TEXT UNIQUE, ats TEXT, description TEXT, posted_at TEXT, added_by INTEGER,
      created_at TEXT DEFAULT CURRENT_TIMESTAMP)""",
    """CREATE TABLE IF NOT EXISTS user_jobs (
      user_id INTEGER, job_id INTEGER, max_score REAL, score REAL, status TEXT DEFAULT 'new',
      resume_pdf TEXT, resume_docx TEXT, gaps TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
      PRIMARY KEY (user_id, job_id))""",
    f"""CREATE TABLE IF NOT EXISTS contacts (
      id {_ID}, user_id INTEGER NOT NULL, email TEXT, name TEXT, company TEXT, role TEXT,
      status TEXT DEFAULT 'draft', step INTEGER DEFAULT 0, subject TEXT, body TEXT, message_id TEXT,
      next_send_at TEXT, last_sent_at TEXT, resume_pdf TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
      UNIQUE (user_id, email))""",
    f"""CREATE TABLE IF NOT EXISTS sends (
      id {_ID}, user_id INTEGER, contact_id INTEGER, step INTEGER, subject TEXT, ok INTEGER, error TEXT,
      sent_at TEXT)""",
    # generated resumes live in the DB: serverless hosts have no persistent disk
    f"""CREATE TABLE IF NOT EXISTS files (
      id {_ID}, user_id INTEGER NOT NULL, name TEXT, mime TEXT, data {_BLOB},
      created_at TEXT DEFAULT CURRENT_TIMESTAMP)""",
    "CREATE INDEX IF NOT EXISTS ix_contacts_due ON contacts(user_id, status, next_send_at)",
    "CREATE INDEX IF NOT EXISTS ix_sends_user ON sends(user_id, sent_at)",
    "CREATE INDEX IF NOT EXISTS ix_files_user ON files(user_id)",
]

_local = threading.local()
_inited = False


def _pg_conn():
    import psycopg
    from psycopg.rows import dict_row
    c = getattr(_local, "pg", None)
    if c is None or c.closed:
        c = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=True, prepare_threshold=None)
        _local.pg = c
    return c


def _sql(q: str) -> str:
    return q.replace("?", "%s") if PG else q


@contextmanager
def conn():
    if PG:
        c = _pg_conn()
        try:
            yield c
        except Exception:
            # drop a broken connection so the next call reconnects
            try:
                c.close()
            finally:
                _local.pg = None
            raise
        return
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init():
    global _inited
    if _inited:
        return
    with conn() as c:
        if not PG:
            c.execute("PRAGMA journal_mode=WAL")
        for stmt in SCHEMA:
            c.execute(stmt)
    _inited = True


def rows(sql, args=()):
    init()
    with conn() as c:
        cur = c.execute(_sql(sql), args)
        return [dict(r) for r in cur.fetchall()]


def one(sql, args=()):
    r = rows(sql, args)
    return r[0] if r else None


def execute(sql, args=()):
    """Runs a statement. For INSERTs returns the new row id."""
    init()
    with conn() as c:
        if PG and sql.lstrip().upper().startswith("INSERT") and "RETURNING" not in sql.upper():
            q = _sql(sql)
            # tables without an id column
            if any(t in sql for t in ("INTO sessions", "INTO user_jobs")):
                c.execute(q, args)
                return None
            r = c.execute(q + " RETURNING id", args).fetchone()
            return r["id"] if r else None
        cur = c.execute(_sql(sql), args)
        return getattr(cur, "lastrowid", None)


def insert_ignore(table: str, cols: dict):
    """INSERT that silently skips on a unique conflict (works on both backends)."""
    keys = ", ".join(cols)
    marks = ", ".join("?" for _ in cols)
    if PG:
        sql = f"INSERT INTO {table} ({keys}) VALUES ({marks}) ON CONFLICT DO NOTHING"
        init()
        with conn() as c:
            c.execute(_sql(sql), tuple(cols.values()))
    else:
        execute(f"INSERT OR IGNORE INTO {table} ({keys}) VALUES ({marks})", tuple(cols.values()))


# ---------- file storage ----------

def save_file(user_id: int, path, mime: str) -> str:
    from pathlib import Path
    p = Path(path)
    fid = execute("INSERT INTO files (user_id, name, mime, data) VALUES (?,?,?,?)",
                  (user_id, p.name, mime, p.read_bytes()))
    try:
        p.unlink()
    except OSError:
        pass
    return str(fid)


def get_file(user_id: int, fid) -> dict | None:
    try:
        fid = int(fid)
    except (TypeError, ValueError):
        return None
    f = one("SELECT name, mime, data FROM files WHERE id=? AND user_id=?", (fid, user_id))
    if f and isinstance(f["data"], memoryview):
        f["data"] = f["data"].tobytes()
    return f

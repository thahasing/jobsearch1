"""Email + password accounts, cookie sessions, encrypted per-user secrets."""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone

from cryptography.fernet import Fernet
from fastapi import Cookie, HTTPException

from . import db
from .config import SECRET_KEY

SESSION_DAYS = 30
EMAIL_RX = re.compile(r"^[\w.+-]+@[\w-]+(\.[\w-]+)+$")
_fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(SECRET_KEY.encode()).digest()))


def hash_pw(pw: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt${salt.hex()}${h.hex()}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        _, salt, h = stored.split("$")
        got = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(got.hex(), h)
    except Exception:
        return False


def encrypt(s: str) -> str:
    return _fernet.encrypt(s.encode()).decode() if s else ""


def decrypt(s: str) -> str:
    try:
        return _fernet.decrypt(s.encode()).decode() if s else ""
    except Exception:
        return ""


def signup(email: str, pw: str) -> int:
    email = (email or "").strip().lower()
    if not EMAIL_RX.match(email):
        raise HTTPException(400, "Enter a valid email")
    if len(pw or "") < 8:
        raise HTTPException(400, "Password must be at least 8 characters")
    if db.one("SELECT id FROM users WHERE email=?", (email,)):
        raise HTTPException(400, "An account with this email already exists")
    return db.execute("INSERT INTO users (email, pw_hash) VALUES (?,?)", (email, hash_pw(pw)))


def login(email: str, pw: str) -> int:
    u = db.one("SELECT id, pw_hash FROM users WHERE email=?", ((email or "").strip().lower(),))
    if not u or not check_pw(pw, u["pw_hash"]):
        raise HTTPException(401, "Wrong email or password")
    return u["id"]


def new_session(user_id: int) -> str:
    tok = secrets.token_urlsafe(32)
    exp = (datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)).isoformat()
    db.execute("INSERT INTO sessions (token, user_id, expires_at) VALUES (?,?,?)", (tok, user_id, exp))
    return tok


def end_session(tok: str):
    db.execute("DELETE FROM sessions WHERE token=?", (tok,))


def current_user(jp_session: str | None = Cookie(default=None)) -> dict:
    if not jp_session:
        raise HTTPException(401, "Not signed in")
    s = db.one("SELECT user_id, expires_at FROM sessions WHERE token=?", (jp_session,))
    if not s or s["expires_at"] < datetime.now(timezone.utc).isoformat():
        raise HTTPException(401, "Session expired")
    u = db.one("SELECT id, email, profile_yaml, settings_json, campaign, mail_status FROM users WHERE id=?", (s["user_id"],))
    if not u:
        raise HTTPException(401, "Not signed in")
    u["settings"] = json.loads(u.pop("settings_json") or "{}")
    return u

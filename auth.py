"""Zero-dependency PBKDF2 authentication, HMAC sessions, and localhost guards for ytFetch."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime
from typing import Any

from fastapi import Request

from config import DATA_DIR

USERS_PATH = os.path.join(DATA_DIR, "users.json")
AUTH_SECRET_PATH = os.path.join(DATA_DIR, ".auth_secret")
SESSION_COOKIE_NAME = "ytfetch_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
PBKDF2_ITERATIONS = 260_000
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
USERS_LOCK = threading.Lock()
_SECRET_LOCK = threading.Lock()


def hash_password(password: str) -> str:
    """Hash a password with a random 16-byte salt using PBKDF2-HMAC-SHA256."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2 hash in constant time."""
    if not password or not stored_hash:
        return False
    try:
        algo, iter_str, salt_hex, digest_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        iterations = int(iter_str)
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(digest_hex)
    except (ValueError, TypeError):
        return False

    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(actual, expected)


def get_auth_secret(path: str = AUTH_SECRET_PATH) -> bytes:
    """Load or generate a persistent 32-byte HMAC secret for signing session tokens."""
    with _SECRET_LOCK:
        if os.path.isfile(path):
            try:
                with open(path, "rb") as fh:
                    raw = fh.read().strip()
                if len(raw) >= 32:
                    return raw
            except OSError:
                pass
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.exists(directory):
            os.makedirs(directory, exist_ok=True)
        secret_bytes = secrets.token_hex(32).encode("ascii")
        with open(path, "wb") as fh:
            fh.write(secret_bytes)
        return secret_bytes


def _load_users_raw(path: str = USERS_PATH) -> dict[str, dict[str, Any]]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    users: dict[str, dict[str, Any]] = {}
    for uname, info in raw.items():
        if isinstance(uname, str) and isinstance(info, dict) and info.get("password_hash"):
            users[uname] = info
    return users


def _save_users_raw(users: dict[str, dict[str, Any]], path: str = USERS_PATH) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.exists(directory):
        os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(users, fh, indent=2, ensure_ascii=False)


def has_any_users(path: str = USERS_PATH) -> bool:
    """Return True if at least one user account exists."""
    with USERS_LOCK:
        return len(_load_users_raw(path)) > 0


def list_users(path: str = USERS_PATH) -> list[dict[str, str]]:
    """Return public metadata (username, created_at) for all configured users."""
    with USERS_LOCK:
        users = _load_users_raw(path)
    return [
        {"username": uname, "created_at": str(info.get("created_at") or "")}
        for uname, info in sorted(users.items(), key=lambda item: item[0].casefold())
    ]


def create_user(username: str, password: str, path: str = USERS_PATH) -> tuple[bool, str]:
    """Validate and persist a new user account."""
    uname = (username or "").strip()
    if not _USERNAME_RE.match(uname):
        return False, "Username non valido (usa 3-32 caratteri: lettere, numeri, _, ., -)."
    if not password or len(password) < 4:
        return False, "La password deve contenere almeno 4 caratteri."

    with USERS_LOCK:
        users = _load_users_raw(path)
        if any(existing.casefold() == uname.casefold() for existing in users):
            return False, f"L'utente '{uname}' esiste già."
        users[uname] = {
            "password_hash": hash_password(password),
            "created_at": datetime.now().strftime("%d/%m/%Y %H:%M"),
        }
        _save_users_raw(users, path)
    return True, f"Utente '{uname}' creato."


def delete_user(username: str, path: str = USERS_PATH) -> tuple[bool, str]:
    """Delete an existing user account."""
    uname = (username or "").strip()
    if not uname:
        return False, "Username non valido."
    with USERS_LOCK:
        users = _load_users_raw(path)
        match = next((k for k in users if k.casefold() == uname.casefold()), None)
        if match is None:
            return False, f"Utente '{uname}' non trovato."
        if len(users) <= 1:
            return False, "Non puoi eliminare l'ultimo utente rimasto."
        del users[match]
        _save_users_raw(users, path)
    return True, f"Utente '{match}' eliminato."


def authenticate_user(username: str, password: str, path: str = USERS_PATH) -> str | None:
    """Return canonical username if credentials are valid, else None."""
    uname = (username or "").strip()
    if not uname or not password:
        return None
    with USERS_LOCK:
        users = _load_users_raw(path)
        match = next((k for k in users if k.casefold() == uname.casefold()), None)
        if match is None:
            return None
        stored_hash = str(users[match].get("password_hash") or "")
    if verify_password(password, stored_hash):
        return match
    return None


def create_session_token(
    username: str,
    secret: bytes | None = None,
    ttl_seconds: int = SESSION_TTL_SECONDS,
) -> str:
    """Create an HMAC-SHA256 signed session cookie value."""
    key = secret if secret is not None else get_auth_secret()
    exp = int(time.time()) + max(60, int(ttl_seconds))
    payload = json.dumps({"u": username, "exp": exp}, separators=(",", ":")).encode("utf-8")
    b64_payload = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(key, b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64_payload}.{sig}"


def verify_session_token(
    token: str | None,
    users_path: str = USERS_PATH,
    secret: bytes | None = None,
) -> str | None:
    """Verify HMAC signature, expiration, and active user existence for a session token."""
    if not token or "." not in token:
        return None
    b64_payload, sig = token.rsplit(".", 1)
    key = secret if secret is not None else get_auth_secret()
    expected_sig = hmac.new(key, b64_payload.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        return None

    try:
        padded = b64_payload + "=" * (-len(b64_payload) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        username = str(data.get("u") or "")
        exp = int(data.get("exp") or 0)
    except Exception:
        return None

    if not username or time.time() > exp:
        return None

    with USERS_LOCK:
        users = _load_users_raw(users_path)
    return username if username in users else None


def is_localhost_request(request: Request | None) -> bool:
    """Return True strictly for direct loopback connections without proxy forwarding headers."""
    if request is None or request.client is None:
        return False
    host = (request.client.host or "").strip().lower()
    if host not in {"127.0.0.1", "::1", "localhost"}:
        return False

    proxy_headers = ("x-forwarded-for", "x-real-ip", "cf-connecting-ip", "forwarded")
    for hdr in proxy_headers:
        if request.headers.get(hdr):
            return False
    return True


def get_authenticated_user(
    request: Request | None,
    users_path: str = USERS_PATH,
    secret: bytes | None = None,
) -> str | None:
    """Extract and validate authenticated username from session cookie or Basic Auth header."""
    if request is None:
        return None

    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        user = verify_session_token(token, users_path=users_path, secret=secret)
        if user:
            return user

    auth_header = (request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
            if ":" in decoded:
                uname, pwd = decoded.split(":", 1)
                return authenticate_user(uname, pwd, path=users_path)
        except Exception:
            return None
    return None

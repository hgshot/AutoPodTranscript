"""Server-side Google Drive OAuth (offline refresh_token) helpers.

Allows one-time Google Drive authorization from the Web Console so that ALL
clients (Web Console, Chrome Extension, Mobile Shortcuts, and MCP Agent) can
automatically archive and update Google Docs without 1-hour browser token expiry.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlencode

import requests

from app.auth import get_allowed_emails

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"

DRIVE_OAUTH_SCOPES = (
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/documents",
    "openid",
    "email",
)

_STATE_TTL = 600  # 10 minutes
_cache_lock = threading.Lock()
_cached_access: dict[str, Any] = {"token": "", "expiry": 0.0, "refresh_hash": ""}


def _get_client_creds() -> tuple[str, str]:
    import os

    cid = (os.getenv("GOOGLE_OAUTH_CLIENT_ID") or "").strip()
    sec = (os.getenv("GOOGLE_OAUTH_CLIENT_SECRET") or "").strip()
    return cid, sec


def is_oauth_configured() -> bool:
    cid, sec = _get_client_creds()
    return bool(cid and sec)


def _signing_key() -> bytes:
    import os

    _, sec = _get_client_creds()
    key = sec or (os.getenv("AUTOPOD_ACCESS_TOKEN") or "").strip()
    if not key:
        raise RuntimeError("Missing GOOGLE_OAUTH_CLIENT_SECRET for OAuth state signing.")
    return key.encode("utf-8")


def build_auth_url(redirect_uri: str, login_hint: str = "") -> str:
    cid, _ = _get_client_creds()
    if not cid:
        raise RuntimeError("尚未配置 GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET。")
    ts = str(int(time.time()))
    nonce = secrets.token_urlsafe(12)
    payload = f"{ts}.{nonce}"
    sig = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    state = f"{payload}.{sig}"
    params: dict[str, str] = {
        "client_id": cid,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(DRIVE_OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    if login_hint:
        params["login_hint"] = login_hint
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def verify_state(state_token: str) -> bool:
    if not state_token:
        return False
    parts = state_token.split(".")
    if len(parts) != 3:
        return False
    ts_s, nonce, sig = parts
    if not ts_s.isdigit() or not nonce or not sig:
        return False
    age = time.time() - int(ts_s)
    if age < -30 or age > _STATE_TTL:
        return False
    try:
        expected = hmac.new(
            _signing_key(), f"{ts_s}.{nonce}".encode("utf-8"), hashlib.sha256
        ).hexdigest()[:32]
    except Exception:
        return False
    return hmac.compare_digest(sig, expected)


def exchange_code_for_tokens(code: str, redirect_uri: str, store: Any) -> dict[str, Any]:
    cid, sec = _get_client_creds()
    if not cid or not sec:
        raise RuntimeError("缺少 GOOGLE_OAUTH_CLIENT_ID / GOOGLE_OAUTH_CLIENT_SECRET。")
    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "code": code,
            "client_id": cid,
            "client_secret": sec,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        },
        timeout=20,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"换取 OAuth 令牌失败 HTTP {resp.status_code}: {resp.text[:300]}")
    tok = resp.json()
    access_token = str(tok.get("access_token") or "")
    refresh_token = str(tok.get("refresh_token") or "")
    if not access_token:
        raise RuntimeError("Google 未返回 access_token。")

    # Strictly verify account email against hardcoded allowlist before persisting!
    u_resp = requests.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    u_resp.raise_for_status()
    uinfo = u_resp.json()
    email = str(uinfo.get("email") or "").strip().lower()
    verified = bool(uinfo.get("email_verified"))
    allowed = get_allowed_emails()
    if not verified or email not in allowed:
        raise PermissionError(f"账号 {email or 'unknown'} 不在白名单内，已拒绝保存 Drive 授权。")

    if not refresh_token:
        # Fallback to existing refresh_token if Google omitted it on repeat auth
        refresh_token = str((store.get_drive_oauth() or {}).get("refresh_token") or "")
    if not refresh_token:
        raise RuntimeError("Google 未返回 refresh_token，请撤销旧授权后重试（需 consent 确认）。")

    store.set_drive_oauth(
        {
            "refresh_token": refresh_token,
            "email": email,
            "scope": str(tok.get("scope") or " ".join(DRIVE_OAUTH_SCOPES)),
            "updated_at": time.time(),
        }
    )
    expires_in = int(tok.get("expires_in") or 3600)
    rhash = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    with _cache_lock:
        _cached_access["token"] = access_token
        _cached_access["expiry"] = time.time() + max(60, expires_in - 300)
        _cached_access["refresh_hash"] = rhash
    return {"email": email, "connected": True}


def get_server_drive_access_token(store: Any) -> str:
    """Return a valid short-lived Drive access_token using stored refresh_token, or ''."""
    import os

    cid, sec = _get_client_creds()
    if not cid or not sec:
        return ""
    env_rt = (os.getenv("GOOGLE_DRIVE_REFRESH_TOKEN") or "").strip()
    saved = store.get_drive_oauth() if store is not None else {}
    refresh_token = env_rt or str((saved or {}).get("refresh_token") or "").strip()
    if not refresh_token:
        return ""

    rhash = hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()
    now = time.time()
    with _cache_lock:
        if (
            _cached_access["token"]
            and _cached_access["refresh_hash"] == rhash
            and now < _cached_access["expiry"]
        ):
            return str(_cached_access["token"])

    resp = requests.post(
        GOOGLE_TOKEN_URL,
        data={
            "client_id": cid,
            "client_secret": sec,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        },
        timeout=20,
    )
    if resp.status_code >= 400:
        if "invalid_grant" in resp.text:
            with _cache_lock:
                _cached_access["token"] = ""
                _cached_access["expiry"] = 0.0
                _cached_access["refresh_hash"] = ""
            if store is not None and not env_rt:
                try:
                    store.clear_drive_oauth()
                except Exception:
                    pass
        return ""

    tok = resp.json()
    access_token = str(tok.get("access_token") or "")
    if not access_token:
        return ""
    expires_in = int(tok.get("expires_in") or 3600)
    with _cache_lock:
        _cached_access["token"] = access_token
        _cached_access["expiry"] = now + max(60, expires_in - 300)
        _cached_access["refresh_hash"] = rhash
    return access_token


def get_drive_oauth_status(store: Any) -> dict[str, Any]:
    import os

    configured = is_oauth_configured()
    env_rt = bool((os.getenv("GOOGLE_DRIVE_REFRESH_TOKEN") or "").strip())
    saved = store.get_drive_oauth() if store is not None else {}
    has_saved = bool((saved or {}).get("refresh_token"))
    connected = bool(configured and (env_rt or has_saved))
    return {
        "configured": configured,
        "connected": connected,
        "email": str((saved or {}).get("email") or "") if connected else "",
        "updated_at": float((saved or {}).get("updated_at") or 0.0) if connected else 0.0,
    }


def disconnect_drive_oauth(store: Any) -> None:
    saved = store.get_drive_oauth() if store is not None else {}
    rt = str((saved or {}).get("refresh_token") or "").strip()
    if rt:
        try:
            requests.post(GOOGLE_REVOKE_URL, params={"token": rt}, timeout=10)
        except Exception:
            pass
    if store is not None:
        store.clear_drive_oauth()
    with _cache_lock:
        _cached_access["token"] = ""
        _cached_access["expiry"] = 0.0
        _cached_access["refresh_hash"] = ""

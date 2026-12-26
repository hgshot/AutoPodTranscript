"""Authentication helpers for AutoPodTranscript v3.

Supports two strict, fail-closed auth paths:
1. Web Console: Firebase Auth Google Sign-In ID Token verified against Firebase
   Identity Toolkit REST API, restricted to the hardcoded email allowlist
   (only hgshot@gmail.com).
2. Headless Clients (Browser Extension / MCP / Mobile Shortcuts):
   Secret Manager AUTOPOD_ACCESS_TOKEN via X-API-Key or Authorization: Bearer.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import requests
from fastapi import HTTPException, Request
from requests.adapters import HTTPAdapter

BASE_DIR = Path(__file__).resolve().parent.parent
FIREBASE_CONFIG_PATH = BASE_DIR / "firebase-applet-config.json"

# Hardcoded personal allowlist (can be overridden only for unit tests via env)
HARDCODED_ALLOWED_EMAILS = frozenset({"hgshot@gmail.com"})

_cached_fb_config: dict[str, Any] | None = None
_auth_session = requests.Session()
_auth_session.mount("https://", HTTPAdapter(pool_connections=10, pool_maxsize=20))
_token_cache_lock = threading.Lock()
_token_cache: dict[str, tuple[dict[str, Any], float]] = {}
_TOKEN_CACHE_TTL = 300.0
_TOKEN_CACHE_MAX = 128


def get_firebase_web_config() -> dict[str, Any]:
    global _cached_fb_config
    if _cached_fb_config is not None:
        return _cached_fb_config
    cfg: dict[str, Any] = {}
    if FIREBASE_CONFIG_PATH.exists():
        try:
            cfg = json.loads(FIREBASE_CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            cfg = {}
    if os.getenv("FIREBASE_API_KEY"):
        cfg.setdefault("apiKey", os.getenv("FIREBASE_API_KEY"))
    if os.getenv("FIREBASE_AUTH_DOMAIN"):
        cfg.setdefault("authDomain", os.getenv("FIREBASE_AUTH_DOMAIN"))
    if os.getenv("GCP_PROJECT_ID"):
        cfg.setdefault("projectId", os.getenv("GCP_PROJECT_ID"))
    if os.getenv("FIREBASE_APP_ID"):
        cfg.setdefault("appId", os.getenv("FIREBASE_APP_ID"))
    if os.getenv("FIRESTORE_DATABASE_ID"):
        cfg["firestoreDatabaseId"] = os.getenv("FIRESTORE_DATABASE_ID")
    _cached_fb_config = cfg
    return cfg


def get_allowed_emails() -> frozenset[str]:
    override = (os.getenv("AUTOPOD_ALLOWED_EMAILS") or "").strip()
    if override:
        return frozenset(e.strip().lower() for e in override.split(",") if e.strip())
    return HARDCODED_ALLOWED_EMAILS


def _extract_tokens(req: Request) -> tuple[str, str]:
    api_key = (req.headers.get("X-API-Key") or "").strip()
    bearer = ""
    auth = (req.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        bearer = auth[7:].strip()
    return api_key, bearer


def verify_firebase_id_token(id_token: str) -> dict[str, Any] | None:
    """Verify a Firebase ID Token via Identity Toolkit accounts:lookup (cached 5 min)."""
    fb = get_firebase_web_config()
    web_api_key = (fb.get("apiKey") or "").strip()
    if not web_api_key or not id_token or id_token.count(".") != 2:
        return None
    cache_key = hashlib.sha256(id_token.encode("utf-8")).hexdigest()
    now = time.time()
    with _token_cache_lock:
        hit = _token_cache.get(cache_key)
        if hit and now < hit[1]:
            return dict(hit[0])
    try:
        resp = _auth_session.post(
            f"https://identitytoolkit.googleapis.com/v1/accounts:lookup?key={web_api_key}",
            json={"idToken": id_token},
            timeout=10,
        )
        if resp.status_code != 200:
            return None
        users = resp.json().get("users") or []
        if not users:
            return None
        user = users[0]
        parsed = {
            "uid": user.get("localId", ""),
            "email": (user.get("email") or "").strip().lower(),
            "email_verified": bool(user.get("emailVerified")),
            "display_name": user.get("displayName", ""),
            "photo_url": user.get("photoUrl", ""),
        }
        with _token_cache_lock:
            if len(_token_cache) >= _TOKEN_CACHE_MAX:
                expired = [k for k, (_, exp) in _token_cache.items() if exp <= now]
                for k in expired:
                    _token_cache.pop(k, None)
                if len(_token_cache) >= _TOKEN_CACHE_MAX:
                    _token_cache.clear()
            _token_cache[cache_key] = (parsed, now + _TOKEN_CACHE_TTL)
        return dict(parsed)
    except Exception:
        return None


def require_auth(request: Request) -> dict[str, Any]:
    """Authenticate request via either AUTOPOD_ACCESS_TOKEN or allowlisted Google login."""
    expected = (os.getenv("AUTOPOD_ACCESS_TOKEN") or "").strip()
    fb_key = (get_firebase_web_config().get("apiKey") or "").strip()
    api_key, bearer = _extract_tokens(request)

    if not expected and not fb_key:
        raise HTTPException(
            status_code=503,
            detail="Service is locked: neither AUTOPOD_ACCESS_TOKEN nor Firebase Auth is configured.",
        )

    # 1. Check static API token (Extension / MCP / Mobile Shortcuts)
    if expected:
        for candidate in (api_key, bearer):
            if candidate and hmac.compare_digest(candidate, expected):
                return {"auth_type": "api_token", "email": "owner-token"}

    # 2. Check Firebase ID Token (Web Console Google Sign-In)
    if bearer and fb_key:
        user = verify_firebase_id_token(bearer)
        if user:
            allowed = get_allowed_emails()
            if not user["email_verified"] or user["email"] not in allowed:
                raise HTTPException(
                    status_code=403,
                    detail=f"Forbidden: account {user['email'] or 'unknown'} is not in the allowlist.",
                )
            return {"auth_type": "firebase", **user}

    raise HTTPException(
        status_code=401,
        detail="Unauthorized: valid X-API-Key or allowlisted Google Sign-In token required.",
    )

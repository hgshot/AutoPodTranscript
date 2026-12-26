"""Persistent Firestore REST store with UTF-8 chunking + local JSON test fallback.

Avoids heavy grpcio/C++ dependencies so Cloud Run minimal python313 images stay
small and fast. Splits episode transcripts into <=180 KB UTF-8 chunks inside
`episodes/{episode_id}/chunks/{i}` so multi-hour podcasts never hit Firestore's
1 MiB document size limit.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from app.auth import get_firebase_web_config
from app.resolver import normalize_podcast_url

CHUNK_MAX_BYTES = 180_000
METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
_META_LIST_TTL = 120.0
_TRANSCRIPT_CACHE_TTL = 600.0
_TRANSCRIPT_CACHE_MAX = 25
_TOPICS_CACHE_TTL = 120.0


def normalize_cache_key(url: str) -> str:
    try:
        clean = normalize_podcast_url(url)
    except Exception:
        clean = (url or "").strip()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:24]


def split_utf8_chunks(text: str, max_bytes: int = CHUNK_MAX_BYTES) -> list[str]:
    """Split a string into chunks each <= max_bytes in UTF-8 without breaking codepoints."""
    raw = text or ""
    if not raw:
        return [""]
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    for ch in raw:
        b_len = len(ch.encode("utf-8"))
        if cur and cur_bytes + b_len > max_bytes:
            chunks.append("".join(cur))
            cur = [ch]
            cur_bytes = b_len
        else:
            cur.append(ch)
            cur_bytes += b_len
    if cur:
        chunks.append("".join(cur))
    return chunks


# --- Firestore value encoders / decoders ---

def _to_fs_value(val: Any) -> dict[str, Any]:
    if val is None:
        return {"nullValue": None}
    if isinstance(val, bool):
        return {"booleanValue": val}
    if isinstance(val, int):
        return {"integerValue": str(val)}
    if isinstance(val, float):
        return {"doubleValue": val}
    if isinstance(val, str):
        return {"stringValue": val}
    if isinstance(val, list):
        return {"arrayValue": {"values": [_to_fs_value(x) for x in val]}}
    if isinstance(val, dict):
        return {"mapValue": {"fields": {k: _to_fs_value(v) for k, v in val.items()}}}
    return {"stringValue": str(val)}


def _from_fs_value(val: dict[str, Any]) -> Any:
    if "nullValue" in val:
        return None
    if "booleanValue" in val:
        return bool(val["booleanValue"])
    if "integerValue" in val:
        return int(val["integerValue"])
    if "doubleValue" in val:
        return float(val["doubleValue"])
    if "stringValue" in val:
        return val["stringValue"]
    if "arrayValue" in val:
        return [_from_fs_value(x) for x in (val["arrayValue"].get("values") or [])]
    if "mapValue" in val:
        return {k: _from_fs_value(v) for k, v in (val["mapValue"].get("fields") or {}).items()}
    return None


def _to_fs_fields(data: dict[str, Any]) -> dict[str, Any]:
    return {"fields": {k: _to_fs_value(v) for k, v in data.items()}}


def _from_fs_doc(doc: dict[str, Any]) -> dict[str, Any]:
    fields = doc.get("fields") or {}
    return {k: _from_fs_value(v) for k, v in fields.items()}


class MetadataTokenProvider:
    """Fetches & caches Cloud Run runtime service account OAuth token."""

    def __init__(self) -> None:
        self._token = ""
        self._expiry = 0.0
        self._lock = threading.Lock()
        self._session = requests.Session()

    def get_token(self) -> str:
        override = (os.getenv("GCP_ACCESS_TOKEN") or "").strip()
        if override:
            return override
        with self._lock:
            if self._token and time.time() < self._expiry - 60:
                return self._token
            resp = self._session.get(
                METADATA_TOKEN_URL,
                headers={"Metadata-Flavor": "Google"},
                timeout=3,
            )
            resp.raise_for_status()
            data = resp.json()
            self._token = data["access_token"]
            self._expiry = time.time() + int(data.get("expires_in", 3600))
            return self._token


class PodcastStore:
    """Unified persistent store (Firestore Enterprise REST on Cloud Run, local JSON in tests)."""

    def __init__(self, local_path: str | None = None, force_local: bool = False) -> None:
        self._lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._token_provider = MetadataTokenProvider()
        self._session = requests.Session()
        self._session.mount("https://", HTTPAdapter(pool_connections=10, pool_maxsize=20))
        self._meta_list_cache: tuple[list[dict[str, Any]], float] | None = None
        self._transcript_cache: OrderedDict[str, tuple[dict[str, Any], float]] = OrderedDict()
        self._topics_cache: tuple[list[str], float] | None = None

        fb = get_firebase_web_config()
        self.project_id = (os.getenv("GCP_PROJECT_ID") or fb.get("projectId") or "").strip()
        self.database_id = (os.getenv("FIRESTORE_DATABASE_ID") or fb.get("firestoreDatabaseId") or "autopod-db").strip()

        env_force_local = os.getenv("AUTOPOD_USE_LOCAL_STORE", "").lower() in {"1", "true", "yes"}
        self.use_firestore = bool(
            not force_local
            and not env_force_local
            and self.project_id
            and self._probe_firestore_auth()
        )
        self.mode = "firestore" if self.use_firestore else "local_json"

        default_path = os.getenv("AUTOPOD_DB_PATH") or "/tmp/autopod_cache.json"
        self.local_path = local_path or default_path
        self._state: dict[str, Any] = {
            "episodes": {},
            "chunks": {},
            "jobs": {},
            "settings": {"custom_topics": []},
        }
        if not self.use_firestore:
            self._load_local()

    def _probe_firestore_auth(self) -> bool:
        if os.getenv("GCP_ACCESS_TOKEN"):
            return True
        if os.getenv("K_SERVICE"):
            return True
        try:
            self._token_provider.get_token()
            return True
        except Exception:
            return False

    @property
    def _fs_base(self) -> str:
        return (
            f"https://firestore.googleapis.com/v1/projects/{self.project_id}"
            f"/databases/{self.database_id}/documents"
        )

    def _fs_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token_provider.get_token()}"}

    # --- Local JSON fallback ---

    def _load_local(self) -> None:
        if not os.path.exists(self.local_path):
            return
        try:
            with open(self.local_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._state = {
                    "episodes": dict(data.get("episodes") or {}),
                    "chunks": dict(data.get("chunks") or {}),
                    "jobs": dict(data.get("jobs") or {}),
                    "settings": dict(data.get("settings") or {"custom_topics": []}),
                }
        except Exception:
            pass

    def _persist_local(self) -> None:
        parent = os.path.dirname(self.local_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".autopod_store_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False)
            os.replace(tmp_path, self.local_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    # --- Low-level Firestore helpers ---

    def _fs_get_doc(self, path: str) -> dict[str, Any] | None:
        resp = self._session.get(f"{self._fs_base}/{path}", headers=self._fs_headers(), timeout=15)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return _from_fs_doc(resp.json())

    def _fs_put_doc(self, path: str, data: dict[str, Any]) -> None:
        resp = self._session.patch(
            f"{self._fs_base}/{path}",
            headers=self._fs_headers(),
            json=_to_fs_fields(data),
            timeout=20,
        )
        resp.raise_for_status()

    def _fs_delete_doc(self, path: str) -> None:
        resp = self._session.delete(f"{self._fs_base}/{path}", headers=self._fs_headers(), timeout=15)
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()

    def _fs_list_docs(self, collection: str, page_size: int = 200) -> list[tuple[str, dict[str, Any]]]:
        out: list[tuple[str, dict[str, Any]]] = []
        page_token = ""
        while True:
            params: dict[str, Any] = {"pageSize": min(page_size, 300)}
            if page_token:
                params["pageToken"] = page_token
            resp = self._session.get(
                f"{self._fs_base}/{collection}",
                headers=self._fs_headers(),
                params=params,
                timeout=20,
            )
            if resp.status_code == 404:
                return out
            resp.raise_for_status()
            payload = resp.json()
            for doc in payload.get("documents") or []:
                doc_id = doc.get("name", "").rsplit("/", 1)[-1]
                out.append((doc_id, _from_fs_doc(doc)))
            page_token = payload.get("nextPageToken") or ""
            if not page_token or len(out) >= 1000:
                break
        return out

    # --- Episodes API ---

    def _build_metadata_dict(
        self,
        key: str,
        record: dict[str, Any],
        existing: dict[str, Any],
        char_count: int,
        byte_count: int,
        chunk_count: int,
    ) -> dict[str, Any]:
        now = time.time()
        clean_url = (record.get("source_url") or existing.get("source_url") or "").strip()
        try:
            canonical_url = normalize_podcast_url(clean_url)
        except Exception:
            canonical_url = clean_url
        return {
            "cache_key": key,
            "source_url": clean_url,
            "canonical_url": canonical_url,
            "platform": record.get("platform", existing.get("platform", "")),
            "title": record.get("title", existing.get("title", "")),
            "podcast_title": record.get("podcast_title", existing.get("podcast_title", "")),
            "cover_url": record.get("cover_url", existing.get("cover_url", "")),
            "hosts": list(record.get("hosts") if record.get("hosts") is not None else existing.get("hosts", [])),
            "guests": list(record.get("guests") if record.get("guests") is not None else existing.get("guests", [])),
            "category": record.get("category", existing.get("category", "其他")),
            "custom_topics": list(
                record.get("custom_topics")
                if record.get("custom_topics") is not None
                else existing.get("custom_topics", [])
            ),
            "manual_topics": list(
                record.get("manual_topics")
                if record.get("manual_topics") is not None
                else existing.get("manual_topics", [])
            ),
            "provider": record.get("provider", existing.get("provider", "")),
            "model": record.get("model", existing.get("model", "")),
            "summary": record.get("summary", existing.get("summary", "")),
            "shownotes": (record.get("shownotes", existing.get("shownotes", "")) or "")[:6000],
            "duration_seconds": int(record.get("duration_seconds", existing.get("duration_seconds", 0)) or 0),
            "published_at": record.get("published_at", existing.get("published_at", "")),
            "drive_url": record.get("drive_url", existing.get("drive_url", "")),
            "doc_id": record.get("doc_id", existing.get("doc_id", "")),
            "drive_file_id": record.get("drive_file_id", existing.get("drive_file_id", "")),
            "share_token": record.get("share_token", existing.get("share_token", "")),
            "char_count": char_count,
            "byte_count": byte_count,
            "chunk_count": chunk_count,
            "created_at": float(existing.get("created_at") or now),
            "updated_at": now,
        }

    def save_transcript(self, record: dict[str, Any]) -> dict[str, Any]:
        """Save episode metadata + chunked transcript body."""
        key = record.get("cache_key") or normalize_cache_key(record["source_url"])
        transcript = record.get("transcript")
        existing = self.get_metadata(key) or {}

        if transcript is not None:
            chunks = split_utf8_chunks(transcript)
            char_count = len(transcript)
            byte_count = len(transcript.encode("utf-8"))
            chunk_count = len(chunks)
        else:
            chunks = None
            char_count = int(existing.get("char_count") or 0)
            byte_count = int(existing.get("byte_count") or 0)
            chunk_count = int(existing.get("chunk_count") or 0)

        meta = self._build_metadata_dict(key, record, existing, char_count, byte_count, chunk_count)

        if self.use_firestore:
            self._fs_put_doc(f"episodes/{key}", meta)
            if chunks is not None:
                old_count = int(existing.get("chunk_count") or 0)
                for idx, chunk_text in enumerate(chunks):
                    self._fs_put_doc(f"episodes/{key}/chunks/{idx:04d}", {"index": idx, "text": chunk_text})
                for idx in range(len(chunks), old_count):
                    self._fs_delete_doc(f"episodes/{key}/chunks/{idx:04d}")
        else:
            with self._lock:
                self._state["episodes"][key] = meta
                if chunks is not None:
                    self._state["chunks"][key] = chunks
                self._persist_local()

        out = dict(meta)
        if transcript is not None:
            out["transcript"] = transcript

        with self._cache_lock:
            self._meta_list_cache = None
            if transcript is not None:
                self._transcript_cache[key] = (dict(out), time.time() + _TRANSCRIPT_CACHE_TTL)
                self._transcript_cache.move_to_end(key)
                while len(self._transcript_cache) > _TRANSCRIPT_CACHE_MAX:
                    self._transcript_cache.popitem(last=False)
            elif key in self._transcript_cache:
                prev_doc, _ = self._transcript_cache[key]
                merged = dict(meta)
                merged["transcript"] = prev_doc.get("transcript", "")
                self._transcript_cache[key] = (merged, time.time() + _TRANSCRIPT_CACHE_TTL)
                self._transcript_cache.move_to_end(key)
        return out

    def get_metadata(self, key_or_url: str) -> dict[str, Any] | None:
        key = key_or_url if (len(key_or_url) == 24 and "://" not in key_or_url) else normalize_cache_key(key_or_url)
        if self.use_firestore:
            now = time.time()
            with self._cache_lock:
                hit = self._transcript_cache.get(key)
                if hit and now < hit[1]:
                    return {k: v for k, v in hit[0].items() if k != "transcript"}
                if self._meta_list_cache and now < self._meta_list_cache[1]:
                    for row in self._meta_list_cache[0]:
                        if row.get("cache_key") == key:
                            return dict(row)
            return self._fs_get_doc(f"episodes/{key}")
        with self._lock:
            row = self._state["episodes"].get(key)
            return dict(row) if row else None

    def get_transcript(self, key_or_url: str) -> dict[str, Any] | None:
        key = key_or_url if (len(key_or_url) == 24 and "://" not in key_or_url) else normalize_cache_key(key_or_url)
        if self.use_firestore:
            now = time.time()
            with self._cache_lock:
                hit = self._transcript_cache.get(key)
                if hit and now < hit[1]:
                    self._transcript_cache.move_to_end(key)
                    return dict(hit[0])
            # Fetch metadata and chunks in parallel to cut cross-region latency in half
            with ThreadPoolExecutor(max_workers=2) as pool:
                f_meta = pool.submit(self._fs_get_doc, f"episodes/{key}")
                f_chunks = pool.submit(self._fs_list_docs, f"episodes/{key}/chunks")
                meta = f_meta.result()
                if not meta:
                    return None
                chunk_docs = f_chunks.result()
            chunk_docs.sort(key=lambda pair: int(pair[1].get("index", 0)))
            transcript = "".join(pair[1].get("text", "") for pair in chunk_docs)
            out = dict(meta)
            out["transcript"] = transcript
            with self._cache_lock:
                self._transcript_cache[key] = (dict(out), time.time() + _TRANSCRIPT_CACHE_TTL)
                self._transcript_cache.move_to_end(key)
                while len(self._transcript_cache) > _TRANSCRIPT_CACHE_MAX:
                    self._transcript_cache.popitem(last=False)
            return out

        meta = self.get_metadata(key)
        if not meta:
            return None
        with self._lock:
            transcript = "".join(self._state["chunks"].get(key) or [])
        out = dict(meta)
        out["transcript"] = transcript
        return out

    def list_transcripts(self, limit: int = 100) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        if self.use_firestore:
            now = time.time()
            with self._cache_lock:
                if self._meta_list_cache and now < self._meta_list_cache[1]:
                    return [dict(r) for r in self._meta_list_cache[0][:safe_limit]]
            rows = [doc for _, doc in self._fs_list_docs("episodes", page_size=200)]
            rows.sort(key=lambda r: float(r.get("updated_at") or 0), reverse=True)
            with self._cache_lock:
                self._meta_list_cache = ([dict(r) for r in rows], now + _META_LIST_TTL)
            return rows[:safe_limit]
        with self._lock:
            rows = [dict(r) for r in self._state["episodes"].values()]
        rows.sort(key=lambda r: float(r.get("updated_at") or 0), reverse=True)
        return rows[:safe_limit]

    def delete_episode(self, key: str) -> bool:
        meta = self.get_metadata(key)
        if not meta:
            return False
        if self.use_firestore:
            chunk_count = int(meta.get("chunk_count") or 0)
            for idx in range(chunk_count):
                self._fs_delete_doc(f"episodes/{key}/chunks/{idx:04d}")
            self._fs_delete_doc(f"episodes/{key}")
        else:
            with self._lock:
                self._state["episodes"].pop(key, None)
                self._state["chunks"].pop(key, None)
                self._persist_local()
        with self._cache_lock:
            self._meta_list_cache = None
            self._transcript_cache.pop(key, None)
        return True

    def create_or_get_share_token(self, key: str) -> dict[str, Any] | None:
        meta = self.get_metadata(key)
        if not meta:
            return None
        token = meta.get("share_token") or secrets.token_urlsafe(18)
        if not meta.get("share_token"):
            meta["share_token"] = token
            self.save_transcript({"cache_key": key, "share_token": token})
        return {"cache_key": key, "share_token": token}

    def revoke_share_token(self, key: str) -> bool:
        meta = self.get_metadata(key)
        if not meta:
            return False
        self.save_transcript({"cache_key": key, "share_token": ""})
        return True

    def get_episode_by_share_token(self, token: str) -> dict[str, Any] | None:
        if not token or len(token) < 12:
            return None
        for row in self.list_transcripts(limit=500):
            if row.get("share_token") and row["share_token"] == token:
                return self.get_transcript(row["cache_key"])
        return None

    # --- Settings / open custom AI topics ---

    def get_custom_topics(self) -> list[str]:
        if self.use_firestore:
            now = time.time()
            with self._cache_lock:
                if self._topics_cache and now < self._topics_cache[1]:
                    return list(self._topics_cache[0])
            doc = self._fs_get_doc("settings/taxonomy")
            topics = list((doc or {}).get("custom_topics") or [])
            with self._cache_lock:
                self._topics_cache = (list(topics), now + _TOPICS_CACHE_TTL)
            return topics
        with self._lock:
            return list(self._state["settings"].get("custom_topics") or [])

    def set_custom_topics(self, topics: list[str]) -> list[str]:
        clean: list[str] = []
        seen: set[str] = set()
        for t in topics:
            s = str(t or "").strip()
            if s and s not in seen:
                clean.append(s[:40])
                seen.add(s)
        clean = clean[:50]
        payload = {"custom_topics": clean, "updated_at": time.time()}
        if self.use_firestore:
            self._fs_put_doc("settings/taxonomy", payload)
            with self._cache_lock:
                self._topics_cache = (list(clean), time.time() + _TOPICS_CACHE_TTL)
        else:
            with self._lock:
                self._state["settings"] = payload
                self._persist_local()
        return clean

    def get_drive_oauth(self) -> dict[str, Any]:
        if self.use_firestore:
            doc = self._fs_get_doc("settings/drive_oauth")
            return dict(doc or {})
        with self._lock:
            return dict(self._state["settings"].get("drive_oauth") or {})

    def set_drive_oauth(self, data: dict[str, Any]) -> None:
        payload = {
            "refresh_token": str(data.get("refresh_token") or ""),
            "email": str(data.get("email") or ""),
            "scope": str(data.get("scope") or ""),
            "updated_at": float(data.get("updated_at") or time.time()),
        }
        if self.use_firestore:
            self._fs_put_doc("settings/drive_oauth", payload)
        else:
            with self._lock:
                self._state["settings"]["drive_oauth"] = payload
                self._persist_local()

    def clear_drive_oauth(self) -> None:
        if self.use_firestore:
            self._fs_delete_doc("settings/drive_oauth")
        else:
            with self._lock:
                self._state["settings"].pop("drive_oauth", None)
                self._persist_local()

    # --- Jobs API (with real 5-step progress) ---

    def create_job(self, job_id: str, source_url: str, provider: str = "auto") -> dict[str, Any]:
        now = time.time()
        job = {
            "job_id": job_id,
            "source_url": source_url.strip(),
            "status": "queued",
            "stage": "queued",
            "progress": 5,
            "detail": "任务已创建，等待开始...",
            "provider": provider,
            "cache_key": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        if self.use_firestore:
            self._fs_put_doc(f"jobs/{job_id}", job)
        else:
            with self._lock:
                self._state["jobs"][job_id] = job
                self._persist_local()
        return dict(job)

    def update_job(
        self,
        job_id: str,
        status: str | None = None,
        stage: str | None = None,
        progress: int | None = None,
        detail: str | None = None,
        cache_key: str | None = None,
        error: str | None = None,
    ) -> None:
        job = self.get_job(job_id)
        if not job:
            return
        if status is not None:
            job["status"] = status
        if stage is not None:
            job["stage"] = stage
        if progress is not None:
            job["progress"] = int(progress)
        if detail is not None:
            job["detail"] = detail
        if cache_key is not None:
            job["cache_key"] = cache_key
        if error is not None:
            job["error"] = error
        job["updated_at"] = time.time()
        if self.use_firestore:
            self._fs_put_doc(f"jobs/{job_id}", job)
        else:
            with self._lock:
                self._state["jobs"][job_id] = job
                self._persist_local()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        if self.use_firestore:
            return self._fs_get_doc(f"jobs/{job_id}")
        with self._lock:
            job = self._state["jobs"].get(job_id)
            return dict(job) if job else None

    def find_active_job_for_url(self, canonical_url: str) -> dict[str, Any] | None:
        """Deduplicate concurrent requests for the same episode."""
        cutoff = time.time() - 600
        if self.use_firestore:
            jobs = [doc for _, doc in self._fs_list_docs("jobs", page_size=50)]
        else:
            with self._lock:
                jobs = [dict(j) for j in self._state["jobs"].values()]
        for job in jobs:
            if (
                job.get("status") in ("queued", "processing")
                and float(job.get("updated_at") or 0) > cutoff
                and normalize_cache_key(job.get("source_url", "")) == normalize_cache_key(canonical_url)
            ):
                return job
        return None

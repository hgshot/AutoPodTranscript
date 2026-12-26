"""Lightweight zero-dependency JSON file cache for processed podcasts and async jobs.

Uses atomic file writes and an in-process lock so it runs cleanly on minimal
Cloud Run Python base images without requiring libsqlite3.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from typing import Any


def normalize_cache_key(url: str) -> str:
    clean = (url or "").strip()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()[:24]


class PodcastCache:
    def __init__(self, db_path: str | None = None) -> None:
        default_path = os.getenv("AUTOPOD_DB_PATH") or "/tmp/autopod_cache.json"
        self.db_path = db_path or default_path
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.Lock()
        self._state: dict[str, dict[str, Any]] = {"transcripts": {}, "jobs": {}}
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.db_path):
            return
        try:
            with open(self.db_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._state = {
                    "transcripts": dict(data.get("transcripts") or {}),
                    "jobs": dict(data.get("jobs") or {}),
                }
        except Exception:
            self._state = {"transcripts": {}, "jobs": {}}

    def _persist(self) -> None:
        parent = os.path.dirname(self.db_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".autopod_cache_", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False)
            os.replace(tmp_path, self.db_path)
        except Exception:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            raise

    def get_transcript(self, source_url: str) -> dict[str, Any] | None:
        key = normalize_cache_key(source_url)
        with self._lock:
            row = self._state["transcripts"].get(key)
            return dict(row) if row else None

    def save_transcript(self, record: dict[str, Any]) -> dict[str, Any]:
        key = normalize_cache_key(record["source_url"])
        now = time.time()
        with self._lock:
            existing = self._state["transcripts"].get(key) or {}
            payload = {
                "cache_key": key,
                "source_url": record["source_url"].strip(),
                "platform": record.get("platform", ""),
                "title": record.get("title", ""),
                "podcast_title": record.get("podcast_title", ""),
                "provider": record.get("provider", ""),
                "model": record.get("model", ""),
                "summary": record.get("summary", ""),
                "transcript": record.get("transcript", ""),
                "markdown": record.get("markdown", ""),
                "shownotes": record.get("shownotes", ""),
                "duration_seconds": int(record.get("duration_seconds") or 0),
                "published_at": record.get("published_at", ""),
                "drive_url": record.get("drive_url") or existing.get("drive_url", ""),
                "drive_file_id": record.get("drive_file_id") or existing.get("drive_file_id", ""),
                "created_at": existing.get("created_at", now),
                "updated_at": now,
            }
            self._state["transcripts"][key] = payload
            self._persist()
            return dict(payload)

    def list_transcripts(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = sorted(
                self._state["transcripts"].values(),
                key=lambda r: float(r.get("updated_at") or 0),
                reverse=True,
            )[:safe_limit]
            keys = (
                "cache_key",
                "source_url",
                "platform",
                "title",
                "podcast_title",
                "provider",
                "model",
                "duration_seconds",
                "published_at",
                "drive_url",
                "drive_file_id",
                "created_at",
                "updated_at",
            )
            return [{k: r.get(k) for k in keys} for r in rows]

    def create_job(self, job_id: str, source_url: str, provider: str = "auto") -> dict[str, Any]:
        now = time.time()
        job = {
            "job_id": job_id,
            "source_url": source_url.strip(),
            "status": "queued",
            "provider": provider,
            "cache_key": "",
            "error": "",
            "created_at": now,
            "updated_at": now,
        }
        with self._lock:
            self._state["jobs"][job_id] = job
            self._persist()
        return {
            "job_id": job_id,
            "source_url": job["source_url"],
            "status": "queued",
            "provider": provider,
        }

    def update_job(
        self,
        job_id: str,
        status: str,
        cache_key: str = "",
        error: str = "",
    ) -> None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            if not job:
                return
            job["status"] = status
            job["cache_key"] = cache_key
            job["error"] = error
            job["updated_at"] = time.time()
            self._persist()

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            job = self._state["jobs"].get(job_id)
            return dict(job) if job else None

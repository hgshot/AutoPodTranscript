"""Google Drive / Google Docs backup helpers for transcripts.

Supports two safe modes:
1. Forwarding a client-side Google OAuth bearer token (browser extension / web UI)
   with least-privilege scope (drive.file + documents).
2. Local CLI mode reusing an existing token.json file if present.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import requests

DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart"
DOCS_API_BASE = "https://docs.googleapis.com/v1/documents"


def _safe_doc_title(title: str) -> str:
    clean = re.sub(r"\s+", " ", (title or "Podcast Transcript").strip())
    return clean[:120]


def upload_markdown_to_drive(
    access_token: str,
    title: str,
    markdown: str,
    folder_id: str | None = None,
    as_google_doc: bool = True,
) -> dict[str, Any]:
    """Upload transcript Markdown to Google Drive (optionally converted to Google Doc)."""
    if not access_token:
        raise ValueError("缺少 Google OAuth access_token，无法写入 Google Drive。")

    target_folder = (folder_id or os.getenv("DRIVE_FOLDER_ID") or "").strip()
    metadata: dict[str, Any] = {
        "name": _safe_doc_title(title) if as_google_doc else f"{_safe_doc_title(title)}.md",
    }
    if target_folder:
        metadata["parents"] = [target_folder]
    if as_google_doc:
        metadata["mimeType"] = "application/vnd.google-apps.document"

    boundary = "autopod_transcript_boundary_2026"
    body_bytes = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
        f"--{boundary}\r\n"
        "Content-Type: text/plain; charset=UTF-8\r\n\r\n"
        f"{markdown}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": f"multipart/related; boundary={boundary}",
    }
    resp = requests.post(
        DRIVE_UPLOAD_URL + "&fields=id,name,webViewLink",
        headers=headers,
        data=body_bytes,
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    file_id = data.get("id", "")
    view_link = data.get("webViewLink") or (
        f"https://docs.google.com/document/d/{file_id}/edit"
        if as_google_doc and file_id
        else f"https://drive.google.com/file/d/{file_id}/view"
    )
    return {
        "file_id": file_id,
        "name": data.get("name", metadata["name"]),
        "url": view_link,
        "as_google_doc": as_google_doc,
    }


def load_local_token_if_available(token_path: str = "token.json") -> str | None:
    """Optional helper for local CLI reuse of an existing authorized token.json."""
    if not os.path.exists(token_path):
        return None
    try:
        from google.auth.transport.requests import Request as AuthRequest
        from google.oauth2.credentials import Credentials

        creds = Credentials.from_authorized_user_file(
            token_path,
            scopes=["https://www.googleapis.com/auth/drive.file"],
        )
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(AuthRequest())
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        return creds.token if creds and creds.valid else None
    except Exception:
        return None

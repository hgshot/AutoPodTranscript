"""Google Drive / Google Docs sync helpers (Option B: user OAuth token from console).

Features:
- Creates/reuses `播客文字稿/<节目名称>` folder using least-privilege `drive.file`
- Creates a nicely formatted Google Doc from episode HTML/Markdown
- Updates an EXISTING Google Doc in place (same doc_id & URL!) when edited in the workbench
- Pulls plain text back from Google Doc on manual sync request
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import requests

DRIVE_FILES_URL = "https://www.googleapis.com/drive/v3/files"
DRIVE_UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"


def _safe_name(name: str, fallback: str = "Untitled") -> str:
    clean = re.sub(r"\s+", " ", (name or fallback).strip())
    return clean[:120]


def _markdown_to_simple_html(title: str, markdown: str) -> str:
    """Convert podcast Markdown cleanly into HTML so Google Docs imports structure well."""
    import html as html_lib

    lines = (markdown or "").splitlines()
    parts = [
        '<html><head><meta charset="utf-8"><style>'
        'body{font-family:Arial,"Noto Sans SC",sans-serif;line-height:1.6;color:#202124;}'
        'h1{font-size:20px;margin-bottom:8px;}h2{font-size:16px;margin-top:20px;border-bottom:1px solid #ddd;padding-bottom:4px;}'
        'li{margin:4px 0;}p{margin:6px 0;}'
        '</style></head><body>'
    ]
    in_list = False
    for raw in lines:
        line = raw.strip()
        if not line:
            if in_list:
                parts.append("</ul>")
                in_list = False
            continue
        escaped = html_lib.escape(line)
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        if line.startswith("# "):
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<h1>{html_lib.escape(line[2:].strip())}</h1>")
        elif line.startswith("## "):
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<h2>{html_lib.escape(line[3:].strip())}</h2>")
        elif line.startswith("### "):
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<h3>{html_lib.escape(line[4:].strip())}</h3>")
        elif line.startswith("- ") or line.startswith("* "):
            if not in_list:
                parts.append("<ul>")
                in_list = True
            item = html_lib.escape(line[2:].strip())
            item = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", item)
            parts.append(f"<li>{item}</li>")
        else:
            if in_list:
                parts.append("</ul>")
                in_list = False
            parts.append(f"<p>{escaped}</p>")
    if in_list:
        parts.append("</ul>")
    parts.append("</body></html>")
    return "\n".join(parts)


ROOT_FOLDER_NAME = "播客文字稿"


def _escape_drive_query(val: str) -> str:
    return val.replace("\\", "\\\\").replace("'", "\\'")


def _find_or_create_folder(
    access_token: str,
    folder_name: str,
    parent_id: str | None = None,
    in_root: bool = False,
) -> str:
    clean_name = _safe_name(folder_name, ROOT_FOLDER_NAME)
    safe = _escape_drive_query(clean_name)
    q_parts = [
        f"name = '{safe}'",
        "mimeType = 'application/vnd.google-apps.folder'",
        "trashed = false",
    ]
    if parent_id:
        q_parts.append(f"'{parent_id}' in parents")
    elif in_root:
        q_parts.append("'root' in parents")
    headers = {"Authorization": f"Bearer {access_token}"}
    resp = requests.get(
        DRIVE_FILES_URL,
        headers=headers,
        params={"q": " and ".join(q_parts), "fields": "files(id,name)", "pageSize": 1},
        timeout=20,
    )
    resp.raise_for_status()
    files = resp.json().get("files") or []
    if files:
        return files[0]["id"]

    meta: dict[str, Any] = {
        "name": clean_name,
        "mimeType": "application/vnd.google-apps.folder",
    }
    if parent_id:
        meta["parents"] = [parent_id]
    create_resp = requests.post(
        DRIVE_FILES_URL,
        headers={**headers, "Content-Type": "application/json"},
        json=meta,
        timeout=20,
    )
    create_resp.raise_for_status()
    return create_resp.json()["id"]


def _ensure_doc_in_folder(access_token: str, doc_id: str, target_folder: str) -> None:
    """Move an existing Google Doc into 播客文字稿/<节目名称>/ if it is elsewhere."""
    headers = {"Authorization": f"Bearer {access_token}"}
    meta_resp = requests.get(
        f"{DRIVE_FILES_URL}/{doc_id}",
        headers=headers,
        params={"fields": "parents"},
        timeout=20,
    )
    if meta_resp.status_code != 200:
        return
    parents = meta_resp.json().get("parents") or []
    if parents == [target_folder]:
        return
    params: dict[str, str] = {"addParents": target_folder}
    old_parents = [p for p in parents if p != target_folder]
    if old_parents:
        params["removeParents"] = ",".join(old_parents)
    requests.patch(
        f"{DRIVE_FILES_URL}/{doc_id}",
        headers=headers,
        params=params,
        timeout=20,
    )


def _resolve_target_folder(
    access_token: str,
    podcast_title: str,
    folder_id: str | None = None,
) -> str:
    root_folder = (folder_id or os.getenv("DRIVE_FOLDER_ID") or "").strip()
    if not root_folder:
        root_folder = _find_or_create_folder(access_token, ROOT_FOLDER_NAME, in_root=True)
    show_folder_name = _safe_name(podcast_title, "未分类节目")
    return _find_or_create_folder(access_token, show_folder_name, parent_id=root_folder)


def sync_episode_to_google_doc(
    access_token: str,
    title: str,
    markdown: str,
    podcast_title: str = "",
    existing_doc_id: str = "",
    folder_id: str | None = None,
) -> dict[str, Any]:
    """Create or update (in-place!) a formatted Google Doc inside 播客文字稿/<节目名称>/."""
    if not access_token:
        raise ValueError("缺少 Google OAuth access_token，请在控制台完成 Google Drive 授权。")

    html_content = _markdown_to_simple_html(title, markdown)
    safe_title = _safe_name(title, "Podcast Transcript")
    target_folder = _resolve_target_folder(access_token, podcast_title, folder_id=folder_id)

    # Update existing Google Doc in place so its URL never changes!
    if existing_doc_id:
        patch_resp = requests.patch(
            f"{DRIVE_UPLOAD_URL}/{existing_doc_id}?uploadType=media&fields=id,name,webViewLink",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "text/html; charset=UTF-8",
            },
            data=html_content.encode("utf-8"),
            timeout=60,
        )
        if patch_resp.status_code == 200:
            _ensure_doc_in_folder(access_token, existing_doc_id, target_folder)
            data = patch_resp.json()
            fid = data.get("id") or existing_doc_id
            return {
                "doc_id": fid,
                "file_id": fid,
                "name": data.get("name", safe_title),
                "url": data.get("webViewLink") or f"https://docs.google.com/document/d/{fid}/edit",
                "folder_path": f"{ROOT_FOLDER_NAME}/{_safe_name(podcast_title, '未分类节目')}",
                "updated": True,
            }
        if patch_resp.status_code not in (404,):
            patch_resp.raise_for_status()

    metadata = {
        "name": safe_title,
        "mimeType": "application/vnd.google-apps.document",
        "parents": [target_folder],
    }
    boundary = "autopod_doc_boundary_v3"
    body_bytes = (
        f"--{boundary}\r\n"
        "Content-Type: application/json; charset=UTF-8\r\n\r\n"
        f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
        f"--{boundary}\r\n"
        "Content-Type: text/html; charset=UTF-8\r\n\r\n"
        f"{html_content}\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")

    resp = requests.post(
        f"{DRIVE_UPLOAD_URL}?uploadType=multipart&fields=id,name,webViewLink",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": f"multipart/related; boundary={boundary}",
        },
        data=body_bytes,
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    fid = data["id"]
    return {
        "doc_id": fid,
        "file_id": fid,
        "name": data.get("name", safe_title),
        "url": data.get("webViewLink") or f"https://docs.google.com/document/d/{fid}/edit",
        "folder_path": f"{ROOT_FOLDER_NAME}/{_safe_name(podcast_title, '未分类节目')}",
        "updated": False,
    }


def pull_text_from_google_doc(access_token: str, doc_id: str) -> str:
    """Export plain text from an existing Google Doc back to the workbench."""
    if not access_token or not doc_id:
        raise ValueError("缺少 access_token 或 doc_id。")
    resp = requests.get(
        f"{DRIVE_FILES_URL}/{doc_id}/export",
        headers={"Authorization": f"Bearer {access_token}"},
        params={"mimeType": "text/plain"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.text.lstrip("\ufeff").strip()


# Backwards-compatible wrapper used by service.py
def upload_markdown_to_drive(
    access_token: str,
    title: str,
    markdown: str,
    folder_id: str | None = None,
    as_google_doc: bool = True,
    podcast_title: str = "",
    existing_doc_id: str = "",
) -> dict[str, Any]:
    res = sync_episode_to_google_doc(
        access_token=access_token,
        title=title,
        markdown=markdown,
        podcast_title=podcast_title,
        existing_doc_id=existing_doc_id,
        folder_id=folder_id,
    )
    res["as_google_doc"] = as_google_doc
    return res

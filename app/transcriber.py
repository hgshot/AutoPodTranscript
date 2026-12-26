"""Dual free-tier transcription / audio understanding backends.

Supports:
1. Google AI Studio (Gemini API REST) — handles long audio natively via File API
   and generates structured summary + transcript in one pass.
2. Groq Whisper API (whisper-large-v3-turbo) — ultra-fast verbatim transcription
   (25 MB upload limit on free tier; auto-fallback to Gemini when exceeded).
"""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import requests

from app.resolver import HEADERS, PodcastEpisode

GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MAX_BYTES = 24 * 1024 * 1024  # Safe margin below Groq's 25 MB limit

MIME_MAP = {
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".aac": "audio/aac",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
}


@dataclass
class TranscriptResult:
    provider: str
    model: str
    transcript: str
    summary: str = ""


def _guess_mime_and_ext(audio_url: str, content_type: str = "") -> tuple[str, str]:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("audio/"):
        ext = next((k for k, v in MIME_MAP.items() if v == ct), ".mp3")
        return ct, ext
    path = urlparse(audio_url).path
    _, ext = os.path.splitext(path)
    ext = ext.lower() if ext.lower() in MIME_MAP else ".mp3"
    return MIME_MAP[ext], ext


def download_audio_temp(audio_url: str, timeout: int = 120) -> tuple[str, str, int]:
    """Download remote audio to a temporary file. Caller must delete the file."""
    with requests.get(audio_url, stream=True, headers=HEADERS, timeout=timeout) as resp:
        resp.raise_for_status()
        mime_type, ext = _guess_mime_and_ext(audio_url, resp.headers.get("Content-Type", ""))
        fd, temp_path = tempfile.mkstemp(prefix="autopod_", suffix=ext)
        total = 0
        try:
            with os.fdopen(fd, "wb") as f:
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        f.write(chunk)
                        total += len(chunk)
        except Exception:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise
    return temp_path, mime_type, total


def _gemini_upload_file(api_key: str, filepath: str, mime_type: str, display_name: str) -> dict[str, Any]:
    file_size = os.path.getsize(filepath)
    start_url = f"{GEMINI_API_BASE}/upload/v1beta/files"
    headers = {
        "x-goog-api-key": api_key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(file_size),
        "X-Goog-Upload-Header-Content-Type": mime_type,
        "Content-Type": "application/json",
    }
    init_resp = requests.post(
        start_url,
        headers=headers,
        json={"file": {"display_name": display_name[:120]}},
        timeout=60,
    )
    init_resp.raise_for_status()
    upload_url = init_resp.headers.get("X-Goog-Upload-URL")
    if not upload_url:
        raise RuntimeError("Gemini File API 未返回上传地址。")

    with open(filepath, "rb") as f:
        upload_resp = requests.post(
            upload_url,
            headers={
                "Content-Length": str(file_size),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            },
            data=f,
            timeout=300,
        )
    upload_resp.raise_for_status()
    file_info = upload_resp.json().get("file") or {}

    # Poll briefly until file state is ACTIVE
    name = file_info.get("name", "")
    state = file_info.get("state", "ACTIVE")
    deadline = time.time() + 180
    while state == "PROCESSING" and time.time() < deadline:
        time.sleep(3)
        poll = requests.get(
            f"{GEMINI_API_BASE}/v1beta/{name}",
            headers={"x-goog-api-key": api_key},
            timeout=30,
        )
        poll.raise_for_status()
        file_info = poll.json()
        state = file_info.get("state", "")
    if state and state != "ACTIVE":
        raise RuntimeError(f"Gemini 文件处理状态异常: {state}")
    return file_info


def _gemini_delete_file(api_key: str, file_name: str) -> None:
    if not file_name:
        return
    try:
        requests.delete(
            f"{GEMINI_API_BASE}/v1beta/{file_name}",
            headers={"x-goog-api-key": api_key},
            timeout=15,
        )
    except Exception:
        pass


def transcribe_with_gemini(
    filepath: str,
    mime_type: str,
    episode: PodcastEpisode,
    api_key: str | None = None,
    model: str | None = None,
) -> TranscriptResult:
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("未配置 GEMINI_API_KEY，无法使用 Google AI Studio 后端。")
    model_name = (model or os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    fallback_models = [model_name]
    if "gemini-flash-latest" not in fallback_models:
        fallback_models.append("gemini-flash-latest")

    uploaded = _gemini_upload_file(key, filepath, mime_type, episode.title)
    file_uri = uploaded.get("uri", "")
    file_name = uploaded.get("name", "")
    try:
        prompt = (
            f"你是一位专业的播客整理助手。请根据这段音频（节目：《{episode.podcast_title or '未知播客'}》，"
            f"单集：《{episode.title}》），输出以下两个部分，使用清晰的 Markdown：\n\n"
            "## 核心摘要与关键观点\n"
            "- 用 3~5 句话概括本期主题与结论\n"
            "- 列出最重要的 5~8 个观点或金句（尽量附带大致时间点 [MM:SS]）\n\n"
            "## 整理文稿\n"
            "按话题分段并尽量保留对话/论述细节、标注时间点与说话人切换，忠实于原音频内容，不要编造。"
        )
        payload: dict[str, Any] | None = None
        used_model = model_name
        last_err: Exception | None = None
        for candidate_model in fallback_models:
            gen_url = f"{GEMINI_API_BASE}/v1beta/models/{candidate_model}:generateContent"
            resp = requests.post(
                gen_url,
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json={
                    "contents": [
                        {
                            "parts": [
                                {"file_data": {"mime_type": mime_type, "file_uri": file_uri}},
                                {"text": prompt},
                            ]
                        }
                    ],
                    "generationConfig": {"temperature": 0.2},
                },
                timeout=300,
            )
            if resp.status_code == 404:
                last_err = RuntimeError(f"模型 {candidate_model} 返回 404: {resp.text[:300]}")
                continue
            resp.raise_for_status()
            payload = resp.json()
            used_model = candidate_model
            break

        if payload is None:
            raise last_err or RuntimeError("未找到可用的 Gemini 模型。")

        candidates = payload.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini 未返回内容: {payload}")
        parts = (candidates[0].get("content") or {}).get("parts") or []
        full_text = "\n".join(
            p.get("text", "") for p in parts if not p.get("thought") and p.get("text")
        ).strip()

        summary = ""
        transcript = full_text
        if "## 整理文稿" in full_text:
            head, tail = full_text.split("## 整理文稿", 1)
            summary = head.strip()
            transcript = ("## 整理文稿" + tail).strip()

        return TranscriptResult(
            provider="gemini",
            model=used_model,
            transcript=transcript,
            summary=summary,
        )
    finally:
        _gemini_delete_file(key, file_name)


def transcribe_with_groq(
    filepath: str,
    mime_type: str,
    episode: PodcastEpisode,
    api_key: str | None = None,
    model: str | None = None,
    language: str | None = None,
) -> TranscriptResult:
    key = (api_key or os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("未配置 GROQ_API_KEY，无法使用 Groq Whisper 后端。")
    file_size = os.path.getsize(filepath)
    if file_size > GROQ_MAX_BYTES:
        raise ValueError(
            f"音频体积 {file_size / (1024 * 1024):.1f} MB 超过 Groq 免费层 25 MB 上限。"
        )
    model_name = (model or os.getenv("GROQ_WHISPER_MODEL") or "whisper-large-v3-turbo").strip()
    data: dict[str, Any] = {
        "model": model_name,
        "response_format": "verbose_json",
    }
    lang = (language or os.getenv("TRANSCRIBE_LANGUAGE") or "").strip()
    if lang:
        data["language"] = lang

    filename = os.path.basename(filepath)
    with open(filepath, "rb") as f:
        resp = requests.post(
            GROQ_TRANSCRIPTION_URL,
            headers={"Authorization": f"Bearer {key}"},
            files={"file": (filename, f, mime_type)},
            data=data,
            timeout=240,
        )
    resp.raise_for_status()
    payload = resp.json()

    segments = payload.get("segments") or []
    if segments:
        lines = []
        for seg in segments:
            sec = int(seg.get("start") or 0)
            mm, ss = divmod(sec, 60)
            text = (seg.get("text") or "").strip()
            if text:
                lines.append(f"[{mm:02d}:{ss:02d}] {text}")
        transcript = "\n".join(lines)
    else:
        transcript = (payload.get("text") or "").strip()

    return TranscriptResult(
        provider="groq",
        model=model_name,
        transcript=transcript,
        summary="",
    )


def transcribe_episode(
    episode: PodcastEpisode,
    provider: str = "auto",
    gemini_api_key: str | None = None,
    groq_api_key: str | None = None,
) -> TranscriptResult:
    """Download episode audio once and transcribe via Gemini, Groq, or auto-fallback."""
    if not episode.audio_url:
        raise ValueError("该单集没有可用的音频直链。")

    g_key = (gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    q_key = (groq_api_key or os.getenv("GROQ_API_KEY") or "").strip()
    if not g_key and not q_key:
        raise RuntimeError(
            "未配置任何转录 API Key。请设置 GEMINI_API_KEY（Google AI Studio）或 GROQ_API_KEY（Groq Whisper）。"
        )

    temp_path, mime_type, file_size = download_audio_temp(episode.audio_url)
    try:
        choice = (provider or "auto").strip().lower()
        if choice == "gemini":
            return transcribe_with_gemini(temp_path, mime_type, episode, api_key=g_key)
        if choice == "groq":
            return transcribe_with_groq(temp_path, mime_type, episode, api_key=q_key)

        # Auto strategy: prefer Groq for fast verbatim transcripts when <=24MB,
        # otherwise use Gemini native audio (supports multi-hour episodes).
        attempts: list[str] = []
        errors: list[str] = []
        order = (
            ["groq", "gemini"]
            if (q_key and file_size <= GROQ_MAX_BYTES)
            else ["gemini", "groq"]
        )
        for name in order:
            if name == "groq" and q_key and file_size <= GROQ_MAX_BYTES:
                attempts.append("groq")
                try:
                    return transcribe_with_groq(temp_path, mime_type, episode, api_key=q_key)
                except Exception as exc:
                    errors.append(f"Groq 失败: {exc}")
            elif name == "gemini" and g_key:
                attempts.append("gemini")
                try:
                    return transcribe_with_gemini(temp_path, mime_type, episode, api_key=g_key)
                except Exception as exc:
                    errors.append(f"Gemini 失败: {exc}")

        raise RuntimeError(
            f"所有可用转录后端均失败 ({', '.join(attempts) or 'none'}): {' | '.join(errors)}"
        )
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def format_markdown(episode: PodcastEpisode, result: TranscriptResult) -> str:
    """Render standardized Markdown suitable for Google Docs, MCP, and Gemini App."""
    lines = [
        f"# {episode.title}",
        "",
        f"- **播客**: {episode.podcast_title or '未知'}",
        f"- **平台**: {episode.platform}",
        f"- **原链接**: {episode.source_url}",
    ]
    if episode.published_at:
        lines.append(f"- **发布时间**: {episode.published_at}")
    if episode.duration_seconds:
        mins, secs = divmod(episode.duration_seconds, 60)
        lines.append(f"- **时长**: {mins}:{secs:02d}")
    lines.append(f"- **转录引擎**: {result.provider} ({result.model})")
    lines.append("")

    if result.summary:
        lines.append(result.summary)
        lines.append("")
    if episode.shownotes:
        lines.append("## Shownotes")
        lines.append("")
        lines.append(episode.shownotes[:4000])
        lines.append("")
    lines.append("## 逐字稿")
    lines.append("")
    lines.append(result.transcript)
    return "\n".join(lines).strip() + "\n"

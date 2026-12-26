"""Dual free-tier transcription + AI metadata/topic classification backends.

Supports:
1. Google AI Studio (Gemini API REST, default gemini-3.5-flash-lite with 404
   fallback to gemini-flash-latest) — handles long audio natively via File API.
2. Groq Whisper API (whisper-large-v3-turbo) — fast verbatim transcription
   (<=24 MB free tier; auto-fallback to Gemini when exceeded).
3. Structured metadata & open custom topic classification (cheap text-only call
   using title + podcast + summary, never re-sending 160K full transcripts).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlparse

import requests

from app.resolver import HEADERS, XIAOYUZHOU_CATEGORIES, PodcastEpisode

GEMINI_API_BASE = "https://generativelanguage.googleapis.com"
GROQ_TRANSCRIPTION_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MAX_BYTES = 24 * 1024 * 1024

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

ProgressCB = Callable[[str, int, str], None]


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


def download_audio_temp(
    audio_url: str,
    timeout: int = 180,
    progress_cb: ProgressCB | None = None,
) -> tuple[str, str, int]:
    """Stream remote audio to a temp file without exhausting container RAM."""
    with requests.get(audio_url, stream=True, headers=HEADERS, timeout=timeout) as resp:
        resp.raise_for_status()
        mime_type, ext = _guess_mime_and_ext(audio_url, resp.headers.get("Content-Type", ""))
        expected = int(resp.headers.get("Content-Length") or 0)
        fd, temp_path = tempfile.mkstemp(prefix="autopod_", suffix=ext)
        total = 0
        last_report = 0.0
        try:
            with os.fdopen(fd, "wb") as f:
                for chunk in resp.iter_content(chunk_size=128 * 1024):
                    if chunk:
                        f.write(chunk)
                        total += len(chunk)
                        if progress_cb and (time.time() - last_report > 1.5):
                            mb = total / (1024 * 1024)
                            pct = 20 + min(15, int(15 * total / expected)) if expected > 0 else 28
                            progress_cb("downloading", pct, f"已下载音频 {mb:.1f} MB...")
                            last_report = time.time()
        except Exception:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            raise
    if progress_cb:
        progress_cb("downloaded", 35, f"音频下载完成 ({total / (1024 * 1024):.1f} MB)")
    return temp_path, mime_type, total


def _gemini_models(model: str | None = None) -> list[str]:
    primary = (model or os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    models = [primary]
    if "gemini-flash-latest" not in models:
        models.append("gemini-flash-latest")
    return models


def _gemini_generate_content(
    api_key: str,
    parts: list[dict[str, Any]],
    model: str | None = None,
    temperature: float = 0.2,
    response_mime_type: str | None = None,
    timeout: int = 300,
) -> tuple[str, str]:
    gen_cfg: dict[str, Any] = {"temperature": temperature}
    if response_mime_type:
        gen_cfg["responseMimeType"] = response_mime_type

    last_err: Exception | None = None
    for candidate in _gemini_models(model):
        gen_url = f"{GEMINI_API_BASE}/v1beta/models/{candidate}:generateContent"
        resp = requests.post(
            gen_url,
            headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
            json={"contents": [{"parts": parts}], "generationConfig": gen_cfg},
            timeout=timeout,
        )
        if resp.status_code == 404:
            last_err = RuntimeError(f"模型 {candidate} 返回 404: {resp.text[:300]}")
            continue
        resp.raise_for_status()
        payload = resp.json()
        candidates = payload.get("candidates") or []
        if not candidates:
            raise RuntimeError(f"Gemini 未返回内容: {payload}")
        out_parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "\n".join(
            p.get("text", "") for p in out_parts if not p.get("thought") and p.get("text")
        ).strip()
        return text, candidate

    raise last_err or RuntimeError("未找到可用的 Gemini 模型。")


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
    progress_cb: ProgressCB | None = None,
) -> TranscriptResult:
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("未配置 GEMINI_API_KEY，无法使用 Google AI Studio 后端。")

    if progress_cb:
        progress_cb("transcribing", 45, "正在上传音频到 Gemini File API...")
    uploaded = _gemini_upload_file(key, filepath, mime_type, episode.title)
    file_uri = uploaded.get("uri", "")
    file_name = uploaded.get("name", "")
    try:
        if progress_cb:
            progress_cb("transcribing", 60, "Gemini 正在听写音频并生成摘要与文稿...")
        prompt = (
            f"你是一位专业的播客整理助手。请根据这段音频（节目：《{episode.podcast_title or '未知播客'}》，"
            f"单集：《{episode.title}》），输出以下两个部分，使用清晰的 Markdown：\n\n"
            "## 核心摘要与关键观点\n"
            "- 用 3~5 句话概括本期主题与结论\n"
            "- 列出最重要的 5~8 个观点或金句（尽量附带大致时间点 [MM:SS]）\n\n"
            "## 整理文稿\n"
            "按话题分段并尽量保留对话/论述细节、标注时间点与说话人切换，忠实于原音频内容，不要编造。"
        )
        full_text, used_model = _gemini_generate_content(
            key,
            [
                {"file_data": {"mime_type": mime_type, "file_uri": file_uri}},
                {"text": prompt},
            ],
            model=model,
            temperature=0.2,
            timeout=360,
        )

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
    progress_cb: ProgressCB | None = None,
) -> TranscriptResult:
    key = (api_key or os.getenv("GROQ_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("未配置 GROQ_API_KEY，无法使用 Groq Whisper 后端。")
    file_size = os.path.getsize(filepath)
    if file_size > GROQ_MAX_BYTES:
        raise ValueError(f"音频体积 {file_size / (1024 * 1024):.1f} MB 超过 Groq 免费层 25 MB 上限。")
    if progress_cb:
        progress_cb("transcribing", 58, "Groq Whisper 正在极速转录...")
    model_name = (model or os.getenv("GROQ_WHISPER_MODEL") or "whisper-large-v3-turbo").strip()
    data: dict[str, Any] = {"model": model_name, "response_format": "verbose_json"}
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

    return TranscriptResult(provider="groq", model=model_name, transcript=transcript, summary="")


def transcribe_episode(
    episode: PodcastEpisode,
    provider: str = "auto",
    gemini_api_key: str | None = None,
    groq_api_key: str | None = None,
    progress_cb: ProgressCB | None = None,
) -> TranscriptResult:
    if not episode.audio_url:
        raise ValueError("该单集没有可用的音频直链。")

    g_key = (gemini_api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    q_key = (groq_api_key or os.getenv("GROQ_API_KEY") or "").strip()
    if not g_key and not q_key:
        raise RuntimeError(
            "未配置任何转录 API Key。请设置 GEMINI_API_KEY（Google AI Studio）或 GROQ_API_KEY（Groq Whisper）。"
        )

    temp_path, mime_type, file_size = download_audio_temp(episode.audio_url, progress_cb=progress_cb)
    try:
        choice = (provider or "auto").strip().lower()
        if choice == "gemini":
            return transcribe_with_gemini(temp_path, mime_type, episode, api_key=g_key, progress_cb=progress_cb)
        if choice == "groq":
            return transcribe_with_groq(temp_path, mime_type, episode, api_key=q_key, progress_cb=progress_cb)

        attempts: list[str] = []
        errors: list[str] = []
        order = ["groq", "gemini"] if (q_key and file_size <= GROQ_MAX_BYTES) else ["gemini", "groq"]
        for name in order:
            if name == "groq" and q_key and file_size <= GROQ_MAX_BYTES:
                attempts.append("groq")
                try:
                    return transcribe_with_groq(temp_path, mime_type, episode, api_key=q_key, progress_cb=progress_cb)
                except Exception as exc:
                    errors.append(f"Groq 失败: {exc}")
            elif name == "gemini" and g_key:
                attempts.append("gemini")
                try:
                    return transcribe_with_gemini(temp_path, mime_type, episode, api_key=g_key, progress_cb=progress_cb)
                except Exception as exc:
                    errors.append(f"Gemini 失败: {exc}")

        raise RuntimeError(f"所有可用转录后端均失败 ({', '.join(attempts) or 'none'}): {' | '.join(errors)}")
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _safe_json_loads(raw: str) -> Any:
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return json.loads(text)


def classify_episode_metadata(
    title: str,
    podcast_title: str,
    shownotes: str,
    summary_or_snippet: str,
    existing_hosts: list[str],
    custom_topics: list[str],
    api_key: str | None = None,
) -> dict[str, Any]:
    """Cheap text-only Gemini call to assign category, hosts, guests, and custom topics."""
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key:
        return {"category": "其他", "hosts": existing_hosts, "guests": [], "custom_topics": []}

    prompt = (
        "请根据下面的播客单集信息，输出严格 JSON 对象，不要附加任何解释：\n"
        f"- 节目：{podcast_title}\n"
        f"- 标题：{title}\n"
        f"- 已知主播：{', '.join(existing_hosts) or '无'}\n"
        f"- Shownotes：{shownotes[:1500]}\n"
        f"- 内容摘要/片段：{summary_or_snippet[:2500]}\n\n"
        f"可选基础分类（必须从中选 1 个）：{', '.join(XIAOYUZHOU_CATEGORIES)}\n"
        f"用户自定义主题词池（从里面挑选所有明显匹配的词，可为空）：{', '.join(custom_topics) or '（暂无）'}\n\n"
        "JSON Schema:\n"
        '{"category": "字符串", "hosts": ["主播名"], "guests": ["嘉宾名"], "custom_topics": ["匹配的自定义主题词"]}'
    )
    try:
        raw, _ = _gemini_generate_content(
            key,
            [{"text": prompt}],
            temperature=0.1,
            response_mime_type="application/json",
            timeout=45,
        )
        data = _safe_json_loads(raw)
        cat = str(data.get("category") or "其他").strip()
        if cat not in XIAOYUZHOU_CATEGORIES:
            cat = "其他"
        hosts = [str(x).strip() for x in (data.get("hosts") or existing_hosts) if str(x).strip()][:10]
        if not hosts and existing_hosts:
            hosts = existing_hosts
        guests = [str(x).strip() for x in (data.get("guests") or []) if str(x).strip()][:15]
        allowed_custom = set(custom_topics)
        matched = [str(x).strip() for x in (data.get("custom_topics") or []) if str(x).strip() in allowed_custom]
        return {"category": cat, "hosts": hosts, "guests": guests, "custom_topics": matched}
    except Exception:
        return {"category": "其他", "hosts": existing_hosts, "guests": [], "custom_topics": []}


def classify_episodes_batch(
    episodes: list[dict[str, Any]],
    custom_topics: list[str],
    api_key: str | None = None,
) -> dict[str, list[str]]:
    """Cheap metadata-only batch classification for user's open custom topic words."""
    key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
    if not key or not episodes or not custom_topics:
        return {}

    allowed = set(custom_topics)
    result: dict[str, list[str]] = {}
    batch_size = 25
    for start in range(0, len(episodes), batch_size):
        chunk = episodes[start : start + batch_size]
        lines = []
        for ep in chunk:
            summary_short = (ep.get("summary") or ep.get("shownotes") or "")[:400].replace("\n", " ")
            lines.append(
                f'- id={ep["cache_key"]} | 节目={ep.get("podcast_title","")} | 标题={ep.get("title","")} | 分类={ep.get("category","")} | 摘要={summary_short}'
            )
        prompt = (
            "你是一个精准的播客主题归拢助手。请根据用户的自定义主题词列表，判断下面每期单集是否属于这些主题（可多选，不相关则留空数组）。\n"
            f"自定义主题词：{', '.join(custom_topics)}\n\n"
            "单集列表：\n"
            + "\n".join(lines)
            + '\n\n请只返回严格 JSON：{"mapping": {"<id>": ["主题词1", ...]}}'
        )
        raw, _ = _gemini_generate_content(
            key,
            [{"text": prompt}],
            temperature=0.0,
            response_mime_type="application/json",
            timeout=60,
        )
        data = _safe_json_loads(raw)
        mapping = data.get("mapping") if isinstance(data, dict) else {}
        if isinstance(mapping, dict):
            for ep in chunk:
                cid = ep["cache_key"]
                vals = mapping.get(cid) or []
                result[cid] = [str(v).strip() for v in vals if str(v).strip() in allowed]
    return result


def format_markdown_from_record(record: dict[str, Any]) -> str:
    """Render standardized Markdown on demand (avoids duplicating body in Firestore)."""
    lines = [
        f"# {record.get('title') or 'Untitled Episode'}",
        "",
        f"- **播客**: {record.get('podcast_title') or '未知'}",
        f"- **平台**: {record.get('platform') or 'unknown'}",
        f"- **分类**: {record.get('category') or '其他'}",
    ]
    hosts = record.get("hosts") or []
    guests = record.get("guests") or []
    if hosts:
        lines.append(f"- **主播**: {', '.join(hosts)}")
    if guests:
        lines.append(f"- **嘉宾**: {', '.join(guests)}")
    topics = list(dict.fromkeys([*(record.get("custom_topics") or []), *(record.get("manual_topics") or [])]))
    if topics:
        lines.append(f"- **主题标签**: {', '.join(topics)}")
    if record.get("source_url"):
        lines.append(f"- **原链接**: {record['source_url']}")
    if record.get("published_at"):
        lines.append(f"- **发布时间**: {record['published_at']}")
    dur = int(record.get("duration_seconds") or 0)
    if dur:
        mins, secs = divmod(dur, 60)
        lines.append(f"- **时长**: {mins}:{secs:02d}")
    if record.get("provider"):
        lines.append(f"- **转录引擎**: {record['provider']} ({record.get('model') or ''})")
    lines.append("")

    if record.get("summary"):
        lines.append(record["summary"].strip())
        lines.append("")
    if record.get("shownotes"):
        lines.append("## Shownotes")
        lines.append("")
        lines.append(record["shownotes"].strip()[:4000])
        lines.append("")
    lines.append("## 逐字稿")
    lines.append("")
    lines.append((record.get("transcript") or "").strip())
    return "\n".join(lines).strip() + "\n"


def format_markdown(episode: PodcastEpisode, result: TranscriptResult) -> str:
    return format_markdown_from_record(
        {
            "title": episode.title,
            "podcast_title": episode.podcast_title,
            "platform": episode.platform,
            "source_url": episode.source_url,
            "published_at": episode.published_at,
            "duration_seconds": episode.duration_seconds,
            "hosts": episode.hosts,
            "guests": episode.guests,
            "provider": result.provider,
            "model": result.model,
            "summary": result.summary,
            "shownotes": episode.shownotes,
            "transcript": result.transcript,
        }
    )

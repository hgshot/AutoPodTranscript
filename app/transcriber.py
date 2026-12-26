"""Dual free-tier transcription + AI metadata/topic classification backends.

Supports:
1. Google AI Studio `gemini-transcribe-1` via Interactions API (primary!) —
   true word-for-word verbatim speech-to-text up to 8 hours with word-level
   timestamps (zero skipping, zero jumping to the outro). Falls back to
   `gemini-3.5-flash-lite` / `gemini-flash-latest` if Interactions API fails.
2. Fast text-only `gemini-3.5-flash-lite` pass after verbatim transcription to
   generate structured summary + key points + category/hosts/guests/topics.
3. Groq Whisper API (`whisper-large-v3-turbo`) — fast verbatim fallback for <=24 MB.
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


def _parse_offset_seconds(val: str) -> float:
    if not val:
        return 0.0
    s = str(val).strip().rstrip("s")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _fmt_ts(sec: float) -> str:
    total = max(0, int(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_timestamped_transcript(full_text: str, annotations: list[dict[str, Any]]) -> str:
    """Group verbatim text into readable paragraphs with exact [MM:SS] timestamps."""
    source_text = full_text or ""
    words = [a for a in (annotations or []) if a.get("type") == "word_info"]
    if not words or not source_text.strip():
        return source_text.strip()

    raw_bytes = source_text.encode("utf-8")
    paragraphs: list[str] = []
    para_start_sec = _parse_offset_seconds(words[0].get("start_offset", ""))
    para_byte_start = int(words[0].get("start_index", 0))
    last_end_sec = para_start_sec

    for idx, w in enumerate(words):
        start_sec = _parse_offset_seconds(w.get("start_offset", ""))
        end_sec = _parse_offset_seconds(w.get("end_offset", ""))
        gap = start_sec - last_end_sec
        elapsed = start_sec - para_start_sec

        # Split on long pause (>=2.2s) or at sentence boundary after >=28s
        prev_byte_end = int(words[idx - 1].get("end_index", para_byte_start)) if idx > 0 else para_byte_start
        cur_byte_start = int(w.get("start_index", prev_byte_end))
        split_byte = max(para_byte_start, prev_byte_end, cur_byte_start)
        seg_slice = raw_bytes[para_byte_start:split_byte].decode("utf-8", errors="ignore").strip()
        is_sent_end = bool(seg_slice) and seg_slice[-1] in "。！？!?."
        if idx > 0 and seg_slice and ((gap >= 2.2 and elapsed >= 8.0) or (elapsed >= 28.0 and is_sent_end) or elapsed >= 55.0):
            paragraphs.append(f"[{_fmt_ts(para_start_sec)}] {seg_slice}")
            para_start_sec = start_sec
            para_byte_start = split_byte

        last_end_sec = max(last_end_sec, end_sec)

    tail = raw_bytes[para_byte_start:].decode("utf-8", errors="ignore").strip()
    if tail:
        paragraphs.append(f"[{_fmt_ts(para_start_sec)}] {tail}")
    return "\n\n".join(paragraphs) if paragraphs else source_text.strip()


def _transcribe_via_interactions(
    api_key: str,
    file_uri: str,
    mime_type: str,
    model_name: str = "gemini-transcribe-1",
    progress_cb: ProgressCB | None = None,
) -> tuple[str, str]:
    """Use Gemini Transcribe 1 (Interactions API, background mode) for true verbatim long-form ASR."""
    if progress_cb:
        progress_cb("transcribing", 50, f"正在提交 {model_name} 异步完整逐字转录任务（最长支持 8 小时，不跳段）...")

    body = {
        "model": model_name,
        "background": True,
        "input": [{"type": "audio", "uri": file_uri, "mime_type": mime_type}],
        "generation_config": {
            "transcription_config": {
                "language_codes": [],
                "mode": {"type": "verbatim", "timestamp_granularities": ["word"]},
            }
        },
    }
    t0 = time.time()
    deadline = t0 + 420
    transient = (429, 500, 502, 503, 504)
    data: dict[str, Any] = {}
    status = ""
    last_err = ""

    for job_attempt in range(2):
        resp = None
        for attempt in range(3):
            resp = requests.post(
                f"{GEMINI_API_BASE}/v1beta/interactions",
                headers={"x-goog-api-key": api_key, "Content-Type": "application/json"},
                json=body,
                timeout=120,
            )
            if resp.status_code not in transient or attempt == 2:
                break
            time.sleep(2 * (attempt + 1))
        assert resp is not None
        if resp.status_code >= 400:
            last_err = f"{model_name} 提交失败 HTTP {resp.status_code}: {resp.text[:300]}"
            print(f"[transcriber] {last_err}", flush=True)
            if job_attempt == 0 and resp.status_code in transient and time.time() < deadline - 60:
                time.sleep(3)
                continue
            raise RuntimeError(last_err)
        data = resp.json()

        # Poll background interaction until completion
        interaction_id = data.get("id", "")
        status = str(data.get("status") or "").lower()
        print(
            f"[transcriber] {model_name} job_attempt={job_attempt+1} id={interaction_id} status={status} mime={mime_type}",
            flush=True,
        )
        poll_errors = 0
        while status in ("in_progress", "processing", "queued", "running") and interaction_id and time.time() < deadline:
            time.sleep(4)
            elapsed = int(time.time() - t0)
            if progress_cb:
                pct = min(74, 52 + int(elapsed / 8))
                progress_cb("transcribing", pct, f"{model_name} 正在逐字转录中（已耗时 {elapsed}s）...")
            poll = requests.get(
                f"{GEMINI_API_BASE}/v1beta/interactions/{interaction_id}",
                headers={"x-goog-api-key": api_key},
                timeout=30,
            )
            if poll.status_code in transient and poll_errors < 4:
                poll_errors += 1
                time.sleep(2)
                continue
            if poll.status_code >= 400:
                raise RuntimeError(f"{model_name} 轮询失败 HTTP {poll.status_code}: {poll.text[:300]}")
            poll_errors = 0
            data = poll.json()
            status = str(data.get("status") or "").lower()

        if status in ("completed", "complete", "succeeded") or not status:
            break

        detail = json.dumps(
            {k: v for k, v in data.items() if k != "steps"},
            ensure_ascii=False,
        )[:600]
        last_err = f"{model_name} 转录状态异常: {status} | detail={detail}"
        print(f"[transcriber] {last_err}", flush=True)
        if job_attempt == 0 and time.time() < deadline - 90:
            time.sleep(3)
            continue
        raise RuntimeError(last_err)

    if status and status not in ("completed", "complete", "succeeded"):
        raise RuntimeError(last_err or f"{model_name} 转录状态异常: {status}")

    blocks: list[str] = []
    for step in data.get("steps") or []:
        for content in step.get("content") or []:
            t = content.get("text") or ""
            if not t:
                continue
            anns = [a for a in (content.get("annotations") or []) if a.get("type") == "word_info"]
            blocks.append(format_timestamped_transcript(t, anns) if anns else t.strip())

    formatted = "\n\n".join(b for b in blocks if b).strip()
    if not formatted:
        raise RuntimeError(f"{model_name} 返回了空文稿。")
    print(
        f"[transcriber] {model_name} completed in {int(time.time() - t0)}s chars={len(formatted)}",
        flush=True,
    )
    return formatted, model_name


def _summarize_transcript(
    api_key: str,
    episode: PodcastEpisode,
    transcript: str,
    progress_cb: ProgressCB | None = None,
) -> str:
    """Generate a high-signal Markdown summary with real timestamps from the full transcript."""
    if progress_cb:
        progress_cb("transcribing", 76, "正在基于完整逐字稿生成核心摘要与关键观点...")

    # Sample evenly across the entire transcript if very long so intro, middle, and ending are all covered
    max_chars = 60_000
    if len(transcript) <= max_chars:
        excerpt = transcript
    else:
        chunk = max_chars // 4
        total = len(transcript)
        excerpt = "\n\n...(中略)...\n\n".join(
            [
                transcript[:chunk],
                transcript[total // 3 : total // 3 + chunk],
                transcript[(2 * total) // 3 : (2 * total) // 3 + chunk],
                transcript[-chunk:],
            ]
        )

    prompt = (
        f"请根据以下播客《{episode.podcast_title or '未知播客'}》单集《{episode.title}》的完整逐字稿（含真实时间戳），"
        "直接从 `## 核心摘要与关键观点` 开始输出 Markdown（不要添加开场寒暄语）：\n\n"
        "## 核心摘要与关键观点\n"
        "- 先用 3~5 句话完整概括本期主题、结构与结论\n"
        "- 再按时间顺序梳理 6~10 个核心观点、故事或段落（务必原样保留文稿中真实的时间戳 `[MM:SS]` 或 `[HH:MM:SS]`，不要删掉小时位）\n\n"
        "以下是逐字稿内容：\n"
        f"{excerpt}"
    )
    try:
        summary, _ = _gemini_generate_content(
            api_key,
            [{"text": prompt}],
            temperature=0.2,
            timeout=120,
        )
        cleaned = summary.strip()
        if "## 核心摘要与关键观点" in cleaned:
            cleaned = "## 核心摘要与关键观点" + cleaned.split("## 核心摘要与关键观点", 1)[1]
        return cleaned.strip()
    except Exception as exc:
        print(f"[transcriber] summary generation failed: {exc}", flush=True)
        return ""


def _transcribe_models() -> list[str]:
    primary = (os.getenv("GEMINI_TRANSCRIBE_MODEL") or "gemini-transcribe-1").strip()
    candidates = [primary, "gemini-3.5-transcribe"]
    seen: list[str] = []
    for m in candidates:
        if m and m not in seen:
            seen.append(m)
    return seen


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
        progress_cb("transcribing", 42, "正在上传音频到 Gemini File API...")
    uploaded = _gemini_upload_file(key, filepath, mime_type, episode.title)
    file_uri = uploaded.get("uri", "")
    file_name = uploaded.get("name", "")
    print(
        f"[transcriber] uploaded {file_name} local_bytes={os.path.getsize(filepath)} "
        f"remote_bytes={uploaded.get('sizeBytes')} mime={uploaded.get('mimeType')} sha={uploaded.get('sha256Hash')}",
        flush=True,
    )
    try:
        # Primary path: dedicated long-form verbatim ASR models (fail over on UNAVAILABLE spikes)
        asr_errors: list[str] = []
        asr_candidates = _transcribe_models()
        for idx, transcribe_model in enumerate(asr_candidates):
            try:
                if idx > 0 and progress_cb:
                    progress_cb("transcribing", 50, f"主引擎繁忙，切换至备用逐字引擎 {transcribe_model}...")
                transcript, used_model = _transcribe_via_interactions(
                    key,
                    file_uri,
                    mime_type,
                    model_name=transcribe_model,
                    progress_cb=progress_cb,
                )
                summary = _summarize_transcript(key, episode, transcript, progress_cb=progress_cb)
                return TranscriptResult(
                    provider="gemini",
                    model=used_model,
                    transcript=transcript,
                    summary=summary,
                )
            except Exception as asr_exc:
                print(f"[transcriber] {transcribe_model} failed: {asr_exc}", flush=True)
                asr_errors.append(f"{transcribe_model}: {asr_exc}")

        joined = " | ".join(asr_errors)
        if episode.duration_seconds > 1200:
            raise RuntimeError(
                f"长音频专用转录引擎暂未成功完成（为避免跳段/复读，已停止回退 Flash）：{joined}"
            )
        if progress_cb:
            progress_cb("transcribing", 58, "逐字引擎繁忙，回退至 Flash 模式...")
        prompt = (
            f"你是一位专业速记员。请将这段音频（节目：《{episode.podcast_title or '未知播客'}》，"
            f"单集：《{episode.title}》，总时长约 {episode.duration_seconds // 60} 分钟）"
            "从 00:00 到结尾**完整逐字逐句转录**。\n"
            "严格要求：\n"
            "1. 严禁总结、严禁跳过任何中间段落、严禁提前跳到结尾。\n"
            "2. 按自然段落标注时间戳 [MM:SS]。\n"
            "3. 先输出 `## 核心摘要与关键观点`（5~8 条），再输出 `## 整理文稿`（完整逐字内容）。\n"
        )
        full_text, used_model = _gemini_generate_content(
            key,
            [
                {"file_data": {"mime_type": mime_type, "file_uri": file_uri}},
                {"text": prompt},
            ],
            model=model,
            temperature=0.1,
            timeout=360,
        )
        summary = ""
        transcript = full_text
        if "## 整理文稿" in full_text:
            head, tail = full_text.split("## 整理文稿", 1)
            summary = head.strip()
            transcript = tail.strip()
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

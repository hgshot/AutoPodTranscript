"""Shared orchestration logic used by FastAPI, MCP endpoint, and CLI."""

from __future__ import annotations

from typing import Any

from app.cache import PodcastCache
from app.drive_sync import load_local_token_if_available, upload_markdown_to_drive
from app.resolver import fetch_official_transcript, resolve_podcast
from app.transcriber import TranscriptResult, format_markdown, transcribe_episode


def process_podcast_url(
    url: str,
    cache: PodcastCache,
    provider: str = "auto",
    force_refresh: bool = False,
    save_to_drive: bool = False,
    drive_access_token: str | None = None,
    drive_folder_id: str | None = None,
    as_google_doc: bool = True,
    gemini_api_key: str | None = None,
    groq_api_key: str | None = None,
) -> dict[str, Any]:
    """Resolve, fetch/transcribe, cache, and optionally back up a podcast episode."""
    clean_url = (url or "").strip()
    if not clean_url:
        raise ValueError("播客链接不能为空。")

    cached = None if force_refresh else cache.get_transcript(clean_url)
    if cached:
        result_record = dict(cached)
        result_record["cached"] = True
        if save_to_drive and not result_record.get("drive_url"):
            token = drive_access_token or load_local_token_if_available()
            if token:
                uploaded = upload_markdown_to_drive(
                    access_token=token,
                    title=result_record.get("title") or "Podcast Transcript",
                    markdown=result_record.get("markdown") or "",
                    folder_id=drive_folder_id,
                    as_google_doc=as_google_doc,
                )
                result_record["drive_url"] = uploaded["url"]
                result_record["drive_file_id"] = uploaded["file_id"]
                cache.save_transcript(result_record)
        return result_record

    episode = resolve_podcast(clean_url)

    # P0 shortcut: official <podcast:transcript> embedded in RSS
    tr: TranscriptResult | None = None
    if episode.transcript_url:
        try:
            official_text = fetch_official_transcript(episode.transcript_url)
            if official_text:
                tr = TranscriptResult(
                    provider="official_rss_transcript",
                    model=episode.transcript_type or "rss",
                    transcript=official_text,
                    summary="",
                )
        except Exception:
            tr = None

    if tr is None:
        tr = transcribe_episode(
            episode=episode,
            provider=provider,
            gemini_api_key=gemini_api_key,
            groq_api_key=groq_api_key,
        )

    markdown = format_markdown(episode, tr)
    record: dict[str, Any] = {
        "source_url": clean_url,
        "platform": episode.platform,
        "title": episode.title,
        "podcast_title": episode.podcast_title,
        "provider": tr.provider,
        "model": tr.model,
        "summary": tr.summary,
        "transcript": tr.transcript,
        "markdown": markdown,
        "shownotes": episode.shownotes,
        "duration_seconds": episode.duration_seconds,
        "published_at": episode.published_at,
        "drive_url": "",
        "drive_file_id": "",
    }

    if save_to_drive:
        token = drive_access_token or load_local_token_if_available()
        if not token:
            record["drive_error"] = "未提供 Google OAuth Token，已跳过 Google Drive 备份。"
        else:
            uploaded = upload_markdown_to_drive(
                access_token=token,
                title=episode.title,
                markdown=markdown,
                folder_id=drive_folder_id,
                as_google_doc=as_google_doc,
            )
            record["drive_url"] = uploaded["url"]
            record["drive_file_id"] = uploaded["file_id"]

    saved = cache.save_transcript(record)
    saved["cached"] = False
    if "drive_error" in record:
        saved["drive_error"] = record["drive_error"]
    return saved

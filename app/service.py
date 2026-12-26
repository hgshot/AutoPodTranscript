"""Shared orchestration service for AutoPodTranscript v3."""

from __future__ import annotations

from typing import Any, Callable

from app.drive_sync import sync_episode_to_google_doc
from app.resolver import fetch_official_transcript, normalize_podcast_url, resolve_podcast
from app.store import PodcastStore
from app.transcriber import (
    TranscriptResult,
    classify_episode_metadata,
    format_markdown_from_record,
    transcribe_episode,
)

ProgressCB = Callable[[str, int, str], None]


def enrich_with_markdown(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if not record:
        return None
    out = dict(record)
    if "transcript" in out and not out.get("markdown"):
        out["markdown"] = format_markdown_from_record(out)
    out["all_topics"] = list(
        dict.fromkeys([*(out.get("custom_topics") or []), *(out.get("manual_topics") or [])])
    )
    return out


def process_podcast_url(
    url: str,
    store: PodcastStore,
    provider: str = "auto",
    force_refresh: bool = False,
    save_to_drive: bool = False,
    drive_access_token: str | None = None,
    drive_folder_id: str | None = None,
    as_google_doc: bool = True,
    gemini_api_key: str | None = None,
    groq_api_key: str | None = None,
    progress_cb: ProgressCB | None = None,
) -> dict[str, Any]:
    """Resolve, fetch/transcribe, AI-classify, persist to Firestore, and optionally sync Google Doc."""
    canonical_url = normalize_podcast_url(url)

    def _emit(stage: str, pct: int, detail: str) -> None:
        if progress_cb:
            progress_cb(stage, pct, detail)

    cached = None if force_refresh else store.get_transcript(canonical_url)
    if cached:
        _emit("completed", 100, "命中云端永久缓存")
        result_record = enrich_with_markdown(cached) or {}
        result_record["cached"] = True
        if save_to_drive and drive_access_token:
            uploaded = sync_episode_to_google_doc(
                access_token=drive_access_token,
                title=result_record.get("title") or "Podcast Transcript",
                markdown=result_record.get("markdown") or "",
                podcast_title=result_record.get("podcast_title") or "",
                existing_doc_id=result_record.get("doc_id") or "",
                folder_id=drive_folder_id,
            )
            result_record["drive_url"] = uploaded["url"]
            result_record["doc_id"] = uploaded["doc_id"]
            result_record["drive_file_id"] = uploaded["file_id"]
            store.save_transcript(
                {
                    "cache_key": result_record["cache_key"],
                    "source_url": result_record["source_url"],
                    "drive_url": uploaded["url"],
                    "doc_id": uploaded["doc_id"],
                    "drive_file_id": uploaded["file_id"],
                }
            )
        return result_record

    _emit("resolving", 12, "正在解析播客链接与音频直链...")
    episode = resolve_podcast(canonical_url)

    # P0 shortcut: official <podcast:transcript> embedded in RSS
    tr: TranscriptResult | None = None
    if episode.transcript_url:
        try:
            official_text = fetch_official_transcript(episode.transcript_url)
            if official_text:
                _emit("transcribed", 72, "已直接读取 RSS 官方字幕")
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
            progress_cb=progress_cb,
        )

    _emit("classifying", 82, "AI 正在提取主播/嘉宾、基础分类与匹配主题词...")
    custom_topics = store.get_custom_topics()
    meta_cls = classify_episode_metadata(
        title=episode.title,
        podcast_title=episode.podcast_title,
        shownotes=episode.shownotes,
        summary_or_snippet=tr.summary or tr.transcript[:2500],
        existing_hosts=episode.hosts,
        custom_topics=custom_topics,
        api_key=gemini_api_key,
    )

    record: dict[str, Any] = {
        "source_url": canonical_url,
        "platform": episode.platform,
        "title": episode.title,
        "podcast_title": episode.podcast_title,
        "cover_url": episode.cover_url,
        "hosts": meta_cls["hosts"],
        "guests": meta_cls["guests"],
        "category": meta_cls["category"],
        "custom_topics": meta_cls["custom_topics"],
        "provider": tr.provider,
        "model": tr.model,
        "summary": tr.summary,
        "transcript": tr.transcript,
        "shownotes": episode.shownotes,
        "duration_seconds": episode.duration_seconds,
        "published_at": episode.published_at,
    }

    _emit("saving", 92, "正在永久写入 Firestore 云端库...")
    saved = store.save_transcript(record)
    enriched = enrich_with_markdown(saved) or saved

    if save_to_drive:
        if drive_access_token:
            _emit("syncing_doc", 96, "正在同步生成 Google Doc...")
            uploaded = sync_episode_to_google_doc(
                access_token=drive_access_token,
                title=episode.title,
                markdown=enriched.get("markdown") or "",
                podcast_title=episode.podcast_title,
                existing_doc_id=enriched.get("doc_id") or "",
                folder_id=drive_folder_id,
            )
            enriched["drive_url"] = uploaded["url"]
            enriched["doc_id"] = uploaded["doc_id"]
            enriched["drive_file_id"] = uploaded["file_id"]
            store.save_transcript(
                {
                    "cache_key": enriched["cache_key"],
                    "source_url": canonical_url,
                    "drive_url": uploaded["url"],
                    "doc_id": uploaded["doc_id"],
                    "drive_file_id": uploaded["file_id"],
                }
            )
        else:
            enriched["drive_note"] = "已永久存入云端工作台，可前往控制台一键同步到 Google Doc。"

    enriched["cached"] = False
    _emit("completed", 100, "全部完成！")
    return enriched

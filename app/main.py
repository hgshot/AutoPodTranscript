"""FastAPI cloud service for AutoPodTranscript v3 (Private Workbench + MCP + Extension).

Security model:
- All API and MCP endpoints require either:
  1. Firebase Auth Google Sign-In ID Token for the hardcoded allowlist (hgshot@gmail.com)
  2. Secret Manager AUTOPOD_ACCESS_TOKEN via X-API-Key or Authorization: Bearer
- Fail-closed: returns 503 if no auth provider is configured, 401/403 otherwise.
- Interactive OpenAPI/Swagger UI (/docs, /redoc, /openapi.json) is disabled.
- Wildcard CORS is disabled.
- Public read-only share pages (/s/{share_token}) carry X-Robots-Tag: noindex, nofollow
  and expose ONLY that single explicitly shared episode until revoked.
"""

from __future__ import annotations

import html as html_lib
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from app.auth import get_firebase_web_config, require_auth
from app.drive_sync import pull_text_from_google_doc, sync_episode_to_google_doc
from app.monitoring import fetch_cloud_run_usage
from app.oauth_drive import (
    build_auth_url,
    disconnect_drive_oauth,
    exchange_code_for_tokens,
    get_drive_oauth_status,
    get_server_drive_access_token,
    verify_state,
)
from app.resolver import XIAOYUZHOU_CATEGORIES, normalize_podcast_url, resolve_podcast
from app.service import enrich_with_markdown, process_podcast_url
from app.store import PodcastStore
from app.transcriber import classify_episodes_batch, format_markdown_from_record

BASE_DIR = Path(__file__).resolve().parent.parent
store = PodcastStore()
executor = ThreadPoolExecutor(max_workers=2)

app = FastAPI(
    title="AutoPodTranscript Cloud v3",
    description="Private Podcast Workbench + Firestore Chunked Store + Open AI Topics + Google Docs Sync + MCP",
    version="3.0.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


class ResolveRequest(BaseModel):
    url: str = Field(..., description="小宇宙 / Apple Podcasts / RSS / 音频直链或整段分享文案")


class ProcessRequest(BaseModel):
    url: str = Field(..., description="小宇宙 / Apple Podcasts / RSS / 音频直链或整段分享文案")
    provider: str = Field(default="auto", description="auto | gemini | groq")
    force_refresh: bool = Field(default=False, description="忽略缓存强制重新转录")
    async_mode: bool = Field(default=False, description="True 时返回 job_id 供轮询进度")
    save_to_drive: bool | None = Field(default=None, description="默认 None：只要存在 Drive 授权（服务端永久授权或请求令牌）即自动写 Google Doc")
    as_google_doc: bool = Field(default=True, description="True 时创建/更新 Google Doc")
    drive_folder_id: str | None = Field(default=None, description="可选 Google Drive 文件夹 ID")
    job_id: str | None = Field(default=None, description="可选客户端指定的 job_id（供同步请求同时轮询 Firestore 真实进度）")
    google_access_token: str | None = Field(default=None, description="可选 Google Drive OAuth access_token")


class SyncDocRequest(BaseModel):
    google_access_token: str | None = None


def _external_origin(request: Request) -> str:
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


def _extract_google_token(request: Request, body_token: str | None = None, allow_server: bool = True) -> str:
    tok = (
        (body_token or "").strip()
        or (request.headers.get("X-Drive-Token") or "").strip()
        or (request.headers.get("X-Google-Access-Token") or "").strip()
    )
    if not tok and allow_server:
        tok = get_server_drive_access_token(store)
    return tok


class UpdateEpisodeRequest(BaseModel):
    title: str | None = None
    summary: str | None = None
    category: str | None = None
    hosts: list[str] | None = None
    guests: list[str] | None = None
    manual_topics: list[str] | None = None
    transcript: str | None = None


class TopicsRequest(BaseModel):
    custom_topics: list[str] = Field(default_factory=list)


def _run_job_bg(job_id: str, payload: ProcessRequest, drive_token: str | None) -> None:
    def _progress(stage: str, pct: int, detail: str) -> None:
        store.update_job(job_id, status="processing", stage=stage, progress=pct, detail=detail)

    effective_save = bool(drive_token) if payload.save_to_drive is None else bool(payload.save_to_drive and drive_token)
    try:
        result = process_podcast_url(
            url=payload.url,
            store=store,
            provider=payload.provider,
            force_refresh=payload.force_refresh,
            save_to_drive=effective_save,
            drive_access_token=drive_token,
            drive_folder_id=payload.drive_folder_id,
            as_google_doc=payload.as_google_doc,
            progress_cb=_progress,
        )
        store.update_job(
            job_id,
            status="completed",
            stage="completed",
            progress=100,
            detail="完成！",
            cache_key=result["cache_key"],
        )
    except Exception as exc:
        store.update_job(job_id, status="failed", stage="failed", progress=100, error=str(exc), detail=str(exc))


def _safe_filename(title: str) -> str:
    clean = re.sub(r'[\\/*?:"<>|]', "_", (title or "podcast").strip())
    clean = re.sub(r"\s+", "_", clean).strip("_. ")[:80]
    return f"{clean or 'podcast'}.md"


def _month_key(ts: float) -> str:
    import datetime as dt

    try:
        return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).strftime("%Y-%m")
    except Exception:
        return "未知"


def _render_share_html(ep: dict[str, Any]) -> str:
    title = html_lib.escape(ep.get("title") or "Untitled Episode")
    podcast = html_lib.escape(ep.get("podcast_title") or "未知播客")
    category = html_lib.escape(ep.get("category") or "其他")
    hosts = html_lib.escape(", ".join(ep.get("hosts") or []))
    guests = html_lib.escape(", ".join(ep.get("guests") or []))
    topics = ep.get("all_topics") or []
    topic_html = "".join(f'<span class="tag">{html_lib.escape(t)}</span>' for t in topics)
    dur = int(ep.get("duration_seconds") or 0)
    dur_str = f"{dur // 60}:{dur % 60:02d}" if dur else "未知"
    summary_text = html_lib.escape(ep.get("summary") or "")
    transcript_text = html_lib.escape(ep.get("transcript") or "")
    source_url = html_lib.escape(ep.get("source_url") or "")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <meta name="robots" content="noindex,nofollow" />
  <link rel="icon" type="image/svg+xml" href="/icon.svg" />
  <title>{title} — AutoPodTranscript 分享稿</title>
  <style>
    :root {{ --bg:#0d0f12; --card:#15181d; --border:#2a2f37; --text:#e4e6ea; --muted:#8b919a; --accent:#e8a84a; }}
    * {{ box-sizing:border-box; margin:0; padding:0; }}
    body {{ font-family:-apple-system,BlinkMacSystemFont,"Noto Sans SC",sans-serif; background:var(--bg); color:var(--text); line-height:1.75; padding:2rem 1rem 4rem; }}
    .wrap {{ max-width:860px; margin:0 auto; }}
    .card {{ background:var(--card); border:1px solid var(--border); border-radius:12px; padding:1.4rem 1.5rem; margin-bottom:1.2rem; }}
    h1 {{ font-size:1.45rem; margin-bottom:0.6rem; }}
    h2 {{ font-size:1rem; color:var(--accent); margin-bottom:0.75rem; }}
    .meta {{ font-size:0.84rem; color:var(--muted); }}
    .tag {{ display:inline-block; margin:0.4rem 0.35rem 0 0; padding:0.15rem 0.55rem; font-size:0.75rem; border-radius:999px; background:rgba(232,168,74,0.12); color:var(--accent); border:1px solid rgba(232,168,74,0.3); }}
    .pre {{ white-space:pre-wrap; word-break:break-word; font-size:0.93rem; color:#d8dbe0; }}
    a {{ color:var(--accent); text-decoration:none; }}
    .foot {{ text-align:center; font-size:0.78rem; color:var(--muted); margin-top:2rem; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div class="card">
      <h1>{title}</h1>
      <div class="meta">
        节目：{podcast} · 分类：{category} · 时长：{dur_str}
        {f' · 主播：{hosts}' if hosts else ''}
        {f' · 嘉宾：{guests}' if guests else ''}
        {f' · <a href="{source_url}" target="_blank" rel="noopener">原链接 ↗</a>' if source_url else ''}
      </div>
      {f'<div>{topic_html}</div>' if topic_html else ''}
    </div>
    {f'<div class="card"><h2>核心摘要与关键观点</h2><div class="pre">{summary_text}</div></div>' if summary_text else ''}
    <div class="card">
      <h2>完整逐字稿</h2>
      <div class="pre">{transcript_text}</div>
    </div>
    <div class="foot">只读单集分享页 · 由 AutoPodTranscript 生成</div>
  </div>
</body>
</html>"""


# --- Public static pages & config ---

@app.get("/", include_in_schema=False)
def root() -> Any:
    index_path = BASE_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"service": "AutoPodTranscript Cloud", "status": "ok"}


@app.get("/icon.svg", include_in_schema=False)
def icon_svg() -> Any:
    return FileResponse(BASE_DIR / "assets" / "icon.svg", media_type="image/svg+xml")


@app.get("/icon128.png", include_in_schema=False)
@app.get("/favicon.ico", include_in_schema=False)
def icon_png() -> Any:
    return FileResponse(BASE_DIR / "assets" / "icon128.png", media_type="image/png")


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": "3.0.0",
        "auth_required": True,
        "auth_configured": bool((os.getenv("AUTOPOD_ACCESS_TOKEN") or "").strip()),
        "firebase_configured": bool(get_firebase_web_config().get("apiKey")),
        "store_mode": store.mode,
        "backends": {
            "gemini_configured": bool(os.getenv("GEMINI_API_KEY")),
            "groq_configured": bool(os.getenv("GROQ_API_KEY")),
        },
    }


@app.get("/api/public-config")
def public_config() -> dict[str, Any]:
    """Return ONLY non-secret public Firebase Web App config needed for Google Sign-In."""
    fb = get_firebase_web_config()
    return {
        "firebase": {
            "apiKey": fb.get("apiKey", ""),
            "authDomain": fb.get("authDomain", ""),
            "projectId": fb.get("projectId", ""),
            "appId": fb.get("appId", ""),
        },
        "categories": XIAOYUZHOU_CATEGORIES,
    }


@app.get("/s/{share_token}", include_in_schema=False)
def shared_episode_page(share_token: str) -> Response:
    ep = store.get_episode_by_share_token(share_token)
    if not ep:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><body style='background:#0d0f12;color:#e4e6ea;font-family:sans-serif;padding:3rem;text-align:center'><h2>分享链接不存在或已撤销</h2></body></html>",
            status_code=404,
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )
    return HTMLResponse(
        _render_share_html(enrich_with_markdown(ep) or ep),
        headers={"X-Robots-Tag": "noindex, nofollow"},
    )


# --- Authenticated endpoints ---

@app.get("/api/me")
def api_me(user: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    return {
        **user,
        "store_mode": store.mode,
        "categories": XIAOYUZHOU_CATEGORIES,
    }


@app.get("/api/oauth/google/status", dependencies=[Depends(require_auth)])
def api_oauth_google_status() -> dict[str, Any]:
    return get_drive_oauth_status(store)


@app.get("/api/oauth/google/start", dependencies=[Depends(require_auth)])
def api_oauth_google_start(request: Request, user: dict[str, Any] = Depends(require_auth)) -> dict[str, Any]:
    origin = _external_origin(request)
    redirect_uri = f"{origin}/oauth/google/callback"
    hint = user.get("email") if user.get("auth_type") == "firebase" else ""
    try:
        return {"auth_url": build_auth_url(redirect_uri=redirect_uri, login_hint=hint or ""), "redirect_uri": redirect_uri}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/oauth/google", dependencies=[Depends(require_auth)])
def api_oauth_google_disconnect() -> dict[str, Any]:
    disconnect_drive_oauth(store)
    return {"connected": False}


@app.get("/oauth/google/callback", response_class=HTMLResponse)
def oauth_google_callback(request: Request, code: str = "", state: str = "", error: str = "") -> HTMLResponse:
    def _page(title: str, body: str, ok: bool = True) -> HTMLResponse:
        color = "#5fd68a" if ok else "#f27979"
        redirect_script = "<script>setTimeout(()=>{location.href='/';},1800);</script>" if ok else ""
        return HTMLResponse(
            f'<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8"><title>{html_lib.escape(title)}</title>'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>body{background:#0f1115;color:#eef0f4;font-family:system-ui,sans-serif;display:flex;align-items:center;'
            'justify-content:center;min-height:100vh;margin:0;padding:1rem;}.card{background:#181b21;border:1px solid #2b303a;'
            'border-radius:14px;padding:1.8rem;max-width:440px;text-align:center;}a{color:#e8a84a;}</style></head>'
            f'<body><div class="card"><h2 style="color:{color};margin-top:0;">{html_lib.escape(title)}</h2>'
            f'<p>{html_lib.escape(body)}</p><p><a href="/">立即返回控制台 →</a></p></div>{redirect_script}</body></html>',
            status_code=200 if ok else 400,
        )

    if error:
        return _page("授权已取消或失败", f"Google 返回错误：{error}", ok=False)
    if not code or not verify_state(state):
        return _page("授权校验失败", "状态签名无效或已过期，请回到控制台重新发起授权。", ok=False)
    redirect_uri = f"{_external_origin(request)}/oauth/google/callback"
    try:
        res = exchange_code_for_tokens(code=code, redirect_uri=redirect_uri, store=store)
        return _page("Google Drive 永久授权成功", f"已绑定 {res['email']}，网页、插件与 MCP 现在都会自动归档 Google Doc。", ok=True)
    except PermissionError as exc:
        return _page("账号不在白名单", str(exc), ok=False)
    except Exception as exc:
        return _page("换取授权令牌失败", str(exc), ok=False)


@app.post("/api/resolve", dependencies=[Depends(require_auth)])
def api_resolve(payload: ResolveRequest) -> dict[str, Any]:
    try:
        ep = resolve_podcast(payload.url)
        return ep.to_dict()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/process", dependencies=[Depends(require_auth)])
def api_process(payload: ProcessRequest, request: Request) -> Any:
    drive_token = _extract_google_token(request, payload.google_access_token) or None
    effective_save = bool(drive_token) if payload.save_to_drive is None else bool(payload.save_to_drive and drive_token)
    try:
        canonical = normalize_podcast_url(payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Deduplicate concurrent in-flight job for the same episode
    if not payload.force_refresh:
        active = store.find_active_job_for_url(canonical)
        if active and payload.async_mode:
            return JSONResponse(
                status_code=202,
                content={**active, "deduplicated": True, "poll_url": f"/api/jobs/{active['job_id']}"},
            )

    if payload.async_mode:
        job_id = payload.job_id or uuid.uuid4().hex[:16]
        job = store.create_job(job_id, canonical, provider=payload.provider)
        executor.submit(_run_job_bg, job_id, payload, drive_token)
        return JSONResponse(
            status_code=202,
            content={**job, "poll_url": f"/api/jobs/{job_id}"},
        )

    # Synchronous mode keeps Cloud Run CPU at 100% while ALSO updating Firestore job progress!
    job_id = (payload.job_id or uuid.uuid4().hex[:16]).strip()[:32]
    store.create_job(job_id, canonical, provider=payload.provider)

    def _progress(stage: str, pct: int, detail: str) -> None:
        store.update_job(job_id, status="processing", stage=stage, progress=pct, detail=detail)

    try:
        result = process_podcast_url(
            url=canonical,
            store=store,
            provider=payload.provider,
            force_refresh=payload.force_refresh,
            save_to_drive=effective_save,
            drive_access_token=drive_token,
            drive_folder_id=payload.drive_folder_id,
            as_google_doc=payload.as_google_doc,
            progress_cb=_progress,
        )
        store.update_job(
            job_id,
            status="completed",
            stage="completed",
            progress=100,
            detail="完成！",
            cache_key=result["cache_key"],
        )
        result["job_id"] = job_id
        return result
    except ValueError as exc:
        store.update_job(job_id, status="failed", stage="failed", progress=100, error=str(exc), detail=str(exc))
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        store.update_job(job_id, status="failed", stage="failed", progress=100, error=str(exc), detail=str(exc))
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}", dependencies=[Depends(require_auth)])
def api_get_job(job_id: str) -> dict[str, Any]:
    job = store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") == "completed" and job.get("cache_key"):
        job["result"] = enrich_with_markdown(store.get_transcript(job["cache_key"]))
    return job


@app.get("/api/items", dependencies=[Depends(require_auth)])
def api_list_items(
    limit: int = 100,
    q: str = "",
    podcast: str = "",
    host: str = "",
    category: str = "",
    topic: str = "",
    month: str = "",
) -> dict[str, Any]:
    all_rows = store.list_transcripts(limit=max(limit, 200))
    custom_topics = store.get_custom_topics()

    # Build facets across all stored items
    podcasts: dict[str, int] = {}
    hosts: dict[str, int] = {}
    categories: dict[str, int] = {}
    topics_count: dict[str, int] = {t: 0 for t in custom_topics}
    months: dict[str, int] = {}

    enriched_rows = []
    for row in all_rows:
        item = dict(row)
        item_topics = list(dict.fromkeys([*(item.get("custom_topics") or []), *(item.get("manual_topics") or [])]))
        item["all_topics"] = item_topics
        m_key = _month_key(item.get("created_at") or item.get("updated_at") or 0)
        item["month"] = m_key
        enriched_rows.append(item)

        pt = item.get("podcast_title") or "未知节目"
        podcasts[pt] = podcasts.get(pt, 0) + 1
        cat = item.get("category") or "其他"
        categories[cat] = categories.get(cat, 0) + 1
        months[m_key] = months.get(m_key, 0) + 1
        for h in [*(item.get("hosts") or []), *(item.get("guests") or [])]:
            if h:
                hosts[h] = hosts.get(h, 0) + 1
        for t in item_topics:
            topics_count[t] = topics_count.get(t, 0) + 1

    # Apply filters
    qn = q.strip().lower()
    filtered = []
    for item in enriched_rows:
        if podcast and (item.get("podcast_title") or "") != podcast:
            continue
        if category and (item.get("category") or "其他") != category:
            continue
        if month and item.get("month") != month:
            continue
        if host and host not in [*(item.get("hosts") or []), *(item.get("guests") or [])]:
            continue
        if topic and topic not in (item.get("all_topics") or []):
            continue
        if qn:
            haystack = " ".join(
                [
                    item.get("title") or "",
                    item.get("podcast_title") or "",
                    item.get("summary") or "",
                    item.get("category") or "",
                    " ".join(item.get("hosts") or []),
                    " ".join(item.get("guests") or []),
                    " ".join(item.get("all_topics") or []),
                ]
            ).lower()
            if qn not in haystack:
                continue
        filtered.append(item)

    return {
        "items": filtered[: max(1, min(limit, 200))],
        "total": len(all_rows),
        "filtered_total": len(filtered),
        "custom_topics": custom_topics,
        "facets": {
            "podcasts": sorted(podcasts.items(), key=lambda x: -x[1]),
            "hosts": sorted(hosts.items(), key=lambda x: -x[1]),
            "categories": sorted(categories.items(), key=lambda x: -x[1]),
            "topics": sorted(topics_count.items(), key=lambda x: -x[1]),
            "months": sorted(months.items(), reverse=True),
        },
    }


@app.get("/api/items/{cache_key}", dependencies=[Depends(require_auth)])
def api_get_item(cache_key: str, include_markdown: bool = True) -> dict[str, Any]:
    rec = store.get_transcript(cache_key)
    if not rec:
        raise HTTPException(status_code=404, detail="Episode not found")
    if not include_markdown:
        return rec
    return enrich_with_markdown(rec) or rec


@app.put("/api/items/{cache_key}", dependencies=[Depends(require_auth)])
def api_update_item(cache_key: str, payload: UpdateEpisodeRequest) -> dict[str, Any]:
    existing = store.get_metadata(cache_key)
    if not existing:
        raise HTTPException(status_code=404, detail="Episode not found")
    updates: dict[str, Any] = {"cache_key": cache_key, "source_url": existing["source_url"]}
    if payload.title is not None:
        updates["title"] = payload.title.strip()
    if payload.summary is not None:
        updates["summary"] = payload.summary
    if payload.category is not None:
        updates["category"] = payload.category.strip() or "其他"
    if payload.hosts is not None:
        updates["hosts"] = [h.strip() for h in payload.hosts if h.strip()]
    if payload.guests is not None:
        updates["guests"] = [g.strip() for g in payload.guests if g.strip()]
    if payload.manual_topics is not None:
        updates["manual_topics"] = [t.strip() for t in payload.manual_topics if t.strip()]
    if payload.transcript is not None:
        updates["transcript"] = payload.transcript
    store.save_transcript(updates)
    return enrich_with_markdown(store.get_transcript(cache_key)) or {}


@app.delete("/api/items/{cache_key}", dependencies=[Depends(require_auth)])
def api_delete_item(cache_key: str) -> dict[str, Any]:
    ok = store.delete_episode(cache_key)
    if not ok:
        raise HTTPException(status_code=404, detail="Episode not found")
    return {"deleted": True, "cache_key": cache_key}


@app.get("/api/items/{cache_key}/md", dependencies=[Depends(require_auth)])
def api_download_markdown(cache_key: str) -> Response:
    rec = store.get_transcript(cache_key)
    if not rec:
        raise HTTPException(status_code=404, detail="Episode not found")
    md = format_markdown_from_record(rec)
    fname = _safe_filename(rec.get("title") or cache_key)
    encoded = quote(fname)
    return Response(
        content=md.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=\"podcast.md\"; filename*=UTF-8''{encoded}"},
    )


@app.post("/api/items/{cache_key}/sync-doc", dependencies=[Depends(require_auth)])
def api_sync_google_doc(
    cache_key: str,
    request: Request,
    payload: SyncDocRequest | None = None,
) -> dict[str, Any]:
    google_token = _extract_google_token(request, payload.google_access_token if payload else None)
    if not google_token:
        raise HTTPException(status_code=400, detail="请先在控制台点击授权 Google Drive。")
    rec = store.get_transcript(cache_key)
    if not rec:
        raise HTTPException(status_code=404, detail="Episode not found")
    md = format_markdown_from_record(rec)
    try:
        uploaded = sync_episode_to_google_doc(
            access_token=google_token,
            title=rec.get("title") or "Podcast Transcript",
            markdown=md,
            podcast_title=rec.get("podcast_title") or "",
            existing_doc_id=rec.get("doc_id") or "",
        )
        store.save_transcript(
            {
                "cache_key": cache_key,
                "source_url": rec["source_url"],
                "doc_id": uploaded["doc_id"],
                "drive_file_id": uploaded["file_id"],
                "drive_url": uploaded["url"],
            }
        )
        return uploaded
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Google Doc 同步失败: {exc}") from exc


@app.post("/api/items/{cache_key}/pull-doc", dependencies=[Depends(require_auth)])
def api_pull_google_doc(
    cache_key: str,
    request: Request,
    payload: SyncDocRequest | None = None,
) -> dict[str, Any]:
    google_token = _extract_google_token(request, payload.google_access_token if payload else None)
    if not google_token:
        raise HTTPException(status_code=400, detail="请先在控制台点击授权 Google Drive。")
    rec = store.get_metadata(cache_key)
    if not rec or not rec.get("doc_id"):
        raise HTTPException(status_code=404, detail="该单集尚未关联 Google Doc。")
    try:
        text = pull_text_from_google_doc(google_token, rec["doc_id"])
        store.save_transcript({"cache_key": cache_key, "source_url": rec["source_url"], "transcript": text})
        return enrich_with_markdown(store.get_transcript(cache_key)) or {}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"拉取 Google Doc 失败: {exc}") from exc


@app.post("/api/items/{cache_key}/share", dependencies=[Depends(require_auth)])
def api_create_share(cache_key: str, request: Request) -> dict[str, Any]:
    res = store.create_or_get_share_token(cache_key)
    if not res:
        raise HTTPException(status_code=404, detail="Episode not found")
    base = str(request.base_url).rstrip("/")
    return {**res, "share_url": f"{base}/s/{res['share_token']}"}


@app.delete("/api/items/{cache_key}/share", dependencies=[Depends(require_auth)])
def api_revoke_share(cache_key: str) -> dict[str, Any]:
    ok = store.revoke_share_token(cache_key)
    if not ok:
        raise HTTPException(status_code=404, detail="Episode not found")
    return {"revoked": True, "cache_key": cache_key}


# --- Open Custom AI Topics ---

@app.get("/api/topics", dependencies=[Depends(require_auth)])
def api_get_topics() -> dict[str, Any]:
    return {"custom_topics": store.get_custom_topics(), "categories": XIAOYUZHOU_CATEGORIES}


@app.post("/api/topics", dependencies=[Depends(require_auth)])
def api_set_topics(payload: TopicsRequest) -> dict[str, Any]:
    saved = store.set_custom_topics(payload.custom_topics)
    return {"custom_topics": saved}


@app.post("/api/topics/regroup", dependencies=[Depends(require_auth)])
def api_regroup_topics(payload: TopicsRequest | None = None) -> dict[str, Any]:
    if payload is not None and payload.custom_topics:
        custom_topics = store.set_custom_topics(payload.custom_topics)
    else:
        custom_topics = store.get_custom_topics()
    episodes = store.list_transcripts(limit=500)
    if not custom_topics:
        return {"updated": 0, "custom_topics": [], "message": "请先添加至少一个自定义主题词。"}
    mapping = classify_episodes_batch(episodes, custom_topics)
    updated = 0
    for ep in episodes:
        cid = ep["cache_key"]
        if cid in mapping:
            store.save_transcript({"cache_key": cid, "source_url": ep["source_url"], "custom_topics": mapping[cid]})
            updated += 1
    return {"updated": updated, "custom_topics": custom_topics, "mapping": mapping}


# --- Real GCP Resource Usage ---

@app.get("/api/usage", dependencies=[Depends(require_auth)])
def api_usage() -> dict[str, Any]:
    rows = store.list_transcripts(limit=500)
    total_duration = sum(int(r.get("duration_seconds") or 0) for r in rows)
    total_chars = sum(int(r.get("char_count") or 0) for r in rows)
    total_bytes = sum(int(r.get("byte_count") or 0) for r in rows)
    synced_docs = sum(1 for r in rows if r.get("drive_url"))
    fb = get_firebase_web_config()
    project_id = (os.getenv("GCP_PROJECT_ID") or fb.get("projectId") or "").strip()
    cloud_run = fetch_cloud_run_usage(project_id)
    return {
        "store": {
            "mode": store.mode,
            "database_id": store.database_id if store.use_firestore else "",
            "episode_count": len(rows),
            "synced_doc_count": synced_docs,
            "total_duration_seconds": total_duration,
            "total_chars": total_chars,
            "estimated_bytes": total_bytes,
            "free_tier_bytes": 1024 * 1024 * 1024,
        },
        "cloud_run": cloud_run,
        "secrets": {
            "active_count": sum(
                1
                for k in ("GEMINI_API_KEY", "GROQ_API_KEY", "AUTOPOD_ACCESS_TOKEN", "GOOGLE_OAUTH_CLIENT_SECRET")
                if os.getenv(k)
            ),
            "free_tier_versions": 6,
        },
        "project_id": project_id,
    }


# --- Private MCP Server endpoint ---

MCP_TOOLS = [
    {
        "name": "resolve_podcast",
        "description": "解析小宇宙、Apple Podcasts 或 RSS 链接（支持整段分享文案），提取播客标题、Shownotes、主播与音频直链。",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "播客单集或 RSS 链接"}},
            "required": ["url"],
        },
    },
    {
        "name": "get_podcast_transcript",
        "description": "获取小宇宙、Apple Podcasts 或 RSS 单集的摘要、分类与完整逐字稿（自动永久存入 Firestore；若已授权 Google Drive 也会自动同步 Google Doc）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "播客单集或 RSS 链接"},
                "provider": {"type": "string", "enum": ["auto", "gemini", "groq"]},
                "force_refresh": {"type": "boolean"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "list_recent_podcasts",
        "description": "列出最近已永久存入云端工作台的播客单集记录。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
        },
    },
]


def _mcp_result(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _mcp_error(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


@app.post("/mcp", dependencies=[Depends(require_auth)])
async def mcp_endpoint(request: Request) -> JSONResponse:
    try:
        body = await request.json()
    except Exception:
        return _mcp_error(None, -32700, "Invalid JSON")

    req_id = body.get("id")
    method = body.get("method") or ""
    params = body.get("params") or {}

    if method == "initialize":
        return _mcp_result(
            req_id,
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "autopodtranscript-mcp", "version": "3.0.0"},
            },
        )
    if method == "notifications/initialized":
        return JSONResponse(status_code=204, content=None)
    if method == "tools/list":
        return _mcp_result(req_id, {"tools": MCP_TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            if name == "resolve_podcast":
                ep = resolve_podcast(args["url"])
                return _mcp_result(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps(ep.to_dict(), ensure_ascii=False, indent=2)}]},
                )
            if name == "get_podcast_transcript":
                srv_drive_tok = get_server_drive_access_token(store) or None
                rec = process_podcast_url(
                    url=args["url"],
                    store=store,
                    provider=args.get("provider", "auto"),
                    force_refresh=bool(args.get("force_refresh", False)),
                    save_to_drive=bool(srv_drive_tok),
                    drive_access_token=srv_drive_tok,
                )
                return _mcp_result(
                    req_id,
                    {"content": [{"type": "text", "text": rec.get("markdown", "")}]},
                )
            if name == "list_recent_podcasts":
                items = store.list_transcripts(limit=int(args.get("limit", 10)))
                return _mcp_result(
                    req_id,
                    {"content": [{"type": "text", "text": json.dumps(items, ensure_ascii=False, indent=2)}]},
                )
            return _mcp_error(req_id, -32601, f"Unknown tool: {name}")
        except Exception as exc:
            return _mcp_result(
                req_id,
                {"isError": True, "content": [{"type": "text", "text": f"Error: {exc}"}]},
            )
    return _mcp_error(req_id, -32601, f"Method not found: {method}")


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)

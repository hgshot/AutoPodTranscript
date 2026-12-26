"""FastAPI cloud service for AutoPodTranscript (Private-by-Default).

Security model:
- All functional API and MCP endpoints require AUTOPOD_ACCESS_TOKEN via
  `X-API-Key: <token>` or `Authorization: Bearer <token>` (fail-closed:
  returns 503 if AUTOPOD_ACCESS_TOKEN is unset, 401 if missing/invalid).
- Interactive OpenAPI/Swagger UI (/docs, /redoc, /openapi.json) is disabled.
- Wildcard CORS is disabled; browser extensions use manifest host_permissions.
- Static landing page (/) contains documentation only — no live demo API form.
"""

from __future__ import annotations

import hmac
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from app.cache import PodcastCache
from app.resolver import resolve_podcast
from app.service import process_podcast_url

BASE_DIR = Path(__file__).resolve().parent.parent
cache = PodcastCache()
executor = ThreadPoolExecutor(max_workers=2)

app = FastAPI(
    title="AutoPodTranscript Cloud",
    description="Private Podcast Link Resolver + Dual Free-Tier AI Transcriber (Gemini & Groq) + MCP + Google Drive Backup",
    version="2.1.0",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


class ResolveRequest(BaseModel):
    url: str = Field(..., description="小宇宙 / Apple Podcasts / RSS / 音频直链")


class ProcessRequest(BaseModel):
    url: str = Field(..., description="小宇宙 / Apple Podcasts / RSS / 音频直链")
    provider: str = Field(default="auto", description="auto | gemini | groq")
    force_refresh: bool = Field(default=False, description="忽略缓存强制重新转录")
    async_mode: bool = Field(default=False, description="True 时立即返回 job_id 后台处理")
    save_to_drive: bool = Field(default=False, description="是否同步备份到 Google Drive / Doc")
    as_google_doc: bool = Field(default=True, description="True 时转为 Google Doc，False 时存为 .md")
    drive_folder_id: str | None = Field(default=None, description="可选 Google Drive 文件夹 ID")


def _extract_provided_token(req: Request) -> str:
    api_key = (req.headers.get("X-API-Key") or "").strip()
    if api_key:
        return api_key
    auth = (req.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _verify_access_token(request: Request) -> None:
    expected = (os.getenv("AUTOPOD_ACCESS_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Service is locked: AUTOPOD_ACCESS_TOKEN is not configured.",
        )
    provided = _extract_provided_token(request)
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: valid X-API-Key or Bearer token required.",
        )


def _run_job(
    job_id: str,
    payload: ProcessRequest,
    drive_token: str | None,
) -> None:
    cache.update_job(job_id, status="processing")
    try:
        result = process_podcast_url(
            url=payload.url,
            cache=cache,
            provider=payload.provider,
            force_refresh=payload.force_refresh,
            save_to_drive=payload.save_to_drive,
            drive_access_token=drive_token,
            drive_folder_id=payload.drive_folder_id,
            as_google_doc=payload.as_google_doc,
        )
        cache.update_job(job_id, status="completed", cache_key=result["cache_key"])
    except Exception as exc:
        cache.update_job(job_id, status="failed", error=str(exc))


@app.get("/", include_in_schema=False)
def root() -> Any:
    index_path = BASE_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return {"service": "AutoPodTranscript Cloud", "status": "ok"}


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "auth_required": True,
        "auth_configured": bool((os.getenv("AUTOPOD_ACCESS_TOKEN") or "").strip()),
        "backends": {
            "gemini_configured": bool(os.getenv("GEMINI_API_KEY")),
            "groq_configured": bool(os.getenv("GROQ_API_KEY")),
        },
    }


@app.post("/api/resolve", dependencies=[Depends(_verify_access_token)])
def api_resolve(payload: ResolveRequest) -> dict[str, Any]:
    try:
        ep = resolve_podcast(payload.url)
        return ep.to_dict()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/process", dependencies=[Depends(_verify_access_token)])
def api_process(payload: ProcessRequest, request: Request) -> Any:
    drive_token = (request.headers.get("X-Google-Access-Token") or "").strip() or None
    if payload.async_mode:
        job_id = uuid.uuid4().hex[:16]
        cache.create_job(job_id, payload.url, provider=payload.provider)
        executor.submit(_run_job, job_id, payload, drive_token)
        return JSONResponse(
            status_code=202,
            content={"job_id": job_id, "status": "queued", "poll_url": f"/api/jobs/{job_id}"},
        )
    try:
        return process_podcast_url(
            url=payload.url,
            cache=cache,
            provider=payload.provider,
            force_refresh=payload.force_refresh,
            save_to_drive=payload.save_to_drive,
            drive_access_token=drive_token,
            drive_folder_id=payload.drive_folder_id,
            as_google_doc=payload.as_google_doc,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.get("/api/jobs/{job_id}", dependencies=[Depends(_verify_access_token)])
def api_get_job(job_id: str) -> dict[str, Any]:
    job = cache.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] == "completed" and job.get("cache_key"):
        transcript = cache.get_transcript(job["source_url"])
        job["result"] = transcript
    return job


@app.get("/api/items", dependencies=[Depends(_verify_access_token)])
def api_list_items(limit: int = 20) -> dict[str, Any]:
    return {"items": cache.list_transcripts(limit=limit)}


# ---------------------------------------------------------------------------
# Private MCP Server endpoint (JSON-RPC 2.0 over HTTP POST /mcp)
# ---------------------------------------------------------------------------

MCP_TOOLS = [
    {
        "name": "resolve_podcast",
        "description": "解析小宇宙、Apple Podcasts 或 RSS 链接，提取播客标题、Shownotes 与音频直链（不触发转录）。",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "播客单集或 RSS 链接"}},
            "required": ["url"],
        },
    },
    {
        "name": "get_podcast_transcript",
        "description": "获取小宇宙、Apple Podcasts 或 RSS 单集的摘要与完整逐字稿（自动命中缓存/官方字幕，否则调用 Gemini 或 Groq 免费层转录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "播客单集或 RSS 链接"},
                "provider": {
                    "type": "string",
                    "enum": ["auto", "gemini", "groq"],
                    "description": "转录后端，默认 auto（<=24MB 优先 Groq，长音频走 Gemini，自动回退）",
                },
                "force_refresh": {"type": "boolean", "description": "是否忽略缓存重新转录"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "list_recent_podcasts",
        "description": "列出最近已解析并缓存的播客单集记录。",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "返回数量，默认 10"}},
        },
    },
]


def _mcp_result(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _mcp_error(req_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


@app.post("/mcp", dependencies=[Depends(_verify_access_token)])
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
                "serverInfo": {"name": "autopodtranscript-mcp", "version": "2.1.0"},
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
                rec = process_podcast_url(
                    url=args["url"],
                    cache=cache,
                    provider=args.get("provider", "auto"),
                    force_refresh=bool(args.get("force_refresh", False)),
                )
                return _mcp_result(
                    req_id,
                    {"content": [{"type": "text", "text": rec.get("markdown", "")}]},
                )
            if name == "list_recent_podcasts":
                items = cache.list_transcripts(limit=int(args.get("limit", 10)))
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

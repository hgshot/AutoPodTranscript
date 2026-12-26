"""Real Google Cloud usage metrics via Cloud Monitoring REST API v3.

Reads actual current-month Cloud Run request count and billable container time
using the runtime service account's `roles/monitoring.viewer` permission.
Never returns mock/fake metrics.
"""

from __future__ import annotations

import datetime as dt
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests
from requests.adapters import HTTPAdapter

from app.store import MetadataTokenProvider

MONITORING_BASE = "https://monitoring.googleapis.com/v3/projects"

_token_provider = MetadataTokenProvider()
_mon_session = requests.Session()
_mon_session.mount("https://", HTTPAdapter(pool_connections=6, pool_maxsize=12))
_cache_lock = threading.Lock()
_usage_cache: dict[tuple[str, str], tuple[dict[str, Any], float]] = {}
_USAGE_CACHE_TTL = 300.0


def _query_sum(
    project_id: str,
    token: str,
    metric_type: str,
    service_name: str,
    start_iso: str,
    end_iso: str,
) -> float:
    flt = (
        f'metric.type = "{metric_type}" '
        f'AND resource.type = "cloud_run_revision" '
        f'AND resource.labels.service_name = "{service_name}"'
    )
    resp = _mon_session.get(
        f"{MONITORING_BASE}/{project_id}/timeSeries",
        headers={"Authorization": f"Bearer {token}"},
        params={
            "filter": flt,
            "interval.startTime": start_iso,
            "interval.endTime": end_iso,
            "aggregation.alignmentPeriod": "86400s",
            "aggregation.perSeriesAligner": "ALIGN_SUM",
            "aggregation.crossSeriesReducer": "REDUCE_SUM",
        },
        timeout=12,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Monitoring HTTP {resp.status_code}: {resp.text[:200]}")
    total = 0.0
    for ts in resp.json().get("timeSeries") or []:
        for pt in ts.get("points") or []:
            val = pt.get("value") or {}
            if "int64Value" in val:
                total += float(val["int64Value"])
            elif "doubleValue" in val:
                total += float(val["doubleValue"])
    return total


def fetch_cloud_run_usage(project_id: str, service_name: str = "autopod-transcript") -> dict[str, Any]:
    if not project_id:
        return {"available": False, "reason": "未配置项目 ID"}
    cache_key = (project_id, service_name)
    now_ts = time.time()
    with _cache_lock:
        hit = _usage_cache.get(cache_key)
        if hit and now_ts < hit[1]:
            return dict(hit[0])
    try:
        token = _token_provider.get_token()
    except Exception:
        return {"available": False, "reason": "本地运行环境，未连接 Cloud Monitoring"}

    now = dt.datetime.now(dt.timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    start_iso = month_start.strftime("%Y-%m-%dT%H:%M:%SZ")
    end_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_req = pool.submit(
                _query_sum, project_id, token, "run.googleapis.com/request_count", service_name, start_iso, end_iso
            )
            f_cpu = pool.submit(
                _query_sum,
                project_id,
                token,
                "run.googleapis.com/container/billable_instance_time",
                service_name,
                start_iso,
                end_iso,
            )
            req_count = f_req.result()
            billable_sec = f_cpu.result()
        result = {
            "available": True,
            "period": month_start.strftime("%Y-%m"),
            "service_name": service_name,
            "request_count": int(req_count),
            "request_free_tier": 2_000_000,
            "billable_vcpu_seconds": round(billable_sec, 1),
            "vcpu_free_tier": 180_000,
            "region": os.getenv("CLOUD_RUN_REGION", "asia-south1"),
        }
        with _cache_lock:
            _usage_cache[cache_key] = (result, now_ts + _USAGE_CACHE_TTL)
        return dict(result)
    except Exception as exc:
        return {"available": False, "reason": str(exc)}

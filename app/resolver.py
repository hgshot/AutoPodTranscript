"""Unified podcast link resolver.

Supports:
- Extracting URL from mobile app share text (e.g. Xiaoyuzhou share copy)
- Canonical URL normalization (strips tracking params, preserves Apple ?i=...)
- Xiaoyuzhou (小宇宙) episode URLs (SSR __NEXT_DATA__, cover, paywall detection)
- Apple Podcasts URLs (official iTunes Lookup API + RSS transcript check)
- Direct RSS feed URLs (parses latest/matched episode and <podcast:transcript>)
"""

from __future__ import annotations

import email.utils
import html
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

import requests

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

PODCAST_NS = "https://podcastindex.org/namespace/1.0"
ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"

URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'，。！？；、）】》]+")
XIAOYUZHOU_EPISODE_RE = re.compile(r"xiaoyuzhoufm\.com/episode/([a-zA-Z0-9]+)")
XIAOYUZHOU_PODCAST_RE = re.compile(r"xiaoyuzhoufm\.com/podcast/([a-zA-Z0-9]+)")
APPLE_PODCAST_ID_RE = re.compile(r"podcasts\.apple\.com/.*/id(\d+)")
NEXT_DATA_RE = re.compile(
    r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>', re.DOTALL | re.IGNORECASE
)

# Xiaoyuzhou-style podcast categories for AI classification & filtering
XIAOYUZHOU_CATEGORIES = [
    "商业",
    "科技",
    "文化",
    "生活",
    "社会",
    "情感",
    "历史",
    "人文",
    "影视",
    "音乐",
    "健康",
    "职场",
    "教育",
    "心理",
    "悬疑故事",
    "财经",
    "游戏",
    "其他",
]


@dataclass
class PodcastEpisode:
    source_url: str
    platform: str  # "xiaoyuzhou" | "apple_podcasts" | "rss" | "direct_audio"
    title: str
    podcast_title: str = ""
    audio_url: str = ""
    rss_url: str = ""
    shownotes: str = ""
    duration_seconds: int = 0
    published_at: str = ""
    transcript_url: str = ""
    transcript_type: str = ""
    cover_url: str = ""
    hosts: list[str] = field(default_factory=list)
    guests: list[str] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_podcast_url(raw: str) -> str:
    """Extract clean URL even when user pastes full mobile share copy."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("播客链接不能为空。")
    if re.match(r"^https?://\S+$", text):
        return text
    matches = URL_IN_TEXT_RE.findall(text)
    if not matches:
        raise ValueError("未在输入内容中找到有效的 http(s) 播客链接。")
    # Prefer recognized podcast URLs if multiple appear in share text
    for u in matches:
        if XIAOYUZHOU_EPISODE_RE.search(u) or APPLE_PODCAST_ID_RE.search(u):
            return u.rstrip(".,;:)")
    return matches[0].rstrip(".,;:)")


def normalize_podcast_url(raw_url: str) -> str:
    """Normalize URL to prevent duplicate transcriptions from tracking params."""
    clean = extract_podcast_url(raw_url)
    xyz_m = XIAOYUZHOU_EPISODE_RE.search(clean)
    if xyz_m:
        return f"https://www.xiaoyuzhoufm.com/episode/{xyz_m.group(1)}"

    parsed = urlparse(clean)
    if APPLE_PODCAST_ID_RE.search(clean):
        qs = parse_qs(parsed.query)
        kept = {}
        if "i" in qs and qs["i"]:
            kept["i"] = qs["i"][0]
        return urlunparse((parsed.scheme or "https", parsed.netloc, parsed.path.rstrip("/"), "", urlencode(kept), ""))

    # Strip common tracking params for RSS/audio URLs
    qs = parse_qs(parsed.query)
    filtered = {
        k: v[0]
        for k, v in qs.items()
        if not k.lower().startswith("utm_") and k.lower() not in {"spm", "fbclid", "from", "share", "s"}
    }
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", urlencode(filtered), ""))


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text).strip()


def _parse_duration(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    parts = s.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return 0
    if len(nums) == 3:
        return nums[0] * 3600 + nums[1] * 60 + nums[2]
    if len(nums) == 2:
        return nums[0] * 60 + nums[1]
    return 0


def detect_platform(url: str) -> str:
    u = (url or "").strip()
    if XIAOYUZHOU_EPISODE_RE.search(u) or XIAOYUZHOU_PODCAST_RE.search(u):
        return "xiaoyuzhou"
    if APPLE_PODCAST_ID_RE.search(u):
        return "apple_podcasts"
    path = urlparse(u).path.lower()
    if any(path.endswith(ext) for ext in (".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav", ".flac")):
        return "direct_audio"
    return "rss"


def _find_episode_in_next_data(data: Any) -> dict[str, Any] | None:
    if isinstance(data, dict):
        if "enclosure" in data and isinstance(data["enclosure"], dict) and data["enclosure"].get("url"):
            return data
        if "media" in data and isinstance(data["media"], dict):
            source = data["media"].get("source")
            if isinstance(source, dict) and source.get("url"):
                return data
        if data.get("eid") and data.get("payType") and data.get("payType") not in ("FREE", ""):
            return data
        for key in ("episode", "props", "pageProps", "dehydratedState"):
            if key in data:
                found = _find_episode_in_next_data(data[key])
                if found:
                    return found
        for val in data.values():
            found = _find_episode_in_next_data(val)
            if found:
                return found
    elif isinstance(data, list):
        for item in data:
            found = _find_episode_in_next_data(item)
            if found:
                return found
    return None


def _extract_image_url(obj: Any) -> str:
    if isinstance(obj, str) and obj.startswith("http"):
        return obj
    if isinstance(obj, dict):
        for key in ("picUrl", "thumbnailUrl", "smallPicUrl", "middlePicUrl", "largePicUrl", "url"):
            val = obj.get(key)
            if isinstance(val, str) and val.startswith("http"):
                return val
    return ""


def parse_xiaoyuzhou_html(page_html: str, source_url: str) -> PodcastEpisode:
    m = NEXT_DATA_RE.search(page_html)
    if not m:
        raise ValueError("未在小宇宙页面中找到 __NEXT_DATA__，可能页面结构已变更或链接无效。")

    data = json.loads(m.group(1))
    ep = _find_episode_in_next_data(data)
    if not ep:
        raise ValueError("未能从小宇宙页面中提取单集音频直链。")

    audio_url = ""
    if isinstance(ep.get("enclosure"), dict):
        audio_url = ep["enclosure"].get("url", "")
    if not audio_url and isinstance(ep.get("media"), dict):
        audio_url = (ep["media"].get("source") or {}).get("url", "")

    pay_type = str(ep.get("payType") or "").upper()
    is_paid = pay_type not in ("", "FREE") and not ep.get("isPurchased")
    if is_paid and not audio_url:
        raise ValueError("该单集可能是小宇宙付费或会员专属内容，无法获取完整音频直链。")

    podcast_info = ep.get("podcast") or {}
    shownotes = ep.get("shownotes") or ep.get("description") or ""
    cover_url = _extract_image_url(ep.get("image")) or _extract_image_url(podcast_info.get("image"))

    hosts: list[str] = []
    author = (podcast_info.get("author") or "").strip()
    if author:
        hosts.append(author)
    podcasters = podcast_info.get("podcasters") or []
    if isinstance(podcasters, list):
        for p in podcasters:
            nick = (p.get("nickname") or "").strip() if isinstance(p, dict) else ""
            if nick and nick not in hosts:
                hosts.append(nick)

    return PodcastEpisode(
        source_url=source_url,
        platform="xiaoyuzhou",
        title=(ep.get("title") or "Untitled Episode").strip(),
        podcast_title=(podcast_info.get("title") or "").strip(),
        audio_url=audio_url,
        shownotes=_strip_html(shownotes),
        duration_seconds=_parse_duration(ep.get("duration")),
        published_at=str(ep.get("pubDate") or ""),
        cover_url=cover_url,
        hosts=hosts,
        extra={"eid": ep.get("eid", ""), "pay_type": pay_type},
    )


def resolve_xiaoyuzhou(url: str, timeout: int = 20) -> PodcastEpisode:
    if XIAOYUZHOU_PODCAST_RE.search(url) and not XIAOYUZHOU_EPISODE_RE.search(url):
        raise ValueError("目前仅支持小宇宙单集链接（xiaoyuzhoufm.com/episode/...），请粘贴具体单集链接。")
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    return parse_xiaoyuzhou_html(resp.text, url)


def resolve_apple_podcasts(url: str, timeout: int = 20) -> PodcastEpisode:
    m = APPLE_PODCAST_ID_RE.search(url)
    if not m:
        raise ValueError("无法从 Apple Podcasts 链接中提取播客 ID。")
    podcast_id = m.group(1)
    qs = parse_qs(urlparse(url).query)
    episode_id = qs.get("i", [None])[0]

    api_url = f"https://itunes.apple.com/lookup?id={podcast_id}&entity=podcastEpisode&limit=200"
    resp = requests.get(api_url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    payload = resp.json()
    results = payload.get("results") or []
    if not results:
        raise ValueError(f"iTunes Lookup 未找到播客 ID: {podcast_id}")

    collection = results[0]
    rss_url = collection.get("feedUrl", "")
    podcast_title = collection.get("collectionName") or collection.get("trackName") or ""
    cover_url = collection.get("artworkUrl600") or collection.get("artworkUrl100") or ""
    artist = (collection.get("artistName") or "").strip()

    matched = None
    for item in results[1:]:
        if item.get("wrapperType") != "podcastEpisode":
            continue
        if episode_id and str(item.get("trackId")) == str(episode_id):
            matched = item
            break
        if matched is None:
            matched = item

    if matched:
        ep = PodcastEpisode(
            source_url=url,
            platform="apple_podcasts",
            title=(matched.get("trackName") or "Untitled Episode").strip(),
            podcast_title=podcast_title,
            audio_url=matched.get("episodeUrl") or "",
            rss_url=rss_url,
            shownotes=(matched.get("description") or "").strip(),
            duration_seconds=int((matched.get("trackTimeMillis") or 0) / 1000),
            published_at=str(matched.get("releaseDate") or ""),
            cover_url=matched.get("artworkUrl600") or cover_url,
            hosts=[artist] if artist else [],
            extra={"podcast_id": podcast_id, "episode_id": str(matched.get("trackId") or "")},
        )
        if rss_url and ep.audio_url:
            try:
                rss_ep = resolve_rss(rss_url, match_title=ep.title, timeout=10)
                if rss_ep.transcript_url:
                    ep.transcript_url = rss_ep.transcript_url
                    ep.transcript_type = rss_ep.transcript_type
            except Exception:
                pass
        return ep

    if rss_url:
        return resolve_rss(rss_url, timeout=timeout)

    raise ValueError("未能从 Apple Podcasts API 中提取单集音频地址或 RSS。")


def parse_rss_xml(xml_bytes: bytes, rss_url: str, match_title: str | None = None) -> PodcastEpisode:
    root = ET.fromstring(xml_bytes)
    channel = root.find("channel")
    if channel is None:
        channel = root
    podcast_title = (channel.findtext("title") or "").strip()
    author = (channel.findtext(f"{{{ITUNES_NS}}}author") or "").strip()
    itunes_img = channel.find(f"{{{ITUNES_NS}}}image")
    cover_url = itunes_img.get("href", "") if itunes_img is not None else ""

    items = channel.findall("item")
    if not items:
        raise ValueError("RSS 源中未找到任何剧集。")

    def _pub_ts(el: ET.Element) -> float:
        raw = el.findtext("pubDate", "")
        try:
            return email.utils.parsedate_to_datetime(raw).timestamp()
        except Exception:
            return 0.0

    selected = None
    if match_title:
        norm = match_title.strip().lower()
        for item in items:
            if (item.findtext("title") or "").strip().lower() == norm:
                selected = item
                break

    if selected is None:
        items_sorted = sorted(items, key=_pub_ts, reverse=True)
        selected = items_sorted[0]

    enc = selected.find("enclosure")
    audio_url = enc.get("url", "") if enc is not None else ""
    transcript_el = selected.find(f"{{{PODCAST_NS}}}transcript")
    transcript_url = transcript_el.get("url", "") if transcript_el is not None else ""
    transcript_type = transcript_el.get("type", "") if transcript_el is not None else ""
    duration_raw = selected.findtext(f"{{{ITUNES_NS}}}duration") or ""
    desc = selected.findtext("description") or ""

    return PodcastEpisode(
        source_url=rss_url,
        platform="rss",
        title=(selected.findtext("title") or "Untitled Episode").strip(),
        podcast_title=podcast_title,
        audio_url=audio_url,
        rss_url=rss_url,
        shownotes=_strip_html(desc),
        duration_seconds=_parse_duration(duration_raw),
        published_at=(selected.findtext("pubDate") or "").strip(),
        transcript_url=transcript_url,
        transcript_type=transcript_type,
        cover_url=cover_url,
        hosts=[author] if author else [],
    )


def resolve_rss(rss_url: str, match_title: str | None = None, timeout: int = 20) -> PodcastEpisode:
    resp = requests.get(rss_url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    return parse_rss_xml(resp.content, rss_url, match_title=match_title)


def resolve_podcast(url: str, timeout: int = 20) -> PodcastEpisode:
    """Resolve raw URL or share text into a PodcastEpisode."""
    clean_url = normalize_podcast_url(url)
    platform = detect_platform(clean_url)
    if platform == "xiaoyuzhou":
        return resolve_xiaoyuzhou(clean_url, timeout=timeout)
    if platform == "apple_podcasts":
        return resolve_apple_podcasts(clean_url, timeout=timeout)
    if platform == "direct_audio":
        name = urlparse(clean_url).path.rsplit("/", 1)[-1] or "Direct Audio"
        return PodcastEpisode(
            source_url=clean_url,
            platform="direct_audio",
            title=name,
            audio_url=clean_url,
        )
    return resolve_rss(clean_url, timeout=timeout)


def fetch_official_transcript(transcript_url: str, timeout: int = 15) -> str:
    """Fetch an official <podcast:transcript> file (txt/srt/vtt/json) if present."""
    resp = requests.get(transcript_url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    content_type = (resp.headers.get("Content-Type") or "").lower()
    if "json" in content_type or transcript_url.lower().endswith(".json"):
        data = resp.json()
        segments = data.get("segments") or []
        if segments:
            lines = []
            for seg in segments:
                speaker = seg.get("speaker")
                body = (seg.get("body") or "").strip()
                if speaker:
                    lines.append(f"**{speaker}**: {body}")
                else:
                    lines.append(body)
            return "\n\n".join(lines)
    return resp.text.strip()

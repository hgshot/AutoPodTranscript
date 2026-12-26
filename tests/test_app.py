"""Unit tests for AutoPodTranscript v3 private workbench backend."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

os.environ["AUTOPOD_USE_LOCAL_STORE"] = "1"

from fastapi.testclient import TestClient

from app.main import app, store
from app.resolver import (
    detect_platform,
    extract_podcast_url,
    normalize_podcast_url,
    parse_rss_xml,
    parse_xiaoyuzhou_html,
)
from app.store import PodcastStore, split_utf8_chunks


class TestResolverV3(unittest.TestCase):
    def test_extract_url_from_share_copy(self) -> None:
        raw = "我正在听《大内密谈》第123期，推荐给你！https://www.xiaoyuzhoufm.com/episode/abc123?utm_source=app&s=xyz 点击收听"
        self.assertEqual(extract_podcast_url(raw), "https://www.xiaoyuzhoufm.com/episode/abc123?utm_source=app&s=xyz")
        self.assertEqual(normalize_podcast_url(raw), "https://www.xiaoyuzhoufm.com/episode/abc123")

    def test_normalize_apple_preserves_episode_id(self) -> None:
        raw = "https://podcasts.apple.com/us/podcast/foo/id123456?i=789&utm_source=share"
        self.assertEqual(
            normalize_podcast_url(raw),
            "https://podcasts.apple.com/us/podcast/foo/id123456?i=789",
        )

    def test_detect_platform(self) -> None:
        self.assertEqual(detect_platform("https://www.xiaoyuzhoufm.com/episode/abc123"), "xiaoyuzhou")
        self.assertEqual(detect_platform("https://podcasts.apple.com/us/podcast/foo/id123456?i=789"), "apple_podcasts")
        self.assertEqual(detect_platform("https://example.com/audio/ep1.mp3"), "direct_audio")
        self.assertEqual(detect_platform("https://example.com/feed.xml"), "rss")

    def test_parse_xiaoyuzhou_html_with_hosts_and_cover(self) -> None:
        next_data = {
            "props": {
                "pageProps": {
                    "episode": {
                        "eid": "ep001",
                        "title": "测试小宇宙单集",
                        "duration": 1825,
                        "pubDate": "2026-12-20T08:00:00Z",
                        "shownotes": "<p>第一段</p><p>第二段</p>",
                        "enclosure": {"url": "https://media.xyzcdn.net/test.m4a"},
                        "podcast": {
                            "title": "测试播客",
                            "author": "相征",
                            "image": {"picUrl": "https://img.xyzcdn.net/cover.jpg"},
                        },
                    }
                }
            }
        }
        html_doc = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'
        ep = parse_xiaoyuzhou_html(html_doc, "https://www.xiaoyuzhoufm.com/episode/ep001")
        self.assertEqual(ep.title, "测试小宇宙单集")
        self.assertEqual(ep.podcast_title, "测试播客")
        self.assertEqual(ep.cover_url, "https://img.xyzcdn.net/cover.jpg")
        self.assertIn("相征", ep.hosts)

    def test_parse_rss_xml_with_transcript(self) -> None:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"
             xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
             xmlns:podcast="https://podcastindex.org/namespace/1.0">
          <channel>
            <title>My RSS Show</title>
            <itunes:author>Host Alice</itunes:author>
            <item>
              <title>Latest Ep</title>
              <pubDate>Fri, 25 Dec 2026 08:00:00 GMT</pubDate>
              <description><![CDATA[<p>Hello notes</p>]]></description>
              <itunes:duration>12:34</itunes:duration>
              <enclosure url="https://example.com/latest.mp3" type="audio/mpeg"/>
              <podcast:transcript url="https://example.com/latest.vtt" type="text/vtt"/>
            </item>
          </channel>
        </rss>"""
        ep = parse_rss_xml(xml, "https://example.com/feed.xml")
        self.assertEqual(ep.title, "Latest Ep")
        self.assertEqual(ep.transcript_url, "https://example.com/latest.vtt")
        self.assertIn("Host Alice", ep.hosts)


class TestStoreChunking(unittest.TestCase):
    def test_utf8_chunk_split_and_roundtrip(self) -> None:
        big_text = "中文字幕测试段落。" * 15000  # ~405 KB UTF-8
        chunks = split_utf8_chunks(big_text, max_bytes=180_000)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertLessEqual(len(ch.encode("utf-8")), 180_000)
        self.assertEqual("".join(chunks), big_text)

        with tempfile.TemporaryDirectory() as tmp:
            s = PodcastStore(local_path=os.path.join(tmp, "store.json"), force_local=True)
            saved = s.save_transcript(
                {
                    "source_url": "https://www.xiaoyuzhoufm.com/episode/big1",
                    "platform": "xiaoyuzhou",
                    "title": "超长播客",
                    "podcast_title": "测试台",
                    "transcript": big_text,
                    "custom_topics": ["科技"],
                }
            )
            self.assertGreaterEqual(saved["chunk_count"], 3)
            got = s.get_transcript(saved["cache_key"])
            self.assertEqual(got["transcript"], big_text)
            self.assertEqual(s.set_custom_topics(["AI", "商业", "AI"]), ["AI", "商业"])


class TestAPIWorkbenchAndAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.orig_token = os.environ.get("AUTOPOD_ACCESS_TOKEN")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if self.orig_token is None:
            os.environ.pop("AUTOPOD_ACCESS_TOKEN", None)
        else:
            os.environ["AUTOPOD_ACCESS_TOKEN"] = self.orig_token

    def test_docs_disabled_and_unauthorized(self) -> None:
        os.environ["AUTOPOD_ACCESS_TOKEN"] = "secret-test-token"
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        self.assertEqual(self.client.get("/api/items").status_code, 401)
        self.assertEqual(self.client.get("/api/usage").status_code, 401)
        self.assertEqual(
            self.client.post("/mcp", headers={"Authorization": "Bearer bad"}, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code,
            401,
        )

    def test_workbench_edit_share_download_and_topics(self) -> None:
        os.environ["AUTOPOD_ACCESS_TOKEN"] = "secret-test-token"
        hdr = {"X-API-Key": "secret-test-token"}

        saved = store.save_transcript(
            {
                "source_url": "https://www.xiaoyuzhoufm.com/episode/sharetest1",
                "platform": "xiaoyuzhou",
                "title": "分享测试单集",
                "podcast_title": "测试播客",
                "category": "科技",
                "hosts": ["主播A"],
                "summary": "测试摘要",
                "transcript": "这是一段测试逐字稿。",
                "duration_seconds": 120,
            }
        )
        cid = saved["cache_key"]

        # Edit
        upd = self.client.put(
            f"/api/items/{cid}",
            headers=hdr,
            json={"title": "已编辑标题", "manual_topics": ["Agent"]},
        )
        self.assertEqual(upd.status_code, 200)
        self.assertEqual(upd.json()["title"], "已编辑标题")

        # Filter by manual topic
        listed = self.client.get("/api/items?topic=Agent", headers=hdr)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json()["items"]), 1)

        # Download md
        md = self.client.get(f"/api/items/{cid}/md", headers=hdr)
        self.assertEqual(md.status_code, 200)
        self.assertIn("已编辑标题", md.text)

        # Share page + X-Robots-Tag + revoke
        sh = self.client.post(f"/api/items/{cid}/share", headers=hdr)
        self.assertEqual(sh.status_code, 200)
        tok = sh.json()["share_token"]

        page = self.client.get(f"/s/{tok}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("已编辑标题", page.text)
        self.assertIn("noindex", page.headers.get("X-Robots-Tag", ""))

        rev = self.client.delete(f"/api/items/{cid}/share", headers=hdr)
        self.assertEqual(rev.status_code, 200)
        self.assertEqual(self.client.get(f"/s/{tok}").status_code, 404)

        # Usage & topics & MCP
        self.assertEqual(self.client.get("/api/usage", headers=hdr).status_code, 200)
        self.assertEqual(self.client.post("/api/topics", headers=hdr, json={"custom_topics": ["出海", "Agent"]}).status_code, 200)
        mcp = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer secret-test-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        self.assertEqual(mcp.status_code, 200)
        self.assertIn("get_podcast_transcript", [t["name"] for t in mcp.json()["result"]["tools"]])

        # Cleanup
        self.assertEqual(self.client.delete(f"/api/items/{cid}", headers=hdr).status_code, 200)


if __name__ == "__main__":
    unittest.main()

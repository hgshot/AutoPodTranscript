"""Unit tests for AutoPodTranscript v2 private cloud backend."""

from __future__ import annotations

import json
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.cache import PodcastCache
from app.main import app
from app.resolver import detect_platform, parse_rss_xml, parse_xiaoyuzhou_html


class TestResolver(unittest.TestCase):
    def test_detect_platform(self) -> None:
        self.assertEqual(
            detect_platform("https://www.xiaoyuzhoufm.com/episode/abc123"),
            "xiaoyuzhou",
        )
        self.assertEqual(
            detect_platform("https://podcasts.apple.com/us/podcast/foo/id123456?i=789"),
            "apple_podcasts",
        )
        self.assertEqual(
            detect_platform("https://example.com/audio/ep1.mp3"),
            "direct_audio",
        )
        self.assertEqual(
            detect_platform("https://example.com/feed.xml"),
            "rss",
        )

    def test_parse_xiaoyuzhou_html(self) -> None:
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
                        "podcast": {"title": "测试播客"},
                    }
                }
            }
        }
        html_doc = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(next_data)}</script></html>'
        ep = parse_xiaoyuzhou_html(html_doc, "https://www.xiaoyuzhoufm.com/episode/ep001")
        self.assertEqual(ep.platform, "xiaoyuzhou")
        self.assertEqual(ep.title, "测试小宇宙单集")
        self.assertEqual(ep.podcast_title, "测试播客")
        self.assertEqual(ep.audio_url, "https://media.xyzcdn.net/test.m4a")
        self.assertEqual(ep.duration_seconds, 1825)
        self.assertIn("第一段", ep.shownotes)

    def test_parse_rss_xml_with_transcript(self) -> None:
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"
             xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
             xmlns:podcast="https://podcastindex.org/namespace/1.0">
          <channel>
            <title>My RSS Show</title>
            <item>
              <title>Old Ep</title>
              <pubDate>Mon, 01 Dec 2026 08:00:00 GMT</pubDate>
              <enclosure url="https://example.com/old.mp3" type="audio/mpeg"/>
            </item>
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
        self.assertEqual(ep.audio_url, "https://example.com/latest.mp3")
        self.assertEqual(ep.transcript_url, "https://example.com/latest.vtt")
        self.assertEqual(ep.duration_seconds, 754)


class TestCache(unittest.TestCase):
    def test_cache_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "test.json")
            c = PodcastCache(db_path=db)
            c.save_transcript(
                {
                    "source_url": "https://example.com/ep1",
                    "platform": "rss",
                    "title": "Ep 1",
                    "provider": "groq",
                    "markdown": "# Ep 1\n\nHello",
                }
            )
            got = c.get_transcript("https://example.com/ep1")
            self.assertIsNotNone(got)
            self.assertEqual(got["title"], "Ep 1")
            self.assertEqual(len(c.list_transcripts(5)), 1)


class TestAPIAndMCPAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.orig_token = os.environ.get("AUTOPOD_ACCESS_TOKEN")
        self.client = TestClient(app)

    def tearDown(self) -> None:
        if self.orig_token is None:
            os.environ.pop("AUTOPOD_ACCESS_TOKEN", None)
        else:
            os.environ["AUTOPOD_ACCESS_TOKEN"] = self.orig_token

    def test_fail_closed_when_token_unset(self) -> None:
        os.environ.pop("AUTOPOD_ACCESS_TOKEN", None)
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertFalse(self.client.get("/health").json()["auth_configured"])
        self.assertEqual(self.client.get("/docs").status_code, 404)
        self.assertEqual(self.client.get("/openapi.json").status_code, 404)
        self.assertEqual(self.client.get("/api/items").status_code, 503)
        self.assertEqual(
            self.client.post("/api/resolve", json={"url": "https://example.com/feed.xml"}).status_code,
            503,
        )
        self.assertEqual(
            self.client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code,
            503,
        )

    def test_unauthorized_when_missing_or_wrong_token(self) -> None:
        os.environ["AUTOPOD_ACCESS_TOKEN"] = "secret-test-token"
        self.assertEqual(self.client.get("/api/items").status_code, 401)
        self.assertEqual(
            self.client.get("/api/items", headers={"X-API-Key": "wrong"}).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/mcp",
                headers={"Authorization": "Bearer wrong"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            ).status_code,
            401,
        )

    def test_authorized_api_and_mcp_tools(self) -> None:
        os.environ["AUTOPOD_ACCESS_TOKEN"] = "secret-test-token"
        h = self.client.get("/health")
        self.assertEqual(h.status_code, 200)
        self.assertTrue(h.json()["auth_configured"])

        items_resp = self.client.get("/api/items", headers={"X-API-Key": "secret-test-token"})
        self.assertEqual(items_resp.status_code, 200)

        init_resp = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer secret-test-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        self.assertEqual(init_resp.status_code, 200)
        self.assertEqual(init_resp.json()["result"]["serverInfo"]["name"], "autopodtranscript-mcp")

        tools_resp = self.client.post(
            "/mcp",
            headers={"X-API-Key": "secret-test-token"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        self.assertEqual(tools_resp.status_code, 200)
        names = [t["name"] for t in tools_resp.json()["result"]["tools"]]
        self.assertIn("get_podcast_transcript", names)
        self.assertIn("resolve_podcast", names)


if __name__ == "__main__":
    unittest.main()

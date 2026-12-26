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


class TestTranscriberAndDriveFolder(unittest.TestCase):
    def test_format_timestamped_transcript_preserves_utf8_and_punctuation(self) -> None:
        from app.transcriber import format_timestamped_transcript

        seg1 = "你好世界"
        punc = "。"
        seg2 = "欢迎收听本期节目"
        full_text = f"  {seg1}{punc}{seg2}"
        # Compute exact UTF-8 byte indices matching leading whitespace and inter-word punctuation
        b_lead = len("  ".encode("utf-8"))
        b_seg1_end = b_lead + len(seg1.encode("utf-8"))
        b_seg2_start = b_seg1_end + len(punc.encode("utf-8"))
        b_seg2_end = b_seg2_start + len(seg2.encode("utf-8"))
        anns = [
            {
                "type": "word_info",
                "start_index": b_lead,
                "end_index": b_seg1_end,
                "start_offset": "0.5s",
                "end_offset": "10.0s",
            },
            {
                "type": "word_info",
                "start_index": b_seg2_start,
                "end_index": b_seg2_end,
                "start_offset": "31.0s",
                "end_offset": "36.0s",
            },
        ]
        out = format_timestamped_transcript(full_text, anns)
        self.assertEqual(out, "[00:00] 你好世界。\n\n[00:31] 欢迎收听本期节目")

    def test_drive_sync_folder_hierarchy_and_move(self) -> None:
        from unittest.mock import MagicMock, patch
        from app.drive_sync import ROOT_FOLDER_NAME, sync_episode_to_google_doc

        calls: list[tuple[str, str, dict]] = []

        def fake_get(url: str, **kwargs):
            calls.append(("GET", url, kwargs))
            resp = MagicMock()
            resp.status_code = 200
            if url.endswith("/old-doc-id"):
                resp.json.return_value = {"parents": ["old-folder-id"]}
            else:
                # Simulate neither folder exists yet
                resp.json.return_value = {"files": []}
            return resp

        def fake_post(url: str, **kwargs):
            calls.append(("POST", url, kwargs))
            resp = MagicMock()
            resp.status_code = 200
            payload = kwargs.get("json") or {}
            if payload.get("name") == ROOT_FOLDER_NAME:
                resp.json.return_value = {"id": "root-folder-id"}
            elif payload.get("name") == "大内密谈":
                resp.json.return_value = {"id": "show-folder-id"}
            elif payload.get("name") == "未分类节目":
                resp.json.return_value = {"id": "uncat-folder-id"}
            else:
                resp.json.return_value = {"id": "new-doc-id", "name": "Ep", "webViewLink": "https://docs.google.com/document/d/new-doc-id/edit"}
            return resp

        def fake_patch(url: str, **kwargs):
            calls.append(("PATCH", url, kwargs))
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"id": "old-doc-id", "name": "Ep", "webViewLink": "https://docs.google.com/document/d/old-doc-id/edit"}
            return resp

        with patch("app.drive_sync.requests.get", side_effect=fake_get), \
             patch("app.drive_sync.requests.post", side_effect=fake_post), \
             patch("app.drive_sync.requests.patch", side_effect=fake_patch):
            res = sync_episode_to_google_doc(
                access_token="tok",
                title="测试单集",
                markdown="# 测试\n\n正文",
                podcast_title="大内密谈",
                existing_doc_id="old-doc-id",
            )
            self.assertTrue(res["updated"])
            self.assertEqual(res["folder_path"], "播客文字稿/大内密谈")
            # Root query checks 'root' in parents
            root_q = calls[0][2]["params"]["q"]
            self.assertIn("name = '播客文字稿'", root_q)
            self.assertIn("'root' in parents", root_q)
            # Show folder created under root-folder-id
            show_create = [c for c in calls if c[0] == "POST" and (c[2].get("json") or {}).get("name") == "大内密谈"][0]
            self.assertEqual(show_create[2]["json"]["parents"], ["root-folder-id"])
            # Existing doc moved from old-folder-id to show-folder-id
            move_call = [c for c in calls if c[0] == "PATCH" and "old-doc-id" in c[1] and "addParents" in (c[2].get("params") or {})][0]
            self.assertEqual(move_call[2]["params"]["addParents"], "show-folder-id")
            self.assertEqual(move_call[2]["params"]["removeParents"], "old-folder-id")

            res2 = sync_episode_to_google_doc(
                access_token="tok",
                title="无节目名单集",
                markdown="# 测试",
                podcast_title="",
            )
            self.assertFalse(res2["updated"])
            self.assertEqual(res2["folder_path"], "播客文字稿/未分类节目")


class TestServerSideOAuth(unittest.TestCase):
    def setUp(self) -> None:
        self.orig_cid = os.environ.get("GOOGLE_OAUTH_CLIENT_ID")
        self.orig_csec = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET")
        self.orig_tok = os.environ.get("AUTOPOD_ACCESS_TOKEN")
        os.environ["GOOGLE_OAUTH_CLIENT_ID"] = "test-client-id"
        os.environ["GOOGLE_OAUTH_CLIENT_SECRET"] = "test-client-secret"
        os.environ["AUTOPOD_ACCESS_TOKEN"] = "secret-test-token"
        self.client = TestClient(app)

    def tearDown(self) -> None:
        for k, orig in (
            ("GOOGLE_OAUTH_CLIENT_ID", self.orig_cid),
            ("GOOGLE_OAUTH_CLIENT_SECRET", self.orig_csec),
            ("AUTOPOD_ACCESS_TOKEN", self.orig_tok),
        ):
            if orig is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = orig
        store.clear_drive_oauth()

    def test_oauth_state_signing_and_tamper_detection(self) -> None:
        from urllib.parse import parse_qs, urlparse
        from app.oauth_drive import build_auth_url, verify_state

        url = build_auth_url("https://example.com/oauth/google/callback", login_hint="hgshot@gmail.com")
        q = parse_qs(urlparse(url).query)
        st = q["state"][0]
        self.assertEqual(q["access_type"][0], "offline")
        self.assertTrue(verify_state(st))
        self.assertFalse(verify_state(st[:-1] + ("0" if st[-1] != "0" else "1")))
        self.assertFalse(verify_state("invalid"))

    def test_oauth_status_never_leaks_refresh_token_and_caches_refresh(self) -> None:
        from unittest.mock import MagicMock, patch
        from app.oauth_drive import disconnect_drive_oauth, get_server_drive_access_token

        self.assertEqual(self.client.get("/api/oauth/google/status").status_code, 401)
        hdr = {"X-API-Key": "secret-test-token"}
        s0 = self.client.get("/api/oauth/google/status", headers=hdr)
        self.assertEqual(s0.status_code, 200)
        self.assertTrue(s0.json()["configured"])
        self.assertFalse(s0.json()["connected"])

        store.set_drive_oauth({"refresh_token": "super-secret-rt", "email": "hgshot@gmail.com"})
        s1 = self.client.get("/api/oauth/google/status", headers=hdr)
        self.assertTrue(s1.json()["connected"])
        self.assertNotIn("super-secret-rt", s1.text)
        self.assertNotIn("refresh_token", s1.json())

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "minted-at-1", "expires_in": 3600}
        with patch("app.oauth_drive.requests.post", return_value=mock_resp) as post_mock:
            t1 = get_server_drive_access_token(store)
            t2 = get_server_drive_access_token(store)
            self.assertEqual(t1, "minted-at-1")
            self.assertEqual(t2, "minted-at-1")
            self.assertEqual(post_mock.call_count, 1)

        with patch("app.oauth_drive.requests.post") as revoke_mock:
            disconnect_drive_oauth(store)
            self.assertEqual(revoke_mock.call_count, 1)
        self.assertFalse(self.client.get("/api/oauth/google/status", headers=hdr).json()["connected"])


if __name__ == "__main__":
    unittest.main()

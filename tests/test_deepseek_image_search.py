"""Unit tests for DeepSeek direct image search, proxy fetch, and 10k query limit."""

from __future__ import annotations

import tests._sandbox as sandbox

_SANDBOX_DIR = sandbox.SANDBOX_DIR

import base64
import json
import math
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

from pydantic import ValidationError

from search_sdk import (
    DeepSeekAPIError,
    DirectImageSearchResponse,
    ImageAsset,
    ImageContentBlock,
    ImageRegion,
    ImageSearchResultItem,
    SearchClient,
    fetch_image_proxy,
    search_images,
)
from search_sdk import config as cfg
from search_sdk import settings as settings_mod
from search_sdk.providers.deepseek import DeepSeekSearchProvider

_MAX_IMAGE_BYTES = 32 * 1024 * 1024


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(width: int, height: int, *, extra_bytes: int = 0) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat_payload = zlib.compress(b"\x00\x00\x00\x00", level=0)
    parts = [
        b"\x89PNG\r\n\x1a\n",
        _png_chunk(b"IHDR", ihdr),
        _png_chunk(b"IDAT", idat_payload),
    ]
    if extra_bytes > 0:
        parts.append(_png_chunk(b"tEXt", b"Pad\x00" + b"x" * extra_bytes))
    parts.append(_png_chunk(b"IEND", b""))
    return b"".join(parts)


def _jpeg_segment(marker: int, body: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(body) + 2) + body


def _make_jpeg_sof(width: int, height: int, *, sof_marker: int = 0xC0) -> bytes:
    sof_body = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    return _jpeg_segment(sof_marker, sof_body)


def _make_jpeg_sos(scan_data: bytes = b"\x00\x11\x22") -> bytes:
    sos_body = b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return _jpeg_segment(0xDA, sos_body) + scan_data


def _make_jpeg(width: int, height: int, *, sof_marker: int = 0xC0) -> bytes:
    app0_body = b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    return b"\xff\xd8" + _jpeg_segment(0xE0, app0_body) + _make_jpeg_sof(width, height, sof_marker=sof_marker) + _make_jpeg_sos() + b"\xff\xd9"


def _make_gif(width: int, height: int, *, header: bytes = b"GIF89a") -> bytes:
    screen_desc = struct.pack("<HHBBB", width, height, 0x00, 0, 0)
    img_desc = b"\x2c" + struct.pack("<HHHHB", 0, 0, width, height, 0x00)
    return header + screen_desc + img_desc + b"\x02\x00\x3b"


def _make_webp_vp8(width: int, height: int) -> bytes:
    frame_header = b"\x00\x00\x00" + b"\x9d\x01\x2a" + struct.pack("<HH", width & 0x3FFF, height & 0x3FFF)
    vp8_chunk = b"VP8 " + struct.pack("<I", len(frame_header)) + frame_header
    body = b"WEBP" + vp8_chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_webp_vp8l(width: int, height: int, *, include_padding: bool = True) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    pad = b"\x00" if include_padding and (len(payload) & 1) else b""
    vp8l_chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload + pad
    body = b"WEBP" + vp8l_chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_webp_vp8x(width: int, height: int) -> bytes:
    w_bytes = (width - 1).to_bytes(3, "little")
    h_bytes = (height - 1).to_bytes(3, "little")
    payload = b"\x00\x00\x00\x00" + w_bytes + h_bytes
    vp8x_chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    body = b"WEBP" + vp8x_chunk
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _mock_http_response(payload: bytes | dict, *, status: int = 200, headers: dict | None = None) -> MagicMock:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if isinstance(payload, dict) else payload
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = raw
    resp.headers = headers or {"Content-Type": "application/json"}
    resp.geturl.return_value = "https://api.deepseek.com/v1/tools/search"
    cm = MagicMock()
    cm.__enter__.return_value = resp
    cm.__exit__.return_value = False
    return cm


def _http_error(url: str, status: int, body: bytes | str, headers: dict | None = None) -> urllib.error.HTTPError:
    import io

    raw = body.encode("utf-8") if isinstance(body, str) else body
    return urllib.error.HTTPError(url, status, f"HTTP {status}", headers or {}, io.BytesIO(raw))


class TestDeepSeekImageSearch(unittest.TestCase):
    def setUp(self):
        settings_mod.reset_settings()
        cfg.reset_credential_cache()

    def tearDown(self):
        settings_mod.reset_settings()
        cfg.reset_credential_cache()

    # --- Gate 1: _MAX_QUERY_CHARS lifted from 128 to 10_000 ---

    @patch("urllib.request.urlopen")
    def test_text_search_preserves_500_and_10000_unicode_chars_and_clamps_above_10000(self, mock_urlopen):
        captured: list[dict] = []

        def fake_open(req, timeout=10.0):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _mock_http_response({"results": []})

        mock_urlopen.side_effect = fake_open
        provider = DeepSeekSearchProvider(api_key="sk-fake-key")

        q500 = "深" * 250 + "a" * 250
        ori500 = "问" * 250 + "b" * 250
        provider.search(q500, limit=5, ori_question=ori500)
        self.assertEqual(captured[-1]["query"], q500)
        self.assertEqual(captured[-1]["ori_question"], ori500)

        q10k = ("中" * 5_000) + ("x" * 5_000)
        ori10k = ("图" * 5_000) + ("y" * 5_000)
        provider.search(q10k, limit=5, ori_question=ori10k)
        self.assertEqual(len(captured[-1]["query"]), 10_000)
        self.assertEqual(captured[-1]["query"], q10k)
        self.assertEqual(len(captured[-1]["ori_question"]), 10_000)
        self.assertEqual(captured[-1]["ori_question"], ori10k)

        q_over = "z" * 10_050
        ori_over = "w" * 10_050
        provider.search(q_over, limit=5, ori_question=ori_over)
        self.assertEqual(len(captured[-1]["query"]), 10_000)
        self.assertEqual(len(captured[-1]["ori_question"]), 10_000)

    # --- Gate 2: Route isolation and balanced preset protection ---

    def test_balanced_preset_excludes_deepseek_and_timeout_setting_exists(self):
        self.assertEqual(
            settings_mod.DEFAULTS["presets"]["balanced"],
            ["brave", "tavily", "serpapi", "searxng", "residential_proxy", "duckduckgo"],
        )
        self.assertNotIn("deepseek", SearchClient(preset="balanced").cascade_names)
        self.assertEqual(settings_mod.DEFAULTS["providers"]["deepseek"]["image_search_timeout_s"], 20.0)

    @patch("search_sdk.deepseek_tools.search_images")
    def test_default_search_and_fusion_never_trigger_image_search(self, mock_search_images):
        client = SearchClient(preset="balanced", providers={})
        client.search("test query")
        client.search("test query", mode="fusion")
        mock_search_images.assert_not_called()

    # --- Gate 3: text_to_image positive & pre-flight validation ---

    @patch("urllib.request.urlopen")
    def test_text_to_image_success_and_response_model_protocol(self, mock_urlopen):
        sample_payload = {
            "results": [
                {
                    "title": "Mount Fuji Sunrise",
                    "url": "https://example.com/fuji",
                    "snippet": "Sunrise view over Lake Kawaguchiko.",
                    "summary": "Detailed photo summary.",
                    "rerank_score": 2.4,
                    "authority": 4,
                    "site_name": "Example Photos",
                    "site_icon": "https://example.com/icon.png",
                    "date": "2026-12-25T10:00:00+08:00",
                    "image": {
                        "originurl": "https://origin.example.com/fuji.jpg",
                        "url": "https://proxy.example.com/opaque-id-1",
                        "thumbnail_url": "https://proxy.example.com/opaque-thumb-1",
                        "image_alt": "Fuji at sunrise",
                    },
                    "content": [
                        {"type": "text", "text": "Intro text"},
                        {"type": "image", "img_url": "https://proxy.example.com/inline-1", "img_alt": "Inline"},
                        {"type": "text", "text": "Closing text"},
                    ],
                }
            ]
        }
        mock_urlopen.return_value = _mock_http_response(sample_payload)

        res = search_images(
            query="Mount Fuji sunrise",
            count=3,
            ori_question="Where is Mount Fuji sunrise best photographed?",
            localization="203.0.113.10",
            need_content=True,
            api_key="sk-test-key",
        )
        self.assertIsInstance(res, DirectImageSearchResponse)
        self.assertEqual(res.search_type, "text_to_image")
        self.assertEqual(res.engine, "direct")
        self.assertTrue(res.billable)
        self.assertTrue(res.success)
        self.assertEqual(res.total_results, 1)
        self.assertEqual(res.proxy_url_ttl_days, 7)
        self.assertIn("410", res.proxy_url_notice)
        self.assertIn("404", res.proxy_url_notice)
        self.assertIn("origin_url", res.proxy_url_notice)

        req = mock_urlopen.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-test-key")
        body = json.loads(req.data.decode("utf-8"))
        self.assertEqual(body["type"], "text_to_image")
        self.assertEqual(body["count"], 3)
        self.assertEqual(body["query"], "Mount Fuji sunrise")
        self.assertEqual(body["ori_question"], "Where is Mount Fuji sunrise best photographed?")
        self.assertEqual(body["localization"], "203.0.113.10")
        self.assertTrue(body["need_content"])
        self.assertNotIn("image", body)

        self.assertEqual(len(res), 1)
        item = res[0]
        self.assertIsInstance(item, ImageSearchResultItem)
        self.assertIsInstance(item.image, ImageAsset)
        self.assertEqual(item.image.origin_url, "https://origin.example.com/fuji.jpg")
        self.assertEqual(item.image.proxy_url, "https://proxy.example.com/opaque-id-1")
        self.assertEqual(item.image.thumbnail_url, "https://proxy.example.com/opaque-thumb-1")
        self.assertEqual(item.image.alt, "Fuji at sunrise")
        self.assertEqual(item.image.proxy_ttl_days, 7)
        self.assertEqual(item.rerank_score, 2.4)
        self.assertEqual(item.authority, 4)
        self.assertEqual(item.site_name, "Example Photos")
        self.assertEqual(item.site_icon, "https://example.com/icon.png")
        self.assertEqual(item.published_date, "2026-12-25T10:00:00+08:00")
        self.assertEqual([b.type for b in item.content_blocks], ["text", "image", "text"])
        self.assertEqual([i.title for i in res], ["Mount Fuji Sunrise"])

    @patch("urllib.request.urlopen")
    def test_text_to_image_preflight_rejections_make_zero_network_calls(self, mock_urlopen):
        valid_png = _make_png(16, 16)
        tmp_png = _SANDBOX_DIR / "t2i_conflict.png"
        tmp_png.write_bytes(valid_png)
        valid_b64 = base64.b64encode(valid_png).decode("ascii")

        bad_cases = [
            {"api_key": "sk-test"},
            {"query": "", "api_key": "sk-test"},
            {"query": "   \t\n", "api_key": "sk-test"},
            {"query": "a" * 10_001, "api_key": "sk-test"},
            {"query": "cat", "ori_question": "   ", "api_key": "sk-test"},
            {"query": "cat", "ori_question": "q" * 10_001, "api_key": "sk-test"},
            {"query": "cat", "count": 0, "api_key": "sk-test"},
            {"query": "cat", "count": 51, "api_key": "sk-test"},
            {"query": "cat", "count": True, "api_key": "sk-test"},
            {"query": "cat", "count": False, "api_key": "sk-test"},
            {"query": "cat", "count": "10", "api_key": "sk-test"},
            {"query": "cat", "search_type": "text_to_image", "image_url": "https://example.com/a.png", "api_key": "sk-test"},
            {"query": "cat", "search_type": "text_to_image", "image_path": str(tmp_png), "api_key": "sk-test"},
            {"query": "cat", "search_type": "text_to_image", "image_base64": valid_b64, "api_key": "sk-test"},
            {"query": "cat", "search_type": "text_to_image", "region": {"x_min": 0.1, "y_min": 0.1, "x_max": 0.8, "y_max": 0.8}, "api_key": "sk-test"},
            {"query": "cat", "region": {"x_min": 0.1, "y_min": 0.1, "x_max": 0.8, "y_max": 0.8}, "api_key": "sk-test"},
        ]
        for kwargs in bad_cases:
            with self.subTest(kwargs=list(kwargs.keys())), self.assertRaises(ValueError):
                search_images(**kwargs)
        self.assertEqual(mock_urlopen.call_count, 0)

    # --- Gate 4: image_to_image sources, magic bytes, dimensions, region, size limits ---

    @patch("urllib.request.urlopen")
    def test_image_url_success_and_rejections(self, mock_urlopen):
        mock_urlopen.return_value = _mock_http_response({"results": []})
        res = search_images(
            image_url="https://example.com/sample.jpg",
            region={"x_min": 0.1, "y_min": 0.2, "x_max": 0.8, "y_max": 0.9},
            api_key="sk-test",
        )
        self.assertEqual(res.search_type, "image_to_image")
        self.assertEqual(res.image_source, "https://example.com/sample.jpg")
        self.assertEqual(res.region, ImageRegion(x_min=0.1, y_min=0.2, x_max=0.8, y_max=0.9))
        self.assertFalse(res.billable)
        self.assertTrue(res.success)
        sent = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(sent["type"], "image_to_image")
        self.assertEqual(sent["image"]["url"], "https://example.com/sample.jpg")
        self.assertEqual(sent["image"]["region"], {"x_min": 0.1, "y_min": 0.2, "x_max": 0.8, "y_max": 0.9})
        self.assertNotIn("query", sent)

        mock_urlopen.reset_mock()
        bad_urls = [
            "ftp://example.com/a.jpg",
            "file:///etc/passwd",
            "https:///no-host.jpg",
            "https://user:pass@example.com/a.jpg",
            "https://user@example.com/a.jpg",
            "https://example.com/" + "a" * 8_193,
            "",
        ]
        for url in bad_urls:
            with self.subTest(url=url[:40]), self.assertRaises(ValueError):
                search_images(image_url=url, api_key="sk-test")
        self.assertEqual(mock_urlopen.call_count, 0)

    @patch("urllib.request.urlopen")
    def test_image_path_and_base64_and_mutual_exclusion(self, mock_urlopen):
        mock_urlopen.return_value = _mock_http_response({"results": []})
        png_bytes = _make_png(32, 24)
        b64_bytes = base64.b64encode(png_bytes).decode("ascii")

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "valid.png"
            path.write_bytes(png_bytes)
            res = search_images(image_path=str(path), query="", api_key="sk-test")
            self.assertEqual(res.image_source, str(path.resolve()))
            sent = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(sent["image"]["base64"], b64_bytes)
            self.assertFalse(sent["image"]["base64"].startswith("data:"))
            self.assertNotIn("query", sent)

            res_b64 = search_images(image_base64=b64_bytes, query="similar photo", api_key="sk-test")
            self.assertEqual(res_b64.image_source, f"base64:{len(png_bytes)}B")
            self.assertNotIn(b64_bytes[:16], res_b64.image_source)
            sent_b64 = json.loads(mock_urlopen.call_args.args[0].data.decode("utf-8"))
            self.assertEqual(sent_b64["query"], "similar photo")

            mock_urlopen.reset_mock()
            missing = Path(tmp) / "does-not-exist.png"
            with self.assertRaises(FileNotFoundError) as ctx:
                search_images(image_path=str(missing), api_key="sk-test")
            self.assertIn("not found", str(ctx.exception).lower())

            empty = Path(tmp) / "empty.png"
            empty.write_bytes(b"")
            with self.assertRaises(ValueError):
                search_images(image_path=str(empty), api_key="sk-test")

            fake = Path(tmp) / "fake.png"
            fake.write_bytes(b"BM\x36\x00\x00\x00not-a-supported-image")
            with self.assertRaises(ValueError):
                search_images(image_path=str(fake), api_key="sk-test")

            with self.assertRaises(ValueError):
                search_images(image_base64=f"data:image/png;base64,{b64_bytes}", api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_base64="!!!not-valid-base64!!!", api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_base64=base64.b64encode(b"plain text bytes").decode("ascii"), api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_url="https://example.com/a.png", query="   ", api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_url="https://example.com/a.png", query="q" * 10_001, api_key="sk-test")

            # Three-source mutual exclusion
            with self.assertRaises(ValueError):
                search_images(image_path=str(path), image_url="https://example.com/a.png", api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_path=str(path), image_base64=b64_bytes, api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_url="https://example.com/a.png", image_base64=b64_bytes, api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(image_path=str(path), image_url="https://example.com/a.png", image_base64=b64_bytes, api_key="sk-test")
            with self.assertRaises(ValueError):
                search_images(region={"x_min": 0.1, "y_min": 0.1, "x_max": 0.9, "y_max": 0.9}, api_key="sk-test")

            self.assertEqual(mock_urlopen.call_count, 0)

    @patch("urllib.request.urlopen")
    def test_pure_stdlib_formats_and_pixel_bounds(self, mock_urlopen):
        mock_urlopen.return_value = _mock_http_response({"results": []})
        valid_fixtures = [
            ("png_10", _make_png(10, 10)),
            ("png_8192", _make_png(8192, 8192)),
            ("jpeg_sof0", _make_jpeg(10, 10, sof_marker=0xC0)),
            ("jpeg_sof2", _make_jpeg(8192, 64, sof_marker=0xC2)),
            ("gif89a", _make_gif(16, 16, header=b"GIF89a")),
            ("gif87a", _make_gif(8192, 12, header=b"GIF87a")),
            ("webp_vp8", _make_webp_vp8(10, 10)),
            ("webp_vp8l", _make_webp_vp8l(8192, 8192)),
            ("webp_vp8x", _make_webp_vp8x(8192, 200)),
        ]
        for name, data in valid_fixtures:
            with self.subTest(valid=name):
                res = search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="sk-test")
                self.assertEqual(res.search_type, "image_to_image")

        mock_urlopen.reset_mock()
        invalid_fixtures = [
            ("png_1x1", _make_png(1, 1)),
            ("png_9x10", _make_png(9, 10)),
            ("png_10x9", _make_png(10, 9)),
            ("png_8193x100", _make_png(8193, 100)),
            ("png_100x8193", _make_png(100, 8193)),
            ("jpeg_9x10", _make_jpeg(9, 10)),
            ("gif_8193x10", _make_gif(8193, 10)),
            ("webp_vp8_9x9", _make_webp_vp8(9, 9)),
            ("webp_vp8l_8193x10", _make_webp_vp8l(8193, 10)),
            ("webp_vp8x_10x8193", _make_webp_vp8x(10, 8193)),
        ]
        for name, data in invalid_fixtures:
            with self.subTest(invalid=name), self.assertRaises(ValueError):
                search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="sk-test")
        self.assertEqual(mock_urlopen.call_count, 0)

    @patch("urllib.request.urlopen")
    def test_large_17mib_png_allowed_and_over_32mib_or_48mib_body_rejected(self, mock_urlopen):
        mock_urlopen.return_value = _mock_http_response({"results": []})
        base_png = _make_png(16, 16)
        needed = (17 * 1024 * 1024) - len(base_png) - 16
        big_17m = _make_png(16, 16, extra_bytes=max(needed, 1))
        self.assertGreater(len(big_17m), 16 * 1024 * 1024)
        self.assertLessEqual(len(big_17m), _MAX_IMAGE_BYTES)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big17.png"
            path.write_bytes(big_17m)
            res = search_images(image_path=str(path), api_key="sk-test")
            self.assertEqual(res.search_type, "image_to_image")

            mock_urlopen.reset_mock()
            over_32m = Path(tmp) / "over32.png"
            over_32m.write_bytes(base_png + b"\x00" * (_MAX_IMAGE_BYTES + 1 - len(base_png)))
            with self.assertRaises(ValueError):
                search_images(image_path=str(over_32m), api_key="sk-test")

            with self.assertRaises(ValueError):
                search_images(
                    query="cat",
                    localization="x" * (48 * 1024 * 1024 + 1024),
                    api_key="sk-test",
                )
            self.assertEqual(mock_urlopen.call_count, 0)

    def test_image_region_validation(self):
        self.assertEqual(ImageRegion(x_min=0.0, y_min=0.0, x_max=1.0, y_max=1.0).x_max, 1.0)
        invalid_regions = [
            {"x_min": -0.1, "y_min": 0.0, "x_max": 0.5, "y_max": 0.5},
            {"x_min": 0.0, "y_min": 0.0, "x_max": 1.1, "y_max": 0.5},
            {"x_min": 0.5, "y_min": 0.0, "x_max": 0.5, "y_max": 0.5},
            {"x_min": 0.7, "y_min": 0.0, "x_max": 0.3, "y_max": 0.5},
            {"x_min": 0.0, "y_min": 0.6, "x_max": 0.5, "y_max": 0.6},
            {"x_min": 0.0, "y_min": 0.8, "x_max": 0.5, "y_max": 0.2},
            {"x_min": math.nan, "y_min": 0.0, "x_max": 0.5, "y_max": 0.5},
            {"x_min": 0.0, "y_min": math.inf, "x_max": 0.5, "y_max": 0.5},
            {"x_min": False, "y_min": 0.0, "x_max": 0.5, "y_max": 0.5},
            {"x_min": 0.0, "y_min": 0.0, "x_max": True, "y_max": 0.5},
        ]
        for region in invalid_regions:
            with self.subTest(region=region), self.assertRaises(ValidationError):
                ImageRegion.model_validate(region)

    # --- Gate 5: content parsing, billable truth table, retries, proxy fetch ---

    @patch("urllib.request.urlopen")
    def test_content_blocks_defensive_parsing(self, mock_urlopen):
        payload = {
            "results": [
                {"title": "Array", "image": {}, "content": [{"type": "text", "text": "A"}, {"type": "image", "img_url": "https://img.test/1", "img_alt": "one"}, {"type": "video_card", "text": "extra"}]},
                {"title": "Empty", "image": {}, "content": []},
                {"title": "String", "image": {}, "content": "plain text fallback"},
                {"title": "Null", "image": {}, "content": None},
            ]
        }
        mock_urlopen.return_value = _mock_http_response(payload)
        res = search_images(query="shapes", need_content=True, api_key="sk-test")
        self.assertEqual(len(res.results), 4)
        self.assertEqual([b.type for b in res.results[0].content_blocks], ["text", "image", "video_card"])
        self.assertEqual(res.results[0].content_blocks[1].img_url, "https://img.test/1")
        self.assertEqual(res.results[1].content_blocks, [])
        self.assertEqual(res.results[2].content_blocks, [ImageContentBlock(type="text", text="plain text fallback")])
        self.assertEqual(res.results[3].content_blocks, [])

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_error_codes_and_retry_matrix(self, mock_urlopen, _mock_sleep):
        cases = [
            (_http_error("https://api.deepseek.com/v1/tools/search", 400, '{"error":{"message":"Content Exists Risk"}}'), "CONTENT_EXISTS_RISK", False, 1),
            (_http_error("https://api.deepseek.com/v1/tools/search", 400, '{"error":{"message":"bad field"}}'), "INVALID_REQUEST", False, 1),
            (_http_error("https://api.deepseek.com/v1/tools/search", 401, "unauthorized"), "AUTH_ERROR", False, 1),
            (_http_error("https://api.deepseek.com/v1/tools/search", 403, "forbidden"), "AUTH_ERROR", False, 1),
            (_http_error("https://api.deepseek.com/v1/tools/search", 402, "insufficient balance"), "INSUFFICIENT_BALANCE", False, 1),
            (_http_error("https://api.deepseek.com/v1/tools/search", 429, "rate limited"), "RATE_LIMITED", True, 2),
            (_http_error("https://api.deepseek.com/v1/tools/search", 503, "busy"), "IMAGE_PREPROCESS_BUSY", True, 2),
            (_http_error("https://api.deepseek.com/v1/tools/search", 504, "gateway timeout"), "UPSTREAM_TIMEOUT", False, 1),
            (urllib.error.URLError("connection refused"), "NETWORK_ERROR", False, 1),
        ]
        for side_effect, expected_code, expected_retryable, expected_calls in cases:
            with self.subTest(expected_code=expected_code):
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = side_effect
                with self.assertRaises(DeepSeekAPIError) as ctx:
                    search_images(query="test", api_key="sk-test", max_retries=1)
                self.assertEqual(ctx.exception.error_code, expected_code)
                self.assertEqual(ctx.exception.retryable, expected_retryable)
                self.assertFalse(ctx.exception.billable)
                self.assertEqual(mock_urlopen.call_count, expected_calls)

        # Non-JSON body
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = _mock_http_response(b"<html>bad</html>")
        with self.assertRaises(DeepSeekAPIError) as ctx:
            search_images(query="test", api_key="sk-test", max_retries=1)
        self.assertEqual(ctx.exception.error_code, "INVALID_RESPONSE")
        self.assertFalse(ctx.exception.billable)
        self.assertEqual(mock_urlopen.call_count, 1)

        # 429 recovers on retry
        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = [
            _http_error("https://api.deepseek.com/v1/tools/search", 429, "slow down", {"Retry-After": "0"}),
            _mock_http_response({"results": [{"title": "Recovered", "image": {}}]}),
        ]
        res = search_images(query="recover", api_key="sk-test", max_retries=1)
        self.assertEqual(mock_urlopen.call_count, 2)
        self.assertTrue(res.billable)
        self.assertEqual(res.results[0].title, "Recovered")

    @patch("urllib.request.build_opener")
    def test_fetch_image_proxy_strips_auth_and_maps_410_and_404(self, mock_build_opener):
        mock_opener = MagicMock()
        mock_build_opener.return_value = mock_opener
        mock_opener.open.return_value = _mock_http_response(
            _make_png(16, 16),
            headers={"Content-Type": "image/png"},
        )
        body, content_type = fetch_image_proxy("https://proxy.example.com/opaque-image")
        self.assertTrue(body.startswith(b"\x89PNG"))
        self.assertEqual(content_type, "image/png")
        req = mock_opener.open.call_args.args[0]
        header_keys = {k.lower() for k, _v in req.header_items()} | {k.lower() for k in req.headers}
        self.assertNotIn("authorization", header_keys)
        self.assertNotIn("x-api-key", header_keys)

        mock_opener.open.reset_mock()
        mock_opener.open.side_effect = _http_error("https://proxy.example.com/expired", 410, "gone")
        with self.assertRaises(DeepSeekAPIError) as ctx_410:
            fetch_image_proxy("https://proxy.example.com/expired")
        self.assertEqual(ctx_410.exception.status_code, 410)
        self.assertEqual(ctx_410.exception.error_code, "PROXY_IMAGE_EXPIRED")
        self.assertFalse(ctx_410.exception.retryable)
        self.assertFalse(ctx_410.exception.billable)
        self.assertIn("7", str(ctx_410.exception))
        self.assertIn("origin_url", str(ctx_410.exception))
        self.assertEqual(mock_opener.open.call_count, 1)

        mock_opener.open.reset_mock()
        mock_opener.open.side_effect = _http_error("https://proxy.example.com/bad", 404, "not found")
        with self.assertRaises(DeepSeekAPIError) as ctx_404:
            fetch_image_proxy("https://proxy.example.com/bad")
        self.assertEqual(ctx_404.exception.status_code, 404)
        self.assertEqual(ctx_404.exception.error_code, "PROXY_IMAGE_INVALID")
        self.assertFalse(ctx_404.exception.retryable)
        self.assertFalse(ctx_404.exception.billable)
        self.assertEqual(mock_opener.open.call_count, 1)

        mock_opener.open.reset_mock()
        mock_opener.open.side_effect = None
        for bad_url in ("file:///tmp/a.png", "https://user:pass@proxy.example.com/a.png"):
            with self.assertRaises(ValueError):
                fetch_image_proxy(bad_url)
        self.assertEqual(mock_opener.open.call_count, 0)

    def test_client_exposes_search_images_method(self):
        client = SearchClient(preset="deepseek")
        with patch("search_sdk.client._deepseek_search_images") as mock_fn:
            mock_fn.return_value = DirectImageSearchResponse(search_type="text_to_image", query="ocean")
            res = client.search_images(query="ocean", count=2)
        self.assertEqual(res.query, "ocean")
        mock_fn.assert_called_once()

    # --- Commit 2 regressions: B-01 PNG, B-02 WebP/GIF/JPEG, B-03 redaction, proxy redirects ---

    @patch("urllib.request.urlopen")
    def test_b01_png_container_chunk_chain_and_crc_rejections(self, mock_urlopen):
        ihdr_data = struct.pack(">IIBBBBB", 10, 10, 8, 2, 0, 0, 0)
        ihdr_chunk = _png_chunk(b"IHDR", ihdr_data)
        idat_chunk = _png_chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00", level=0))
        iend_chunk = _png_chunk(b"IEND", b"")
        sig = b"\x89PNG\r\n\x1a\n"

        bad_ihdr_crc = ihdr_chunk[:-1] + bytes([ihdr_chunk[-1] ^ 0xFF])
        bad_idat_crc = idat_chunk[:-1] + bytes([idat_chunk[-1] ^ 0xFF])
        ihdr_len_12 = struct.pack(">I", 12) + b"IHDR" + ihdr_data[:12] + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr_data[:12]) & 0xFFFFFFFF)
        corrupt_tail_overflow = struct.pack(">I", 0xFFFFFFFF) + b"tEXt" + b"junk"
        non_empty_iend = _png_chunk(b"IEND", b"\x00")

        malformed = [
            ("truncated_ihdr_24b", sig + ihdr_chunk[:16]),
            ("ihdr_length_12", sig + ihdr_len_12 + idat_chunk + iend_chunk),
            ("bad_ihdr_crc", sig + bad_ihdr_crc + idat_chunk + iend_chunk),
            ("bad_idat_crc", sig + ihdr_chunk + bad_idat_crc + iend_chunk),
            ("trailing_overflow_chunk", sig + ihdr_chunk + idat_chunk + corrupt_tail_overflow),
            ("missing_idat", sig + ihdr_chunk + iend_chunk),
            ("missing_iend", sig + ihdr_chunk + idat_chunk),
            ("trailing_bytes_after_iend", sig + ihdr_chunk + idat_chunk + iend_chunk + b"garbage"),
            ("non_empty_iend", sig + ihdr_chunk + idat_chunk + non_empty_iend),
        ]
        for name, data in malformed:
            with self.subTest(png=name), self.assertRaises(ValueError):
                search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="dummy-key-value")
        self.assertEqual(mock_urlopen.call_count, 0)

    @patch("urllib.request.urlopen")
    def test_b02_webp_riff_size_padding_and_gif_jpeg_truncations(self, mock_urlopen):
        valid_vp8x = _make_webp_vp8x(10, 10)
        riff_too_large = b"RIFF" + struct.pack("<I", 1000) + valid_vp8x[8:]
        trailing_junk = valid_vp8x + b"JUNK"
        vp8x_chunk_oob = b"RIFF" + struct.pack("<I", 4 + 18) + b"WEBP" + b"VP8X" + struct.pack("<I", 50) + valid_vp8x[20:]
        vp8l_no_pad = _make_webp_vp8l(10, 10, include_padding=False)
        vp8x_plus_bad_chunk = (
            b"RIFF" + struct.pack("<I", len(valid_vp8x[8:]) + 10) + valid_vp8x[8:]
            + b"EXIF" + struct.pack("<I", 20) + b"ab"
        )
        gif_truncated_10b = b"GIF89a" + struct.pack("<HH", 16, 16)
        gif_truncated_gct = b"GIF89a" + struct.pack("<HHBBB", 16, 16, 0x82, 0, 0) + b"\x00" * 6
        jpeg_short_sof = b"\xff\xd8\xff\xc0" + struct.pack(">H", 7) + b"\x08\x00\x10\x00\x10"
        jpeg_trailing_trunc = _make_jpeg(16, 16)[:-2] + b"\xff\xe1\x00\x20short"

        malformed = [
            ("webp_riff_size_1000_len_30", riff_too_large),
            ("webp_trailing_junk", trailing_junk),
            ("webp_chunk_oob", vp8x_chunk_oob),
            ("webp_vp8l_missing_pad", vp8l_no_pad),
            ("webp_bad_extra_chunk", vp8x_plus_bad_chunk),
            ("gif_truncated_10b", gif_truncated_10b),
            ("gif_truncated_gct", gif_truncated_gct),
            ("jpeg_short_sof", jpeg_short_sof),
            ("jpeg_trailing_truncated_marker", jpeg_trailing_trunc),
        ]
        for name, data in malformed:
            with self.subTest(image=name), self.assertRaises(ValueError):
                search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="dummy-key-value")
        self.assertEqual(mock_urlopen.call_count, 0)

    @patch("time.sleep")
    @patch("urllib.request.urlopen")
    def test_b03_error_body_and_raw_payload_redaction(self, mock_urlopen, _mock_sleep):
        sentinel = "qa-sentinel-" + "token-99887766"
        sk_like = "sk-" + "live9988776655443322"
        long_b64 = base64.b64encode(b"secret-image-bytes-" * 8).decode("ascii")
        self.assertGreaterEqual(len(long_b64), 100)
        data_uri = f"data:image/png;base64,{long_b64}"

        error_cases = [
            (400, f'{{"error":{{"message":"Content Exists Risk echoed {sentinel} {sk_like} {long_b64}"}}}}', "CONTENT_EXISTS_RISK"),
            (400, f'{{"error":{{"message":"bad req {sentinel} {data_uri}"}}}}', "INVALID_REQUEST"),
            (401, f"unauthorized Bearer {sentinel} {long_b64}", "AUTH_ERROR"),
            (402, f"insufficient balance key={sentinel} b64={long_b64}", "INSUFFICIENT_BALANCE"),
            (403, f"forbidden x-api-key: {sentinel} {long_b64}", "AUTH_ERROR"),
            (504, f"gateway timeout {sentinel} {sk_like} {long_b64}", "UPSTREAM_TIMEOUT"),
        ]
        for status, body_text, expected_code in error_cases:
            with self.subTest(status=status, code=expected_code):
                mock_urlopen.reset_mock()
                mock_urlopen.side_effect = _http_error("https://api.deepseek.com/v1/tools/search", status, body_text)
                with self.assertRaises(DeepSeekAPIError) as ctx:
                    search_images(query="redact", api_key=sentinel, max_retries=0)
                self.assertEqual(ctx.exception.error_code, expected_code)
                self.assertFalse(ctx.exception.billable)
                for leak in (sentinel, sk_like, long_b64):
                    self.assertNotIn(leak, str(ctx.exception))
                    self.assertNotIn(leak, ctx.exception.body_excerpt)

        mock_urlopen.reset_mock()
        mock_urlopen.side_effect = None
        mock_urlopen.return_value = _mock_http_response({
            "results": [
                {
                    "title": "Result With Echo",
                    "url": "https://example.com/page",
                    "snippet": "Normal snippet",
                    "image": {
                        "originurl": "https://origin.example.com/photo.jpg",
                        "url": "https://proxy.example.com/opaque-200",
                    },
                    "echo": f"{sentinel} Bearer {sk_like} {long_b64}",
                    "nested": {"base64": long_b64, "api_key": sentinel, "safe": "kept"},
                }
            ]
        })
        res = search_images(query="redact ok", api_key=sentinel)
        self.assertTrue(res.billable)
        raw_dump = json.dumps(res.results[0].raw)
        for leak in (sentinel, sk_like, long_b64):
            self.assertNotIn(leak, raw_dump)
        self.assertEqual(res.results[0].raw["nested"]["safe"], "kept")
        self.assertEqual(res.results[0].image.origin_url, "https://origin.example.com/photo.jpg")

    def test_fetch_image_proxy_loopback_redirects_and_redaction(self):
        from search_sdk.deepseek_tools import _ProxyRedirectHandler

        png_data = _make_png(16, 16)
        sentinel = "qa-proxy-" + "sentinel-112233"
        long_b64 = base64.b64encode(b"proxy-secret-bytes-" * 8).decode("ascii")
        target_log: list[dict] = []

        class TargetHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                target_log.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })
                if self.path == "/img.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png_data)))
                    self.end_headers()
                    self.wfile.write(png_data)
                    return
                if self.path == "/expired":
                    body = f"gone {sentinel} {long_b64}".encode()
                    self.send_response(410)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        target_srv = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target_port = target_srv.server_address[1]
        target_thread = threading.Thread(target=target_srv.serve_forever, daemon=True)
        target_thread.start()

        hop_log: list[dict] = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                hop_log.append({
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                })
                locations = {
                    "/r302-same": f"http://127.0.0.1:{redirect_port}/final.png",
                    "/r307-cross": f"http://127.0.0.1:{target_port}/img.png",
                    "/r-file": "file:///etc/passwd",
                    "/r-ftp": "ftp://example.com/a.png",
                    "/r-userinfo": f"http://user:pass@127.0.0.1:{target_port}/secret",
                }
                if self.path == "/final.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png_data)))
                    self.end_headers()
                    self.wfile.write(png_data)
                    return
                if self.path in locations:
                    status = 307 if self.path == "/r307-cross" else 302
                    self.send_response(status)
                    self.send_header("Location", locations[self.path])
                    self.end_headers()
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, format, *args):
                return

        redirect_srv = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect_port = redirect_srv.server_address[1]
        redirect_thread = threading.Thread(target=redirect_srv.serve_forever, daemon=True)
        redirect_thread.start()

        try:
            body, ctype = fetch_image_proxy(f"http://127.0.0.1:{redirect_port}/r302-same")
            self.assertEqual(body, png_data)
            self.assertEqual(ctype, "image/png")

            body_cross, ctype_cross = fetch_image_proxy(f"http://127.0.0.1:{redirect_port}/r307-cross")
            self.assertEqual(body_cross, png_data)
            self.assertEqual(ctype_cross, "image/png")

            for entry in hop_log + target_log:
                self.assertNotIn("authorization", entry["headers"])
                self.assertNotIn("x-api-key", entry["headers"])

            target_calls_before_bad = len(target_log)
            for bad_path in ("/r-file", "/r-ftp", "/r-userinfo"):
                with self.subTest(redirect=bad_path), self.assertRaises(DeepSeekAPIError) as ctx_bad:
                    fetch_image_proxy(f"http://127.0.0.1:{redirect_port}{bad_path}")
                self.assertIsNone(ctx_bad.exception.status_code)
                self.assertEqual(ctx_bad.exception.error_code, "INVALID_URL")
                self.assertFalse(ctx_bad.exception.retryable)
                self.assertFalse(ctx_bad.exception.billable)
                self.assertNotIn("user:pass", str(ctx_bad.exception))
            self.assertEqual(len(target_log), target_calls_before_bad)

            key_env = "DEEPSEEK_" + "API_KEY"
            with patch.dict("os.environ", {key_env: sentinel}), self.assertRaises(DeepSeekAPIError) as ctx_410:
                fetch_image_proxy(f"http://127.0.0.1:{target_port}/expired")
            self.assertEqual(ctx_410.exception.status_code, 410)
            self.assertEqual(ctx_410.exception.error_code, "PROXY_IMAGE_EXPIRED")
            self.assertIn("7", str(ctx_410.exception))
            self.assertIn("origin_url", str(ctx_410.exception))
            self.assertNotIn(sentinel, str(ctx_410.exception))
            self.assertNotIn(long_b64, str(ctx_410.exception))
            self.assertNotIn(sentinel, ctx_410.exception.body_excerpt)
            self.assertNotIn(long_b64, ctx_410.exception.body_excerpt)

            handler = _ProxyRedirectHandler()
            orig_req = urllib.request.Request(
                f"http://127.0.0.1:{redirect_port}/r302-same",
                headers={"Authorization": f"Bearer {sentinel}", "x-api-key": sentinel, "Accept": "image/*"},
            )
            orig_req.add_unredirected_header("Proxy-Authorization", f"Basic {sentinel}")
            redirected = handler.redirect_request(orig_req, None, 302, "Found", {}, f"http://127.0.0.1:{target_port}/img.png")
            all_keys = {k.lower() for k in redirected.headers} | {k.lower() for k in redirected.unredirected_hdrs}
            self.assertNotIn("authorization", all_keys)
            self.assertNotIn("x-api-key", all_keys)
            self.assertNotIn("proxy-authorization", all_keys)
            self.assertIn("accept", all_keys)
        finally:
            redirect_srv.shutdown()
            redirect_srv.server_close()
            target_srv.shutdown()
            target_srv.server_close()

    @patch("urllib.request.urlopen")
    def test_b04_jpeg_state_machine_rejections_and_valid_matrix(self, mock_urlopen):
        from search_sdk.deepseek_tools import _inspect_jpeg

        exif_seg = _jpeg_segment(0xE1, b"Exif\x00\x00" + b"\xff\xd8" + _make_jpeg_sof(4, 4) + _make_jpeg_sos() + b"\xff\xd9")
        com_seg = _jpeg_segment(0xFE, b"camera comment")
        dht_seg = _jpeg_segment(0xC4, b"\x00" + b"\x00" * 16)
        sof_16 = _make_jpeg_sof(16, 16)
        sos_ok = _make_jpeg_sos(b"\x12\x34")

        malformed = [
            ("sof_truncated", b"\xff\xd8\xff\xc0" + struct.pack(">H", 7) + b"\x08\x00\x10\x00\x10"),
            ("missing_sos_and_eoi", b"\xff\xd8" + exif_seg + com_seg + sof_16),
            ("missing_sos_with_eoi", b"\xff\xd8" + sof_16 + b"\xff\xd9"),
            ("sos_missing_eoi", b"\xff\xd8" + sof_16 + sos_ok),
            ("sos_trailing_truncated_marker", b"\xff\xd8" + sof_16 + sos_ok + b"\xff\xe1\x00\x20short"),
            ("sos_trailing_seg_len_lt_2", b"\xff\xd8" + sof_16 + sos_ok + b"\xff\xe1\x00\x01\xff\xd9"),
            ("sos_before_sof", b"\xff\xd8" + sos_ok + sof_16 + b"\xff\xd9"),
            ("sos_header_len_lt_6", b"\xff\xd8" + sof_16 + b"\xff\xda\x00\x04\x01\x00\xff\xd9"),
            ("sof_after_sos", b"\xff\xd8" + sof_16 + sos_ok + sof_16 + b"\xff\xd9"),
            ("nested_soi", b"\xff\xd8\xff\xd8" + sof_16 + sos_ok + b"\xff\xd9"),
            ("stray_ff00_before_sos", b"\xff\xd8\xff\x00" + sof_16 + sos_ok + b"\xff\xd9"),
            ("eof_after_ff_in_scan", b"\xff\xd8" + sof_16 + _make_jpeg_sos(b"\x11\xff")),
        ]
        for name, data in malformed:
            with self.subTest(invalid_jpeg=name), self.assertRaises(ValueError):
                search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="dummy-key-value")
        self.assertEqual(mock_urlopen.call_count, 0)

        mock_urlopen.return_value = _mock_http_response({"results": []})
        valid_cases = [
            ("sof0", _make_jpeg(16, 24, sof_marker=0xC0), 16, 24),
            ("sof1", _make_jpeg(32, 18, sof_marker=0xC1), 32, 18),
            ("sof2", _make_jpeg(64, 48, sof_marker=0xC2), 64, 48),
            ("exif_embedded_thumb_and_com", b"\xff\xd8" + exif_seg + com_seg + _make_jpeg_sof(40, 30) + sos_ok + b"\xff\xd9", 40, 30),
            (
                "fill_ff_bytes_between_markers",
                b"\xff\xd8\xff\xff" + _jpeg_segment(0xE0, b"JFIF\x00") + b"\xff\xff" + _make_jpeg_sof(20, 22) + b"\xff\xff" + sos_ok + b"\xff\xff\xd9",
                20,
                22,
            ),
            (
                "entropy_byte_stuffing_and_rst0",
                b"\xff\xd8" + _make_jpeg_sof(24, 28) + _make_jpeg_sos(b"\x01\xff\x00\x02\xff\xd0\x03\xff\xff\xd0\x04") + b"\xff\xd9",
                24,
                28,
            ),
            (
                "progressive_multiscan_sof2",
                b"\xff\xd8" + _make_jpeg_sof(80, 60, sof_marker=0xC2) + dht_seg
                + _make_jpeg_sos(b"\x10\xff\x00\xff\xd0\x20") + dht_seg
                + _make_jpeg_sos(b"\x30\x40") + b"\xff\xd9",
                80,
                60,
            ),
        ]
        for name, data, exp_w, exp_h in valid_cases:
            with self.subTest(valid_jpeg=name):
                self.assertEqual(_inspect_jpeg(data), ("image/jpeg", exp_w, exp_h))
                res = search_images(image_base64=base64.b64encode(data).decode("ascii"), api_key="dummy-key-value")
                self.assertEqual(res.search_type, "image_to_image")


if __name__ == "__main__":
    unittest.main()

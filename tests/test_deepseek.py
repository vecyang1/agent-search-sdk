"""Unit tests for DeepSeek search, fetch, and reverse image search integration."""

import tests._sandbox as sandbox  # noqa: F401

import base64
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from search_sdk import config as cfg
from search_sdk import settings as settings_mod
from search_sdk.client import SearchClient
from search_sdk.deepseek_tools import fetch_url, reverse_image_search
from search_sdk.providers.deepseek import DeepSeekSearchProvider


class TestDeepSeekTools(unittest.TestCase):
    def setUp(self):
        settings_mod.reset_settings()
        cfg.reset_credential_cache()

    def tearDown(self):
        settings_mod.reset_settings()
        cfg.reset_credential_cache()

    def test_deepseek_key_from_env(self):
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "test-deepseek-0001"}):
            r = cfg.resolve_deepseek()
        self.assertEqual(r.value, "test-deepseek-0001")
        self.assertEqual(r.source, "env:DEEPSEEK_API_KEY")

    def test_deepseek_provider_unconfigured_without_key(self):
        p = DeepSeekSearchProvider(api_key=None)
        self.assertFalse(p.is_configured())
        with self.assertRaises(RuntimeError):
            p.search("test")

    @patch("urllib.request.urlopen")
    def test_fetch_url_success(self, mock_urlopen):
        mock_resp = MagicMock()
        mock_resp.read.return_value = json.dumps({
            "title": "DeepSeek API Docs",
            "content": "# Search\n\nOfficial Search endpoint.",
        }).encode("utf-8")
        mock_urlopen.return_value.__enter__.return_value = mock_resp

        res = fetch_url("https://api-docs.deepseek.com/guides/search/", api_key="sk-fake")
        self.assertTrue(res.success)
        self.assertEqual(res.title, "DeepSeek API Docs")
        self.assertIn("Official Search endpoint", res.content)

    def test_fetch_url_rejects_invalid_scheme(self):
        with self.assertRaises(ValueError):
            fetch_url("file:///etc/passwd", api_key="sk-fake")

    @patch("urllib.request.urlopen")
    def test_reverse_image_search_success(self, mock_urlopen):
        tiny_png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        )
        with tempfile.TemporaryDirectory() as tmp:
            img_path = Path(tmp) / "probe.png"
            img_path.write_bytes(tiny_png)

            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({
                "stop_reason": "end_turn",
                "content": [
                    {"type": "server_tool_use", "id": "t1", "name": "deepseek_web_search", "kind": "image_search", "input": {}},
                    {
                        "type": "web_search_tool_result",
                        "tool_use_id": "t1",
                        "kind": "image_search",
                        "content": [
                            {"type": "web_search_result", "url": "https://example.com/origin", "title": "Origin", "image_url": "https://example.com/img.png"}
                        ],
                    },
                    {
                        "type": "text",
                        "text": "Found original image source.",
                        "citations": [{"url": "https://example.com/origin", "title": "Origin", "cited_text": "..."}],
                    },
                ],
            }).encode("utf-8")
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            res = reverse_image_search(str(img_path), api_key="sk-fake")
            self.assertTrue(res.success)
            self.assertEqual(res.answer, "Found original image source.")
            self.assertIn("https://example.com/img.png", res.image_urls)
            self.assertIn("https://example.com/origin", res.image_urls)
            self.assertEqual(len(res.tool_calls), 1)
            self.assertEqual(len(res.citations), 1)

    def test_client_exposes_fetch_and_image_methods(self):
        client = SearchClient(preset="deepseek")
        self.assertIn("deepseek", client.providers)
        self.assertTrue(callable(client.fetch))
        self.assertTrue(callable(client.reverse_image_search))


if __name__ == "__main__":
    unittest.main()

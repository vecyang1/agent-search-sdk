"""DeepSeek Official Fetch (/v1/tools/fetch) and Reverse Image Search (deepseek_web_search)."""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import http as sdk_http
from .config import deepseek_api_key
from .models import FetchResponse, ImageSearchResponse
from .settings import get_settings

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_DEFAULT_IMAGE_PROMPT = "请以图搜图，识别图片内容并找出原始出处和相关网页链接。"


def _validate_public_http_url(url: str) -> str:
    cleaned = (url or "").strip()
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid HTTP(S) URL: {url!r}")
    return cleaned


def fetch_url(
    url: str,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    timeout: Optional[float] = None,
) -> FetchResponse:
    """Fetch a public URL as clean Markdown via DeepSeek /v1/tools/fetch."""
    target = _validate_public_http_url(url)
    cfg = get_settings().get("providers.deepseek") or {}
    key = (api_key or deepseek_api_key() or "").strip()
    if not key:
        raise RuntimeError("DeepSeek API key not configured")

    endpoint_base = str(base_url or cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    req_timeout = float(timeout if timeout is not None else cfg.get("fetch_timeout_s", 30.0))
    policy = sdk_http.RetryPolicy.from_settings()
    start = time.perf_counter()

    try:
        resp = sdk_http.request(
            f"{endpoint_base}/v1/tools/fetch",
            method="POST",
            data=json.dumps({"url": target}, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            timeout=req_timeout,
            policy=policy,
        )
        data = resp.json()
    except sdk_http.HTTPStatusError as exc:
        raise RuntimeError(f"DeepSeek Fetch HTTP {exc.status}: {exc.body_text}") from exc
    except sdk_http.TransportError as exc:
        raise RuntimeError(f"DeepSeek Fetch network error: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError(f"DeepSeek Fetch returned non-JSON body: {exc}") from exc

    content = str(data.get("content") or "")
    if not content.strip():
        raise RuntimeError("DeepSeek Fetch returned empty page content")

    return FetchResponse(
        url=target,
        title=data.get("title"),
        content=content,
        provider="deepseek",
        execution_time_ms=round((time.perf_counter() - start) * 1000, 1),
        success=True,
    )


def reverse_image_search(
    image_path: str,
    prompt: str = _DEFAULT_IMAGE_PROMPT,
    api_key: Optional[str] = None,
    base_url: Optional[str] = None,
    model: Optional[str] = None,
    timeout: Optional[float] = None,
    thinking: bool = False,
    max_tokens: int = 1500,
) -> ImageSearchResponse:
    """Reverse-search a local image via DeepSeek Flash Anthropic Messages + deepseek_web_search."""
    path = Path(image_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Image file not found: {path}")

    media_type = _IMAGE_MIME.get(path.suffix.lower())
    if not media_type:
        raise ValueError(f"Unsupported image extension {path.suffix!r}. Use PNG, JPEG, WebP, or GIF.")

    raw_bytes = path.read_bytes()
    if not raw_bytes or len(raw_bytes) > _MAX_IMAGE_BYTES:
        raise ValueError(f"Image must be 1 byte to {_MAX_IMAGE_BYTES} bytes (got {len(raw_bytes)}).")

    cfg = get_settings().get("providers.deepseek") or {}
    key = (api_key or deepseek_api_key() or "").strip()
    if not key:
        raise RuntimeError("DeepSeek API key not configured")

    endpoint_base = str(base_url or cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    chosen_model = str(model or cfg.get("model") or "deepseek-flash")
    req_timeout = float(timeout if timeout is not None else cfg.get("image_timeout_s", 60.0))
    policy = sdk_http.RetryPolicy.from_settings()
    start = time.perf_counter()

    b64_data = base64.b64encode(raw_bytes).decode("ascii")
    payload = {
        "model": chosen_model,
        "max_tokens": int(max_tokens),
        "thinking": {"type": "enabled" if thinking else "disabled"},
        "tools": [{"type": "deepseek_web_search", "name": "deepseek_web_search"}],
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": b64_data,
                        },
                    },
                    {"type": "text", "text": (prompt or _DEFAULT_IMAGE_PROMPT).strip()},
                ],
            }
        ],
    }

    try:
        resp = sdk_http.request(
            f"{endpoint_base}/anthropic/v1/messages",
            method="POST",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "x-api-key": key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            },
            timeout=req_timeout,
            policy=policy,
        )
        data = resp.json()
    except sdk_http.HTTPStatusError as exc:
        raise RuntimeError(f"DeepSeek Image Search HTTP {exc.status}: {exc.body_text}") from exc
    except sdk_http.TransportError as exc:
        raise RuntimeError(f"DeepSeek Image Search network error: {exc}") from exc
    except ValueError as exc:
        raise RuntimeError(f"DeepSeek Image Search returned non-JSON body: {exc}") from exc

    blocks = data.get("content")
    if not isinstance(blocks, list):
        raise RuntimeError("DeepSeek Image Search returned missing content blocks")

    text_parts: List[str] = []
    citations: List[Dict[str, Any]] = []
    tool_calls: List[Dict[str, Any]] = []
    tool_results: List[Dict[str, Any]] = []
    image_urls: List[str] = []
    seen_urls = set()

    for block in blocks:
        kind = block.get("type")
        if kind == "text":
            text_parts.append(str(block.get("text") or ""))
            for cit in block.get("citations") or []:
                citations.append({
                    "url": cit.get("url"),
                    "title": cit.get("title"),
                    "cited_text": cit.get("cited_text"),
                })
        elif kind == "server_tool_use":
            tool_calls.append({
                "id": block.get("id"),
                "name": block.get("name"),
                "kind": block.get("kind"),
                "input": block.get("input"),
            })
        elif kind in ("web_search_tool_result", "web_fetch_tool_result"):
            raw_content = block.get("content")
            entries = raw_content if isinstance(raw_content, list) else [raw_content] if isinstance(raw_content, dict) else []
            cleaned_entries: List[Dict[str, Any]] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                cleaned = {
                    k: entry[k]
                    for k in ("type", "error_code", "url", "title", "snippet", "image_url")
                    if k in entry
                }
                cleaned_entries.append(cleaned)
                for url_field in ("image_url", "url"):
                    u = cleaned.get(url_field)
                    if isinstance(u, str) and u.startswith(("http://", "https://")) and u not in seen_urls:
                        seen_urls.add(u)
                        image_urls.append(u)
            tool_results.append({
                "tool_use_id": block.get("tool_use_id"),
                "kind": block.get("kind"),
                "entries": cleaned_entries,
            })

    stop_reason = data.get("stop_reason")
    answer = "" if stop_reason == "refusal" else "".join(text_parts)
    return ImageSearchResponse(
        image_path=str(path),
        prompt=(prompt or _DEFAULT_IMAGE_PROMPT).strip(),
        answer=answer,
        citations=citations,
        image_urls=image_urls,
        tool_calls=tool_calls,
        tool_results=tool_results,
        provider="deepseek",
        model=chosen_model,
        execution_time_ms=round((time.perf_counter() - start) * 1000, 1),
        success=(stop_reason != "refusal"),
        error="Model refused request" if stop_reason == "refusal" else None,
    )

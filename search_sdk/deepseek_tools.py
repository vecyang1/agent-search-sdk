"""DeepSeek Official Fetch (/v1/tools/fetch) and Reverse Image Search (deepseek_web_search)."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import struct
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from . import http as sdk_http
from .config import deepseek_api_key
from .models import (
    DEFAULT_PROXY_URL_NOTICE,
    DirectImageSearchResponse,
    FetchResponse,
    ImageAsset,
    ImageRegion,
    ImageSearchResponse,
    ImageSearchResultItem,
    parse_image_content_blocks,
)
from .settings import get_settings

_IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
_MAX_IMAGE_BYTES = 16 * 1024 * 1024
_DIRECT_MAX_IMAGE_BYTES = 32 * 1024 * 1024
_DIRECT_MAX_BODY_BYTES = 48 * 1024 * 1024
_DIRECT_MIN_IMAGE_PX = 10
_DIRECT_MAX_IMAGE_PX = 8_192
_DIRECT_MAX_QUERY_CHARS = 10_000
_DIRECT_MAX_URL_CHARS = 8_192
_DIRECT_MIN_COUNT = 1
_DIRECT_MAX_COUNT = 50
_DEFAULT_DIRECT_IMAGE_TIMEOUT_S = 20.0
_DIRECT_RETRY_STATUSES = (429, 503)
_BODY_EXCERPT_CHARS = 500
_BODY_SANITIZE_SCAN_BYTES = 65_536
_JPEG_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
})
_AUTH_HEADER_NAMES = frozenset({"authorization", "x-api-key", "proxy-authorization"})
_SENSITIVE_KEY_TOKENS = ("authorization", "x-api-key", "api_key", "apikey", "api-key", "token", "secret", "password", "credential")
_DATA_URI_B64_RE = re.compile(
    r"data:[a-zA-Z0-9.+/-]+(?:;[a-zA-Z0-9=._-]+)*;base64,[A-Za-z0-9+/=_-]+",
    re.IGNORECASE,
)
_KV_BASE64_RE = re.compile(
    r'(?i)(["\']?base64["\']?\s*[:=]\s*["\']?)([A-Za-z0-9+/=_-]{16,})(["\']?)',
)
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+([^\s\"',;\]}]+)")
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(authorization|x-api-key|proxy-authorization)(\s*[:=]\s*[\"']?)([^\r\n\"',;}]+)",
)
_KV_SECRET_RE = re.compile(
    r"""(?i)(["']?(?:[a-z0-9_.-]*(?:api_key|apikey|api-key|access_token|auth_token|token|secret|password|credential|key))["']?\s*[:=]\s*["']?)((?!null\b|none\b|true\b|false\b|\[REDACTED\])[^\s"',;\]}]+)""",
)
_KEY_PREFIX_RE = re.compile(r"\b(?:sk|ds|rk|ak)-[A-Za-z0-9._-]{6,}\b")
_LONG_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{62,}[A-Za-z0-9+/=]{2,}(?![A-Za-z0-9+/=])")
_DEFAULT_IMAGE_PROMPT = "请以图搜图，识别图片内容并找出原始出处和相关网页链接。"


def _collect_secrets(*extra: str | None) -> tuple[str, ...]:
    candidates: list[str] = []
    for raw in (*extra, os.environ.get("DEEPSEEK_API_KEY")):
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if len(cleaned) >= 4 and cleaned not in candidates:
            candidates.append(cleaned)
    return tuple(candidates)


def _sanitize_secret_text(text: str, *, secrets: Iterable[str] = ()) -> str:
    if not text:
        return ""
    out = str(text)
    expanded: list[str] = []
    for secret in secrets:
        if not isinstance(secret, str):
            continue
        s = secret.strip()
        if len(s) < 4:
            continue
        expanded.append(s)
        quoted = urllib.parse.quote(s, safe="")
        if quoted != s:
            expanded.append(quoted)
    for token in sorted(set(expanded), key=len, reverse=True):
        out = out.replace(token, "[REDACTED]")
    out = _DATA_URI_B64_RE.sub("[REDACTED_BASE64]", out)
    out = _KV_BASE64_RE.sub(r"\1[REDACTED_BASE64]\3", out)
    out = _BEARER_RE.sub(r"\1 [REDACTED]", out)
    out = _HEADER_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _KV_SECRET_RE.sub(r"\1[REDACTED]", out)
    out = _KEY_PREFIX_RE.sub("[REDACTED]", out)
    out = _LONG_BASE64_RE.sub("[REDACTED_BASE64]", out)
    return out


def _is_sensitive_key(key: str) -> bool:
    low = key.lower()
    if low == "base64":
        return False
    return any(tok in low for tok in _SENSITIVE_KEY_TOKENS)


def _sanitize_value(value: Any, *, secrets: Iterable[str] = ()) -> Any:
    secret_tuple = tuple(secrets)
    if isinstance(value, str):
        return _sanitize_secret_text(value, secrets=secret_tuple)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() == "base64" and isinstance(v, str) and v:
                cleaned[key_str] = "[REDACTED_BASE64]"
            elif _is_sensitive_key(key_str) and v is not None and not isinstance(v, bool):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = _sanitize_value(v, secrets=secret_tuple)
        return cleaned
    if isinstance(value, list):
        return [_sanitize_value(item, secrets=secret_tuple) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_value(item, secrets=secret_tuple) for item in value)
    return value


def _safe_http_body_excerpt(body: bytes, *, secrets: Iterable[str] = ()) -> str:
    raw = (body or b"")[:_BODY_SANITIZE_SCAN_BYTES]
    decoded = raw.decode("utf-8", errors="replace")
    return _sanitize_secret_text(decoded, secrets=secrets)[:_BODY_EXCERPT_CHARS]


class DeepSeekAPIError(RuntimeError):
    """Typed error raised by DeepSeek direct image search and proxy image fetch."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_code: str = "INVALID_REQUEST",
        retryable: bool = False,
        billable: bool = False,
        body_excerpt: str = "",
        secrets: Iterable[str] = (),
    ):
        secret_tuple = tuple(secrets) if secrets else _collect_secrets()
        safe_message = _sanitize_secret_text(message, secrets=secret_tuple)
        safe_excerpt = _sanitize_secret_text(body_excerpt, secrets=secret_tuple)[:_BODY_EXCERPT_CHARS]
        super().__init__(safe_message)
        self.status_code = status_code
        self.error_code = error_code
        self.retryable = retryable
        self.billable = billable
        self.body_excerpt = safe_excerpt


def _validate_direct_image_url(url: str) -> str:
    cleaned = (url if isinstance(url, str) else "").strip()
    if not isinstance(url, str) or not cleaned:
        raise ValueError("image_url must be a non-empty string")
    if len(cleaned) > _DIRECT_MAX_URL_CHARS:
        raise ValueError(f"image_url exceeds {_DIRECT_MAX_URL_CHARS} characters (got {len(cleaned)})")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"image_url must use http or https scheme (got {parsed.scheme or 'none'!r})")
    if not parsed.hostname:
        raise ValueError("image_url must include a valid host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("image_url must not contain embedded credentials")
    return cleaned


def _strip_auth_headers(req: urllib.request.Request) -> None:
    for header_map in (req.headers, req.unredirected_hdrs):
        for header_name in list(header_map):
            if header_name.lower() in _AUTH_HEADER_NAMES:
                header_map.pop(header_name, None)


class _ProxyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce http/https-only, credential-free redirect targets and strip auth headers."""

    def _validate_target(self, newurl: str, fp: Any) -> str:
        try:
            return _validate_direct_image_url(newurl)
        except ValueError as exc:
            if fp is not None:
                try:
                    fp.close()
                except OSError:
                    pass
            raise DeepSeekAPIError(
                f"Unsafe redirect target blocked: {exc}",
                status_code=None,
                error_code="INVALID_URL",
                retryable=False,
                billable=False,
            ) from exc

    def http_error_302(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any):
        raw_location = headers.get("location") if headers is not None else None
        if raw_location is None and headers is not None:
            raw_location = headers.get("uri")
        if not raw_location:
            return None
        resolved = urllib.parse.urljoin(req.full_url, str(raw_location).strip())
        self._validate_target(resolved, fp)
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ):
        clean_url = self._validate_target(newurl, fp)
        new_req = super().redirect_request(req, fp, code, msg, headers, clean_url)
        if new_req is not None:
            _strip_auth_headers(new_req)
        return new_req


def _inspect_png(raw: bytes) -> tuple[str, int, int]:
    total = len(raw)
    if total < 33 or not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG header: truncated or bad signature")
    view = memoryview(raw)
    pos = 8
    width: int | None = None
    height: int | None = None
    has_idat = False
    has_iend = False

    while pos < total:
        if pos + 12 > total:
            raise ValueError("Invalid PNG structure: truncated chunk header or CRC")
        chunk_len = struct.unpack(">I", raw[pos:pos + 4])[0]
        chunk_type = raw[pos + 4:pos + 8]
        if not all((65 <= b <= 90) or (97 <= b <= 122) for b in chunk_type):
            raise ValueError("Invalid PNG structure: non-ASCII chunk type")
        if chunk_len > total - pos - 12:
            raise ValueError("Invalid PNG structure: chunk length exceeds file bounds")
        data_start = pos + 8
        data_end = data_start + chunk_len
        stored_crc = struct.unpack(">I", raw[data_end:data_end + 4])[0]
        computed_crc = zlib.crc32(view[pos + 4:data_end]) & 0xFFFFFFFF
        if computed_crc != stored_crc:
            raise ValueError(f"Invalid PNG structure: CRC32 mismatch in {chunk_type.decode('ascii')} chunk")

        if pos == 8:
            if chunk_type != b"IHDR" or chunk_len != 13:
                raise ValueError("Invalid PNG header: first chunk must be 13-byte IHDR")
            width, height = struct.unpack(">II", raw[data_start:data_start + 8])
        elif chunk_type == b"IHDR":
            raise ValueError("Invalid PNG structure: duplicate IHDR chunk")
        elif chunk_type == b"IDAT":
            has_idat = True
        elif chunk_type == b"IEND":
            if chunk_len != 0:
                raise ValueError("Invalid PNG structure: IEND chunk must be empty")
            if data_end + 4 != total:
                raise ValueError("Invalid PNG structure: trailing bytes after IEND")
            has_iend = True
            pos = data_end + 4
            break

        pos = data_end + 4

    if width is None or height is None or not has_idat or not has_iend or pos != total:
        raise ValueError("Invalid PNG structure: missing required IHDR, IDAT, or IEND chunk")
    return "image/png", width, height


def _inspect_gif(raw: bytes) -> tuple[str, int, int]:
    total = len(raw)
    if total < 14:
        raise ValueError("Invalid GIF header: truncated logical screen descriptor")
    width, height = struct.unpack("<HH", raw[6:10])
    packed = raw[10]
    if packed & 0x80:
        gct_size = 3 * (2 ** ((packed & 0x07) + 1))
        if 13 + gct_size >= total:
            raise ValueError("Invalid GIF header: truncated global color table")
    return "image/gif", width, height


def _inspect_jpeg(raw: bytes) -> tuple[str, int, int]:
    total = len(raw)
    if total < 4 or not raw.startswith(b"\xff\xd8"):
        raise ValueError("Invalid JPEG header: missing SOI marker")
    pos = 2
    dims: tuple[int, int] | None = None
    saw_sos = False
    saw_eoi = False

    while pos < total:
        if raw[pos] != 0xFF:
            raise ValueError("Invalid JPEG structure: expected marker prefix")
        while pos < total and raw[pos] == 0xFF:
            pos += 1
        if pos >= total:
            raise ValueError("Invalid JPEG structure: truncated marker")
        marker = raw[pos]
        pos += 1
        if marker in (0x00, 0xD8):
            raise ValueError(f"Invalid JPEG structure: unexpected marker 0xFF{marker:02X}")
        if marker == 0xD9:
            saw_eoi = True
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if pos + 2 > total:
            raise ValueError("Invalid JPEG structure: truncated segment length")
        seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > total:
            raise ValueError("Invalid JPEG structure: invalid segment length")
        if marker in _JPEG_SOF_MARKERS:
            if saw_sos:
                raise ValueError("Invalid JPEG structure: SOF marker after SOS")
            if seg_len < 8:
                raise ValueError("Invalid JPEG structure: truncated SOF segment")
            if dims is None:
                height, width = struct.unpack(">HH", raw[pos + 3:pos + 7])
                dims = (width, height)
            pos += seg_len
        elif marker == 0xDA:
            if dims is None:
                raise ValueError("Invalid JPEG structure: SOS marker before SOF")
            if seg_len < 6:
                raise ValueError("Invalid JPEG structure: truncated SOS segment")
            pos += seg_len
            saw_sos = True
            while True:
                ff_pos = raw.find(b"\xff", pos)
                if ff_pos == -1 or ff_pos + 1 >= total:
                    raise ValueError("Invalid JPEG structure: unterminated entropy scan data")
                j = ff_pos
                while j < total and raw[j] == 0xFF:
                    j += 1
                if j >= total:
                    raise ValueError("Invalid JPEG structure: truncated marker in entropy scan")
                ff_start = j - 1
                next_byte = raw[j]
                if next_byte == 0x00 or 0xD0 <= next_byte <= 0xD7:
                    pos = j + 1
                    continue
                pos = ff_start
                break
        else:
            pos += seg_len

    if dims is None or not saw_sos or not saw_eoi:
        raise ValueError("Invalid JPEG structure: missing required SOF, SOS, or EOI marker")
    return "image/jpeg", dims[0], dims[1]


def _inspect_webp(raw: bytes) -> tuple[str, int, int]:
    total = len(raw)
    if total < 16 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        raise ValueError("Invalid WebP header: missing RIFF/WEBP signature")
    riff_size = struct.unpack("<I", raw[4:8])[0]
    if riff_size < 4 or riff_size + 8 != total:
        raise ValueError("Invalid WebP container: RIFF declared size does not match file length")

    offset = 12
    dims: tuple[int, int] | None = None
    while offset < total:
        if offset + 8 > total:
            raise ValueError("Invalid WebP container: truncated chunk header")
        fourcc = raw[offset:offset + 4]
        chunk_size = struct.unpack("<I", raw[offset + 4:offset + 8])[0]
        padded_size = chunk_size + (chunk_size & 1)
        if padded_size > total - offset - 8:
            raise ValueError("Invalid WebP container: chunk length or padding exceeds file bounds")
        data_start = offset + 8
        if fourcc == b"VP8X":
            if chunk_size != 10:
                raise ValueError("Invalid WebP VP8X chunk: expected 10-byte payload")
            if dims is None:
                width = 1 + int.from_bytes(raw[data_start + 4:data_start + 7], "little")
                height = 1 + int.from_bytes(raw[data_start + 7:data_start + 10], "little")
                dims = (width, height)
        elif fourcc == b"VP8L":
            if chunk_size < 5 or raw[data_start] != 0x2F:
                raise ValueError("Invalid WebP VP8L chunk signature")
            if dims is None:
                bits = struct.unpack("<I", raw[data_start + 1:data_start + 5])[0]
                width = (bits & 0x3FFF) + 1
                height = ((bits >> 14) & 0x3FFF) + 1
                dims = (width, height)
        elif fourcc == b"VP8 ":
            if chunk_size < 10 or raw[data_start + 3:data_start + 6] != b"\x9d\x01\x2a":
                raise ValueError("Invalid WebP VP8 chunk signature")
            if dims is None:
                w_raw, h_raw = struct.unpack("<HH", raw[data_start + 6:data_start + 10])
                dims = (w_raw & 0x3FFF, h_raw & 0x3FFF)
        offset += 8 + padded_size

    if offset != total or dims is None:
        raise ValueError("Invalid WebP header: missing VP8/VP8L/VP8X chunk")
    return "image/webp", dims[0], dims[1]


def _inspect_image_bytes(raw: bytes) -> tuple[str, int, int]:
    """Detect supported image format via magic bytes and parse dimensions using stdlib only."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return _inspect_png(raw)
    if raw.startswith(b"\xff\xd8"):
        return _inspect_jpeg(raw)
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return _inspect_gif(raw)
    if raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        return _inspect_webp(raw)
    raise ValueError("Unsupported or invalid image format; expected PNG, JPEG, GIF (first frame), or WebP")


def _validate_direct_image_bytes(raw: bytes) -> tuple[str, int, int]:
    if not raw or len(raw) > _DIRECT_MAX_IMAGE_BYTES:
        raise ValueError(f"Image must be 1 byte to {_DIRECT_MAX_IMAGE_BYTES} bytes (got {len(raw)})")
    mime, width, height = _inspect_image_bytes(raw)
    if not (_DIRECT_MIN_IMAGE_PX <= width <= _DIRECT_MAX_IMAGE_PX and _DIRECT_MIN_IMAGE_PX <= height <= _DIRECT_MAX_IMAGE_PX):
        raise ValueError(
            f"Image dimensions must be {_DIRECT_MIN_IMAGE_PX}..{_DIRECT_MAX_IMAGE_PX} px per side (got {width}x{height})"
        )
    return mime, width, height


def _decode_strict_base64(raw_b64: str) -> tuple[bytes, str]:
    stripped = (raw_b64 if isinstance(raw_b64, str) else "").strip()
    if not isinstance(raw_b64, str) or not stripped:
        raise ValueError("image_base64 must be a non-empty string")
    if stripped.lower().startswith("data:"):
        raise ValueError("image_base64 must be raw standard base64 without a data: URI prefix")
    compact = "".join(stripped.split())
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("image_base64 is not valid standard base64") from exc
    return decoded, compact


def _validate_text_field(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    if len(value) > _DIRECT_MAX_QUERY_CHARS:
        raise ValueError(f"{field_name} must be at most {_DIRECT_MAX_QUERY_CHARS} characters (got {len(value)})")
    return value


def _map_direct_http_error(exc: sdk_http.HTTPStatusError, *, secrets: Iterable[str] = ()) -> DeepSeekAPIError:
    secret_tuple = tuple(secrets) if secrets else _collect_secrets()
    status = exc.status
    excerpt = _safe_http_body_excerpt(exc.body, secrets=secret_tuple)
    if status == 400 and "content exists risk" in exc.body.decode("utf-8", errors="replace").lower():
        return DeepSeekAPIError(
            f"DeepSeek Image Search blocked by content moderation (HTTP 400): {excerpt}",
            status_code=400,
            error_code="CONTENT_EXISTS_RISK",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status == 400:
        return DeepSeekAPIError(
            f"DeepSeek Image Search invalid request (HTTP 400): {excerpt}",
            status_code=400,
            error_code="INVALID_REQUEST",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status in (401, 403):
        return DeepSeekAPIError(
            f"DeepSeek Image Search auth error (HTTP {status}): {excerpt}",
            status_code=status,
            error_code="AUTH_ERROR",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status == 402:
        return DeepSeekAPIError(
            f"DeepSeek Image Search insufficient balance (HTTP 402): {excerpt}",
            status_code=402,
            error_code="INSUFFICIENT_BALANCE",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status == 429:
        return DeepSeekAPIError(
            f"DeepSeek Image Search rate limited (HTTP 429): {excerpt}",
            status_code=429,
            error_code="RATE_LIMITED",
            retryable=True,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status == 503:
        return DeepSeekAPIError(
            f"DeepSeek Image Search preprocess busy (HTTP 503): {excerpt}",
            status_code=503,
            error_code="IMAGE_PREPROCESS_BUSY",
            retryable=True,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    if status == 504:
        return DeepSeekAPIError(
            f"DeepSeek Image Search upstream timeout (HTTP 504): {excerpt}",
            status_code=504,
            error_code="UPSTREAM_TIMEOUT",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secret_tuple,
        )
    return DeepSeekAPIError(
        f"DeepSeek Image Search HTTP {status}: {excerpt}",
        status_code=status,
        error_code="INVALID_REQUEST" if 400 <= status < 500 else "UPSTREAM_ERROR",
        retryable=False,
        billable=False,
        body_excerpt=excerpt,
        secrets=secret_tuple,
    )


def resolve_image_engine(
    *,
    engine: str | None = None,
    prompt: str | None = None,
    thinking: bool = False,
    query: str | None = None,
    image_url: str | None = None,
    image_base64: str | None = None,
    region: Any = None,
) -> Literal["direct", "agent"]:
    """Resolve and validate direct vs legacy agent engine routing for CLI and MCP."""
    if engine is None:
        chosen = "agent" if (prompt is not None or thinking) else "direct"
    elif engine in ("direct", "agent"):
        chosen = engine
    else:
        raise ValueError(f"Unsupported engine {engine!r}; expected 'direct' or 'agent'")

    if chosen == "direct" and (prompt is not None or thinking):
        raise ValueError("--prompt / --thinking are only supported with engine='agent'")
    if chosen == "agent":
        if image_url is not None or image_base64 is not None or region is not None:
            raise ValueError("image_url, image_base64, and region are only supported with engine='direct'")
        if query is not None:
            raise ValueError("query is only supported with engine='direct'")
    return chosen


def search_images(
    *,
    query: str | None = None,
    image_path: str | None = None,
    image_url: str | None = None,
    image_base64: str | None = None,
    region: ImageRegion | dict[str, float] | None = None,
    search_type: Literal["text_to_image", "image_to_image"] | None = None,
    count: int = 10,
    ori_question: str | None = None,
    localization: str | None = None,
    need_content: bool = False,
    api_key: str | None = None,
    base_url: str | None = None,
    timeout: float | None = None,
    max_retries: int | None = None,
) -> DirectImageSearchResponse:
    """Direct image search via POST /v1/tools/search (text_to_image / image_to_image)."""
    if type(count) is bool or type(count) is not int:
        raise ValueError("count must be an integer between 1 and 50")
    if not (_DIRECT_MIN_COUNT <= count <= _DIRECT_MAX_COUNT):
        raise ValueError(f"count must be between {_DIRECT_MIN_COUNT} and {_DIRECT_MAX_COUNT} (got {count})")

    has_path = image_path is not None
    has_url = image_url is not None
    has_b64 = image_base64 is not None
    source_count = int(has_path) + int(has_url) + int(has_b64)
    has_any_image = source_count > 0
    has_region = region is not None

    if search_type is not None and search_type not in ("text_to_image", "image_to_image"):
        raise ValueError(f"Unsupported search_type {search_type!r}; expected 'text_to_image' or 'image_to_image'")

    resolved_type: Literal["text_to_image", "image_to_image"]
    if search_type is not None:
        resolved_type = search_type
    elif has_any_image:
        resolved_type = "image_to_image"
    elif query is not None and not has_region:
        resolved_type = "text_to_image"
    elif has_region:
        raise ValueError("region requires one image source (image_path, image_url, or image_base64)")
    else:
        raise ValueError("Provide query for text_to_image or one image source for image_to_image")

    parsed_region: ImageRegion | None = None
    if region is not None:
        parsed_region = region if isinstance(region, ImageRegion) else ImageRegion.model_validate(region)

    validated_query: str | None = None
    validated_ori_question: str | None = None
    if ori_question is not None:
        validated_ori_question = _validate_text_field(ori_question, "ori_question")

    image_payload: dict[str, Any] | None = None
    image_source_label: str | None = None

    if resolved_type == "text_to_image":
        if has_any_image or has_region:
            raise ValueError("text_to_image does not accept image_path, image_url, image_base64, or region")
        if query is None:
            raise ValueError("text_to_image requires a non-empty query")
        validated_query = _validate_text_field(query, "query")
    else:
        if source_count != 1:
            raise ValueError("image_to_image requires exactly one of image_path, image_url, or image_base64")
        if query is not None and query != "":
            validated_query = _validate_text_field(query, "query")
        if has_url:
            clean_url = _validate_direct_image_url(str(image_url))
            image_payload = {"url": clean_url}
            image_source_label = clean_url
        elif has_b64:
            raw_bytes, clean_b64 = _decode_strict_base64(str(image_base64))
            _validate_direct_image_bytes(raw_bytes)
            image_payload = {"base64": clean_b64}
            image_source_label = f"base64:{len(raw_bytes)}B"
        else:
            path = Path(str(image_path)).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(f"Image file not found: {path}")
            file_size = path.stat().st_size
            if not (1 <= file_size <= _DIRECT_MAX_IMAGE_BYTES):
                raise ValueError(
                    f"Image must be 1 byte to {_DIRECT_MAX_IMAGE_BYTES} bytes (got {file_size})"
                )
            raw_bytes = path.read_bytes()
            _validate_direct_image_bytes(raw_bytes)
            clean_b64 = base64.b64encode(raw_bytes).decode("ascii")
            image_payload = {"base64": clean_b64}
            image_source_label = str(path)
        if parsed_region is not None:
            image_payload["region"] = parsed_region.model_dump()

    payload: dict[str, Any] = {
        "type": resolved_type,
        "count": count,
        "need_content": bool(need_content),
    }
    if validated_query is not None:
        payload["query"] = validated_query
    if validated_ori_question is not None:
        payload["ori_question"] = validated_ori_question
    if localization is not None:
        payload["localization"] = str(localization)
    if image_payload is not None:
        payload["image"] = image_payload

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if len(body_bytes) > _DIRECT_MAX_BODY_BYTES:
        raise ValueError(
            f"Serialized request body exceeds {_DIRECT_MAX_BODY_BYTES} bytes (got {len(body_bytes)})"
        )

    cfg = get_settings().get("providers.deepseek") or {}
    key = (api_key or deepseek_api_key() or "").strip()
    if not key:
        raise DeepSeekAPIError(
            "DeepSeek API key not configured",
            status_code=None,
            error_code="AUTH_ERROR",
            retryable=False,
            billable=False,
        )

    endpoint_base = str(base_url or cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
    req_timeout = float(
        timeout if timeout is not None else cfg.get("image_search_timeout_s", _DEFAULT_DIRECT_IMAGE_TIMEOUT_S)
    )
    base_policy = sdk_http.RetryPolicy.from_settings().with_max_retries(max_retries)
    policy = sdk_http.RetryPolicy(
        max_retries=base_policy.max_retries,
        retry_statuses=_DIRECT_RETRY_STATUSES,
        retry_wait_s=base_policy.retry_wait_s,
        max_retry_wait_s=base_policy.max_retry_wait_s,
    )
    start = time.perf_counter()

    secrets = _collect_secrets(key)
    try:
        resp = sdk_http.request(
            f"{endpoint_base}/v1/tools/search",
            method="POST",
            data=body_bytes,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            timeout=req_timeout,
            policy=policy,
        )
        data = resp.json()
    except sdk_http.HTTPStatusError as exc:
        raise _map_direct_http_error(exc, secrets=secrets) from exc
    except sdk_http.TransportError as exc:
        raise DeepSeekAPIError(
            f"DeepSeek Image Search network error: {exc}",
            status_code=None,
            error_code="NETWORK_ERROR",
            retryable=False,
            billable=False,
            secrets=secrets,
        ) from exc
    except ValueError as exc:
        raise DeepSeekAPIError(
            f"DeepSeek Image Search returned non-JSON body: {exc}",
            status_code=None,
            error_code="INVALID_RESPONSE",
            retryable=False,
            billable=False,
            secrets=secrets,
        ) from exc

    if not isinstance(data, dict):
        raise DeepSeekAPIError(
            "DeepSeek Image Search returned non-object JSON response",
            status_code=resp.status,
            error_code="INVALID_RESPONSE",
            retryable=False,
            billable=False,
            secrets=secrets,
        )

    raw_results = data.get("results") or []
    if not isinstance(raw_results, list):
        raise DeepSeekAPIError(
            "DeepSeek Image Search returned invalid results field",
            status_code=resp.status,
            error_code="INVALID_RESPONSE",
            retryable=False,
            billable=False,
            secrets=secrets,
        )

    items: list[ImageSearchResultItem] = []
    for entry in raw_results:
        if not isinstance(entry, dict):
            continue
        raw_img = entry.get("image") if isinstance(entry.get("image"), dict) else {}
        asset = ImageAsset(
            origin_url=raw_img.get("originurl"),
            proxy_url=raw_img.get("url"),
            thumbnail_url=raw_img.get("thumbnail_url"),
            alt=raw_img.get("image_alt"),
            proxy_ttl_days=7,
        )
        score = entry.get("rerank_score")
        authority = entry.get("authority")
        items.append(ImageSearchResultItem(
            title=str(entry.get("title") or ""),
            url=str(entry.get("url") or ""),
            snippet=str(entry.get("snippet") or ""),
            summary=str(entry.get("summary") or ""),
            image=asset,
            rerank_score=float(score) if score is not None else None,
            authority=int(authority) if authority is not None else None,
            site_name=str(entry["site_name"]) if entry.get("site_name") is not None else None,
            site_icon=str(entry["site_icon"]) if entry.get("site_icon") is not None else None,
            published_date=str(entry["date"]) if entry.get("date") is not None else None,
            content_blocks=parse_image_content_blocks(entry.get("content")),
            raw=_sanitize_value(entry, secrets=secrets),
        ))

    return DirectImageSearchResponse(
        search_type=resolved_type,
        engine="direct",
        query=validated_query,
        image_source=image_source_label,
        region=parsed_region,
        results=items,
        total_results=len(items),
        billable=(resp.status == 200 and len(items) > 0),
        proxy_url_ttl_days=7,
        proxy_url_notice=DEFAULT_PROXY_URL_NOTICE,
        provider="deepseek",
        execution_time_ms=round((time.perf_counter() - start) * 1000, 1),
        success=True,
    )


def fetch_image_proxy(url: str, *, timeout: float | None = None) -> tuple[bytes, str]:
    """Fetch a temporary proxy image URL without sending any auth headers."""
    target = _validate_direct_image_url(url)
    cfg = get_settings().get("providers.deepseek") or {}
    req_timeout = float(
        timeout if timeout is not None else cfg.get("image_search_timeout_s", _DEFAULT_DIRECT_IMAGE_TIMEOUT_S)
    )
    secrets = _collect_secrets()
    req = urllib.request.Request(
        target,
        method="GET",
        headers={"User-Agent": sdk_http.default_user_agent()},
    )
    _strip_auth_headers(req)
    opener = urllib.request.build_opener(_ProxyRedirectHandler())
    try:
        with opener.open(req, timeout=req_timeout) as resp:
            body = resp.read()
            raw_headers = getattr(resp, "headers", None)
            header_dict = {str(k): str(v) for k, v in raw_headers.items()} if raw_headers is not None else {}
    except DeepSeekAPIError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read()
        except OSError:
            err_body = b""
        finally:
            try:
                exc.close()
            except OSError:
                pass
        status = int(exc.code)
        excerpt = _safe_http_body_excerpt(err_body, secrets=secrets)
        if status == 410:
            raise DeepSeekAPIError(
                "Proxy image URL has expired after 7 days (HTTP 410). Re-run search or use image.origin_url.",
                status_code=410,
                error_code="PROXY_IMAGE_EXPIRED",
                retryable=False,
                billable=False,
                body_excerpt=excerpt,
                secrets=secrets,
            ) from exc
        if status == 404:
            raise DeepSeekAPIError(
                "Proxy image URL is invalid or tampered (HTTP 404).",
                status_code=404,
                error_code="PROXY_IMAGE_INVALID",
                retryable=False,
                billable=False,
                body_excerpt=excerpt,
                secrets=secrets,
            ) from exc
        raise DeepSeekAPIError(
            f"Proxy image fetch failed (HTTP {status}): {excerpt}",
            status_code=status,
            error_code="INVALID_REQUEST" if 400 <= status < 500 else "UPSTREAM_ERROR",
            retryable=False,
            billable=False,
            body_excerpt=excerpt,
            secrets=secrets,
        ) from exc
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
        raise DeepSeekAPIError(
            f"Proxy image fetch network error: {reason}",
            status_code=None,
            error_code="NETWORK_ERROR",
            retryable=False,
            billable=False,
            secrets=secrets,
        ) from exc

    content_type = "application/octet-stream"
    for k, v in header_dict.items():
        if k.lower() == "content-type" and v:
            content_type = v.split(";", 1)[0].strip()
            break
    return body, content_type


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

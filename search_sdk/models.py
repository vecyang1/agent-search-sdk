"""Normalized data models for Agent Search SDK."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

DEFAULT_PROXY_URL_NOTICE = (
    "Temporary proxy image links (proxy_url / thumbnail_url) expire after 7 days (HTTP 410) "
    "and return HTTP 404 when invalid or tampered. Treat them as opaque strings; "
    "use origin_url or download a local copy for long-term retention."
)


class SearchResult(BaseModel):
    """A normalized single search result from any search engine provider."""
    title: str
    url: str
    snippet: str = ""
    source: str = Field(description="Provider that produced this row: brave, tavily, serpapi, searxng, residential_proxy, duckduckgo, or a custom provider name")
    score: Optional[float] = None
    published_date: Optional[str] = None
    raw: Optional[Dict[str, Any]] = Field(default=None, description="Original provider payload for debugging")


class SearchResponse(BaseModel):
    """Complete search response with metadata and skipped providers."""
    query: str
    provider: str = Field(description="The provider that fulfilled this query")
    results: List[SearchResult] = Field(default_factory=list)
    total_results: int = 0
    execution_time_ms: float = 0.0
    skipped_providers: List[str] = Field(
        default_factory=list,
        description="Providers attempted but skipped due to error, timeout, or quota exhaustion"
    )
    success: bool = True
    error: Optional[str] = None

    def __iter__(self):
        return iter(self.results)

    def __len__(self):
        return len(self.results)

    def __getitem__(self, index):
        return self.results[index]


class ProviderHealth(BaseModel):
    """Health diagnostic status for an individual search provider."""
    provider: str
    status: str = Field(description="healthy, degraded, exhausted, unconfigured, error")
    configured: bool
    latency_ms: Optional[float] = None
    quota_note: Optional[str] = None
    error: Optional[str] = None


class FetchResponse(BaseModel):
    """Normalized webpage fetch response (Markdown content)."""
    url: str
    title: Optional[str] = None
    content: str = ""
    provider: str = "deepseek"
    execution_time_ms: float = 0.0
    success: bool = True
    error: Optional[str] = None


class ImageSearchResponse(BaseModel):
    """Normalized reverse-image search response via DeepSeek web search tool."""
    image_path: str
    prompt: str
    answer: str = ""
    citations: List[Dict[str, Any]] = Field(default_factory=list)
    image_urls: List[str] = Field(default_factory=list)
    tool_calls: List[Dict[str, Any]] = Field(default_factory=list)
    tool_results: List[Dict[str, Any]] = Field(default_factory=list)
    provider: str = "deepseek"
    model: str = "deepseek-flash"
    execution_time_ms: float = 0.0
    success: bool = True
    error: Optional[str] = None


class ImageRegion(BaseModel):
    """Relative crop box [0, 1] for direct image_to_image search."""

    model_config = ConfigDict(extra="forbid")

    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @field_validator("x_min", "y_min", "x_max", "y_max", mode="before")
    @classmethod
    def _validate_unit_float(cls, value: Any) -> float:
        if type(value) is bool:
            raise ValueError("region coordinates must be finite floats, not bool")
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("region coordinates must be numeric") from exc
        if not math.isfinite(num):
            raise ValueError("region coordinates must be finite floats")
        if num < 0.0 or num > 1.0:
            raise ValueError("region coordinates must be within [0.0, 1.0]")
        return num

    @model_validator(mode="after")
    def _validate_bounds(self) -> ImageRegion:
        if not (0.0 <= self.x_min < self.x_max <= 1.0):
            raise ValueError("region requires 0.0 <= x_min < x_max <= 1.0")
        if not (0.0 <= self.y_min < self.y_max <= 1.0):
            raise ValueError("region requires 0.0 <= y_min < y_max <= 1.0")
        return self


class ImageAsset(BaseModel):
    """Image URLs and metadata returned by DeepSeek direct image search."""

    origin_url: str | None = None
    proxy_url: str | None = None
    thumbnail_url: str | None = None
    alt: str | None = None
    proxy_ttl_days: int = 7


class ImageContentBlock(BaseModel):
    """Single block from an interleaved image search content payload."""

    type: str
    text: str | None = None
    img_url: str | None = None
    img_alt: str | None = None


def parse_image_content_blocks(raw: Any) -> list[ImageContentBlock]:
    """Defensively normalize API content payloads (list, str, dict, or None)."""
    if raw is None:
        return []
    if isinstance(raw, str):
        return [ImageContentBlock(type="text", text=raw)]
    if isinstance(raw, dict):
        entries = [raw]
    elif isinstance(raw, list):
        entries = raw
    else:
        return []
    blocks: list[ImageContentBlock] = []
    for entry in entries:
        if isinstance(entry, ImageContentBlock):
            blocks.append(entry)
        elif isinstance(entry, str):
            blocks.append(ImageContentBlock(type="text", text=entry))
        elif isinstance(entry, dict):
            blocks.append(ImageContentBlock(
                type=str(entry.get("type") or "unknown"),
                text=entry.get("text") if entry.get("text") is None or isinstance(entry.get("text"), str) else str(entry.get("text")),
                img_url=entry.get("img_url") if entry.get("img_url") is None or isinstance(entry.get("img_url"), str) else str(entry.get("img_url")),
                img_alt=entry.get("img_alt") if entry.get("img_alt") is None or isinstance(entry.get("img_alt"), str) else str(entry.get("img_alt")),
            ))
    return blocks


class ImageSearchResultItem(BaseModel):
    """Single structured result item from DeepSeek direct image search."""

    title: str = ""
    url: str = ""
    snippet: str = ""
    summary: str = ""
    image: ImageAsset = Field(default_factory=ImageAsset)
    rerank_score: float | None = None
    authority: int | None = None
    site_name: str | None = None
    site_icon: str | None = None
    published_date: str | None = None
    content_blocks: list[ImageContentBlock] = Field(default_factory=list)
    raw: dict[str, Any] | None = None

    @field_validator("content_blocks", mode="before")
    @classmethod
    def _coerce_content_blocks(cls, value: Any) -> list[ImageContentBlock]:
        return parse_image_content_blocks(value)


class DirectImageSearchResponse(BaseModel):
    """Normalized response for direct POST /v1/tools/search image modes."""

    search_type: Literal["text_to_image", "image_to_image"]
    engine: Literal["direct"] = "direct"
    query: str | None = None
    image_source: str | None = None
    region: ImageRegion | None = None
    results: list[ImageSearchResultItem] = Field(default_factory=list)
    total_results: int = 0
    billable: bool = False
    proxy_url_ttl_days: int = 7
    proxy_url_notice: str = DEFAULT_PROXY_URL_NOTICE
    provider: str = "deepseek"
    execution_time_ms: float = 0.0
    success: bool = True
    error_code: str | None = None
    error: str | None = None

    def __iter__(self):
        return iter(self.results)

    def __len__(self):
        return len(self.results)

    def __getitem__(self, index):
        return self.results[index]

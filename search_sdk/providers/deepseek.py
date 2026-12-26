"""DeepSeek Official Search API provider (POST /v1/tools/search, 5 RMB / 1,000 queries)."""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from .base import BaseSearchProvider
from .. import http as sdk_http
from ..config import deepseek_api_key
from ..models import SearchResult
from ..settings import get_settings

_MAX_RESULTS = 50
_MAX_QUERY_CHARS = 10_000


class DeepSeekSearchProvider(BaseSearchProvider):
    """DeepSeek Official Search API provider."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        max_retries: Optional[int] = None,
    ):
        cfg = get_settings().get("providers.deepseek") or {}
        self.api_key = api_key or deepseek_api_key()
        self.base_url = str(base_url or cfg.get("base_url") or "https://api.deepseek.com").rstrip("/")
        self.timeout = float(timeout if timeout is not None else cfg.get("timeout_s", 15.0))
        self.policy = sdk_http.RetryPolicy.from_settings().with_max_retries(max_retries)

    @property
    def name(self) -> str:
        return "deepseek"

    def is_configured(self) -> bool:
        return bool(self.api_key)

    def search(self, query: str, limit: int = 10, **kwargs) -> List[SearchResult]:
        if not self.api_key:
            raise RuntimeError("DeepSeek API key not configured")

        cleaned_query = (query or "").strip()
        if not cleaned_query:
            raise ValueError("Search query must not be empty")
        if len(cleaned_query) > _MAX_QUERY_CHARS:
            cleaned_query = cleaned_query[:_MAX_QUERY_CHARS].strip()

        payload: Dict[str, Any] = {
            "query": cleaned_query,
            "count": min(max(int(limit), 1), _MAX_RESULTS),
            "need_content": bool(kwargs.get("need_content", False)),
        }
        if kwargs.get("ori_question"):
            ori = str(kwargs["ori_question"]).strip()
            if ori:
                payload["ori_question"] = ori[:_MAX_QUERY_CHARS].strip()
        if kwargs.get("localization"):
            payload["localization"] = str(kwargs["localization"])

        endpoint = f"{self.base_url}/v1/tools/search"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        try:
            resp = sdk_http.request(
                endpoint,
                method="POST",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                timeout=self.timeout,
                policy=self.policy,
            )
            data = resp.json()
        except sdk_http.HTTPStatusError as exc:
            raise RuntimeError(f"DeepSeek Search HTTP {exc.status}: {exc.body_text}") from exc
        except sdk_http.TransportError as exc:
            raise RuntimeError(f"DeepSeek Search network error: {exc}") from exc
        except ValueError as exc:
            raise RuntimeError(f"DeepSeek Search returned non-JSON body: {exc}") from exc

        results: List[SearchResult] = []
        for item in (data.get("results") or [])[:limit]:
            score = item.get("rerank_score")
            published = item.get("date")
            snippet = item.get("summary") or item.get("snippet") or ""
            results.append(SearchResult(
                title=str(item.get("title") or ""),
                url=str(item.get("url") or ""),
                snippet=str(snippet),
                source=self.name,
                score=float(score) if score is not None else None,
                published_date=str(published) if published else None,
                raw=item,
            ))
        return results

"""Agent Search SDK - Ultra-resilient, fail-open search for autonomous AI agents."""

from .client import SearchClient, canonicalize_url, provider_names
from .deepseek_tools import (
    DeepSeekAPIError,
    fetch_image_proxy,
    fetch_url,
    reverse_image_search,
    search_images,
)
from .models import (
    DirectImageSearchResponse,
    FetchResponse,
    ImageAsset,
    ImageContentBlock,
    ImageRegion,
    ImageSearchResponse,
    ImageSearchResultItem,
    ProviderHealth,
    SearchResponse,
    SearchResult,
)
from .settings import Settings, get_settings, load_settings, reset_settings

__version__ = "1.3.0"

_DEFAULT_CLIENT = None


def get_client() -> SearchClient:
    """Get or initialize singleton default search client."""
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = SearchClient()
    return _DEFAULT_CLIENT


def search(
    query: str,
    limit: int = 10,
    provider: str = "auto",
    domain: str = None,
    mode: str = "cascade",
    on_error: str = "skip",
    **kwargs,
) -> SearchResponse:
    """
    Execute search query with automatic fail-open provider cascade or multi-engine fusion.

    Args:
        query: Search query string.
        limit: Max results (default 10).
        provider: 'auto' (cascade from the active preset) or a specific provider name.
        domain: Optional domain filter (e.g. 'tripadvisor.com').
        mode: 'cascade' (sequential fail-open fallback) or 'fusion' (parallel multi-engine consensus).
        on_error: 'skip' (never crashes caller) or 'raise'.
    """
    return get_client().search(
        query=query,
        limit=limit,
        provider=provider,
        domain=domain,
        mode=mode,
        on_error=on_error,
        **kwargs,
    )


def quick_search(
    query: str,
    limit: int = 5,
    domain: str = None,
    **kwargs,
) -> list[SearchResult]:
    """Convenience shortcut returning list of SearchResults directly."""
    return get_client().quick_search(query=query, limit=limit, domain=domain, **kwargs)


__all__ = [
    "DeepSeekAPIError",
    "DirectImageSearchResponse",
    "FetchResponse",
    "ImageAsset",
    "ImageContentBlock",
    "ImageRegion",
    "ImageSearchResponse",
    "ImageSearchResultItem",
    "ProviderHealth",
    "SearchClient",
    "SearchResponse",
    "SearchResult",
    "Settings",
    "canonicalize_url",
    "fetch_image_proxy",
    "fetch_url",
    "get_client",
    "get_settings",
    "load_settings",
    "provider_names",
    "quick_search",
    "reset_settings",
    "reverse_image_search",
    "search",
    "search_images",
]

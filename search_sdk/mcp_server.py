"""MCP stdio server for Agent Search SDK (mcp 1.x FastMCP and mcp 2.x MCPServer).

Runs either as a module (``python -m search_sdk.mcp_server``) or as a plain
script (``python3 search_sdk/mcp_server.py``); the launcher
``bin/agent-search-mcp`` picks an interpreter that has ``mcp`` installed.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

if __package__ in (None, ""):  # script mode: make the package importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from search_sdk.client import SearchClient  # noqa: E402
from search_sdk.config import credential_provenance  # noqa: E402
from search_sdk.deepseek_tools import (
    _DEFAULT_IMAGE_PROMPT,
    DeepSeekAPIError,
    _collect_secrets,
    _sanitize_secret_text,
    resolve_image_engine,
)
from search_sdk.doctor import run_doctor  # noqa: E402
from search_sdk.settings import get_settings  # noqa: E402

def _import_server_class():
    """mcp 2.x renamed FastMCP to MCPServer; the decorator/run surface we use is identical."""
    try:
        from mcp.server.mcpserver import MCPServer  # mcp >= 2.0
        return MCPServer
    except ImportError:
        pass
    from mcp.server.fastmcp import FastMCP  # mcp 1.x
    return FastMCP


try:
    _ServerClass = _import_server_class()
except ImportError as exc:  # pragma: no cover - exercised through the launcher test
    sys.stderr.write(
        f"agent-search-mcp: the 'mcp' package is not importable by {sys.executable} ({exc}).\n"
        "Remedy: run bin/agent-search-mcp (auto-selects an interpreter with mcp), or\n"
        "  uv sync --extra mcp   (inside the project)  /  pip install 'agent-search-sdk[mcp]'\n"
    )
    sys.exit(2)

mcp = _ServerClass("agent-search")
_client: Optional[SearchClient] = None


def _get_client() -> SearchClient:
    global _client
    if _client is None:
        _client = SearchClient()
    return _client


@mcp.tool()
def agent_search(
    query: str,
    limit: int = 10,
    provider: str = "auto",
    domain: Optional[str] = None,
    mode: str = "cascade",
) -> Dict[str, Any]:
    """Web search with a fail-open cascade (Brave -> Tavily -> SerpApi -> SearXNG -> residential proxy -> DuckDuckGo).

    ``mode='fusion'`` queries every configured provider in parallel and merges with Reciprocal Rank Fusion.
    """
    return _get_client().search(query=query, limit=limit, provider=provider, domain=domain, mode=mode, on_error="skip").model_dump()


@mcp.tool()
def agent_search_doctor(live: bool = False) -> Dict[str, Any]:
    """Provider health, credential provenance (labels only), and the effective cascade."""
    return run_doctor(live=live)


@mcp.tool()
def agent_search_config() -> Dict[str, Any]:
    """Effective non-secret settings, their provenance, and where each credential was found."""
    settings = get_settings()
    return {
        "config_path": str(settings.config_path),
        "loaded": settings.config_loaded,
        "settings": settings.redacted(),
        "provenance": {k: v for k, v in settings.provenance.items() if v != "default"},
        "credentials": credential_provenance(),
        "warnings": settings.warnings,
    }


@mcp.tool()
def agent_fetch(url: str) -> Dict[str, Any]:
    """Fetch a public HTTP(S) URL as clean Markdown via DeepSeek /v1/tools/fetch."""
    return _get_client().fetch(url).model_dump()


@mcp.tool()
def agent_image_search(
    image_path: str | None = None,
    prompt: str | None = None,
    query: str | None = None,
    image_url: str | None = None,
    image_base64: str | None = None,
    region: dict[str, float] | None = None,
    search_type: str | None = None,
    count: int = 10,
    ori_question: str | None = None,
    localization: str | None = None,
    need_content: bool = False,
    engine: str | None = None,
    thinking: bool = False,
) -> Dict[str, Any]:
    """Search images via DeepSeek direct API (default) or legacy Flash web search tool."""
    try:
        chosen_engine = resolve_image_engine(
            engine=engine,
            prompt=prompt,
            thinking=thinking,
            query=query,
            image_url=image_url,
            image_base64=image_base64,
            region=region,
        )
        if chosen_engine == "agent":
            if not image_path:
                raise ValueError("agent engine requires image_path")
            return _get_client().reverse_image_search(
                image_path=image_path,
                prompt=prompt or _DEFAULT_IMAGE_PROMPT,
                thinking=thinking,
            ).model_dump()

        normalized_type = None if search_type in (None, "auto") else search_type
        return _get_client().search_images(
            query=query,
            image_path=image_path,
            image_url=image_url,
            image_base64=image_base64,
            region=region,
            search_type=normalized_type,
            count=count,
            ori_question=ori_question,
            localization=localization,
            need_content=need_content,
        ).model_dump(exclude={"results": {"__all__": {"raw"}}})
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        if isinstance(exc, DeepSeekAPIError):
            error_code = exc.error_code
        elif isinstance(exc, FileNotFoundError):
            error_code = "FILE_NOT_FOUND"
        elif isinstance(exc, RuntimeError):
            error_code = "RUNTIME_ERROR"
        else:
            error_code = "INVALID_REQUEST"
        return {
            "success": False,
            "error_code": error_code,
            "billable": False,
            "error": _sanitize_secret_text(str(exc), secrets=_collect_secrets()),
        }


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()

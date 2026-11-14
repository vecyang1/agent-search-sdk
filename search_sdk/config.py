"""Credential auto-discovery with provenance for Agent Search SDK.

Every resolver returns a ``Resolved(value, source)`` so ``doctor`` can say
*where* a key came from without ever printing the value. Lookup order:

  1. environment variables
  2. ``.env`` files listed in settings ``credentials.env_files``
  3. token files listed in settings ``credentials.token_files`` (SearXNG CF token)
  4. 1Password ``Agent Automation`` vault through the unattended bridge, memoised
     on disk (mode 0600) for ``cache_ttl_s`` — but *only* when at least one
     value actually resolved, so a transient 1Password failure never poisons
     the cache for a day.

Where to look is configuration (see ``settings.py``); nothing here is hardcoded
beyond the environment variable names the ecosystem already uses.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .settings import PROJECT_DIR, get_settings  # noqa: F401  (PROJECT_DIR re-exported for compat)

_MIN_KEY_LENGTH = 10
_NONE = "none"


@dataclass(frozen=True)
class Resolved:
    value: Optional[str]
    source: str

    @property
    def found(self) -> bool:
        return bool(self.value)


_NOT_FOUND = Resolved(None, _NONE)


# --- primitive sources -----------------------------------------------------

def _parse_env_file(path: Path, key: str) -> Optional[str]:
    """Read one ``KEY=value`` (optionally ``export``ed / quoted) from a dotenv-style file."""
    if not path.exists():
        return None
    pattern = re.compile(rf'^(?:export\s+)?{re.escape(key)}\s*=\s*(.*?)\s*$')
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = pattern.match(line)
            if not match:
                continue
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
                value = value[1:-1]
            return value or None
    except OSError:
        return None
    return None


def _from_env(*names: str) -> Resolved:
    for name in names:
        value = os.getenv(name)
        if value:
            return Resolved(value, f"env:{name}")
    return _NOT_FOUND


def _env_files() -> List[Path]:
    return get_settings().paths("credentials.env_files")


def _token_files() -> List[Path]:
    return get_settings().paths("credentials.token_files")


def _from_env_files(*keys: str) -> Resolved:
    for path in _env_files():
        for key in keys:
            value = _parse_env_file(path, key)
            if value:
                return Resolved(value, f"file:{path}")
    return _NOT_FOUND


# --- 1Password --------------------------------------------------------------

_OP_MEMO: Optional[Dict[str, Any]] = None
_OP_DIAGNOSTICS: Dict[str, str] = {}


def reset_credential_cache() -> None:
    """Forget the in-process 1Password memo (tests, or after rotating keys)."""
    global _OP_MEMO
    _OP_MEMO = None
    _OP_DIAGNOSTICS.clear()


def _has_any_value(payload: Dict[str, Any]) -> bool:
    for key, value in payload.items():
        if key in ("sources", "_resolved_kinds"):
            continue
        if isinstance(value, list) and value:
            return True
        if isinstance(value, str) and value:
            return True
    return False


def _field_value(item: Dict[str, Any], names: Iterable[str]) -> Optional[str]:
    wanted = {n.lower() for n in names}
    for field in item.get("fields", []) or []:
        label = str(field.get("label") or "").lower()
        fid = str(field.get("id") or "").lower()
        if (label in wanted or fid in wanted) and field.get("value"):
            return str(field["value"]).strip()
    return None


def _op_get_item(
    runner: Path,
    vault: str,
    title: str,
    timeout_s: float,
    errors: Optional[List[str]] = None,
) -> Optional[Dict[str, Any]]:
    cmd = [sys.executable, str(runner), "--", "op", "item", "get", title, "--vault", vault, "--format", "json"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        if errors is not None:
            errors.append(f"1password timeout >{timeout_s:g}s; raise credentials.onepassword.item_timeout_s >= 25")
        return None
    except (OSError, subprocess.SubprocessError) as exc:
        if errors is not None:
            errors.append(f"1password error: {exc}")
        return None
    if res.returncode != 0:
        return None
    try:
        payload = json.loads(res.stdout)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


_KEY_TO_KIND = {
    "brave_key": "brave",
    "tavily_key": "tavily",
    "deepseek_key": "deepseek",
    "serpapi_keys": "serpapi",
    "cf_client_id": "cf_access",
    "cf_client_secret": "cf_access",
}

_KIND_TO_KEYS = {
    "brave": ("brave_key",),
    "tavily": ("tavily_key",),
    "deepseek": ("deepseek_key",),
    "serpapi": ("serpapi_keys",),
    "cf_access": ("cf_client_id", "cf_client_secret"),
}


def _resolve_from_1password(op: Dict[str, Any], kinds: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    settings = get_settings()
    runner = settings.path("credentials.onepassword.runner")
    wanted = set(kinds) if kinds is not None else {"brave", "tavily", "deepseek", "serpapi", "cf_access"}
    if not runner.exists():
        msg = f"1password runner missing: {runner}; set credentials.onepassword.runner"
        for k in wanted:
            _OP_DIAGNOSTICS[k] = msg
        return {}
    vault = str(op.get("vault") or "Agent Automation")
    timeout_s = float(op.get("item_timeout_s") or 25)
    items: Dict[str, List[str]] = op.get("items") or {}

    out: Dict[str, Any] = {
        "brave_key": None, "tavily_key": None, "deepseek_key": None, "serpapi_keys": [],
        "cf_client_id": None, "cf_client_secret": None, "sources": {},
    }

    def first(kind: str, field_names: Iterable[str]) -> Tuple[Optional[str], Optional[str]]:
        errs: List[str] = []
        for title in items.get(kind, []) or []:
            item = _op_get_item(runner, vault, title, timeout_s, errors=errs)
            if item:
                value = _field_value(item, field_names)
                if value:
                    _OP_DIAGNOSTICS.pop(kind, None)
                    return value, title
        if errs:
            _OP_DIAGNOSTICS[kind] = errs[0]
        return None, None

    if "brave" in wanted:
        out["brave_key"], src = first("brave", ("credential", "api_key", "password"))
        if src:
            out["sources"]["brave_key"] = f"1password:{src}"
    if "tavily" in wanted:
        out["tavily_key"], src = first("tavily", ("credential", "api_key", "password"))
        if src:
            out["sources"]["tavily_key"] = f"1password:{src}"
    if "deepseek" in wanted:
        out["deepseek_key"], src = first("deepseek", ("credential", "api_key", "password"))
        if src:
            out["sources"]["deepseek_key"] = f"1password:{src}"

    if "serpapi" in wanted:
        serp_sources: List[str] = []
        errs: List[str] = []
        for title in items.get("serpapi", []) or []:
            item = _op_get_item(runner, vault, title, timeout_s, errors=errs)
            value = _field_value(item, ("credential", "api_key", "password")) if item else None
            if value and value not in out["serpapi_keys"]:
                out["serpapi_keys"].append(value)
                serp_sources.append(f"1password:{title}")
        if serp_sources:
            out["sources"]["serpapi_keys"] = serp_sources
            _OP_DIAGNOSTICS.pop("serpapi", None)
        elif errs:
            _OP_DIAGNOSTICS["serpapi"] = errs[0]

    if "cf_access" in wanted:
        errs = []
        for title in items.get("cf_access", []) or []:
            item = _op_get_item(runner, vault, title, timeout_s, errors=errs)
            if not item:
                continue
            cid = _field_value(item, ("client_id", "cf_access_client_id", "cf-access-client-id", "username"))
            sec = _field_value(item, ("client_secret", "cf_access_client_secret", "cf-access-client-secret", "credential", "password"))
            if cid and sec:
                out["cf_client_id"], out["cf_client_secret"] = cid, sec
                out["sources"]["cf_access"] = f"1password:{title}"
                _OP_DIAGNOSTICS.pop("cf_access", None)
                break
        if "cf_access" not in out["sources"] and errs:
            _OP_DIAGNOSTICS["cf_access"] = errs[0]
    return out


def _op_credentials(kinds: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Cached 1Password payload: fresh disk cache → lazy live resolve for missing kinds → {}."""
    global _OP_MEMO
    settings = get_settings()
    op = settings.get("credentials.onepassword") or {}
    if not op.get("enabled", False):
        _OP_MEMO = {}
        return _OP_MEMO

    requested = tuple(kinds) if kinds is not None else ("brave", "tavily", "deepseek", "serpapi", "cf_access")

    if _OP_MEMO is None:
        cache_file = settings.path("credentials.onepassword.cache_file")
        ttl = float(op.get("cache_ttl_s") or 0)
        if cache_file.exists() and ttl > 0:
            try:
                if (time.time() - cache_file.stat().st_mtime) < ttl:
                    cached = json.loads(cache_file.read_text(encoding="utf-8"))
                    if isinstance(cached, dict) and _has_any_value(cached):
                        _OP_MEMO = cached
            except (OSError, ValueError):
                pass
        if _OP_MEMO is None:
            _OP_MEMO = {}

    resolved_kinds = set(_OP_MEMO.get("_resolved_kinds") or [])
    missing_kinds = [
        k for k in requested
        if k not in resolved_kinds and not any(_OP_MEMO.get(field) for field in _KIND_TO_KEYS.get(k, ()))
    ]
    if not missing_kinds:
        return _OP_MEMO

    fresh = _resolve_from_1password(op, kinds=missing_kinds)
    merged: Dict[str, Any] = dict(_OP_MEMO)
    merged_sources = dict(merged.get("sources") or {})
    merged_sources.update(fresh.get("sources") or {})
    for k, v in fresh.items():
        if k == "sources":
            continue
        if v:
            merged[k] = v
        elif k not in merged:
            merged[k] = v
    merged["sources"] = merged_sources
    merged["_resolved_kinds"] = sorted(resolved_kinds.union(missing_kinds))
    _OP_MEMO = merged

    if _has_any_value({k: v for k, v in merged.items() if k != "_resolved_kinds"}):
        cache_file = settings.path("credentials.onepassword.cache_file")
        try:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(json.dumps(merged, indent=2), encoding="utf-8")
            os.chmod(cache_file, 0o600)
        except OSError:
            pass
    return _OP_MEMO


def _from_1password(key: str) -> Resolved:
    kind = _KEY_TO_KIND.get(key)
    payload = _op_credentials(kinds=(kind,) if kind else None)
    value = payload.get(key)
    if isinstance(value, str) and value:
        return Resolved(value, (payload.get("sources") or {}).get(key, "1password:cache"))
    return _NOT_FOUND


# --- public resolvers -------------------------------------------------------

def resolve_brave() -> Resolved:
    for resolved in (_from_env("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY"), _from_env_files("BRAVE_API_KEY", "BRAVE_SEARCH_API_KEY"), _from_1password("brave_key")):
        if resolved.found:
            return resolved
    return _NOT_FOUND


def brave_api_key() -> Optional[str]:
    return resolve_brave().value


def resolve_tavily() -> Resolved:
    for resolved in (_from_env("TAVILY_API_KEY"), _from_env_files("TAVILY_API_KEY"), _from_1password("tavily_key")):
        if resolved.found:
            return resolved
    return _NOT_FOUND


def tavily_api_key() -> Optional[str]:
    return resolve_tavily().value


def resolve_deepseek() -> Resolved:
    for resolved in (_from_env("DEEPSEEK_API_KEY"), _from_env_files("DEEPSEEK_API_KEY"), _from_1password("deepseek_key")):
        if resolved.found:
            return resolved
    return _NOT_FOUND


def deepseek_api_key() -> Optional[str]:
    return resolve_deepseek().value


def resolve_serpapi_keys() -> Tuple[List[str], List[str]]:
    """All SerpAPI keys in precedence order with a parallel list of source labels."""
    keys: List[str] = []
    sources: List[str] = []

    def add(raw: Optional[str], source: str) -> None:
        if not raw:
            return
        for piece in raw.split(","):
            piece = piece.strip()
            if piece and len(piece) > _MIN_KEY_LENGTH and piece not in keys:
                keys.append(piece)
                sources.append(source)

    for var in ("SERPAPI_API_KEYS", "SERPAPI_API_KEY", "SERP_API_KEY"):
        add(os.getenv(var), f"env:{var}")
    for path in _env_files():
        for key in ("SERPAPI_API_KEYS", "SERPAPI_API_KEY", "SERP_API_KEY"):
            add(_parse_env_file(path, key), f"file:{path}")
    if not keys:
        payload = _op_credentials(kinds=("serpapi",))
        op_sources = (payload.get("sources") or {}).get("serpapi_keys") or []
        for idx, value in enumerate(payload.get("serpapi_keys") or []):
            label = op_sources[idx] if idx < len(op_sources) else "1password:cache"
            add(value, label)
    return keys, sources


def serpapi_api_keys() -> List[str]:
    return resolve_serpapi_keys()[0]


def google_search_credentials() -> Tuple[Optional[str], Optional[str]]:
    """[DEPRECATED] Google Custom Search JSON API is closed to new projects; kept for compatibility only."""
    key = _from_env("GOOGLE_SEARCH_API_KEY", "GOOGLE_CSE_KEY")
    cx = _from_env("GOOGLE_SEARCH_CX", "GOOGLE_CSE_CX")
    if not key.found:
        key = _from_env_files("GOOGLE_SEARCH_API_KEY", "GOOGLE_CSE_KEY")
    if not cx.found:
        cx = _from_env_files("GOOGLE_SEARCH_CX", "GOOGLE_CSE_CX")
    return (key.value, cx.value) if key.found and cx.found else (None, None)


def searxng_base_url() -> str:
    """SearXNG endpoint (settings own the default and the SEARXNG_BASE_URL override)."""
    return str(get_settings().get("providers.searxng.base_url") or "").rstrip("/")


def resolve_searxng_cf_access() -> Tuple[Resolved, Resolved]:
    cid = _from_env("CF_ACCESS_CLIENT_ID", "SEARXNG_CF_CLIENT_ID")
    sec = _from_env("CF_ACCESS_CLIENT_SECRET", "SEARXNG_CF_CLIENT_SECRET")
    if cid.found and sec.found:
        return cid, sec
    cid = _from_env_files("CF_ACCESS_CLIENT_ID", "SEARXNG_CF_CLIENT_ID")
    sec = _from_env_files("CF_ACCESS_CLIENT_SECRET", "SEARXNG_CF_CLIENT_SECRET")
    if cid.found and sec.found:
        return cid, sec
    for path in _token_files():
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        c, s = payload.get("client_id"), payload.get("client_secret")
        if c and s:
            return Resolved(str(c), f"token_file:{path}"), Resolved(str(s), f"token_file:{path}")
    cid, sec = _from_1password("cf_client_id"), _from_1password("cf_client_secret")
    if cid.found and sec.found:
        label = (_op_credentials(kinds=("cf_access",)).get("sources") or {}).get("cf_access", "1password:cache")
        return Resolved(cid.value, label), Resolved(sec.value, label)
    return _NOT_FOUND, _NOT_FOUND


def searxng_cf_access_credentials() -> Tuple[Optional[str], Optional[str]]:
    cid, sec = resolve_searxng_cf_access()
    return cid.value, sec.value


def search_preset() -> str:
    return get_settings().default_preset


def _format_missing(kind: str, resolved_source: str) -> str:
    if resolved_source == _NONE and kind in _OP_DIAGNOSTICS:
        return f"{_NONE} ({_OP_DIAGNOSTICS[kind]})"
    return resolved_source


def credential_provenance() -> Dict[str, Any]:
    """Where each credential came from — labels only, never values."""
    serp_keys, serp_sources = resolve_serpapi_keys()
    cid, _sec = resolve_searxng_cf_access()
    settings = get_settings()
    return {
        "brave": _format_missing("brave", resolve_brave().source),
        "tavily": _format_missing("tavily", resolve_tavily().source),
        "deepseek": _format_missing("deepseek", resolve_deepseek().source),
        "serpapi": {
            "keys": len(serp_keys),
            "sources": serp_sources or ([f"{_NONE} ({_OP_DIAGNOSTICS['serpapi']})"] if "serpapi" in _OP_DIAGNOSTICS else []),
        },
        "searxng_base_url": settings.provenance.get("providers.searxng.base_url", "default"),
        "searxng_cf_access": _format_missing("cf_access", cid.source),
        "residential_proxy": f"scripts_dir:{settings.path('providers.residential_proxy.scripts_dir')}",
        "config_file": str(settings.config_path) if settings.config_loaded else f"{_NONE} ({settings.config_path})",
    }

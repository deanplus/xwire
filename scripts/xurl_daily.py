#!/usr/bin/env python3
"""Unified reusable xurl collector & cost ledger for Crypto and AI Daily Briefs.

Supports `--profile crypto` and `--profile ai` via one shared X API v2 engine:
- Fetches list timeline (`-is:reply -is:retweet`) and profile search groups
- Omits `expansions=author_id` and requests `note_tweet` to avoid truncation
  and minimize Pay-Per-Use `User: Read` charges ($0.010/user)
- Shares a persistent `author_id -> username` cache across profiles with source
  priority (`users_api > entity_url > fxtwitter > grok_pack`) and free local pre-seeding
- Enforces cross-subcommand estimated USD budget policies (`budget_policy.json`)
- Supports zero-cost immutable hotspot query merging (`merge`), evidence-preserving
  deduplication, window bucketing, and read-only digest rendering (`summary`)
- Logs every API call into per-profile `cost_ledger.jsonl` and supports
  UTC-day deduplicated cost accounting per profile or across all profiles
"""

from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
import datetime as dt
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import time
from functools import lru_cache, wraps
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import xurl_credits
import xurl_fx
import xurl_fx_runs
import xwire_config
import xwire_bundle
import xwire_coverage as plans

TZ_BJ = dt.timezone(dt.timedelta(hours=8))

# X API Pay-Per-Use reference rates (estimated USD per unique resource per UTC day)
RATE_POST_READ = 0.005
RATE_USER_READ = 0.010
MIN_SEARCH_RESULTS = 10
RECENT_SEARCH_MAX_AGE_DAYS = 7
BUDGET_POLICY_FILE = "budget_policy.json"

TWEET_FIELDS = (
    "created_at,author_id,public_metrics,conversation_id,"
    "entities,note_tweet,referenced_tweets"
)

PROJECT_ROOT = xwire_config.PROJECT_ROOT
DATA_ROOT = xwire_config.resolve_data_root()
WIKI_ROOT = xwire_config.resolve_wiki_root()
_EXPLICIT_WIKI_ROOT: Path | None = (
    Path(os.getenv("XWIRE_WIKI_ROOT")).expanduser().resolve()
    if os.getenv("XWIRE_WIKI_ROOT", "").strip()
    else None
)
LEGACY_CRYPTO_CACHE = WIKI_ROOT / "tmp" / "crypto-daily-xurl" / "author_cache.json"
DEFAULT_SHARED_CACHE = DATA_ROOT / "xurl-daily" / "author_cache.json"
_IN_SELF_TEST = False

AUTHOR_SOURCE_RANK: dict[str, int] = {
    "users_api": 4,
    "entity_url": 3,
    "fxtwitter": 2,
    "grok_pack": 1,
}

# Populated dynamically from profiles/<name>.yaml in production, or via
# use_fixture_profiles() during offline --self-test. No private IDs or handles here.
CRYPTO_SEARCH_GROUPS: list[dict[str, Any]] = []
AI_SEARCH_GROUPS: list[dict[str, Any]] = []
PROFILES: dict[str, dict[str, Any]] = {}


def _configure_roots(
    data_root: str | Path | None = None,
    wiki_root: str | Path | None = None,
) -> tuple[Path, Path]:
    global DATA_ROOT, WIKI_ROOT, _EXPLICIT_WIKI_ROOT, DEFAULT_SHARED_CACHE, LEGACY_CRYPTO_CACHE
    DATA_ROOT = xwire_config.resolve_data_root(data_root)
    if wiki_root is not None:
        _EXPLICIT_WIKI_ROOT = Path(wiki_root).expanduser().resolve()
    elif os.getenv("XWIRE_WIKI_ROOT", "").strip():
        _EXPLICIT_WIKI_ROOT = Path(os.getenv("XWIRE_WIKI_ROOT")).expanduser().resolve()
    else:
        _EXPLICIT_WIKI_ROOT = None
    WIKI_ROOT = xwire_config.resolve_wiki_root(wiki_root)
    DEFAULT_SHARED_CACHE = DATA_ROOT / "xurl-daily" / "author_cache.json"
    LEGACY_CRYPTO_CACHE = WIKI_ROOT / "tmp" / "crypto-daily-xurl" / "author_cache.json"
    return DATA_ROOT, WIKI_ROOT


def use_fixture_profiles(
    *,
    data_root: Path | None = None,
    wiki_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Inject sanitized fixture profiles for offline unit tests (never used in production)."""
    fixtures = xwire_config.build_fixture_profiles(
        data_root=data_root or DATA_ROOT,
        wiki_root=wiki_root or WIKI_ROOT,
    )
    PROFILES.clear()
    PROFILES.update(fixtures)
    CRYPTO_SEARCH_GROUPS[:] = list(fixtures["crypto"]["search_groups"])
    AI_SEARCH_GROUPS[:] = list(fixtures["ai"]["search_groups"])
    return PROFILES


def load_runtime_profile(
    name: str,
    *,
    profile_file: str | Path | None = None,
    data_root: str | Path | None = None,
    wiki_root: str | Path | None = None,
) -> dict[str, Any]:
    """Load a profile from YAML (Fail-Fast in production) or return injected test fixture."""
    d_root = xwire_config.resolve_data_root(data_root) if data_root is not None else DATA_ROOT
    # Preserve YAML paths.wiki_root unless CLI --wiki-root or XWIRE_WIKI_ROOT explicitly overrides it.
    explicit_w_root = (
        Path(wiki_root).expanduser().resolve()
        if wiki_root is not None
        else _EXPLICIT_WIKI_ROOT
    )
    if profile_file:
        try:
            loaded = xwire_config.load_profile(
                profile_file=Path(profile_file),
                project_root=PROJECT_ROOT,
                data_root_arg=d_root,
                wiki_root_arg=explicit_w_root,
            )
        except xwire_config.ConfigError as exc:
            sys.exit(f"Profile config error: {exc}")
        cfg = xwire_config.to_xurl_profile_dict(loaded)
        PROFILES[cfg["name"]] = cfg
        return cfg

    if name in PROFILES:
        return PROFILES[name]

    candidate = PROJECT_ROOT / "profiles" / f"{name}.yaml"
    try:
        loaded = xwire_config.load_profile(
            name=name,
            project_root=PROJECT_ROOT,
            data_root_arg=d_root,
            wiki_root_arg=explicit_w_root,
        )
    except xwire_config.ConfigError as exc:
        sys.exit(
            f"Profile '{name}' failed to load from {candidate}: {exc}. "
            f"Copy profiles/example.yaml to profiles/{name}.yaml or pass --profile-file."
        )
    cfg = xwire_config.to_xurl_profile_dict(loaded)
    PROFILES[cfg["name"]] = cfg
    if cfg["name"] == "crypto":
        CRYPTO_SEARCH_GROUPS[:] = list(cfg.get("search_groups", []))
    elif cfg["name"] == "ai":
        AI_SEARCH_GROUPS[:] = list(cfg.get("search_groups", []))
    return cfg


def _safe_iter_ledger_files(root: Path) -> list[Path]:
    """Recursively discover non-symlink cost_ledger.jsonl files under root without following symlink dirs."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    resolved_root = root.resolve()
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        cur = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not (cur / d).is_symlink())
        if "cost_ledger.jsonl" not in filenames:
            continue
        candidate = cur / "cost_ledger.jsonl"
        if candidate.is_symlink():
            continue
        try:
            resolved_file = candidate.resolve()
            rel = resolved_file.relative_to(resolved_root)
        except (OSError, ValueError):
            continue
        if len(rel.parts) < 3:
            continue
        found.append(resolved_file)
    return found


def _collect_profile_inventory(
    active_profile: dict[str, Any] | None = None,
    *,
    data_root: Path | None = None,
    wiki_root: Path | None = None,
    strict: bool = True,
) -> tuple[list[tuple[str, dict[str, Any]]], list[Path]]:
    """Return (deduped report_entries, unique resolved work_roots) across disk profiles + PROFILES + active_profile."""
    d_root = data_root if data_root is not None else DATA_ROOT
    explicit_w_root = wiki_root if wiki_root is not None else _EXPLICIT_WIKI_ROOT
    disk_profiles: list[dict[str, Any]] = []
    skip_real_disk = _IN_SELF_TEST and PROJECT_ROOT.resolve() == xwire_config.PROJECT_ROOT.resolve()
    profiles_dir = PROJECT_ROOT / "profiles"
    if not skip_real_disk and profiles_dir.is_dir():
        for yml in sorted(profiles_dir.glob("*.yaml")):
            if yml.name == "example.yaml":
                continue
            try:
                loaded = xwire_config.load_profile(
                    profile_file=yml,
                    project_root=PROJECT_ROOT,
                    data_root_arg=d_root,
                    wiki_root_arg=explicit_w_root,
                )
            except xwire_config.ConfigError as exc:
                if strict:
                    sys.exit(f"Profile config error in {yml}: {exc}")
                continue
            cfg = xwire_config.to_xurl_profile_dict(loaded)
            disk_profiles.append(cfg)

    report_entries: list[tuple[str, dict[str, Any]]] = []
    root_to_idx: dict[Path, int] = {}
    used_labels: set[str] = set()

    def _add_entry(cfg: dict[str, Any], *, is_override_source: bool) -> None:
        w_root = Path(cfg["work_root"]).resolve()
        cname = str(cfg.get("name") or "custom")
        if w_root in root_to_idx:
            idx = root_to_idx[w_root]
            if is_override_source:
                report_entries[idx] = (report_entries[idx][0], cfg)
            return
        if cname not in used_labels:
            label = cname
        else:
            label = f"{cname}(override)"
            n = 2
            while label in used_labels:
                label = f"{cname}(override-{n})"
                n += 1
        root_to_idx[w_root] = len(report_entries)
        used_labels.add(label)
        report_entries.append((label, cfg))

    for cfg in disk_profiles:
        _add_entry(cfg, is_override_source=False)
    for pname in sorted(PROFILES):
        _add_entry(PROFILES[pname], is_override_source=True)
    if active_profile is not None:
        _add_entry(active_profile, is_override_source=True)

    return report_entries, list(root_to_idx.keys())


def discover_available_profiles(
    *,
    data_root: Path | None = None,
    wiki_root: Path | None = None,
    strict: bool = True,
) -> dict[str, dict[str, Any]]:
    """Return all known profiles (disk profiles/*.yaml + in-memory overrides)."""
    entries, _ = _collect_profile_inventory(
        data_root=data_root,
        wiki_root=wiki_root,
        strict=strict,
    )
    return dict(entries)
STATUS_URL_RE = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/([0-9]+)"
)
USERNAME_RE = re.compile(r"\A[A-Za-z0-9_]{1,15}\Z")
TAG_RE = re.compile(r"\A[A-Za-z0-9_-]{1,64}\Z")
APP_NAME_RE = re.compile(r"\A[A-Za-z0-9._-]{1,64}\Z")
ASCII_DIGITS_RE = re.compile(r"\A[0-9]+\Z")
DATE_STR_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
ALLOWED_X_HOSTS: frozenset[str] = frozenset(
    {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
    }
)
RESERVED_STATUS_PATHS: frozenset[str] = frozenset(
    {
        "i",
        "web",
        "intent",
        "home",
        "search",
        "explore",
        "notifications",
        "messages",
        "settings",
        "compose",
        "hashtag",
        "share",
    }
)
_CLI_NON_FATAL_HTTP_RE = re.compile(
    r"(?i)(?:\bhttp(?:/\d(?:\.\d)?)?\s+|status(?:\s*code)?\s*[:=]\s*)"
    r"(400|404|422|429|5\d\d)\b"
)

# Redact Authorization headers (JSON quoted/escaped/truncated & raw HTTP lines including multi-param OAuth),
# standalone Bearer/Basic tokens, and sensitive key-value pairs (quoted/escaped/truncated or unquoted).
SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "access_token",
        "refresh_token",
        "client_secret",
        "oauth_token",
        "oauth_token_secret",
        "oauth_signature",
        "oauth_consumer_key",
        "bearer_token",
        "api_key",
        "api_secret",
    }
)
_SECRET_KEYS_PAT = (
    r"(?:access_token|refresh_token|client_secret|oauth_token|"
    r"oauth_token_secret|oauth_signature|oauth_consumer_key|"
    r"bearer_token|api_key|api_secret)"
)
_PROXY_USERINFO_RE = re.compile(r'(?i)\b(https?|socks5h?)://[^\s/"\'`\\]+@')
_AUTH_DBL_RE = re.compile(
    r'(?i)("?(?:proxy-)?authorization"?\s*[:=]\s*")(?:bearer|basic|oauth)\b(?:\\.|[^"\n\r])*'
)
_AUTH_SGL_RE = re.compile(
    r"(?i)('?(?:proxy-)?authorization'?\s*[:=]\s*')(?:bearer|basic|oauth)\b(?:\\.|[^'\n\r])*"
)
_AUTH_ESC_RE = re.compile(
    r'(?i)(\\"?(?:proxy-)?authorization\\"?\s*[:=]\s*\\")(?:bearer|basic|oauth)\b(?:\\\\.|[^"\n\r])*'
)
_AUTH_LINE_RE = re.compile(
    r"(?i)(\b(?:proxy-)?authorization\s*:\s*)(?:bearer|basic|oauth)\b[^\n\r]*"
)
_BEARER_BASIC_RE = re.compile(r"(?i)\b((?:Bearer|Basic)\s+)[A-Za-z0-9._~+/=%-]{4,}")
_SECRET_DBL_RE = re.compile(
    rf'(?i)("?{_SECRET_KEYS_PAT}"?\s*[:=]\s*")(?:\\.|[^"\n\r])*'
)
_SECRET_SGL_RE = re.compile(
    rf"(?i)('?{_SECRET_KEYS_PAT}'?\s*[:=]\s*')(?:\\.|[^'\n\r])*"
)
_SECRET_ESC_RE = re.compile(
    rf'(?i)(\\"?{_SECRET_KEYS_PAT}\\"?\s*[:=]\s*\\")(?:\\\\.|[^"\n\r])*'
)
_SECRET_UNQUOTED_RE = re.compile(
    rf'(?i)(\b{_SECRET_KEYS_PAT}\s*[:=]\s*)[^"\'\s,&;}}\]\n\r]+'
)


class UncertainXurlOutcomeError(RuntimeError):
    """Raised when xurl exited 0 but the response could not be safely parsed/verified.

    Callers MUST keep the pre-request budget reservation pending (res_id=None)
    because X may have fulfilled and billed the request.
    """


class FatalEnvXurlError(RuntimeError):
    """Raised on deterministic local/auth/TLS environment failures where subsequent
    X API requests in the same run will also fail (e.g. missing binary, NoAuthMethod,
    RefreshTokenError, TLS x509 verification failure, or structured HTTP 401).
    """


class ExpiredSearchWindow(Exception):
    """The search start crossed the hard seven-day floor while waiting."""


class SharedBudgetCapError(Exception):
    """Raised when the optional cross-profile UTC app cap blocks a reservation.

    Intentionally not a RuntimeError so callers distinguish it from X API failures
    and preserve already-fetched pages/cache/metadata cleanly.
    """


class PreflightBlockedError(Exception):
    """Raised before writing any ledger reservation when proxy/connectivity/env preflight fails.

    Intentionally not a RuntimeError so callers never write a fake settlement without a res_id.
    """


class ProxyConfigError(PreflightBlockedError):
    """Raised on conflicting, unsupported, or syntactically invalid proxy configuration."""


def _now_bj() -> dt.datetime:
    """Testable current Beijing clock (whole seconds)."""
    return dt.datetime.now(TZ_BJ).replace(microsecond=0)


def parse_bj_time(value: str) -> dt.datetime:
    """Parse Beijing time string (YYYY-MM-DD HH:MM:SS or ISO) into aware datetime."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Invalid timestamp: {value!r}")
    s = value.strip()
    try:
        if s.endswith("Z"):
            return dt.datetime.fromisoformat(s[:-1] + "+00:00").astimezone(TZ_BJ)
        parsed = dt.datetime.fromisoformat(s.replace(" ", "T"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=TZ_BJ)
        return parsed.astimezone(TZ_BJ)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError(f"Invalid or out-of-range timestamp: {value!r}") from exc


def to_x_utc(ts: dt.datetime) -> str:
    return ts.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_utc_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_half_open_window(
    created_at: str | None, start_dt: dt.datetime, end_dt: dt.datetime
) -> bool:
    """Strictly enforce [start_dt, end_dt) per runbook window rules."""
    if not created_at:
        return False
    try:
        ts = parse_bj_time(created_at)
    except (ValueError, TypeError, OverflowError):
        return False
    return start_dt <= ts < end_dt


def is_valid_numeric_id(value: Any) -> bool:
    return isinstance(value, str) and bool(ASCII_DIGITS_RE.fullmatch(value))


def is_valid_username(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(USERNAME_RE.fullmatch(value))
        and value.lower() != "i"
    )


def _is_harvestable_status_username(value: Any) -> bool:
    """Conservative handle check for status URL extraction (excludes reserved paths
    and all-digit segments such as numeric user IDs emitted by X quote links).
    """
    if not is_valid_username(value):
        return False
    s = str(value)
    if s.lower() in RESERVED_STATUS_PATHS:
        return False
    if ASCII_DIGITS_RE.fullmatch(s):
        return False
    return True


def _extract_status_url_info(raw_url: Any) -> tuple[str | None, str, bool] | None:
    """Parse an X/Twitter status URL strictly.

    Returns (harvestable_handle_or_None, status_id, is_self_media) if raw_url points
    to a recognized X/Twitter status path on an allowed host with no control chars,
    no userinfo, no empty/non-standard port, and no empty path segments (e.g. //);
    otherwise returns None.
    """
    if not isinstance(raw_url, str):
        return None
    # Reject whitespace and ASCII control chars before urlsplit can normalize them.
    if not raw_url or any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url
    ):
        return None
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    netloc = parsed.netloc
    if not netloc or "@" in netloc:
        return None
    default_port = 80 if scheme == "http" else 443
    if ":" in netloc:
        host_part, _, port_part = netloc.partition(":")
        if (
            not host_part
            or not port_part
            or ":" in port_part
            or port_part != str(default_port)
        ):
            return None
        host = host_part.lower()
    else:
        host = netloc.lower()
    if host not in ALLOWED_X_HOSTS:
        return None
    path = parsed.path
    if not path.startswith("/"):
        return None
    trimmed_path = path[1:-1] if len(path) > 1 and path.endswith("/") else path[1:]
    if not trimmed_path:
        return None
    segs = trimmed_path.split("/")
    if any(seg == "" for seg in segs):
        return None
    if (
        len(segs) == 4
        and segs[0].lower() == "i"
        and segs[1].lower() == "web"
        and segs[2].lower() == "status"
        and is_valid_numeric_id(segs[3])
    ):
        return (None, segs[3], False)
    if (
        len(segs) == 3
        and segs[1].lower() == "status"
        and is_valid_numeric_id(segs[2])
    ):
        handle = segs[0] if _is_harvestable_status_username(segs[0]) else None
        return (handle, segs[2], False)
    if (
        len(segs) == 5
        and segs[1].lower() == "status"
        and is_valid_numeric_id(segs[2])
        and segs[3].lower() in ("photo", "video")
        and is_valid_numeric_id(segs[4])
    ):
        handle = segs[0] if _is_harvestable_status_username(segs[0]) else None
        return (handle, segs[2], True)
    return None


def _expected_manifest_date_for_app(
    args: argparse.Namespace,
    out_dir: Path,
    initial_report_date: str,
    manifest_obj: dict[str, Any] | None,
) -> str:
    """Resolve the expected report_date against which manifest.json must match.

    - Explicit --date: always require manifest.report_date == args.date.
    - Default date directory (no --out-dir): require manifest.report_date == today's date.
    - Custom --out-dir with YYYY-MM-DD basename: require manifest.report_date == out_dir.name.
    - Custom --out-dir with non-date basename and omitted --date: accept manifest's valid date.
    """
    if args.date:
        return str(args.date)
    if not args.out_dir:
        return initial_report_date
    if DATE_STR_RE.fullmatch(out_dir.name):
        return out_dir.name
    if isinstance(manifest_obj, dict):
        m_date = manifest_obj.get("report_date")
        if isinstance(m_date, str) and DATE_STR_RE.fullmatch(m_date):
            return m_date
    return initial_report_date


def _resolve_manifest_app(
    manifest: Any, profile_name: str, expected_report_date: str
) -> str | None:
    """Return explicit non-default manifest app only when profile & report_date match."""
    if not isinstance(manifest, dict):
        return None
    if manifest.get("profile") != profile_name:
        return None
    if str(manifest.get("report_date") or "") != expected_report_date:
        return None
    raw_app = manifest.get("app")
    if not isinstance(raw_app, str):
        return None
    cleaned = raw_app.strip()
    if not cleaned or cleaned == "default" or not APP_NAME_RE.fullmatch(cleaned):
        return None
    return cleaned


def _is_non_fatal_http_status(status_str: str | None) -> bool:
    """Return True for HTTP statuses that are never deterministic local/auth env failures."""
    if not status_str or len(status_str) != 3 or not ASCII_DIGITS_RE.fullmatch(status_str):
        return False
    code = int(status_str)
    return (500 <= code <= 599) or code in (400, 404, 422, 429)


def _payload_http_error_status(payload: dict[str, Any]) -> int | None:
    """Return top-level 4xx/5xx HTTP status code from a JSON payload, or None."""
    st = payload.get("status")
    if st is None or isinstance(st, bool):
        return None
    st_str = str(st).strip()
    if len(st_str) != 3 or not ASCII_DIGITS_RE.fullmatch(st_str):
        return None
    code = int(st_str)
    return code if 400 <= code < 600 else None


def _extract_top_http_status_from_text(raw_msg: str) -> tuple[str | None, bool]:
    """Extract explicit top-level HTTP status from raw CLI error text.

    Returns (status_str_or_None, from_structured_json).
    """
    stripped = raw_msg.strip()
    decoder = json.JSONDecoder()
    brace_idx = stripped.find("{")
    if brace_idx >= 0:
        try:
            obj, _ = decoder.raw_decode(stripped, brace_idx)
            if isinstance(obj, dict) and obj.get("status") is not None and not isinstance(obj.get("status"), bool):
                return str(obj["status"]).strip(), True
        except Exception:
            pass
    m = _CLI_NON_FATAL_HTTP_RE.search(stripped)
    if m:
        return m.group(1), False
    return None, False


def _is_fatal_cli_error(raw_msg: str, other_msg: str = "") -> bool:
    """Classify non-zero xurl CLI failure before truncation using verified local patterns.

    Explicit HTTP 400/404/422/429/5xx always take precedence and are NEVER classified as fatal.
    """
    # xurl can emit a structured HTTP response on stdout and diagnostics on stderr.
    statuses = [_extract_top_http_status_from_text(msg) for msg in (raw_msg, other_msg) if msg]
    structured_statuses = [status for status, from_json in statuses if from_json]
    effective_statuses = structured_statuses or [status for status, _ in statuses]
    if any(_is_non_fatal_http_status(status) for status in effective_statuses):
        return False
    if "401" in structured_statuses:
        return True
    raw_msg = f"{raw_msg}\n{other_msg}"
    if (
        "Error: Auth Error:" in raw_msg
        or "NoAuthMethod" in raw_msg
        or "RefreshTokenError" in raw_msg
    ):
        return True
    if "Error: HTTP Error:" in raw_msg and (
        "tls: failed to verify certificate" in raw_msg or "x509:" in raw_msg
    ):
        return True
    return False


def _is_fatal_payload_error(payload: dict[str, Any]) -> bool:
    """Classify structured X API error JSON before truncation.

    Top-level status takes precedence over nested errors[].status; explicit 400/404/422/429/5xx
    are never treated as fatal env errors.
    """
    top_status = payload.get("status")
    if top_status is not None and not isinstance(top_status, bool):
        top_str = str(top_status).strip()
        if _is_non_fatal_http_status(top_str):
            return False
        return top_str == "401"
    errs = payload.get("errors")
    if isinstance(errs, list) and errs:
        nested_statuses: list[str] = []
        for item in errs:
            if (
                isinstance(item, dict)
                and item.get("status") is not None
                and not isinstance(item.get("status"), bool)
            ):
                nested_statuses.append(str(item["status"]).strip())
        if any(_is_non_fatal_http_status(st) for st in nested_statuses):
            return False
        if nested_statuses and all(st == "401" for st in nested_statuses):
            return True
    return False


def author_source_rank(entry: dict[str, Any] | None) -> int:
    if not isinstance(entry, dict):
        return 0
    return AUTHOR_SOURCE_RANK.get(str(entry.get("source") or ""), 1)


def is_reserved_fetch_tag(profile: dict[str, Any], tag: str) -> bool:
    prefix = str(profile["list_tag_prefix"])
    if tag in (f"{prefix}_main", f"{prefix}_gap"):
        return True
    if any(g["id"] == tag for g in profile["search_groups"]):
        return True
    if re.fullmatch(r"extra_\d+", tag):
        return True
    return False


def validate_query_tag(profile: dict[str, Any], tag: str) -> None:
    if not TAG_RE.fullmatch(tag):
        print(
            f"Invalid --tag {tag!r}: must match ^[A-Za-z0-9_-]{{1,64}}$",
            file=sys.stderr,
        )
        sys.exit(2)
    if is_reserved_fetch_tag(profile, tag):
        print(
            f"Invalid --tag {tag!r}: conflicts with reserved fetch tag for profile {profile['name']}",
            file=sys.stderr,
        )
        sys.exit(2)


def validate_auth_args(auth: str | None, username: str | None) -> None:
    if username and auth != "oauth2":
        print(
            "Invalid auth options: --username is only supported together with --auth oauth2",
            file=sys.stderr,
        )
        sys.exit(2)


_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_CTRL_KEEP_NEWLINES_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u061c\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_JSON_ESCAPED_CTRL_RE = re.compile(
    r"(?i)\\u(?:00(?:0[0-8bccef]|1[0-9a-f]|7f|8[0-9a-f]|9[0-9a-f])|061c|200[b-f]|202[a-e]|206[6-9]|feff)"
)
_URL_QUERY_COMPACT_RE = re.compile(
    r'(https?://[^/\s"\'<>]+(?:/[^\s?"\'<>]*)?)\?[^\s"\'<>]+'
)
_DIAGNOSTIC_ENVELOPE_KEYS = (
    "status",
    "title",
    "detail",
    "error",
    "reason",
    "type",
    "code",
    "errors",
)


def _strip_ansi_and_controls(text: str, *, preserve_newlines: bool = True) -> str:
    """Remove ANSI escape sequences, bidi/control chars, and JSON-escaped control chars."""
    if not isinstance(text, str):
        return ""
    # Decode escaped ESC/BEL before stripping CSI/OSC, otherwise "[31m" splits a token.
    s = re.sub(r"(?i)\\u001b", "\x1b", text)
    s = re.sub(r"(?i)\\u0007", "\x07", s)
    s = _ANSI_ESCAPE_RE.sub("", s)
    s = _JSON_ESCAPED_CTRL_RE.sub("", s)
    s = _CTRL_KEEP_NEWLINES_RE.sub("", s)
    if not preserve_newlines:
        s = " ".join(s.split())
    return s


def sanitize_error_text(msg: str) -> str:
    """Redact credentials/tokens and proxy userinfo (quoted, escaped-nested-JSON, truncated, or headers)."""
    s = _strip_ansi_and_controls(msg, preserve_newlines=True)
    s = _PROXY_USERINFO_RE.sub(r"\1://[REDACTED]@", s)
    s = _AUTH_ESC_RE.sub(r"\1[REDACTED]", s)
    s = _AUTH_DBL_RE.sub(r"\1[REDACTED]", s)
    s = _AUTH_SGL_RE.sub(r"\1[REDACTED]", s)
    s = _AUTH_LINE_RE.sub(r"\1[REDACTED]", s)
    s = _BEARER_BASIC_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_ESC_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_DBL_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_SGL_RE.sub(r"\1[REDACTED]", s)
    s = _SECRET_UNQUOTED_RE.sub(r"\1[REDACTED]", s)
    return s


def _summarize_envelope_error(
    envelope: dict[str, Any], *, returncode: int | None = None
) -> str:
    """Extract only safe non-body diagnostic fields from a JSON envelope (never dump `data`/`includes`)."""
    def diagnostic(value):
        if isinstance(value, dict):
            return {k: diagnostic(value[k]) for k in _DIAGNOSTIC_ENVELOPE_KEYS
                    if k in value and value[k] is not None}
        if isinstance(value, list):
            return [diagnostic(item) for item in value]
        if isinstance(value, str):
            # A diagnostic can itself contain a serialized response.
            return _sanitize_json_tail(value)
        return value

    try:
        diag = diagnostic(envelope)
    except RecursionError:
        return "<nested JSON payload omitted>"
    if diag:
        rendered = json.dumps(diag, ensure_ascii=False, separators=(",", ":"))
        return sanitize_error_text(rendered)
    if "data" in envelope or "includes" in envelope:
        rc_note = f" (rc={returncode})" if returncode is not None else ""
        return f"partial response data omitted{rc_note}"
    return ""


def _extract_first_json_object(
    text: str,
) -> tuple[str, dict[str, Any] | None, str, bool]:
    """Parse only from the FIRST outer `{` so truncated payloads cannot promote inner objects."""
    idx = text.find("{")
    if idx < 0:
        return text, None, "", False
    prefix = text[:idx]
    decoder = json.JSONDecoder()
    try:
        obj, end = decoder.raw_decode(text, idx)
    except (ValueError, RecursionError):
        return prefix, None, text[idx:], True
    if not isinstance(obj, dict):
        return prefix, None, text[idx:], True
    return prefix, obj, text[end:], False


def _sanitize_json_tail(text: str) -> str:
    """Conservatively sanitize trailing text after an outer JSON object without leaking extra JSON bodies."""
    if not text:
        return ""
    start = re.search(r'\{|\[\s*["{\[]', text)
    if start:
        return (sanitize_error_text(text[:start.start()]).strip()
                + " <additional JSON payload omitted>").strip()
    return sanitize_error_text(text).strip()


def _format_stream_for_summary(
    stream_text: str, *, returncode: int | None = None
) -> str:
    """Only an outer diagnostic object may contribute structured fields."""
    cleaned = _strip_ansi_and_controls(stream_text)
    prefix, obj, suffix, bad_json = _extract_first_json_object(cleaned)
    clean_prefix = _sanitize_json_tail(prefix)
    if bad_json:
        return f"{clean_prefix} <truncated JSON payload omitted>".strip()
    if obj is None:
        return clean_prefix
    diag = _summarize_envelope_error(obj, returncode=returncode) or "<JSON payload omitted>"
    return " ".join(p for p in (clean_prefix, diag, _sanitize_json_tail(suffix)) if p)


def _summarize_uncertain_detail(
    raw_msg: str,
    other_msg: str = "",
    *,
    returncode: int | None = None,
    limit: int = 240,
) -> str:
    """Build a bounded, single-line, redacted error summary preserving tail root causes (EOF/dial tcp/503)."""
    primary = _format_stream_for_summary(raw_msg, returncode=returncode)
    secondary = _format_stream_for_summary(other_msg, returncode=returncode)
    primary = _URL_QUERY_COMPACT_RE.sub(r"\1?...", " ".join(primary.split()))
    secondary = _URL_QUERY_COMPACT_RE.sub(r"\1?...", " ".join(secondary.split()))
    if primary and secondary and secondary not in primary:
        combined = f"{primary} | {secondary}"
    else:
        combined = primary or secondary
    if not combined:
        return ""
    cause_match = re.search(r"\s*\(cause:\s*(.+)\)\s*$", combined)
    if cause_match:
        head_part = combined[: cause_match.start()].strip()
        cause_part = cause_match.group(1).strip()
        if head_part and (not cause_part or cause_part in head_part):
            combined = head_part
    if len(combined) > limit:
        head_len = max(1, (limit - 5) // 2)
        tail_len = max(1, limit - 5 - head_len)
        combined = combined[:head_len].rstrip() + " ... " + combined[-tail_len:].lstrip()
    return combined


def redact_structured(obj: Any) -> Any:
    """Recursively redact sensitive keys and embedded secret strings inside JSON structures."""
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str) and k.strip().lower() in SENSITIVE_KEY_NAMES:
                out[k] = "[REDACTED]"
            else:
                out[k] = redact_structured(v)
        return out
    if isinstance(obj, list):
        return [redact_structured(item) for item in obj]
    if isinstance(obj, str):
        return sanitize_error_text(obj)
    return obj


def sanitize_response_errors(payload: dict[str, Any]) -> dict[str, Any]:
    """Redact any sensitive tokens inside partial-success response `errors` before saving pages."""
    if "errors" not in payload or payload["errors"] is None:
        return payload
    cleaned = dict(payload)
    cleaned["errors"] = redact_structured(payload["errors"])
    return cleaned


def count_payload_errors(raw_errors: Any) -> int:
    """Unified error count across search pagination, tweet_ids, skip-gap, and merge validation."""
    if raw_errors is None:
        return 0
    if isinstance(raw_errors, list):
        return len(raw_errors)
    return 1 if raw_errors else 0


def inspect_search_payload(
    payload: dict[str, Any], *, require_meta_or_data: bool = True
) -> tuple[list[Any], int, int, list[str]]:
    """Inspect an X search payload for structural and result_count anomalies.

    Returns (data_items, structural_malformed_count, unexplained_count_delta, anomaly_reasons).
    Note: X API v2 returns `{"meta": {"result_count": 0}}` without `data` for legitimate
    zero-result searches; however missing `data` when `result_count > 0` (or `result_count`
    absent without `data`, or `len(data) != result_count`) is treated as a structural anomaly.
    """
    reasons: list[str] = []
    structural_malformed = 0
    delta = 0

    raw_meta = payload.get("meta")
    meta_dict: dict[str, Any] | None = None
    if raw_meta is not None:
        if isinstance(raw_meta, dict):
            meta_dict = raw_meta
        else:
            reasons.append("meta_not_dict")
            structural_malformed += 1

    raw_data = payload.get("data")
    data_list: list[Any] = []
    if raw_data is None:
        if meta_dict is None:
            if require_meta_or_data:
                reasons.append("missing_data_and_meta")
                structural_malformed += 1
                delta += 1
        elif "result_count" not in meta_dict:
            reasons.append("missing_data_without_zero_result_count")
            structural_malformed += 1
            delta += 1
        else:
            rc = meta_dict.get("result_count")
            if isinstance(rc, bool) or not isinstance(rc, int) or rc < 0:
                reasons.append("invalid_result_count")
                structural_malformed += 1
                delta += 1
            elif rc > 0:
                reasons.append(f"missing_data_for_result_count({rc})")
                structural_malformed += rc
                delta += rc
    elif not isinstance(raw_data, list):
        reasons.append("data_not_list")
        structural_malformed += 1
        delta += 1
    else:
        data_list = raw_data
        if meta_dict is not None and "result_count" in meta_dict:
            rc = meta_dict.get("result_count")
            if isinstance(rc, bool) or not isinstance(rc, int) or rc < 0:
                reasons.append("invalid_result_count")
                structural_malformed += 1
                delta += 1
            elif rc != len(data_list):
                diff = abs(rc - len(data_list))
                reasons.append(f"result_count_mismatch(meta={rc},data={len(data_list)})")
                structural_malformed += diff
                delta += diff

    return data_list, structural_malformed, delta, reasons


def extract_billable_post_ids(data: Any) -> tuple[list[str], int]:
    """Extract all valid billable post IDs regardless of created_at validity.

    Returns (valid_numeric_ids, unidentifiable_count). When unidentifiable_count > 0,
    callers must keep the pre-request reservation unsettled (conservative risk accounting:
    unsettled reservation + identified IDs) to avoid underestimating spend.
    """
    if data is None:
        return [], 0
    if not isinstance(data, list):
        return [], 1
    ids: list[str] = []
    unidentifiable = 0
    for item in data:
        if isinstance(item, dict) and is_valid_numeric_id(item.get("id")):
            ids.append(str(item["id"]))
        else:
            unidentifiable += 1
    return ids, unidentifiable


def extract_billable_user_ids(data: Any) -> tuple[list[str], int]:
    """Extract all valid billable user IDs and count unidentifiable records."""
    if data is None:
        return [], 0
    if not isinstance(data, list):
        return [], 1
    ids: list[str] = []
    unidentifiable = 0
    for item in data:
        if isinstance(item, dict) and is_valid_numeric_id(item.get("id")):
            ids.append(str(item["id"]))
        else:
            unidentifiable += 1
    return ids, unidentifiable


def validate_raw_tweet(tw: Any) -> tuple[bool, str | None]:
    """Validate tweet structure, ASCII numeric ID, and parseable created_at timestamp."""
    if not isinstance(tw, dict):
        return False, "not_dict"
    if not is_valid_numeric_id(tw.get("id")):
        return False, "invalid_id"
    created_at = tw.get("created_at")
    if not isinstance(created_at, str) or not created_at.strip():
        return False, "missing_created_at"
    try:
        parse_bj_time(created_at)
    except (ValueError, TypeError, OverflowError):
        return False, "invalid_created_at"
    return True, None


def validate_budget(value: float, flag_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        sys.exit(f"{flag_name} must be a finite number >= 0, got {value!r}")
    if not math.isfinite(value) or value < 0:
        sys.exit(f"{flag_name} must be a finite number >= 0, got {value}")
    return float(value)


def _validate_finite_nonneg(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    val = float(value)
    if not math.isfinite(val) or val < 0:
        return None
    return val


def load_budget_policy(out_dir: Path) -> dict[str, Any] | None:
    """Load persisted budget policy; fail closed on corrupt JSON or invalid values."""
    policy_path = out_dir / BUDGET_POLICY_FILE
    if not policy_path.exists():
        return None
    try:
        data = json.loads(policy_path.read_text(encoding="utf-8"))
    except Exception as exc:
        sys.exit(f"Corrupt {BUDGET_POLICY_FILE} ({policy_path}): {exc}")
    if not isinstance(data, dict):
        sys.exit(f"Invalid {BUDGET_POLICY_FILE} ({policy_path}): expected JSON object")
    b = _validate_finite_nonneg(data.get("budget_usd"))
    if b is None:
        sys.exit(
            f"Invalid budget_usd in {BUDGET_POLICY_FILE} ({policy_path}): {data.get('budget_usd')!r}"
        )
    if "list_budget_usd" in data and data["list_budget_usd"] is not None:
        lb = _validate_finite_nonneg(data.get("list_budget_usd"))
        if lb is None:
            sys.exit(
                f"Invalid list_budget_usd in {BUDGET_POLICY_FILE} ({policy_path}): "
                f"{data.get('list_budget_usd')!r}"
            )
    return data


def save_budget_policy(
    out_dir: Path, budget_usd: float, list_budget_usd: float | None = None
) -> None:
    doc: dict[str, Any] = {
        "budget_usd": round(float(budget_usd), 4),
        "list_budget_usd": round(float(list_budget_usd), 4)
        if list_budget_usd is not None
        else None,
        "unit": "estimated_usd_cap",
        "updated_at_utc": now_utc_iso(),
    }
    atomic_write_text(
        out_dir / BUDGET_POLICY_FILE, json.dumps(doc, ensure_ascii=False, indent=2)
    )


def resolve_daily_budget(
    out_dir: Path, profile: dict[str, Any], explicit_budget: float | None
) -> tuple[float, str]:
    """Resolve script-estimated daily USD cap: CLI explicit -> budget_policy -> manifest -> profile default."""
    if explicit_budget is not None:
        return validate_budget(explicit_budget, "--budget-usd"), "cli_explicit"
    policy = load_budget_policy(out_dir)
    if policy is not None:
        return float(policy["budget_usd"]), BUDGET_POLICY_FILE
    manifest_path = out_dir / "manifest.json"
    if manifest_path.exists():
        try:
            m = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            sys.exit(f"Corrupt manifest.json while resolving budget ({manifest_path}): {exc}")
        if isinstance(m, dict) and "budget_usd" in m:
            mb = _validate_finite_nonneg(m.get("budget_usd"))
            if mb is None:
                sys.exit(
                    f"Invalid budget_usd in manifest.json ({manifest_path}): {m.get('budget_usd')!r}"
                )
            return mb, "manifest.json"
    return float(profile["default_budget_usd"]), "profile_default"


def compute_list_budget(
    budget_usd: float,
    explicit_list_budget: float | None,
    mode: str,
    profile: dict[str, Any],
) -> tuple[float, str | None]:
    """Compute list phase estimated budget cap, carving out hotspot/search reserve when possible."""
    if explicit_list_budget is not None:
        val = min(budget_usd, validate_budget(explicit_list_budget, "--list-budget-usd"))
        return round(val, 4), None
    if mode in ("full", "list-only", "bot-only"):
        reserve = float(profile["search_reserve_usd"])
        if budget_usd == 0:
            return 0.0, "estimated budget_usd=$0.00: all paid list/search/author calls blocked"
        if budget_usd <= reserve:
            return (
                round(budget_usd, 4),
                f"estimated budget_usd=${budget_usd:.2f} <= reserve=${reserve:.2f}: "
                f"no separate hotspot reserve carved out (list_budget_usd=${budget_usd:.2f})",
            )
        return round(budget_usd - reserve, 4), None
    return round(budget_usd, 4), None


@contextlib.contextmanager
def dir_run_lock(out_dir: Path) -> Iterator[None]:
    """Serialize budget checks, ledger writes, and artifact updates per output directory."""
    out_dir.mkdir(parents=True, exist_ok=True)
    lock_path = out_dir / ".run.lock"
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def detect_prev_cutoff(reports_dir: Path, report_date: str) -> dt.datetime | None:
    """Read the latest prior report's Beijing cutoff timestamp (supports Crypto & AI headers)."""
    if not reports_dir.exists():
        return None
    candidates = sorted(
        p for p in reports_dir.glob("????-??-??.md") if p.stem < report_date
    )
    for path in reversed(candidates):
        head = path.read_text(encoding="utf-8", errors="ignore")[:1200]
        m = re.search(
            r"截止(?:时间)?[：:]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}(?::\d{2})?)",
            head,
        )
        if m:
            raw = m.group(1)
            if len(raw) == 16:
                raw += ":00"
            return parse_bj_time(raw)
    return None


def build_recent_search_path(
    query: str,
    *,
    start_time: str | None = None,
    end_time: str | None = None,
    max_results: int = 100,
    next_token: str | None = None,
    sort_order: str | None = None,
) -> str:
    if len(query) > 512:
        raise ValueError(f"Query exceeds 512 chars ({len(query)}): {query[:80]}...")
    params: dict[str, Any] = {
        "query": query,
        "max_results": max(10, min(100, int(max_results))),
        "tweet.fields": TWEET_FIELDS,
    }
    if start_time:
        params["start_time"] = start_time
    if end_time:
        params["end_time"] = end_time
    if next_token:
        params["next_token"] = next_token
    if sort_order:
        params["sort_order"] = sort_order
    return "/2/tweets/search/recent?" + urllib.parse.urlencode(params)


def build_users_lookup_path(user_ids: list[str]) -> str:
    if not user_ids or len(user_ids) > 100:
        raise ValueError(f"user_ids must be 1..100, got {len(user_ids)}")
    params = {
        "ids": ",".join(user_ids),
        "user.fields": "username,name,verified",
    }
    return "/2/users?" + urllib.parse.urlencode(params)


def build_tweets_lookup_path(tweet_ids: list[str]) -> str:
    if not tweet_ids or len(tweet_ids) > 100:
        raise ValueError(f"tweet_ids must be 1..100, got {len(tweet_ids)}")
    params = {
        "ids": ",".join(tweet_ids),
        "tweet.fields": TWEET_FIELDS,
    }
    return "/2/tweets?" + urllib.parse.urlencode(params)


def resolve_xurl_bin() -> str:
    path = _find_xurl(os.environ.get("XURL_BIN"), os.environ.get("PATH"), os.getcwd())
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise FatalEnvXurlError("xurl executable is no longer available")
    return path


@lru_cache(maxsize=8)
def _find_xurl(configured, search_path, cwd):
    # Pin the chosen executable from preflight through invocation for this CLI environment.
    candidates = [configured] if configured is not None else [
        "xurl", "/opt/homebrew/bin/xurl", "/usr/local/bin/xurl"
    ]
    for name in candidates:
        found = shutil.which(name, path=search_path)
        if found:
            return os.path.abspath(found)
    raise FatalEnvXurlError("xurl unavailable. Check XURL_BIN (explicit overrides PATH) or install xurl.")


def _transient_delay(proc: subprocess.CompletedProcess) -> float | None:
    """Retry only unambiguous, empty, structured failures. Never replay partial data."""
    if not 0 <= proc.returncode < 128:
        return None
    streams = [v.strip() for v in (proc.stdout, proc.stderr) if v and v.strip()]
    if len(streams) != 1:
        return None
    try:
        obj = json.loads(streams[0])
    except ValueError:
        return None
    if not isinstance(obj, dict) or _payload_http_error_status(obj) not in (429, 500, 502, 503):
        return None
    if obj.get("data") not in (None, []) or obj.get("includes") or obj.get("meta"):
        return None
    if re.search(r"NoAuthMethod|RefreshTokenError|Unauthorized|Forbidden|\b40[13]\b", streams[0], re.I):
        return None
    headers = obj.get("headers") or {}
    if not isinstance(headers, dict):
        return None
    delays = [str(v).strip() for d in (headers, obj) for k, v in d.items()
              if k.lower().replace("_", "-") == "retry-after"]
    if any(not re.fullmatch("[0-5]", v) for v in delays):
        return None
    return max([1, *map(int, delays)])


_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})
_PROXY_HOSTNAME_RE = re.compile(
    r"\A[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?\Z"
)
_BAD_PERCENT_RE = re.compile(r"%(?![0-9A-Fa-f]{2})")


@dataclass(frozen=True)
class ProxyPlan:
    xurl_env: dict[str, str]
    curl_env: dict[str, str]
    curl_noproxy: str
    source: str
    redacted_url: str | None
    use_proxy: bool


def _parse_proxy_url(raw_url: str) -> str:
    """Strictly validate a proxy URL and return redacted `scheme://host[:port]`."""
    if not isinstance(raw_url, str) or not raw_url:
        raise ProxyConfigError("invalid_proxy_url:empty")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_url):
        raise ProxyConfigError("invalid_proxy_url:control_or_whitespace")
    try:
        parsed = urllib.parse.urlsplit(raw_url)
    except ValueError:
        raise ProxyConfigError("invalid_proxy_url:malformed") from None
    scheme = (parsed.scheme or "").lower()
    if scheme not in _PROXY_SCHEMES:
        raise ProxyConfigError("invalid_proxy_url:unsupported_scheme")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ProxyConfigError("invalid_proxy_url:unexpected_path_or_query")
    netloc = parsed.netloc
    if not netloc:
        raise ProxyConfigError("invalid_proxy_url:missing_host")
    if netloc.count("@") > 1:
        raise ProxyConfigError("invalid_proxy_url:bad_userinfo")
    if "@" in netloc:
        userinfo, hostport = netloc.rsplit("@", 1)
        if not re.fullmatch(r"[A-Za-z0-9._~!$&'()*+,;=:%-]+", userinfo) or _BAD_PERCENT_RE.search(userinfo):
            raise ProxyConfigError("invalid_proxy_url:bad_userinfo")
    else:
        hostport = netloc
    if not hostport:
        raise ProxyConfigError("invalid_proxy_url:missing_host")
    port_str: str | None = None
    if hostport.startswith("["):
        end_br = hostport.find("]")
        if end_br < 0:
            raise ProxyConfigError("invalid_proxy_url:bad_ipv6")
        ipv6_text = hostport[1:end_br]
        rest = hostport[end_br + 1 :]
        if _BAD_PERCENT_RE.search(ipv6_text):
            raise ProxyConfigError("invalid_proxy_url:bad_ipv6")
        try:
            ipaddress.IPv6Address(ipv6_text)
        except ValueError:
            raise ProxyConfigError("invalid_proxy_url:bad_ipv6") from None
        if rest:
            if not rest.startswith(":"):
                raise ProxyConfigError("invalid_proxy_url:bad_port")
            port_str = rest[1:]
        host_disp = f"[{ipv6_text}]"
    else:
        if "[" in hostport or "]" in hostport or "%" in hostport:
            raise ProxyConfigError("invalid_proxy_url:bad_host")
        if ":" in hostport:
            if hostport.count(":") > 1:
                raise ProxyConfigError("invalid_proxy_url:bad_host")
            host_part, port_str = hostport.split(":", 1)
        else:
            host_part = hostport
        if not host_part:
            raise ProxyConfigError("invalid_proxy_url:missing_host")
        is_ipv4 = False
        try:
            ipaddress.IPv4Address(host_part)
            is_ipv4 = True
        except ValueError:
            pass
        if not is_ipv4:
            stripped_host = host_part.rstrip(".")
            if not stripped_host or len(stripped_host) > 253 or not _PROXY_HOSTNAME_RE.fullmatch(host_part):
                raise ProxyConfigError("invalid_proxy_url:bad_host")
        host_disp = host_part.lower()

    if port_str is not None:
        if not port_str or not ASCII_DIGITS_RE.fullmatch(port_str):
            raise ProxyConfigError("invalid_proxy_url:bad_port")
        if len(port_str.lstrip("0")) > 5:
            raise ProxyConfigError("invalid_proxy_url:bad_port")
        port_num = int(port_str.lstrip("0") or "0")
        if not (1 <= port_num <= 65535):
            raise ProxyConfigError("invalid_proxy_url:bad_port")
        return f"{scheme}://{host_disp}:{port_num}"
    return f"{scheme}://{host_disp}"


def _matches_no_proxy(host: str, port: int, no_proxy: str) -> bool:
    """Match target host:port against NO_PROXY using Go 1.24.13 httpproxy semantics."""
    if not no_proxy or not host:
        return False
    target_host = host.strip().lower()
    if target_host.startswith("[") and target_host.endswith("]"):
        target_host = target_host[1:-1]
    target_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        target_ip = ipaddress.ip_address(target_host)
    except ValueError:
        pass

    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip()
        if not entry:
            continue
        if entry == "*":
            return True
        rule_host = entry
        rule_port = ""
        if rule_host.startswith("["):
            end_br = rule_host.find("]")
            if end_br > 0:
                rest = rule_host[end_br + 1 :]
                if rest.startswith(":"):
                    rule_port = rest[1:]
                    rule_host = rule_host[1:end_br]
                elif not rest:
                    rule_host = rule_host[1:end_br]
        elif "/" not in rule_host and rule_host.count(":") == 1:
            cand_host, cand_port = rule_host.rsplit(":", 1)
            rule_host = cand_host
            rule_port = cand_port
        if rule_port and rule_port != str(port):
            continue
        if "/" in rule_host:
            if target_ip is not None:
                try:
                    if target_ip in ipaddress.ip_network(rule_host, strict=False):
                        return True
                except ValueError:
                    pass
            continue
        try:
            rule_ip = ipaddress.ip_address(rule_host.strip("[]"))
            if target_ip is not None and target_ip == rule_ip:
                return True
            continue
        except ValueError:
            pass
        if target_ip is not None:
            continue
        r_low = rule_host.lower()
        if not r_low:
            continue
        # Go 1.24.13 httpproxy converts "*.example.com" to ".example.com" (subdomain-only).
        if r_low.startswith("*."):
            r_low = r_low[1:]
        if r_low.startswith("."):
            if target_host.endswith(r_low) and len(target_host) > len(r_low):
                return True
        elif target_host == r_low or target_host.endswith("." + r_low):
            return True
    return False


def _read_case_pair(env: dict[str, str], upper: str, lower: str) -> str | None:
    u_raw = env.get(upper)
    l_raw = env.get(lower)
    u_val = u_raw.strip() if isinstance(u_raw, str) and u_raw.strip() else None
    l_val = l_raw.strip() if isinstance(l_raw, str) and l_raw.strip() else None
    if u_val is not None and l_val is not None and u_val != l_val:
        raise ProxyConfigError(f"proxy_env_case_conflict:{upper}")
    return u_val if u_val is not None else l_val


def _rewrite_curl_socks5(url: str) -> str:
    if url.lower().startswith("socks5://"):
        return "socks5h://" + url[len("socks5://") :]
    return url


def _macos_system_proxy(target_host: str) -> tuple[str | None, str | None, bool]:
    """Read macOS SystemConfiguration proxy settings safely (empty in restricted sandboxes)."""
    if sys.platform != "darwin":
        return None, None, False
    try:
        if urllib.request.proxy_bypass_macosx_sysconf(target_host):
            return None, None, True
        proxies = urllib.request.getproxies_macosx_sysconf() or {}
    except Exception:
        return None, None, False
    https_cand = proxies.get("https") or proxies.get("http")
    http_cand = proxies.get("http")
    valid_https: str | None = None
    valid_http: str | None = None
    if isinstance(https_cand, str) and https_cand.strip():
        try:
            _parse_proxy_url(https_cand.strip())
            valid_https = https_cand.strip()
        except ProxyConfigError:
            valid_https = None
    if isinstance(http_cand, str) and http_cand.strip():
        try:
            _parse_proxy_url(http_cand.strip())
            valid_http = http_cand.strip()
        except ProxyConfigError:
            valid_http = None
    return valid_https, valid_http, False


def resolve_proxy_plan(
    base_env: dict[str, str] | None = None,
    *,
    target_host: str = "api.x.com",
    target_port: int = 443,
) -> ProxyPlan:
    """Resolve one canonical proxy plan aligned between Go 1.24.13 xurl and curl."""
    src_env = dict(os.environ if base_env is None else base_env)
    https_val = _read_case_pair(src_env, "HTTPS_PROXY", "https_proxy")
    http_val = _read_case_pair(src_env, "HTTP_PROXY", "http_proxy")
    no_proxy_val = _read_case_pair(src_env, "NO_PROXY", "no_proxy")
    all_proxy_val = _read_case_pair(src_env, "ALL_PROXY", "all_proxy")

    https_redacted = _parse_proxy_url(https_val) if https_val is not None else None
    if http_val is not None:
        _parse_proxy_url(http_val)
    if all_proxy_val is not None:
        _parse_proxy_url(all_proxy_val)

    bypassed = bool(no_proxy_val and _matches_no_proxy(target_host, target_port, no_proxy_val))
    if all_proxy_val is not None and https_val is None and not bypassed:
        raise ProxyConfigError("all_proxy_unsupported_by_xurl")

    chosen_url: str | None = None
    redacted_url: str | None = None
    chosen_http: str | None = http_val
    use_proxy = False
    source = "direct"

    if bypassed:
        source = "no_proxy"
    elif https_val is not None:
        use_proxy = True
        chosen_url = https_val
        redacted_url = https_redacted
        source = "env"
    else:
        mac_https, mac_http, mac_bypass = _macos_system_proxy(target_host)
        if mac_bypass:
            source = "macos_bypass"
        elif mac_https is not None:
            use_proxy = True
            chosen_url = mac_https
            redacted_url = _parse_proxy_url(mac_https)
            if chosen_http is None and mac_http is not None:
                chosen_http = mac_http
            source = "macos_sysconf"

    xurl_env = dict(src_env)
    if no_proxy_val is not None:
        xurl_env["NO_PROXY"] = no_proxy_val
        xurl_env["no_proxy"] = no_proxy_val
    if use_proxy and chosen_url is not None:
        xurl_env["HTTPS_PROXY"] = chosen_url
        xurl_env["https_proxy"] = chosen_url
        if chosen_http is not None:
            xurl_env["HTTP_PROXY"] = chosen_http
            xurl_env["http_proxy"] = chosen_http

    curl_env = dict(src_env)
    if use_proxy and chosen_url is not None:
        curl_https = _rewrite_curl_socks5(chosen_url)
        curl_env["HTTPS_PROXY"] = curl_https
        curl_env["https_proxy"] = curl_https
        if chosen_http is not None:
            curl_http = _rewrite_curl_socks5(chosen_http)
            curl_env["HTTP_PROXY"] = curl_http
            curl_env["http_proxy"] = curl_http
        curl_env.pop("NO_PROXY", None)
        curl_env.pop("no_proxy", None)
        curl_noproxy = ""
    else:
        for k in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
            curl_env.pop(k, None)
        curl_noproxy = "*"

    return ProxyPlan(
        xurl_env=xurl_env,
        curl_env=curl_env,
        curl_noproxy=curl_noproxy,
        source=source,
        redacted_url=redacted_url,
        use_proxy=use_proxy,
    )


def check_x_reachability(proxy_plan: ProxyPlan) -> tuple[bool, str]:
    """Bounded zero-auth curl check used ONLY when xurl --auth app lacks local bearer token."""
    deadline = time.monotonic() + 8.0
    last_reason = "unreachable"
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining < 0.2:
            return False, "timeout"
        max_time = min(5.0, remaining - 0.05)
        connect_timeout = min(3.0, max_time)
        cmd = [
            "curl", "-q", "--silent", "--proto", "=https",
            "--max-redirs", "0",
            "--connect-timeout", f"{connect_timeout:.2f}",
            "--max-time", f"{max_time:.2f}",
            "--noproxy", proxy_plan.curl_noproxy,
            "--output", os.devnull,
            "--write-out", "%{http_code}|%{http_connect}",
            "https://api.x.com/",
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=remaining,
                check=False,
                env=proxy_plan.curl_env,
            )
        except subprocess.TimeoutExpired:
            last_reason = "timeout"
            retry = True
        except OSError as exc:
            return False, f"curl_unavailable:{type(exc).__name__}"
        else:
            raw = proc.stdout.decode("ascii", errors="replace").strip()
            http_code, _, http_connect = raw.partition("|")
            if proc.returncode == 0 and http_connect in ("000", "200") and len(http_code) == 3 and ASCII_DIGITS_RE.fullmatch(http_code):
                if http_code not in ("000", "407") and not (
                    http_connect == "000" and http_code in ("502", "503", "504")
                ):
                    return True, f"http_{http_code}"
            if http_connect and http_connect not in ("000", "200"):
                last_reason = f"http_connect={http_connect}"
                retry = http_connect in ("502", "503", "504")
            elif http_code and http_code != "000":
                last_reason = f"http_{http_code}"
                retry = http_code in ("502", "503", "504")
            else:
                last_reason = f"curl_rc={proc.returncode}"
                retry = proc.returncode in (5, 6, 7, 28, 35, 52, 55, 56)
        if not retry or attempt == 1 or (deadline - time.monotonic()) <= 1.2:
            return False, last_reason
        time.sleep(1.0)
    return False, last_reason


def _invoke_xurl(cmd: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    deadline = time.monotonic() + 65
    run_kwargs: dict[str, Any] = {"env": env} if env is not None else {}
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UncertainXurlOutcomeError("xurl time limit reached")
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False,
                                  timeout=min(30, remaining), **run_kwargs)
        except (subprocess.TimeoutExpired, UnicodeError) as exc:
            raise UncertainXurlOutcomeError("xurl timeout or unreadable response") from exc
        except OSError as exc:
            raise FatalEnvXurlError("Cannot launch xurl. Check executable and permissions.") from exc
        delay = _transient_delay(proc) if not attempt else None
        if delay is None or time.monotonic() + delay >= deadline:
            return proc
        print(f"xurl transient failure, retrying once in {delay}s", file=sys.stderr)
        time.sleep(delay)
    raise AssertionError("unreachable")


def run_xurl(
    path: str,
    app: str | None = None,
    auth: str | None = None,
    username: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    cmd = [resolve_xurl_bin()]
    if app:
        cmd.extend(["--app", app])
    if auth:
        cmd.extend(["--auth", auth])
    if username:
        cmd.extend(["--username", username])
    cmd.append(path)
    effective_env = env
    if effective_env is None:
        plan = resolve_proxy_plan(target_host="api.x.com", target_port=443)
        effective_env = plan.xurl_env
    proc = _invoke_xurl(cmd, env=effective_env)
    for stream in (proc.stdout, proc.stderr):
        try:
            envelope = json.loads(stream or "{}")
        except ValueError:
            continue
        if isinstance(envelope, dict) and (
            _payload_http_error_status(envelope) == 504 or (proc.returncode and envelope.get("data"))
        ):
            detail = _summarize_uncertain_detail(
                proc.stderr or "", proc.stdout or "", returncode=proc.returncode,
            )
            msg = "xurl gateway timeout or ambiguous partial response"
            if detail:
                msg = f"{msg}: {detail}"
            raise UncertainXurlOutcomeError(msg)
    if proc.returncode != 0:
        stderr_text = (proc.stderr or "").strip()
        stdout_text = (proc.stdout or "").strip()
        raw_msg = stderr_text or stdout_text
        other_msg = stdout_text if stderr_text else ""
        # Signal termination (rc < 0 or POSIX 128+sig) leaves request/billing outcome uncertain (R3 P1-4)
        if proc.returncode < 0 or proc.returncode >= 128:
            detail = _summarize_uncertain_detail(raw_msg, other_msg, returncode=proc.returncode)
            msg = f"xurl terminated abnormally (rc={proc.returncode})"
            if detail:
                msg = f"{msg}: {detail}"
            raise UncertainXurlOutcomeError(msg)
        is_fatal = _is_fatal_cli_error(raw_msg, other_msg)
        statuses = [_extract_top_http_status_from_text(v)[0] for v in (raw_msg, other_msg)]
        if not is_fatal and (not any(statuses) or "504" in statuses):
            detail = _summarize_uncertain_detail(raw_msg, other_msg, returncode=proc.returncode)
            msg = "xurl returned no definitive HTTP outcome"
            if detail:
                msg = f"{msg}: {detail}"
            raise UncertainXurlOutcomeError(msg)
        if not is_fatal and re.search(
            r"timed? ?out|connection (reset|closed|aborted)|unexpected EOF|broken pipe|"
            r"context deadline exceeded|network is unreachable|HTTP Error:.*(?:EOF|dial tcp)",
            raw_msg + " " + other_msg, re.I,
        ):
            detail = _summarize_uncertain_detail(raw_msg, other_msg, returncode=proc.returncode)
            msg = "xurl transport error, outcome unknown"
            if detail:
                msg = f"{msg}: {detail}"
            raise UncertainXurlOutcomeError(msg)
        err_cls = FatalEnvXurlError if is_fatal else RuntimeError
        clean_msg = _format_stream_for_summary(raw_msg, returncode=proc.returncode)
        if is_fatal and ("NoAuthMethod" in raw_msg or "RefreshTokenError" in raw_msg):
            app_hint = app or "<app>"
            clean_msg += (
                f" | Hint: check `xurl auth status`, configure app-only bearer "
                f"(`xurl auth app-only --app {app_hint} -`), or re-login "
                f"(`xurl auth oauth2 --app {app_hint}`)"
            )
        raise err_cls(f"xurl failed (rc={proc.returncode}): {clean_msg}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise UncertainXurlOutcomeError(
            f"Invalid JSON from xurl: {exc}: {_summarize_uncertain_detail(proc.stderr, proc.stdout)}"
        ) from exc
    if not isinstance(payload, dict):
        raise UncertainXurlOutcomeError(
            f"Unexpected non-object JSON from xurl: <payload omitted>"
        )
    # Treat responses containing errors without any data, or top-level 4xx/5xx HTTP error status
    # without data (even when meta is present), as failures; classify structured status BEFORE
    # serializing & truncating, and redact secrets first (P1-5).
    if (payload.get("errors") and not payload.get("data")) or (
        not payload.get("data") and _payload_http_error_status(payload) is not None
    ):
        err_cls = FatalEnvXurlError if _is_fatal_payload_error(payload) else RuntimeError
        clean_payload = _summarize_envelope_error(payload)
        raise err_cls(f"X API error response: {clean_payload[:400]}")
    if (
        "data" not in payload
        and "meta" not in payload
        and ("errors" in payload or "title" in payload or "status" in payload)
    ):
        err_cls = FatalEnvXurlError if _is_fatal_payload_error(payload) else RuntimeError
        clean_payload = _summarize_envelope_error(payload)
        raise err_cls(f"X API error response: {clean_payload[:400]}")
    # Redact any embedded secrets inside partial-success `errors` before returning to callers (R3 P1-3)
    return sanitize_response_errors(payload)


def _call_xurl(
    path: str,
    *,
    app: str | None = None,
    auth: str | None = None,
    username: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"app": app}
    if auth:
        kwargs["auth"] = auth
    if username:
        kwargs["username"] = username
    if env is not None:
        kwargs["env"] = env
    return run_xurl(path, **kwargs)


def extract_full_text(tweet: dict[str, Any]) -> str:
    note = tweet.get("note_tweet")
    if isinstance(note, dict) and note.get("text"):
        return str(note["text"])
    return str(tweet.get("text", ""))


def compute_engagement_score(pm: dict[str, Any] | None) -> int:
    if not isinstance(pm, dict):
        return 0
    return (
        int(pm.get("like_count") or 0)
        + 2 * int(pm.get("retweet_count") or 0)
        + 2 * int(pm.get("quote_count") or 0)
        + int(pm.get("bookmark_count") or 0)
    )


def harvest_authors_from_tweets(
    tweets: list[dict[str, Any]],
    cache: dict[str, dict[str, str]],
    updates: dict[str, dict[str, str]] | None = None,
) -> int:
    """Harvest free author_id -> username mappings from tweet self-media URLs.

    Upgrades missing entries or lower-rank (`grok_pack`) entries to `entity_url`,
    while never overwriting existing `entity_url` or `users_api` entries.
    """
    added = 0
    now_iso = dt.datetime.now(TZ_BJ).isoformat(timespec="seconds")
    for tw in tweets:
        if not isinstance(tw, dict):
            continue
        author_id = str(tw.get("author_id", ""))
        tweet_id = str(tw.get("id", ""))
        if not is_valid_numeric_id(author_id) or not is_valid_numeric_id(tweet_id):
            continue
        existing = cache.get(author_id)
        if tw.get("provider") == "fxtwitter":
            info = tw.get("fx_author")
            if (isinstance(info, dict) and is_valid_username(info.get("username"))
                    and author_source_rank(existing) < AUTHOR_SOURCE_RANK["fxtwitter"]):
                entry = {"username": info["username"], "name": str(info.get("name") or ""),
                         "source": "fxtwitter", "updated_at": now_iso}
                cache[author_id] = entry
                if updates is not None:
                    updates[author_id] = entry
                added += 1
            continue
        if existing is not None and author_source_rank(existing) >= AUTHOR_SOURCE_RANK["entity_url"]:
            continue
        urls: list[Any] = []
        entities = tw.get("entities")
        if isinstance(entities, dict) and isinstance(entities.get("urls"), list):
            urls.extend(entities["urls"])
        note_tweet = tw.get("note_tweet")
        if isinstance(note_tweet, dict):
            note_ent = note_tweet.get("entities")
            if isinstance(note_ent, dict) and isinstance(note_ent.get("urls"), list):
                urls.extend(note_ent["urls"])
        for u in urls:
            if not isinstance(u, dict):
                continue
            info = _extract_status_url_info(u.get("expanded_url"))
            if info is not None and info[0] is not None and info[1] == tweet_id:
                username = info[0]
                entry = {
                    "username": username,
                    "name": str(existing.get("name", "")) if isinstance(existing, dict) else "",
                    "source": "entity_url",
                    "updated_at": now_iso,
                }
                cache[author_id] = entry
                if updates is not None:
                    updates[author_id] = entry
                added += 1
                break
    return added


def _extract_authors_from_json_obj(
    obj: Any, collected: dict[str, dict[str, str]], now_iso: str
) -> None:
    items: list[Any] = []
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        for key in ("tweets", "users", "members", "data"):
            val = obj.get(key)
            if isinstance(val, list):
                items.extend(val)
    for item in items:
        if not isinstance(item, dict) or item.get("provider") == "fxtwitter":
            continue
        aid = item.get("author_id")
        uname = (
            item.get("username")
            or item.get("author_username")
            or item.get("screen_name")
            or item.get("handle")
        )
        name = item.get("name") or item.get("author_name") or ""
        # Also support user-object lists where `id` is the user_id and there is no `created_at`
        if not aid and not item.get("created_at") and not item.get("created_at_utc"):
            aid = item.get("id") or item.get("id_str")
        # Also support nested `author` object
        if isinstance(item.get("author"), dict):
            a_obj = item["author"]
            aid = aid or a_obj.get("id") or a_obj.get("id_str")
            uname = uname or a_obj.get("username") or a_obj.get("screen_name")
            name = name or a_obj.get("name") or ""
        if isinstance(uname, str) and uname.startswith("@"):
            uname = uname[1:]
        aid_str = str(aid) if aid is not None else ""
        if is_valid_numeric_id(aid_str) and is_valid_username(uname):
            collected[aid_str] = {
                "username": str(uname),
                "name": str(name or ""),
                "source": "grok_pack",
                "updated_at": now_iso,
            }


def _load_managed_pack_policy(
    cfg: dict[str, Any] | None,
    new_d: Path | None,
) -> dict[str, Any]:
    """Resolve explicit Route A managed pack policy for a profile/directory (fail-closed on marker/state mismatch)."""
    pname = str((cfg or {}).get("name") or "")
    cutover = (cfg or {}).get("managed_cutover_date")
    menv = (cfg or {}).get("managed_environment")
    state_raw = (cfg or {}).get("managed_state_file")
    marker_path = (new_d / ".xwire-managed.json") if (new_d is not None and new_d.exists()) else None
    has_marker = marker_path is not None and (marker_path.exists() or marker_path.is_symlink())

    marker_cutover: str | None = None
    marker_error: str | None = None
    if has_marker and marker_path is not None:
        if marker_path.is_symlink() or not marker_path.is_file():
            marker_error = "managed marker is not a regular file"
        else:
            try:
                mdoc = xwire_bundle.loads(marker_path.read_bytes())
                if not isinstance(mdoc, dict) or mdoc.get("managed") is not True:
                    marker_error = "invalid managed marker payload"
                else:
                    if mdoc.get("profile") and pname and mdoc.get("profile") != pname:
                        marker_error = f"managed marker profile mismatch ({mdoc.get('profile')!r} != {pname!r})"
                    elif isinstance(mdoc.get("cutover_date"), str):
                        marker_cutover = mdoc["cutover_date"]
            except Exception as exc:
                marker_error = f"corrupt managed marker: {exc}"

    is_managed = bool(cutover or menv or state_raw or has_marker)
    if not is_managed:
        return {"managed": False, "error": None, "cutover_date": None, "environment": None, "state": None, "profile": pname}

    eff_cutover = cutover or marker_cutover
    if has_marker and cutover and marker_cutover != cutover:
        marker_error = "managed marker cutover_date mismatch"
    if marker_error:
        return {"managed": True, "error": marker_error, "cutover_date": eff_cutover, "environment": menv, "state": None, "profile": pname}
    if not pname:
        return {"managed": True, "error": "unknown profile for managed pack import", "cutover_date": eff_cutover, "environment": menv, "state": None, "profile": pname}
    if not (cutover and menv and state_raw):
        return {
            "managed": True,
            "error": "managed marker present without complete managed_cutover_date/managed_environment/managed_state_file config",
            "cutover_date": eff_cutover,
            "environment": menv,
            "state": None,
            "profile": pname,
        }
    if new_d is None or not new_d.is_dir():
        return {"managed": True, "error": "missing managed pack directory", "cutover_date": cutover,
                "environment": menv, "state": None, "profile": pname}
    state_path = Path(state_raw)
    if state_path.is_symlink() or not state_path.is_file():
        return {
            "managed": True,
            "error": f"managed state.json missing or unsafe: {state_path}",
            "cutover_date": cutover,
            "environment": menv,
            "state": None,
            "profile": pname,
        }
    try:
        state_doc = xwire_bundle.validate_parent_state(
            xwire_bundle.loads(state_path.read_bytes()),
            profile=pname,
            environment=menv,
        )
    except Exception as exc:
        return {
            "managed": True,
            "error": f"invalid managed state.json: {exc}",
            "cutover_date": cutover,
            "environment": menv,
            "state": None,
            "profile": pname,
        }
    if state_doc.get("cutover_date") != cutover:
        return {
            "managed": True,
            "error": f"managed state cutover_date mismatch ({state_doc.get('cutover_date')} != {cutover})",
            "cutover_date": cutover,
            "environment": menv,
            "state": None,
            "profile": pname,
        }
    return {
        "managed": True,
        "error": None,
        "cutover_date": cutover,
        "environment": menv,
        "state": state_doc,
        "profile": pname,
    }


def _seed_pack(
    path: Path,
    *,
    profile: str | None = None,
    auto: bool = True,
    managed_policy: dict[str, Any] | None = None,
    managed_policies_by_profile: dict[str, dict[str, Any]] | None = None,
    today_bj: dt.date | None = None,
):
    if path.is_symlink() or not path.is_file() or (auto and path.parent.is_symlink()):
        raise ValueError("not a regular pack")
    if "candidates" in path.parts:
        raise ValueError("uncommitted candidate directory cannot be imported")
    if auto:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", path.name):
            return None
        dt.date.fromisoformat(path.stem)
    raw_bytes = path.read_bytes()
    obj = xwire_bundle.loads(raw_bytes)
    is_bundle = isinstance(obj, dict) and bool(xwire_bundle.MARKERS.intersection(obj))

    # Resolve managed policy for explicit --from-file as well as directory scans
    eff_policy = managed_policy
    if eff_policy is None and managed_policies_by_profile and isinstance(obj, dict):
        obj_prof = obj.get("profile")
        if isinstance(obj_prof, str) and obj_prof in managed_policies_by_profile:
            eff_policy = managed_policies_by_profile[obj_prof]

    dated = bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", path.name))
    if not auto and isinstance(obj, dict) and (is_bundle or "report_date" in obj or "run_status" in obj or dated):
        if managed_policies_by_profile and obj.get("profile") not in managed_policies_by_profile:
            raise ValueError("unknown profile for explicit pack")
        if dated and obj.get("report_date", path.stem) != path.stem:
            raise ValueError("explicit pack filename/date mismatch")
        if eff_policy and eff_policy.get("managed"):
            if eff_policy.get("error") or obj.get("profile") != eff_policy["profile"]:
                raise ValueError("invalid managed control or profile")
            if not xwire_bundle._valid_date_str(obj.get("report_date", path.stem if dated else None)):
                raise ValueError("missing or invalid explicit pack date")
    if is_bundle:
        bv = obj.get("bundle_version")
        if "delivery_status" in obj or "candidate_sealed" in obj:
            raise ValueError("candidate index JSON cannot be imported as author pack")
        if bv == 3:
            if eff_policy and eff_policy.get("managed"):
                if eff_policy.get("error") or eff_policy.get("state") is None:
                    raise ValueError(f"managed control state unavailable: {eff_policy.get('error')}")
                xwire_bundle.verify_managed_pack_against_state(
                    raw_bytes,
                    obj,
                    eff_policy["state"],
                    report_date=path.stem if auto else None,
                    today_bj=today_bj,
                )
            else:
                xwire_bundle.validate(obj, profile=profile, date=path.stem if auto else None)
            return {"tweets": obj["tweets"]}
        if bv == 2:
            xwire_bundle.validate(obj, profile=profile, date=path.stem if auto else None)
            if eff_policy and eff_policy.get("managed"):
                cut = eff_policy.get("cutover_date")
                if eff_policy.get("error") or (cut is not None and obj["report_date"] >= cut):
                    if eff_policy.get("error") or eff_policy.get("state") is None:
                        raise ValueError(f"managed control state unavailable: {eff_policy.get('error')}")
                    xwire_bundle.verify_managed_pack_against_state(
                        raw_bytes,
                        obj,
                        eff_policy["state"],
                        report_date=path.stem if auto else None,
                        today_bj=today_bj,
                    )
            return {"tweets": obj["tweets"]}
        # Unknown version or partial markers: fail closed, never fall back to legacy
        xwire_bundle.validate(obj, profile=profile, date=path.stem if auto else None)
        return {"tweets": obj["tweets"]}

    # Non-bundle (legacy v1 pack or explicit plain JSON)
    if eff_policy and eff_policy.get("managed"):
        cut = eff_policy.get("cutover_date")
        is_date_name = bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", path.name))
        obj_date = obj.get("report_date") if isinstance(obj, dict) else None
        cand_date = path.stem if (auto or is_date_name) else (obj_date if isinstance(obj_date, str) else None)
        if auto:
            if eff_policy.get("error"):
                raise ValueError(f"managed control state unavailable: {eff_policy.get('error')}")
            if cut is not None and cand_date is not None and cand_date >= cut:
                raise ValueError(f"legacy/unmarked pack rejected on managed date {cand_date} (>= {cut})")
        elif cand_date is not None and cut is not None and cand_date >= cut:
            raise ValueError(f"explicit legacy pack rejected on managed date {cand_date} (>= {cut})")

    if auto and isinstance(obj, dict):
        if ((profile is not None and obj.get("profile", profile) != profile)
                or obj.get("report_date", path.stem) != path.stem
                or obj.get("run_status", "partial") not in ("partial", "complete", "empty")):
            raise ValueError("legacy pack identity/status mismatch")
    return obj


def collect_authors_from_local_packs(
    wiki_root: Path | None = None,
    extra_files: list[Path] | None = None,
    *,
    strict_extra: bool = False,
    data_root: Path | None = None,
    profile: dict[str, Any] | None = None,
    extra_profiles: list[dict[str, Any]] | None = None,
    include_default_packs: bool | None = None,
    today_bj: dt.date | None = None,
    managed_errors: list[str] | None = None,
) -> dict[str, dict[str, str]]:
    """Collect free `author_id -> username` mappings from profile grok-packs, read-only legacy fallback, and extra files."""
    collected: dict[str, dict[str, str]] = {}
    now_bj_dt = _now_bj()
    now_iso = now_bj_dt.isoformat(timespec="seconds")
    eff_today_bj = today_bj if today_bj is not None else now_bj_dt.date()
    scan_data_root = data_root if data_root is not None else DATA_ROOT

    dir_pairs: list[tuple[Path | None, Path | None, str, dict[str, Any] | None]] = []
    policies_by_profile: dict[str, dict[str, Any]] = {}
    profiles_for_policy: list[dict[str, Any]] = []
    if profile is not None:
        profiles_for_policy.append(profile)
    if extra_profiles:
        profiles_for_policy.extend(extra_profiles)
    if extra_files and include_default_packs is False and profile is None:
        entries, _ = _collect_profile_inventory(data_root=scan_data_root, wiki_root=wiki_root, strict=True)
        profiles_for_policy = [cfg for _, cfg in entries] + profiles_for_policy
    for cfg in profiles_for_policy:
        pname = str(cfg.get("name") or "")
        new_d_pol = (
            Path(cfg["grok_pack_dir"])
            if cfg.get("grok_pack_dir")
            else (scan_data_root / "grok-packs" / pname if (scan_data_root is not None and pname) else None)
        )
        mpol = _load_managed_pack_policy(cfg, new_d_pol)
        if pname and (pname not in policies_by_profile or mpol["managed"]):
            policies_by_profile[pname] = mpol

    if include_default_packs is False or (
        include_default_packs is None
        and wiki_root is None
        and data_root is None
        and profile is None
        and not extra_profiles
    ):
        # Caller explicitly disabled default pack scanning (e.g. --no-default-packs)
        pass
    else:
        profiles_to_scan: list[dict[str, Any]] = []
        if profile is not None:
            profiles_to_scan.append(profile)
            if extra_profiles:
                profiles_to_scan.extend(extra_profiles)
        else:
            entries, _ = _collect_profile_inventory(
                data_root=scan_data_root,
                wiki_root=wiki_root,
                strict=True,
            )
            profiles_to_scan.extend(cfg for _, cfg in entries)
            if extra_profiles:
                profiles_to_scan.extend(extra_profiles)

        if profiles_to_scan:
            seen_pair_keys: set[tuple[Path | None, Path | None]] = set()
            for cfg in profiles_to_scan:
                pname = str(cfg.get("name") or "")
                new_d = (
                    Path(cfg["grok_pack_dir"])
                    if cfg.get("grok_pack_dir")
                    else (
                        scan_data_root / "grok-packs" / pname
                        if (scan_data_root is not None and pname)
                        else None
                    )
                )
                leg_d = (
                    Path(cfg["legacy_grok_pack_dir"])
                    if cfg.get("legacy_grok_pack_dir")
                    else (
                        wiki_root / f"tmp/grok-{pname}"
                        if (wiki_root is not None and pname)
                        else None
                    )
                )
                key = (
                    new_d.resolve() if new_d is not None else None,
                    leg_d.resolve() if leg_d is not None else None,
                )
                if key not in seen_pair_keys:
                    seen_pair_keys.add(key)
                    dir_pairs.append((new_d, leg_d, pname, cfg))
                mpol = _load_managed_pack_policy(cfg, new_d)
                if pname and (pname not in policies_by_profile or mpol["managed"]):
                    policies_by_profile[pname] = mpol
        else:
            if scan_data_root is not None:
                for rel_new, rel_old in (("grok-packs/crypto", "tmp/grok-crypto"), ("grok-packs/ai", "tmp/grok-ai")):
                    dir_pairs.append((scan_data_root / rel_new, (wiki_root / rel_old) if wiki_root is not None else None, Path(rel_new).name, None))
            elif wiki_root is not None:
                for rel_old in ("tmp/grok-crypto", "tmp/grok-ai"):
                    dir_pairs.append((None, wiki_root / rel_old, rel_old.split("-")[-1], None))

    # 1. Scan new DATA_ROOT packs first; record filenames so legacy packs only fill missing pre-cutover batches.
    batch_names_by_new_dir: dict[Path, set[str]] = {}
    new_batches_by_pair: list[tuple[Path | None, set[str], str, dict[str, Any]]] = []
    for new_d, leg_d, pname, cfg in dir_pairs:
        mpol = _load_managed_pack_policy(cfg, new_d)
        if policies_by_profile.get(pname, {}).get("managed"):
            mpol = policies_by_profile[pname]
        if mpol["managed"] and mpol["error"]:
            if managed_errors is not None:
                managed_errors.append(mpol["error"])
            print(
                f"[WARN] Halting managed pack import for profile {pname or 'unknown'}: {mpol['error']}",
                file=sys.stderr,
            )
        batch_names: set[str] = set()
        if new_d is not None and new_d.exists():
            r_new = new_d.resolve()
            if r_new in batch_names_by_new_dir:
                batch_names = batch_names_by_new_dir[r_new]
            else:
                for p in sorted(new_d.glob("*.json")):
                    batch_names.add(p.name)
                    try:
                        obj = _seed_pack(
                            p,
                            profile=pname or None,
                            managed_policy=mpol,
                            today_bj=eff_today_bj,
                        )
                    except (OSError, TypeError, ValueError, RecursionError, OverflowError) as exc:
                        if mpol["managed"] and managed_errors is not None:
                            managed_errors.append(str(exc))
                        print(f"[WARN] Ignoring author pack {p.name}: {exc}", file=sys.stderr)
                        continue
                    _extract_authors_from_json_obj(obj, collected, now_iso)
                batch_names_by_new_dir[r_new] = batch_names
        if managed_errors is not None and mpol.get("state"):
            for day, entry in mpol["state"].get("managed_dates", {}).items():
                if (0 <= (eff_today_bj - dt.date.fromisoformat(day)).days < 7 and
                        (not entry["pack_delivery_confirmed"] or f"{day}.json" not in batch_names)):
                    managed_errors.append(f"missing or unconfirmed pack {pname}/{day}")
        new_batches_by_pair.append((leg_d, batch_names, pname, mpol))

    # 2. Read-only legacy fallback: strictly forbidden for managed dates or errored managed chains.
    seen_leg_dirs: set[Path] = set()
    for leg_d, new_batch_names, pname, mpol in new_batches_by_pair:
        if leg_d is None or not leg_d.exists():
            continue
        r_leg = leg_d.resolve()
        if r_leg in seen_leg_dirs:
            continue
        seen_leg_dirs.add(r_leg)
        for p in sorted(leg_d.glob("*.json")):
            if p.name in new_batch_names:
                continue
            if mpol["managed"]:
                if mpol["error"]:
                    print(
                        f"[WARN] Skipping legacy fallback {p.name} for managed profile {pname or 'unknown'}: {mpol['error']}",
                        file=sys.stderr,
                    )
                    continue
                if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", p.name) and p.stem >= str(mpol["cutover_date"]):
                    print(
                        f"[WARN] Rejecting legacy fallback {p.name} on managed date (>= {mpol['cutover_date']})",
                        file=sys.stderr,
                    )
                    continue
            try:
                obj = _seed_pack(
                    p,
                    profile=pname or None,
                    managed_policy=mpol,
                    today_bj=eff_today_bj,
                )
            except (OSError, TypeError, ValueError, RecursionError, OverflowError) as exc:
                print(f"[WARN] Ignoring legacy author pack {p.name}: {exc}", file=sys.stderr)
                continue
            leg_tmp: dict[str, dict[str, str]] = {}
            _extract_authors_from_json_obj(obj, leg_tmp, now_iso)
            for aid, entry in leg_tmp.items():
                if aid not in collected:
                    collected[aid] = entry

    # 3. Explicit --from-file extras (v3 / managed packs still enforced; plain non-pack JSON preserved)
    single_policy = (
        policies_by_profile.get(str(profile.get("name") or ""))
        if profile is not None
        else (next(iter(policies_by_profile.values())) if len(policies_by_profile) == 1 else None)
    )
    for ef in extra_files or []:
        try:
            obj = _seed_pack(
                ef,
                profile=str(profile.get("name") or "") or None if profile is not None else None,
                auto=False,
                managed_policy=single_policy if (profile is not None and single_policy and single_policy.get("managed")) else None,
                managed_policies_by_profile=policies_by_profile,
                today_bj=eff_today_bj,
            )
        except Exception as exc:
            if strict_extra:
                sys.exit(f"Failed to read author seed file {ef}: {exc}")
            continue
        _extract_authors_from_json_obj(obj, collected, now_iso)
    return collected


def _ledger_day(entries, day, *, carry_pending=False):
    """Pair within ONE ledger before filtering so midnight cannot strand a reservation."""
    settled = {r["res_id"] for r in entries if r.get("kind") != "reservation" and r.get("res_id")}
    for row in entries:
        if row.get("kind") == "reservation":
            if row.get("res_id") in settled:
                continue
            if carry_pending:
                yield row
                continue
        if row.get("utc_day") == day:
            yield row


def _discover_budget_roots(
    ledger_path: Path,
    current_data_root: Path,
    active_profile: dict[str, Any] | None = None,
) -> set[Path]:
    """Discover all profile work_roots independent of in-memory PROFILES cache."""
    _, all_work_roots = _collect_profile_inventory(
        active_profile=active_profile,
        data_root=current_data_root,
        strict=True,
    )
    roots: set[Path] = set(all_work_roots)
    if current_data_root.is_dir():
        for ledger_file in _safe_iter_ledger_files(current_data_root):
            roots.add(ledger_file.parent.parent)
        for child in sorted(current_data_root.iterdir()):
            if not child.is_symlink() and child.is_dir() and child.name.endswith("-daily-xurl"):
                roots.add(child.resolve())
    return roots


def _check_app_budget(path, app, day, amount):
    value = os.getenv("XURL_APP_UTC_BUDGET_USD", "").strip()
    resolved_path = path.resolve()
    current_data_root = DATA_ROOT.resolve()
    # Fail-Closed billing root verification: ALWAYS verify the actual runtime DATA_ROOT
    # (never infer billing root from --out-dir), even when XURL_APP_UTC_BUDGET_USD is unset.
    app_is_registered = False
    if not _IN_SELF_TEST and app and app != "default":
        try:
            xwire_config.verify_billing_root(
                app,
                current_data_root,
                project_root=PROJECT_ROOT,
                require_registered=bool(value),
            )
            app_is_registered = app in xwire_config.read_billing_roots(PROJECT_ROOT)
        except xwire_config.ConfigError as exc:
            sys.exit(
                f"Billing root registry check failed: {exc}. "
                f"Run `python3 scripts/xurl_daily.py register-billing-root --app {app} --data-root {current_data_root}` first."
            )
    if app_is_registered and not resolved_path.is_relative_to(current_data_root):
        sys.exit(
            f"Billing root registry check failed: ledger path {resolved_path} is outside "
            f"canonical DATA_ROOT={current_data_root} for registered app {app!r}."
        )
    if not value:
        return
    limit = _validate_finite_nonneg(float(value)) if re.fullmatch(r"(?:\d+\.?\d*|\.\d+)", value) else None
    if limit is None:
        sys.exit("Invalid XURL_APP_UTC_BUDGET_USD. Expected a nonnegative USD amount.")
    roots = _discover_budget_roots(resolved_path, current_data_root)
    if (
        not app
        or app == "default"
        or not resolved_path.is_relative_to(current_data_root)
        or resolved_path.parent.parent not in roots
        or resolved_path.name != "cost_ledger.jsonl"
    ):
        sys.exit("Shared cap requires an explicit app and a standard profile output directory inside DATA_ROOT")
    entries = []
    seen = set()
    for root in sorted(roots):
        if not root.is_dir():
            continue
        for child in sorted(root.iterdir()):
            if child.is_symlink() or not child.is_dir():
                continue
            file = child / "cost_ledger.jsonl"
            if file.is_symlink() or not file.is_file():
                continue
            resolved_f = file.resolve()
            if resolved_f in seen:
                continue
            seen.add(resolved_f)
            for row in _ledger_day(CostLedger(file).entries, day, carry_pending=True):
                if (row.get("app") or "default") in {app, "default"}:
                    entries.append(row)
    spent = CostLedger.summarize_entries(entries)["effective_committed_usd"]
    if spent + amount > limit + 1e-9:
        raise SharedBudgetCapError(f"Shared UTC app cap reached ({spent:.4f} + {amount:.4f} > {limit:.4f} USD)")


def _serialize_ledger_write(method):
    """Order: report directory -> shared ledger lock. No network or backoff inside."""
    @wraps(method)
    def locked(self, **kwargs):
        start = kwargs.pop("search_start", None)
        def check_start():
            if start is not None and start < _now_bj() - dt.timedelta(days=RECENT_SEARCH_MAX_AGE_DAYS):
                raise ExpiredSearchWindow("search window expired while waiting, rerun with a fresh cutoff")

        if method.__name__ == "reserve":
            try:
                executable = resolve_xurl_bin()
            except FatalEnvXurlError as exc:
                raise PreflightBlockedError(str(exc)) from exc
            if self.window is not None:
                # Directory -> credit window -> short ledger lock. Resolve proxy plan,
                # validate low-balance threshold, and run preflight probe BEFORE reservation
                # so unreachable proxies/TLS failures never write phantom reservations.
                plan = self.window.proxy_plan
                threshold = self.window.low_balance_threshold
                if self.window.doc is None:
                    plan = resolve_proxy_plan(target_host="api.x.com", target_port=443)
                    try:
                        threshold = xurl_credits.low_balance_threshold()
                    except ValueError as exc:
                        raise PreflightBlockedError(str(exc)) from exc
                self.window.acquire()
                check_start()
                app = kwargs.get("app")
                if self.window.doc is None:
                    _check_app_budget(self.path, app, dt.datetime.now(dt.timezone.utc).date().isoformat(),
                                      kwargs["reserved_usd"])
                    self.window.proxy_plan = plan
                try:
                    self.window.start(
                        self,
                        app,
                        executable,
                        env=plan.xurl_env if plan is not None else None,
                        threshold=threshold,
                        reachability_check=(
                            (lambda p=plan: check_x_reachability(p)) if plan is not None else None
                        ),
                    )
                except xurl_credits.CreditsTransportError as exc:
                    raise PreflightBlockedError(sanitize_error_text(str(exc))) from exc
                check_start()
        resolved_p = self.path.resolve()
        runtime_data_root = DATA_ROOT.resolve()
        in_data_root = resolved_p.is_relative_to(runtime_data_root)
        _, all_work_roots = _collect_profile_inventory(data_root=runtime_data_root, strict=True)
        if not os.getenv("XURL_APP_UTC_BUDGET_USD") and not in_data_root and (
            resolved_p.parent.parent not in all_work_roots
        ):
            return method(self, **kwargs)
        lock = runtime_data_root / "xurl-daily" / ".ledger.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        with lock.open("a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            return method(self, **kwargs)
    return locked


class CostLedger:
    """Tracks every X API call and calculates gross vs UTC-day deduplicated cost."""

    def __init__(self, ledger_path: Path, window: xurl_credits.CreditWindow | None = None) -> None:
        self.window = window
        self.path = ledger_path
        self.entries: list[dict[str, Any]] = []
        if ledger_path.exists():
            for line in ledger_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self.entries.append(json.loads(line))

    @_serialize_ledger_write
    def reserve(
        self,
        *,
        tag: str,
        endpoint: str,
        query: str | None,
        reserved_usd: float,
        app: str | None = None,
    ) -> str:
        """Persist a pre-request budget reservation before calling X API."""
        now_utc = dt.datetime.now(dt.timezone.utc)
        _check_app_budget(self.path, app, now_utc.date().isoformat(), reserved_usd)
        res_id = f"res_{now_utc.strftime('%Y%m%dT%H%M%S%fZ')}_{os.getpid()}_{len(self.entries)}"
        entry = {
            "kind": "reservation",
            "res_id": res_id,
            "ts_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "utc_day": now_utc.strftime("%Y-%m-%d"),
            "app": app or "default",
            "tag": tag,
            "endpoint": endpoint,
            "query": query,
            "reserved_usd": round(float(reserved_usd), 4),
        }
        if self.window is not None:
            entry[xurl_credits.KEY] = self.window.id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.entries.append(entry)
        return res_id

    @_serialize_ledger_write
    def record(
        self,
        *,
        tag: str,
        endpoint: str,
        query: str | None,
        post_ids: list[str],
        user_ids: list[str],
        meta: dict[str, Any] | None = None,
        error: str | None = None,
        app: str | None = None,
        res_id: str | None = None,
    ) -> None:
        now_utc = dt.datetime.now(dt.timezone.utc)
        clean_err = sanitize_error_text(error) if error else None
        entry = {
            "kind": "settlement",
            "res_id": res_id,
            "ts_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "utc_day": now_utc.strftime("%Y-%m-%d"),
            "app": app or "default",
            "tag": tag,
            "endpoint": endpoint,
            "query": query,
            "post_count": len(post_ids),
            "post_ids": post_ids,
            "user_count": len(user_ids),
            "user_ids": user_ids,
            "meta": meta or {},
            "error": clean_err,
        }
        if self.window is not None:
            entry[xurl_credits.KEY] = self.window.id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self.entries.append(entry)

    @staticmethod
    def summarize_entries(entries: list[dict[str, Any]]) -> dict[str, Any]:
        gross_posts = 0
        gross_users = 0
        unique_posts_by_scope: set[tuple[str, str, str]] = set()
        unique_users_by_scope: set[tuple[str, str, str]] = set()
        by_tag: dict[str, dict[str, Any]] = {}
        by_app_posts: dict[str, set[tuple[str, str]]] = {}
        by_app_users: dict[str, set[tuple[str, str]]] = {}
        reservations: dict[str, float] = {}
        settled_res_ids: set[str] = set()
        errors = 0
        settlement_calls = 0

        for e in entries:
            if e.get("kind") == "reservation":
                rid = e.get("res_id")
                if rid:
                    reservations[str(rid)] = float(e.get("reserved_usd", 0.0))
                continue
            settlement_calls += 1
            if e.get("res_id"):
                settled_res_ids.add(str(e["res_id"]))
            day = e.get("utc_day", "")
            app_scope = str(e.get("app") or "default")
            tag = e.get("tag", "unknown")
            st = by_tag.setdefault(
                tag, {"calls": 0, "gross_posts": 0, "gross_users": 0, "errors": 0}
            )
            st["calls"] += 1
            if e.get("error"):
                errors += 1
                st["errors"] += 1
                continue
            pids = e.get("post_ids") or []
            uids = e.get("user_ids") or []
            gross_posts += len(pids)
            gross_users += len(uids)
            st["gross_posts"] += len(pids)
            st["gross_users"] += len(uids)
            ap = by_app_posts.setdefault(app_scope, set())
            au = by_app_users.setdefault(app_scope, set())
            for pid in pids:
                unique_posts_by_scope.add((app_scope, day, str(pid)))
                ap.add((day, str(pid)))
            for uid in uids:
                unique_users_by_scope.add((app_scope, day, str(uid)))
                au.add((day, str(uid)))

        pending_reserved = round(
            sum(amt for rid, amt in reservations.items() if rid not in settled_res_ids), 4
        )
        dedup_posts = len(unique_posts_by_scope)
        dedup_users = len(unique_users_by_scope)
        est_dedup = round(
            dedup_posts * RATE_POST_READ + dedup_users * RATE_USER_READ, 4
        )
        by_app = {
            app_name: {
                "dedup_posts_utc_day": len(by_app_posts.get(app_name, set())),
                "dedup_users_utc_day": len(by_app_users.get(app_name, set())),
                "est_cost_dedup_usd": round(
                    len(by_app_posts.get(app_name, set())) * RATE_POST_READ
                    + len(by_app_users.get(app_name, set())) * RATE_USER_READ,
                    4,
                ),
            }
            for app_name in sorted(set(by_app_posts) | set(by_app_users))
        }
        return {
            "total_calls": settlement_calls,
            "errors": errors,
            "gross_posts": gross_posts,
            "dedup_posts_utc_day": dedup_posts,
            "gross_users": gross_users,
            "dedup_users_utc_day": dedup_users,
            "est_cost_dedup_usd": est_dedup,
            "pending_reserved_usd": pending_reserved,
            "effective_committed_usd": round(est_dedup + pending_reserved, 4),
            "est_cost_gross_usd": round(
                gross_posts * RATE_POST_READ + gross_users * RATE_USER_READ, 4
            ),
            "post_cost_dedup_usd": round(dedup_posts * RATE_POST_READ, 4),
            "user_cost_dedup_usd": round(dedup_users * RATE_USER_READ, 4),
            "by_app": by_app,
            "by_tag": by_tag,
        }

    def summarize(self) -> dict[str, Any]:
        return self.summarize_entries(self.entries)


def _author_counts(ledger):
    manual, returned = set(), set()
    legacy = False
    for row in ledger.entries:
        ids = row.get("user_ids") or []
        returned.update(ids)
        if ids and row.get("tag") == "users_lookup_manual":
            valid = (row.get("meta") or {}).get("resolved_user_ids")
            if valid is None:
                legacy = True
            else:
                manual.update(valid)
    return {"manual_resolved": None if legacy else len(manual),
            "ledger_unique_users": len(returned)}


def refresh_manifest_cost(out_dir: Path, ledger: CostLedger) -> None:
    """Keep manifest.json cost in sync after ad-hoc query / lookup-users calls."""
    manifest_path = out_dir / "manifest.json"
    if not manifest_path.exists():
        return
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if isinstance(manifest, dict):
        manifest["cost"] = ledger.summarize()
        manifest.setdefault("author_resolution", {}).update(_author_counts(ledger))
        atomic_write_text(
            manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2)
        )


def _read_cache_unlocked(cache_path: Path) -> dict[str, dict[str, str]]:
    cache: dict[str, dict[str, str]] = {}
    if cache_path == DEFAULT_SHARED_CACHE and LEGACY_CRYPTO_CACHE.exists():
        cache.update(json.loads(LEGACY_CRYPTO_CACHE.read_text(encoding="utf-8")))
    if cache_path.exists():
        cache.update(json.loads(cache_path.read_text(encoding="utf-8")))
    return cache


def load_author_cache(cache_path: Path) -> dict[str, dict[str, str]]:
    return _read_cache_unlocked(cache_path)


def _parse_author_updated_at(raw: Any) -> dt.datetime | None:
    """Parse an author_cache updated_at ISO-8601 timestamp into UTC datetime, or None."""
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _decide_author_merge(
    old_entry: dict[str, Any], new_entry: dict[str, Any]
) -> tuple[str, bool]:
    """Decide merge action ('upgrade' | 'update' | 'keep') and username conflict flag.

    Precedence: higher source rank always wins; on equal rank across ALL sources,
    only a strictly newer parsed UTC updated_at wins (same/older/unparseable keeps existing).
    """
    old_rank = author_source_rank(old_entry)
    new_rank = author_source_rank(new_entry)
    old_user = str(old_entry.get("username") or "")
    new_user = str(new_entry.get("username") or "")
    is_conflict = bool(old_user and new_user and old_user.lower() != new_user.lower())
    if new_rank > old_rank:
        return "upgrade", is_conflict
    if new_rank < old_rank:
        return "keep", is_conflict
    old_ts = _parse_author_updated_at(old_entry.get("updated_at"))
    new_ts = _parse_author_updated_at(new_entry.get("updated_at"))
    if new_ts is not None and (old_ts is None or new_ts > old_ts):
        return "update", is_conflict
    return "keep", is_conflict


def merge_author_cache_with_stats(
    cache_path: Path, updates: dict[str, dict[str, str]]
) -> tuple[dict[str, dict[str, str]], dict[str, int]]:
    """Lock, re-read disk cache, validate & priority-merge updates, and atomically replace."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cache_path.with_suffix(cache_path.suffix + ".lock")
    stats = {
        "added": 0,
        "upgraded": 0,
        "updated": 0,
        "skipped_invalid": 0,
        "conflicts": 0,
    }
    now_iso = dt.datetime.now(TZ_BJ).isoformat(timespec="seconds")
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            merged = _read_cache_unlocked(cache_path)
            changed = False
            for aid, raw_entry in updates.items():
                if (
                    not is_valid_numeric_id(aid)
                    or not isinstance(raw_entry, dict)
                    or not is_valid_username(raw_entry.get("username"))
                ):
                    stats["skipped_invalid"] += 1
                    continue
                raw_ts = raw_entry.get("updated_at")
                # Preserve explicit empty updated_at (e.g. from legacy migration) so it cannot
                # fabricate a 'now' timestamp and overwrite a real timestamped entry.
                ts_val = str(raw_ts) if "updated_at" in raw_entry and raw_ts is not None else now_iso
                entry = {
                    "username": str(raw_entry["username"]),
                    "name": str(raw_entry.get("name") or ""),
                    "source": str(raw_entry.get("source") or "grok_pack"),
                    "updated_at": ts_val,
                }
                old_entry = merged.get(aid)
                if old_entry is None:
                    if not entry["updated_at"]:
                        entry["updated_at"] = now_iso
                    merged[aid] = entry
                    stats["added"] += 1
                    changed = True
                    continue
                action, is_conflict = _decide_author_merge(old_entry, entry)
                if is_conflict:
                    stats["conflicts"] += 1
                if action == "upgrade":
                    if not entry["name"] and old_entry.get("name"):
                        entry["name"] = str(old_entry["name"])
                    if not entry["updated_at"]:
                        entry["updated_at"] = now_iso
                    merged[aid] = entry
                    stats["upgraded"] += 1
                    changed = True
                elif action == "update":
                    if not entry["name"] and old_entry.get("name"):
                        entry["name"] = str(old_entry["name"])
                    if (
                        old_entry.get("username") != entry["username"]
                        or old_entry.get("name") != entry["name"]
                        or old_entry.get("updated_at") != entry["updated_at"]
                    ):
                        merged[aid] = entry
                        stats["updated"] += 1
                        changed = True
            if changed or not cache_path.exists():
                atomic_write_text(
                    cache_path,
                    json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True),
                )
            return merged, stats
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def merge_and_save_author_cache(
    cache_path: Path, updates: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    merged, _ = merge_author_cache_with_stats(cache_path, updates)
    return merged


def save_author_cache(cache_path: Path, cache: dict[str, dict[str, str]]) -> None:
    merge_and_save_author_cache(cache_path, cache)


def maybe_seed_local_authors(
    cache_path: Path, *, enabled: bool = True, profile: dict[str, Any] | None = None,
    managed_errors: list[str] | None = None
) -> dict[str, dict[str, str]]:
    if not enabled:
        return load_author_cache(cache_path)
    seed_updates = collect_authors_from_local_packs(
        _EXPLICIT_WIKI_ROOT,
        managed_errors=managed_errors,
        data_root=DATA_ROOT,
        profile=None,
        extra_profiles=[profile] if profile is not None else None,
        include_default_packs=True,
    )
    if seed_updates:
        cache, _ = merge_author_cache_with_stats(cache_path, seed_updates)
        return cache
    return load_author_cache(cache_path)


def paginate_recent_search(
    *,
    tag: str,
    query: str,
    start_time: str,
    end_time: str,
    max_results: int,
    max_pages: int,
    sort_order: str | None,
    pages_dir: Path,
    ledger: CostLedger,
    budget_usd: float,
    app: str | None,
    auth: str | None = None,
    username: str | None = None,
    run_nonce: str | None = None,
    write_legacy_meta: bool = True,
) -> dict[str, Any]:
    """Fetch paginated search results with strict pre-request budget & [S, T) window checks."""
    pages_dir.mkdir(parents=True, exist_ok=True)
    start_dt = parse_bj_time(start_time)
    end_dt = parse_bj_time(end_time)
    next_token: str | None = None
    seen_tokens: set[str] = set()
    all_tweets: list[dict[str, Any]] = []
    page_files: list[str] = []
    page_sha256s: dict[str, str] = {}
    stop_reason = "exhausted"
    errors_seen = 0
    fatal_env = False
    uncertain_outcome = False
    partial_errors_count = 0
    out_of_window_dropped = 0
    malformed_count = 0

    nonce = (
        run_nonce
        or (dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ") + f"_{os.getpid()}")
    )
    for page_idx in range(1, max_pages + 1):
        spent = ledger.summarize()["effective_committed_usd"]
        remaining = budget_usd - spent
        affordable = int((remaining + 1e-9) / RATE_POST_READ)
        if affordable < MIN_SEARCH_RESULTS:
            stop_reason = (
                f"budget_cap_reached(spent={spent:.3f},cap={budget_usd:.2f},"
                f"rem={max(0.0, remaining):.3f})"
            )
            break

        page_max = min(max(MIN_SEARCH_RESULTS, int(max_results)), min(100, affordable))
        path = build_recent_search_path(
            query,
            start_time=start_time,
            end_time=end_time,
            max_results=page_max,
            next_token=next_token,
            sort_order=sort_order,
        )
        # Persist pre-request budget reservation so post-call write failures never double-spend
        try:
            res_id = ledger.reserve(
                tag=tag,
                endpoint="/2/tweets/search/recent",
                query=query,
                reserved_usd=page_max * RATE_POST_READ,
                search_start=start_dt,
                app=app,
            )
        except ExpiredSearchWindow as exc:
            errors_seen += 1
            stop_reason = f"error:{exc}"
            break
        except SharedBudgetCapError as exc:
            stop_reason = f"budget_cap_reached(shared:{exc})"
            break
        except PreflightBlockedError as exc:
            errors_seen += 1
            fatal_env = True
            stop_reason = f"preflight_blocked:{sanitize_error_text(str(exc))}"
            break
        try:
            call_env = ledger.window.env if ledger.window is not None else None
            payload = _call_xurl(path, app=app, auth=auth, username=username, env=call_env)
        except RuntimeError as exc:
            errors_seen += 1
            if isinstance(exc, FatalEnvXurlError):
                fatal_env = True
            is_uncertain = isinstance(exc, UncertainXurlOutcomeError)
            if is_uncertain:
                uncertain_outcome = True
            err_meta: dict[str, Any] = {}
            if is_uncertain:
                err_meta["uncertain_outcome"] = True
                err_meta["unsettled_res_id"] = res_id
            ledger.record(
                tag=tag,
                endpoint="/2/tweets/search/recent",
                query=query,
                post_ids=[],
                user_ids=[],
                meta=err_meta,
                error=str(exc),
                app=app,
                res_id=None if is_uncertain else res_id,
            )
            stop_reason = f"error:{sanitize_error_text(str(exc))}"
            break

        payload = sanitize_response_errors(payload)
        raw_data = payload.get("data")
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        partial_errors_count += count_payload_errors(payload.get("errors"))

        # Separate billing ID extraction from content validation, AND check payload
        # structure / meta.result_count consistency (P1-1):
        # - bill every valid ASCII numeric ID even if created_at is broken;
        # - if any record is unidentifiable OR payload has structural/result_count anomalies,
        #   leave res_id unsettled (conservative risk accounting: unsettled reservation +
        #   identified IDs) and count malformed records so degraded protection triggers.
        data_items, struct_malformed, count_delta, anomaly_reasons = inspect_search_payload(
            payload
        )
        billable_ids, unidentifiable_count = extract_billable_post_ids(raw_data)
        has_budget_risk = unidentifiable_count > 0 or count_delta > 0 or bool(anomaly_reasons)
        record_meta = dict(meta)
        if has_budget_risk:
            if unidentifiable_count > 0:
                record_meta["unidentifiable_posts"] = unidentifiable_count
            if anomaly_reasons:
                record_meta["structural_anomalies"] = anomaly_reasons
            record_meta["unsettled_res_id"] = res_id
            record_meta["risk_accounting"] = (
                "conservative_unsettled_reservation_plus_identified_ids"
            )
        ledger.record(
            tag=tag,
            endpoint="/2/tweets/search/recent",
            query=query,
            post_ids=billable_ids,
            user_ids=[],
            meta=record_meta,
            app=app,
            res_id=res_id if not has_budget_risk else None,
        )

        # Write pages with run-scoped names so interrupted reruns cannot overwrite prior completed pages
        page_file = pages_dir / f"{tag}_{nonce}_p{page_idx:02d}.json"
        page_text = json.dumps(payload, ensure_ascii=False, indent=2)
        atomic_write_text(page_file, page_text)
        page_files.append(page_file.name)
        page_sha256s[page_file.name] = hashlib.sha256(page_text.encode("utf-8")).hexdigest()

        malformed_count += struct_malformed
        for tw in data_items:
            ok, _reason = validate_raw_tweet(tw)
            if not ok:
                malformed_count += 1
                continue
            if in_half_open_window(tw.get("created_at"), start_dt, end_dt):
                all_tweets.append(tw)
            else:
                out_of_window_dropped += 1

        new_token = meta.get("next_token")
        if not new_token:
            stop_reason = "exhausted"
            break
        if new_token in seen_tokens:
            stop_reason = "duplicate_token"
            break
        seen_tokens.add(new_token)
        next_token = new_token
        if page_idx == max_pages:
            stop_reason = "max_pages_reached"

    if len(page_files) == 0 and errors_seen > 0:
        status = "failed"
    elif len(page_files) == 0 and stop_reason.startswith("budget_cap_reached"):
        status = "skipped_budget"
    elif stop_reason == "exhausted" and partial_errors_count == 0 and malformed_count == 0:
        status = "empty" if len(all_tweets) == 0 else "complete"
    else:
        status = "partial"

    recorded_at = now_utc_iso()
    result = {
        "tag": tag,
        "query": query,
        "start_time": start_time,
        "end_time": end_time,
        "pages": len(page_files),
        "page_files": page_files,
        "page_sha256s": page_sha256s,
        "raw_count": len(all_tweets),
        "out_of_window_dropped": out_of_window_dropped,
        "malformed_count": malformed_count,
        "status": status,
        "stop_reason": stop_reason,
        "has_more_token": bool(next_token and stop_reason != "exhausted"),
        "partial_errors_count": partial_errors_count,
        "recorded_at_utc": recorded_at,
        "fatal_env": fatal_env,
        "uncertain_outcome": uncertain_outcome,
        "tweets": all_tweets,
    }
    if page_files and write_legacy_meta:
        meta_doc = {k: v for k, v in result.items() if k not in ("tweets", "fatal_env", "uncertain_outcome")}
        atomic_write_text(
            pages_dir / f"{tag}_meta.json",
            json.dumps(meta_doc, ensure_ascii=False, indent=2),
        )
    return result


def resolve_missing_authors(
    *,
    tweets: list[dict[str, Any]],
    cache: dict[str, dict[str, str]],
    cache_updates: dict[str, dict[str, str]],
    ledger: CostLedger,
    budget_usd: float,
    mode: str,
    app: str | None,
    auth: str | None = None,
    username: str | None = None,
    min_engagement: int = 0,
    list_author_ids: set[str] | None = None,
    search_min_engagement: int | None = None,
    fx=None,
) -> dict[str, Any]:
    """Resolve uncached author_ids via /2/users?ids=... within hard budget_usd."""
    free_added = harvest_authors_from_tweets(tweets, cache, updates=cache_updates)
    if mode == "none":
        unresolved = len(
            {
                str(tw.get("author_id", ""))
                for tw in tweets
                if is_valid_numeric_id(tw.get("author_id"))
                and str(tw.get("author_id")) not in cache
            }
        )
        return {
            "free_harvested": free_added,
            "api_resolved": 0,
            "fx_resolved": 0,
            "skipped_low_engagement": 0,
            "unresolved": unresolved,
        }

    author_scores: dict[str, tuple[int, int]] = {}
    for tw in tweets:
        aid = str(tw.get("author_id", ""))
        if not is_valid_numeric_id(aid) or aid in cache:
            continue
        eng = compute_engagement_score(tw.get("public_metrics"))
        cnt, best = author_scores.get(aid, (0, 0))
        author_scores[aid] = (cnt + 1, max(best, eng))

    eligible_ids = list(author_scores.keys())
    skipped_low_eng = 0
    list_aids = list_author_ids or set()
    use_source_aware = mode == "auto" and search_min_engagement is not None
    if mode == "auto" and (min_engagement > 0 or search_min_engagement is not None):
        filtered: list[str] = []
        for a in eligible_ids:
            is_list = a in list_aids
            threshold = (
                min_engagement
                if (is_list or search_min_engagement is None)
                else max(0, int(search_min_engagement))
            )
            if author_scores[a][1] >= threshold:
                filtered.append(a)
        skipped_low_eng = len(eligible_ids) - len(filtered)
        eligible_ids = filtered

    if use_source_aware:
        ordered_ids = sorted(
            eligible_ids,
            key=lambda a: (1 if a in list_aids else 0, author_scores[a][1], author_scores[a][0]),
            reverse=True,
        )
    else:
        ordered_ids = sorted(
            eligible_ids,
            key=lambda a: (author_scores[a][1], author_scores[a][0]),
            reverse=True,
        )

    fx_resolved = 0
    preflight_error: str | None = None
    if fx is not None and fx.enabled and ordered_ids:
        try:
            profiles = fx.profiles(ordered_ids)
        except PreflightBlockedError as exc:
            preflight_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
            print(
                f"[WARN] Author lookup skipped paid fallback ({preflight_error})",
                file=sys.stderr,
            )
            ordered_ids = []
        else:
            for aid, entry in profiles.items():
                cache[aid] = entry
                cache_updates[aid] = entry
            fx_resolved = len(profiles)
            ordered_ids = [aid for aid in ordered_ids if aid not in profiles]

    # Enforce budget_usd across both 'auto' and 'all' modes by re-checking
    # effective_committed_usd before EVERY batch (P1-5).
    resolved = 0
    cursor = 0
    while cursor < len(ordered_ids):
        spent = ledger.summarize()["effective_committed_usd"]
        remaining_usd = budget_usd - spent
        affordable_users = int((remaining_usd + 1e-9) / RATE_USER_READ)
        if affordable_users <= 0:
            break
        batch = ordered_ids[cursor : cursor + min(100, affordable_users)]
        cursor += len(batch)
        path = build_users_lookup_path(batch)
        try:
            res_id = ledger.reserve(
                tag="users_lookup",
                endpoint="/2/users",
                query=f"ids_count={len(batch)}",
                reserved_usd=len(batch) * RATE_USER_READ,
                app=app,
            )
        except SharedBudgetCapError:
            break
        except PreflightBlockedError as exc:
            preflight_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
            print(
                f"[WARN] Paid author lookup blocked by preflight ({preflight_error})",
                file=sys.stderr,
            )
            break
        try:
            call_env = ledger.window.env if ledger.window is not None else None
            payload = _call_xurl(path, app=app, auth=auth, username=username, env=call_env)
        except RuntimeError as exc:
            is_uncertain = isinstance(exc, UncertainXurlOutcomeError)
            err_meta = (
                {"uncertain_outcome": True, "unsettled_res_id": res_id}
                if is_uncertain
                else {}
            )
            ledger.record(
                tag="users_lookup",
                endpoint="/2/users",
                query=f"ids_count={len(batch)}",
                post_ids=[],
                user_ids=[],
                meta=err_meta,
                error=str(exc),
                app=app,
                res_id=None if is_uncertain else res_id,
            )
            break
        raw_users = payload.get("data")
        billable_uids, unidentifiable_u = extract_billable_user_ids(raw_users)
        missing_data_anomaly = raw_users is None and not payload.get("errors")
        has_u_risk = unidentifiable_u > 0 or missing_data_anomaly
        u_meta: dict[str, Any] = {}
        if has_u_risk:
            if unidentifiable_u > 0:
                u_meta["unidentifiable_users"] = unidentifiable_u
            if missing_data_anomaly:
                u_meta["structural_anomalies"] = ["missing_users_data_without_errors"]
            u_meta["unsettled_res_id"] = res_id
            u_meta["risk_accounting"] = (
                "conservative_unsettled_reservation_plus_identified_ids"
            )
        ledger.record(
            tag="users_lookup",
            endpoint="/2/users",
            query=f"ids_count={len(batch)}",
            post_ids=[],
            user_ids=billable_uids,
            meta=u_meta,
            app=app,
            res_id=res_id if not has_u_risk else None,
        )
        now_iso = dt.datetime.now(TZ_BJ).isoformat(timespec="seconds")
        for u in raw_users if isinstance(raw_users, list) else []:
            if not isinstance(u, dict) or not is_valid_numeric_id(u.get("id")):
                continue
            uid = str(u["id"])
            uname = str(u.get("username", ""))
            if uid not in batch or not is_valid_username(uname):
                continue
            entry = {
                "username": uname,
                "name": str(u.get("name", "")),
                "source": "users_api",
                "updated_at": now_iso,
            }
            cache[uid] = entry
            cache_updates[uid] = entry
            resolved += 1

    still_missing = sum(1 for a in author_scores if a not in cache)
    out = {
        "free_harvested": free_added,
        "api_resolved": resolved,
        "fx_resolved": fx_resolved,
        "skipped_low_engagement": skipped_low_eng,
        "unresolved": still_missing,
    }
    if preflight_error is not None:
        out["preflight_error"] = preflight_error
    return out


def classify_window_bucket(
    created_at_utc: str | None,
    *,
    window_start_dt: dt.datetime | None,
    cutoff_dt: dt.datetime | None,
    prev_cutoff_dt: dt.datetime | None,
) -> str:
    if not created_at_utc or window_start_dt is None or cutoff_dt is None:
        return "unknown"
    try:
        ts = parse_bj_time(created_at_utc)
    except (ValueError, TypeError):
        return "unknown"
    if ts >= cutoff_dt:
        return "post_cutoff"
    if window_start_dt <= ts < cutoff_dt:
        return "main"
    if prev_cutoff_dt is not None and prev_cutoff_dt < window_start_dt and prev_cutoff_dt <= ts < window_start_dt:
        return "gap"
    return "out_of_window"


def _extract_tweet_urls(tw: dict[str, Any]) -> list[str]:
    ent_urls: list[str] = []
    entities = tw.get("entities")
    if isinstance(entities, dict) and isinstance(entities.get("urls"), list):
        for u in entities["urls"]:
            if isinstance(u, dict):
                exp = u.get("expanded_url")
                if isinstance(exp, str) and exp:
                    ent_urls.append(exp)
    note_tweet = tw.get("note_tweet")
    if isinstance(note_tweet, dict):
        nt_entities = note_tweet.get("entities")
        if isinstance(nt_entities, dict) and isinstance(nt_entities.get("urls"), list):
            for u in nt_entities["urls"]:
                if isinstance(u, dict):
                    exp = u.get("expanded_url")
                    if isinstance(exp, str) and exp:
                        ent_urls.append(exp)
    raw_urls = tw.get("urls")
    if isinstance(raw_urls, list):
        for u in raw_urls:
            if isinstance(u, str) and u:
                ent_urls.append(u)
    return list(dict.fromkeys(ent_urls))


def merge_and_dedup_tweets(
    groups: list[dict[str, Any]],
    cache: dict[str, dict[str, str]],
    *,
    window_start_dt: dt.datetime | None = None,
    cutoff_dt: dt.datetime | None = None,
    prev_cutoff_dt: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Merge tweets across groups, preserving note_tweet full text, URL/source unions,
    whole real public_metrics snapshots (never field-wise max), and window_bucket classification.
    """
    by_id: dict[str, dict[str, Any]] = {}
    text_from_note: dict[str, bool] = {}
    official_ids = {
        str(tw["id"]) for g in groups for tw in g["tweets"]
        if isinstance(tw, dict) and is_valid_numeric_id(tw.get("id"))
        and tw.get("provider") != "fxtwitter"
    }
    sources_by_id: dict[str, list[str]] = {}

    for g in groups:
        tag = str(g["tag"])
        obs_at = g.get("recorded_at_utc")
        obs_at_str = str(obs_at) if isinstance(obs_at, str) and obs_at else None
        for tw in g["tweets"]:
            if not isinstance(tw, dict) or not is_valid_numeric_id(tw.get("id")):
                continue
            tid = str(tw["id"])
            sources = sources_by_id.setdefault(tid, [])
            if tag not in sources:
                sources.append(tag)
            is_fx = tw.get("provider") == "fxtwitter"
            if is_fx and tid in official_ids:
                continue
            observed = tw.get("local_reuse_observed_at_utc") if tw.get("local_reuse") else obs_at_str
            is_note = bool(
                isinstance(tw.get("note_tweet"), dict) and tw["note_tweet"].get("text")
            )
            full_text = extract_full_text(tw)
            urls = _extract_tweet_urls(tw)
            pm_raw = tw.get("public_metrics")
            pm: dict[str, Any] = dict(pm_raw) if isinstance(pm_raw, dict) else {}
            conv_id = str(tw.get("conversation_id") or "")
            ref_tweets = tw.get("referenced_tweets") or []

            if tid not in by_id:
                aid = str(tw.get("author_id", ""))
                uinfo = cache.get(aid, {})
                username = str(uinfo.get("username", ""))
                if not username:
                    fx_a = tw.get("fx_author") if isinstance(tw.get("fx_author"), dict) else {}
                    cand_u = fx_a.get("username") or tw.get("username")
                    if is_valid_username(cand_u):
                        username = str(cand_u).strip().lstrip("@")
                display_name = str(uinfo.get("name", ""))
                if not display_name and isinstance(tw.get("fx_author"), dict):
                    display_name = str(tw["fx_author"].get("name") or "")
                created_utc = str(tw.get("created_at") or tw.get("created_at_utc") or "")
                try:
                    created_bj = (
                        parse_bj_time(created_utc).strftime("%Y-%m-%d %H:%M:%S")
                        if created_utc
                        else ""
                    )
                except (ValueError, TypeError):
                    created_bj = ""
                url = (
                    f"https://x.com/{username}/status/{tid}"
                    if username
                    else f"https://x.com/i/web/status/{tid}"
                )
                bucket = classify_window_bucket(
                    created_utc,
                    window_start_dt=window_start_dt,
                    cutoff_dt=cutoff_dt,
                    prev_cutoff_dt=prev_cutoff_dt,
                )
                by_id[tid] = {
                    "id": tid,
                    "author_id": aid,
                    "username": username,
                    "name": display_name,
                    "created_at_utc": created_utc,
                    "created_at_bj": created_bj,
                    "window_bucket": bucket,
                    "text": full_text,
                    "public_metrics": pm,
                    "metrics_observed_at_utc": observed,
                    "conversation_id": conv_id,
                    "referenced_tweets": list(ref_tweets) if isinstance(ref_tweets, list) else [],
                    "urls": urls,
                    "url": url,
                    "sources": [tag],
                }
                if is_fx:
                    by_id[tid]["provider"] = "fxtwitter"
                text_from_note[tid] = is_note
            else:
                cur = by_id[tid]
                if tag not in cur["sources"]:
                    cur["sources"].append(tag)
                # Prefer note_tweet full text; otherwise keep longer non-empty text
                cur_note = text_from_note[tid]
                if is_note and not cur_note:
                    cur["text"] = full_text
                    text_from_note[tid] = True
                elif is_note == cur_note and len(full_text) > len(cur["text"]):
                    cur["text"] = full_text
                # Union URLs in order
                for u in urls:
                    if u not in cur["urls"]:
                        cur["urls"].append(u)
                # Backfill missing thread/reference metadata
                if not cur["conversation_id"] and conv_id:
                    cur["conversation_id"] = conv_id
                if not cur["referenced_tweets"] and isinstance(ref_tweets, list) and ref_tweets:
                    cur["referenced_tweets"] = list(ref_tweets)
                if not cur["author_id"] and tw.get("author_id"):
                    cur["author_id"] = str(tw["author_id"])
                # Keep whole real public_metrics snapshot with highest engagement (tie-break: later observed_at)
                cur_pm = cur["public_metrics"]
                cur_key = (
                    compute_engagement_score(cur_pm),
                    1 if cur_pm else 0,
                    cur["metrics_observed_at_utc"] or "",
                )
                new_key = (
                    compute_engagement_score(pm),
                    1 if pm else 0,
                    observed or "",
                )
                if new_key > cur_key:
                    cur["public_metrics"] = pm
                    cur["metrics_observed_at_utc"] = observed

    # Refresh author info from latest cache
    for item in by_id.values():
        item["sources"] = sources_by_id[item["id"]]
        uinfo = cache.get(item["author_id"], {})
        if uinfo.get("username"):
            item["username"] = str(uinfo["username"])
            item["name"] = str(uinfo.get("name", item.get("name", "")))
            item["url"] = f"https://x.com/{item['username']}/status/{item['id']}"

    return sorted(
        by_id.values(), key=lambda x: (x["created_at_utc"], x["id"]), reverse=True
    )


def preserve_prior_snapshot_manifest(out_dir: Path) -> None:
    """Before replacing manifest.json, preserve the prior snapshot's manifest as a sibling
    `<stem>_manifest.json` if it was created before sibling manifests existed (P2-1).
    """
    manifest_path = out_dir / "manifest.json"
    if not manifest_path.exists():
        return
    try:
        prev_m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(prev_m, dict):
        return
    tf_rel = prev_m.get("tweets_file")
    if not isinstance(tf_rel, str) or not tf_rel.endswith("_tweets.json"):
        return
    out_root = out_dir.resolve()
    snap_path = (out_dir / tf_rel).resolve()
    if not snap_path.is_relative_to(out_root) or not snap_path.exists():
        return
    sib_path = snap_path.with_name(
        snap_path.name[: -len("_tweets.json")] + "_manifest.json"
    )
    if sib_path.resolve().is_relative_to(out_root) and not sib_path.exists():
        atomic_write_text(sib_path, json.dumps(prev_m, ensure_ascii=False, indent=2))


def load_and_validate_group_pages(
    pages_dir: Path,
    group_meta: dict[str, Any],
    *,
    enforce_window: bool = True,
) -> tuple[list[dict[str, Any]], int, dict[str, str]]:
    """Strictly validate page file confinement, content hashes, payload schema,
    page-level error/pagination evidence, and declared counts (P1-2, P1-4).

    Returns (valid_in_window_tweets, actual_malformed_count, actual_page_sha256s).
    """
    tag = str(group_meta.get("tag") or "unknown")
    page_files = group_meta.get("page_files")
    if not isinstance(page_files, list) or not all(isinstance(x, str) and x for x in page_files):
        raise ValueError(f"Invalid page_files list in group meta {tag!r}")
    if group_meta.get("pages") is not None and len(page_files) != int(group_meta["pages"]):
        raise ValueError(
            f"pages count mismatch for {tag!r}: declared={group_meta['pages']} actual={len(page_files)}"
        )

    start_dt = (
        parse_bj_time(str(group_meta["start_time"]))
        if enforce_window and group_meta.get("start_time")
        else None
    )
    end_dt = (
        parse_bj_time(str(group_meta["end_time"]))
        if enforce_window and group_meta.get("end_time")
        else None
    )
    if enforce_window and page_files and (start_dt is None or end_dt is None):
        raise ValueError(f"Missing start_time/end_time in windowed group meta {tag!r}")

    declared_hashes = group_meta.get("page_sha256s")
    if declared_hashes is not None and not isinstance(declared_hashes, dict):
        raise ValueError(f"Invalid page_sha256s in group meta {tag!r}")

    pages_root = pages_dir.resolve()
    tweets: list[dict[str, Any]] = []
    actual_dropped = 0
    actual_malformed = 0
    actual_partial_errors = 0
    last_page_has_next_token = False
    actual_page_sha256s: dict[str, str] = {}
    declared_malformed = group_meta.get("malformed_count")

    for pf in page_files:
        p = (pages_dir / pf).resolve()
        if not p.is_relative_to(pages_root):
            raise ValueError(f"page_file escapes pages directory for {tag!r}: {pf!r}")
        if not p.exists() or not p.is_file():
            raise ValueError(f"Missing page file for {tag!r}: {pf}")
        raw_bytes = p.read_bytes()
        pf_sha = hashlib.sha256(raw_bytes).hexdigest()
        actual_page_sha256s[pf] = pf_sha
        if isinstance(declared_hashes, dict) and pf in declared_hashes:
            if str(declared_hashes[pf]) != pf_sha:
                raise ValueError(
                    f"Page content SHA-256 mismatch for {pf} in {tag!r}: "
                    f"declared={str(declared_hashes[pf])[:12]} actual={pf_sha[:12]}"
                )
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise ValueError(f"Corrupt JSON in page file {pf} for {tag!r}: {exc}") from exc
        if not isinstance(payload, dict) or ("data" not in payload and "meta" not in payload):
            raise ValueError(
                f"Invalid page payload in {pf} for {tag!r}: must be JSON object with 'data' or 'meta'"
            )

        # Accumulate page-level partial errors and last-page pagination state (P1-4, R3 P2-1)
        actual_partial_errors += count_payload_errors(payload.get("errors"))

        # Always validate 'meta' structure BEFORE inspecting 'data' so non-list data cannot bypass meta checks
        raw_meta = payload.get("meta")
        meta_invalid = raw_meta is not None and not isinstance(raw_meta, dict)
        if meta_invalid:
            if declared_malformed is not None and int(declared_malformed) > 0:
                actual_malformed += 1
            else:
                raise ValueError(f"Invalid 'meta' field in {pf} for {tag!r}: expected object")
        last_page_has_next_token = bool(isinstance(raw_meta, dict) and raw_meta.get("next_token"))

        raw_data = payload.get("data")
        if raw_data is not None and not isinstance(raw_data, list):
            if declared_malformed is not None and int(declared_malformed) > 0:
                actual_malformed += 1
                continue
            raise ValueError(f"Invalid 'data' field in {pf} for {tag!r}: expected list")

        if enforce_window:
            data_items, struct_malformed, _delta, reasons = inspect_search_payload(payload)
            # Avoid double-counting meta_not_dict already counted above
            if meta_invalid and "meta_not_dict" in reasons:
                struct_malformed = max(0, struct_malformed - 1)
            if struct_malformed > 0:
                if declared_malformed is not None and int(declared_malformed) > 0:
                    actual_malformed += struct_malformed
                else:
                    raise ValueError(
                        f"Structural/result_count anomaly in {pf} for {tag!r}: {', '.join(reasons)}"
                    )
        else:
            if raw_data is None and not payload.get("errors"):
                if declared_malformed is not None and int(declared_malformed) > 0:
                    actual_malformed += 1
                    data_items = []
                else:
                    raise ValueError(
                        f"Missing 'data' without 'errors' in {pf} for tweet_ids group {tag!r}"
                    )
            else:
                data_items = raw_data or []

        for tw in data_items:
            ok, _reason = validate_raw_tweet(tw)
            if not ok:
                actual_malformed += 1
                continue
            if enforce_window and start_dt is not None and end_dt is not None:
                if in_half_open_window(tw.get("created_at"), start_dt, end_dt):
                    tweets.append(tw)
                else:
                    actual_dropped += 1
            else:
                tweets.append(tw)

    if group_meta.get("raw_count") is not None and len(tweets) != int(group_meta["raw_count"]):
        raise ValueError(
            f"raw_count mismatch for {tag!r}: declared={group_meta['raw_count']} actual={len(tweets)}"
        )
    if (
        group_meta.get("out_of_window_dropped") is not None
        and actual_dropped != int(group_meta["out_of_window_dropped"])
    ):
        raise ValueError(
            f"out_of_window_dropped mismatch for {tag!r}: "
            f"declared={group_meta['out_of_window_dropped']} actual={actual_dropped}"
        )
    if declared_malformed is not None and actual_malformed != int(declared_malformed):
        raise ValueError(
            f"malformed_count mismatch for {tag!r}: "
            f"declared={declared_malformed} actual={actual_malformed}"
        )
    if (
        group_meta.get("partial_errors_count") is not None
        and actual_partial_errors != int(group_meta["partial_errors_count"])
    ):
        raise ValueError(
            f"partial_errors_count mismatch for {tag!r}: "
            f"declared={group_meta['partial_errors_count']} actual={actual_partial_errors}"
        )
    if (
        group_meta.get("has_more_token") is not None
        and last_page_has_next_token != bool(group_meta["has_more_token"])
    ):
        raise ValueError(
            f"has_more_token mismatch for {tag!r}: "
            f"declared={bool(group_meta['has_more_token'])} actual={last_page_has_next_token}"
        )
    if group_meta.get("query_mode") == "tweet_ids" and "requested_ids" in group_meta:
        requested = group_meta["requested_ids"]
        if (not isinstance(requested, list) or not all(is_valid_numeric_id(tid) for tid in requested)
                or len(set(requested)) != len(requested)):
            raise ValueError(f"Invalid requested_ids for {tag!r}")
        returned_ids = {tw["id"] for tw in tweets}
        if not returned_ids.issubset(requested):
            raise ValueError(f"Unrequested post in {tag!r}")
        if group_meta.get("missing_ids") != [tid for tid in requested if tid not in returned_ids]:
            raise ValueError(f"missing_ids mismatch for {tag!r}")
    return tweets, actual_malformed, actual_page_sha256s


def _format_unresolved_hint(
    tweets: list[dict[str, Any]],
    profile_name: str,
    report_date: str,
    *,
    app: str | None = None,
    out_dir: Path | str | None = None,
    cache_file: Path | str | None = None,
    allow_command: bool = True,
) -> str | None:
    unresolved = sorted(
        {
            str(t["author_id"])
            for t in tweets
            if is_valid_numeric_id(t.get("author_id")) and not t.get("username")
        }
    )
    if not unresolved:
        return None
    sample = ",".join(unresolved[:25])
    extra = f" (showing first 25 of {len(unresolved)})" if len(unresolved) > 25 else ""
    if not allow_command:
        return (
            f"Unresolved authors   : {len(unresolved)}{extra}\n"
            f"Unresolved IDs       : {sample}"
        )
    parts = [
        "python3",
        "scripts/xurl_daily.py",
        "--profile",
        shlex.quote(profile_name),
        "lookup-users",
        "--date",
        shlex.quote(report_date),
    ]
    if out_dir is not None:
        parts.extend(["--out-dir", shlex.quote(str(out_dir))])
    if cache_file is not None:
        parts.extend(["--cache-file", shlex.quote(str(cache_file))])
    if app and app != "default":
        parts.extend(["--app", shlex.quote(app)])
    parts.extend(["--user-ids", shlex.quote(sample)])
    return (
        f"Unresolved authors   : {len(unresolved)}{extra}\n"
        f"Lookup hint          : {' '.join(parts)}"
    )


def get_profile(
    name: str,
    *,
    profile_file: str | Path | None = None,
    data_root: str | Path | None = None,
    wiki_root: str | Path | None = None,
) -> dict[str, Any]:
    return load_runtime_profile(
        name,
        profile_file=profile_file,
        data_root=data_root,
        wiki_root=wiki_root,
    )


def resolve_paths(
    profile: dict[str, Any], args: argparse.Namespace, report_date: str
) -> tuple[Path, Path]:
    out_dir = (
        Path(args.out_dir)
        if getattr(args, "out_dir", None)
        else (profile["work_root"] / report_date)
    )
    cache_path = (
        Path(args.cache_file)
        if getattr(args, "cache_file", None)
        else DEFAULT_SHARED_CACHE
    )
    return out_dir, cache_path


def cmd_seed_authors(profile: dict[str, Any], args: argparse.Namespace) -> None:
    cache_path = Path(args.cache_file) if args.cache_file else DEFAULT_SHARED_CACHE
    extra_files = [Path(p) for p in (args.from_file or [])]
    updates = collect_authors_from_local_packs(
        _EXPLICIT_WIKI_ROOT,
        extra_files=extra_files,
        strict_extra=True,
        data_root=DATA_ROOT,
        profile=None,
        extra_profiles=[profile],
        include_default_packs=not args.no_default_packs,
    )
    merged, stats = merge_author_cache_with_stats(cache_path, updates)
    print(
        json.dumps(
            {
                "cache_file": str(cache_path),
                "scanned_candidates": len(updates),
                "total_cached": len(merged),
                **stats,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _published_tweets(out_dir, manifest):
    # Strictly verify current published snapshot exists and matches manifest SHA-256
    tf_rel = manifest.get("tweets_file")
    expected_sha = manifest.get("tweets_sha256")
    if (
        not isinstance(tf_rel, str)
        or not tf_rel
        or not isinstance(expected_sha, str)
        or not re.fullmatch(r"[0-9a-f]{64}", expected_sha)
    ):
        sys.exit("Snapshot check failed: manifest.json missing valid tweets_file or 64-hex tweets_sha256")
    out_root = out_dir.resolve()
    prev_snap_path = (out_dir / tf_rel).resolve()
    if not prev_snap_path.is_relative_to(out_root) or not prev_snap_path.is_file():
        sys.exit(f"Snapshot check failed: published snapshot missing or outside out_dir: {tf_rel}")
    prev_snap_bytes = prev_snap_path.read_bytes()
    actual_sha = hashlib.sha256(prev_snap_bytes).hexdigest()
    if actual_sha != expected_sha:
        sys.exit(
            f"Snapshot check failed: published snapshot integrity check failed "
            f"(Integrity error: {tf_rel} sha256={actual_sha[:12]} != manifest {expected_sha[:12]})"
        )
    try:
        prev_tweets = json.loads(prev_snap_bytes.decode("utf-8"))
    except Exception as exc:
        sys.exit(f"Snapshot check failed: corrupt published snapshot JSON: {exc}")
    if not isinstance(prev_tweets, list):
        sys.exit("Snapshot check failed: published snapshot must be a JSON list")

    plans.verify(out_dir, manifest)
    return prev_tweets, expected_sha


def _load_verified_snapshot_rows(
    out_dir: Path, profile: dict[str, Any], report_date: str
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    path = out_dir / "manifest.json"
    if not path.exists():
        if (out_dir / "tweets_merged.json").exists():
            sys.exit("Existing snapshot has no manifest. Use a different --out-dir.")
        return None, []
    try:
        if not path.resolve().is_relative_to(out_dir.resolve()):
            raise ValueError("manifest outside output directory")
        pm = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(pm, dict) or pm.get("profile") != profile["name"] or pm.get("report_date") != report_date:
            raise ValueError("different profile or report date")
        rows, _ = _published_tweets(out_dir, pm)
        parse_bj_time(str(pm["cutoff_bj"]))
    except (KeyError, ValueError, OSError, TypeError) as exc:
        sys.exit(f"Cannot validate prior snapshot: {exc}. Use another --out-dir.")
    return pm, rows


def _load_verified_snapshot(
    out_dir: Path, profile: dict[str, Any], report_date: str
) -> tuple[dict[str, Any] | None, int]:
    pm, rows = _load_verified_snapshot_rows(out_dir, profile, report_date)
    return pm, len(rows)


def _prior_fetch(out_dir, profile, report_date, cutoff):
    try:
        pm, count = _load_verified_snapshot(out_dir, profile, report_date)
    except plans.BaselineError as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
    if pm is None:
        return None, 0
    previous = parse_bj_time(str(pm["cutoff_bj"]))
    if cutoff <= previous:
        sys.exit("Already published at this or a later cutoff. Use merge for existing queries "
                 "or a different --out-dir for a new collection. No X request sent.")
    return pm, count


def _credit_window(out_dir, profile, command):
    return xurl_credits.CreditWindow(out_dir, profile["name"], command,
                                     DEFAULT_SHARED_CACHE.parent, atomic_write_text)


def _fx_env_resolver():
    def _resolve() -> tuple[dict[str, str], str]:
        plan = resolve_proxy_plan(target_host="api.fxtwitter.com", target_port=443)
        return plan.curl_env, plan.curl_noproxy
    return _resolve


def _fx_enabled(args: argparse.Namespace) -> bool:
    return (not getattr(args, "no_fx", False)
            and getattr(args, "auth", None) not in ("oauth1", "oauth2")
            and not getattr(args, "username", None)
            and os.environ.get("XURL_NO_FX") != "1")


def _fx_hybrid_roster_warning(manifest: dict[str, Any] | None) -> str | None:
    if not isinstance(manifest, dict) or manifest.get("list_backend") != "fx-hybrid":
        return None
    fxh = manifest.get("fx_hybrid")
    rc = str(fxh.get("roster_completeness") or "unknown") if isinstance(fxh, dict) else "unknown"
    if rc != "complete_snapshot":
        return (
            f"fx-hybrid snapshot lacks verified complete_snapshot roster "
            f"(roster_completeness={rc}); list coverage may be incomplete"
        )
    return None


def _without_fx_cache(cache, fx):
    if fx.enabled:
        return cache
    return {aid: entry for aid, entry in cache.items() if entry.get("source") != "fxtwitter"}


def cmd_fetch(profile: dict[str, Any], args: argparse.Namespace) -> None:
    validate_auth_args(args.auth, args.username)
    mode = args.mode or profile.get("default_mode", "full")
    now_bj = _now_bj()
    cutoff = (
        parse_bj_time(args.cutoff)
        if args.cutoff
        else (now_bj - dt.timedelta(seconds=20))
    )
    report_date = cutoff.strftime("%Y-%m-%d")
    window_start = cutoff - dt.timedelta(hours=24)

    if args.prev_cutoff:
        prev_cutoff = parse_bj_time(args.prev_cutoff)
    else:
        prev_cutoff = detect_prev_cutoff(profile["reports_dir"], report_date)

    out_dir, cache_path = resolve_paths(profile, args, report_date)
    pages_dir = out_dir / "pages"

    list_id = profile["list_id"]
    list_prefix = profile["list_tag_prefix"]
    list_query = f"list:{list_id} {profile['list_filter']}".strip()
    list_backend = getattr(args, "list_backend", None) or "xurl"
    raw_max_fb_arg = getattr(args, "fx_max_fallback_handles", None)
    if raw_max_fb_arg is not None and (isinstance(raw_max_fb_arg, bool) or int(raw_max_fb_arg) < 0):
        sys.exit(f"Invalid --fx-max-fallback-handles: expected a non-negative integer, got {raw_max_fb_arg!r}")
    fx_roster_path: Path | None = None
    fx_roster_handles: list[str] = []
    fx_roster_sha256: str | None = None
    fx_roster_meta: dict[str, Any] = {"roster_completeness": "unknown", "is_complete": False}
    fx_partial_roster_override = False
    if list_backend == "fx-hybrid" and mode in ("full", "list-only", "bot-only"):
        if not _fx_enabled(args):
            sys.exit(
                "--list-backend fx-hybrid cannot run when FxTwitter is disabled "
                "(--no-fx, XURL_NO_FX=1, --auth oauth1/oauth2, or --username). "
                "Use --list-backend xurl or re-enable FxTwitter."
            )
        raw_roster = getattr(args, "roster_file", None) or profile.get("roster_file")
        if not raw_roster:
            sys.exit(
                f"--list-backend fx-hybrid requires a roster file (set roster_file in profile YAML or pass --roster-file)."
            )
        fx_roster_path = Path(raw_roster)
        if not fx_roster_path.is_absolute():
            fx_roster_path = (PROJECT_ROOT / fx_roster_path).resolve()
        try:
            fx_roster_handles, fx_roster_sha256, fx_roster_meta = xwire_config.load_roster_for_fx_hybrid(
                fx_roster_path,
                expected_profile=profile["name"],
                expected_list_id=str(list_id),
            )
        except xwire_config.ConfigError as exc:
            sys.exit(f"Failed to load roster for fx-hybrid: {exc}")
        if not fx_roster_handles:
            sys.exit(f"Roster file {fx_roster_path} contains 0 valid X handles.")
        if not fx_roster_meta.get("is_complete"):
            if not getattr(args, "allow_partial_roster", False):
                sys.exit(
                    f"Refusing --list-backend fx-hybrid with incomplete/unverified roster "
                    f"({fx_roster_path.name}: roster_completeness={fx_roster_meta.get('roster_completeness')}). "
                    f"Provide a complete_snapshot roster matching profile={profile['name']!r} "
                    f"and list_id={str(list_id)!r}, or pass --allow-partial-roster to run degraded partial capture."
                )
            fx_partial_roster_override = True

    # Anchor 7-day Recent Search limit strictly to actual request time (now_bj)
    recent_floor = (
        now_bj - dt.timedelta(days=RECENT_SEARCH_MAX_AGE_DAYS) + dt.timedelta(seconds=60)
    )
    window_fully_expired = cutoff <= recent_floor
    effective_window_start = window_start
    effective_gap_start = prev_cutoff
    unrecoverable_gap: dict[str, str] | None = None
    if window_fully_expired:
        unrecoverable_gap = {
            "start_bj": (
                prev_cutoff
                if (prev_cutoff and prev_cutoff < window_start)
                else window_start
            ).isoformat(),
            "end_bj": cutoff.isoformat(),
            "reason": "entire_window_exceeds_x_recent_search_7d_limit",
        }
        effective_window_start = cutoff
        effective_gap_start = cutoff
    elif window_start < recent_floor:
        effective_window_start = min(recent_floor, cutoff)
        unrecoverable_gap = {
            "start_bj": (
                prev_cutoff
                if (prev_cutoff and prev_cutoff < window_start)
                else window_start
            ).isoformat(),
            "end_bj": effective_window_start.isoformat(),
            "reason": "exceeds_x_recent_search_7d_limit",
        }
        effective_gap_start = effective_window_start
    elif prev_cutoff and prev_cutoff < window_start and prev_cutoff < recent_floor:
        effective_gap_start = min(recent_floor, window_start)
        unrecoverable_gap = {
            "start_bj": prev_cutoff.isoformat(),
            "end_bj": effective_gap_start.isoformat(),
            "reason": "exceeds_x_recent_search_7d_limit",
        }

    def _build_planned_tasks(
        budget_usd: float, list_budget_usd: float
    ) -> tuple[list[dict[str, Any]], bool]:
        tasks: list[dict[str, Any]] = []
        if window_fully_expired:
            return tasks, False
        # 1. Current 24h list window first (skipped when fx-hybrid handles it via free FxTwitter)
        list_max_results = int(profile.get("list_max_results", 100))
        if mode in ("full", "list-only", "bot-only") and list_backend != "fx-hybrid":
            tasks.append(
                {
                    "tag": f"{list_prefix}_main",
                    "query": list_query,
                    "start_time": to_x_utc(effective_window_start),
                    "end_time": to_x_utc(cutoff),
                    "max_results": list_max_results,
                    "max_pages": args.list_max_pages or profile["list_max_pages"],
                    "sort_order": None,
                    "budget_usd": list_budget_usd,
                }
            )

        # 2. Current 24h active search groups before historical gap backfill
        if mode in ("full", "search-only"):
            search_start = to_x_utc(effective_window_start)
            search_end = to_x_utc(cutoff)
            for g in profile["search_groups"]:
                q = g["query"]
                if (
                    profile["flex_group_id"]
                    and g["id"] == profile["flex_group_id"]
                    and args.group3_query
                ):
                    q = args.group3_query
                tasks.append(
                    {
                        "tag": g["id"],
                        "query": q,
                        "start_time": search_start,
                        "end_time": search_end,
                        "max_results": args.max_search_results or g["max_results"],
                        "max_pages": 1,
                        "sort_order": g.get("sort_order"),
                        "budget_usd": budget_usd,
                    }
                )

        for idx, extra_q in enumerate(args.extra_query or [], 1):
            tasks.append(
                {
                    "tag": f"extra_{idx:02d}",
                    "query": extra_q,
                    "start_time": to_x_utc(effective_window_start),
                    "end_time": to_x_utc(cutoff),
                    "max_results": 20,
                    "max_pages": 1,
                    "sort_order": None,
                    "budget_usd": budget_usd,
                }
            )

        # 3. Historical gap backfill last so current window queries are never starved;
        #    in list-only/bot-only modes, bot_gap shares list_budget_usd to preserve hotspot reserve.
        has_gap_local = bool(
            effective_gap_start and effective_gap_start < effective_window_start
        )
        if mode in ("full", "list-only", "bot-only") and has_gap_local and not args.skip_gap:
            gap_budget = list_budget_usd if mode in ("list-only", "bot-only") else budget_usd
            tasks.append(
                {
                    "tag": f"{list_prefix}_gap",
                    "query": list_query,
                    "start_time": to_x_utc(effective_gap_start),  # type: ignore[arg-type]
                    "end_time": to_x_utc(effective_window_start),
                    "max_results": list_max_results,
                    "max_pages": profile["gap_max_pages"],
                    "sort_order": None,
                    "budget_usd": gap_budget,
                }
            )
        return tasks, has_gap_local

    if args.dry_run:
        try:
            print("xurl        :", resolve_xurl_bin())
        except FatalEnvXurlError as exc:
            print("WARNING:", exc, file=sys.stderr)
        try:
            p_plan = resolve_proxy_plan(target_host="api.x.com", target_port=443)
            print(f"Proxy       : {p_plan.source} ({p_plan.redacted_url or 'direct'})")
        except ProxyConfigError as exc:
            print("WARNING: proxy config error:", sanitize_error_text(str(exc)), file=sys.stderr)
        budget_usd, budget_source = resolve_daily_budget(out_dir, profile, args.budget_usd)
        list_budget_usd, budget_notice = compute_list_budget(
            budget_usd, args.list_budget_usd, mode, profile
        )
        planned_tasks, _ = _build_planned_tasks(budget_usd, list_budget_usd)
        cache = load_author_cache(cache_path)
        print(f"Profile     : {profile['name']} ({profile['title']})")
        print(f"Report date : {report_date}")
        print(f"Cutoff (T)  : {cutoff.isoformat()}")
        print(f"Window [S,T): {window_start.isoformat()} -> {cutoff.isoformat()}")
        print(f"Prev (P)    : {prev_cutoff.isoformat() if prev_cutoff else 'None'}")
        if unrecoverable_gap:
            print(
                f"Gap clamped : {unrecoverable_gap['start_bj']} -> {unrecoverable_gap['end_bj']} "
                f"({unrecoverable_gap['reason']})"
            )
        print(
            f"Est. cap    : ${budget_usd:.2f} [{budget_source}] "
            f"(list cap=${list_budget_usd:.2f}) | Mode: {mode} | Cached authors: {len(cache)}"
        )
        if budget_notice:
            print(f"Budget note : {budget_notice}")
        if list_backend == "fx-hybrid" and mode in ("full", "list-only", "bot-only"):
            print(
                f"List backend: fx-hybrid (free FxTwitter timelines for {len(fx_roster_handles)} handles "
                f"from {fx_roster_path}; 0 paid X calls planned unless handles fail/truncate)"
            )
        print("\n[DRY RUN] Planned queries:")
        for t in planned_tasks:
            url = build_recent_search_path(
                t["query"],
                start_time=t["start_time"],
                end_time=t["end_time"],
                max_results=t["max_results"],
                sort_order=t["sort_order"],
            )
            print(
                f"  - {t['tag']} (max_pages={t['max_pages']}, est_cap=${t['budget_usd']:.2f}): "
                f"len={len(t['query'])} | {url[:130]}..."
            )
        return

    with dir_run_lock(out_dir), xurl_fx_runs.Run(
        out_dir, "fetch", args.app, _fx_enabled(args),
        env_resolver=_fx_env_resolver(), config_error_types=(ProxyConfigError,),
    ) as fx, _credit_window(out_dir, profile, "fetch") as window:
        fx.credit_run_id = getattr(window, "id", None)
        budget_usd, budget_source = resolve_daily_budget(out_dir, profile, args.budget_usd)
        list_budget_usd, budget_notice = compute_list_budget(
            budget_usd, args.list_budget_usd, mode, profile
        )
        prev_manifest_obj, prev_valid_count = _prior_fetch(out_dir, profile, report_date, cutoff)
        # Persist budget policy BEFORE any API call so even a failed fetch locks the day's cap
        save_budget_policy(out_dir, budget_usd, list_budget_usd)
        planned_tasks, has_gap = _build_planned_tasks(budget_usd, list_budget_usd)

        def planned(t):
            kind = "list" if t["tag"] == f"{list_prefix}_main" else (
                "gap" if t["tag"] == f"{list_prefix}_gap" else "sample")
            return plans.task(t, kind)

        plan = dict(version=2, mode=mode, backend=list_backend, target_start=to_x_utc(window_start),
                    effective_start=to_x_utc(effective_window_start), cutoff=to_x_utc(cutoff),
                    tasks=[planned(t) for t in planned_tasks], skip_gap=bool(args.skip_gap))
        roster = profile.get("roster_file")
        if roster and not fx_roster_path and mode != "search-only":
            try:
                plan["roster_sha256"] = hashlib.sha256(Path(roster).read_bytes()).hexdigest()
            except OSError:
                plan["roster_sha256"] = None
        if fx_roster_path:
            plan["tasks"].insert(0, dict(tag=f"{list_prefix}_main", query=f"fx-hybrid:{fx_roster_path.name}",
                                         kind="roster", start_time=plan["effective_start"], end_time=plan["cutoff"],
                                         roster_sha256=fx_roster_sha256))
        if args.skip_gap and has_gap and mode != "search-only":
            plan["tasks"].append(dict(tag=f"{list_prefix}_gap", kind="gap_reuse", query=list_query,
                                      start_time=to_x_utc(effective_gap_start), end_time=plan["effective_start"]))
        if len(plan["tasks"]) != len({t["tag"] for t in plan["tasks"]}):
            sys.exit("Duplicate task tag in fetch plan")
        ledger = CostLedger(out_dir / "cost_ledger.jsonl", window)
        managed_errors = []
        cache = _without_fx_cache(maybe_seed_local_authors(
            cache_path, enabled=not args.no_seed_local, profile=profile, managed_errors=managed_errors), fx)
        cache_updates: dict[str, dict[str, str]] = {}

        print(f"Profile     : {profile['name']} ({profile['title']})")
        print(f"Report date : {report_date}")
        print(f"Cutoff (T)  : {cutoff.isoformat()}")
        print(f"Window [S,T): {window_start.isoformat()} -> {cutoff.isoformat()}")
        print(f"Prev (P)    : {prev_cutoff.isoformat() if prev_cutoff else 'None'}")
        if unrecoverable_gap:
            print(
                f"Gap clamped : {unrecoverable_gap['start_bj']} -> {unrecoverable_gap['end_bj']} "
                f"({unrecoverable_gap['reason']})"
            )
        print(
            f"Est. cap    : ${budget_usd:.2f} [{budget_source}] "
            f"(list cap=${list_budget_usd:.2f}) | Mode: {mode} | Cached authors: {len(cache)}"
        )
        if budget_notice:
            print(f"Budget note : {budget_notice}")

        if window_fully_expired:
            diag = {
                "profile": profile["name"],
                "report_date": report_date,
                "run_status": "expired_7d_window",
                "coverage_detail": plans.assess(plan, [], {"unrecoverable_gap": unrecoverable_gap}),
                "cutoff_bj": cutoff.isoformat(),
                "coverage": {
                    "status": "expired_7d_window",
                    "omitted_sources": profile.get("omitted_sources", []),
                    "incomplete_groups": [],
                    "malformed_records": 0,
                    "unrecoverable_gap": unrecoverable_gap,
                    "unscanned_history": [],
                },
                "cost": ledger.summarize(),
            }
            print(plans.describe(diag), file=sys.stderr)
            atomic_write_text(
                out_dir / "last_failed_run.json",
                json.dumps(diag, ensure_ascii=False, indent=2),
            )
            print(
                "\n=== Fetch ABORTED (entire window older than 7-day X Recent Search limit) ===",
                file=sys.stderr,
            )
            sys.exit(1)

        group_results: list[dict[str, Any]] = []
        all_raw_tweets: list[dict[str, Any]] = []

        gap_tag = f"{list_prefix}_gap"
        published_gap_group: dict[str, Any] | None = None
        if isinstance(prev_manifest_obj, dict):
            pm_fg = (
                prev_manifest_obj.get("fetch_groups")
                if isinstance(prev_manifest_obj.get("fetch_groups"), list)
                else prev_manifest_obj.get("groups")
            )
            if isinstance(pm_fg, list):
                for entry in pm_fg:
                    if isinstance(entry, dict) and entry.get("tag") == gap_tag:
                        published_gap_group = entry
                        break
        prev_published_gap_complete = bool(
            isinstance(published_gap_group, dict)
            and published_gap_group.get("status") in ("complete", "empty")
            and not published_gap_group.get("has_more_token")
            and int(published_gap_group.get("malformed_count") or 0) == 0
        )

        # Track skipped or reused historical gap with published-manifest authority, strict path
        # confinement & page_sha256s verification (R3 P1-2, R4 P1)
        if args.skip_gap and mode in ("full", "list-only", "bot-only") and has_gap:
            meta_file = pages_dir / f"{gap_tag}_meta.json"
            saved_meta: dict[str, Any] | None = None
            meta_verified = False
            meta_error_reason: str | None = None
            gap_files: list[Path] = []
            pages_root = pages_dir.resolve()

            loaded_meta_candidate: Any = None
            has_meta_source = False
            if isinstance(published_gap_group, dict):
                loaded_meta_candidate = published_gap_group
                has_meta_source = True
            elif meta_file.exists():
                has_meta_source = True
                try:
                    loaded_meta_candidate = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    meta_error_reason = "reused_gap_corrupt_meta"

            if has_meta_source and meta_error_reason is None:
                try:
                    if not isinstance(loaded_meta_candidate, dict) or not isinstance(
                        loaded_meta_candidate.get("page_files"), list
                    ):
                        meta_error_reason = "reused_gap_invalid_meta"
                    else:
                        saved_meta = loaded_meta_candidate
                        safe_listed: list[Path] = []
                        if not loaded_meta_candidate["page_files"]:
                            if loaded_meta_candidate.get("status") != "empty":
                                meta_error_reason = "reused_gap_empty_page_files"
                        else:
                            for raw_name in loaded_meta_candidate["page_files"]:
                                if not isinstance(raw_name, str) or not raw_name:
                                    meta_error_reason = "reused_gap_invalid_page_path"
                                    break
                                cand = (pages_dir / raw_name).resolve()
                                if not cand.is_relative_to(pages_root):
                                    meta_error_reason = "reused_gap_page_path_escape"
                                    break
                                if not cand.exists() or not cand.is_file():
                                    meta_error_reason = "reused_gap_missing_page_file"
                                    break
                                safe_listed.append(cand)
                        if meta_error_reason is None:
                            gap_files = safe_listed
                            meta_verified = (
                                loaded_meta_candidate.get("query") == list_query
                                and parse_bj_time(loaded_meta_candidate["start_time"])
                                <= effective_gap_start  # type: ignore[operator]
                                and parse_bj_time(loaded_meta_candidate["end_time"])
                                >= effective_window_start
                                and not loaded_meta_candidate.get("has_more_token")
                                and loaded_meta_candidate.get("status") in ("complete", "empty")
                                and int(loaded_meta_candidate.get("malformed_count", 0)) == 0
                            )
                except Exception:
                    meta_error_reason = "reused_gap_corrupt_meta"
                    saved_meta = None
            elif not has_meta_source and pages_dir.exists():
                gap_files = [
                    p
                    for p in sorted(pages_dir.glob(f"{gap_tag}_p*.json"))
                    if p.resolve().is_relative_to(pages_root) and p.is_file()
                ]
                meta_verified = False

            if meta_error_reason is not None:
                group_results.append(
                    {
                        "tag": gap_tag,
                        "query": list_query,
                        "start_time": to_x_utc(effective_gap_start),  # type: ignore[arg-type]
                        "end_time": to_x_utc(effective_window_start),
                        "pages": 0,
                        "page_files": [],
                        "page_sha256s": {},
                        "raw_count": 0,
                        "out_of_window_dropped": 0,
                        "malformed_count": 1,
                        "status": "failed",
                        "stop_reason": meta_error_reason,
                        "has_more_token": False,
                        "partial_errors_count": 0,
                        "recorded_at_utc": None,
                        "tweets": [],
                    }
                )
                print(
                    f"  [{gap_tag}] rejected reused gap pages ({meta_error_reason}; marked failed)"
                )
            elif gap_files:
                gap_tweets: list[dict[str, Any]] = []
                dropped = 0
                malformed_gap = 0
                gap_partial_errors = 0
                last_has_token = False
                gap_page_sha256s: dict[str, str] = {}
                validation_failed = False
                # If saved_meta existed, strictly validate its pages & integrity BEFORE reading any tweets
                if isinstance(saved_meta, dict):
                    try:
                        load_and_validate_group_pages(
                            pages_dir, saved_meta, enforce_window=True
                        )
                    except ValueError:
                        meta_verified = False
                        malformed_gap += 1
                        validation_failed = True
                if not validation_failed:
                    for gf in gap_files:
                        try:
                            gf_bytes = gf.read_bytes()
                            gap_page_sha256s[gf.name] = hashlib.sha256(gf_bytes).hexdigest()
                            payload = json.loads(gf_bytes.decode("utf-8"))
                        except Exception:
                            malformed_gap += 1
                            meta_verified = False
                            continue
                        if not isinstance(payload, dict) or (
                            "data" not in payload and "meta" not in payload
                        ):
                            malformed_gap += 1
                            meta_verified = False
                            continue
                        gap_partial_errors += count_payload_errors(payload.get("errors"))
                        g_meta = payload.get("meta")
                        last_has_token = bool(
                            isinstance(g_meta, dict) and g_meta.get("next_token")
                        )
                        data_items, struct_mal, _delta, _reasons = inspect_search_payload(payload)
                        if struct_mal > 0:
                            malformed_gap += struct_mal
                            meta_verified = False
                        for tw in data_items:
                            ok, _r = validate_raw_tweet(tw)
                            if not ok:
                                malformed_gap += 1
                                continue
                            if in_half_open_window(
                                tw.get("created_at"),
                                effective_gap_start,  # type: ignore[arg-type]
                                effective_window_start,
                            ):
                                gap_tweets.append(tw)
                            else:
                                dropped += 1
                if validation_failed:
                    g_status = "failed"
                    g_stop = "reused_gap_validation_failed"
                elif last_has_token:
                    g_status = "partial"
                    g_stop = "reused_existing_pages_incomplete"
                elif malformed_gap > 0 or gap_partial_errors > 0:
                    g_status = "partial"
                    g_stop = "reused_existing_pages_malformed"
                elif not meta_verified:
                    g_status = "partial"
                    g_stop = "reused_unverified_window"
                else:
                    g_status = "empty" if not gap_tweets else "complete"
                    g_stop = "reused_existing_pages"
                group_results.append(
                    {
                        "tag": gap_tag,
                        "query": list_query,
                        "start_time": to_x_utc(effective_gap_start),  # type: ignore[arg-type]
                        "end_time": to_x_utc(effective_window_start),
                        "pages": 0 if validation_failed else len(gap_files),
                        "page_files": [] if validation_failed else [gf.name for gf in gap_files],
                        "page_sha256s": {} if validation_failed else gap_page_sha256s,
                        "raw_count": len(gap_tweets),
                        "out_of_window_dropped": dropped,
                        "malformed_count": malformed_gap,
                        "status": g_status,
                        "stop_reason": g_stop,
                        "has_more_token": last_has_token,
                        "partial_errors_count": gap_partial_errors,
                        "recorded_at_utc": (
                            saved_meta.get("recorded_at_utc")
                            if isinstance(saved_meta, dict)
                            else None
                        ),
                        "tweets": gap_tweets,
                    }
                )
                all_raw_tweets.extend(gap_tweets)
                print(
                    f"  [{gap_tag}] reused {len(gap_files)} existing page(s), "
                    f"in_window={len(gap_tweets)} dropped={dropped} malformed={malformed_gap} "
                    f"verified={meta_verified} has_more={last_has_token}"
                )
            else:
                group_results.append(
                    {
                        "tag": gap_tag,
                        "query": list_query,
                        "start_time": to_x_utc(effective_gap_start),  # type: ignore[arg-type]
                        "end_time": to_x_utc(effective_window_start),
                        "pages": 0,
                        "page_files": [],
                        "page_sha256s": {},
                        "raw_count": 0,
                        "out_of_window_dropped": 0,
                        "malformed_count": 0,
                        "status": "skipped_gap",
                        "stop_reason": "skip_gap_no_saved_pages",
                        "has_more_token": False,
                        "partial_errors_count": 0,
                        "recorded_at_utc": None,
                        "tweets": [],
                    }
                )
                print(
                    f"  [{gap_tag}] skipped (no saved gap pages found; marked incomplete)"
                )

        fx_hybrid_summary: dict[str, Any] | None = None
        fx_group_res: dict[str, Any] | None = None
        fx_paid_blocked = False
        fx_refuse_first = False
        fx_fallback_cap_aborted = False
        fx_block_reason = ""
        if (
            list_backend == "fx-hybrid"
            and mode in ("full", "list-only", "bot-only")
            and not window_fully_expired
        ):
            try:
                fx_env, fx_noproxy = _fx_env_resolver()()
            except ProxyConfigError as exc:
                err_msg = sanitize_error_text(str(exc))
                diag = {
                    "profile": profile["name"],
                    "report_date": report_date,
                    "run_status": "preflight_blocked",
                    "coverage_detail": plans.assess(plan, [], {}),
                    "cutoff_bj": cutoff.isoformat(),
                    "error": f"fx_hybrid_proxy_config_error:{err_msg}",
                    "groups": [],
                    "cost": ledger.summarize(),
                }
                print(plans.describe(diag), file=sys.stderr)
                atomic_write_text(
                    out_dir / "last_failed_run.json",
                    json.dumps(diag, ensure_ascii=False, indent=2),
                )
                print(
                    f"\n=== Fetch ABORTED (preflight_blocked: proxy config error: {err_msg}) ===",
                    file=sys.stderr,
                )
                sys.exit(1)
            excl_replies = "-is:reply" in profile.get("list_filter", "")
            excl_retweets = "-is:retweet" in profile.get("list_filter", "")
            fx_res = xurl_fx.fetch_handle_timelines(
                fx_roster_handles,
                start_dt=effective_window_start,
                end_dt=cutoff,
                max_workers=5,
                total_timeout=90.0,
                try_with_replies=False,
                exclude_replies=excl_replies,
                exclude_retweets=excl_retweets,
                env=fx_env,
                noproxy=fx_noproxy,
            )
            if fx_res.get("authors") and _fx_enabled(args):
                for aid, entry in fx_res["authors"].items():
                    if not is_valid_numeric_id(aid) or not isinstance(entry, dict):
                        continue
                    prev = cache.get(aid)
                    if prev is None:
                        cand_copy = dict(entry)
                        cache[aid] = cand_copy
                        cache_updates[aid] = cand_copy
                    else:
                        action, _ = _decide_author_merge(prev, entry)
                        if action in ("upgrade", "update"):
                            merged_e = dict(entry)
                            if not merged_e.get("name") and prev.get("name"):
                                merged_e["name"] = str(prev["name"])
                            cache[aid] = merged_e
                            cache_updates[aid] = merged_e

            fx_tweets = list(fx_res.get("tweets", []))
            fx_succeeded = list(fx_res.get("succeeded_handles", []))
            fx_contract_errors = list(fx_res.get("contract_error_handles", []))
            fx_failed = list(fx_res.get("failed_handles", []))
            fx_truncated = list(fx_res.get("truncated_handles", []))

            # Fail-Closed: contract_error_handles (HTTP 200 with malformed/unparseable schema
            # or HTTP 400/401/403/405/422 or all-404/410) MUST NOT be routed to paid X API fallback.
            fallback_handles = list(
                dict.fromkeys(fx_failed + fx_truncated)
            )
            if raw_max_fb_arg is not None:
                max_fallback_handles = int(raw_max_fb_arg)
            else:
                max_fallback_handles = min(50, max(10, len(fx_roster_handles) // 4))

            fallback_batches = 0
            skipped_fallback_handles: list[str] = []
            if len(fallback_handles) > max_fallback_handles:
                fx_fallback_cap_aborted = True
                skipped_fallback_handles = list(fallback_handles)
                fx_block_reason = (
                    f"fx_hybrid_fallback_cap_exceeded({len(fallback_handles)}>{max_fallback_handles})"
                )
            elif fx_contract_errors:
                skipped_fallback_handles = list(fallback_handles)
                fx_block_reason = f"fx_hybrid_contract_error({len(fx_contract_errors)}_handles)"
            elif fallback_handles:
                batch_size = 10
                list_filter_str = profile.get("list_filter", "-is:reply -is:retweet").strip()
                fb_tasks: list[dict[str, Any]] = []
                for b_idx in range(0, len(fallback_handles), batch_size):
                    chunk = fallback_handles[b_idx : b_idx + batch_size]
                    from_expr = " OR ".join(f"from:{h}" for h in chunk)
                    fb_query = f"({from_expr}) {list_filter_str}".strip()
                    fallback_batches += 1
                    fb_tasks.append(
                        {
                            "tag": f"{list_prefix}_fx_fallback_{fallback_batches:02d}",
                            "query": fb_query,
                            "start_time": to_x_utc(effective_window_start),
                            "end_time": to_x_utc(cutoff),
                            "max_results": 100,
                            "max_pages": 2,
                            "sort_order": None,
                            "budget_usd": list_budget_usd,
                        }
                    )
                plan["tasks"][1:1] = [plans.task(t, "fallback") for t in fb_tasks]
                if len(plan["tasks"]) != len({t["tag"] for t in plan["tasks"]}):
                    sys.exit("Duplicate fallback task tag")
                planned_tasks = fb_tasks + planned_tasks

            # A pure free, explicitly author-disabled first run can still be merged.
            # Suppressing a planned paid stage must never produce a reusable baseline.
            fx_paid_blocked = bool(fx_contract_errors) or fx_fallback_cap_aborted
            fx_refuse_first = fx_paid_blocked and bool(
                fx_fallback_cap_aborted or planned_tasks or fallback_handles
                or args.resolve_authors != "none" or not fx_tweets
            )
            fx_page_files: list[str] = []
            fx_page_sha256s: dict[str, str] = {}
            roster_comp_str = str(fx_roster_meta.get("roster_completeness") or "unknown")
            if fx_succeeded:
                pages_dir.mkdir(parents=True, exist_ok=True)
                fx_nonce = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                fx_page_name = f"{list_prefix}_main_{fx_nonce}_fxhybrid.json"
                fx_page_path = pages_dir / fx_page_name
                fx_payload = {
                    "data": fx_tweets,
                    "meta": {
                        "result_count": len(fx_tweets),
                        "backend": "fx-hybrid",
                        "roster_count": len(fx_roster_handles),
                        "roster_sha256": fx_roster_sha256,
                        "roster_completeness": roster_comp_str,
                        "partial_roster_override": fx_partial_roster_override,
                        "succeeded_handles": len(fx_succeeded),
                        "failed_handles": len(fx_failed),
                        "contract_error_handles": len(fx_contract_errors),
                        "truncated_handles": len(fx_truncated),
                        "fallback_cap_exceeded": fx_fallback_cap_aborted,
                        "rate_limited": bool(fx_res["rate_limited"]),
                    },
                }
                fx_text = json.dumps(fx_payload, ensure_ascii=False, indent=2)
                atomic_write_text(fx_page_path, fx_text)
                fx_sha = hashlib.sha256(fx_text.encode("utf-8")).hexdigest()
                fx_page_files = [fx_page_name]
                fx_page_sha256s = {fx_page_name: fx_sha}
                fx_pages = 1
                if fx_fallback_cap_aborted:
                    fx_status = "partial"
                    fx_stop = fx_block_reason
                elif fx_contract_errors:
                    fx_status = "partial"
                    fx_stop = f"fx_hybrid_contract_error({len(fx_contract_errors)}_handles)"
                elif fx_partial_roster_override:
                    fx_status = "partial"
                    fx_stop = f"fx_hybrid_partial_roster({roster_comp_str})"
                else:
                    fx_status = "empty" if not fx_tweets else "complete"
                    fx_stop = (
                        f"fx_hybrid_fallback({len(fallback_handles)}_handles)"
                        if fallback_handles
                        else "fx_hybrid_complete"
                    )
            else:
                fx_pages = 0
                fx_status = "failed"
                if fx_fallback_cap_aborted:
                    fx_stop = fx_block_reason
                elif fx_contract_errors:
                    fx_stop = f"fx_hybrid_contract_error({len(fx_contract_errors)}_handles)"
                elif fallback_handles:
                    fx_stop = f"fx_hybrid_all_failed_fallback({len(fallback_handles)}_handles)"
                else:
                    fx_stop = "fx_hybrid_all_failed"

            fx_group_res = {
                "tag": f"{list_prefix}_main",
                "query": f"fx-hybrid:{fx_roster_path.name if fx_roster_path else 'roster'}",
                "start_time": to_x_utc(effective_window_start),
                "end_time": to_x_utc(cutoff),
                "pages": fx_pages,
                "page_files": fx_page_files,
                "page_sha256s": fx_page_sha256s,
                "raw_count": len(fx_tweets),
                "out_of_window_dropped": 0,
                "malformed_count": 0,
                "contract_error_handles_count": len(fx_contract_errors),
                "fallback_cap_exceeded": fx_fallback_cap_aborted,
                "partial_roster_override": fx_partial_roster_override,
                "roster_completeness": roster_comp_str,
                "status": fx_status,
                "stop_reason": fx_stop,
                "has_more_token": False,
                "partial_errors_count": 0,
                "recorded_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tweets": fx_tweets,
            }
            group_results.append(fx_group_res)
            all_raw_tweets.extend(fx_tweets)
            fx_hybrid_summary = {
                "roster_file": str(fx_roster_path.name) if fx_roster_path else None,
                "roster_sha256": fx_roster_sha256,
                "roster_count": len(fx_roster_handles),
                "roster_completeness": roster_comp_str,
                "partial_roster_override": fx_partial_roster_override,
                "succeeded_handles_count": len(fx_res["succeeded_handles"]),
                "failed_handles": fx_failed,
                "contract_error_handles": fx_contract_errors,
                "truncated_handles": fx_truncated,
                "rate_limited": bool(fx_res["rate_limited"]),
                "max_fallback_handles": max_fallback_handles,
                "fallback_cap_exceeded": fx_fallback_cap_aborted,
                "paid_blocked": fx_paid_blocked,
                "paid_block_reason": fx_block_reason or None,
                "suppressed_author_mode": args.resolve_authors if fx_paid_blocked else None,
                "skipped_fallback_handles": skipped_fallback_handles,
                "fallback_batches": fallback_batches,
                "free_tweets_count": len(fx_tweets),
            }
            print(
                f"  [{list_prefix}_main] backend=fx-hybrid handles={len(fx_roster_handles)} "
                f"ok={len(fx_res['succeeded_handles'])} failed={len(fx_failed)} "
                f"contract_err={len(fx_contract_errors)} truncated={len(fx_truncated)} "
                f"free_tweets={len(fx_tweets)} fallback_batches={fallback_batches} "
                f"fallback_cap_exceeded={fx_fallback_cap_aborted} "
                f"rate_limited={fx_res['rate_limited']}"
            )

        if fx_paid_blocked:
            plan["suppressed_fallback_handles"] = skipped_fallback_handles
            plan["suppressed_author_mode"] = args.resolve_authors
        planned_results: list[dict[str, Any]] = []
        fatal_env_error: str | None = None
        uncertain_abort_error: str | None = None
        if fx_paid_blocked:
            skip_status = "skipped_fx_fallback_cap" if fx_fallback_cap_aborted else "skipped_fx_contract"
            print(
                f"[ABORT] {fx_block_reason}; skipping all {len(planned_tasks)} remaining "
                f"paid task(s) and paid author lookups (0 reservations, 0 paid X requests)",
                file=sys.stderr,
            )
            for rem_t in planned_tasks:
                skipped_res = {
                    "tag": rem_t["tag"],
                    "query": rem_t["query"],
                    "start_time": rem_t["start_time"],
                    "end_time": rem_t["end_time"],
                    "pages": 0,
                    "page_files": [],
                    "page_sha256s": {},
                    "raw_count": 0,
                    "out_of_window_dropped": 0,
                    "malformed_count": 0,
                    "status": skip_status,
                    "stop_reason": f"{skip_status}:{fx_block_reason}",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                    "recorded_at_utc": None,
                    "fatal_env": False,
                    "uncertain_outcome": False,
                    "tweets": [],
                }
                group_results.append(skipped_res)
                planned_results.append(skipped_res)
        else:
            for idx, t in enumerate(planned_tasks):
                res = paginate_recent_search(
                    tag=t["tag"],
                    query=t["query"],
                    start_time=t["start_time"],
                    end_time=t["end_time"],
                    max_results=t["max_results"],
                    max_pages=t["max_pages"],
                    sort_order=t["sort_order"],
                    pages_dir=pages_dir,
                    ledger=ledger,
                    budget_usd=t["budget_usd"],
                    app=args.app,
                    auth=args.auth,
                    username=args.username,
                    write_legacy_meta=False,  # only persist pages/{tag}_meta.json after commit passes protection (R4 P1)
                )
                group_results.append(res)
                planned_results.append(res)
                all_raw_tweets.extend(res["tweets"])
                cur_cost = ledger.summarize()["est_cost_dedup_usd"]
                print(
                    f"  [{t['tag']}] status={res['status']} pages={res['pages']} raw={res['raw_count']} "
                    f"malformed={res['malformed_count']} stop={res['stop_reason']} cum_est=${cur_cost:.3f}"
                )
                if res.get("fatal_env") or res.get("uncertain_outcome"):
                    is_fatal = bool(res.get("fatal_env"))
                    abort_reason = str(
                        res.get("stop_reason") or ("fatal_env_error" if is_fatal else "uncertain_outcome")
                    )
                    if is_fatal:
                        fatal_env_error = abort_reason
                        skip_status = "skipped_fatal_env"
                        abort_label = "Fatal auth/TLS/preflight environment error"
                    else:
                        uncertain_abort_error = abort_reason
                        skip_status = "skipped_uncertain_outcome"
                        abort_label = "Uncertain X API outcome"
                    rem_tasks = planned_tasks[idx + 1 :]
                    print(
                        f"[ABORT] {abort_label} in [{t['tag']}]; "
                        f"skipping {len(rem_tasks)} remaining task(s) and paid author lookups",
                        file=sys.stderr,
                    )
                    for rem_t in rem_tasks:
                        skipped_res = {
                            "tag": rem_t["tag"],
                            "query": rem_t["query"],
                            "start_time": rem_t["start_time"],
                            "end_time": rem_t["end_time"],
                            "pages": 0,
                            "page_files": [],
                            "page_sha256s": {},
                            "raw_count": 0,
                            "out_of_window_dropped": 0,
                            "malformed_count": 0,
                            "status": skip_status,
                            "stop_reason": f"{skip_status}:{abort_reason[:200]}",
                            "has_more_token": False,
                            "partial_errors_count": 0,
                            "recorded_at_utc": None,
                            "fatal_env": False,
                            "uncertain_outcome": False,
                            "tweets": [],
                        }
                        group_results.append(skipped_res)
                        planned_results.append(skipped_res)
                    break

        fresh_results = ([fx_group_res] if fx_group_res is not None else []) + planned_results
        succeeded_fresh = [r for r in fresh_results if r["pages"] > 0]
        failed_fresh = [r for r in fresh_results if r["status"] == "failed"]
        has_abort_signal = fx_refuse_first or any(
            bool(r.get("uncertain_outcome"))
            or bool(r.get("fallback_cap_exceeded"))
            or r.get("status") == "skipped_fx_fallback_cap"
            or str(r.get("stop_reason", "")).startswith("preflight_blocked:")
            or str(r.get("stop_reason", "")).startswith("fx_hybrid_fallback_cap_exceeded")
            for r in fresh_results
        )
        degraded_fresh = [
            r
            for r in fresh_results
            if r["status"]
            in (
                "failed",
                "skipped_budget",
                "skipped_fatal_env",
                "skipped_uncertain_outcome",
                "skipped_fx_contract",
                "skipped_fx_fallback_cap",
            )
            or str(r.get("stop_reason", "")).startswith("error:")
            or str(r.get("stop_reason", "")).startswith("budget_cap_reached")
            or str(r.get("stop_reason", "")).startswith("skipped_fatal_env:")
            or str(r.get("stop_reason", "")).startswith("skipped_uncertain_outcome:")
            or str(r.get("stop_reason", "")).startswith("skipped_fx_fallback_cap:")
            or str(r.get("stop_reason", "")).startswith("preflight_blocked:")
            or str(r.get("stop_reason", "")).startswith("fx_hybrid_contract_error")
            or str(r.get("stop_reason", "")).startswith("fx_hybrid_fallback_cap_exceeded")
            or str(r.get("stop_reason", "")).startswith("fx_hybrid_partial_roster")
            or bool(r.get("fatal_env"))
            or bool(r.get("uncertain_outcome"))
            or bool(r.get("fallback_cap_exceeded"))
            or bool(r.get("partial_roster_override"))
            or int(r.get("partial_errors_count", 0)) > 0
            or int(r.get("malformed_count", 0)) > 0
            or int(r.get("contract_error_handles_count", 0)) > 0
        ]
        degraded_reused = [
            g
            for g in group_results
            if g not in fresh_results
            and (
                g.get("status") in ("failed", "skipped_gap")
                or int(g.get("malformed_count", 0)) > 0
                or int(g.get("partial_errors_count", 0)) > 0
                or (
                    prev_published_gap_complete
                    and g.get("tag") == gap_tag
                    and (
                        g.get("status") not in ("complete", "empty")
                        or bool(g.get("has_more_token"))
                    )
                )
            )
        ]
        degraded_any = bool(degraded_fresh or degraded_reused)

        # Abort without overwriting prior valid artifacts if zero fresh queries executed
        if fresh_results and not succeeded_fresh:
            fail_kind = "failed" if failed_fresh else "skipped_budget"
            cost_summary = ledger.summarize()
            diag = {
                "profile": profile["name"],
                "report_date": report_date,
                "run_status": fail_kind,
                "coverage_detail": plans.assess(plan, group_results, {"unrecoverable_gap": unrecoverable_gap}),
                "fx_hybrid": fx_hybrid_summary,
                "cutoff_bj": cutoff.isoformat(),
                "groups": [
                    {k: v for k, v in g.items() if k not in ("tweets", "fatal_env", "uncertain_outcome")}
                    for g in group_results
                ],
                "cost": cost_summary,
            }
            print(plans.describe(diag), file=sys.stderr)
            atomic_write_text(
                out_dir / "last_failed_run.json",
                json.dumps(diag, ensure_ascii=False, indent=2),
            )
            print(
                f"\n=== Fetch ABORTED ({fail_kind}; zero planned queries executed; preserved prior artifacts) ===",
                file=sys.stderr,
            )
            sys.exit(1)

        # In list-only/bot-only modes, auto author resolution also respects list_budget_usd
        # so search_reserve_usd remains strictly available for follow-up hotspot queries.
        # If a fatal auth/TLS env error already triggered, force mode='none' (0 paid user API calls).
        author_budget_usd = (
            list_budget_usd if mode in ("list-only", "bot-only") else budget_usd
        )
        list_tags = {f"{list_prefix}_main", f"{list_prefix}_gap"}
        list_author_ids = {
            str(tw.get("author_id", ""))
            for g in group_results
            if g.get("tag") in list_tags
            for tw in g.get("tweets", [])
            if is_valid_numeric_id(tw.get("author_id"))
        }
        raw_search_min_eng = getattr(args, "search_author_min_engagement", None)
        search_min_eng = (
            max(0, int(raw_search_min_eng)) if raw_search_min_eng is not None else None
        )
        if managed_errors:
            print("[WARN] Paid author resolution disabled due to managed pack errors", file=sys.stderr)
        author_res = resolve_missing_authors(
            tweets=all_raw_tweets,
            cache=cache,
            cache_updates=cache_updates,
            ledger=ledger,
            budget_usd=author_budget_usd,
            mode="none" if (fatal_env_error or uncertain_abort_error or fx_paid_blocked or managed_errors) else args.resolve_authors,
            app=args.app,
            auth=args.auth,
            username=args.username,
            min_engagement=max(0, int(args.author_min_engagement)),
            list_author_ids=list_author_ids,
            search_min_engagement=search_min_eng,
            fx=fx,
        )
        cache = _without_fx_cache(merge_and_save_author_cache(cache_path, cache_updates), fx)
        merged = merge_and_dedup_tweets(
            group_results,
            cache,
            window_start_dt=effective_window_start,
            cutoff_dt=cutoff,
            prev_cutoff_dt=prev_cutoff,
        )

        incomplete_groups = list(
            dict.fromkeys(
                g["tag"]
                for g in group_results
                if g["status"]
                in (
                    "failed",
                    "partial",
                    "skipped_budget",
                    "skipped_gap",
                    "skipped_fatal_env",
                    "skipped_uncertain_outcome",
                    "skipped_fx_contract",
                    "skipped_fx_fallback_cap",
                )
                or g.get("has_more_token")
                or bool(g.get("fallback_cap_exceeded"))
                or bool(g.get("partial_roster_override"))
                or int(g.get("malformed_count", 0)) > 0
                or int(g.get("contract_error_handles_count", 0)) > 0
            )
        )
        malformed_records = sum(int(g.get("malformed_count", 0)) for g in group_results)
        unscanned_history: list[dict[str, str]] = []
        if has_gap and mode in ("full", "search-only"):
            unscanned_history.append(
                {
                    "scope": "active_search_groups",
                    "start_bj": effective_gap_start.isoformat(),  # type: ignore[union-attr]
                    "end_bj": effective_window_start.isoformat(),
                    "reason": "search_groups_scan_current_24h_window_only",
                }
            )

        if not group_results:
            run_status = "empty"
        elif incomplete_groups or unrecoverable_gap or unscanned_history or malformed_records > 0:
            run_status = "partial"
        elif len(merged) == 0:
            run_status = "empty"
        else:
            run_status = "complete"

        run_id = (
            "v2_" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            + f"_{os.getpid()}"
        )
        merged_json = json.dumps(merged, ensure_ascii=False, indent=2)
        tweets_sha256 = hashlib.sha256(merged_json.encode("utf-8")).hexdigest()
        versioned_tweets_rel = f"runs/{run_id}_tweets.json"
        versioned_manifest_rel = f"runs/{run_id}_manifest.json"
        stripped_groups = [
            {k: v for k, v in g.items() if k not in ("tweets", "fatal_env", "uncertain_outcome")}
            for g in group_results
        ]

        omitted_sources = list(profile.get("omitted_sources", []))
        if mode in ("list-only", "bot-only") and profile.get("search_groups"):
            skip_note = f"active_search_groups_skipped(mode={mode},groups={len(profile['search_groups'])})"
            if skip_note not in omitted_sources:
                omitted_sources.append(skip_note)

        cost_summary = ledger.summarize()
        manifest = {
            "profile": profile["name"],
            "report_date": report_date,
            "run_id": run_id,
            "fetch_baseline_id": run_id,
            "run_status": run_status,
            "tweets_file": versioned_tweets_rel,
            "tweets_sha256": tweets_sha256,
            "cutoff_bj": cutoff.isoformat(),
            "window_start_bj": effective_window_start.isoformat(),
            "prev_cutoff_bj": prev_cutoff.isoformat() if prev_cutoff else None,
            "budget_usd": budget_usd,
            "list_budget_usd": list_budget_usd,
            "mode": mode,
            "list_backend": list_backend,
            "fx_hybrid": fx_hybrid_summary,
            "app": args.app or "default",
            "legacy_queries_checked": True,
            "adopted_legacy_queries": [],
            "adopted_query_run_ids": [],
            "coverage": {
                "status": run_status,
                "omitted_sources": omitted_sources,
                "incomplete_groups": incomplete_groups,
                "malformed_records": malformed_records,
                "unrecoverable_gap": unrecoverable_gap,
                "unscanned_history": unscanned_history,
            },
            "author_resolution": {**author_res, **_author_counts(ledger)},
            "merged_unique_tweets": len(merged),
            "fetch_groups": stripped_groups,
            "groups": list(stripped_groups),
            "cost": cost_summary,
        }

        plans.attach(manifest, plan)
        print(plans.describe(manifest))
        if manifest["coverage_detail"]["plan_status"] == "failed":
            manifest["run_status"] = manifest["coverage"]["status"] = "failed"
            atomic_write_text(out_dir / "last_failed_run.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            sys.exit(1)

        # AI relevancy samples legitimately stop after one page. Only the main
        # list (and any fx-hybrid main-list fallback batches) is required to be
        # exhaustive. Gap windows can expire naturally.
        main_tag = f"{list_prefix}_main"
        fx_fallback_prefix = f"{list_prefix}_fx_fallback_"

        def _is_exhausted_group(g: Any) -> bool:
            return (
                isinstance(g, dict)
                and g.get("status") in ("complete", "empty")
                and not bool(g.get("has_more_token"))
                and int(g.get("malformed_count") or 0) == 0
                and int(g.get("partial_errors_count") or 0) == 0
                and int(g.get("contract_error_handles_count") or 0) == 0
                and not bool(g.get("fallback_cap_exceeded"))
                and not bool(g.get("partial_roster_override"))
            )

        prior_groups = (prev_manifest_obj or {}).get("fetch_groups") or (prev_manifest_obj or {}).get("groups", [])
        prior_main_groups = [
            g for g in prior_groups
            if isinstance(g, dict) and g.get("tag") == main_tag
        ]
        prior_fb_groups = [
            g for g in prior_groups
            if isinstance(g, dict) and str(g.get("tag", "")).startswith(fx_fallback_prefix)
        ]
        prior_main_exhausted = bool(prior_main_groups) and all(
            _is_exhausted_group(g) for g in prior_main_groups + prior_fb_groups
        )
        fresh_main_groups = [
            g for g in fresh_results
            if isinstance(g, dict) and g.get("tag") == main_tag
        ]
        fresh_fb_groups = [
            g for g in fresh_results
            if isinstance(g, dict) and str(g.get("tag", "")).startswith(fx_fallback_prefix)
        ]
        fresh_main_exhausted = bool(fresh_main_groups) and all(
            _is_exhausted_group(g) for g in fresh_main_groups + fresh_fb_groups
        )
        had_list = any(
            isinstance(g, dict) and g.get("tag") == main_tag and g.get("raw_count", 0)
            for g in prior_groups
        )
        full_list = any(
            isinstance(g, dict)
            and g.get("tag") == main_tag
            and g.get("status") == "complete"
            and g.get("raw_count", 0)
            and _is_exhausted_group(g)
            for g in fresh_results
        ) and all(_is_exhausted_group(g) for g in fresh_fb_groups)
        has_prior_published = prev_manifest_obj is not None
        prior_had_nonempty = prev_valid_count > 0
        if (
            has_prior_published
            and (
                degraded_any
                or (prior_had_nonempty and not merged)
                or (had_list and not full_list)
                or (prior_main_exhausted and not fresh_main_exhausted)
            )
        ) or (not has_prior_published and has_abort_signal):
            reason_tag = "degraded_rerun" if has_prior_published else "aborted_partial_first_run"
            manifest["run_status"] = manifest["coverage"]["status"] = "partial"
            manifest["tweets_file"] = "tweets_merged.partial.json"
            atomic_write_text(out_dir / "tweets_merged.partial.json", merged_json)
            atomic_write_text(
                out_dir / "manifest.partial.json",
                json.dumps(manifest, ensure_ascii=False, indent=2),
            )
            print(
                f"\n=== Fetch PROTECTED ({reason_tag}; wrote *.partial.json and preserved prior artifacts) ===",
                file=sys.stderr,
            )
            sys.exit(1)

        # P2-1: Preserve prior legacy snapshot's manifest before replacing manifest.json
        preserve_prior_snapshot_manifest(out_dir)

        manifest_json = json.dumps(manifest, ensure_ascii=False, indent=2)
        # Write immutable versioned snapshot & its sibling manifest first, then swap manifest.json
        atomic_write_text(out_dir / versioned_tweets_rel, merged_json)
        atomic_write_text(out_dir / versioned_manifest_rel, manifest_json)
        atomic_write_text(out_dir / "manifest.json", manifest_json)
        atomic_write_text(out_dir / "tweets_merged.json", merged_json)
        # Persist legacy per-group pages/{tag}_meta.json only AFTER commit succeeds (never on degraded abort)
        for g in fresh_results:
            if g.get("page_files"):
                g_meta = {k: v for k, v in g.items() if k not in ("tweets", "fatal_env", "uncertain_outcome")}
                atomic_write_text(
                    pages_dir / f"{g['tag']}_meta.json",
                    json.dumps(g_meta, ensure_ascii=False, indent=2),
                )

        if not fatal_env_error and not uncertain_abort_error:
            fx.queue_articles(merged)
        print(f"\n=== Fetch Complete (status={run_status}) ===")
        print(f"Merged unique tweets : {len(merged)}")
        print(
            f"Authors              : free_harvested={author_res['free_harvested']} "
            f"api_resolved={author_res['api_resolved']} "
            f"fx_resolved={author_res['fx_resolved']} "
            f"skipped_low_eng={author_res['skipped_low_engagement']} "
            f"unresolved={author_res['unresolved']}"
        )
        print(
            f"Est. Cost (UTC dedup): ${cost_summary['est_cost_dedup_usd']:.4f} "
            f"(posts={cost_summary['dedup_posts_utc_day']} -> ${cost_summary['post_cost_dedup_usd']:.4f}, "
            f"users={cost_summary['dedup_users_utc_day']} -> ${cost_summary['user_cost_dedup_usd']:.4f})"
        )
        print(f"Output directory     : {out_dir}")


def warn_similar_handles(query, cache, profile):
    pattern = r"(?i)(?:\b(?:from|to):@?|(?<!\w)@)([a-z0-9_]{1,15})\b"
    known = {str(row["username"]).lower() for row in cache.values() if row.get("username")}
    for group in profile["search_groups"]:
        known.update(name.lower() for name in re.findall(pattern, group.get("query", "")))
    for name in sorted(set(re.findall(pattern, query))):
        if name.lower() not in known:
            matches = sorted(k for k in known if k.replace("_", "") == name.lower().replace("_", ""))
            if matches:
                print(f"WARNING: verify @{name}, similar known handle @{matches[0]}. Query unchanged.",
                      file=sys.stderr)


def _local_note_tweets(out_dir, manifest, profile, report_date, baseline, ids):
    if (not baseline or not manifest or manifest.get("profile") != profile["name"]
            or manifest.get("report_date") != report_date
            or not (out_dir / "manifest.json").resolve().is_relative_to(out_dir.resolve())
            or not (out_dir / "pages").resolve().is_relative_to(out_dir.resolve())):
        return {}
    try:
        published, _ = _published_tweets(out_dir, manifest)
        published_aids = {t["id"]: t.get("author_id") for t in published if isinstance(t, dict) and "id" in t}
        wanted = set(ids)
        result = {}
        groups = manifest.get("fetch_groups")
        if not isinstance(groups, list):
            return {}
        for group in groups:
            if not isinstance(group, dict) or group.get("kind") in ("query", "legacy_query"):
                continue
            files = group.get("page_files")
            hashes = group.get("page_sha256s")
            if (not isinstance(files, list) or not isinstance(hashes, dict)
                    or not all(isinstance(hashes.get(pf), str) and hashes[pf] for pf in files)):
                continue
            tweets, _, _ = load_and_validate_group_pages(out_dir / "pages", group)
            for tw in tweets:
                tid = tw["id"]
                note = tw.get("note_tweet")
                if (tid not in wanted or tw.get("provider") == "fxtwitter"
                        or not is_valid_numeric_id(tw.get("author_id"))
                        or tw.get("author_id") != published_aids.get(tid)
                        or not isinstance(note, dict) or not isinstance(note.get("text"), str)
                        or not note["text"].strip()):
                    continue
                if tid not in result or len(note["text"]) > len(result[tid]["note_tweet"]["text"]):
                    result[tid] = {**tw, "local_reuse": True,
                                   "local_reuse_observed_at_utc": group.get("recorded_at_utc")
                                   if isinstance(group.get("recorded_at_utc"), str) else None}
        return result
    except (SystemExit, OSError, ValueError, TypeError, KeyError):
        print("[WARN] Local note reuse skipped: snapshot/page validation failed", file=sys.stderr)
        return {}


def _thread_terms(query):
    match = re.fullmatch(
        r"(?:from:([A-Za-z0-9_]{1,15})\s+conversation_id:([0-9]+)|"
        r"conversation_id:([0-9]+)\s+from:([A-Za-z0-9_]{1,15}))(?:\s+-is:retweet)?",
        query.strip(), flags=re.IGNORECASE | re.ASCII,
    )
    if match:
        return (match[2] or match[3], match[1] or match[4])
    return None


def cmd_query(profile: dict[str, Any], args: argparse.Namespace) -> None:
    validate_query_tag(profile, args.tag)
    validate_auth_args(args.auth, args.username)
    if bool(args.tweet_ids) == bool(args.query):
        print(
            "Provide exactly one of --query or --tweet-ids",
            file=sys.stderr,
        )
        sys.exit(2)

    report_date = args.date or _now_bj().strftime("%Y-%m-%d")
    out_dir, cache_path = resolve_paths(profile, args, report_date)
    pages_dir = out_dir / "pages"
    queries_meta_dir = pages_dir / "queries"

    with dir_run_lock(out_dir), xurl_fx_runs.Run(
        out_dir, "query", args.app, _fx_enabled(args),
        env_resolver=_fx_env_resolver(), config_error_types=(ProxyConfigError,),
    ) as fx, _credit_window(out_dir, profile, "query") as window:
        fx.credit_run_id = getattr(window, "id", None)
        budget_usd, budget_source = resolve_daily_budget(out_dir, profile, args.budget_usd)
        ledger = CostLedger(out_dir / "cost_ledger.jsonl", window)
        cache = _without_fx_cache(maybe_seed_local_authors(cache_path, enabled=not args.no_seed_local, profile=profile), fx)
        cache_updates: dict[str, dict[str, str]] = {}

        # Read current manifest baseline, report_date, cutoff & explicit app if present
        initial_report_date = report_date
        fetch_baseline_id: str | None = None
        manifest_cutoff_dt: dt.datetime | None = None
        manifest_obj: dict[str, Any] | None = None
        manifest_path = out_dir / "manifest.json"
        if manifest_path.exists():
            try:
                m = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(m, dict):
                    manifest_obj = m
                    fetch_baseline_id = (
                        m.get("fetch_baseline_id")
                        or m.get("run_id")
                        or (str(m["tweets_sha256"])[:16] if m.get("tweets_sha256") else None)
                    )
                    if m.get("cutoff_bj"):
                        manifest_cutoff_dt = parse_bj_time(str(m["cutoff_bj"]))
            except Exception:
                manifest_obj = None

        if manifest_obj is not None and manifest_obj.get("profile") != profile["name"]:
            manifest_obj = None
        report_date = _expected_manifest_date_for_app(
            args, out_dir, initial_report_date, manifest_obj
        )
        # The same report context must govern both app inheritance and query adoption.
        if manifest_obj is None or manifest_obj.get("report_date") != report_date:
            fetch_baseline_id = None
            manifest_cutoff_dt = None

        effective_app = args.app
        if effective_app is None:
            inherited_app = _resolve_manifest_app(
                manifest_obj, profile["name"], report_date
            )
            if inherited_app:
                effective_app = inherited_app
                print(
                    f"[INFO] Inheriting --app {effective_app} from manifest.json",
                    file=sys.stderr,
                )

        fx.app = effective_app
        query_run_id = (
            f"q_{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}_{os.getpid()}"
        )

        if args.tweet_ids:
            ids = list(
                dict.fromkeys(x.strip() for x in args.tweet_ids.split(",") if x.strip())
            )
            if not ids or not all(is_valid_numeric_id(tid) for tid in ids):
                print("Invalid --tweet-ids: expected comma-separated numeric IDs", file=sys.stderr)
                sys.exit(2)
            reused = {}
            if fx.enabled:
                reused = _local_note_tweets(out_dir, manifest_obj, profile, report_date, fetch_baseline_id, ids)
            if reused:
                fx.record_local(list(reused))
            requested_fx = [tid for tid in ids if tid not in reused]
            fx_preflight_error: str | None = None
            fx_tweets: dict[str, Any] = {}
            if fx.enabled and requested_fx:
                try:
                    fx_tweets = fx.posts(requested_fx)
                except PreflightBlockedError as exc:
                    fx_preflight_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
            fallback_ids = [] if fx_preflight_error else [tid for tid in requested_fx if tid not in fx_tweets]
            spent = ledger.summarize()["effective_committed_usd"]
            remaining = budget_usd - spent
            projected = len(fallback_ids) * RATE_POST_READ
            preflight_error = fx_preflight_error
            if not preflight_error and projected > remaining + 1e-9 and fallback_ids:
                preflight_error = (
                    f"Estimated budget cap exceeded for --tweet-ids ({len(fallback_ids)} ids -> ${projected:.3f} "
                    f"> remaining ${max(0.0, remaining):.3f}, cap=${budget_usd:.2f} [{budget_source}])"
                )
                if not reused and not fx_tweets:
                    sys.exit(preflight_error)

            pages_dir.mkdir(parents=True, exist_ok=True)
            page_files: list[str] = []
            page_sha256s: dict[str, str] = {}
            valid_tweets: list[dict[str, Any]] = []
            partial_errors_count = 0
            malformed_count = 0
            last_page_has_next_token = False
            batch_error: str | None = None
            meta_written = False

            try:
                for provider, found in (("local_note", reused), ("fxtwitter", fx_tweets)):
                    if not found:
                        continue
                    tweets = [found[tid] for tid in ids if tid in found]
                    page = pages_dir / f"{args.tag}_{query_run_id}_{provider}.json"
                    page_text = json.dumps({"provider": provider, "data": tweets,
                                            "meta": {"result_count": len(tweets)}},
                                           ensure_ascii=False, indent=2)
                    try:
                        atomic_write_text(page, page_text)
                    except Exception as exc:
                        batch_error = f"page_write_failed({provider}): {sanitize_error_text(str(exc))}"
                        break
                    page_files.append(page.name)
                    page_sha256s[page.name] = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
                    valid_tweets.extend(tweets)
                if preflight_error and not batch_error:
                    batch_error = preflight_error
                for batch_idx, start_i in enumerate(range(0, len(fallback_ids), 100), 1):
                    if batch_error:
                        break
                    batch = fallback_ids[start_i : start_i + 100]
                    # Re-check effective_committed_usd before EVERY batch (P1-5)
                    batch_spent = ledger.summarize()["effective_committed_usd"]
                    batch_rem = budget_usd - batch_spent
                    batch_proj = len(batch) * RATE_POST_READ
                    if batch_proj > batch_rem + 1e-9:
                        batch_error = (
                            f"budget_cap_reached(batch={batch_idx},ids={len(batch)},"
                            f"proj={batch_proj:.3f},rem={max(0.0, batch_rem):.3f},"
                            f"spent={batch_spent:.4f},cap={budget_usd:.2f})"
                        )
                        break

                    path = build_tweets_lookup_path(batch)
                    try:
                        res_id = ledger.reserve(
                            tag=args.tag,
                            endpoint="/2/tweets",
                            query=f"ids={','.join(batch)}",
                            reserved_usd=batch_proj,
                            app=effective_app,
                        )
                    except SharedBudgetCapError as exc:
                        batch_error = f"budget_cap_reached(shared:{exc})"
                        break
                    except PreflightBlockedError as exc:
                        batch_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
                        break
                    try:
                        call_env = ledger.window.env if ledger.window is not None else None
                        payload = _call_xurl(
                            path, app=effective_app, auth=args.auth, username=args.username, env=call_env
                        )
                    except RuntimeError as exc:
                        clean_err = sanitize_error_text(str(exc))
                        is_uncertain = isinstance(exc, UncertainXurlOutcomeError)
                        err_meta = (
                            {"uncertain_outcome": True, "unsettled_res_id": res_id}
                            if is_uncertain
                            else {}
                        )
                        ledger.record(
                            tag=args.tag,
                            endpoint="/2/tweets",
                            query=f"ids={','.join(batch)}",
                            post_ids=[],
                            user_ids=[],
                            meta=err_meta,
                            error=clean_err,
                            app=effective_app,
                            res_id=None if is_uncertain else res_id,
                        )
                        batch_error = clean_err
                        break

                    payload = sanitize_response_errors(payload)
                    raw_data = payload.get("data")
                    raw_meta = payload.get("meta")
                    invalid_meta_anomaly = raw_meta is not None and not isinstance(raw_meta, dict)
                    billable_ids, unidentifiable_count = extract_billable_post_ids(raw_data)
                    missing_data_anomaly = raw_data is None and not payload.get("errors")
                    has_budget_risk = (
                        unidentifiable_count > 0 or missing_data_anomaly or invalid_meta_anomaly
                    )
                    rec_meta: dict[str, Any] = {}
                    if has_budget_risk:
                        anoms: list[str] = []
                        if unidentifiable_count > 0:
                            rec_meta["unidentifiable_posts"] = unidentifiable_count
                        if missing_data_anomaly:
                            anoms.append("missing_tweets_data_without_errors")
                        if invalid_meta_anomaly:
                            anoms.append("meta_not_dict")
                        if anoms:
                            rec_meta["structural_anomalies"] = anoms
                        rec_meta["unsettled_res_id"] = res_id
                        rec_meta["risk_accounting"] = (
                            "conservative_unsettled_reservation_plus_identified_ids"
                        )
                    ledger.record(
                        tag=args.tag,
                        endpoint="/2/tweets",
                        query=f"ids={','.join(batch)}",
                        post_ids=billable_ids,
                        user_ids=[],
                        meta=rec_meta,
                        app=effective_app,
                        res_id=res_id if not has_budget_risk else None,
                    )

                    batch_valid: list[dict[str, Any]] = []
                    batch_malformed = 1 if invalid_meta_anomaly else 0
                    if missing_data_anomaly or (
                        raw_data is not None and not isinstance(raw_data, list)
                    ):
                        batch_malformed += 1
                    else:
                        for tw in raw_data or []:
                            ok, _r = validate_raw_tweet(tw)
                            if ok and tw["id"] not in batch:
                                batch_error = f"unexpected_post_id(batch={batch_idx})"
                                break
                            if ok:
                                batch_valid.append(tw)
                            else:
                                batch_malformed += 1

                    if batch_error:
                        break  # Already billed, but do not publish a response for a different ID.
                    out_file = pages_dir / f"{args.tag}_{query_run_id}_p{batch_idx:02d}.json"
                    page_text = json.dumps(payload, ensure_ascii=False, indent=2)
                    try:
                        atomic_write_text(out_file, page_text)
                    except Exception as exc:
                        batch_error = (
                            f"page_write_failed(batch={batch_idx}): "
                            f"{sanitize_error_text(str(exc))}"
                        )
                        break

                    page_sha = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
                    page_files.append(out_file.name)
                    page_sha256s[out_file.name] = page_sha
                    valid_tweets.extend(batch_valid)
                    partial_errors_count += count_payload_errors(payload.get("errors"))
                    malformed_count += batch_malformed
                    last_page_has_next_token = bool(
                        isinstance(raw_meta, dict) and raw_meta.get("next_token")
                    )
            finally:
                returned_valid_ids = {str(tw["id"]) for tw in valid_tweets}
                missing_ids = [tid for tid in ids if tid not in returned_valid_ids]
                if not page_files and batch_error is not None:
                    q_status = "failed"
                    q_stop = (
                        batch_error
                        if batch_error.startswith("budget_cap_reached")
                        else f"error:{batch_error}"
                    )
                elif (
                    batch_error is not None
                    or missing_ids
                    or partial_errors_count > 0
                    or malformed_count > 0
                ):
                    q_status = "partial"
                    err_part = f",batch_error={batch_error}" if batch_error else ""
                    q_stop = (
                        f"partial_tweet_ids(returned={len(returned_valid_ids)}/{len(ids)},"
                        f"errors={partial_errors_count},malformed={malformed_count}{err_part})"
                    )
                elif len(valid_tweets) == 0:
                    q_status = "empty"
                    q_stop = "exhausted"
                else:
                    q_status = "complete"
                    q_stop = "exhausted"

                meta_doc = {
                    "kind": "query",
                    "query_mode": "tweet_ids",
                    "query_run_id": query_run_id,
                    "fetch_baseline_id": fetch_baseline_id,
                    "report_date": report_date,
                    "tag": args.tag,
                    "query": f"ids={','.join(ids)}",
                    "requested_ids": ids,
                    "missing_ids": missing_ids,
                    "start_time": None,
                    "end_time": None,
                    "pages": len(page_files),
                    "page_files": page_files,
                    "page_sha256s": page_sha256s,
                    "raw_count": len(valid_tweets),
                    "out_of_window_dropped": 0,
                    "malformed_count": malformed_count,
                    "status": q_status,
                    "stop_reason": q_stop,
                    "has_more_token": last_page_has_next_token,
                    "partial_errors_count": partial_errors_count,
                    "recorded_at_utc": now_utc_iso(),
                }
                # Publish query metadata FIRST; ALWAYS refresh manifest cost even if metadata
                # write fails, and keep original metadata write exception propagating.
                try:
                    atomic_write_text(
                        queries_meta_dir / f"{query_run_id}_{args.tag}_meta.json",
                        json.dumps(meta_doc, ensure_ascii=False, indent=2),
                    )
                    meta_written = True
                finally:
                    try:
                        refresh_manifest_cost(out_dir, ledger)
                    except Exception as cost_exc:
                        print(
                            f"[WARN] Failed to refresh manifest cost: {sanitize_error_text(str(cost_exc))}",
                            file=sys.stderr,
                        )
                if meta_written and valid_tweets:
                    try:
                        harvest_authors_from_tweets(valid_tweets, cache, updates=cache_updates)
                        cache = _without_fx_cache(merge_and_save_author_cache(cache_path, cache_updates), fx)
                    except Exception as cache_exc:
                        print(
                            f"[WARN] Failed to update author cache after query metadata publish: "
                            f"{sanitize_error_text(str(cache_exc))}",
                            file=sys.stderr,
                        )

            if meta_written:
                fx.queue_articles([tw for tw in valid_tweets if not tw.get("local_reuse")])
            request_order = {tid: i for i, tid in enumerate(ids)}
            valid_tweets.sort(key=lambda tw: request_order.get(tw["id"], len(ids)))
            for tw in valid_tweets:
                aid = str(tw.get("author_id", ""))
                user = cache.get(aid, {}).get("username", aid)
                body = xurl_fx.display_text(extract_full_text(tw))
                if args.max_chars > 0 and len(body) > args.max_chars:
                    body = body[: args.max_chars] + "…"
                print(f"[{tw.get('created_at')}] @{user} ({tw.get('id')}): {body}\n")
            print("Cost summary:", json.dumps(ledger.summarize(), ensure_ascii=False))
            if batch_error is not None:
                sys.exit(f"Query failed: {batch_error}")
            return

        now_bj = _now_bj()
        if args.end_time:
            end_ts = parse_bj_time(args.end_time)
        elif manifest_cutoff_dt is not None:
            end_ts = manifest_cutoff_dt
        else:
            end_ts = now_bj - dt.timedelta(seconds=20)
        start_ts = (
            parse_bj_time(args.start_time)
            if args.start_time
            else (end_ts - dt.timedelta(hours=args.hours))
        )
        if start_ts >= end_ts:
            print(
                f"Invalid query window: start_time ({start_ts.isoformat()}) "
                f"must be earlier than end_time ({end_ts.isoformat()})",
                file=sys.stderr,
            )
            sys.exit(2)

        recent_floor = (
            now_bj - dt.timedelta(days=RECENT_SEARCH_MAX_AGE_DAYS) + dt.timedelta(seconds=60)
        )
        if end_ts <= recent_floor:
            sys.exit(
                f"Query window ({start_ts.isoformat()} -> {end_ts.isoformat()}) exceeds "
                f"{RECENT_SEARCH_MAX_AGE_DAYS}-day X Recent Search limit (floor={recent_floor.isoformat()})"
            )
        clamped_from_utc: str | None = None
        if start_ts < recent_floor:
            clamped_from_utc = to_x_utc(start_ts)
            print(
                f"[WARN] Query start_time {start_ts.isoformat()} clamped to 7-day Recent Search floor "
                f"{recent_floor.isoformat()}",
                file=sys.stderr,
            )
            start_ts = recent_floor

        warn_similar_handles(args.query, cache, profile)
        thread_terms = _thread_terms(args.query) if fx.enabled and args.max_pages > 0 and not args.sort_order else None
        thread_tweets = None
        thread_preflight_error: str | None = None
        if thread_terms:
            root, handle = thread_terms
            capacity = max(10, min(100, args.max_results)) * args.max_pages
            try:
                thread_tweets = fx.thread(root, handle, start_ts, end_ts, capacity)
            except PreflightBlockedError as exc:
                thread_preflight_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
        if thread_preflight_error is not None:
            res = {
                "tag": args.tag, "query": args.query, "start_time": to_x_utc(start_ts),
                "end_time": to_x_utc(end_ts), "pages": 0, "page_files": [],
                "page_sha256s": {}, "raw_count": 0, "out_of_window_dropped": 0, "malformed_count": 0,
                "status": "failed", "stop_reason": thread_preflight_error,
                "has_more_token": False, "partial_errors_count": 0, "recorded_at_utc": now_utc_iso(),
                "fatal_env": True, "uncertain_outcome": False, "tweets": [],
            }
        elif thread_tweets:
            page = pages_dir / f"{args.tag}_{query_run_id}_fxtwitter.json"
            page_text = json.dumps(
                {"provider": "fxtwitter", "data": thread_tweets,
                 "meta": {"result_count": len(thread_tweets)}}, ensure_ascii=False, indent=2,
            )
            atomic_write_text(page, page_text)
            res = {
                "tag": args.tag, "query": args.query, "start_time": to_x_utc(start_ts),
                "end_time": to_x_utc(end_ts), "pages": 1, "page_files": [page.name],
                "page_sha256s": {page.name: hashlib.sha256(page_text.encode("utf-8")).hexdigest()},
                "raw_count": len(thread_tweets), "out_of_window_dropped": 0, "malformed_count": 0,
                "status": "partial", "stop_reason": "fxtwitter_author_thread_coverage_unverified",
                "has_more_token": False, "partial_errors_count": 0, "recorded_at_utc": now_utc_iso(),
                "fatal_env": False, "uncertain_outcome": False, "tweets": thread_tweets,
            }
            print("[WARN] FxTwitter author thread only; search coverage unverified", file=sys.stderr)
        else:
            res = paginate_recent_search(
                tag=args.tag,
                query=args.query,
                start_time=to_x_utc(start_ts),
                end_time=to_x_utc(end_ts),
                max_results=args.max_results,
                max_pages=args.max_pages,
                sort_order=args.sort_order,
                pages_dir=pages_dir,
                ledger=ledger,
                budget_usd=budget_usd,
                app=effective_app,
                auth=args.auth,
                username=args.username,
                run_nonce=query_run_id,
                write_legacy_meta=False,
            )
        q_status_s = str(res["status"])
        q_stop_s = str(res["stop_reason"])
        if clamped_from_utc is not None:
            q_stop_s = f"clamped_7d_window(requested_start={clamped_from_utc});{q_stop_s}"
            if q_status_s in ("complete", "empty"):
                q_status_s = "partial"
        meta_doc = {
            "kind": "query",
            "query_mode": "search",
            "query_run_id": query_run_id,
            "fetch_baseline_id": fetch_baseline_id,
            "report_date": report_date,
            **{k: v for k, v in res.items() if k not in ("tweets", "fatal_env", "uncertain_outcome")},
            "status": q_status_s,
            "stop_reason": q_stop_s,
        }
        try:
            atomic_write_text(
                queries_meta_dir / f"{query_run_id}_{args.tag}_meta.json",
                json.dumps(meta_doc, ensure_ascii=False, indent=2),
            )
        finally:
            try:
                refresh_manifest_cost(out_dir, ledger)
            except Exception as cost_exc:
                print(
                    f"[WARN] Failed to refresh manifest cost: {sanitize_error_text(str(cost_exc))}",
                    file=sys.stderr,
                )
        try:
            harvest_authors_from_tweets(res["tweets"], cache, updates=cache_updates)
            cache = _without_fx_cache(merge_and_save_author_cache(cache_path, cache_updates), fx)
        except Exception as cache_exc:
            print(
                f"[WARN] Failed to update author cache after query metadata publish: "
                f"{sanitize_error_text(str(cache_exc))}",
                file=sys.stderr,
            )
        if q_status_s == "failed" or (q_status_s == "skipped_budget" and "shared:" in q_stop_s):
            sys.exit(f"Query failed: {q_stop_s}")
        if not res.get("fatal_env") and q_status_s in ("complete", "partial"):
            fx.queue_articles(res["tweets"])
        for tw in res["tweets"]:
            aid = str(tw.get("author_id", ""))
            user = cache.get(aid, {}).get("username", aid)
            pm = tw.get("public_metrics") or {}
            body = xurl_fx.display_text(extract_full_text(tw)).replace("\n", " ").strip()
            if args.max_chars > 0 and len(body) > args.max_chars:
                body = body[: args.max_chars] + "…"
            print(
                f"[{tw.get('created_at')}] @{user} ({tw.get('id')}) "
                f"[L:{pm.get('like_count', 0)} RT:{pm.get('retweet_count', 0)}]: {body}"
            )
        print("\nCost summary:", json.dumps(ledger.summarize(), ensure_ascii=False))


def _group_identity_key(g: dict[str, Any]) -> tuple[str, str]:
    return (
        str(g.get("kind") or ""),
        str(g.get("query_run_id") or g.get("legacy_meta_file") or ""),
    )


def _group_coverage_signature(
    g: dict[str, Any], *, include_page_hashes: bool = True
) -> str:
    """Canonical full-evidence signature for non-fetch query/legacy_query records (P1-3, R3 P1-1).

    Covers identity, query text, window bounds, page references, counts, errors,
    requested/missing IDs, stop reason, status, and observation timestamp so any
    tampering or metadata drift on previously included queries is rejected.
    When include_page_hashes=False, allows one-time backfill of page_sha256s for
    pre-hash R1/R2 merged manifests while strictly protecting all original fields.
    """
    evidence: dict[str, Any] = {
        "kind": str(g.get("kind") or ""),
        "query_mode": str(g.get("query_mode") or ""),
        "query_run_id": g.get("query_run_id"),
        "legacy_meta_file": g.get("legacy_meta_file"),
        "fetch_baseline_id": g.get("fetch_baseline_id"),
        "report_date": g.get("report_date"),
        "tag": str(g.get("tag") or ""),
        "query": str(g.get("query") or ""),
        "requested_ids": [str(x) for x in (g.get("requested_ids") or [])],
        "missing_ids": [str(x) for x in (g.get("missing_ids") or [])],
        "start_time": g.get("start_time"),
        "end_time": g.get("end_time"),
        "pages": int(g.get("pages") or 0),
        "page_files": [str(x) for x in (g.get("page_files") or [])],
        "raw_count": int(g.get("raw_count") or 0),
        "out_of_window_dropped": int(g.get("out_of_window_dropped") or 0),
        "malformed_count": int(g.get("malformed_count") or 0),
        "status": str(g.get("status") or ""),
        "stop_reason": str(g.get("stop_reason") or ""),
        "has_more_token": bool(g.get("has_more_token")),
        "partial_errors_count": int(g.get("partial_errors_count") or 0),
        "recorded_at_utc": g.get("recorded_at_utc"),
    }
    if include_page_hashes:
        evidence["page_sha256s"] = {
            str(k): str(v) for k, v in sorted((g.get("page_sha256s") or {}).items())
        }
    return json.dumps(evidence, sort_keys=True, ensure_ascii=False)


def cmd_merge(profile: dict[str, Any], args: argparse.Namespace) -> None:
    report_date_arg = args.date or dt.datetime.now(TZ_BJ).strftime("%Y-%m-%d")
    out_dir, cache_path = resolve_paths(profile, args, report_date_arg)
    pages_dir = out_dir / "pages"
    queries_meta_dir = pages_dir / "queries"

    with dir_run_lock(out_dir):
        manifest_path = out_dir / "manifest.json"
        if not manifest_path.exists():
            sys.exit(f"Merge failed: manifest.json not found in {out_dir}")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:
            sys.exit(f"Merge failed: corrupt manifest.json: {exc}")
        if not isinstance(manifest, dict):
            sys.exit("Merge failed: manifest.json must be a JSON object")

        if manifest.get("profile", profile["name"]) != profile["name"]:
            sys.exit("Merge failed: profile mismatch")
        prev_tweets, expected_sha = _published_tweets(out_dir, manifest)
        report_date = str(manifest.get("report_date") or report_date_arg)
        try:
            cutoff_dt = parse_bj_time(str(manifest["cutoff_bj"]))
            window_start_dt = parse_bj_time(str(manifest["window_start_bj"]))
            prev_cutoff_dt = (
                parse_bj_time(str(manifest["prev_cutoff_bj"]))
                if manifest.get("prev_cutoff_bj")
                else None
            )
        except Exception as exc:
            sys.exit(f"Merge failed: invalid window timestamps in manifest.json: {exc}")

        is_legacy_manifest = not bool(manifest.get("legacy_queries_checked"))
        fetch_baseline_id = str(
            manifest.get("fetch_baseline_id")
            or manifest.get("run_id")
            or expected_sha[:16]
        )
        fetch_groups_raw = (
            manifest["fetch_groups"]
            if isinstance(manifest.get("fetch_groups"), list)
            else (manifest.get("groups") or [])
        )
        if not isinstance(fetch_groups_raw, list):
            sys.exit("Merge failed: invalid fetch_groups in manifest.json")

        prev_groups = manifest.get("groups") if isinstance(manifest.get("groups"), list) else []
        prev_query_run_ids = {
            str(g["query_run_id"])
            for g in prev_groups
            if isinstance(g, dict) and g.get("kind") == "query" and g.get("query_run_id")
        }
        prev_adopted_legacy = [
            str(x) for x in (manifest.get("adopted_legacy_queries") or []) if isinstance(x, str)
        ]
        prev_adopted_query_run_ids = [
            str(x) for x in (manifest.get("adopted_query_run_ids") or []) if isinstance(x, str)
        ]
        prev_non_fetch_by_key: dict[tuple[str, str], dict[str, Any]] = {
            _group_identity_key(g): g
            for g in prev_groups
            if isinstance(g, dict) and g.get("kind") in ("query", "legacy_query")
        }
        prev_page_files = {
            str(pf)
            for g in prev_groups
            if isinstance(g, dict)
            for pf in (g.get("page_files") or [])
        }
        prev_valid_sources_by_id: dict[str, set[str]] = {}
        for pt in prev_tweets:
            if isinstance(pt, dict) and is_valid_numeric_id(pt.get("id")):
                prev_valid_sources_by_id[str(pt["id"])] = set(
                    str(s) for s in (pt.get("sources") or [])
                )

        loaded_groups: list[dict[str, Any]] = []

        # 1. Load & validate all fetch baseline groups
        validated_fetch_groups: list[dict[str, Any]] = []
        for fg in fetch_groups_raw:
            if not isinstance(fg, dict):
                sys.exit("Merge failed: malformed fetch group entry")
            try:
                fg_tweets, fg_malformed, fg_hashes = load_and_validate_group_pages(
                    pages_dir, fg, enforce_window=True
                )
            except ValueError as exc:
                sys.exit(f"Merge failed (fetch group validation): {exc}")
            rec = dict(fg)
            rec["page_sha256s"] = fg_hashes
            if fg.get("malformed_count") is None:
                rec["malformed_count"] = fg_malformed
                if fg_malformed > 0 and rec.get("status") in ("complete", "empty"):
                    rec["status"] = "partial"
            validated_fetch_groups.append({k: v for k, v in rec.items() if k != "tweets"})
            rec["tweets"] = fg_tweets
            loaded_groups.append(rec)

        # 2. Load & validate immutable query records in pages/queries/*_meta.json
        #    Persist previously adopted query_run_ids across merges (P1-2) and enforce uniqueness (P1-3).
        adopted_query_run_ids_set = set(prev_adopted_query_run_ids) | set(
            args.adopt_query_run_id or []
        )
        found_adopt_ids: set[str] = set()
        seen_query_run_ids: dict[str, str] = {}
        ignored_queries: list[dict[str, Any]] = []

        if queries_meta_dir.exists():
            for qp in sorted(queries_meta_dir.glob("*_meta.json")):
                try:
                    qm = json.loads(qp.read_text(encoding="utf-8"))
                except Exception as exc:
                    sys.exit(f"Merge failed: corrupt query metadata {qp.name}: {exc}")
                if not isinstance(qm, dict):
                    sys.exit(f"Merge failed: invalid query metadata object {qp.name}")
                q_run_id = str(qm.get("query_run_id") or "")
                if q_run_id:
                    if q_run_id in seen_query_run_ids:
                        sys.exit(
                            f"Merge failed: duplicate query_run_id {q_run_id!r} in "
                            f"{seen_query_run_ids[q_run_id]} and {qp.name}"
                        )
                    seen_query_run_ids[q_run_id] = qp.name
                q_rdate = str(qm.get("report_date") or "")
                q_base = qm.get("fetch_baseline_id")

                matched = (q_rdate == report_date and q_base == fetch_baseline_id)
                adopted_explicitly = bool(q_run_id and q_run_id in adopted_query_run_ids_set)
                if adopted_explicitly:
                    found_adopt_ids.add(q_run_id)
                if not matched and not adopted_explicitly:
                    ignored_queries.append(
                        {
                            "meta_file": qp.name,
                            "query_run_id": q_run_id or None,
                            "tag": qm.get("tag"),
                            "fetch_baseline_id": q_base,
                            "report_date": q_rdate or None,
                            "reason": "baseline_or_date_mismatch",
                        }
                    )
                    continue

                tag = str(qm.get("tag") or "")
                if not TAG_RE.fullmatch(tag) or is_reserved_fetch_tag(profile, tag):
                    sys.exit(
                        f"Merge failed: invalid or reserved tag {tag!r} in query meta {qp.name}"
                    )
                enforce_win = qm.get("query_mode") != "tweet_ids"
                try:
                    q_tweets, q_malformed, q_hashes = load_and_validate_group_pages(
                        pages_dir, qm, enforce_window=enforce_win
                    )
                except ValueError as exc:
                    sys.exit(f"Merge failed (query {qp.name}): {exc}")
                rec = dict(qm)
                rec["kind"] = "query"
                rec["page_sha256s"] = q_hashes
                if qm.get("malformed_count") is None:
                    rec["malformed_count"] = q_malformed
                    if q_malformed > 0 and rec.get("status") in ("complete", "empty"):
                        rec["status"] = "partial"
                rec["tweets"] = q_tweets
                loaded_groups.append(rec)

        missing_explicit = sorted(adopted_query_run_ids_set - found_adopt_ids)
        if missing_explicit:
            sys.exit(
                f"Merge failed: adopted query_run_id(s) not found: {', '.join(missing_explicit)}"
            )

        # 3. Legacy pages/*_meta.json adoption with strict exact cutoff match (P1-4, P2-2: full precision)
        adopted_legacy_files: list[str] = list(prev_adopted_legacy)
        fetch_group_tags = {str(fg.get("tag") or "") for fg in fetch_groups_raw}
        ignored_legacy_metas: list[dict[str, Any]] = []
        pages_root = pages_dir.resolve()
        cutoff_utc_exact = cutoff_dt.astimezone(dt.timezone.utc)

        if (is_legacy_manifest or args.adopt_legacy_queries) and pages_dir.exists():
            for lp in sorted(pages_dir.glob("*_meta.json")):
                if lp.name in adopted_legacy_files:
                    continue
                try:
                    lm = json.loads(lp.read_text(encoding="utf-8"))
                except Exception as exc:
                    sys.exit(f"Merge failed: corrupt legacy meta {lp.name}: {exc}")
                if not isinstance(lm, dict):
                    sys.exit(f"Merge failed: invalid legacy meta object {lp.name}")
                tag = str(lm.get("tag") or "")
                if is_reserved_fetch_tag(profile, tag) or tag in fetch_group_tags:
                    continue
                end_matches = False
                if lm.get("end_time"):
                    try:
                        end_dt = parse_bj_time(str(lm["end_time"]))
                        end_matches = (
                            end_dt.astimezone(dt.timezone.utc) == cutoff_utc_exact
                        )
                    except (ValueError, TypeError, OverflowError):
                        end_matches = False
                if args.adopt_legacy_queries or end_matches:
                    adopted_legacy_files.append(lp.name)
                else:
                    ignored_legacy_metas.append(
                        {
                            "meta_file": lp.name,
                            "tag": tag,
                            "end_time": lm.get("end_time"),
                            "reason": "legacy_end_time_mismatch_requires_explicit_adopt",
                        }
                    )

        for meta_name in adopted_legacy_files:
            lp = (pages_dir / meta_name).resolve()
            if not lp.is_relative_to(pages_root) or not lp.exists():
                sys.exit(f"Merge failed: adopted legacy meta missing: {meta_name}")
            try:
                lm = json.loads(lp.read_text(encoding="utf-8"))
            except Exception as exc:
                sys.exit(f"Merge failed: corrupt adopted legacy meta {meta_name}: {exc}")
            if not isinstance(lm, dict):
                sys.exit(f"Merge failed: invalid adopted legacy meta {meta_name}")
            tag = str(lm.get("tag") or "")
            if not TAG_RE.fullmatch(tag) or is_reserved_fetch_tag(profile, tag):
                sys.exit(f"Merge failed: invalid tag {tag!r} in legacy meta {meta_name}")
            try:
                l_tweets, l_malformed, l_hashes = load_and_validate_group_pages(
                    pages_dir, lm, enforce_window=True
                )
            except ValueError as exc:
                sys.exit(f"Merge failed (legacy meta {meta_name}): {exc}")
            rec = dict(lm)
            rec["kind"] = "legacy_query"
            rec["legacy_meta_file"] = meta_name
            rec["page_sha256s"] = l_hashes
            rec.setdefault("query_run_id", None)
            if lm.get("malformed_count") is None:
                rec["malformed_count"] = l_malformed
                if l_malformed > 0 and rec.get("status") in ("complete", "empty"):
                    rec["status"] = "partial"
            else:
                rec["malformed_count"] = int(lm["malformed_count"])
            rec.setdefault("recorded_at_utc", None)  # never fabricate observed timestamp
            rec["tweets"] = l_tweets
            loaded_groups.append(rec)

        # 4. Coverage evidence regression guards (R3 P1 #2)
        new_query_run_ids = {
            str(g["query_run_id"])
            for g in loaded_groups
            if g.get("kind") == "query" and g.get("query_run_id")
        }
        lost_qids = sorted(prev_query_run_ids - new_query_run_ids)
        if lost_qids:
            sys.exit(
                f"Merge failed: previously included query_run_id(s) missing: {', '.join(lost_qids)}"
            )
        lost_legacy = sorted(set(prev_adopted_legacy) - set(adopted_legacy_files))
        if lost_legacy:
            sys.exit(
                f"Merge failed: previously adopted legacy meta(s) missing: {', '.join(lost_legacy)}"
            )
        new_non_fetch_by_key: dict[tuple[str, str], dict[str, Any]] = {
            _group_identity_key(g): g
            for g in loaded_groups
            if g.get("kind") in ("query", "legacy_query")
        }
        for key, prev_g in prev_non_fetch_by_key.items():
            new_g = new_non_fetch_by_key.get(key)
            if new_g is None:
                sys.exit(
                    f"Merge failed: previously included query coverage record missing: {key}"
                )
            # One-time cross-version migration (R3 P1-1): if prev_g predates page_sha256s,
            # allow backfilling page_sha256s while strictly checking all other evidence fields;
            # once prev_g records page_sha256s, strictly enforce full hash match.
            prev_has_hashes = bool(prev_g.get("page_sha256s")) or int(prev_g.get("pages") or 0) == 0
            if _group_coverage_signature(
                prev_g, include_page_hashes=prev_has_hashes
            ) != _group_coverage_signature(new_g, include_page_hashes=prev_has_hashes):
                sys.exit(
                    f"Merge failed: previously included query coverage record altered: {key}"
                )
        new_page_files = {
            str(pf) for g in loaded_groups for pf in (g.get("page_files") or [])
        }
        lost_pages = sorted(prev_page_files - new_page_files)
        if lost_pages:
            sys.exit(
                f"Merge failed: previously referenced page file(s) missing: {', '.join(lost_pages)}"
            )

        # 5. Harvest authors, dedup & verify published snapshot superset
        cache = maybe_seed_local_authors(cache_path, enabled=not args.no_seed_local, profile=profile)
        cache_updates: dict[str, dict[str, str]] = {}
        all_raw_tweets = [tw for g in loaded_groups for tw in g["tweets"]]
        free_harvested = harvest_authors_from_tweets(
            all_raw_tweets, cache, updates=cache_updates
        )
        cache = merge_and_save_author_cache(cache_path, cache_updates)

        merged = merge_and_dedup_tweets(
            loaded_groups,
            cache,
            window_start_dt=window_start_dt,
            cutoff_dt=cutoff_dt,
            prev_cutoff_dt=prev_cutoff_dt,
        )

        new_sources_by_id = {t["id"]: set(t["sources"]) for t in merged}
        for old_id, old_srcs in prev_valid_sources_by_id.items():
            if old_id not in new_sources_by_id:
                sys.exit(
                    f"Merge failed: regression detected — previously published tweet id {old_id} missing"
                )
            if not old_srcs.issubset(new_sources_by_id[old_id]):
                missing_srcs = sorted(old_srcs - new_sources_by_id[old_id])
                sys.exit(
                    f"Merge failed: regression detected — tweet id {old_id} lost source(s) {missing_srcs}"
                )

        # 6. Monotonic coverage preservation & atomic versioned commit
        prev_cov = manifest.get("coverage") if isinstance(manifest.get("coverage"), dict) else {}
        omitted_sources = prev_cov.get("omitted_sources", profile.get("omitted_sources", []))
        unrecoverable_gap = prev_cov.get("unrecoverable_gap")
        unscanned_history = prev_cov.get("unscanned_history") or []

        incomplete_groups = list(
            dict.fromkeys(
                str(g["tag"])
                for g in loaded_groups
                if g.get("status")
                in (
                    "failed",
                    "partial",
                    "skipped_budget",
                    "skipped_gap",
                    "skipped_fatal_env",
                    "skipped_uncertain_outcome",
                    "skipped_fx_contract",
                    "skipped_fx_fallback_cap",
                )
                or g.get("has_more_token")
                or bool(g.get("fallback_cap_exceeded"))
                or bool(g.get("partial_roster_override"))
                or str(g.get("stop_reason", "")).startswith(
                    (
                        "fx_hybrid_contract_error",
                        "fx_hybrid_fallback_cap_exceeded",
                        "fx_hybrid_partial_roster",
                    )
                )
                or int(g.get("malformed_count", 0)) > 0
                or int(g.get("contract_error_handles_count", 0)) > 0
            )
        )
        malformed_records = sum(int(g.get("malformed_count", 0)) for g in loaded_groups)

        merged_unresolved = len(
            {
                str(t.get("author_id", ""))
                for t in merged
                if not t.get("username") and is_valid_numeric_id(t.get("author_id"))
            }
        )
        prev_ar = manifest.get("author_resolution")
        if isinstance(prev_ar, dict):
            updated_ar = dict(prev_ar)
            updated_ar["unresolved"] = merged_unresolved
        else:
            updated_ar = {"unresolved": merged_unresolved}

        if (incomplete_groups or unrecoverable_gap or unscanned_history or malformed_records > 0
                or manifest.get("run_status") == "partial"):
            run_status = "partial"
        elif len(merged) == 0:
            run_status = "empty"
        else:
            run_status = "complete"

        ledger = CostLedger(out_dir / "cost_ledger.jsonl")
        cost_summary = ledger.summarize()

        updated_ar.update(_author_counts(ledger))
        merge_prefix = "m_v2_" if "collection_plan" in manifest else "m_"
        merge_run_id = (
            f"{merge_prefix}{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}_{os.getpid()}"
        )
        merged_json = json.dumps(merged, ensure_ascii=False, indent=2)
        tweets_sha256 = hashlib.sha256(merged_json.encode("utf-8")).hexdigest()
        versioned_tweets_rel = f"runs/{merge_run_id}_tweets.json"
        versioned_manifest_rel = f"runs/{merge_run_id}_manifest.json"

        new_manifest = dict(manifest)
        new_manifest.update(
            {
                "profile": profile["name"],
                "report_date": report_date,
                "run_id": merge_run_id,
                "fetch_baseline_id": fetch_baseline_id,
                "run_status": run_status,
                "tweets_file": versioned_tweets_rel,
                "tweets_sha256": tweets_sha256,
                "legacy_queries_checked": True,
                "adopted_legacy_queries": adopted_legacy_files,
                "adopted_query_run_ids": sorted(adopted_query_run_ids_set),
                "ignored_queries": ignored_queries,
                "ignored_legacy_metas": ignored_legacy_metas,
                "coverage": {
                    "status": run_status,
                    "omitted_sources": omitted_sources,
                    "incomplete_groups": incomplete_groups,
                    "malformed_records": malformed_records,
                    "unrecoverable_gap": unrecoverable_gap,
                    "unscanned_history": unscanned_history,
                },
                "author_resolution": updated_ar,
                "merged_unique_tweets": len(merged),
                "fetch_groups": validated_fetch_groups,
                "groups": [
                    {k: v for k, v in g.items() if k != "tweets"}
                    for g in loaded_groups
                ],
                "cost": cost_summary,
            }
        )

        if "collection_plan" in manifest:
            new_manifest["coverage_detail"] = plans.assess(
                manifest["collection_plan"], validated_fetch_groups, prev_cov,
                new_manifest["groups"][len(validated_fetch_groups):])
            plans.verify(out_dir, new_manifest, pending_merge=True)
        print(plans.describe(new_manifest))

        # P2-1: Preserve prior legacy snapshot's manifest before replacing manifest.json
        preserve_prior_snapshot_manifest(out_dir)

        manifest_json = json.dumps(new_manifest, ensure_ascii=False, indent=2)
        atomic_write_text(out_dir / versioned_tweets_rel, merged_json)
        atomic_write_text(out_dir / versioned_manifest_rel, manifest_json)
        atomic_write_text(out_dir / "manifest.json", manifest_json)
        atomic_write_text(out_dir / "tweets_merged.json", merged_json)

        if ignored_queries:
            print(
                f"[INFO] Ignored {len(ignored_queries)} query meta(s) from other baseline/date "
                f"(use --adopt-query-run-id to include explicitly)",
                file=sys.stderr,
            )
        if ignored_legacy_metas:
            print(
                f"[INFO] Ignored {len(ignored_legacy_metas)} legacy meta(s) whose end_time did not "
                f"match cutoff_bj (use --adopt-legacy-queries to adopt explicitly)",
                file=sys.stderr,
            )

        print(f"=== Merge Complete (status={run_status}) ===")
        print(f"Baseline ID          : {fetch_baseline_id}")
        print(f"Snapshot run_id      : {merge_run_id}")
        print(
            f"Merged unique tweets : {len(merged)} "
            f"(groups={len(loaded_groups)}, free_harvested={free_harvested})"
        )
        print(
            f"Coverage             : incomplete_groups={incomplete_groups} "
            f"malformed_records={malformed_records}"
        )
        default_out_dir = profile["work_root"] / report_date
        hint_out_dir = out_dir if out_dir.resolve() != default_out_dir.resolve() else None
        hint_cache_file = (
            cache_path if cache_path.resolve() != DEFAULT_SHARED_CACHE.resolve() else None
        )
        hint_app = _resolve_manifest_app(new_manifest, profile["name"], report_date)
        hint = _format_unresolved_hint(
            merged,
            profile["name"],
            report_date,
            app=hint_app,
            out_dir=hint_out_dir,
            cache_file=hint_cache_file,
        )
        if hint:
            print(hint)


def cmd_lookup_users(profile: dict[str, Any], args: argparse.Namespace) -> None:
    validate_auth_args(args.auth, args.username)
    report_date = args.date or _now_bj().strftime("%Y-%m-%d")
    out_dir, cache_path = resolve_paths(profile, args, report_date)

    with dir_run_lock(out_dir), _credit_window(out_dir, profile, "lookup-users") as window:
        budget_usd, budget_source = resolve_daily_budget(out_dir, profile, args.budget_usd)
        ledger = CostLedger(out_dir / "cost_ledger.jsonl", window)
        cache = load_author_cache(cache_path)
        cache_updates: dict[str, dict[str, str]] = {}

        initial_report_date = report_date
        manifest_obj: dict[str, Any] | None = None
        manifest_path = out_dir / "manifest.json"
        if manifest_path.exists():
            try:
                loaded_m = json.loads(manifest_path.read_text(encoding="utf-8"))
                if isinstance(loaded_m, dict):
                    manifest_obj = loaded_m
            except Exception:
                manifest_obj = None

        expected_app_date = _expected_manifest_date_for_app(
            args, out_dir, initial_report_date, manifest_obj
        )
        if (
            not args.date
            and args.out_dir
            and not DATE_STR_RE.fullmatch(out_dir.name)
            and isinstance(manifest_obj, dict)
            and manifest_obj.get("profile") == profile["name"]
            and isinstance(manifest_obj.get("report_date"), str)
            and DATE_STR_RE.fullmatch(manifest_obj["report_date"])
        ):
            report_date = manifest_obj["report_date"]

        effective_app = args.app
        if effective_app is None:
            inherited_app = _resolve_manifest_app(
                manifest_obj, profile["name"], expected_app_date
            )
            if inherited_app:
                effective_app = inherited_app
                print(
                    f"[INFO] Inheriting --app {effective_app} from manifest.json",
                    file=sys.stderr,
                )

        ids = list(dict.fromkeys(x.strip() for x in args.user_ids.split(",") if x.strip()))
        if not ids or not all(is_valid_numeric_id(uid) for uid in ids):
            print("Invalid --user-ids: expected comma-separated numeric IDs", file=sys.stderr)
            sys.exit(2)
        missing = [uid for uid in ids if uid not in cache or cache[uid].get("source") == "fxtwitter"]
        batch_error: str | None = None
        if missing:
            spent = ledger.summarize()["effective_committed_usd"]
            remaining = max(0.0, budget_usd - spent)
            projected = len(missing) * RATE_USER_READ
            if projected > remaining + 1e-9:
                sys.exit(
                    f"Estimated budget cap exceeded for lookup-users ({len(missing)} users -> ${projected:.3f} "
                    f"> remaining ${remaining:.3f}, cap=${budget_usd:.2f} [{budget_source}])"
                )
            try:
                for i in range(0, len(missing), 100):
                    batch = missing[i : i + 100]
                    # Re-check effective_committed_usd before EVERY batch (P1-5)
                    batch_spent = ledger.summarize()["effective_committed_usd"]
                    batch_rem = budget_usd - batch_spent
                    batch_proj = len(batch) * RATE_USER_READ
                    if batch_proj > batch_rem + 1e-9:
                        batch_error = (
                            f"Estimated budget cap reached before batch "
                            f"({len(batch)} users -> ${batch_proj:.3f} > remaining "
                            f"${max(0.0, batch_rem):.3f}, spent=${batch_spent:.4f}, "
                            f"cap=${budget_usd:.2f} [{budget_source}])"
                        )
                        break
                    try:
                        res_id = ledger.reserve(
                            tag="users_lookup_manual",
                            endpoint="/2/users",
                            query=f"ids_count={len(batch)}",
                            reserved_usd=batch_proj,
                            app=effective_app,
                        )
                    except SharedBudgetCapError as exc:
                        batch_error = str(exc)
                        break
                    except PreflightBlockedError as exc:
                        batch_error = f"preflight_blocked:{sanitize_error_text(str(exc))}"
                        break
                    try:
                        call_env = ledger.window.env if ledger.window is not None else None
                        payload = _call_xurl(
                            build_users_lookup_path(batch),
                            app=effective_app,
                            auth=args.auth,
                            username=args.username,
                            env=call_env,
                        )
                    except RuntimeError as exc:
                        clean_err = sanitize_error_text(str(exc))
                        is_uncertain = isinstance(exc, UncertainXurlOutcomeError)
                        err_meta = (
                            {"uncertain_outcome": True, "unsettled_res_id": res_id}
                            if is_uncertain
                            else {}
                        )
                        ledger.record(
                            tag="users_lookup_manual",
                            endpoint="/2/users",
                            query=f"ids_count={len(batch)}",
                            post_ids=[],
                            user_ids=[],
                            meta=err_meta,
                            error=clean_err,
                            app=effective_app,
                            res_id=None if is_uncertain else res_id,
                        )
                        batch_error = clean_err
                        break
                    raw_users = payload.get("data")
                    billable_uids, unidentifiable_u = extract_billable_user_ids(raw_users)
                    missing_data_anomaly = raw_users is None and not payload.get("errors")
                    has_u_risk = unidentifiable_u > 0 or missing_data_anomaly
                    u_meta: dict[str, Any] = {}
                    if has_u_risk:
                        if unidentifiable_u > 0:
                            u_meta["unidentifiable_users"] = unidentifiable_u
                        if missing_data_anomaly:
                            u_meta["structural_anomalies"] = [
                                "missing_users_data_without_errors"
                            ]
                        u_meta["unsettled_res_id"] = res_id
                        u_meta["risk_accounting"] = (
                            "conservative_unsettled_reservation_plus_identified_ids"
                        )
                    u_meta["resolved_user_ids"] = [
                        str(u["id"]) for u in (raw_users if isinstance(raw_users, list) else [])
                        if isinstance(u, dict) and is_valid_numeric_id(u.get("id"))
                        and str(u["id"]) in batch and is_valid_username(u.get("username"))
                    ]
                    ledger.record(
                        tag="users_lookup_manual",
                        endpoint="/2/users",
                        query=f"ids_count={len(batch)}",
                        post_ids=[],
                        user_ids=billable_uids,
                        meta=u_meta,
                        app=effective_app,
                        res_id=res_id if not has_u_risk else None,
                    )
                    now_iso = dt.datetime.now(TZ_BJ).isoformat(timespec="seconds")
                    for u in raw_users if isinstance(raw_users, list) else []:
                        if not isinstance(u, dict) or not is_valid_numeric_id(u.get("id")):
                            continue
                        uname = str(u.get("username", ""))
                        if str(u["id"]) not in batch or not is_valid_username(uname):
                            continue
                        entry = {
                            "username": uname,
                            "name": str(u.get("name", "")),
                            "source": "users_api",
                            "updated_at": now_iso,
                        }
                        cache[str(u["id"])] = entry
                        cache_updates[str(u["id"])] = entry
            finally:
                if cache_updates:
                    cache = merge_and_save_author_cache(cache_path, cache_updates)
                refresh_manifest_cost(out_dir, ledger)

        for uid in ids:
            info = cache.get(uid, {})
            if info.get("source") == "fxtwitter":
                info = {}
                batch_error = batch_error or "FxTwitter author mapping not verified by official lookup"
            print(f"{uid}\t@{info.get('username', '?')}\t{info.get('name', '')}")
        print("\nCost summary:", json.dumps(ledger.summarize(), ensure_ascii=False))
        if batch_error:
            sys.exit(f"lookup-users partially failed: {batch_error}")


def _report_cost(ledger, *, low_balance_usd=None, extra_roots=None):
    return {
        **ledger.summarize(),
        "credits": xurl_credits.report(
            ledger,
            low_balance_usd=low_balance_usd,
            extra_roots=extra_roots,
        ),
    }


def cmd_cost(profile: dict[str, Any], args: argparse.Namespace) -> None:
    report_date = args.date or dt.datetime.now(TZ_BJ).strftime("%Y-%m-%d")
    target_utc_day = args.utc_day or report_date
    low_bal_arg = getattr(args, "low_balance_usd", None)
    if low_bal_arg is not None:
        validate_budget(low_bal_arg, "--low-balance-usd")
    try:
        xurl_credits.low_balance_threshold(low_bal_arg)
    except ValueError as exc:
        sys.exit(str(exc))
    report_entries, all_work_roots = _collect_profile_inventory(
        active_profile=profile,
        data_root=DATA_ROOT,
        strict=True,
    )
    if args.all_profiles:
        report_date_entries: list[dict[str, Any]] = []
        utc_day_entries: list[dict[str, Any]] = []
        per_profile: dict[str, Any] = {}
        scanned_paths: list[Path] = []
        seen_resolved: set[Path] = set()
        seen_balance_dirs: set[Path] = set()
        all_balance_obs: list[dict[str, Any]] = []

        def _collect_dir_obs(lg: CostLedger) -> None:
            rdir = lg.path.parent.resolve()
            if rdir in seen_balance_dirs:
                return
            seen_balance_dirs.add(rdir)
            all_balance_obs.extend(xurl_credits.collect_balance_observations(lg))

        def _scan_ledger(path: Path, label: str) -> None:
            if path.is_symlink():
                return
            resolved = path.resolve()
            if resolved in seen_resolved or not path.exists():
                return
            seen_resolved.add(resolved)
            scanned_paths.append(path)
            any_lg = CostLedger(path)
            _collect_dir_obs(any_lg)
            for e in _ledger_day(any_lg.entries, target_utc_day):
                tagged = dict(e)
                tagged["tag"] = f"{label}:{e.get('tag', 'unknown')}"
                utc_day_entries.append(tagged)

        for pname, pcfg in report_entries:
            w_root = Path(pcfg["work_root"])
            lg_path = w_root / report_date / "cost_ledger.jsonl"
            lg = CostLedger(lg_path)
            _collect_dir_obs(lg)
            per_profile[pname] = _report_cost(lg, low_balance_usd=low_bal_arg)
            for e in lg.entries:
                tagged = dict(e)
                tagged["tag"] = f"{pname}:{e.get('tag', 'unknown')}"
                report_date_entries.append(tagged)
            if w_root.is_dir():
                for child in sorted(w_root.iterdir()):
                    if child.is_symlink() or not child.is_dir():
                        continue
                    any_lg_path = child / "cost_ledger.jsonl"
                    if not any_lg_path.is_symlink() and any_lg_path.is_file():
                        _scan_ledger(any_lg_path, pname)

        if args.out_dir:
            custom_dir = Path(args.out_dir)
            custom_lg_path = custom_dir / "cost_ledger.jsonl"
            if custom_lg_path.exists() and custom_lg_path.resolve() not in seen_resolved:
                custom_rdate: str | None = None
                cm_path = custom_dir / "manifest.json"
                if cm_path.exists():
                    try:
                        cm = json.loads(cm_path.read_text(encoding="utf-8"))
                        if isinstance(cm, dict) and cm.get("report_date"):
                            custom_rdate = str(cm["report_date"])
                    except Exception:
                        custom_rdate = None
                if custom_rdate is None and re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}", custom_dir.name
                ):
                    custom_rdate = custom_dir.name
                if custom_rdate == report_date:
                    custom_lg = CostLedger(custom_lg_path)
                    _collect_dir_obs(custom_lg)
                    per_profile["custom_out_dir"] = _report_cost(custom_lg, low_balance_usd=low_bal_arg)
                    for e in custom_lg.entries:
                        tagged = dict(e)
                        tagged["tag"] = f"custom_out_dir:{e.get('tag', 'unknown')}"
                        report_date_entries.append(tagged)
                _scan_ledger(custom_lg_path, "custom_out_dir")

        def _fmt_path(p: Path) -> str:
            try:
                return str(p.relative_to(PROJECT_ROOT))
            except ValueError:
                return str(p)

        top_balance_alert = xurl_credits.summarize_balance_alerts(
            all_balance_obs, scope="scanned_ledgers", low_balance_usd=low_bal_arg
        )
        result = {
            "report_date": report_date,
            "target_utc_day": target_utc_day,
            "per_profile_report_date": per_profile,
            "combined_report_date_dedup": CostLedger.summarize_entries(report_date_entries),
            "combined_utc_day_billing": CostLedger.summarize_entries(utc_day_entries),
            "scanned_ledgers": [_fmt_path(p) for p in scanned_paths],
            "balance_alert": top_balance_alert,
            "fxtwitter": xurl_fx_runs.report(
                Path(args.out_dir) if args.out_dir else None,
                all_work_roots,
                utc_day=target_utc_day,
            ),
            "billing_notes": (
                "Estimated USD based on X API reference rates; actual billing follows X invoice. "
                "Legacy entries without explicit --app are grouped under 'default'; "
                "X API UTC-day resource deduplication is a soft guarantee, check "
                "est_cost_gross_usd for worst-case upper bound."
            ),
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        warn_msg = xurl_credits.format_balance_alert_warning(top_balance_alert)
        if warn_msg:
            print(f"[X credits] {warn_msg}", file=sys.stderr)
        return

    out_dir, _ = resolve_paths(profile, args, report_date)
    ledger = CostLedger(out_dir / "cost_ledger.jsonl")
    roots = list(all_work_roots)
    result = _report_cost(ledger, low_balance_usd=low_bal_arg, extra_roots=roots)
    result["fxtwitter"] = xurl_fx_runs.report(out_dir, roots)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    warn_msg = xurl_credits.format_balance_alert_warning(result["credits"].get("balance_alert"))
    if warn_msg:
        print(f"[X credits] {warn_msg}", file=sys.stderr)


def _collect_readonly_author_hints(tweets: list[dict[str, Any]]) -> dict[str, str]:
    """Build strictly read-only author_id -> handle hints from unambiguous quoted URLs.

    Never writes to author_cache.json; poisons an author_id globally on any conflict
    or mixed harvestable/non-harvestable URL targeting the same quoted tweet.
    """
    unresolved_tid_to_aid: dict[str, str] = {}
    for tw in tweets:
        if not isinstance(tw, dict):
            continue
        tid = str(tw.get("id") or "")
        aid = str(tw.get("author_id") or "")
        if not tw.get("username") and is_valid_numeric_id(tid) and is_valid_numeric_id(aid):
            unresolved_tid_to_aid[tid] = aid
    if not unresolved_tid_to_aid:
        return {}

    candidates_by_aid: dict[str, dict[str, str]] = {}
    ambiguous_aids: set[str] = set()

    for tw in tweets:
        if not isinstance(tw, dict):
            continue
        if tw.get("provider") == "fxtwitter":
            continue
        refs = tw.get("referenced_tweets")
        if not isinstance(refs, list):
            continue
        quoted_ids = [
            str(r.get("id"))
            for r in refs
            if isinstance(r, dict)
            and r.get("type") == "quoted"
            and is_valid_numeric_id(r.get("id"))
            and str(r.get("id")) in unresolved_tid_to_aid
        ]
        if not quoted_ids:
            continue
        tw_urls = tw.get("urls") if isinstance(tw.get("urls"), list) else []
        parsed_by_tid: dict[str, list[str | None]] = {}
        for raw_u in tw_urls:
            info = _extract_status_url_info(raw_u)
            if info is not None and info[1] in unresolved_tid_to_aid:
                parsed_by_tid.setdefault(info[1], []).append(info[0])

        for qid in dict.fromkeys(quoted_ids):
            aid = unresolved_tid_to_aid[qid]
            matched_handles = parsed_by_tid.get(qid)
            if not matched_handles:
                continue
            valid_map = {h.lower(): h for h in matched_handles if h is not None}
            has_non_harvestable = any(h is None for h in matched_handles)
            if len(valid_map) > 1 or (len(valid_map) >= 1 and has_non_harvestable):
                ambiguous_aids.add(aid)
                continue
            if len(valid_map) == 1 and not has_non_harvestable:
                low, orig = next(iter(valid_map.items()))
                candidates_by_aid.setdefault(aid, {}).setdefault(low, orig)

    hints: dict[str, str] = {}
    for aid, handle_map in candidates_by_aid.items():
        if aid not in ambiguous_aids and len(handle_map) == 1:
            hints[aid] = next(iter(handle_map.values()))
    return hints


def _resolve_summary_hint_context(
    profile: dict[str, Any],
    args: argparse.Namespace,
    out_dir: Path,
    cache_path: Path,
    merged_path: Path,
    manifest: dict[str, Any] | None,
    report_date: str,
) -> tuple[str, str | None, Path | None, Path | None, bool]:
    """Determine safe lookup-users hint parameters without misdirecting out-dir to runs/."""
    eff_rdate = str((manifest or {}).get("report_date") or report_date)
    default_out_dir = profile["work_root"] / eff_rdate
    hint_cache_file = (
        cache_path if cache_path.resolve() != DEFAULT_SHARED_CACHE.resolve() else None
    )

    if args.snapshot:
        snap_resolved = merged_path.resolve()
        cand_root: Path | None = None
        if snap_resolved.parent.name == "runs":
            cand_root = snap_resolved.parent.parent
        elif (
            (snap_resolved.parent / "manifest.json").exists()
            or snap_resolved.parent == default_out_dir.resolve()
        ):
            cand_root = snap_resolved.parent

        if cand_root is None or not isinstance(manifest, dict):
            return eff_rdate, None, None, None, False
        if (
            manifest.get("profile") != profile["name"]
            or not isinstance(manifest.get("report_date"), str)
            or not DATE_STR_RE.fullmatch(manifest["report_date"])
        ):
            return eff_rdate, None, None, None, False

        root_manifest_path = cand_root / "manifest.json"
        verified_root = False
        if root_manifest_path.exists():
            try:
                rm = json.loads(root_manifest_path.read_text(encoding="utf-8"))
                if (
                    isinstance(rm, dict)
                    and rm.get("profile") == profile["name"]
                    and str(rm.get("report_date") or "") == eff_rdate
                ):
                    verified_root = True
            except Exception:
                verified_root = False
        elif cand_root.resolve() == default_out_dir.resolve():
            verified_root = True

        if not verified_root:
            return eff_rdate, None, None, None, False

        hint_app = _resolve_manifest_app(manifest, profile["name"], eff_rdate)
        hint_out_dir = (
            cand_root if cand_root.resolve() != default_out_dir.resolve() else None
        )
        return eff_rdate, hint_app, hint_out_dir, hint_cache_file, True

    if not isinstance(manifest, dict):
        return eff_rdate, None, None, None, False
    m_date = manifest.get("report_date")
    if (
        manifest.get("profile") != profile["name"]
        or not isinstance(m_date, str)
        or not DATE_STR_RE.fullmatch(m_date)
    ):
        return eff_rdate, None, None, None, False
    expected_date = _expected_manifest_date_for_app(args, out_dir, report_date, manifest)
    if m_date != expected_date:
        return eff_rdate, None, None, None, False
    eff_rdate = m_date
    default_out_dir = profile["work_root"] / eff_rdate
    hint_app = _resolve_manifest_app(manifest, profile["name"], eff_rdate)
    hint_out_dir = out_dir if out_dir.resolve() != default_out_dir.resolve() else None
    return eff_rdate, hint_app, hint_out_dir, hint_cache_file, True


def cmd_fetch_articles(profile: dict[str, Any], args: argparse.Namespace) -> None:
    report_date = args.date or _now_bj().strftime("%Y-%m-%d")
    out_dir, _ = resolve_paths(profile, args, report_date)
    with dir_run_lock(out_dir):
        path = out_dir / "manifest.json"
        try:
            if not path.resolve().is_relative_to(out_dir.resolve()):
                raise ValueError("manifest outside report directory")
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                raise ValueError("manifest must be a JSON object")
            expected_date = _expected_manifest_date_for_app(args, out_dir, report_date, manifest)
            if (manifest.get("profile") != profile["name"]
                    or manifest.get("report_date") != expected_date):
                raise ValueError("profile or report date mismatch")
            tweets, _ = _published_tweets(out_dir, manifest)
        except (OSError, TypeError, ValueError, KeyError) as exc:
            sys.exit(f"Cannot validate report for article supplement: {exc}")
        if not all(isinstance(t, dict) for t in tweets):
            sys.exit("Cannot validate article supplement: invalid published rows")
        with xurl_fx_runs.Run(
            out_dir, "fetch-articles", None, _fx_enabled(args),
            env_resolver=_fx_env_resolver(), config_error_types=(ProxyConfigError,),
        ) as fx:
            fx.queue_articles(tweets)
        if not fx.enabled:
            sys.exit("FxTwitter disabled by XURL_NO_FX")
        if fx.article_failures:
            sys.exit(f"Article supplement incomplete: {fx.article_failures} missing article(s)")
        if fx.article_partial_count:
            print(f"Article supplement complete ({fx.article_partial_count} partial)")
        else:
            print("Article supplement complete")


def cmd_summary(
    profile: dict[str, Any],
    args: argparse.Namespace,
    *,
    verified_manifest: dict[str, Any] | None = None,
    verified_tweets: list[dict[str, Any]] | None = None,
) -> None:
    """Strictly read-only summary/digest renderer (never writes to author_cache.json)."""
    report_date = args.date or _now_bj().strftime("%Y-%m-%d")
    out_dir, cache_path = resolve_paths(profile, args, report_date)

    # Pure read-only in-memory cache enrichment (never writes to disk)
    effective_cache = dict(load_author_cache(cache_path))
    if not args.no_seed_local:
        local_pack_authors = collect_authors_from_local_packs(
            _EXPLICIT_WIKI_ROOT,
            data_root=DATA_ROOT,
            profile=None,
            extra_profiles=[profile],
            include_default_packs=True,
        )
        for aid, entry in local_pack_authors.items():
            if aid not in effective_cache:
                effective_cache[aid] = entry

    manifest: dict[str, Any] | None = None
    expected_sha256: str | None = None
    preloaded_tweets: list[dict[str, Any]] | None = None
    if verified_manifest is not None and verified_tweets is not None:
        manifest = verified_manifest
        if isinstance(verified_manifest.get("tweets_sha256"), str):
            expected_sha256 = verified_manifest["tweets_sha256"]
        merged_path = out_dir / str(verified_manifest.get("tweets_file") or "tweets_merged.json")
        preloaded_tweets = [dict(t) if isinstance(t, dict) else t for t in verified_tweets]
    elif args.snapshot:
        merged_path = Path(args.snapshot)
        if not merged_path.exists():
            sys.exit(f"Not found: {merged_path}")
        # Read sibling <stem>_manifest.json when present (never mix in current manifest.json)
        if merged_path.name.endswith("_tweets.json"):
            sibling_manifest = merged_path.with_name(
                merged_path.name[: -len("_tweets.json")] + "_manifest.json"
            )
            if sibling_manifest.exists() or sibling_manifest.is_symlink():
                try:
                    if not sibling_manifest.is_file():
                        raise ValueError("sibling manifest is not a regular file")
                    loaded_m = json.loads(sibling_manifest.read_text(encoding="utf-8"))
                    if not isinstance(loaded_m, dict):
                        raise ValueError("sibling manifest must be a JSON object")
                except Exception as exc:
                    sys.exit(f"Corrupt sibling manifest {sibling_manifest}: {exc}")
                plans.verify(merged_path.parent.parent, loaded_m)
                manifest = loaded_m
                if "tweets_sha256" in loaded_m:
                    sha_val = loaded_m.get("tweets_sha256")
                    if not isinstance(sha_val, str) or not re.fullmatch(r"[0-9a-f]{64}", sha_val):
                        sys.exit(f"Corrupt sibling manifest {sibling_manifest}: invalid tweets_sha256")
                    expected_sha256 = sha_val
            else:
                if merged_path.name.startswith(("v2_", "m_v2_")):
                    sys.exit("Missing versioned v2 snapshot manifest")
                print(
                    f"[INFO] Historical snapshot {merged_path.name} has no sibling _manifest.json; "
                    f"rendering tweets without current-run metadata",
                    file=sys.stderr,
                )
    else:
        manifest_path = out_dir / "manifest.json"
        merged_path = out_dir / "tweets_merged.json"
        if manifest_path.exists() or manifest_path.is_symlink():
            out_root = out_dir.resolve()
            manifest_resolved = manifest_path.resolve()
            if not manifest_resolved.is_relative_to(out_root) or not manifest_resolved.is_file():
                sys.exit(f"Snapshot check failed: manifest.json missing or outside out_dir: {manifest_path}")
            try:
                loaded_m = json.loads(manifest_resolved.read_text(encoding="utf-8"))
            except Exception as exc:
                sys.exit(f"Snapshot check failed: corrupt manifest.json: {exc}")
            if not isinstance(loaded_m, dict):
                sys.exit("Snapshot check failed: manifest.json must be a JSON object")
            preloaded_tweets, expected_sha256 = _published_tweets(out_dir, loaded_m)
            manifest = loaded_m
            merged_path = out_dir / str(loaded_m["tweets_file"])

    if manifest is not None:
        st = manifest.get("run_status")
        cov = manifest.get("coverage") or {}
        if not args.digest:
            print(plans.describe(manifest))
        if st and st not in ("complete", "empty"):
            inc = cov.get("incomplete_groups") or []
            unsc = cov.get("unscanned_history") or []
            unrec = cov.get("unrecoverable_gap")
            mal = int(cov.get("malformed_records") or 0)
            print(
                f"[WARN] manifest run_status={st} incomplete_groups={inc} "
                f"malformed_records={mal} unscanned_history={len(unsc)} "
                f"unrecoverable_gap={bool(unrec)}",
                file=sys.stderr,
            )

    if preloaded_tweets is not None:
        tweets = preloaded_tweets
    else:
        if not merged_path.exists():
            sys.exit(f"Not found: {merged_path}")
        raw_bytes = merged_path.read_bytes()
        if expected_sha256:
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            if actual_sha != expected_sha256:
                sys.exit(
                    f"Integrity error: {merged_path} sha256={actual_sha[:12]} "
                    f"!= manifest tweets_sha256={expected_sha256[:12]}"
                )
        tweets = json.loads(raw_bytes.decode("utf-8"))
    article_root = out_dir
    if args.snapshot:
        snapshot = merged_path.resolve()
        article_root = snapshot.parent.parent if snapshot.parent.name == "runs" else snapshot.parent
    article_post_id = getattr(args, "article", None)
    if article_post_id is not None:
        if not isinstance(tweets, list):
            sys.exit("Cannot read article: invalid snapshot rows")
        if not is_valid_numeric_id(article_post_id):
            sys.exit("Invalid --article: expected a numeric post ID")
        if not expected_sha256 or not manifest or manifest.get("profile") != profile["name"]:
            sys.exit("Cannot read article: snapshot lacks matching integrity metadata")
        if not merged_path.resolve().is_relative_to(article_root.resolve()):
            sys.exit("Cannot read article: snapshot outside report directory")
        tweet = next((t for t in tweets if isinstance(t, dict) and t.get("id") == article_post_id), None)
        article = xurl_fx.read_article(article_root, tweet) if tweet else None
        if not article:
            sys.exit(f"No verified article available for post {article_post_id}")
        content = xurl_fx.display_text(article["title"]) + "\n\n" + xurl_fx.display_text(article["text"]) + "\n"
        if args.out:
            atomic_write_text(Path(args.out), content)
        else:
            sys.stdout.write(content)
        return

    # Parse window timestamps from manifest (if available) for window_bucket fallback
    m_cutoff_dt: dt.datetime | None = None
    m_start_dt: dt.datetime | None = None
    m_prev_dt: dt.datetime | None = None
    if isinstance(manifest, dict):
        try:
            if manifest.get("cutoff_bj"):
                m_cutoff_dt = parse_bj_time(str(manifest["cutoff_bj"]))
            if manifest.get("window_start_bj"):
                m_start_dt = parse_bj_time(str(manifest["window_start_bj"]))
            if manifest.get("prev_cutoff_bj"):
                m_prev_dt = parse_bj_time(str(manifest["prev_cutoff_bj"]))
        except Exception:
            pass

    for tw in tweets:
        info = effective_cache.get(str(tw.get("author_id", "")), {})
        if info.get("username"):
            tw["username"] = info["username"]
            tw["name"] = info.get("name", tw.get("name", ""))
            tw["url"] = f"https://x.com/{tw['username']}/status/{tw['id']}"
        if not tw.get("window_bucket"):
            tw["window_bucket"] = classify_window_bucket(
                tw.get("created_at_utc"),
                window_start_dt=m_start_dt,
                cutoff_dt=m_cutoff_dt,
                prev_cutoff_dt=m_prev_dt,
            )

    readonly_hints = _collect_readonly_author_hints(tweets)

    if args.source:
        tweets = [t for t in tweets if args.source in (t.get("sources") or [])]

    def _sort_list(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if args.sort == "engagement":
            return sorted(
                items,
                key=lambda t: (
                    compute_engagement_score(t.get("public_metrics")),
                    str(t.get("created_at_utc") or ""),
                ),
                reverse=True,
            )
        return sorted(items, key=lambda t: t.get("created_at_utc", ""), reverse=True)

    max_chars = 0 if args.digest else args.max_chars
    fold_short = max(0, int(args.fold_short))
    raw_fold_authors = getattr(args, "fold_authors", None) or ""
    fold_authors_set = {
        u.strip().lstrip("@").lower()
        for u in raw_fold_authors.split(",")
        if u.strip().lstrip("@")
    }

    def _should_fold_author(t: dict[str, Any]) -> bool:
        if not fold_authors_set:
            return False
        uname = str(t.get("username") or "").lower()
        if not uname or uname not in fold_authors_set:
            return False
        pm = t.get("public_metrics") or {}
        likes = int(pm.get("like_count") or 0)
        rts = int(pm.get("retweet_count") or 0)
        bms = int(pm.get("bookmark_count") or 0)
        return likes < 20 and rts < 5 and bms < 10

    def _format_tweet(idx: int, t: dict[str, Any]) -> str:
        pm = t.get("public_metrics") or {}
        aid = str(t.get("author_id") or "")
        if t.get("username"):
            who = f"@{t['username']}"
        elif aid in readonly_hints:
            who = f"uid:{aid} (hint:@{readonly_hints[aid]}?)"
        else:
            who = f"uid:{aid}"
        body = xurl_fx.display_text(str(t.get("text", ""))).replace("\n", " ").strip()
        article_suffix = ""
        if xurl_fx.article_id(t):
            article = xurl_fx.read_article(article_root, t)
            if article:
                partial_tag = ""
                if article.get("partial"):
                    issues = [
                        xurl_fx.display_text(str(x)).strip()
                        for x in (article.get("issues") or [])
                        if isinstance(x, str) and xurl_fx.display_text(str(x)).strip()
                    ]
                    issue_str = ",".join(issues) if issues else "unknown"
                    partial_tag = f" [partial: {issue_str}]"
                article_suffix = (
                    f"\n    Article: {xurl_fx.display_text(article['title'])}{partial_tag} | "
                    f"{article_root / 'articles' / (str(t['id']) + '.json')}"
                )
            else:
                article_suffix = "\n    Article: content unavailable"
        if max_chars > 0 and len(body) > max_chars:
            body = body[:max_chars] + "…"
        ts_disp = str(t.get("created_at_bj") or "")[5:16]
        srcs = ",".join(t.get("sources") or [])
        if fold_short > 0 and len(body) <= fold_short:
            return (
                f"{idx:03d} [SHORT] | {ts_disp} | {who} | id={t['id']} | "
                f"{srcs} | {t['url']} | {body}{article_suffix}"
            )
        if _should_fold_author(t):
            excerpt = body[:120] + "…" if len(body) > 120 else body
            return (
                f"{idx:03d} [FOLD] | {ts_disp} | {who} | id={t['id']} | "
                f"{srcs} | {t['url']} | {excerpt}{article_suffix}"
            )
        entry_lines = [
            (
                f"{idx:03d} | {ts_disp} | {who} | "
                f"L:{pm.get('like_count', 0)} RT:{pm.get('retweet_count', 0)} "
                f"Imp:{pm.get('impression_count', 0)} | "
                f"{srcs} | {t['url']}"
            ),
            f"    {body}",
        ]
        tid = str(t.get("id") or "")
        ext_urls: list[str] = []
        for raw_u in t.get("urls") or []:
            if not isinstance(raw_u, str) or not raw_u:
                continue
            info = _extract_status_url_info(raw_u)
            if info is not None and info[1] == tid and info[2]:
                continue
            ext_urls.append(raw_u)
        if ext_urls:
            entry_lines.append(f"    Links: {' | '.join(ext_urls)}")
        refs_disp: list[str] = []
        for r in t.get("referenced_tweets") or []:
            if isinstance(r, dict) and r.get("type") and r.get("id"):
                refs_disp.append(f"{r['type']}:{r['id']}")
        if refs_disp:
            entry_lines.append(f"    Refs: {', '.join(refs_disp)}")
        return xurl_fx.display_text("\n".join(entry_lines)) + article_suffix

    eff_rdate, hint_app, hint_out_dir, hint_cache_file, allow_hint_cmd = (
        _resolve_summary_hint_context(
            profile, args, out_dir, cache_path, merged_path, manifest, report_date
        )
    )

    lines: list[str] = []
    if args.digest:
        lines.append(f"# {profile['title']} Digest ({eff_rdate})")
        if isinstance(manifest, dict):
            cov = manifest.get("coverage") or {}
            cost = manifest.get("cost") or {}
            m_mode = manifest.get("mode") or "unknown"
            omitted_list = list(cov.get("omitted_sources") or [])
            if (
                "collection_plan" not in manifest and m_mode in ("list-only", "bot-only")
                and profile.get("search_groups")
                and not any("active_search_groups_skipped" in str(x) for x in omitted_list)
            ):
                omitted_list.append(
                    f"active_search_groups_skipped(mode={m_mode},groups={len(profile['search_groups'])})"
                )
            lines.append(
                f"Run ID: {manifest.get('run_id') or 'unknown'} | "
                f"Snapshot SHA256: {manifest.get('tweets_sha256') or 'unknown'} | "
                f"App: {manifest.get('app') or 'default'}"
            )
            lines.append(
                f"Status: {manifest.get('run_status')} | Mode: {m_mode} | "
                f"Cutoff: {manifest.get('cutoff_bj')} | "
                f"Window: {manifest.get('window_start_bj')} -> {manifest.get('cutoff_bj')} | "
                f"Prev: {manifest.get('prev_cutoff_bj')}"
            )
            lines.append(
                f"Coverage: incomplete_groups={cov.get('incomplete_groups', [])} | "
                f"malformed_records={cov.get('malformed_records', 0)} | "
                f"unrecoverable_gap={bool(cov.get('unrecoverable_gap'))}"
            )
            lines.append(plans.describe(manifest))
            fx_roster_warn = _fx_hybrid_roster_warning(manifest)
            if fx_roster_warn:
                lines.append(f"Roster warning: {fx_roster_warn}")
            if omitted_list:
                lines.append(f"Omitted sources: {', '.join(str(x) for x in omitted_list)}")
            lines.append(
                f"Est. Cost (UTC dedup): ${float(cost.get('est_cost_dedup_usd', 0.0)):.4f} "
                f"(gross=${float(cost.get('est_cost_gross_usd', 0.0)):.4f}, "
                f"posts={cost.get('dedup_posts_utc_day', 0)}, users={cost.get('dedup_users_utc_day', 0)})"
            )
            m_groups = manifest.get("groups") or []
            if isinstance(m_groups, list) and m_groups:
                lines.append(f"Groups & Queries ({len(m_groups)}):")
                for g in m_groups:
                    if not isinstance(g, dict):
                        continue
                    q_ident = g.get("query_run_id") or g.get("legacy_meta_file") or "fetch"
                    win_s = g.get("start_time") or "-"
                    win_e = g.get("end_time") or "-"
                    coverage_note = ""
                    if "fxtwitter_author_thread_coverage_unverified" in str(g.get("stop_reason") or ""):
                        coverage_note = " | FxTwitter author thread; search coverage unverified"
                    lines.append(
                        f"  - {g.get('tag')} [{q_ident}] status={g.get('status')} "
                        f"raw={g.get('raw_count', 0)} pages={g.get('pages', 0)} "
                        f"has_more={bool(g.get('has_more_token'))} "
                        f"malformed={int(g.get('malformed_count') or 0)} "
                        f"window={win_s}..{win_e}{coverage_note}"
                    )
        src_counts: dict[str, int] = {}
        for t in tweets:
            for s in t.get("sources") or []:
                src_counts[s] = src_counts.get(s, 0) + 1
        src_str = ", ".join(f"{k}={v}" for k, v in sorted(src_counts.items()))
        lines.append(f"Total unique tweets: {len(tweets)} | Sources: {src_str}")

        main_bucket = _sort_list(
            [t for t in tweets if t.get("window_bucket") == "main"]
        )
        gap_bucket = _sort_list(
            [t for t in tweets if t.get("window_bucket") == "gap"]
        )
        post_cut = _sort_list(
            [t for t in tweets if t.get("window_bucket") == "post_cutoff"]
        )
        other = _sort_list(
            [
                t
                for t in tweets
                if t.get("window_bucket") not in ("main", "gap", "post_cutoff")
            ]
        )

        sections = [
            ("当期主窗 (main)", main_bucket),
            ("跨日空档 (gap)", gap_bucket),
            ("截止后新帖 (post_cutoff)", post_cut),
            ("窗外或历史补证 (out_of_window / unknown)", other),
        ]
        counter = 0
        for title, bucket_items in sections:
            if not bucket_items:
                continue
            lines.append(f"\n=== {title} ({len(bucket_items)}) ===")
            for t in bucket_items:
                counter += 1
                lines.append(_format_tweet(counter, t))

        hint = _format_unresolved_hint(
            tweets,
            profile["name"],
            eff_rdate,
            app=hint_app,
            out_dir=hint_out_dir,
            cache_file=hint_cache_file,
            allow_command=allow_hint_cmd,
        )
        if hint:
            lines.append("\n=== Unresolved Authors ===")
            lines.append(hint)
    else:
        sorted_tweets = _sort_list(tweets)
        limit = args.limit if args.limit > 0 else len(sorted_tweets)
        for idx, t in enumerate(sorted_tweets[:limit], 1):
            lines.append(_format_tweet(idx, t))
        hint = _format_unresolved_hint(
            tweets,
            profile["name"],
            eff_rdate,
            app=hint_app,
            out_dir=hint_out_dir,
            cache_file=hint_cache_file,
            allow_command=allow_hint_cmd,
        )
        if hint:
            lines.append(f"\n{hint}")

    output_text = "\n".join(lines) + ("\n" if lines else "")
    if args.out:
        out_path = Path(args.out)
        atomic_write_text(out_path, output_text)
        print(f"Wrote summary ({len(tweets)} tweets) to {out_path}")
    else:
        sys.stdout.write(output_text)


_RESERVED_DIGEST_FILES = frozenset({
    "manifest.json",
    "manifest.partial.json",
    "tweets_merged.json",
    "tweets_merged.partial.json",
    "budget_policy.json",
    "cost_ledger.jsonl",
    "last_failed_run.json",
    ".run.lock",
    ".credits.lock",
    ".ledger.lock",
})
_RESERVED_DIGEST_DIRS = frozenset({
    "runs",
    "pages",
    "articles",
    "credit_runs",
    "fx_runs",
})
_ALLOWED_DIGEST_SUFFIXES = frozenset({".md", ".markdown"})


def _resolve_collect_app(app_arg: str | None) -> str | None:
    if app_arg is not None:
        cleaned = app_arg.strip()
        if not cleaned or cleaned == "default" or not APP_NAME_RE.fullmatch(cleaned):
            sys.exit("Invalid --app value for collect. Provide a non-empty valid app name or omit --app.")
        return cleaned
    env_app = os.environ.get("XURL_APP", "").strip()
    if not env_app:
        return None
    if env_app == "default" or not APP_NAME_RE.fullmatch(env_app):
        sys.exit("Invalid XURL_APP environment variable.")
    return env_app


def _normalize_collect_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    return "list-only" if mode == "bot-only" else mode


def _validate_digest_out(
    digest_path: Path,
    out_dir: Path,
    cache_path: Path,
    *,
    active_profile: dict[str, Any] | None = None,
) -> None:
    target = digest_path.resolve()
    out_root = out_dir.resolve()
    cache_resolved = cache_path.resolve()
    shared_cache = DEFAULT_SHARED_CACHE.resolve()
    shared_dir = shared_cache.parent
    legacy_cache = LEGACY_CRYPTO_CACHE.resolve()
    if target.exists() and target.is_dir():
        sys.exit(f"Invalid --digest-out: {digest_path} is a directory.")
    if target.suffix.lower() not in _ALLOWED_DIGEST_SUFFIXES:
        sys.exit(f"Invalid --digest-out: '{digest_path}' must use a .md or .markdown extension.")
    protected_files = [
        cache_resolved,
        cache_resolved.with_suffix(cache_resolved.suffix + ".lock"),
        shared_cache,
        legacy_cache,
        shared_dir / ".credits.lock",
        shared_dir / ".ledger.lock",
        *(out_root / name for name in _RESERVED_DIGEST_FILES),
    ]
    if target.exists():
        for pf in protected_files:
            if pf.exists():
                try:
                    if os.path.samefile(target, pf):
                        sys.exit(f"Invalid --digest-out: refuses to overwrite protected file ({digest_path}).")
                except OSError:
                    pass
    if (
        target in protected_files
        or (shared_dir != out_root and target.is_relative_to(shared_dir))
    ):
        sys.exit(f"Invalid --digest-out: refuses to overwrite cache/shared state ({digest_path}).")
    if target.is_relative_to(out_root):
        rel = target.relative_to(out_root)
        if not rel.parts:
            sys.exit(f"Invalid --digest-out: cannot overwrite output directory ({digest_path}).")
        if len(rel.parts) == 1 and rel.parts[0].lower() in _RESERVED_DIGEST_FILES:
            sys.exit(f"Invalid --digest-out: refuses to overwrite reserved artifact '{rel.parts[0]}'.")
        if rel.parts[0].lower() in _RESERVED_DIGEST_DIRS:
            sys.exit(f"Invalid --digest-out: refuses to write inside internal directory '{rel.parts[0]}/'.")
    _, all_work_roots = _collect_profile_inventory(
        active_profile=active_profile,
        data_root=DATA_ROOT,
        strict=True,
    )
    for w_root in all_work_roots:
        if target.is_relative_to(w_root):
            w_rel = target.relative_to(w_root)
            if len(w_rel.parts) >= 2 and w_rel.parts[1].lower() in _RESERVED_DIGEST_DIRS:
                sys.exit(f"Invalid --digest-out: refuses to write inside profile internal directory '{w_rel.parts[1]}/'.")
            if len(w_rel.parts) == 2 and w_rel.parts[1].lower() in _RESERVED_DIGEST_FILES:
                sys.exit(f"Invalid --digest-out: refuses to overwrite profile reserved artifact '{w_rel.parts[1]}'.")


def _check_reuse_compatibility(
    existing_manifest: dict[str, Any],
    args: argparse.Namespace,
    cutoff: dt.datetime | None,
    cutoff_str: str | None,
) -> None:
    mismatches: list[str] = []
    if args.cutoff and cutoff is not None:
        existing_cutoff = parse_bj_time(str(existing_manifest["cutoff_bj"]))
        if existing_cutoff != cutoff:
            mismatches.append(
                f"cutoff mismatch (existing={existing_manifest.get('cutoff_bj')}, requested={cutoff_str})"
            )
    if args.mode is not None:
        req_mode = _normalize_collect_mode(args.mode)
        ext_mode = _normalize_collect_mode(existing_manifest.get("mode"))
        if ext_mode != req_mode:
            mismatches.append(
                f"mode mismatch (existing={existing_manifest.get('mode')}, requested={args.mode})"
            )
    if args.prev_cutoff:
        req_prev = parse_bj_time(args.prev_cutoff)
        raw_ext_prev = existing_manifest.get("prev_cutoff_bj")
        ext_prev = parse_bj_time(str(raw_ext_prev)) if raw_ext_prev else None
        if ext_prev != req_prev:
            mismatches.append(
                f"prev_cutoff mismatch (existing={raw_ext_prev}, requested={req_prev.strftime('%Y-%m-%d %H:%M:%S')})"
            )
    req_backend = getattr(args, "list_backend", None)
    if req_backend is not None:
        ext_backend = str(existing_manifest.get("list_backend") or "xurl")
        if ext_backend != req_backend:
            mismatches.append(
                f"list_backend mismatch (existing={ext_backend}, requested={req_backend})"
            )
    req_roster_raw = getattr(args, "roster_file", None)
    if req_roster_raw:
        req_roster = Path(req_roster_raw)
        if not req_roster.is_absolute():
            req_roster = (PROJECT_ROOT / req_roster).resolve()
        ext_fx = existing_manifest.get("fx_hybrid") or {}
        ext_roster_name = ext_fx.get("roster_file")
        ext_roster_sha = ext_fx.get("roster_sha256")
        if ext_roster_name != req_roster.name:
            mismatches.append(
                f"roster_file mismatch (existing={ext_roster_name}, requested={req_roster.name})"
            )
        elif not req_roster.is_file():
            mismatches.append(
                f"requested --roster-file does not exist or is not a file: {req_roster}"
            )
        elif not isinstance(ext_roster_sha, str) or not ext_roster_sha.strip():
            mismatches.append(
                "existing manifest lacks fx_hybrid.roster_sha256; cannot verify explicit --roster-file"
            )
        else:
            req_sha = hashlib.sha256(req_roster.read_bytes()).hexdigest()
            if ext_roster_sha != req_sha:
                mismatches.append(
                    f"roster_sha256 mismatch (existing={str(ext_roster_sha)[:12]}, requested={req_sha[:12]})"
                )
    if args.extra_query:
        mismatches.append("--extra-query cannot be satisfied by snapshot reuse")
    if args.group3_query:
        mismatches.append("--group3-query cannot be satisfied by snapshot reuse")
    if mismatches:
        sys.exit(
            "Existing snapshot does not match requested collection parameters: "
            + "; ".join(mismatches)
            + ". Omit --reuse-existing/--offline-only to fetch a new snapshot or adjust flags. No X request sent."
        )


def _pinned_snapshot_path(out_dir: Path, manifest: dict[str, Any]) -> str | None:
    tf_rel = manifest.get("tweets_file")
    if not isinstance(tf_rel, str) or not tf_rel:
        return None
    pinned = (out_dir / tf_rel).resolve()
    if not pinned.is_relative_to(out_dir.resolve()) or not pinned.is_file():
        return None
    if pinned.name.endswith("_tweets.json"):
        sibling = pinned.with_name(pinned.name[: -len("_tweets.json")] + "_manifest.json")
        if sibling.is_file():
            return str(pinned)
    return None


def cmd_collect(profile: dict[str, Any], args: argparse.Namespace) -> None:
    """Pure-script Stage 1 collector: fetch 24h snapshot (or reuse/verify offline) + render digest.md."""
    validate_auth_args(args.auth, args.username)
    effective_app = _resolve_collect_app(args.app)
    if args.date and not DATE_STR_RE.fullmatch(args.date):
        sys.exit(f"Invalid --date '{args.date}': expected YYYY-MM-DD")
    now_bj = _now_bj()
    cutoff: dt.datetime | None = None
    cutoff_str: str | None = None
    if args.cutoff:
        cutoff = parse_bj_time(args.cutoff)
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        report_date = cutoff.strftime("%Y-%m-%d")
        if args.date and args.date != report_date:
            sys.exit(f"Conflicting --date ({args.date}) and --cutoff date ({report_date}).")
    elif args.offline_only:
        report_date = args.date or now_bj.strftime("%Y-%m-%d")
    else:
        if args.date:
            sys.exit("--date without --cutoff is only supported with --offline-only; use --cutoff to fetch a specific date.")
        cutoff = now_bj - dt.timedelta(seconds=20)
        cutoff_str = cutoff.strftime("%Y-%m-%d %H:%M:%S")
        report_date = cutoff.strftime("%Y-%m-%d")

    out_dir, cache_path = resolve_paths(profile, args, report_date)
    digest_path = Path(args.digest_out) if args.digest_out else (out_dir / "digest.md")
    if not args.skip_digest:
        _validate_digest_out(digest_path, out_dir, cache_path, active_profile=profile)

    reused = False
    active_manifest: dict[str, Any] | None = None
    active_tweets: list[dict[str, Any]] = []
    if args.offline_only or args.reuse_existing:
        existing_manifest, existing_tweets = _load_verified_snapshot_rows(out_dir, profile, report_date)
        if existing_manifest is not None:
            _check_reuse_compatibility(existing_manifest, args, cutoff, cutoff_str)
            reused = True
            active_manifest, active_tweets = existing_manifest, existing_tweets
            if args.dry_run:
                print(
                    f"[DRY-RUN] Would reuse verified existing snapshot for "
                    f"{profile['name']} {report_date} "
                    f"(run_id={existing_manifest.get('run_id')}, "
                    f"cutoff={existing_manifest.get('cutoff_bj')}, "
                    f"status={existing_manifest.get('run_status')}, "
                    f"tweets={len(existing_tweets)}, 0 X requests)."
                )
                return
        elif args.offline_only:
            sys.exit(
                f"No verified snapshot found in {out_dir} for {profile['name']} {report_date} "
                f"(--offline-only refuses to run fetch; 0 X requests sent)."
            )

    if not reused:
        fetch_args = argparse.Namespace(**vars(args))
        fetch_args.app = effective_app
        fetch_args.cutoff = cutoff_str
        cmd_fetch(profile, fetch_args)
        if args.dry_run:
            return
        active_manifest, active_tweets = _load_verified_snapshot_rows(out_dir, profile, report_date)

    if active_manifest is None:
        sys.exit(f"Expected verified manifest.json in {out_dir} after collect.")
    active_count = len(active_tweets)

    if args.no_fold_authors:
        fold_authors = None
    elif args.fold_authors is not None:
        fold_authors = args.fold_authors
    else:
        fold_authors = profile.get("default_fold_authors")

    if not args.skip_digest:
        summary_args = argparse.Namespace(
            date=report_date,
            out_dir=str(out_dir),
            cache_file=args.cache_file,
            snapshot=None,
            article=None,
            source=None,
            sort=args.sort,
            limit=100,
            max_chars=320,
            digest=True,
            fold_short=args.fold_short,
            fold_authors=fold_authors,
            out=str(digest_path),
            no_seed_local=args.no_seed_local,
        )
        cmd_summary(
            profile,
            summary_args,
            verified_manifest=active_manifest,
            verified_tweets=active_tweets,
        )

    articles_dir = out_dir / "articles"
    article_count = sum(1 for p in articles_dir.glob("*.json") if p.is_file()) if articles_dir.is_dir() else 0
    cost_info = active_manifest.get("cost") or {}
    est_dedup = float(cost_info.get("est_cost_dedup_usd", 0.0))
    run_status = active_manifest.get("run_status")
    cov = active_manifest.get("coverage") or {}
    digest_label = "(skipped)" if args.skip_digest else (
        f"{digest_path} (fold_authors={fold_authors})" if fold_authors else str(digest_path)
    )
    x_calls_label = "0 (reused existing snapshot)" if reused else "fetched (see 'cost' for credits reconciliation)"
    print(
        f"\n=== Collect Ready (profile={profile['name']}, date={report_date}, "
        f"reused={'true' if reused else 'false'}) ==="
    )
    print(f"Run ID               : {active_manifest.get('run_id')}")
    print(f"Snapshot SHA256      : {active_manifest.get('tweets_sha256')}")
    print(f"App                  : {active_manifest.get('app') or 'default'}")
    print(f"Run status           : {run_status}")
    print(plans.describe(active_manifest))
    if run_status and run_status not in ("complete", "empty"):
        print(
            f"Coverage warning     : partial snapshot (incomplete_groups={cov.get('incomplete_groups', [])}, "
            f"unrecoverable_gap={bool(cov.get('unrecoverable_gap'))}); disclose gaps in brief"
        )
    fx_roster_warn = _fx_hybrid_roster_warning(active_manifest)
    if fx_roster_warn:
        print(f"Roster warning       : {fx_roster_warn}")
    print(f"Cutoff (BJ)          : {active_manifest.get('cutoff_bj')}")
    print(f"Window (BJ)          : {active_manifest.get('window_start_bj')} -> {active_manifest.get('cutoff_bj')}")
    print(f"Unique tweets        : {active_count}")
    print(f"Manifest             : {out_dir / 'manifest.json'}")
    print(f"Digest               : {digest_label}")
    print(f"Articles dir         : {articles_dir} ({article_count} files)")
    print(f"This run X requests  : {x_calls_label}")
    print(f"Snapshot est. cost   : ${est_dedup:.4f} (cumulative UTC-dedup est.; not Credits delta)")


def cmd_register_billing_root(args: argparse.Namespace) -> None:
    top_dr = getattr(args, "data_root", None)
    sub_dr = getattr(args, "reg_data_root", None)
    if top_dr is not None and sub_dr is not None:
        r_top = xwire_config.resolve_data_root(top_dr)
        r_sub = xwire_config.resolve_data_root(sub_dr)
        if r_top != r_sub:
            sys.exit(
                f"register-billing-root failed: conflicting --data-root values "
                f"(top-level={r_top} != subcommand={r_sub})"
            )
        target_data_root = r_top
    else:
        target_data_root = xwire_config.resolve_data_root(sub_dr if sub_dr is not None else top_dr)
    try:
        res = xwire_config.register_billing_root(
            args.app,
            target_data_root,
            project_root=PROJECT_ROOT,
            force=bool(getattr(args, "force", False)),
        )
    except xwire_config.ConfigError as exc:
        sys.exit(f"register-billing-root failed: {exc}")
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_migrate_author_cache(args: argparse.Namespace) -> None:
    sources = [Path(s).expanduser() for s in (args.from_paths or [])]
    if not sources:
        sources = [
            WIKI_ROOT / "tmp" / "crypto-daily-xurl" / "author_cache.json",
            WIKI_ROOT / "tmp" / "xurl-daily" / "author_cache.json",
        ]
        sources = [s for s in sources if s.exists()]
    if not sources:
        sys.exit("No source author_cache.json files found to migrate (pass --from <path>).")

    target_path = Path(args.to_path).expanduser() if args.to_path else DEFAULT_SHARED_CACHE
    combined_updates: dict[str, dict[str, str]] = {}
    source_reports: list[dict[str, Any]] = []

    for src_path in sources:
        if not src_path.exists() or not src_path.is_file():
            sys.exit(f"Migration source file not found: {src_path}")
        raw_text = src_path.read_text(encoding="utf-8")
        try:
            doc = json.loads(raw_text)
        except Exception as exc:
            sys.exit(f"Failed to parse JSON in migration source {src_path}: {exc}")
        if not isinstance(doc, dict):
            sys.exit(f"Migration source {src_path} must be a JSON object mapping author_id -> entry.")

        valid_in_file = 0
        invalid_in_file = 0
        for aid, entry in doc.items():
            if not is_valid_numeric_id(aid) or not isinstance(entry, dict):
                invalid_in_file += 1
                continue
            uname = str(entry.get("username") or "").strip().lstrip("@")
            if not USERNAME_RE.fullmatch(uname):
                invalid_in_file += 1
                continue
            src_name = str(entry.get("source") or "grok_pack")
            if src_name not in AUTHOR_SOURCE_RANK:
                src_name = "grok_pack"
            updated_at = str(entry.get("updated_at") or "")
            cand = {
                "username": uname,
                "name": str(entry.get("name") or ""),
                "source": src_name,
                "updated_at": updated_at,
            }
            valid_in_file += 1
            prev = combined_updates.get(aid)
            if prev is None:
                combined_updates[aid] = cand
            else:
                action, _ = _decide_author_merge(prev, cand)
                if action in ("upgrade", "update"):
                    if not cand["name"] and prev.get("name"):
                        cand["name"] = str(prev["name"])
                    combined_updates[aid] = cand

        if len(doc) > 0 and valid_in_file == 0:
            sys.exit(
                f"Migration aborted: non-empty source {src_path} yielded 0 valid author entries "
                f"(invalid={invalid_in_file})."
            )
        source_reports.append(
            {
                "source_file": str(src_path),
                "raw_entries": len(doc),
                "valid_entries": valid_in_file,
                "invalid_entries": invalid_in_file,
            }
        )

    if args.dry_run:
        existing = load_author_cache(target_path) if target_path.exists() else {}
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "target_cache": str(target_path),
                    "existing_entries": len(existing),
                    "incoming_valid_unique": len(combined_updates),
                    "sources": source_reports,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    merged, stats = merge_author_cache_with_stats(target_path, combined_updates)
    print(
        json.dumps(
            {
                "dry_run": False,
                "target_cache": str(target_path),
                "total_entries": len(merged),
                "stats": stats,
                "sources": source_reports,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def run_self_test() -> None:
    global _IN_SELF_TEST
    _IN_SELF_TEST = True
    try:
        use_fixture_profiles()
        import xurl_daily_tests
        xurl_daily_tests.run_self_test(sys.modules[__name__])
    finally:
        _IN_SELF_TEST = False


def _add_fetch_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--cutoff", help="Beijing cutoff timestamp (default: now)")
    p.add_argument(
        "--prev-cutoff", help="Previous cutoff (default: auto-detect from reports/grok/)"
    )
    p.add_argument("--out-dir", help="Output directory")
    p.add_argument("--cache-file", help="Persistent author_cache.json path")
    p.add_argument(
        "--mode",
        choices=["full", "list-only", "bot-only", "search-only"],
        default=None,
        help="Collection mode (default: profile default — crypto=list-only, ai=full)",
    )
    p.add_argument("--budget-usd", type=float, default=None, help="Estimated USD daily cap")
    p.add_argument(
        "--list-budget-usd",
        type=float,
        default=None,
        help="Estimated USD cap for list phase",
    )
    p.add_argument("--list-max-pages", type=int, default=0, help="Override list max pages")
    p.add_argument(
        "--skip-gap", action="store_true", help="Skip [prev_cutoff, window_start) gap scan"
    )
    p.add_argument(
        "--max-search-results", type=int, default=0, help="Override per-group max_results"
    )
    p.add_argument(
        "--group3-query", help="Override flexible Group 3 query (crypto profile)"
    )
    p.add_argument("--extra-query", action="append", help="Extra ad-hoc recent search query")
    p.add_argument("--resolve-authors", choices=["auto", "all", "none"], default="auto")
    p.add_argument(
        "--author-min-engagement",
        type=int,
        default=0,
        help="Min engagement score to resolve uncached author via API in auto mode (default: 0)",
    )
    p.add_argument(
        "--search-author-min-engagement",
        type=int,
        default=None,
        help="Min engagement score for search-only authors in auto mode (default: inherit --author-min-engagement; enables list-first priority)",
    )
    p.add_argument("--no-seed-local", action="store_true", help="Disable local pack author seeding")
    p.add_argument("--app", help="xurl --app override (collect also falls back to XURL_APP env var)")
    p.add_argument("--auth", choices=["app", "oauth2", "oauth1"], help="xurl --auth override")
    p.add_argument("--username", help="xurl --username (only valid with --auth oauth2)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-fx", action="store_true", help="Disable FxTwitter requests and cache entries")
    p.add_argument(
        "--list-backend",
        choices=["xurl", "fx-hybrid"],
        default="xurl",
        help="List collection backend: xurl (default paid list:<id>) or fx-hybrid (free FxTwitter timelines + xurl fallback)",
    )
    p.add_argument(
        "--roster-file",
        help="Override roster file (.json or .md) for --list-backend fx-hybrid",
    )
    p.add_argument(
        "--allow-partial-roster",
        action="store_true",
        help="Allow --list-backend fx-hybrid with partial_seed/unknown roster (marks run partial)",
    )
    p.add_argument(
        "--fx-max-fallback-handles",
        type=int,
        default=None,
        help="Max failed/truncated handles allowed to fall back to paid xurl in fx-hybrid (0 disables paid fallback)",
    )


def build_parser(default_profile: str = "crypto") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Unified reusable xurl collector for Crypto & AI Daily Briefs",
        epilog="XURL_BIN overrides executable discovery. XURL_APP provides default --app for collect. "
               "Optional XURL_APP_UTC_BUDGET_USD requires consistent configuration across both profiles, "
               "standard directories and named app. Use merge to reuse an existing cutoff. Cost includes "
               "offline estimates and credit reconciliation. XURL_CREDIT_LOCK_TIMEOUT sets maximum wait "
               "for the shared payer lock (default 600s). XURL_LOW_BALANCE_USD sets low-balance alert "
               "threshold in USD (default 10.0; 0 disables)."
    )
    parser.add_argument(
        "--profile",
        default=default_profile,
        help=f"Daily brief profile name matching profiles/<name>.yaml (default: {default_profile})",
    )
    parser.add_argument(
        "--profile-file",
        help="Explicit path to a profile YAML file (overrides profiles/<profile>.yaml)",
    )
    parser.add_argument(
        "--data-root",
        help="Override DATA_ROOT (default: XWIRE_DATA_ROOT or <repo>/data)",
    )
    parser.add_argument(
        "--wiki-root",
        help="Override WIKI_ROOT (default: XWIRE_WIKI_ROOT or Obsidian Wiki path)",
    )
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit self-test")
    sub = parser.add_subparsers(dest="cmd")

    p_fetch = sub.add_parser("fetch", help="Fetch list + active search groups for a daily window")
    _add_fetch_args(p_fetch)

    p_collect = sub.add_parser(
        "collect",
        help="One-shot pure-script Stage 1: fetch 24h window (or reuse/verify offline) and render digest.md",
    )
    _add_fetch_args(p_collect)
    p_collect.add_argument(
        "--date",
        help="Report date folder (YYYY-MM-DD); allowed with --offline-only (or matching --cutoff date)",
    )
    p_collect.add_argument(
        "--offline-only",
        action="store_true",
        help="Strictly offline verify & refresh digest.md from existing verified snapshot (never calls fetch; exits non-zero if missing)",
    )
    p_collect.add_argument(
        "--reuse-existing",
        action="store_true",
        help="Reuse an existing verified snapshot if compatible (0 X requests) and refresh digest.md; fetches if missing",
    )
    p_collect.add_argument(
        "--digest-out",
        help="Custom path for rendered digest output (default: <out_dir>/digest.md)",
    )
    p_collect.add_argument(
        "--skip-digest",
        action="store_true",
        help="Skip rendering digest.md after fetch/reuse",
    )
    p_collect.add_argument("--sort", choices=["time", "engagement"], default="engagement")
    p_collect.add_argument(
        "--fold-short",
        type=int,
        default=0,
        help="Compact single-line format for posts with text length <= N in digest",
    )
    p_collect.add_argument(
        "--fold-authors",
        default=None,
        help="Override profile default --fold-authors for digest (configured in profiles/<name>.yaml)",
    )
    p_collect.add_argument(
        "--no-fold-authors",
        action="store_true",
        help="Disable profile default --fold-authors when rendering digest",
    )

    p_q = sub.add_parser("query", help="Run a single ad-hoc search or tweet ID lookup")
    p_q.add_argument("--tag", required=True)
    p_q.add_argument("--query", default="")
    p_q.add_argument("--tweet-ids", help="Comma-separated tweet IDs for /2/tweets lookup")
    p_q.add_argument("--date", help="Report date folder (YYYY-MM-DD)")
    p_q.add_argument("--out-dir")
    p_q.add_argument("--cache-file")
    p_q.add_argument("--start-time")
    p_q.add_argument("--end-time")
    p_q.add_argument("--hours", type=int, default=24)
    p_q.add_argument("--max-results", type=int, default=15)
    p_q.add_argument("--max-pages", type=int, default=1)
    p_q.add_argument("--sort-order")
    p_q.add_argument(
        "--budget-usd",
        type=float,
        default=None,
        help="Single-call estimated USD cap override (default: inherit budget_policy/manifest)",
    )
    p_q.add_argument(
        "--max-chars",
        type=int,
        default=0,
        help="Max characters per tweet in stdout output (0 = full text, default: 0)",
    )
    p_q.add_argument("--no-seed-local", action="store_true", help="Disable local pack author seeding")
    p_q.add_argument(
        "--app",
        help="xurl --app override (omitting inherits manifest.json app when profile & report_date match)",
    )
    p_q.add_argument("--auth", choices=["app", "oauth2", "oauth1"])
    p_q.add_argument("--username")
    p_q.add_argument("--no-fx", action="store_true", help="Disable FxTwitter requests and cache entries")

    p_m = sub.add_parser(
        "merge", help="Merge baseline fetch + matched hotspot queries into versioned snapshot (0 API cost)"
    )
    p_m.add_argument("--date", help="Report date folder (YYYY-MM-DD)")
    p_m.add_argument("--out-dir")
    p_m.add_argument("--cache-file")
    p_m.add_argument(
        "--adopt-query-run-id",
        action="append",
        help="Explicitly adopt a query_run_id from another baseline/no-baseline run",
    )
    p_m.add_argument(
        "--adopt-legacy-queries",
        action="store_true",
        help="Explicitly adopt all non-reserved legacy pages/*_meta.json files",
    )
    p_m.add_argument("--no-seed-local", action="store_true", help="Disable local pack author seeding")

    p_seed = sub.add_parser(
        "seed-authors", help="Pre-seed shared author_cache.json from local grok packs (0 API cost)"
    )
    p_seed.add_argument("--cache-file", help="Target author_cache.json path")
    p_seed.add_argument(
        "--from-file", action="append", help="Additional JSON file(s) with tweets/users/members"
    )
    p_seed.add_argument(
        "--no-default-packs",
        action="store_true",
        help="Skip scanning tmp/grok-crypto and tmp/grok-ai",
    )

    p_u = sub.add_parser("lookup-users", help="Resolve specific author_ids and update cache")
    p_u.add_argument("--user-ids", required=True, help="Comma-separated author IDs")
    p_u.add_argument("--date")
    p_u.add_argument("--out-dir")
    p_u.add_argument("--cache-file")
    p_u.add_argument("--budget-usd", type=float, default=None)
    p_u.add_argument(
        "--app",
        help="xurl --app override (omitting inherits manifest.json app when profile & report_date match)",
    )
    p_u.add_argument("--auth", choices=["app", "oauth2", "oauth1"])
    p_u.add_argument("--username")

    p_c = sub.add_parser("cost", help="Print API cost summary for a date")
    p_c.add_argument("--date")
    p_c.add_argument(
        "--utc-day", help="Target UTC day (YYYY-MM-DD) for --all-profiles billing scope"
    )
    p_c.add_argument("--out-dir")
    p_c.add_argument(
        "--all-profiles",
        action="store_true",
        help="Combine cost ledgers across all profiles with app+UTC-day deduplication",
    )
    p_c.add_argument(
        "--low-balance-usd",
        type=float,
        default=None,
        help="Override XURL_LOW_BALANCE_USD alert threshold in USD (0 disables)",
    )

    p_s = sub.add_parser("summary", help="Print readable digest of merged tweets (strictly read-only)")
    p_s.add_argument("--date")
    p_s.add_argument("--out-dir")
    p_s.add_argument("--cache-file")
    p_s.add_argument("--snapshot", help="Path to a specific historical runs/*_tweets.json snapshot")
    p_s.add_argument("--article", help="Read verified article text for a post ID offline")
    p_a = sub.add_parser("fetch-articles", help="Fill X Article gaps in a verified published report (free)")
    p_a.add_argument("--date")
    p_a.add_argument("--out-dir")
    p_s.add_argument("--source", help="Filter by source tag")
    p_s.add_argument("--sort", choices=["time", "engagement"], default="engagement")
    p_s.add_argument("--limit", type=int, default=100)
    p_s.add_argument("--max-chars", type=int, default=320)
    p_s.add_argument(
        "--digest",
        action="store_true",
        help="Render full structured digest (no limit/text truncation, grouped by window_bucket)",
    )
    p_s.add_argument(
        "--fold-short",
        type=int,
        default=0,
        help="Compact single-line format for posts with text length <= N (retains ID/time/author/URL)",
    )
    p_s.add_argument(
        "--fold-authors",
        help="Comma-separated handles to fold into compact single-line [FOLD] when like<20, rt<5, bookmark<10 (AI-4 rule)",
    )
    p_s.add_argument("--out", help="Write summary output atomically to file")
    p_s.add_argument("--no-seed-local", action="store_true", help="Disable in-memory local pack enrichment")

    p_reg = sub.add_parser(
        "register-billing-root",
        help="Bind an X API --app name to its canonical DATA_ROOT in .xwire-billing-roots.json",
    )
    p_reg.add_argument("--app", required=True, help="Explicit non-default X API app name")
    p_reg.add_argument("--data-root", dest="reg_data_root", default=None, help="Canonical DATA_ROOT path to bind")
    p_reg.add_argument("--force", action="store_true", help="Overwrite an existing binding")

    p_mig = sub.add_parser(
        "migrate-author-cache",
        help="Safely merge legacy author_cache.json files into DATA_ROOT/xurl-daily/author_cache.json",
    )
    p_mig.add_argument(
        "--from",
        dest="from_paths",
        action="append",
        help="Legacy author_cache.json path(s) to migrate (repeatable)",
    )
    p_mig.add_argument("--to", dest="to_path", help="Destination author_cache.json path")
    p_mig.add_argument("--dry-run", action="store_true", help="Inspect migration without writing")

    return parser


def main(argv: list[str] | None = None, default_profile: str = "crypto") -> None:
    parser = build_parser(default_profile=default_profile)
    args = parser.parse_args(argv)
    if args.self_test:
        run_self_test()
        return
    if getattr(args, "data_root", None) or getattr(args, "wiki_root", None):
        _configure_roots(
            data_root=getattr(args, "data_root", None),
            wiki_root=getattr(args, "wiki_root", None),
        )
    if args.cmd == "register-billing-root":
        cmd_register_billing_root(args)
        return
    if args.cmd == "migrate-author-cache":
        cmd_migrate_author_cache(args)
        return
    profile = get_profile(
        args.profile,
        profile_file=getattr(args, "profile_file", None),
        data_root=getattr(args, "data_root", None),
        wiki_root=getattr(args, "wiki_root", None),
    )
    if args.cmd == "fetch":
        cmd_fetch(profile, args)
    elif args.cmd == "collect":
        cmd_collect(profile, args)
    elif args.cmd == "query":
        cmd_query(profile, args)
    elif args.cmd == "merge":
        cmd_merge(profile, args)
    elif args.cmd == "seed-authors":
        cmd_seed_authors(profile, args)
    elif args.cmd == "lookup-users":
        cmd_lookup_users(profile, args)
    elif args.cmd == "cost":
        cmd_cost(profile, args)
    elif args.cmd == "summary":
        cmd_summary(profile, args)
    elif args.cmd == "fetch-articles":
        cmd_fetch_articles(profile, args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()

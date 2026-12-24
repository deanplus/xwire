"""Shared configuration loader, path anchoring, roster parser, and billing-root registry for xwire."""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

try:
    import yaml
except ImportError:
    sys.exit(
        "Missing required dependency: PyYAML.\n"
        "Install it with: python3 -m pip install 'PyYAML>=6.0' "
        "(or pip install -r requirements.txt)"
    )


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATA_ROOT = PROJECT_ROOT / "data"
DEFAULT_WIKI_ROOT = Path("~/Library/Mobile Documents/iCloud~md~obsidian/Documents/Wiki").expanduser()

BILLING_ROOTS_FILE = ".xwire-billing-roots.json"
BILLING_ROOTS_LOCK = ".xwire-billing-roots.lock"

HANDLE_RE = re.compile(r"\A[A-Za-z0-9_]{1,15}\Z")
LIST_ID_RE = re.compile(r"\A[0-9]{1,24}\Z")
TAG_PREFIX_RE = re.compile(r"\A[A-Za-z0-9_-]{1,48}\Z")
PROFILE_NAME_RE = re.compile(r"\A[A-Za-z0-9_-]{1,48}\Z")


class ConfigError(ValueError):
    """Raised when a profile YAML, path anchor, or billing-root invariant is invalid."""


class StrictSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate keys within any mapping."""


def _construct_strict_mapping(
    loader: StrictSafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            present = key in mapping
        except TypeError as exc:
            raise ConfigError(f"Unhashable YAML key: {key!r}") from exc
        if present:
            raise ConfigError(f"Duplicate YAML key detected: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_strict_mapping,
)


def validate_finite_nonneg(value: Any, field_name: str) -> float:
    """Validate finite non-negative float (rejects bool, NaN, Infinity, negative, non-numeric)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{field_name} must be a finite non-negative number, got {value!r}")
    val = float(value)
    if not math.isfinite(val) or val < 0:
        raise ConfigError(f"{field_name} must be a finite non-negative number, got {value!r}")
    return val


def resolve_anchored_path(raw_path: Any, anchor_root: Path, field_name: str) -> Path:
    """Resolve a relative path strictly anchored inside anchor_root (rejects absolute/tilde/.. escape)."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ConfigError(f"{field_name} must be a non-empty relative path string")
    raw = raw_path.strip()
    if raw.startswith("~") or Path(raw).is_absolute():
        raise ConfigError(
            f"{field_name} must be a relative path anchored to {anchor_root}, got {raw!r}"
        )
    anchor_resolved = anchor_root.resolve()
    resolved = (anchor_resolved / raw).resolve()
    if not resolved.is_relative_to(anchor_resolved):
        raise ConfigError(
            f"{field_name} escapes anchor root {anchor_resolved}: {raw!r} -> {resolved}"
        )
    return resolved


def resolve_roots(
    *,
    project_root: Path | None = None,
    data_root_arg: str | Path | None = None,
    wiki_root_arg: str | Path | None = None,
    profile_wiki_root: str | None = None,
) -> tuple[Path, Path, Path]:
    """Resolve (PROJECT_ROOT, DATA_ROOT, WIKI_ROOT) consistently regardless of cwd."""
    proj = (Path(project_root) if project_root is not None else PROJECT_ROOT).resolve()

    raw_data = data_root_arg if data_root_arg is not None else os.environ.get("XWIRE_DATA_ROOT")
    if raw_data is not None and str(raw_data).strip():
        data_p = Path(str(raw_data).strip()).expanduser()
        if not data_p.is_absolute():
            data_p = (proj / data_p)
        data_root = data_p.resolve()
    else:
        data_root = (proj / "data").resolve()

    raw_wiki = wiki_root_arg if wiki_root_arg is not None else os.environ.get("XWIRE_WIKI_ROOT")
    if raw_wiki is None or not str(raw_wiki).strip():
        raw_wiki = profile_wiki_root
    if raw_wiki is not None and str(raw_wiki).strip():
        wiki_p = Path(str(raw_wiki).strip()).expanduser()
        if not wiki_p.is_absolute():
            wiki_p = (proj / wiki_p)
        wiki_root = wiki_p.resolve()
    else:
        wiki_root = DEFAULT_WIKI_ROOT.resolve()

    return proj, data_root, wiki_root


def resolve_data_root(data_root_arg: str | Path | None = None, *, project_root: Path | None = None) -> Path:
    _, data_root, _ = resolve_roots(project_root=project_root, data_root_arg=data_root_arg)
    return data_root


def resolve_wiki_root(wiki_root_arg: str | Path | None = None, *, project_root: Path | None = None) -> Path:
    _, _, wiki_root = resolve_roots(project_root=project_root, wiki_root_arg=wiki_root_arg)
    return wiki_root


def load_yaml_strict(path: Path) -> dict[str, Any]:
    """Load a YAML file using StrictSafeLoader and require a non-empty mapping root."""
    if not path.exists() or not path.is_file():
        raise ConfigError(f"Profile file not found: {path}")
    raw_text = path.read_text(encoding="utf-8")
    if not raw_text.strip():
        raise ConfigError(f"Profile YAML is empty: {path}")
    try:
        loaded = yaml.load(raw_text, Loader=StrictSafeLoader)
    except ConfigError:
        raise
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML syntax in {path}: {exc}") from exc
    if not isinstance(loaded, dict) or not loaded:
        raise ConfigError(f"Profile YAML root must be a non-empty mapping: {path}")
    return loaded


def _validate_search_groups(groups: Any, field_name: str) -> list[dict[str, Any]]:
    if not isinstance(groups, list):
        raise ConfigError(f"{field_name} must be a list")
    seen_ids: set[str] = set()
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(groups):
        if not isinstance(item, dict):
            raise ConfigError(f"{field_name}[{idx}] must be a mapping")
        gid = item.get("id")
        query = item.get("query")
        if not isinstance(gid, str) or not gid.strip():
            raise ConfigError(f"{field_name}[{idx}].id must be a non-empty string")
        if gid in seen_ids:
            raise ConfigError(f"Duplicate search group id {gid!r} in {field_name}")
        seen_ids.add(gid)
        if not isinstance(query, str) or not query.strip():
            raise ConfigError(f"{field_name}[{idx}].query must be a non-empty string")
        entry = dict(item)
        if "max_results" in entry and entry["max_results"] is not None:
            mr = entry["max_results"]
            if isinstance(mr, bool) or not isinstance(mr, int) or mr < 1:
                raise ConfigError(f"{field_name}[{idx}].max_results must be a positive int")
        validated.append(entry)
    return validated


def validate_profile(
    raw: dict[str, Any],
    *,
    project_root: Path | None = None,
    data_root_arg: str | Path | None = None,
    wiki_root_arg: str | Path | None = None,
) -> dict[str, Any]:
    """Validate 4-layer xwire profile schema and resolve anchored paths."""
    if raw.get("schema_version") != 1:
        raise ConfigError(f"Unsupported or missing schema_version: {raw.get('schema_version')!r}")
    profile_name = raw.get("profile")
    if not isinstance(profile_name, str) or not PROFILE_NAME_RE.fullmatch(profile_name):
        raise ConfigError(f"Invalid profile name: {profile_name!r}")
    for req_str in ("title", "rule_version"):
        if not isinstance(raw.get(req_str), str) or not raw[req_str].strip():
            raise ConfigError(f"Missing or invalid required string field: {req_str}")

    # 1) source_identity
    si = raw.get("source_identity")
    if not isinstance(si, dict):
        raise ConfigError("Missing or invalid 'source_identity' mapping")
    list_id = str(si.get("list_id") or "").strip()
    if not LIST_ID_RE.fullmatch(list_id):
        raise ConfigError(f"source_identity.list_id must be digits, got {si.get('list_id')!r}")
    list_tag_prefix = str(si.get("list_tag_prefix") or "").strip()
    if not TAG_PREFIX_RE.fullmatch(list_tag_prefix):
        raise ConfigError(f"Invalid source_identity.list_tag_prefix: {list_tag_prefix!r}")
    list_filter = str(si.get("list_filter") or "").strip()
    list_label = str(si.get("list_label") or profile_name).strip()

    # 2) paths
    paths_cfg = raw.get("paths")
    if not isinstance(paths_cfg, dict):
        raise ConfigError("Missing or invalid 'paths' mapping")
    proj, data_root, wiki_root = resolve_roots(
        project_root=project_root,
        data_root_arg=data_root_arg,
        wiki_root_arg=wiki_root_arg,
        profile_wiki_root=paths_cfg.get("wiki_root")
        if isinstance(paths_cfg.get("wiki_root"), str)
        else None,
    )
    reports_dir = resolve_anchored_path(
        paths_cfg.get("reports_subdir"), wiki_root, "paths.reports_subdir"
    )
    roster_path = resolve_anchored_path(
        paths_cfg.get("roster_file"), proj, "paths.roster_file"
    )
    grok_pack_dir = resolve_anchored_path(
        paths_cfg.get("grok_pack_subdir"), data_root, "paths.grok_pack_subdir"
    )
    legacy_grok_pack_dir: Path | None = None
    if paths_cfg.get("legacy_grok_pack_subdir"):
        legacy_grok_pack_dir = resolve_anchored_path(
            paths_cfg.get("legacy_grok_pack_subdir"),
            wiki_root,
            "paths.legacy_grok_pack_subdir",
        )

    # 3) xurl
    xurl_cfg = raw.get("xurl")
    if not isinstance(xurl_cfg, dict):
        raise ConfigError("Missing or invalid 'xurl' mapping")
    default_mode = xurl_cfg.get("default_mode", "full")
    if default_mode not in ("full", "list-only", "bot-only", "search-only"):
        raise ConfigError(f"Invalid xurl.default_mode: {default_mode!r}")
    for int_field in ("list_max_pages", "gap_max_pages"):
        iv = xurl_cfg.get(int_field)
        if isinstance(iv, bool) or not isinstance(iv, int) or iv < 1:
            raise ConfigError(f"xurl.{int_field} must be a positive integer, got {iv!r}")
    budget_usd = validate_finite_nonneg(xurl_cfg.get("default_budget_usd"), "xurl.default_budget_usd")
    reserve_usd = validate_finite_nonneg(xurl_cfg.get("search_reserve_usd"), "xurl.search_reserve_usd")
    if reserve_usd > budget_usd + 1e-9:
        raise ConfigError(
            f"xurl.search_reserve_usd ({reserve_usd}) cannot exceed "
            f"xurl.default_budget_usd ({budget_usd})"
        )
    xurl_groups = _validate_search_groups(xurl_cfg.get("search_groups", []), "xurl.search_groups")
    flex_group_id = xurl_cfg.get("flex_group_id")
    if flex_group_id is not None:
        if not isinstance(flex_group_id, str) or flex_group_id not in {g["id"] for g in xurl_groups}:
            raise ConfigError(
                f"xurl.flex_group_id {flex_group_id!r} not found in xurl.search_groups"
            )
    omitted_sources = xurl_cfg.get("omitted_sources", [])
    if not isinstance(omitted_sources, list) or not all(isinstance(s, str) for s in omitted_sources):
        raise ConfigError("xurl.omitted_sources must be a list of strings")

    # 4) grok_box
    box_cfg = raw.get("grok_box")
    if not isinstance(box_cfg, dict):
        raise ConfigError("Missing or invalid 'grok_box' mapping")
    cp = box_cfg.get("collection_policy")
    if not isinstance(cp, dict):
        raise ConfigError("Missing or invalid 'grok_box.collection_policy' mapping")
    if cp.get("allow_paid_x_api") is not False:
        raise ConfigError(
            "grok_box.collection_policy.allow_paid_x_api must be strictly false"
        )
    box_groups = _validate_search_groups(box_cfg.get("search_groups", []), "grok_box.search_groups")
    raw_deps = box_cfg.get("runtime_deps", [])
    if not isinstance(raw_deps, list):
        raise ConfigError("grok_box.runtime_deps must be a list")
    resolved_deps: list[dict[str, Any]] = []
    for idx, dep in enumerate(raw_deps):
        if not isinstance(dep, dict):
            raise ConfigError(f"grok_box.runtime_deps[{idx}] must be a mapping")
        dep_name = dep.get("name")
        if not isinstance(dep_name, str) or not dep_name.strip():
            raise ConfigError(f"grok_box.runtime_deps[{idx}].name is required")
        dep_src = resolve_anchored_path(
            dep.get("source_in_repo"), proj, f"grok_box.runtime_deps[{idx}].source_in_repo"
        )
        dep_copy = dict(dep)
        declared_sha = dep.get("expected_sha256") if "expected_sha256" in dep else dep.get("sha256")
        if declared_sha is not None:
            if not isinstance(declared_sha, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", declared_sha.strip()):
                raise ConfigError(
                    f"grok_box.runtime_deps[{idx}] declared sha256 must be a 64-char hex string"
                )
            dep_copy["declared_sha256"] = declared_sha.strip().lower()
        dep_copy["resolved_source_path"] = str(dep_src)
        resolved_deps.append(dep_copy)

    editorial = box_cfg.get("editorial")
    if not isinstance(editorial, dict):
        raise ConfigError("Missing or invalid 'grok_box.editorial' mapping")

    work_subdir = xurl_cfg.get("work_subdir") or f"{profile_name}-daily-xurl"
    work_root = resolve_anchored_path(work_subdir, data_root, "xurl.work_subdir")

    return {
        "schema_version": 1,
        "profile": profile_name,
        "title": raw["title"].strip(),
        "schedule_hint": str(raw.get("schedule_hint") or "").strip(),
        "rule_version": raw["rule_version"].strip(),
        "source_identity": {
            "list_id": list_id,
            "list_label": list_label,
            "list_tag_prefix": list_tag_prefix,
            "list_filter": list_filter,
            "list_query": f"list:{list_id} {list_filter}".strip(),
        },
        "paths": {
            **paths_cfg,
            "project_root": str(proj),
            "data_root": str(data_root),
            "wiki_root": str(wiki_root),
            "reports_dir": str(reports_dir),
            "roster_path": str(roster_path),
            "grok_pack_dir": str(grok_pack_dir),
            "legacy_grok_pack_dir": str(legacy_grok_pack_dir) if legacy_grok_pack_dir else None,
            "work_root": str(work_root),
        },
        "xurl": {
            **xurl_cfg,
            "default_mode": default_mode,
            "default_budget_usd": budget_usd,
            "search_reserve_usd": reserve_usd,
            "flex_group_id": flex_group_id,
            "omitted_sources": list(omitted_sources),
            "search_groups": xurl_groups,
        },
        "grok_box": {
            **box_cfg,
            "search_groups": box_groups,
            "runtime_deps": resolved_deps,
            "editorial": editorial,
        },
    }


def load_profile(
    name: str | None = None,
    *,
    profile_file: str | Path | None = None,
    project_root: Path | None = None,
    data_root_arg: str | Path | None = None,
    wiki_root_arg: str | Path | None = None,
) -> dict[str, Any]:
    """Load and validate a profile YAML by name or explicit --profile-file (production fail-fast)."""
    proj = (Path(project_root) if project_root is not None else PROJECT_ROOT).resolve()
    if profile_file is not None:
        path = Path(profile_file).expanduser()
        if not path.is_absolute():
            path = (Path.cwd() / path).resolve()
    else:
        if not name or not PROFILE_NAME_RE.fullmatch(name):
            raise ConfigError(f"Invalid profile name: {name!r}")
        path = proj / "profiles" / f"{name}.yaml"
        if not path.exists():
            raise ConfigError(
                f"Local profile config not found: {path}\n"
                f"Copy profiles/example.yaml to profiles/{name}.yaml and fill in your private settings, "
                f"or pass --profile-file <path>."
            )
    raw = load_yaml_strict(path)
    validated = validate_profile(
        raw,
        project_root=proj,
        data_root_arg=data_root_arg,
        wiki_root_arg=wiki_root_arg,
    )
    validated["_source_file"] = str(path.resolve())
    return validated


def to_xurl_profile_dict(validated: dict[str, Any]) -> dict[str, Any]:
    """Convert validated 4-layer profile into the runtime dict consumed by xurl_daily.py."""
    si = validated["source_identity"]
    paths = validated["paths"]
    xcfg = validated["xurl"]
    return {
        "name": validated["profile"],
        "title": validated["title"],
        "default_mode": xcfg["default_mode"],
        "list_id": si["list_id"],
        "list_tag_prefix": si["list_tag_prefix"],
        "list_filter": si["list_filter"],
        "list_max_pages": int(xcfg["list_max_pages"]),
        "gap_max_pages": int(xcfg["gap_max_pages"]),
        "data_root": Path(paths["data_root"]),
        "wiki_root": Path(paths["wiki_root"]),
        "work_root": Path(paths["work_root"]),
        "reports_dir": Path(paths["reports_dir"]),
        "roster_file": Path(paths["roster_path"]),
        "grok_pack_dir": Path(paths["grok_pack_dir"]),
        "legacy_grok_pack_dir": Path(paths["legacy_grok_pack_dir"])
        if paths.get("legacy_grok_pack_dir")
        else None,
        "search_groups": list(xcfg["search_groups"]),
        "default_budget_usd": float(xcfg["default_budget_usd"]),
        "search_reserve_usd": float(xcfg["search_reserve_usd"]),
        "flex_group_id": xcfg.get("flex_group_id"),
        "default_fold_authors": xcfg.get("default_fold_authors"),
        "omitted_sources": list(xcfg.get("omitted_sources") or []),
    }


def build_fixture_profiles(
    *,
    data_root: Path | None = None,
    wiki_root: Path | None = None,
    project_root: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Desensitized fixture profiles ONLY for --self-test and offline unit tests."""
    proj = (project_root or PROJECT_ROOT).resolve()
    droot = (data_root or (proj / "data")).resolve()
    wroot = (wiki_root or DEFAULT_WIKI_ROOT).resolve()

    fixture_crypto_groups = [
        {
            "id": "group1_official_a",
            "label": "Fixture Official A",
            "query": "(from:fixture_chain_a OR from:fixture_chain_b) -is:retweet -is:reply",
            "max_results": 25,
        },
        {
            "id": "group2_official_b",
            "label": "Fixture Official B",
            "query": "(from:fixture_defi_a OR from:fixture_defi_b) -is:retweet -is:reply",
            "max_results": 25,
        },
        {
            "id": "group3_flex",
            "label": "Fixture Flex Group",
            "query": "(from:fixture_infra_a OR from:fixture_infra_b) -is:retweet -is:reply",
            "max_results": 25,
        },
        {
            "id": "group4_reg_pm_rwa",
            "label": "Fixture Reg & RWA",
            "query": "(from:fixture_reg_a OR from:fixture_rwa_a) -is:retweet -is:reply",
            "max_results": 25,
        },
        {
            "id": "group5_arb_en",
            "label": "Fixture Arb EN",
            "query": '(arbitrage OR "funding rate") (perp OR stablecoin) -giveaway -is:retweet',
            "max_results": 25,
        },
        {
            "id": "group6_arb_zh",
            "label": "Fixture Arb ZH",
            "query": "(套利 OR 价差) (稳定币 OR 永续) -抽奖 -is:retweet -is:reply",
            "max_results": 25,
        },
        {
            "id": "group7a_rh_kw",
            "label": "Fixture Special KW",
            "query": '("Fixture Chain" OR "Fixture Token") -airdrop -is:retweet -is:reply',
            "max_results": 25,
            "sort_order": "relevancy",
        },
        {
            "id": "group7b_rh_official",
            "label": "Fixture Special Official",
            "query": "(from:fixture_special_a OR from:fixture_special_b) -is:retweet -is:reply",
            "max_results": 15,
        },
    ]

    fixture_ai_groups = [
        {
            "id": "g1a_tools",
            "label": "Fixture Group 1A (Tools)",
            "query": "(from:fixture_tool_a OR from:fixture_tool_b) -is:retweet -is:reply",
            "max_results": 20,
            "sort_order": "relevancy",
        },
        {
            "id": "g1b_labs",
            "label": "Fixture Group 1B (Labs)",
            "query": "(from:fixture_lab_a OR from:fixture_lab_b) -is:retweet -is:reply",
            "max_results": 40,
            "sort_order": "relevancy",
        },
        {
            "id": "g1c_cn",
            "label": "Fixture Group 1C (CN Labs)",
            "query": "(from:fixture_cn_a OR from:fixture_cn_b) -is:retweet -is:reply",
            "max_results": 20,
            "sort_order": "relevancy",
        },
        {
            "id": "g2_agents",
            "label": "Fixture Group 2 (Agents)",
            "query": '("coding agent" OR MCP) (release OR benchmark) -is:retweet -is:reply',
            "max_results": 20,
            "sort_order": "relevancy",
        },
        {
            "id": "g3_zh",
            "label": "Fixture Group 3 (ZH)",
            "query": "(发布 OR 开源) (大模型 OR Agent) -is:retweet -is:reply",
            "max_results": 20,
            "sort_order": "relevancy",
        },
        {
            "id": "g4_models_infra",
            "label": "Fixture Group 4 (Models & Infra)",
            "query": '(release OR benchmark OR inference) (model OR LLM) -is:retweet -is:reply',
            "max_results": 20,
            "sort_order": "relevancy",
        },
    ]

    return {
        "crypto": {
            "name": "crypto",
            "title": "Crypto Daily Brief (Fixture)",
            "default_mode": "list-only",
            "list_id": "1000000000000000002",
            "list_tag_prefix": "bot",
            "list_filter": "-is:reply -is:retweet",
            "list_max_pages": 15,
            "gap_max_pages": 6,
            "work_root": droot / "crypto-daily-xurl",
            "reports_dir": wroot / "projects" / "crypto" / "reports" / "grok",
            "roster_file": proj / "rosters" / "example.md",
            "grok_pack_dir": droot / "grok-packs" / "crypto",
            "legacy_grok_pack_dir": wroot / "tmp" / "grok-crypto",
            "search_groups": fixture_crypto_groups,
            "default_budget_usd": 4.50,
            "search_reserve_usd": 0.90,
            "flex_group_id": "group3_flex",
            "default_fold_authors": None,
            "omitted_sources": [
                "list_replies_and_retweets(-is:reply -is:retweet)",
                "x_news_search(not_configured_in_script)",
                "bilingual_cause_keyword_followups(manual_via_extra_query)",
            ],
        },
        "ai": {
            "name": "ai",
            "title": "AI Daily Brief (Fixture)",
            "default_mode": "full",
            "list_id": "1000000000000000001",
            "list_tag_prefix": "ai_list",
            "list_filter": "-is:reply -is:retweet",
            "list_max_pages": 10,
            "gap_max_pages": 4,
            "work_root": droot / "ai-daily-xurl",
            "reports_dir": wroot / "projects" / "AI" / "reports" / "grok",
            "roster_file": proj / "rosters" / "example.md",
            "grok_pack_dir": droot / "grok-packs" / "ai",
            "legacy_grok_pack_dir": wroot / "tmp" / "grok-ai",
            "search_groups": fixture_ai_groups,
            "default_budget_usd": 4.50,
            "search_reserve_usd": 0.80,
            "flex_group_id": None,
            "default_fold_authors": "fixture_author_a",
            "omitted_sources": [
                "list_replies_and_retweets(-is:reply -is:retweet)",
                "search_group1_time_backfill(single_relevancy_page_default)",
                "search_groups_2_to_4_pagination(first_page_20_relevancy_only)",
            ],
        },
    }


def _parse_roster_handles_text(raw_text: str, suffix: str, path: Path) -> list[str]:
    handles: list[str] = []
    seen_lower: set[str] = set()

    def _add(cand: Any) -> None:
        if not isinstance(cand, str):
            return
        cleaned = cand.strip().lstrip("@")
        if HANDLE_RE.fullmatch(cleaned) and cleaned.lower() != "i":
            low = cleaned.lower()
            if low not in seen_lower:
                seen_lower.add(low)
                handles.append(cleaned)

    if suffix.lower() == ".json":
        try:
            doc = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Invalid JSON roster {path}: {exc}") from exc
        if isinstance(doc, list):
            for item in doc:
                if isinstance(item, str):
                    _add(item)
                elif isinstance(item, dict):
                    _add(item.get("handle") or item.get("username") or item.get("screen_name"))
        elif isinstance(doc, dict):
            if isinstance(doc.get("handles"), list):
                for item in doc["handles"]:
                    _add(item)
            if isinstance(doc.get("members"), list):
                for item in doc["members"]:
                    if isinstance(item, str):
                        _add(item)
                    elif isinstance(item, dict):
                        _add(item.get("handle") or item.get("username") or item.get("screen_name"))
        else:
            raise ConfigError(f"Unsupported JSON roster structure in {path}")
        return handles

    # Markdown roster parsing: prefer table rows `| [@handle](...) |` or `| @handle |`
    # (skipping literal header cell `@handle`), fallback to `from:<handle>` or bullet `- @handle`.
    table_matches = re.findall(
        r"^\|\s*(?:\[@([A-Za-z0-9_]{1,15})\]\([^)]+\)|@([A-Za-z0-9_]{1,15}))\s*\|",
        raw_text,
        flags=re.MULTILINE,
    )
    if table_matches:
        for h1, h2 in table_matches:
            cand = h1 or h2
            if cand.lower() == "handle":
                continue
            _add(cand)
        return handles

    for h in re.findall(r"(?i)\bfrom:([A-Za-z0-9_]{1,15})\b", raw_text):
        _add(h)
    for h in re.findall(r"(?m)^\s*[-*]\s+@([A-Za-z0-9_]{1,15})\b", raw_text):
        _add(h)
    return handles


def load_roster_handles_with_sha256(path: Path | str) -> tuple[list[str], str]:
    """Single-read roster loader returning (unique valid handles, raw file SHA-256)."""
    path = Path(path)
    if not path.exists() or not path.is_file():
        raise ConfigError(f"Roster file not found: {path}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"Unable to read roster file {path}: {exc}") from exc
    digest = hashlib.sha256(raw_bytes).hexdigest()
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"Roster file {path} is not valid UTF-8: {exc}") from exc
    handles = _parse_roster_handles_text(raw_text, path.suffix, path)
    return handles, digest


def load_roster_handles(path: Path | str) -> list[str]:
    """Load unique valid X handles from a structured JSON or Markdown roster file."""
    handles, _ = load_roster_handles_with_sha256(path)
    return handles


def export_roster_json(
    source_md: Path | str,
    target_json: Path | str,
    *,
    profile: str,
    list_id: str | None = None,
    list_label: str = "",
) -> dict[str, Any]:
    """Parse a Markdown roster and export a structured JSON snapshot atomically."""
    source_md = Path(source_md)
    target_json = Path(target_json)
    handles = load_roster_handles(source_md)
    doc = {
        "schema_version": 1,
        "profile": profile,
        "list_id": list_id,
        "list_label": list_label,
        "source_file": source_md.name,
        "exported_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "count": len(handles),
        "handles": handles,
    }
    target_json.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_json.name}.", dir=str(target_json.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_json)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return doc


def _billing_registry_paths(project_root: Path | None = None) -> tuple[Path, Path]:
    proj = (project_root or PROJECT_ROOT).resolve()
    return proj / BILLING_ROOTS_FILE, proj / BILLING_ROOTS_LOCK


def read_billing_roots(project_root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Read the independent billing-root registry anchored at PROJECT_ROOT."""
    reg_path, _ = _billing_registry_paths(project_root)
    if not reg_path.exists():
        return {}
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ConfigError(f"Corrupt billing roots registry {reg_path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("apps"), dict):
        raise ConfigError(f"Invalid billing roots registry structure in {reg_path}")
    return data["apps"]


def register_billing_root(
    app: str,
    data_root: Path,
    *,
    project_root: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Bind a paid X API app name to one canonical DATA_ROOT under an exclusive file lock."""
    if not isinstance(app, str) or not app.strip() or app.strip() == "default":
        raise ConfigError("register-billing-root requires an explicit non-default --app name")
    clean_app = app.strip()
    canonical = data_root.expanduser().resolve()
    reg_path, lock_path = _billing_registry_paths(project_root)
    reg_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            apps: dict[str, Any] = {}
            if reg_path.exists():
                raw = json.loads(reg_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or not isinstance(raw.get("apps"), dict):
                    raise ConfigError(f"Invalid billing roots registry: {reg_path}")
                apps = dict(raw["apps"])
            existing = apps.get(clean_app)
            if (
                isinstance(existing, dict)
                and existing.get("canonical_data_root")
                and Path(existing["canonical_data_root"]).resolve() != canonical
                and not force
            ):
                raise ConfigError(
                    f"App {clean_app!r} is already bound to canonical_data_root="
                    f"{existing['canonical_data_root']} (pass --force to rebind intentionally)"
                )
            entry = {
                "canonical_data_root": str(canonical),
                "registered_at_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            apps[clean_app] = entry
            doc = {"schema_version": 1, "apps": apps}
            fd, tmp_name = tempfile.mkstemp(prefix=f".{reg_path.name}.", dir=str(reg_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(doc, fh, ensure_ascii=False, indent=2, sort_keys=True)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_name, reg_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            return {"app": clean_app, **entry, "registry_file": str(reg_path)}
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def verify_billing_root(
    app: str | None,
    current_data_root: Path,
    *,
    project_root: Path | None = None,
    require_registered: bool = False,
) -> None:
    """Enforce Fail-Closed canonical DATA_ROOT invariant before any paid X API request."""
    reg_path, lock_path = _billing_registry_paths(project_root)
    if not app or app == "default":
        if require_registered:
            raise ConfigError(
                "Paid request with XURL_APP_UTC_BUDGET_USD requires an explicit --app "
                "registered via `register-billing-root`."
            )
        return
    resolved_current = current_data_root.expanduser().resolve()
    if not reg_path.exists():
        if require_registered:
            raise ConfigError(
                f"App {app!r} is not registered in {reg_path.name}. "
                f"Run `python3 scripts/xurl_daily.py register-billing-root --app {app} "
                f"--data-root {resolved_current}` first."
            )
        return
    with lock_path.open("a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_SH)
        try:
            apps = read_billing_roots(project_root)
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    entry = apps.get(app)
    if entry is None:
        if require_registered:
            raise ConfigError(
                f"App {app!r} is not registered in {reg_path.name}. "
                f"Run `python3 scripts/xurl_daily.py register-billing-root --app {app} "
                f"--data-root {resolved_current}` first."
            )
        return
    canonical_str = entry.get("canonical_data_root")
    if not isinstance(canonical_str, str) or not canonical_str:
        raise ConfigError(f"Invalid canonical_data_root for app {app!r} in {reg_path}")
    canonical = Path(canonical_str).resolve()
    if resolved_current != canonical:
        raise ConfigError(
            f"Billing root mismatch for app {app!r}: current DATA_ROOT={resolved_current} "
            f"!= registered canonical_data_root={canonical}. "
            f"Refusing paid request to prevent split ledger accounting."
        )

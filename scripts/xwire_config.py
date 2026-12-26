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
RELEASE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
ALLOWED_V2_ENVIRONMENTS = ("shadow", "prod")
BOOTSTRAP_PROTOCOL_VERSION = 1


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


def _validate_canonical_box_path(raw: Any, field_name: str) -> str:
    """Validate and normalize a canonical POSIX absolute Box path (no //, no ./.., no root /)."""
    if not isinstance(raw, str) or not raw:
        raise ConfigError(f"{field_name} must be a non-empty canonical POSIX absolute path")
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in raw):
        raise ConfigError(f"{field_name} must not contain whitespace or control characters: {raw!r}")
    if not raw.startswith("/"):
        raise ConfigError(f"{field_name} must be an absolute POSIX path starting with '/': {raw!r}")
    if "//" in raw:
        raise ConfigError(f"{field_name} must not contain '//': {raw!r}")
    norm = raw[:-1] if len(raw) > 1 and raw.endswith("/") else raw
    if norm == "/":
        raise ConfigError(f"{field_name} cannot be root '/': {raw!r}")
    parts = norm.split("/")[1:]
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise ConfigError(f"{field_name} contains invalid path segment: {raw!r}")
    return norm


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


def box_contract(profile):
    """Only explicit, free Box policy fields enter the certified contract."""
    box, si = profile["grok_box"], profile["source_identity"]
    cp = box["collection_policy"]
    if "contract_version" not in cp:
        return None

    def check(ok, field):
        if not ok:
            raise ConfigError(f"invalid or missing v2 Box policy: {field}")

    check(type(cp["contract_version"]) is int and cp["contract_version"] == 2, "contract_version")
    check(set(cp) <= {"connector", "contract_version", "strategy", "require_hourly_reconciliation",
                      "max_items_per_page", "hotspot_followup_only", "allow_paid_x_api", "hotspot_order",
                      "hotspot_kind", "source_queryable_days"}, "unexpected collection_policy field")
    check(cp.get("connector") == "free_x_mcp" and cp["allow_paid_x_api"] is False, "connector")
    check(si["list_filter"].split() in (["-is:reply", "-is:retweet"], ["-is:retweet", "-is:reply"]), "list_filter")
    limit = cp.get("max_items_per_page")
    check(type(limit) is int and 1 <= limit <= 25, "max_items_per_page")
    hot = cp.get("strategy") == "list_first_hotspot_followup"
    check((hot or cp.get("strategy") == "exhaustive_list") and cp.get("hotspot_followup_only") is hot
          and type(cp.get("require_hourly_reconciliation")) is bool, "strategy/hourly/hotspot")
    sorts = ("recency", "relevancy")
    if hot:
        check(not box["search_groups"] and cp.get("hotspot_kind") in ("sample", "exhaustive")
              and cp.get("hotspot_order") in sorts, "hotspot_kind/order")
    else:
        check("hotspot_kind" not in cp and "hotspot_order" not in cp, "unexpected hotspot")
    groups = []
    for g in box["search_groups"]:
        gid = g["id"]
        check(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,47}", gid)
              and gid.lower() not in ("list", "gap", "counts", "by_ids", "site", "hotspot", "history")
              and not gid.startswith(("hot_", "counts_")) and not gid.endswith("_extra"), gid)
        check(g.get("when") in ("always", "list_gap") and g.get("kind") in ("sample", "exhaustive")
              and type(g.get("pages")) is int and g["pages"] == 1 and g.get("sort_order") in sorts
              and "extra_order" in g and g["extra_order"] in (None, *sorts)
              and g["extra_order"] != g["sort_order"] and g.get("max_results", limit) == limit, gid)
        groups.append({k: g[k] for k in ("id", "when", "kind", "pages", "query", "sort_order", "extra_order")})
    deps = {d["name"]: d for d in box["runtime_deps"]}
    release_id = box.get("release_id")
    check(isinstance(release_id, str) and bool(RELEASE_ID_RE.fullmatch(release_id)), "release_id")
    environment = box.get("environment")
    check(environment in ALLOWED_V2_ENVIRONMENTS, "environment")
    workdir = box["box_workdir"]
    check(workdir != "/cursor/stores" and not workdir.startswith("/cursor/stores/"), "box_workdir on unsupported store")
    release_dir = box.get("box_release_dir")
    control_dir = box.get("box_control_dir")
    lock_path = box.get("box_lock_path")
    check(release_dir == f"{workdir}/releases/{release_id}", "box_release_dir")
    check(control_dir == f"{workdir}/control" and lock_path == f"{control_dir}/profile.lock", "control_dir/lock_path")
    rel_prefix = release_dir + "/"
    check(box["manifest_box_target_path"].startswith(rel_prefix)
          and box["prompt_box_target_path"].startswith(rel_prefix)
          and box["box_roster_path"].startswith(rel_prefix), "release targets outside box_release_dir")
    for name in ("process_x_pages", "check_links", "check_authors", "xwire_bundle", "xwire_run", "legacy_pages"):
        dep = deps.get(name, {})
        root = "scripts" if name == "xwire_bundle" else "box_tools/v2"
        source = "box_tools/process_x_pages.py" if name == "legacy_pages" else f"{root}/{name}.py"
        check(dep.get("required") is True and dep["source_in_repo"] == source
              and dep["box_target_path"].startswith(rel_prefix)
              and Path(dep["box_target_path"]).name == name + ".py", name)
        if name in ("xwire_bundle", "xwire_run", "legacy_pages"):
            check(Path(dep["box_target_path"]).parent == Path(deps["process_x_pages"]["box_target_path"]).parent,
                  "place helpers next to process_x_pages")
    proc_parent = Path(deps["process_x_pages"]["box_target_path"]).parent
    check(proc_parent in (Path(release_dir) / "scripts", Path(release_dir) / "tools"),
          "process_x_pages must reside in releases/<id>/scripts or releases/<id>/tools")
    for chk in ("check_links", "check_authors"):
        check(Path(deps[chk]["box_target_path"]).parent == Path(release_dir) / "tools",
              "checkers must reside in releases/<id>/tools")
    expected_families = ["list"]
    if cp["require_hourly_reconciliation"]:
        expected_families.append("counts")
    if hot:
        expected_families.append("hotspot")
    for g in groups:
        expected_families.append(f"site:{g['id']}")
    raw_sqd = cp.get("source_queryable_days")
    source_queryable_days: dict[str, int | None] = {fam: None for fam in expected_families}
    if raw_sqd is not None:
        check(isinstance(raw_sqd, dict), "source_queryable_days")
        for fam, days in raw_sqd.items():
            check(isinstance(fam, str) and fam in source_queryable_days, f"source_queryable_days.{fam}")
            check(days is None or (type(days) is int and 1 <= days <= 3650), f"source_queryable_days.{fam}")
            source_queryable_days[fam] = days
    return dict(version=2, profile=profile["profile"], environment=environment, release_id=release_id,
                workdir=workdir, release_dir=release_dir, control_dir=control_dir, lock_path=lock_path,
                bootstrap_protocol_version=BOOTSTRAP_PROTOCOL_VERSION,
                connector=cp["connector"], list_query=si["list_query"], max_items_per_page=limit,
                hourly=cp["require_hourly_reconciliation"], groups=groups,
                hotspot_kind=cp.get("hotspot_kind"), hotspot_order=cp.get("hotspot_order"),
                source_queryable_days=source_queryable_days,
                max_events=5, max_by_ids=7, mode=environment)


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
    managed_cutover_date: str | None = None
    if paths_cfg.get("managed_cutover_date") is not None:
        raw_cut = paths_cfg.get("managed_cutover_date")
        if not isinstance(raw_cut, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_cut):
            raise ConfigError(f"paths.managed_cutover_date must be YYYY-MM-DD, got {raw_cut!r}")
        try:
            if dt.date.fromisoformat(raw_cut).isoformat() != raw_cut:
                raise ValueError("non-canonical date")
        except ValueError as exc:
            raise ConfigError(f"Invalid paths.managed_cutover_date: {raw_cut!r}") from exc
        managed_cutover_date = raw_cut
    managed_environment: str | None = None
    if paths_cfg.get("managed_environment") is not None:
        raw_menv = paths_cfg.get("managed_environment")
        if not isinstance(raw_menv, str) or raw_menv not in ALLOWED_V2_ENVIRONMENTS:
            raise ConfigError(
                f"paths.managed_environment must be one of {ALLOWED_V2_ENVIRONMENTS}, got {raw_menv!r}"
            )
        managed_environment = raw_menv
    managed_state_file: Path | None = None
    if paths_cfg.get("managed_state_file") is not None:
        managed_state_file = resolve_anchored_path(
            paths_cfg.get("managed_state_file"),
            data_root,
            "paths.managed_state_file",
        )
    if (managed_cutover_date is not None or managed_state_file is not None or managed_environment is not None):
        if not (managed_cutover_date and managed_state_file and managed_environment):
            raise ConfigError(
                "paths.managed_cutover_date, paths.managed_environment, and paths.managed_state_file "
                "must be declared together"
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
    raw_list_mr = xurl_cfg.get("max_results", 100)
    if raw_list_mr is None:
        list_max_results = 100
    else:
        if type(raw_list_mr) is not int or not (10 <= raw_list_mr <= 100):
            raise ConfigError(
                f"xurl.max_results must be an integer between 10 and 100, got {raw_list_mr!r}"
            )
        list_max_results = raw_list_mr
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
    raw_box_workdir = box_cfg.get("box_workdir")
    is_v2_box = "contract_version" in cp
    raw_env_default = box_cfg.get("environment", "shadow") if is_v2_box else None
    env_for_default = raw_env_default if isinstance(raw_env_default, str) and raw_env_default in ALLOWED_V2_ENVIRONMENTS else "shadow"
    box_workdir = _validate_canonical_box_path(
        raw_box_workdir
        if raw_box_workdir is not None
        else (f"/home/box/xwire/{env_for_default}/{profile_name}" if is_v2_box else f"/home/box/{profile_name}-daily"),
        "grok_box.box_workdir",
    )
    release_id: str | None = None
    environment: str | None = None
    box_release_dir: str | None = None
    box_control_dir: str | None = None
    box_lock_path: str | None = None
    if is_v2_box:
        if box_workdir == "/cursor/stores" or box_workdir.startswith("/cursor/stores/"):
            raise ConfigError(
                f"grok_box.box_workdir cannot reside on fuse.agent-store (/cursor/stores): {box_workdir!r}"
            )
        raw_env = box_cfg.get("environment", "shadow")
        if not isinstance(raw_env, str) or raw_env not in ALLOWED_V2_ENVIRONMENTS:
            raise ConfigError(
                f"grok_box.environment must be one of {ALLOWED_V2_ENVIRONMENTS}, got {raw_env!r}"
            )
        environment = raw_env
        raw_rel = box_cfg.get("release_id")
        if not isinstance(raw_rel, str) or not RELEASE_ID_RE.fullmatch(raw_rel):
            raise ConfigError(
                f"grok_box.release_id must match {RELEASE_ID_RE.pattern!r}, got {raw_rel!r}"
            )
        release_id = raw_rel
        box_release_dir = _validate_canonical_box_path(
            f"{box_workdir}/releases/{release_id}",
            "grok_box.box_release_dir",
        )
        box_control_dir = _validate_canonical_box_path(
            f"{box_workdir}/control",
            "grok_box.box_control_dir",
        )
        box_lock_path = _validate_canonical_box_path(
            f"{box_control_dir}/profile.lock",
            "grok_box.box_lock_path",
        )
    raw_prompt_fn = box_cfg.get("box_prompt_filename")
    box_prompt_filename = (
        raw_prompt_fn if raw_prompt_fn is not None else f"grok-bot-{profile_name}.md"
    )
    if (
        not isinstance(box_prompt_filename, str)
        or not box_prompt_filename
        or "/" in box_prompt_filename
        or box_prompt_filename in (".", "..")
        or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in box_prompt_filename)
    ):
        raise ConfigError(
            f"grok_box.box_prompt_filename must be a safe single filename, got {box_prompt_filename!r}"
        )
    target_anchor = box_release_dir if is_v2_box else box_workdir
    manifest_box_target_path = _validate_canonical_box_path(
        f"{target_anchor}/manifest-{profile_name}.json",
        "grok_box.manifest_box_target_path",
    )
    prompt_box_target_path = _validate_canonical_box_path(
        f"{target_anchor}/{box_prompt_filename}",
        "grok_box.prompt_box_target_path",
    )
    raw_box_roster = box_cfg.get("box_roster_path")
    box_roster_path = _validate_canonical_box_path(
        raw_box_roster if raw_box_roster is not None else f"{target_anchor}/rosters/{roster_path.name}",
        "grok_box.box_roster_path",
    )

    seen_box_targets: dict[str, str] = {}
    for target_owner, target_val in (
        ("manifest", manifest_box_target_path),
        ("prompt", prompt_box_target_path),
        ("roster", box_roster_path),
    ):
        if target_val in seen_box_targets:
            raise ConfigError(
                f"Box target path collision: {target_val!r} used by both "
                f"{seen_box_targets[target_val]} and {target_owner}"
            )
        seen_box_targets[target_val] = target_owner

    raw_deps = box_cfg.get("runtime_deps", [])
    if not isinstance(raw_deps, list):
        raise ConfigError("grok_box.runtime_deps must be a list")
    resolved_deps: list[dict[str, Any]] = []
    seen_dep_names: set[str] = set()
    for idx, dep in enumerate(raw_deps):
        if not isinstance(dep, dict):
            raise ConfigError(f"grok_box.runtime_deps[{idx}] must be a mapping")
        dep_name = dep.get("name")
        if (
            not isinstance(dep_name, str)
            or not dep_name.strip()
            or dep_name != dep_name.strip()
            or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in dep_name)
        ):
            raise ConfigError(f"grok_box.runtime_deps[{idx}].name must be a valid non-empty identifier")
        if dep_name in seen_dep_names:
            raise ConfigError(f"Duplicate grok_box.runtime_deps name: {dep_name!r}")
        seen_dep_names.add(dep_name)
        if type(dep.get("required")) is not bool:
            raise ConfigError(
                f"grok_box.runtime_deps[{idx}].required must be a boolean, got {dep.get('required')!r}"
            )
        dep_src = resolve_anchored_path(
            dep.get("source_in_repo"), proj, f"grok_box.runtime_deps[{idx}].source_in_repo"
        )
        dep_box_target = _validate_canonical_box_path(
            dep.get("box_target_path"), f"grok_box.runtime_deps[{idx}].box_target_path"
        )
        if dep_box_target in seen_box_targets:
            raise ConfigError(
                f"Box target path collision: {dep_box_target!r} used by both "
                f"{seen_box_targets[dep_box_target]} and runtime_deps[{dep_name}]"
            )
        seen_box_targets[dep_box_target] = f"runtime_deps[{dep_name}]"
        dep_copy = dict(dep)
        dep_copy["box_target_path"] = dep_box_target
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

    result = {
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
            "managed_cutover_date": managed_cutover_date,
            "managed_environment": managed_environment,
            "managed_state_file": str(managed_state_file) if managed_state_file else None,
            "work_root": str(work_root),
        },
        "xurl": {
            **xurl_cfg,
            "default_mode": default_mode,
            "max_results": list_max_results,
            "default_budget_usd": budget_usd,
            "search_reserve_usd": reserve_usd,
            "flex_group_id": flex_group_id,
            "omitted_sources": list(omitted_sources),
            "search_groups": xurl_groups,
        },
        "grok_box": {
            **box_cfg,
            "box_workdir": box_workdir,
            **({"environment": environment, "release_id": release_id,
                "box_release_dir": box_release_dir, "box_control_dir": box_control_dir,
                "box_lock_path": box_lock_path} if is_v2_box else {}),
            "box_prompt_filename": box_prompt_filename,
            "manifest_box_target_path": manifest_box_target_path,
            "prompt_box_target_path": prompt_box_target_path,
            "box_roster_path": box_roster_path,
            "search_groups": box_groups,
            "runtime_deps": resolved_deps,
            "editorial": editorial,
        },
    }

    box_contract(result)
    return result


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
        "list_max_results": int(xcfg.get("max_results", 100)),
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
        "managed_cutover_date": paths.get("managed_cutover_date"),
        "managed_environment": paths.get("managed_environment"),
        "managed_state_file": Path(paths["managed_state_file"])
        if paths.get("managed_state_file")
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
            "list_max_results": 100,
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
            "list_max_results": 100,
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


def _parse_roster_handles_with_mode(raw_text: str, suffix: str, path: Path) -> tuple[list[str], str]:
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
        return handles, "json"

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
        return handles, "markdown_table"

    from_matches = re.findall(r"(?i)\bfrom:([A-Za-z0-9_]{1,15})\b", raw_text)
    for h in from_matches:
        _add(h)
    bullet_matches = re.findall(r"(?m)^\s*[-*]\s+@([A-Za-z0-9_]{1,15})\b", raw_text)
    for h in bullet_matches:
        _add(h)
    if from_matches:
        return handles, "from_regex_fallback"
    if bullet_matches:
        return handles, "bullet_list"
    return handles, "empty"


def _parse_roster_handles_text(raw_text: str, suffix: str, path: Path) -> list[str]:
    handles, _ = _parse_roster_handles_with_mode(raw_text, suffix, path)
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


def load_roster_for_fx_hybrid(
    path: Path | str,
    *,
    expected_profile: str,
    expected_list_id: str,
) -> tuple[list[str], str, dict[str, Any]]:
    """Single-read roster loader enforcing completeness and identity invariants for fx-hybrid."""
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
    handles, parse_mode = _parse_roster_handles_with_mode(raw_text, path.suffix, path)

    roster_completeness = "unknown"
    declared_profile: str | None = None
    declared_list_id: str | None = None
    declared_parse_mode: str = parse_mode
    is_complete = False

    if path.suffix.lower() == ".json":
        doc = json.loads(raw_text)
        if isinstance(doc, dict):
            if "count" in doc:
                raw_count = doc.get("count")
                if type(raw_count) is not int or raw_count != len(handles):
                    raise ConfigError(
                        f"Roster declared count={raw_count!r} does not match parsed unique valid handles "
                        f"count={len(handles)} in {path.name}"
                    )
            raw_prof = doc.get("profile")
            if raw_prof is not None and str(raw_prof).strip():
                declared_profile = str(raw_prof).strip()
                if declared_profile != expected_profile:
                    raise ConfigError(
                        f"Roster profile mismatch in {path.name}: "
                        f"expected {expected_profile!r}, got {declared_profile!r}"
                    )
            raw_lid = doc.get("list_id")
            if raw_lid is not None and str(raw_lid).strip():
                declared_list_id = str(raw_lid).strip()
                if declared_list_id != str(expected_list_id):
                    raise ConfigError(
                        f"Roster list_id mismatch in {path.name}: "
                        f"expected {str(expected_list_id)!r}, got {declared_list_id!r}"
                    )
            raw_pm = doc.get("parse_mode")
            if isinstance(raw_pm, str) and raw_pm.strip():
                declared_parse_mode = raw_pm.strip()
            raw_comp = doc.get("roster_completeness")
            if isinstance(raw_comp, str) and raw_comp.strip():
                roster_completeness = raw_comp.strip()
            if roster_completeness == "complete_snapshot":
                if declared_profile != expected_profile or declared_list_id != str(expected_list_id):
                    raise ConfigError(
                        f"Roster {path.name} declares roster_completeness='complete_snapshot' "
                        f"without matching profile={expected_profile!r} and list_id={str(expected_list_id)!r}"
                    )
                is_complete = True

    metadata = {
        "roster_completeness": roster_completeness,
        "is_complete": is_complete,
        "profile": declared_profile,
        "list_id": declared_list_id,
        "parse_mode": declared_parse_mode,
    }
    return handles, digest, metadata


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
    complete_snapshot: bool = False,
) -> dict[str, Any]:
    """Parse a Markdown roster and export a structured JSON snapshot atomically."""
    source_md = Path(source_md)
    target_json = Path(target_json)
    if not source_md.exists() or not source_md.is_file():
        raise ConfigError(f"Roster source file not found: {source_md}")
    try:
        raw_text = source_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(f"Unable to read roster source {source_md}: {exc}") from exc
    handles, parse_mode = _parse_roster_handles_with_mode(raw_text, source_md.suffix, source_md)
    if complete_snapshot:
        if parse_mode != "markdown_table":
            raise ConfigError(
                f"Refusing --complete-snapshot for {source_md.name}: "
                f"parse_mode={parse_mode!r} (only 'markdown_table' is eligible)"
            )
        if not profile or not PROFILE_NAME_RE.fullmatch(profile):
            raise ConfigError(f"complete_snapshot requires valid profile name, got {profile!r}")
        if not list_id or not LIST_ID_RE.fullmatch(str(list_id).strip()):
            raise ConfigError(f"complete_snapshot requires valid numeric list_id, got {list_id!r}")
    roster_completeness = "complete_snapshot" if complete_snapshot else "partial_seed"
    doc = {
        "schema_version": 1,
        "profile": profile,
        "list_id": str(list_id).strip() if list_id is not None and str(list_id).strip() else None,
        "list_label": list_label,
        "source_file": source_md.name,
        "parse_mode": parse_mode,
        "roster_completeness": roster_completeness,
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

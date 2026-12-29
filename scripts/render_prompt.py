#!/usr/bin/env python3
"""Deterministic single-file Grok Box prompt renderer, manifest generator, and pre-flight verifier.

Key guarantees:
- Physically strips `profile["xurl"]` from the rendering context so paid X API budgets/endpoints
  never leak into Grok Box prompts.
- Injects shared `source_identity` (`list:<id> <list_filter>`) and `grok_box` free search groups,
  runtime dependencies, and editorial rules.
- Deterministic output by default (no timestamp unless `--include-timestamp` is passed).
- Runs Rule Coverage Gate + reports exact byte/char counts against legacy baselines.
- Emits `build/manifest-<profile>.json` covering prompt, roster, and runtime_deps SHA-256s.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

import xwire_config
import xwire_bundle

LEGACY_BYTE_BASELINES: dict[str, int] = {
    "ai": 36612,      # grok-bot-ai.md (9639) + grok-bot-ai-runbook.md (26973)
    "crypto": 50782,  # grok-bot-crypto.md (19024) + grok-bot-crypto-runbook.md (31758)
}

FORBIDDEN_XURL_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("xurl_budget_key", re.compile(r"\b(?:default_budget_usd|search_reserve_usd|list_budget_usd)\b")),
    ("xurl_paid_endpoint", re.compile(r"/2/tweets/search/recent|/2/usage/credits")),
    ("xurl_env_secret", re.compile(r"\b(?:XURL_APP_UTC_BUDGET_USD|Bearer\s+[A-Za-z0-9._-]{8,})\b")),
)


class RenderError(ValueError):
    """Raised when rendering, coverage gate, pre-flight, or drift verification fails."""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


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


_USER_HOME_PREFIX_RE = re.compile(r"^/(?:Users|home)/[^/]+(?=/|$)")


def _display_host_path(raw: str) -> str:
    """Normalize Mac/Linux host paths to ~/... deterministically across shells and sandboxes."""
    s = str(raw).strip()
    if not s or s.startswith("~"):
        return s
    home = str(Path.home()).rstrip("/")
    if home and (s == home or s.startswith(home + "/")):
        return "~" + s[len(home):]
    m = _USER_HOME_PREFIX_RE.match(s)
    if m:
        return "~" + s[m.end():]
    return s


def _display_wiki_root(raw: str) -> str:
    return _display_host_path(raw)


def _format_bullets(items: list[str]) -> str:
    if not items:
        return "- （无）"
    return "\n".join(f"- {item}" for item in items)


def _format_box_search_groups(groups: list[dict[str, Any]], hotspot_only: bool) -> str:
    if not groups:
        if hotspot_only:
            return (
                "- **不做常规搜索组**（`grok_box.search_groups = []`）。\n"
                "- 仅在列表扫描完成并运行后处理后，对最重要的 3–5 件事按需做热点追踪与按 ID 补拉。"
            )
        return "- （未配置额外全站搜索组）"
    lines: list[str] = []
    for idx, g in enumerate(groups, 1):
        label = g.get("label") or g["id"]
        sort_order = g.get("sort_order") or "relevancy"
        notes = g.get("notes") or ""
        lines.append(f"{idx}. **{label}**（`{g['id']}`，排序：`{sort_order}`）")
        lines.append(f"   - 查询式：`{g['query']}`")
        if "when" in g:
            lines.append(f"   - 条件 {g['when']}，方式 {g.get('kind')}，起始页数 {g.get('pages')}，"
                         f"追加排序最多一屏 {g.get('extra_order') or '禁止'}")
        if notes:
            lines.append(f"   - 说明：{notes}")
    if any(g.get("when") == "list_gap" for g in groups):
        lines.append("- 主窗列表分页与必需对账满足则跳过 list_gap，否则逐子组列入 selected 或在 omitted 填原因。")
    return "\n".join(lines)


def _format_runtime_deps(deps: list[dict[str, Any]]) -> str:
    if not deps:
        return "- （无外部依赖脚本）"
    lines: list[str] = []
    for dep in deps:
        req = "必选（缺失或哈希不符即阻断）" if dep.get("required") else f"可选（降级策略：`{dep.get('fallback_policy', 'disclose')}`）"
        lines.append(
            f"- **{dep['name']}**：仓库源 `{dep['source_in_repo']}` → Box 目标 `{dep['box_target_path']}`｜{req}"
        )
        if dep.get("cli_contract"):
            lines.append(f"  - CLI 契约：{dep['cli_contract']}")
    return "\n".join(lines)


def _strip_runtime_abs_paths_for_fingerprint(ctx: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of sanitized context excluding checkout-specific absolute paths."""
    cleaned = json.loads(json.dumps(ctx, ensure_ascii=False))
    box = cleaned.get("grok_box")
    if isinstance(box, dict) and isinstance(box.get("runtime_deps"), list):
        for dep in box["runtime_deps"]:
            if isinstance(dep, dict):
                dep.pop("resolved_source_path", None)
    return cleaned


def compute_source_fingerprint(
    *,
    template_bytes: bytes,
    runbook_bytes: bytes,
    sanitized_profile_context: dict[str, Any],
    dep_hashes: dict[str, str],
    roster_sha256: str | None = None,
    bootstrap_sha256: str | None = None,
) -> str:
    payload: dict[str, Any] = {
        "template_sha256": sha256_bytes(template_bytes),
        "runbook_sha256": sha256_bytes(runbook_bytes),
        "profile_context": _strip_runtime_abs_paths_for_fingerprint(sanitized_profile_context),
        "runtime_deps_sha256": dep_hashes,
        "roster_sha256": roster_sha256,
    }
    if bootstrap_sha256 is not None:
        payload["bootstrap_sha256"] = bootstrap_sha256
    return sha256_bytes(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8"))


def build_render_context(validated_profile: dict[str, Any]) -> dict[str, Any]:
    """Build sanitized rendering context with `xurl` physically stripped."""
    # Explicitly exclude 'xurl' so paid API keys/budgets/groups never enter template rendering.
    sanitized = {
        "schema_version": validated_profile["schema_version"],
        "profile": validated_profile["profile"],
        "title": validated_profile["title"],
        "schedule_hint": validated_profile["schedule_hint"],
        "rule_version": validated_profile["rule_version"],
        "source_identity": dict(validated_profile["source_identity"]),
        "paths": {
            "wiki_root": _display_wiki_root(validated_profile["paths"]["wiki_root"]),
            "reports_subdir": validated_profile["paths"]["reports_subdir"],
            "roster_file": validated_profile["paths"]["roster_file"],
            "grok_pack_subdir": validated_profile["paths"]["grok_pack_subdir"],
            "legacy_grok_pack_subdir": validated_profile["paths"].get("legacy_grok_pack_subdir") or "none",
            "drive_backup_report_dir": validated_profile["paths"].get("drive_backup_report_dir") or "none",
            "drive_backup_rule_dir": validated_profile["paths"].get("drive_backup_rule_dir") or "none",
        },
        "grok_box": dict(validated_profile["grok_box"]),
    }
    assert "xurl" not in sanitized
    return sanitized


def run_rule_coverage_gate(rendered_text: str, sanitized_ctx: dict[str, Any]) -> list[str]:
    """Assert required rules, queries, and zero xurl paid-config leakage."""
    errors: list[str] = []
    si = sanitized_ctx["source_identity"]
    box = sanitized_ctx["grok_box"]
    cp = box["collection_policy"]

    if si["list_query"] not in rendered_text:
        errors.append(f"Missing exact list_query in rendered output: {si['list_query']!r}")

    box_groups = box.get("search_groups") or []
    if box_groups:
        for g in box_groups:
            if g["query"] not in rendered_text:
                errors.append(f"Missing grok_box search group query for {g['id']!r}")
    elif cp.get("hotspot_followup_only"):
        if "不做常规搜索组" not in rendered_text:
            errors.append("Crypto/hotspot-only profile must explicitly state '不做常规搜索组'")

    required_phrases = [
        "LOCKED / READ-ONLY",
        "PART B",
        "[S, T)",
        "跨日",
        "证据",
        "去重",
        "防覆盖",
        sanitized_ctx["paths"]["grok_pack_subdir"],
        "严禁",
        "反向写回",
    ]
    for phrase in required_phrases:
        if phrase not in rendered_text:
            errors.append(f"Missing required rule coverage marker: {phrase!r}")

    for name, pat in FORBIDDEN_XURL_LEAK_PATTERNS:
        if pat.search(rendered_text):
            errors.append(f"Forbidden xurl paid-config leak detected ({name})")

    return errors


def render_profile(
    validated_profile: dict[str, Any],
    *,
    project_root: Path | None = None,
    out_dir: Path | None = None,
    include_timestamp: bool = False,
) -> dict[str, Any]:
    """Render build/grok-bot-<profile>.md and build/manifest-<profile>.json."""
    proj = (project_root or xwire_config.PROJECT_ROOT).resolve()
    build_dir = (out_dir or (proj / "build")).resolve()
    tmpl_path = proj / "templates" / "grok-brief.md.tmpl"
    runbook_path = proj / "templates" / "grok-core-runbook.md"
    if not tmpl_path.is_file() or not runbook_path.is_file():
        raise RenderError(f"Missing templates in {proj / 'templates'}")

    template_bytes = tmpl_path.read_bytes()
    runbook_bytes = runbook_path.read_bytes()
    sanitized_ctx = build_render_context(validated_profile)
    contract = xwire_config.box_contract(validated_profile)
    contract_note = "legacy_unknown，缺少 contract_version 和 v2 执行规则，禁止封存。"
    bootstrap_sha256: str | None = None
    if contract and build_dir == (proj / "build").resolve():
        build_dir = build_dir / str(contract["environment"])
    if contract:
        bootstrap_path = proj / "box_tools" / "v2" / "bootstrap.py"
        if not bootstrap_path.is_file():
            raise RenderError(f"Missing required v2 bootstrapper: {bootstrap_path}")
        bootstrap_sha256 = sha256_file(bootstrap_path)
        sanitized_ctx["collection_contract"] = contract
        env_delivery_note = (
            "正式直写模式，按 B5 防覆盖检查后直写 Mac 并回读校验。"
            if contract["environment"] == "prod"
            else "仅限隔离演练，禁止正式同步。"
        )
        contract_note = (
            f"v2 {contract['environment']}（发布号 `{contract['release_id']}`），策略 SHA-256 "
            f"{xwire_bundle.digest(contract)}。{env_delivery_note}"
        )
        if contract["hotspot_kind"]:
            contract_note += f" 热点查询 {contract['hotspot_kind']}，排序 {contract['hotspot_order']}。"

    # Verify required roster file exists, is non-empty, and has >= 1 valid handle (single-read)
    roster_abs = Path(validated_profile["paths"]["roster_path"])
    try:
        roster_handles, roster_sha256 = xwire_config.load_roster_handles_with_sha256(roster_abs)
    except xwire_config.ConfigError as exc:
        raise RenderError(
            f"Required roster file invalid or missing: {validated_profile['paths']['roster_file']} ({exc})"
        ) from exc
    if not roster_handles:
        raise RenderError(
            f"Required roster file contains 0 valid X handles: {validated_profile['paths']['roster_file']} ({roster_abs})"
        )

    # Compute runtime dependency SHA-256s from repo files and enforce any declared_sha256
    dep_records: list[dict[str, Any]] = []
    dep_hashes: dict[str, str] = {}
    for dep in sanitized_ctx["grok_box"].get("runtime_deps") or []:
        if type(dep.get("required")) is not bool:
            raise RenderError(
                f"Runtime dependency {dep.get('name')!r} has non-boolean required flag: {dep.get('required')!r}"
            )
        src_path = Path(dep["resolved_source_path"])
        if not src_path.is_file():
            raise RenderError(f"Runtime dependency source not found: {src_path}")
        digest = sha256_file(src_path)
        declared_sha = dep.get("declared_sha256") or dep.get("expected_sha256") or dep.get("sha256")
        if isinstance(declared_sha, str) and declared_sha.strip():
            declared_norm = declared_sha.strip().lower()
            if declared_norm != digest:
                if dep["required"]:
                    raise RenderError(
                        f"Required runtime dependency declared SHA-256 mismatch for {dep['name']}: "
                        f"declared={declared_norm[:12]} actual={digest[:12]}"
                    )
        else:
            declared_norm = None
        dep_hashes[dep["name"]] = digest
        rec: dict[str, Any] = {
            "name": dep["name"],
            "source_in_repo": dep["source_in_repo"],
            "box_target_path": dep["box_target_path"],
            "sha256": digest,
            "required": dep["required"],
            "fallback_policy": dep.get("fallback_policy", "disclose"),
            "cli_contract": dep.get("cli_contract", ""),
        }
        if declared_norm is not None:
            rec["declared_sha256"] = declared_norm
        dep_records.append(rec)

    source_sha256 = compute_source_fingerprint(
        template_bytes=template_bytes,
        runbook_bytes=runbook_bytes,
        sanitized_profile_context=sanitized_ctx,
        dep_hashes=dep_hashes,
        roster_sha256=roster_sha256,
        bootstrap_sha256=bootstrap_sha256,
    )

    profile_name = sanitized_ctx["profile"]
    box = sanitized_ctx["grok_box"]
    cp = box["collection_policy"]
    ed = box["editorial"]
    paths = sanitized_ctx["paths"]
    si = sanitized_ctx["source_identity"]
    manifest_name = f"manifest-{profile_name}.json"
    box_workdir = xwire_config._validate_canonical_box_path(
        box.get("box_workdir") or f"/home/box/{profile_name}-daily",
        "grok_box.box_workdir",
    )
    box_release_dir = (
        xwire_config._validate_canonical_box_path(box["box_release_dir"], "grok_box.box_release_dir")
        if contract
        else box_workdir
    )
    box_control_dir = (
        xwire_config._validate_canonical_box_path(box["box_control_dir"], "grok_box.box_control_dir")
        if contract
        else f"{box_workdir}/control"
    )
    box_lock_path = (
        xwire_config._validate_canonical_box_path(box["box_lock_path"], "grok_box.box_lock_path")
        if contract
        else f"{box_control_dir}/profile.lock"
    )
    release_id_display = str(contract["release_id"]) if contract else "legacy"
    environment_display = str(contract["environment"]) if contract else "legacy"
    bootstrap_sha_display = bootstrap_sha256 or "legacy_unpinned"
    box_prompt_filename = str(box.get("box_prompt_filename") or f"grok-bot-{profile_name}.md")
    prompt_build_filename = f"grok-bot-{profile_name}.md"
    manifest_box_target_path = xwire_config._validate_canonical_box_path(
        box.get("manifest_box_target_path") or f"{box_release_dir}/{manifest_name}",
        "grok_box.manifest_box_target_path",
    )
    prompt_box_target_path = xwire_config._validate_canonical_box_path(
        box.get("prompt_box_target_path") or f"{box_release_dir}/{box_prompt_filename}",
        "grok_box.prompt_box_target_path",
    )
    box_roster_path = xwire_config._validate_canonical_box_path(
        box.get("box_roster_path") or f"{box_release_dir}/rosters/{roster_abs.name}",
        "grok_box.box_roster_path",
    )
    process_dep = next((d for d in (box.get("runtime_deps") or []) if d.get("name") == "process_x_pages"), None)
    process_x_pages_box_target_path = (
        str(process_dep["box_target_path"]) if process_dep else f"{box_release_dir}/scripts/process_x_pages.py"
    )
    hourly_reconciliation_b3_note = (
        "（本配置要求按小时计数对账：使用 counts 目录）"
        if cp.get("require_hourly_reconciliation")
        else "（本配置不要求按小时计数对账，无需 counts）"
    )

    timestamp_line = (
        f"\n  rendered_at_utc : {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
        if include_timestamp
        else ""
    )
    max_chars = ed.get("max_chars")
    max_chars_hint = f"全文不超过 {max_chars} 汉字；平淡日缩短篇幅，禁止凑数。" if max_chars else "平淡日缩短篇幅，禁止凑数。"

    xwire_repo_display = _display_host_path(str(proj))
    grok_pack_dir_display = _display_host_path(str(validated_profile["paths"]["grok_pack_dir"])).rstrip("/")

    release_source = (f"build/{environment_display}/{prompt_build_filename} 和 build/{environment_display}/{manifest_name}" if contract else
                      f"build/{prompt_build_filename} 和 build/{manifest_name}")
    manifest_source_display = f"build/{environment_display}/{manifest_name}" if contract else f"build/{manifest_name}"
    prompt_source_display = f"build/{environment_display}/{prompt_build_filename}" if contract else f"build/{prompt_build_filename}"
    environment_b3_note = (
        "v2 正式直写模式（`prod`），按同一清单装入整版，禁止混用旧生产或影子目录。"
        if environment_display == "prod"
        else f"v2 为隔离影子模式（`{environment_display}`），禁止拉取生产版混用。"
    )
    environment_b5_note = (
        "**正式直写已启用（prod）**。封存通过后按第 3、4 条执行防覆盖检查、直写 Mac Wiki 与推文包目录并回读校验 SHA-256。"
        if environment_display == "prod"
        else "**正式交付仅在启用后执行**。影子模式到此停止，未切换生产前仍保持旧生产版本。"
    )
    core_runbook_text = (
        runbook_bytes.decode("utf-8")
        .replace("{{release_source_note}}", release_source)
        .replace("{{manifest_source_display}}", manifest_source_display)
        .replace("{{prompt_source_display}}", prompt_source_display)
        .replace("{{environment_b3_note}}", environment_b3_note)
        .replace("{{environment_b5_note}}", environment_b5_note)
    )
    core_runbook_text = (
        core_runbook_text.replace("{{profile}}", profile_name)
        .replace("{{reports_subdir}}", paths["reports_subdir"])
        .replace("{{grok_pack_subdir}}", paths["grok_pack_subdir"])
        .replace("{{grok_pack_dir_display}}", grok_pack_dir_display)
        .replace("{{manifest_box_target_path}}", manifest_box_target_path)
        .replace("{{prompt_build_filename}}", prompt_build_filename)
        .replace("{{prompt_box_target_path}}", prompt_box_target_path)
        .replace("{{roster_box_target_path}}", box_roster_path)
        .replace("{{roster_file}}", paths["roster_file"])
        .replace("{{hourly_reconciliation_b3_note}}", hourly_reconciliation_b3_note)
        .replace("{{list_tag_prefix}}", si["list_tag_prefix"])
        .replace("{{xwire_repo_display}}", xwire_repo_display)
        .replace("{{box_prompt_filename}}", box_prompt_filename)
        .replace("{{box_workdir}}", box_workdir)
        .replace("{{box_release_dir}}", box_release_dir)
        .replace("{{box_control_dir}}", box_control_dir)
        .replace("{{box_lock_path}}", box_lock_path)
        .replace("{{release_id}}", release_id_display)
        .replace("{{environment}}", environment_display)
        .replace("{{bootstrap_sha256}}", bootstrap_sha_display)
        .replace("{{process_x_pages_box_target_path}}", process_x_pages_box_target_path)
    )

    schedule_prompt_rendered = (
        str(ed.get("schedule_prompt") or "")
        .strip()
        .replace("{{grok_pack_dir_display}}", grok_pack_dir_display)
        .replace("{{xwire_repo_display}}", xwire_repo_display)
        .replace("{{manifest_source_display}}", manifest_source_display)
        .replace("{{box_workdir}}", box_workdir)
        .replace("{{box_release_dir}}", box_release_dir)
        .replace("{{manifest_box_target_path}}", manifest_box_target_path)
        .replace("{{prompt_box_target_path}}", prompt_box_target_path)
        .replace("{{release_id}}", release_id_display)
        .replace("{{bootstrap_sha256}}", bootstrap_sha_display)
    )

    replacements = {
        "{{profile}}": profile_name,
        "{{rule_version}}": sanitized_ctx["rule_version"],
        "{{source_sha256}}": source_sha256,
        "{{manifest_ref}}": manifest_name,
        "{{manifest_box_target_path}}": manifest_box_target_path,
        "{{prompt_box_target_path}}": prompt_box_target_path,
        "{{hourly_reconciliation_b3_note}}": hourly_reconciliation_b3_note,
        "{{xwire_repo_display}}": xwire_repo_display,
        "{{grok_pack_dir_display}}": grok_pack_dir_display,
        "{{timestamp_line}}": timestamp_line,
        "{{contract_note}}": contract_note,
        "{{title}}": sanitized_ctx["title"],
        "{{schedule_hint}}": sanitized_ctx["schedule_hint"] or "按定时任务触发",
        "{{box_workdir}}": box_workdir,
        "{{box_release_dir}}": box_release_dir,
        "{{box_control_dir}}": box_control_dir,
        "{{box_lock_path}}": box_lock_path,
        "{{release_id}}": release_id_display,
        "{{environment}}": environment_display,
        "{{process_x_pages_box_target_path}}": process_x_pages_box_target_path,
        "{{box_prompt_filename}}": box_prompt_filename,
        "{{schedule_prompt}}": schedule_prompt_rendered,
        "{{audience}}": str(ed.get("audience") or "").strip(),
        "{{max_chars_hint}}": max_chars_hint,
        "{{focus_topics_md}}": _format_bullets(list(ed.get("focus_topics") or [])),
        "{{exclusions_md}}": _format_bullets(list(ed.get("exclusions") or [])),
        "{{connector}}": str(cp.get("connector") or "free_x_mcp"),
        "{{strategy}}": str(cp.get("strategy") or "exhaustive_list"),
        "{{max_items_per_page}}": str(cp.get("max_items_per_page") or 25),
        "{{require_hourly_reconciliation}}": "是" if cp.get("require_hourly_reconciliation") else "否",
        "{{hotspot_followup_only}}": "是" if cp.get("hotspot_followup_only") else "否",
        "{{list_query}}": si["list_query"],
        "{{list_label}}": si["list_label"],
        "{{list_tag_prefix}}": si["list_tag_prefix"],
        "{{roster_file}}": paths["roster_file"],
        "{{box_search_groups_md}}": _format_box_search_groups(
            list(box.get("search_groups") or []), bool(cp.get("hotspot_followup_only"))
        ),
        "{{domain_specific_rules}}": str(ed.get("domain_specific_rules") or "").strip(),
        "{{output_template}}": str(ed.get("output_template") or "").strip(),
        "{{mac_machine_id}}": str(box.get("mac_machine_id") or "UNSET"),
        "{{wiki_root_display}}": paths["wiki_root"],
        "{{reports_subdir}}": paths["reports_subdir"],
        "{{drive_backup_report_dir}}": paths["drive_backup_report_dir"],
        "{{grok_pack_subdir}}": paths["grok_pack_subdir"],
        "{{legacy_grok_pack_subdir}}": paths["legacy_grok_pack_subdir"],
        "{{chat_target}}": str(box.get("chat_target") or sanitized_ctx["title"]),
        "{{runtime_deps_md}}": _format_runtime_deps(dep_records),
        "{{core_runbook}}": core_runbook_text.strip(),
    }

    rendered = template_bytes.decode("utf-8")
    for placeholder, val in replacements.items():
        rendered = rendered.replace(placeholder, val)

    leftover = re.findall(r"\{\{[a-zA-Z0-9_]+\}\}", rendered)
    if leftover:
        raise RenderError(f"Unresolved template placeholder(s): {sorted(set(leftover))}")

    gate_errors = run_rule_coverage_gate(rendered, sanitized_ctx)
    if gate_errors:
        raise RenderError("Rule Coverage Gate failed:\n- " + "\n- ".join(gate_errors))

    prompt_filename = f"grok-bot-{profile_name}.md"
    prompt_path = build_dir / prompt_filename
    manifest_path = build_dir / manifest_name

    rendered_bytes = rendered.encode("utf-8")
    prompt_sha256 = sha256_bytes(rendered_bytes)

    baseline_bytes = LEGACY_BYTE_BASELINES.get(profile_name)
    delta_pct = (
        round((len(rendered_bytes) - baseline_bytes) / baseline_bytes * 100.0, 2)
        if baseline_bytes
        else None
    )

    manifest_doc: dict[str, Any] = {
        "schema_version": 1,
        "profile": profile_name,
        "rule_version": sanitized_ctx["rule_version"],
        "source_sha256": source_sha256,
        "manifest_box_target_path": manifest_box_target_path,
        "prompt": {
            "build_file": prompt_filename,
            "box_target_path": prompt_box_target_path,
            "sha256": prompt_sha256,
            "bytes": len(rendered_bytes),
            "chars": len(rendered),
            "lines": rendered.count("\n") + 1,
            "legacy_baseline_bytes": baseline_bytes,
            "delta_vs_baseline_pct": delta_pct,
        },
        "roster": {
            "source_in_repo": paths["roster_file"],
            "box_target_path": box_roster_path,
            "exists": roster_abs.is_file(),
            "sha256": roster_sha256,
        },
        "runtime_deps": dep_records,
        "outputs": {
            "reports_subdir": paths["reports_subdir"],
            "grok_pack_subdir": paths["grok_pack_subdir"],
            "legacy_grok_pack_subdir": paths["legacy_grok_pack_subdir"],
        },
    }
    if contract:
        if include_timestamp:
            raise RenderError("v2 requires deterministic rendering")
        manifest_doc.update(
            schema_version=2,
            environment=contract["environment"],
            release_id=contract["release_id"],
            collection_contract=contract,
            contract_sha256=xwire_bundle.digest(contract),
            bootstrap={
                "source_in_repo": "box_tools/v2/bootstrap.py",
                "protocol_version": xwire_config.BOOTSTRAP_PROTOCOL_VERSION,
                "sha256": bootstrap_sha256,
            },
        )
    if include_timestamp:
        manifest_doc["rendered_at_utc"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    atomic_write_text(prompt_path, rendered)
    atomic_write_text(manifest_path, json.dumps(manifest_doc, ensure_ascii=False, indent=2) + "\n")

    return {
        "profile": profile_name,
        "prompt_path": str(prompt_path),
        "manifest_path": str(manifest_path),
        "prompt_sha256": prompt_sha256,
        "source_sha256": source_sha256,
        "bytes": len(rendered_bytes),
        "chars": len(rendered),
        "lines": rendered.count("\n") + 1,
        "legacy_baseline_bytes": baseline_bytes,
        "delta_vs_baseline_pct": delta_pct,
        "manifest": manifest_doc,
    }


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_release(
    validated_profile: dict[str, Any],
    *,
    release_out_dir: Path,
    project_root: Path | None = None,
) -> dict[str, Any]:
    """Double-render, preflight-verify, freeze release files, and atomically publish release index."""
    proj = (project_root or xwire_config.PROJECT_ROOT).resolve()
    contract = xwire_config.box_contract(validated_profile)
    if not contract:
        raise RenderError("publish_release requires a v2 Box profile with contract_version=2")
    profile_name = validated_profile["profile"]
    release_id = contract["release_id"]
    release_dir_str = contract["release_dir"]
    release_dir_p = Path(release_dir_str)
    bootstrap_src = proj / "box_tools" / "v2" / "bootstrap.py"
    if not bootstrap_src.is_file():
        raise RenderError(f"Missing bootstrapper: {bootstrap_src}")
    bootstrap_bytes = bootstrap_src.read_bytes()
    bootstrap_sha = sha256_bytes(bootstrap_bytes)

    with tempfile.TemporaryDirectory() as s1, tempfile.TemporaryDirectory() as s2:
        r1 = render_profile(validated_profile, project_root=proj, out_dir=Path(s1))
        r2 = render_profile(validated_profile, project_root=proj, out_dir=Path(s2))
        prompt_bytes = Path(r1["prompt_path"]).read_bytes()
        manifest_bytes = Path(r1["manifest_path"]).read_bytes()
        if prompt_bytes != Path(r2["prompt_path"]).read_bytes():
            raise RenderError("Non-deterministic prompt render detected during publish_release")
        if manifest_bytes != Path(r2["manifest_path"]).read_bytes():
            raise RenderError("Non-deterministic manifest render detected during publish_release")
        manifest_doc = r1["manifest"]

        if manifest_doc["bootstrap"]["sha256"] != bootstrap_sha:
            raise RenderError("Bootstrap changed during publication")
        # Map every Box target path to its authoritative source bytes
        target_bytes: dict[str, bytes] = {
            manifest_doc["manifest_box_target_path"]: manifest_bytes,
            manifest_doc["prompt"]["box_target_path"]: prompt_bytes,
            manifest_doc["roster"]["box_target_path"]: Path(validated_profile["paths"]["roster_path"]).read_bytes(),
        }
        dep_sources = {
            d["name"]: Path(d["resolved_source_path"])
            for d in validated_profile["grok_box"]["runtime_deps"]
        }
        for dep in manifest_doc["runtime_deps"]:
            target_bytes[dep["box_target_path"]] = dep_sources[dep["name"]].read_bytes()

        pf = verify_box_preflight(
            manifest_doc,
            lambda p: target_bytes.get(p),
            repo_root=proj,
            expected_profile=validated_profile,
        )
        if not pf["ok"]:
            raise RenderError(f"Preflight failed during publish_release: {pf['blocking_errors']}")

        out_root = release_out_dir.resolve()
        out_root.mkdir(parents=True, exist_ok=True)
        stage_dir = out_root / "releases" / profile_name / release_id
        if stage_dir.resolve() != stage_dir:
            raise RenderError("Symlink in frozen release path")
        if not stage_dir.exists():
            stage_dir.mkdir(parents=True, exist_ok=False)
            for target_path, raw in sorted(target_bytes.items()):
                rel = Path(target_path).relative_to(release_dir_p)
                dst = stage_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_text(dst, raw.decode("utf-8"))

        expected_files = {stage_dir / Path(t).relative_to(release_dir_p) for t in target_bytes}
        for item in stage_dir.rglob("*"):
            if item.is_symlink() or (item not in expected_files and not (
                    item.is_dir() and any(item in f.parents for f in expected_files))):
                raise RenderError("Unexpected frozen release entry")
        for target, raw in target_bytes.items():
            frozen = stage_dir / Path(target).relative_to(release_dir_p)
            if not frozen.is_file() or frozen.read_bytes() != raw:
                raise RenderError(f"Frozen release {release_id} missing or changed at {frozen.name}")

        bootstrap_out = out_root / "bootstrap.py"
        atomic_write_text(bootstrap_out, bootstrap_bytes.decode("utf-8"))

        files_map: dict[str, dict[str, str]] = {}
        for target_path, raw in sorted(target_bytes.items()):
            rel = str(Path(target_path).relative_to(release_dir_p))
            files_map[rel] = {
                "sha256": sha256_bytes(raw),
                "box_target_path": target_path,
            }
        index_doc = {
            "schema_version": 1,
            "bootstrap_protocol_version": xwire_config.BOOTSTRAP_PROTOCOL_VERSION,
            "bootstrap_sha256": bootstrap_sha,
            "profile": profile_name,
            "environment": contract["environment"],
            "authorized_state": "shadow_only" if contract["environment"] == "shadow" else "prod_direct",
            "machine_id": validated_profile["grok_box"]["mac_machine_id"],
            "release_id": release_id,
            "box_workdir": contract["workdir"],
            "release_dir": release_dir_str,
            "manifest_relpath": f"manifest-{profile_name}.json",
            "manifest_sha256": sha256_bytes(manifest_bytes),
            "contract_sha256": manifest_doc["contract_sha256"],
            "prompt_sha256": manifest_doc["prompt"]["sha256"],
            "roster_sha256": manifest_doc["roster"]["sha256"],
            "files": files_map,
        }
        # Persist the frozen directory tree before exposing its index.
        directories = {p for f in expected_files for p in f.parents if p.is_relative_to(out_root)}
        for directory in sorted(directories, key=lambda d: len(d.parts), reverse=True):
            sync_directory(directory)
        index_path = out_root / f"release-index-{profile_name}.json"
        atomic_write_text(index_path, json.dumps(index_doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
        sync_directory(out_root)
        return {
            "profile": profile_name,
            "release_id": release_id,
            "index_path": str(index_path),
            "release_stage_dir": str(stage_dir),
            "bootstrap_path": str(bootstrap_out),
            "bootstrap_sha256": bootstrap_sha,
            "manifest_sha256": index_doc["manifest_sha256"],
            "contract_sha256": index_doc["contract_sha256"],
            "index": index_doc,
        }


def _is_valid_sha256(val: Any) -> bool:
    return isinstance(val, str) and bool(re.fullmatch(r"[0-9a-f]{64}", val))


def verify_box_preflight(
    manifest: dict[str, Any],
    box_file_resolver: Any,
    *,
    verify_prompt: bool = True,
    verify_roster_on_box: bool = True,
    repo_root: Path | None = None,
    expected_profile: dict[str, Any] | None = None,
    required_dep_names: tuple[str, ...] = ("process_x_pages",),
) -> dict[str, Any]:
    """Verify roster integrity, rendered prompt, declared hashes, and Box runtime deps.

    `box_file_resolver(box_target_path: str) -> bytes | None` reads target files on Box.
    Fail-closed by default: anchors to `xwire_config.PROJECT_ROOT`, validates canonical
    Box paths, rejects non-boolean `required` flags, path collisions, rogue deps, and
    missing/tampered Box roster/prompt/deps.
    """
    blocking_errors: list[str] = []
    degraded_disclosures: list[dict[str, str]] = []
    verified: list[str] = []

    if not isinstance(manifest, dict):
        return {
            "ok": False,
            "verified": [],
            "blocking_errors": ["Manifest must be a JSON object (fail-closed)"],
            "degraded_disclosures": [],
        }

    if repo_root is not None:
        effective_repo_root = Path(repo_root).resolve()
    elif (
        expected_profile is not None
        and isinstance((expected_profile.get("paths") or {}).get("project_root"), str)
        and (expected_profile.get("paths") or {}).get("project_root")
    ):
        effective_repo_root = Path(expected_profile["paths"]["project_root"]).resolve()
    else:
        effective_repo_root = xwire_config.PROJECT_ROOT.resolve()

    # 0. Resolve authoritative profile trust anchor (fail-closed)
    manifest_profile = manifest.get("profile")
    effective_profile: dict[str, Any] | None = None
    if expected_profile is not None:
        effective_profile = expected_profile
    else:
        if not isinstance(manifest_profile, str) or not manifest_profile.strip():
            blocking_errors.append(
                "Manifest is missing a valid profile name; cannot verify Box preflight without an authoritative profile (fail-closed)"
            )
        else:
            try:
                effective_profile = xwire_config.load_profile(
                    name=manifest_profile.strip(),
                    project_root=effective_repo_root,
                )
            except xwire_config.ConfigError as exc:
                blocking_errors.append(
                    f"Cannot verify Box preflight: failed to load authoritative profile {manifest_profile!r} "
                    f"from {effective_repo_root} (fail-closed): {exc}"
                )

    if effective_profile is not None:
        exp_pname = effective_profile.get("profile")
        if not isinstance(manifest_profile, str) or manifest_profile != exp_pname:
            blocking_errors.append(
                f"Manifest profile mismatch: manifest={manifest_profile!r} expected={exp_pname!r} (fail-closed)"
            )
            effective_profile = None

    if effective_profile is None:
        return {
            "ok": False,
            "verified": [],
            "blocking_errors": blocking_errors,
            "degraded_disclosures": degraded_disclosures,
        }

    # Resolve trusted canonical Box target paths from effective_profile
    box_cfg = effective_profile.get("grok_box") or {}
    if ("contract_version" in box_cfg["collection_policy"] or manifest.get("schema_version") != 1
            or "collection_contract" in manifest or "contract_sha256" in manifest):
        try:
            with tempfile.TemporaryDirectory() as scratch:
                expected = render_profile(effective_profile, project_root=effective_repo_root,
                                          out_dir=Path(scratch))["manifest"]
            if xwire_bundle.digest(expected) != xwire_bundle.digest(manifest):
                blocking_errors.append("v2 manifest differs from authoritative re-render")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            blocking_errors.append(f"v2 re-render failed: {exc}")
    exp_roster_rel = (effective_profile.get("paths") or {}).get("roster_file")
    try:
        exp_workdir = xwire_config._validate_canonical_box_path(
            box_cfg.get("box_workdir") or f"/home/box/{effective_profile['profile']}-daily",
            "profile.grok_box.box_workdir",
        )
        exp_prompt_filename = box_cfg.get("box_prompt_filename") or f"grok-bot-{effective_profile['profile']}.md"
        exp_manifest_target = xwire_config._validate_canonical_box_path(
            box_cfg.get("manifest_box_target_path") or f"{exp_workdir}/manifest-{effective_profile['profile']}.json",
            "profile.grok_box.manifest_box_target_path",
        )
        exp_prompt_target = xwire_config._validate_canonical_box_path(
            box_cfg.get("prompt_box_target_path") or f"{exp_workdir}/{exp_prompt_filename}",
            "profile.grok_box.prompt_box_target_path",
        )
        exp_roster_target = xwire_config._validate_canonical_box_path(
            box_cfg.get("box_roster_path")
            or f"{exp_workdir}/rosters/{Path(str(exp_roster_rel or 'roster.json')).name}",
            "profile.grok_box.box_roster_path",
        )
    except xwire_config.ConfigError as exc:
        blocking_errors.append(f"Authoritative profile Box path configuration invalid: {exc}")
        return {
            "ok": False,
            "verified": [],
            "blocking_errors": blocking_errors,
            "degraded_disclosures": degraded_disclosures,
        }

    # Bind manifest_box_target_path
    m_manifest_target_raw = manifest.get("manifest_box_target_path")
    manifest_target_norm: str | None = None
    try:
        manifest_target_norm = xwire_config._validate_canonical_box_path(
            m_manifest_target_raw, "manifest.manifest_box_target_path"
        )
        if manifest_target_norm != exp_manifest_target:
            blocking_errors.append(
                f"Manifest manifest_box_target_path mismatch: manifest={manifest_target_norm!r} "
                f"expected={exp_manifest_target!r}"
            )
    except xwire_config.ConfigError as exc:
        blocking_errors.append(f"Invalid manifest_box_target_path: {exc}")

    # Track all canonical Box targets across manifest/prompt/roster/runtime_deps for collision detection
    seen_targets: dict[str, str] = {}
    colliding_owners: set[str] = set()

    def _register_target(owner: str, norm_path: str) -> None:
        if norm_path in seen_targets:
            prev = seen_targets[norm_path]
            blocking_errors.append(
                f"Box target path collision: {norm_path!r} claimed by both {prev} and {owner}"
            )
            colliding_owners.add(prev)
            colliding_owners.add(owner)
        else:
            seen_targets[norm_path] = owner

    if manifest_target_norm is not None:
        _register_target("manifest", manifest_target_norm)

    # Pre-validate prompt & roster target paths for collision detection before verifying
    roster = manifest.get("roster")
    roster_target_norm: str | None = None
    if isinstance(roster, dict) and roster.get("box_target_path") is not None:
        try:
            roster_target_norm = xwire_config._validate_canonical_box_path(
                roster.get("box_target_path"), "manifest.roster.box_target_path"
            )
            _register_target("roster", roster_target_norm)
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Invalid manifest roster box_target_path: {exc}")

    prompt_meta = manifest.get("prompt")
    prompt_target_norm: str | None = None
    if isinstance(prompt_meta, dict) and prompt_meta.get("box_target_path") is not None:
        try:
            prompt_target_norm = xwire_config._validate_canonical_box_path(
                prompt_meta.get("box_target_path"), "manifest.prompt.box_target_path"
            )
            _register_target("prompt", prompt_target_norm)
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Invalid manifest prompt box_target_path: {exc}")

    # Pre-validate runtime_deps structure, types, duplicates, and collisions
    raw_deps = manifest.get("runtime_deps")
    if not isinstance(raw_deps, list) or len(raw_deps) == 0:
        blocking_errors.append("Manifest runtime_deps is missing or empty")
        raw_deps = []

    deps_by_name: dict[str, dict[str, Any]] = {}
    dep_target_norm: dict[str, str] = {}
    rejected_deps: set[str] = set()
    for idx, dep in enumerate(raw_deps):
        if not isinstance(dep, dict):
            blocking_errors.append(f"Malformed manifest runtime_deps[{idx}]: expected JSON object")
            continue
        name = dep.get("name")
        if (
            not isinstance(name, str)
            or not name.strip()
            or name != name.strip()
            or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in name)
        ):
            blocking_errors.append(f"Malformed manifest runtime_deps[{idx}]: invalid name {name!r}")
            continue
        if name in deps_by_name:
            blocking_errors.append(f"Duplicate runtime dependency in manifest: {name}")
            rejected_deps.add(name)
            continue
        deps_by_name[name] = dep
        if type(dep.get("required")) is not bool:
            blocking_errors.append(
                f"Manifest runtime dependency {name} has non-boolean required flag: {dep.get('required')!r}"
            )
            rejected_deps.add(name)
        if not isinstance(dep.get("source_in_repo"), str) or not str(dep.get("source_in_repo")).strip():
            blocking_errors.append(f"Manifest runtime dependency {name} missing valid source_in_repo")
            rejected_deps.add(name)
        try:
            norm_dep_target = xwire_config._validate_canonical_box_path(
                dep.get("box_target_path"), f"manifest.runtime_deps[{name}].box_target_path"
            )
            dep_target_norm[name] = norm_dep_target
            _register_target(f"runtime_deps[{name}]", norm_dep_target)
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Manifest runtime dependency {name} has invalid box_target_path: {exc}")
            rejected_deps.add(name)

    for owner in colliding_owners:
        if owner.startswith("runtime_deps[") and owner.endswith("]"):
            rejected_deps.add(owner[len("runtime_deps[") : -1])

    # 1. Roster integrity check (manifest metadata + authoritative profile + disk + Box)
    if (
        not isinstance(roster, dict)
        or roster.get("exists") is not True
        or not _is_valid_sha256(roster.get("sha256"))
        or not isinstance(roster.get("source_in_repo"), str)
        or not str(roster.get("source_in_repo")).strip()
    ):
        blocking_errors.append("Manifest roster is missing or lacks a valid SHA-256")
    else:
        roster_ok = "roster" not in colliding_owners
        if exp_roster_rel and roster.get("source_in_repo") != exp_roster_rel:
            blocking_errors.append(
                f"Manifest roster source_in_repo mismatch: manifest={roster.get('source_in_repo')!r} "
                f"expected={exp_roster_rel!r}"
            )
            roster_ok = False
        if roster_target_norm is None:
            blocking_errors.append("Manifest roster is missing box_target_path")
            roster_ok = False
        elif roster_target_norm != exp_roster_target:
            blocking_errors.append(
                f"Manifest roster box_target_path mismatch: manifest={roster_target_norm!r} "
                f"expected={exp_roster_target!r}"
            )
            roster_ok = False
        try:
            roster_abs = xwire_config.resolve_anchored_path(
                roster["source_in_repo"], effective_repo_root, "manifest.roster.source_in_repo"
            )
            r_handles, actual_roster_sha = xwire_config.load_roster_handles_with_sha256(roster_abs)
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Roster file verification failed on disk: {exc}")
            roster_ok = False
        else:
            if not r_handles:
                blocking_errors.append(
                    f"Roster file on disk contains 0 valid X handles: {roster['source_in_repo']}"
                )
                roster_ok = False
            elif actual_roster_sha != roster["sha256"]:
                blocking_errors.append(
                    f"Roster file SHA-256 mismatch on disk ({roster['source_in_repo']}): "
                    f"manifest={roster['sha256'][:12]} actual={actual_roster_sha[:12]}"
                )
                roster_ok = False
        if verify_roster_on_box and roster_target_norm == exp_roster_target and "roster" not in colliding_owners:
            box_roster_bytes = box_file_resolver(exp_roster_target)
            if box_roster_bytes is None:
                blocking_errors.append(f"Roster file missing on Box: {exp_roster_target}")
                roster_ok = False
            else:
                box_roster_sha = sha256_bytes(box_roster_bytes)
                if box_roster_sha != roster["sha256"]:
                    blocking_errors.append(
                        f"Roster file SHA-256 mismatch on Box ({exp_roster_target}): "
                        f"expected={roster['sha256'][:12]} actual={box_roster_sha[:12]}"
                    )
                    roster_ok = False
        if roster_ok:
            verified.append("roster")

    # 2. Rendered prompt artifact check
    exp_prompt_build_file = f"grok-bot-{effective_profile['profile']}.md"
    if (
        not isinstance(prompt_meta, dict)
        or not _is_valid_sha256(prompt_meta.get("sha256"))
        or prompt_target_norm is None
    ):
        blocking_errors.append("Manifest prompt metadata is incomplete or lacks a valid SHA-256")
    else:
        prompt_target_ok = "prompt" not in colliding_owners
        if prompt_meta.get("build_file") != exp_prompt_build_file:
            blocking_errors.append(
                f"Manifest prompt build_file mismatch: manifest={prompt_meta.get('build_file')!r} "
                f"expected={exp_prompt_build_file!r}"
            )
            prompt_target_ok = False
        if prompt_target_norm != exp_prompt_target:
            blocking_errors.append(
                f"Manifest prompt box_target_path mismatch: manifest={prompt_target_norm!r} expected={exp_prompt_target!r}"
            )
            prompt_target_ok = False
        if verify_prompt:
            p_expected = str(prompt_meta["sha256"])
            p_content = box_file_resolver(exp_prompt_target) if prompt_target_ok else None
            if prompt_target_ok:
                if p_content is None:
                    blocking_errors.append(f"Rendered prompt missing on Box: {exp_prompt_target}")
                else:
                    p_actual = sha256_bytes(p_content)
                    if p_actual != p_expected:
                        blocking_errors.append(
                            f"Rendered prompt SHA-256 mismatch on Box ({exp_prompt_target}): "
                            f"expected={p_expected[:12]} actual={p_actual[:12]}"
                        )
                    else:
                        verified.append("prompt")

    # 3. Runtime dependencies: full authoritative binding (required + optional), required_dep_names, disk & Box hashes
    exp_deps = (effective_profile.get("grok_box") or {}).get("runtime_deps") or []
    exp_deps_by_name: dict[str, dict[str, Any]] = {}
    exp_dep_norm_target: dict[str, str] = {}
    for exp_dep in exp_deps:
        if not isinstance(exp_dep, dict) or not isinstance(exp_dep.get("name"), str):
            continue
        ename = exp_dep["name"]
        exp_deps_by_name[ename] = exp_dep
        try:
            exp_dep_norm_target[ename] = xwire_config._validate_canonical_box_path(
                exp_dep.get("box_target_path"), f"profile.runtime_deps[{ename}].box_target_path"
            )
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Authoritative profile dep {ename} has invalid box_target_path: {exc}")
            rejected_deps.add(ename)

    # Check every manifest dep against authoritative profile (including optional deps)
    for mname, mdep in deps_by_name.items():
        if mname not in exp_deps_by_name:
            blocking_errors.append(f"Unexpected runtime dependency in manifest not declared by profile: {mname}")
            rejected_deps.add(mname)
            continue
        exp_dep = exp_deps_by_name[mname]
        if mname in dep_target_norm and mname in exp_dep_norm_target:
            if dep_target_norm[mname] != exp_dep_norm_target[mname]:
                blocking_errors.append(
                    f"Runtime dependency box_target_path mismatch for {mname}: "
                    f"manifest={dep_target_norm[mname]!r} expected={exp_dep_norm_target[mname]!r}"
                )
                rejected_deps.add(mname)
        if mdep.get("source_in_repo") != exp_dep.get("source_in_repo"):
            blocking_errors.append(
                f"Runtime dependency source_in_repo mismatch for {mname}: "
                f"manifest={mdep.get('source_in_repo')!r} expected={exp_dep.get('source_in_repo')!r}"
            )
            rejected_deps.add(mname)

    # Enforce profile-required deps & disk hash verification
    for ename, exp_dep in exp_deps_by_name.items():
        exp_req = exp_dep.get("required") is True
        mdep = deps_by_name.get(ename)
        if exp_req:
            if mdep is None:
                blocking_errors.append(f"Required runtime dependency missing from manifest: {ename}")
                rejected_deps.add(ename)
                continue
            if mdep.get("required") is not True:
                blocking_errors.append(f"Required runtime dependency downgraded to optional in manifest: {ename}")
                rejected_deps.add(ename)
                continue
        if mdep is None or ename in rejected_deps:
            continue
        exp_decl = exp_dep.get("declared_sha256") or exp_dep.get("expected_sha256") or exp_dep.get("sha256")
        if isinstance(exp_decl, str) and exp_decl.strip() and mdep.get("sha256") != exp_decl.strip().lower():
            if exp_req:
                blocking_errors.append(
                    f"Required runtime dependency manifest SHA-256 differs from profile for {ename}"
                )
                rejected_deps.add(ename)
                continue
        try:
            dep_src_abs = xwire_config.resolve_anchored_path(
                exp_dep["source_in_repo"], effective_repo_root, f"profile.runtime_deps[{ename}].source_in_repo"
            )
            if not dep_src_abs.is_file():
                blocking_errors.append(f"Runtime dependency source missing on disk: {exp_dep['source_in_repo']}")
                rejected_deps.add(ename)
            elif _is_valid_sha256(mdep.get("sha256")):
                disk_dep_sha = sha256_file(dep_src_abs)
                if disk_dep_sha != mdep.get("sha256"):
                    blocking_errors.append(
                        f"Runtime dependency SHA-256 mismatch on disk ({ename}): "
                        f"manifest={str(mdep.get('sha256'))[:12]} actual={disk_dep_sha[:12]}"
                    )
                    rejected_deps.add(ename)
        except xwire_config.ConfigError as exc:
            blocking_errors.append(f"Runtime dependency path invalid on disk ({ename}): {exc}")
            rejected_deps.add(ename)

    for name, dep in deps_by_name.items():
        if name in rejected_deps:
            continue
        target = dep_target_norm[name]
        expected = dep.get("sha256")
        declared = dep.get("declared_sha256")
        required = dep["required"]
        if not _is_valid_sha256(expected):
            if required:
                blocking_errors.append(f"Required Box dependency has invalid manifest SHA-256: {name}")
            else:
                degraded_disclosures.append(
                    {
                        "name": name,
                        "status": "invalid_manifest_sha256",
                        "fallback_policy": str(dep.get("fallback_policy") or "disclose"),
                    }
                )
            continue
        if declared is not None and declared != expected:
            if required:
                blocking_errors.append(
                    f"Required Box dependency declared SHA-256 mismatch for {name}: "
                    f"declared={str(declared)[:12]} manifest={str(expected)[:12]}"
                )
            else:
                degraded_disclosures.append(
                    {
                        "name": name,
                        "status": "declared_hash_mismatch",
                        "fallback_policy": str(dep.get("fallback_policy") or "disclose"),
                    }
                )
            continue
        content = box_file_resolver(target)
        if content is None:
            if required:
                blocking_errors.append(f"Required Box dependency missing: {name} ({target})")
            else:
                degraded_disclosures.append(
                    {
                        "name": name,
                        "status": "missing",
                        "fallback_policy": str(dep.get("fallback_policy") or "disclose"),
                    }
                )
            continue
        actual = sha256_bytes(content)
        if actual != expected:
            if required:
                blocking_errors.append(
                    f"Required Box dependency SHA-256 mismatch for {name}: "
                    f"expected={expected[:12]} actual={actual[:12]}"
                )
            else:
                degraded_disclosures.append(
                    {
                        "name": name,
                        "status": "hash_mismatch",
                        "fallback_policy": str(dep.get("fallback_policy") or "disclose"),
                    }
                )
            continue
        verified.append(name)

    # Enforce required_dep_names contract explicitly
    for req_name in required_dep_names or ():
        if req_name not in exp_deps_by_name or exp_deps_by_name[req_name].get("required") is not True:
            blocking_errors.append(
                f"Mandatory dependency {req_name!r} is not configured as required=true in profile"
            )
        elif req_name not in deps_by_name or deps_by_name[req_name].get("required") is not True:
            blocking_errors.append(
                f"Mandatory dependency {req_name!r} is not marked required=true in manifest"
            )
        elif req_name not in verified:
            blocking_errors.append(
                f"Mandatory dependency {req_name!r} failed Box preflight verification"
            )

    return {
        "ok": len(blocking_errors) == 0,
        "verified": verified,
        "blocking_errors": blocking_errors,
        "degraded_disclosures": degraded_disclosures,
    }


def check_box_drift(
    *,
    profile: str,
    current_box_text: str | None,
    sync_state_dir: Path,
) -> dict[str, Any]:
    """Detect unknown Box-side drift against last_verified_box_sha256 without overwriting."""
    state_file = sync_state_dir / f"{profile}.json"
    if not state_file.exists() and not state_file.is_symlink():
        return {"drift_detected": False, "reason": "no_prior_baseline"}
    if not state_file.is_file():
        return {
            "drift_detected": True,
            "reason": "invalid_baseline",
            "error": f"baseline state is not a regular file: {state_file}",
        }
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return {
            "drift_detected": True,
            "reason": "invalid_baseline",
            "error": f"corrupt baseline state JSON: {exc}",
        }
    if not isinstance(state, dict) or not _is_valid_sha256(state.get("last_verified_box_sha256")):
        return {
            "drift_detected": True,
            "reason": "invalid_baseline",
            "error": "baseline state missing valid 64-hex last_verified_box_sha256",
        }
    last_sha = str(state["last_verified_box_sha256"])
    raw_last_text = state.get("last_verified_box_text", "")
    if not isinstance(raw_last_text, str):
        return {
            "drift_detected": True,
            "reason": "invalid_baseline",
            "error": "baseline state last_verified_box_text must be a string",
        }
    last_text = raw_last_text
    if current_box_text is None:
        return {"drift_detected": True, "reason": "box_file_missing", "drift_dir": None}
    current_sha = sha256_bytes(current_box_text.encode("utf-8"))
    if current_sha != last_sha:
        drifts_dir = sync_state_dir / "drifts"
        drifts_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        diff_text = "".join(
            difflib.unified_diff(
                last_text.splitlines(keepends=True),
                current_box_text.splitlines(keepends=True),
                fromfile=f"{profile}.last_verified.md",
                tofile=f"{profile}.box_current.md",
            )
        )
        diff_path = drifts_dir / f"{profile}_{stamp}.diff"
        snap_path = drifts_dir / f"{profile}_{stamp}.last_verified.md"
        atomic_write_text(diff_path, diff_text)
        atomic_write_text(snap_path, last_text)
        return {
            "drift_detected": True,
            "reason": "box_hash_mismatch",
            "expected_sha256": last_sha,
            "actual_sha256": current_sha,
            "diff_file": str(diff_path),
            "snapshot_file": str(snap_path),
        }
    return {"drift_detected": False, "reason": "matched", "sha256": current_sha}


def _safe_resolve_under_box_root(box_root: Path, rel_parts: tuple[str, ...]) -> tuple[Path | None, str | None]:
    """Walk each path segment under box_root, rejecting any symlink or root escape."""
    root_resolved = box_root.resolve()
    cur = root_resolved
    for part in rel_parts:
        if part in ("", ".", ".."):
            return None, f"invalid path segment {part!r}"
        cur = cur / part
        if cur.is_symlink():
            return None, f"symlink rejected under --box-root: {cur}"
    try:
        final = cur.resolve()
    except OSError as exc:
        return None, f"unable to resolve path under --box-root: {exc}"
    if not final.is_relative_to(root_resolved):
        return None, f"path escapes --box-root: {final}"
    return final, None


def _build_box_root_resolver(
    box_root: Path,
    box_workdir: str,
    escape_errors: list[str],
    *,
    box_release_dir: str | None = None,
):
    """Build a box_file_resolver strictly confined inside --box-root (rejects symlinks/escape)."""
    root_resolved = box_root.resolve()
    norm_workdir = box_workdir.rstrip("/")
    norm_release_dir = box_release_dir.rstrip("/") if box_release_dir else None

    def _resolve(box_target_path: str) -> bytes | None:
        try:
            norm = xwire_config._validate_canonical_box_path(box_target_path, "box_target_path")
        except xwire_config.ConfigError as exc:
            escape_errors.append(str(exc))
            return None
        candidates: list[tuple[str, ...]] = [tuple(norm.lstrip("/").split("/"))]
        if norm.startswith(norm_workdir + "/"):
            rel_work = norm[len(norm_workdir) + 1 :]
            candidates.append(tuple(rel_work.split("/")))
        if norm_release_dir and norm.startswith(norm_release_dir + "/"):
            rel_release = norm[len(norm_release_dir) + 1 :]
            candidates.append(tuple(rel_release.split("/")))
        for parts in candidates:
            resolved_p, err = _safe_resolve_under_box_root(root_resolved, parts)
            if err is not None:
                escape_errors.append(f"{box_target_path}: {err}")
                return None
            if resolved_p is not None and resolved_p.is_file():
                try:
                    return resolved_p.read_bytes()
                except OSError as exc:
                    escape_errors.append(f"{box_target_path}: read error: {exc}")
                    return None
        return None

    return _resolve


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Render deterministic single-file Grok Box prompts.")
    parser.add_argument("--profile", help="Profile name (loads profiles/<name>.yaml)")
    parser.add_argument("--profile-file", help="Explicit path to a profile YAML file")
    parser.add_argument("--all", action="store_true", help="Render all local profiles/*.yaml (excluding example.yaml)")
    parser.add_argument("--out-dir", help="Output directory (default: PROJECT_ROOT/build)")
    parser.add_argument(
        "--publish-release-dir",
        help="Double-render, preflight, freeze release files, and atomically write release-index-<profile>.json here",
    )
    parser.add_argument("--data-root", help="Override DATA_ROOT")
    parser.add_argument("--wiki-root", help="Override WIKI_ROOT")
    parser.add_argument("--include-timestamp", action="store_true", help="Include UTC timestamp in header (non-deterministic)")
    # Preflight verification CLI
    parser.add_argument(
        "--verify-preflight",
        metavar="MANIFEST_JSON",
        help="Verify a build/manifest-<profile>.json against authoritative profile and local/Box files",
    )
    parser.add_argument(
        "--box-root",
        help="Optional local Box root directory for --verify-preflight (strictly symlink- & containment-checked)",
    )
    # Drift check CLI
    parser.add_argument(
        "--check-drift",
        metavar="PROFILE",
        help="Check Box prompt drift against sync-state baseline (exits 2 on drift)",
    )
    parser.add_argument(
        "--box-prompt-file",
        help="Path to current Box prompt file for --check-drift",
    )
    parser.add_argument(
        "--sync-state-dir",
        help="Sync state directory for --check-drift (default: DATA_ROOT/xwire-sync-state)",
    )
    # Roster export CLI
    parser.add_argument(
        "--export-roster",
        metavar="SOURCE_MD",
        help="Export a Markdown roster file to structured JSON",
    )
    parser.add_argument("--roster-out", help="Output JSON path for --export-roster")
    parser.add_argument("--list-id", help="List ID metadata for --export-roster")
    parser.add_argument("--list-label", default="", help="List label metadata for --export-roster")
    parser.add_argument(
        "--complete-snapshot",
        action="store_true",
        help="Mark exported roster as complete_snapshot (only allowed for markdown_table parses)",
    )
    args = parser.parse_args(argv)

    if args.verify_preflight:
        manifest_path = Path(args.verify_preflight)
        if not manifest_path.is_file():
            sys.exit(f"Manifest file not found: {manifest_path}")
        try:
            manifest_doc = xwire_bundle.loads(manifest_path.read_bytes())
        except Exception as exc:
            sys.exit(f"Failed to parse manifest JSON {manifest_path}: {exc}")
        exp_prof: dict[str, Any] | None = None
        if args.profile_file:
            try:
                exp_prof = xwire_config.load_profile(
                    profile_file=args.profile_file,
                    data_root_arg=args.data_root,
                    wiki_root_arg=args.wiki_root,
                )
            except xwire_config.ConfigError as exc:
                sys.exit(f"Preflight failed to load --profile-file: {exc}")
        elif isinstance(manifest_doc, dict) and isinstance(manifest_doc.get("profile"), str):
            try:
                exp_prof = xwire_config.load_profile(
                    name=manifest_doc["profile"],
                    data_root_arg=args.data_root,
                    wiki_root_arg=args.wiki_root,
                )
            except xwire_config.ConfigError:
                exp_prof = None

        escape_errors: list[str] = []
        if args.box_root:
            box_root_p = Path(args.box_root)
            if not box_root_p.is_dir():
                sys.exit(f"--box-root directory not found: {box_root_p}")
            box_wd = (
                (exp_prof.get("grok_box") or {}).get("box_workdir")
                if exp_prof is not None
                else f"/home/box/{manifest_doc.get('profile', 'unknown')}-daily"
            )
            box_rd = (
                (exp_prof.get("grok_box") or {}).get("box_release_dir")
                if exp_prof is not None
                else None
            )
            resolver = _build_box_root_resolver(box_root_p, str(box_wd), escape_errors, box_release_dir=box_rd)
            mode_label = "box_root"
        else:
            # Verify against trusted canonical local build/ & repo paths from authoritative profile
            # (never trust manifest build_file / source_in_repo to pick local files).
            local_map: dict[str, Path] = {}
            if exp_prof is not None:
                exp_box = exp_prof.get("grok_box") or {}
                exp_paths = exp_prof.get("paths") or {}
                canonical_prompt_file = manifest_path.parent / f"grok-bot-{exp_prof['profile']}.md"
                if exp_box.get("prompt_box_target_path"):
                    local_map[str(exp_box["prompt_box_target_path"])] = canonical_prompt_file
                if exp_box.get("box_roster_path") and exp_paths.get("roster_path"):
                    local_map[str(exp_box["box_roster_path"])] = Path(str(exp_paths["roster_path"]))
                for d_item in exp_box.get("runtime_deps") or []:
                    if isinstance(d_item, dict) and d_item.get("box_target_path") and d_item.get("resolved_source_path"):
                        local_map[str(d_item["box_target_path"])] = Path(str(d_item["resolved_source_path"]))

            def _local_resolver(target: str) -> bytes | None:
                p = local_map.get(target)
                if p is None or not p.is_file():
                    return None
                return p.read_bytes()

            resolver = _local_resolver
            mode_label = "local_build_artifacts"

        pf = verify_box_preflight(
            manifest_doc,
            resolver,
            expected_profile=exp_prof,
        )
        if escape_errors:
            pf["blocking_errors"].extend(escape_errors)
            pf["ok"] = False
        pf["mode"] = mode_label
        print(json.dumps(pf, ensure_ascii=False, indent=2))
        if not pf["ok"]:
            sys.exit(1)
        return

    if args.check_drift:
        if not args.box_prompt_file:
            parser.error("--check-drift requires --box-prompt-file <path>")
        box_p = Path(args.box_prompt_file)
        cur_text = box_p.read_text(encoding="utf-8") if box_p.is_file() else None
        sync_dir = (
            Path(args.sync_state_dir)
            if args.sync_state_dir
            else (xwire_config.resolve_data_root(args.data_root) / "xwire-sync-state")
        )
        drift_res = check_box_drift(
            profile=args.check_drift,
            current_box_text=cur_text,
            sync_state_dir=sync_dir,
        )
        print(json.dumps(drift_res, ensure_ascii=False, indent=2))
        if drift_res.get("drift_detected"):
            sys.exit(2)
        return

    if args.export_roster:
        if not args.roster_out or not args.profile:
            parser.error("--export-roster requires --roster-out <target.json> and --profile <name>")
        try:
            doc = xwire_config.export_roster_json(
                args.export_roster,
                args.roster_out,
                profile=args.profile,
                list_id=args.list_id,
                list_label=args.list_label,
                complete_snapshot=bool(args.complete_snapshot),
            )
        except xwire_config.ConfigError as exc:
            sys.exit(f"Roster export failed: {exc}")
        if doc.get("parse_mode") != "markdown_table":
            print(
                f"WARNING: roster exported using fallback parse_mode={doc.get('parse_mode')!r} "
                f"(roster_completeness={doc.get('roster_completeness')!r}); review handles before production fx-hybrid.",
                file=sys.stderr,
            )
        print(
            json.dumps(
                {
                    "roster_out": str(Path(args.roster_out).resolve()),
                    "profile": doc["profile"],
                    "list_id": doc["list_id"],
                    "count": doc["count"],
                    "parse_mode": doc["parse_mode"],
                    "roster_completeness": doc["roster_completeness"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    targets: list[tuple[str | None, str | None]] = []
    if args.all:
        profiles_dir = xwire_config.PROJECT_ROOT / "profiles"
        for p in sorted(profiles_dir.glob("*.yaml")):
            if p.name == "example.yaml":
                continue
            targets.append((None, str(p)))
        if not targets:
            sys.exit(f"No local profile YAML files found in {profiles_dir} (excluding example.yaml)")
    elif args.profile_file:
        targets.append((None, args.profile_file))
    elif args.profile:
        targets.append((args.profile, None))
    else:
        parser.error("Provide --profile <name>, --profile-file <path>, or --all")

    out_dir = Path(args.out_dir) if args.out_dir else None
    publish_dir = Path(args.publish_release_dir) if args.publish_release_dir else None
    results = []
    for pname, pfile in targets:
        try:
            validated = xwire_config.load_profile(
                pname,
                profile_file=pfile,
                data_root_arg=args.data_root,
                wiki_root_arg=args.wiki_root,
            )
            if publish_dir is not None:
                pub = publish_release(validated, release_out_dir=publish_dir)
                results.append({k: v for k, v in pub.items() if k != "index"})
                continue
            res = render_profile(
                validated,
                out_dir=out_dir,
                include_timestamp=args.include_timestamp,
            )
        except (xwire_config.ConfigError, RenderError) as exc:
            sys.exit(f"Render failed: {exc}")
        results.append(
            {
                "profile": res["profile"],
                "prompt_path": res["prompt_path"],
                "manifest_path": res["manifest_path"],
                "bytes": res["bytes"],
                "chars": res["chars"],
                "lines": res["lines"],
                "legacy_baseline_bytes": res["legacy_baseline_bytes"],
                "delta_vs_baseline_pct": res["delta_vs_baseline_pct"],
                "prompt_sha256": res["prompt_sha256"],
                "source_sha256": res["source_sha256"],
            }
        )
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

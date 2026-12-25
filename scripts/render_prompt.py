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
        if notes:
            lines.append(f"   - 说明：{notes}")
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
) -> str:
    payload = {
        "template_sha256": sha256_bytes(template_bytes),
        "runbook_sha256": sha256_bytes(runbook_bytes),
        "profile_context": _strip_runtime_abs_paths_for_fingerprint(sanitized_profile_context),
        "runtime_deps_sha256": dep_hashes,
        "roster_sha256": roster_sha256,
    }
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
        src_path = Path(dep["resolved_source_path"])
        if not src_path.is_file():
            raise RenderError(f"Runtime dependency source not found: {src_path}")
        digest = sha256_file(src_path)
        declared_sha = dep.get("declared_sha256") or dep.get("expected_sha256") or dep.get("sha256")
        if isinstance(declared_sha, str) and declared_sha.strip():
            declared_norm = declared_sha.strip().lower()
            if declared_norm != digest:
                if bool(dep.get("required", False)):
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
            "required": bool(dep.get("required", False)),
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
    )

    profile_name = sanitized_ctx["profile"]
    box = sanitized_ctx["grok_box"]
    cp = box["collection_policy"]
    ed = box["editorial"]
    paths = sanitized_ctx["paths"]
    si = sanitized_ctx["source_identity"]
    manifest_name = f"manifest-{profile_name}.json"
    box_workdir = str(box.get("box_workdir") or f"/home/box/{profile_name}-daily").rstrip("/")
    manifest_box_target_path = f"{box_workdir}/{manifest_name}"
    hourly_reconciliation_b3_note = (
        "（本配置要求按小时计数对账：传入全部 `--counts c1.json c2.json ...`）"
        if cp.get("require_hourly_reconciliation")
        else "（本配置不要求按小时计数对账，无需传 `--counts`）"
    )

    timestamp_line = (
        f"\n  rendered_at_utc : {dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
        if include_timestamp
        else ""
    )
    max_chars = ed.get("max_chars")
    max_chars_hint = f"全文不超过 {max_chars} 汉字；平淡日缩短篇幅，禁止凑数。" if max_chars else "平淡日缩短篇幅，禁止凑数。"

    box_prompt_filename = str(box.get("box_prompt_filename") or f"grok-bot-{profile_name}.md")
    xwire_repo_display = _display_host_path(str(proj))
    grok_pack_dir_display = _display_host_path(str(validated_profile["paths"]["grok_pack_dir"])).rstrip("/")

    core_runbook_text = runbook_bytes.decode("utf-8")
    core_runbook_text = (
        core_runbook_text.replace("{{profile}}", profile_name)
        .replace("{{reports_subdir}}", paths["reports_subdir"])
        .replace("{{grok_pack_subdir}}", paths["grok_pack_subdir"])
        .replace("{{grok_pack_dir_display}}", grok_pack_dir_display)
        .replace("{{manifest_box_target_path}}", manifest_box_target_path)
        .replace("{{hourly_reconciliation_b3_note}}", hourly_reconciliation_b3_note)
        .replace("{{list_tag_prefix}}", si["list_tag_prefix"])
        .replace("{{xwire_repo_display}}", xwire_repo_display)
        .replace("{{box_prompt_filename}}", box_prompt_filename)
    )

    schedule_prompt_rendered = (
        str(ed.get("schedule_prompt") or "")
        .strip()
        .replace("{{grok_pack_dir_display}}", grok_pack_dir_display)
        .replace("{{xwire_repo_display}}", xwire_repo_display)
    )

    replacements = {
        "{{profile}}": profile_name,
        "{{rule_version}}": sanitized_ctx["rule_version"],
        "{{source_sha256}}": source_sha256,
        "{{manifest_ref}}": manifest_name,
        "{{manifest_box_target_path}}": manifest_box_target_path,
        "{{hourly_reconciliation_b3_note}}": hourly_reconciliation_b3_note,
        "{{xwire_repo_display}}": xwire_repo_display,
        "{{grok_pack_dir_display}}": grok_pack_dir_display,
        "{{timestamp_line}}": timestamp_line,
        "{{title}}": sanitized_ctx["title"],
        "{{schedule_hint}}": sanitized_ctx["schedule_hint"] or "按定时任务触发",
        "{{box_workdir}}": box_workdir,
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
            "box_target_path": f"{box_workdir}/{box.get('box_prompt_filename', prompt_filename)}",
            "sha256": prompt_sha256,
            "bytes": len(rendered_bytes),
            "chars": len(rendered),
            "lines": rendered.count("\n") + 1,
            "legacy_baseline_bytes": baseline_bytes,
            "delta_vs_baseline_pct": delta_pct,
        },
        "roster": {
            "source_in_repo": paths["roster_file"],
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


def _is_valid_sha256(val: Any) -> bool:
    return isinstance(val, str) and bool(re.fullmatch(r"[0-9a-f]{64}", val))


def verify_box_preflight(
    manifest: dict[str, Any],
    box_file_resolver: Any,
    *,
    verify_prompt: bool = True,
    repo_root: Path | None = None,
    expected_profile: dict[str, Any] | None = None,
    required_dep_names: tuple[str, ...] = ("process_x_pages",),
) -> dict[str, Any]:
    """Verify roster integrity, rendered prompt, declared hashes, and Box runtime deps.

    `box_file_resolver(box_target_path: str) -> bytes | None` reads target files on Box.
    Fail-closed by default: even when `repo_root` and `expected_profile` are omitted,
    anchors to `xwire_config.PROJECT_ROOT`, loads `profiles/<profile>.yaml`, verifies the
    on-disk roster file (handle count + SHA-256), and enforces every `required: true`
    runtime dependency declared in that profile.
    """
    blocking_errors: list[str] = []
    degraded_disclosures: list[dict[str, str]] = []
    verified: list[str] = []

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

    # Enforce exact profile identity match on BOTH explicit and default-loaded branches
    if effective_profile is not None:
        exp_pname = effective_profile.get("profile")
        if not isinstance(manifest_profile, str) or manifest_profile != exp_pname:
            blocking_errors.append(
                f"Manifest profile mismatch: manifest={manifest_profile!r} expected={exp_pname!r} (fail-closed)"
            )
            effective_profile = None

    # Fail closed immediately when no trusted profile anchor is available (no resolver calls, no verified items)
    if effective_profile is None:
        return {
            "ok": False,
            "verified": [],
            "blocking_errors": blocking_errors,
            "degraded_disclosures": degraded_disclosures,
        }

    # 1. Roster integrity check (manifest metadata + authoritative profile + actual on-disk file)
    roster = manifest.get("roster")
    if (
        not isinstance(roster, dict)
        or not roster.get("exists")
        or not _is_valid_sha256(roster.get("sha256"))
        or not isinstance(roster.get("source_in_repo"), str)
        or not str(roster.get("source_in_repo")).strip()
    ):
        blocking_errors.append("Manifest roster is missing or lacks a valid SHA-256")
    else:
        roster_ok = True
        exp_roster_rel = (effective_profile.get("paths") or {}).get("roster_file")
        if exp_roster_rel and roster.get("source_in_repo") != exp_roster_rel:
            blocking_errors.append(
                f"Manifest roster source_in_repo mismatch: manifest={roster.get('source_in_repo')!r} "
                f"expected={exp_roster_rel!r}"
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
        if roster_ok:
            verified.append("roster")

    # 2. Rendered prompt artifact check
    prompt_meta = manifest.get("prompt")
    if not isinstance(prompt_meta, dict) or not _is_valid_sha256(prompt_meta.get("sha256")) or not prompt_meta.get("box_target_path"):
        blocking_errors.append("Manifest prompt metadata is incomplete or lacks a valid SHA-256")
    else:
        prompt_target_ok = True
        p_target = str(prompt_meta["box_target_path"])
        box_cfg = effective_profile.get("grok_box") or {}
        exp_prompt_filename = box_cfg.get("box_prompt_filename") or f"grok-bot-{effective_profile['profile']}.md"
        exp_prompt_target = f"{box_cfg.get('box_workdir')}/{exp_prompt_filename}"
        if p_target != exp_prompt_target:
            blocking_errors.append(
                f"Manifest prompt box_target_path mismatch: manifest={p_target!r} expected={exp_prompt_target!r}"
            )
            prompt_target_ok = False
        if verify_prompt:
            p_expected = str(prompt_meta["sha256"])
            p_content = box_file_resolver(p_target)
            if p_content is None:
                blocking_errors.append(f"Rendered prompt missing on Box: {p_target}")
            else:
                p_actual = sha256_bytes(p_content)
                if p_actual != p_expected:
                    blocking_errors.append(
                        f"Rendered prompt SHA-256 mismatch on Box ({p_target}): "
                        f"expected={p_expected[:12]} actual={p_actual[:12]}"
                    )
                elif prompt_target_ok:
                    verified.append("prompt")

    # 3. Runtime dependencies (required-set completeness + on-disk source + declared hash + Box actual hash)
    deps = manifest.get("runtime_deps")
    if not isinstance(deps, list) or len(deps) == 0:
        blocking_errors.append("Manifest runtime_deps is missing or empty")
        deps = []

    deps_by_name: dict[str, dict[str, Any]] = {}
    for dep in deps:
        if isinstance(dep, dict) and isinstance(dep.get("name"), str) and dep["name"]:
            deps_by_name[dep["name"]] = dep

    rejected_deps: set[str] = set()
    exp_deps = (effective_profile.get("grok_box") or {}).get("runtime_deps") or []
    for exp_dep in exp_deps:
        if not bool(exp_dep.get("required")):
            continue
        ename = exp_dep["name"]
        mdep = deps_by_name.get(ename)
        if mdep is None:
            blocking_errors.append(f"Required runtime dependency missing from manifest: {ename}")
            rejected_deps.add(ename)
        elif not bool(mdep.get("required")):
            blocking_errors.append(f"Required runtime dependency downgraded to optional in manifest: {ename}")
            rejected_deps.add(ename)
        elif mdep.get("box_target_path") != exp_dep.get("box_target_path"):
            blocking_errors.append(
                f"Required runtime dependency box_target_path mismatch for {ename}: "
                f"manifest={mdep.get('box_target_path')!r} expected={exp_dep.get('box_target_path')!r}"
            )
            rejected_deps.add(ename)
        elif mdep.get("source_in_repo") != exp_dep.get("source_in_repo"):
            blocking_errors.append(
                f"Required runtime dependency source_in_repo mismatch for {ename}: "
                f"manifest={mdep.get('source_in_repo')!r} expected={exp_dep.get('source_in_repo')!r}"
            )
            rejected_deps.add(ename)
        else:
            exp_decl = exp_dep.get("declared_sha256") or exp_dep.get("expected_sha256") or exp_dep.get("sha256")
            if isinstance(exp_decl, str) and exp_decl.strip() and mdep.get("sha256") != exp_decl.strip().lower():
                blocking_errors.append(
                    f"Required runtime dependency manifest SHA-256 differs from profile for {ename}"
                )
                rejected_deps.add(ename)
            try:
                dep_src_abs = xwire_config.resolve_anchored_path(
                    exp_dep["source_in_repo"], effective_repo_root, f"profile.runtime_deps[{ename}].source_in_repo"
                )
                if not dep_src_abs.is_file():
                    blocking_errors.append(f"Required runtime dependency source missing on disk: {exp_dep['source_in_repo']}")
                    rejected_deps.add(ename)
                elif _is_valid_sha256(mdep.get("sha256")):
                    disk_dep_sha = sha256_file(dep_src_abs)
                    if disk_dep_sha != mdep.get("sha256"):
                        blocking_errors.append(
                            f"Required runtime dependency SHA-256 mismatch on disk ({ename}): "
                            f"manifest={str(mdep.get('sha256'))[:12]} actual={disk_dep_sha[:12]}"
                        )
                        rejected_deps.add(ename)
            except xwire_config.ConfigError as exc:
                blocking_errors.append(f"Required runtime dependency path invalid on disk ({ename}): {exc}")
                rejected_deps.add(ename)

    for dep in deps:
        name = dep["name"]
        target = dep["box_target_path"]
        expected = dep.get("sha256")
        declared = dep.get("declared_sha256")
        required = bool(dep.get("required"))
        if name in rejected_deps:
            continue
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
    if not state_file.is_file():
        return {"drift_detected": False, "reason": "no_prior_baseline"}
    state = json.loads(state_file.read_text(encoding="utf-8"))
    last_sha = state.get("last_verified_box_sha256")
    last_text = state.get("last_verified_box_text", "")
    if current_box_text is None:
        return {"drift_detected": True, "reason": "box_file_missing", "drift_dir": None}
    current_sha = sha256_bytes(current_box_text.encode("utf-8"))
    if last_sha and current_sha != last_sha:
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


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Render deterministic single-file Grok Box prompts.")
    parser.add_argument("--profile", help="Profile name (loads profiles/<name>.yaml)")
    parser.add_argument("--profile-file", help="Explicit path to a profile YAML file")
    parser.add_argument("--all", action="store_true", help="Render all local profiles/*.yaml (excluding example.yaml)")
    parser.add_argument("--out-dir", help="Output directory (default: PROJECT_ROOT/build)")
    parser.add_argument("--data-root", help="Override DATA_ROOT")
    parser.add_argument("--wiki-root", help="Override WIKI_ROOT")
    parser.add_argument("--include-timestamp", action="store_true", help="Include UTC timestamp in header (non-deterministic)")
    args = parser.parse_args(argv)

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
    results = []
    for pname, pfile in targets:
        try:
            validated = xwire_config.load_profile(
                pname,
                profile_file=pfile,
                data_root_arg=args.data_root,
                wiki_root_arg=args.wiki_root,
            )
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

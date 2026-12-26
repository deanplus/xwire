"""Immutable xurl task plan and conservative evidence interpretation (no API calls)."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

from xwire_bundle import digest, loads, require


def task(spec, kind):
    return dict(kind=kind, **{k: spec[k] for k in
                ("tag", "query", "start_time", "end_time", "max_pages", "max_results", "sort_order") if k in spec})


def assess(plan, groups, coverage, supplemental=()):
    indexed = {g["tag"]: g for g in groups}
    require(len(indexed) == len(groups) and len(plan["tasks"]) == len({t["tag"] for t in plan["tasks"]})
            and set(indexed) <= {t["tag"] for t in plan["tasks"]}, "unexpected or duplicate task")
    tasks = []
    for t in plan["tasks"]:
        g = indexed.get(t["tag"], {})
        status, stop = g.get("status"), g.get("stop_reason", "missing")
        tail = bool(g.get("has_more_token"))
        pages = g.get("pages", 0)
        issues = []
        if not pages or pages != len(g.get("page_files", [])):
            issues.append("missing_pages")
        if any(g.get(key) != t.get(key) for key in ("query", "start_time", "end_time")):
            issues.append("binding_mismatch")
        for key in ("malformed_count", "partial_errors_count", "contract_error_handles_count",
                    "fallback_cap_exceeded", "partial_roster_override", "out_of_window_dropped"):
            if g.get(key):
                issues.append(key)
        sampled = (t["kind"] == "sample" and pages == t["max_pages"] == 1 and tail
                   and status == "partial" and stop == "max_pages_reached")
        if not sampled and (status not in ("complete", "empty") or tail):
            issues.append(stop)
        if t["kind"] == "roster":
            # A handle timeline cannot demonstrate official list exhaustion.
            issues.append("official_coverage_unknown")
        tasks.append(dict(tag=t["tag"], kind=t["kind"], pages=pages, count=g.get("raw_count", 0),
                          target=[t["start_time"], t["end_time"]], status=status, stop=stop, tail=tail,
                          met=not issues, reasons=issues))
    gaps = {k: coverage[k] for k in ("unscanned_history", "unrecoverable_gap") if coverage.get(k)}
    if plan["target_start"] != plan["effective_start"]:
        gaps["clipped"] = [plan["target_start"], plan["effective_start"]]
    status = ("failed" if not any(t["pages"] and t["kind"] != "gap_reuse" for t in tasks) else
              "partial" if gaps or any(not t["met"] for t in tasks) else "met")
    supplements = [dict(tag=g["tag"], kind=g.get("kind"), status=g.get("status"),
                        window=[g.get("start_time"), g.get("end_time")], run_id=g.get("query_run_id"),
                        foreign_baseline=g.get("fetch_baseline_id") != plan.get("baseline_id"))
                   for g in supplemental]
    return dict(version=2, plan_status=status, tasks=tasks, gaps=gaps, supplemental=supplements)


def binding(m):
    return digest({k: m.get(k) for k in ("profile", "report_date", "mode", "list_backend", "fetch_baseline_id",
                   "cutoff_bj", "window_start_bj", "prev_cutoff_bj", "collection_plan", "fetch_groups", "fx_hybrid")})


def attach(manifest, plan):
    plan = dict(plan, baseline_id=manifest["fetch_baseline_id"])
    manifest["collection_plan"] = plan
    manifest["collection_plan_sha256"] = digest(plan)
    manifest["baseline_sha256"] = binding(manifest)
    manifest["coverage_detail"] = assess(plan, manifest["fetch_groups"], manifest["coverage"])


def checked(path, root):
    require(path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(root.resolve()),
            "missing or unsafe evidence " + path.name)
    return path.read_bytes()


class BaselineError(SystemExit):
    """Invalid plan or original evidence. Never fall back to a fresh request."""


def verify(root: Path, m: dict, *, pending_merge=False):
    """Validate before reuse. Recompute from immutable fetch, never today's profile."""
    base = m.get("fetch_baseline_id", "")
    markers = ("collection_plan", "collection_plan_sha256", "baseline_sha256", "coverage_detail")
    if (not any(k in m for k in markers) and not str(base).startswith("v2_")
            and not str(m.get("run_id", "")).startswith(("v2_", "m_v2_"))
            and not str(m.get("tweets_file")).startswith(("runs/v2_", "runs/m_v2_"))):
        return None
    try:
        require(isinstance(base, str) and re.fullmatch(r"v2_[A-Za-z0-9_]+", base), "invalid fetch_baseline_id")
        require(not (root / "runs").is_symlink() and not (root / "pages").is_symlink(), "unsafe evidence directory")
        require(re.fullmatch(r"(?:m_)?v2_[A-Za-z0-9_]+", m["run_id"]), "invalid snapshot ID")
        b = loads(checked(root / "runs" / (base + "_manifest.json"), root))
        if not pending_merge:
            sibling = b if m["run_id"] == base else loads(checked(
                root / "runs" / (m["run_id"] + "_manifest.json"), root))
            # Ad hoc queries may refresh cost/author statistics in manifest.json only.
            fields = ("run_id", "fetch_baseline_id", "tweets_sha256", "tweets_file", "groups", "run_status",
                      "merged_unique_tweets", "coverage", "coverage_detail", "collection_plan_sha256",
                      "adopted_legacy_queries", "adopted_query_run_ids")
            require(all(m.get(k) == sibling.get(k) for k in fields), "versioned snapshot metadata changed")
        plan = b["collection_plan"]
        require(plan["version"] == 2 and b["run_id"] == plan["baseline_id"] == base
                and b["collection_plan_sha256"] == m["collection_plan_sha256"] == digest(plan)
                and b["baseline_sha256"] == m["baseline_sha256"] == binding(m) == binding(b),
                "fetch plan or group binding changed")
        require(m["tweets_file"] == f"runs/{m['run_id']}_tweets.json", "snapshot identity")
        for key in ("unscanned_history", "unrecoverable_gap", "omitted_sources"):
            require(m["coverage"].get(key) == b["coverage"].get(key), "coverage changed")
        groups = b["fetch_groups"]
        require(m["groups"][:len(groups)] == groups and b["groups"] == groups, "fetch groups changed")
        for g in groups:
            for name in g["page_files"]:
                require(Path(name).name == name, "unsafe page name")
                raw = checked(root / "pages" / name, root / "pages")
                require(hashlib.sha256(raw).hexdigest() == g["page_sha256s"][name], "fetch page integrity")
        require(b["tweets_file"] == f"runs/{base}_tweets.json" and hashlib.sha256(
            checked(root / b["tweets_file"], root)).hexdigest() == b["tweets_sha256"], "fetch snapshot integrity")
        require(b["coverage_detail"] == assess(plan, groups, b["coverage"]), "baseline detail changed")
        expected = assess(plan, groups, b["coverage"], m["groups"][len(groups):])
        require(expected == m["coverage_detail"], "coverage detail changed")
        require(m["run_status"] == m["coverage"]["status"] and
                (b["run_status"] != "partial" or m["run_status"] == "partial"), "status upgrade")
        return b
    except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        raise BaselineError(f"Snapshot check failed: invalid fetch baseline: {exc}") from exc


def describe(m):
    d = m.get("coverage_detail")
    if not d:
        return "Plan: legacy_unknown"
    rows = [f"Plan: {d['plan_status']} | gaps={d['gaps']}"]
    for t in d["tasks"]:
        label = "met" if t["met"] else ",".join(t["reasons"])
        rows.append(f"  {t['tag']} {t['kind']} {label} pages={t['pages']} count={t['count']} tail={t['tail']} "
                    f"window={t['target'][0]}..{t['target'][1]}")
    for s in d["supplemental"]:
        rows.append(f"  supplemental {s['kind']} {s['tag']} {s['status']} window={s['window']} "
                    f"foreign_baseline={s['foreign_baseline']}")
    return "\n".join(rows)

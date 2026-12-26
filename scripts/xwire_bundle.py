"""Shared, standard-library-only reader and strict validator for Box v2 (bundle v2/v3) evidence packs."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re

BJ = dt.timezone(dt.timedelta(hours=8))
UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)

MARKERS = {
    "bundle_version",
    "verification",
    "audit",
    "evidence_tweets",
    "coverage_detail",
    "plan_status",
    "active_gaps",
    "expired_gaps",
    "history_warnings",
    "parent_identity",
    "candidate_sealed",
    "delivery_status",
}
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
ID = re.compile(r"[0-9]{1,20}")
HASH = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
PROFILE_RE = re.compile(r"[A-Za-z0-9_-]{1,48}")
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ALLOWED_ENVIRONMENTS = ("shadow",)
GAP_STATUSES = ("active", "rechecked_unverified")
HISTORY_STATUSES = ("clean", "active_gaps", "unverified_only", "expired_warnings", "unknown_origin")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def is_int(val):
    return type(val) is int


def match(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def loads(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    def number(value):
        n = float(value)
        require(math.isfinite(n), "nonfinite number")
        return n

    return json.loads(raw, object_pairs_hook=unique, parse_float=number, parse_constant=number)


def digest(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def timestamp(value):
    require(isinstance(value, str), "timestamp required")
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(parsed.tzinfo is not None, "naive timestamp")
    return parsed


def _instant(value):
    return timestamp(value).astimezone(UTC)


def _valid_date_str(value):
    if not match(DATE_RE, value):
        return False
    try:
        return dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _validate_interval(interval, label="interval"):
    require(isinstance(interval, list) and len(interval) == 2, f"invalid {label}")
    a, b = _instant(interval[0]), _instant(interval[1])
    require(a < b, f"empty or inverted {label}")
    return a, b


def _validate_safe_relpath(raw_path):
    require(isinstance(raw_path, str) and bool(raw_path) and not raw_path.startswith("/")
            and "\\" not in raw_path, "invalid page path")
    p = Path(raw_path)
    parts = p.parts
    require(bool(parts) and str(p) == raw_path and all(part not in ("", ".", "..") for part in parts),
            "unsafe page path")
    return parts


def _validate_gap_entry(row, *, expired=False):
    require(isinstance(row, dict), "invalid gap record")
    if expired:
        require(isinstance(row.get("source_family"), str) and bool(row["source_family"].strip())
                and isinstance(row.get("source"), str) and bool(row["source"].strip())
                and isinstance(row.get("policy_sha256"), str) and match(HASH, row["policy_sha256"])
                and row.get("recoverable") is False
                and is_int(row.get("interval_count")) and row["interval_count"] >= 1
                and isinstance(row.get("reasons"), list) and bool(row["reasons"])
                and all(isinstance(r, str) and r.strip() for r in row["reasons"]),
                "invalid expired gap summary")
        a, b = _instant(row.get("earliest_utc")), _instant(row.get("latest_utc"))
        require(a < b, "invalid expired gap range")
        # Content-free check: no tweet bodies or arbitrary raw arrays
        require(set(row) <= {"source_family", "source", "query", "policy_sha256", "earliest_utc",
                             "latest_utc", "interval_count", "reasons", "recoverable"},
                "unexpected field in expired gap")
        return
    require(isinstance(row.get("source_family"), str) and bool(row["source_family"].strip())
            and isinstance(row.get("source"), str) and bool(row["source"].strip())
            and isinstance(row.get("reason"), str) and bool(row["reason"].strip())
            and isinstance(row.get("policy_sha256"), str) and match(HASH, row["policy_sha256"])
            and row.get("status") in GAP_STATUSES
            and is_int(row.get("recheck_count")) and row["recheck_count"] >= 0,
            "invalid active gap record")
    _validate_interval(row.get("interval"), "gap interval")
    require(row.get("query") is None or isinstance(row.get("query"), str), "invalid gap query")
    if row["status"] == "rechecked_unverified":
        require(isinstance(row.get("unverified_reason"), str) and bool(row["unverified_reason"].strip())
                and row["recheck_count"] >= 1, "invalid rechecked_unverified gap")
    require(set(row) <= {"source_family", "source", "query", "policy_sha256", "reason",
                         "interval", "status", "recheck_count", "unverified_reason"},
            "unexpected field in active gap")


def _validate_history_warning(row):
    require(isinstance(row, dict), "invalid history warning")
    require(isinstance(row.get("kind"), str) and bool(row["kind"].strip())
            and isinstance(row.get("source"), str) and bool(row["source"].strip())
            and isinstance(row.get("reason"), str) and bool(row["reason"].strip()),
            "invalid history warning fields")
    require(set(row) <= {"kind", "source", "reason", "interval", "earliest_utc", "latest_utc",
                         "interval_count", "recoverable"}, "unexpected field in history warning")
    if row.get("interval") is not None:
        _validate_interval(row["interval"], "warning interval")


def compute_data_state_sha256(state):
    """Canonical digest of continuation-relevant data fields in parent state.json.

    Intentionally excludes delivery flags (wiki/pack/chat), heartbeats, alerts, and
    evictable managed_dates entries so non-data updates never invalidate in-flight runs.
    """
    require(isinstance(state, dict), "state must be a dict")
    lc = state.get("last_confirmed")
    lc_data = None
    if lc is not None:
        require(isinstance(lc, dict), "last_confirmed must be a dict or null")
        lc_data = {
            "run_id": lc.get("run_id"),
            "report_date": lc.get("report_date"),
            "sequence": lc.get("sequence"),
            "effective_cutoff": lc.get("effective_cutoff"),
            "contract_sha256": lc.get("contract_sha256"),
            "bundle_version": lc.get("bundle_version"),
            "bundle_sha256": lc.get("bundle_sha256"),
            "brief_sha256": lc.get("brief_sha256"),
            "summary_only": lc.get("summary_only", False),
        }
    payload = {
        "schema_version": state.get("schema_version"),
        "protocol_version": state.get("protocol_version"),
        "profile": state.get("profile"),
        "environment": state.get("environment"),
        "revision": state.get("revision"),
        "initial_mode": state.get("initial_mode"),
        "last_confirmed": lc_data,
        "active_gaps": state.get("active_gaps", []),
        "expired_gaps": state.get("expired_gaps", []),
        "history_warnings": state.get("history_warnings", []),
    }
    return digest(payload)


def validate_parent_state(state, *, profile=None, environment=None):
    """Strictly validate a Route A confirmed parent state (state.json)."""
    require(isinstance(state, dict), "parent state must be a JSON object")
    require(is_int(state.get("schema_version")) and state["schema_version"] == 1
            and is_int(state.get("protocol_version")) and state["protocol_version"] == 3,
            "unsupported parent state schema/protocol")
    pname = state.get("profile")
    env = state.get("environment")
    require(match(PROFILE_RE, pname) and (profile is None or pname == profile), "parent state profile mismatch")
    require(isinstance(env, str) and env in ALLOWED_ENVIRONMENTS
            and (environment is None or env == environment), "parent state environment mismatch")
    rev = state.get("revision")
    require(is_int(rev) and rev >= 0, "invalid parent state revision")
    if state.get("cutover_date") is not None:
        require(_valid_date_str(state["cutover_date"]), "invalid cutover_date")
    if state.get("current_release_id") is not None:
        require(match(RELEASE_ID_RE, state["current_release_id"]), "invalid current_release_id")

    active_gaps = state.get("active_gaps", [])
    expired_gaps = state.get("expired_gaps", [])
    warnings = state.get("history_warnings", [])
    require(isinstance(active_gaps, list) and isinstance(expired_gaps, list) and isinstance(warnings, list),
            "invalid gap/warning lists in parent state")
    for row in active_gaps:
        _validate_gap_entry(row, expired=False)
    for row in expired_gaps:
        _validate_gap_entry(row, expired=True)
    for row in warnings:
        _validate_history_warning(row)

    lc = state.get("last_confirmed")
    init_mode = state.get("initial_mode")
    if rev == 0:
        require(lc is None and init_mode in ("first", "unknown"),
                "initial revision=0 parent state must have last_confirmed=null and initial_mode in (first, unknown)")
    else:
        require(isinstance(lc, dict), "revision>=1 parent state requires last_confirmed")
        require(is_int(lc.get("sequence")) and lc["sequence"] >= 1, "invalid last_confirmed.sequence")
        require(_valid_date_str(lc.get("report_date")), "invalid last_confirmed.report_date")
        if lc.get("run_id") is not None:
            require(match(RUN_ID, lc["run_id"]), "invalid last_confirmed.run_id")
        if lc.get("effective_cutoff") is not None:
            ts = timestamp(lc["effective_cutoff"])
            require(ts.microsecond == 0, "non-second effective_cutoff")
        if lc.get("contract_sha256") is not None:
            require(match(HASH, lc["contract_sha256"]), "invalid last_confirmed.contract_sha256")
        summary_only = lc.get("summary_only", False)
        require(type(summary_only) is bool, "invalid last_confirmed.summary_only")
        if not summary_only:
            require(is_int(lc.get("bundle_version")) and lc["bundle_version"] in (2, 3),
                    "invalid last_confirmed.bundle_version")
            require(match(HASH, lc.get("bundle_sha256")), "missing last_confirmed.bundle_sha256")
            if lc.get("brief_sha256") is not None:
                require(match(HASH, lc["brief_sha256"]), "invalid last_confirmed.brief_sha256")
        else:
            if lc.get("bundle_sha256") is not None:
                require(match(HASH, lc["bundle_sha256"]), "invalid summary_only bundle_sha256")
            if lc.get("brief_sha256") is not None:
                require(match(HASH, lc["brief_sha256"]), "invalid summary_only brief_sha256")

    dpi = state.get("data_parent_identity")
    require(isinstance(dpi, dict) and is_int(dpi.get("revision")) and dpi["revision"] == rev
            and match(HASH, dpi.get("data_state_sha256"))
            and dpi["data_state_sha256"] == compute_data_state_sha256(state),
            "parent state data_parent_identity digest mismatch")

    managed_dates = state.get("managed_dates", {})
    require(isinstance(managed_dates, dict), "invalid managed_dates")
    for dkey, entry in managed_dates.items():
        require(_valid_date_str(dkey) and isinstance(entry, dict), f"invalid managed_dates[{dkey!r}]")
        require(match(RUN_ID, entry.get("run_id"))
                and is_int(entry.get("bundle_version")) and entry["bundle_version"] in (2, 3)
                and match(HASH, entry.get("bundle_sha256"))
                and is_int(entry.get("bundle_bytes")) and entry["bundle_bytes"] > 0
                and type(entry.get("received_confirmed")) is bool
                and type(entry.get("pack_delivery_confirmed")) is bool
                and type(entry.get("expired", False)) is bool,
                f"invalid managed_dates entry for {dkey}")
    return state


def check_receipt(doc, *, checker_version="xwire-2"):
    receipt = doc.get("verification")
    require(isinstance(receipt, dict), "missing receipt")
    require(receipt.get("receipt_sha256") == digest({k: v for k, v in receipt.items() if k != "receipt_sha256"}),
            "receipt integrity")
    require(receipt.get("body_sha256") == digest({k: v for k, v in doc.items() if k != "verification"}),
            "body integrity")
    require(receipt.get("citations_verified") is True and receipt.get("checker_version") == checker_version
            and match(HASH, receipt.get("brief_sha256")), "invalid verification")
    unique, total = receipt.get("unique_status_ids"), receipt.get("total_status_links")
    require(is_int(total) and is_int(unique) and 0 <= unique <= total and bool(unique) == bool(total),
            "invalid citation counts")


def _validate_tweets_common(doc, start, end, origins):
    seen, users = set(), {}
    for field in ("tweets", "evidence_tweets"):
        rows = doc.get(field)
        require(isinstance(rows, list), "missing tweet array")
        for row in rows:
            require(isinstance(row, dict) and match(ID, row.get("id")) and row["id"] not in seen
                    and match(ID, row.get("author_id")) and match(HANDLE, row.get("username"))
                    and row["username"].lower() != "i" and isinstance(row.get("text"), str) and row["text"].strip()
                    and isinstance(row.get("sources"), list) and row["sources"]
                    and all(isinstance(s, str) and s.strip() for s in row["sources"])
                    and len(set(row["sources"])) == len(row["sources"])
                    and row.get("provider") != "fxtwitter" and "fx_author" not in row, "bad tweet identity")
            refs = row.get("origins")
            require(isinstance(refs, list) and refs and all(isinstance(x, dict) and
                    (x.get("source"), x.get("page_sha256")) in origins for x in refs)
                    and {x["source"] for x in refs} == set(row["sources"]), "missing page origin")
            aid, handle = row["author_id"], row["username"].lower()
            require(users.setdefault(aid, handle) == handle, "conflicting author")
            seen.add(row["id"])
            in_window = start <= timestamp(row.get("created_at_utc")) < end
            require(in_window == (field == "tweets"), "mixed windows")
    return seen


def _validate_v2(doc, *, profile=None, date=None):
    """Read-only validator for legacy Box v2 bundles (bundle_version == 2)."""
    require(isinstance(doc, dict) and is_int(doc.get("bundle_version"))
            and doc["bundle_version"] == 2 and doc.get("collector") == "grok-box", "unknown bundle version")
    name = doc.get("profile")
    require(match(PROFILE_RE, name) and (profile is None or name == profile), "wrong profile")
    start, end = timestamp(doc.get("window_start_bj")), timestamp(doc.get("cutoff_bj"))
    day = end.astimezone(BJ).date().isoformat()
    require(end - start == DAY and doc.get("report_date") == day
            and (date is None or date == day), "wrong report date/window")
    require("prev_cutoff_bj" in doc and (doc["prev_cutoff_bj"] is None or timestamp(doc["prev_cutoff_bj"]) <= end),
            "invalid previous cutoff")
    status = doc.get("run_status")
    detail, cov, audit = doc.get("coverage_detail"), doc.get("coverage"), doc.get("audit")
    require(status in ("empty", "complete", "partial") and isinstance(cov, dict)
            and cov.get("status") == status and isinstance(cov.get("incomplete_groups"), list)
            and isinstance(doc.get("groups"), list) and doc["groups"], "bad coverage")
    require(isinstance(detail, dict) and detail.get("plan_status") in ("met", "partial")
            and detail.get("version") == 2 and isinstance(detail.get("tasks"), list) and detail["tasks"]
            and (status == "partial" or (detail["plan_status"] == "met" and not cov["incomplete_groups"])),
            "bad task status")
    require(isinstance(audit, dict) and match(RUN_ID, audit.get("run_id"))
            and match(HASH, audit.get("contract_sha256")) and isinstance(audit.get("pages"), list)
            and audit["pages"], "missing audit")
    check_receipt(doc, checker_version="xwire-2")
    require(all(isinstance(t, dict) and isinstance(t.get("tag"), str) and t["tag"]
                and type(t.get("met")) is bool and isinstance(t.get("reasons"), list)
                and t["met"] == (not t["reasons"]) for t in detail["tasks"]), "invalid task detail")
    require(detail["plan_status"] != "met" or (all(t["met"] for t in detail["tasks"])
            and not detail.get("unscanned_history")), "unresolved gaps")
    require(all(isinstance(p, dict) and match(HASH, p.get("sha256")) and isinstance(p.get("task"), str)
                for p in audit["pages"]), "invalid page audit")
    origins = {(p["task"], p["sha256"]) for p in audit["pages"]}
    seen = _validate_tweets_common(doc, start, end, origins)
    n = len(doc["tweets"])
    require(is_int(doc.get("merged_unique_tweets")) and doc["merged_unique_tweets"] == n
            and (status == "partial" or (status == "empty") == (n == 0))
            and doc["verification"]["unique_status_ids"] <= len(seen), "inconsistent tweet count")
    return doc


def _validate_v3(doc, *, profile=None, date=None, environment=None):
    """Strict validator for Box v2 revised bundles (bundle_version == 3)."""
    require(isinstance(doc, dict) and is_int(doc.get("bundle_version"))
            and doc["bundle_version"] == 3 and doc.get("collector") == "grok-box", "unknown bundle version")
    name = doc.get("profile")
    require(match(PROFILE_RE, name) and (profile is None or name == profile), "wrong profile")
    env = doc.get("environment")
    require(isinstance(env, str) and env in ALLOWED_ENVIRONMENTS
            and (environment is None or env == environment), "wrong environment")
    rel_id = doc.get("release_id")
    require(match(RELEASE_ID_RE, rel_id), "invalid release_id")

    start, end = timestamp(doc.get("window_start_bj")), timestamp(doc.get("cutoff_bj"))
    require(start.microsecond == 0 and end.microsecond == 0, "non-second window boundary")
    day = end.astimezone(BJ).date().isoformat()
    require(end - start == DAY and doc.get("report_date") == day
            and (date is None or date == day), "wrong report date/window")
    require("prev_cutoff_bj" in doc, "missing prev_cutoff_bj")
    prev_dt = None
    if doc["prev_cutoff_bj"] is not None:
        prev_dt = timestamp(doc["prev_cutoff_bj"])
        require(prev_dt.microsecond == 0 and prev_dt <= end, "invalid previous cutoff")

    status = doc.get("run_status")
    detail, cov, audit = doc.get("coverage_detail"), doc.get("coverage"), doc.get("audit")
    require(status in ("empty", "complete", "partial") and isinstance(cov, dict)
            and cov.get("status") == status and isinstance(cov.get("incomplete_groups"), list)
            and all(isinstance(g, str) and g for g in cov["incomplete_groups"])
            and isinstance(doc.get("groups"), list) and doc["groups"], "bad coverage")
    require(isinstance(detail, dict) and is_int(detail.get("version")) and detail["version"] == 3
            and detail.get("plan_status") in ("met", "partial")
            and detail.get("history_status") in HISTORY_STATUSES
            and isinstance(detail.get("tasks"), list) and detail["tasks"],
            "bad v3 coverage_detail")
    require(isinstance(audit, dict) and match(RUN_ID, audit.get("run_id"))
            and audit.get("environment") == env and audit.get("release_id") == rel_id
            and is_int(audit.get("sequence")) and audit["sequence"] >= 1
            and match(HASH, audit.get("contract_sha256"))
            and match(HASH, audit.get("baseline"))
            and isinstance(audit.get("pages"), list) and audit["pages"]
            and isinstance(audit.get("choices"), dict), "missing or invalid v3 audit")

    # Verify previous / prev_cutoff_bj / parent_identity / sequence binding
    previous_token = audit.get("previous")
    require(isinstance(previous_token, str) and bool(previous_token), "invalid audit.previous")
    parent_id = audit.get("parent_identity")
    if parent_id is None:
        require(previous_token in ("first", "unknown") and prev_dt is None and audit["sequence"] == 1,
                "unanchored run requires previous in (first, unknown), prev_cutoff_bj=null, sequence=1")
    else:
        require(isinstance(parent_id, dict)
                and is_int(parent_id.get("revision")) and parent_id["revision"] >= 0
                and match(HASH, parent_id.get("data_state_sha256"))
                and is_int(parent_id.get("parent_sequence")) and parent_id["parent_sequence"] >= 0
                and type(parent_id.get("summary_only", False)) is bool,
                "invalid audit.parent_identity")
        require(audit["sequence"] == parent_id["parent_sequence"] + 1, "sequence continuity mismatch")
        if parent_id["revision"] == 0:
            require(previous_token in ("first", "unknown") and prev_dt is None and parent_id["parent_sequence"] == 0,
                    "initial parent_identity mismatch")
        else:
            p_eff = parent_id.get("parent_effective_cutoff")
            if p_eff is None:
                require(previous_token == "unknown" and prev_dt is None, "null parent_effective_cutoff requires unknown")
            else:
                require(previous_token not in ("first", "unknown")
                        and _instant(previous_token) == _instant(p_eff) == _instant(doc["prev_cutoff_bj"]),
                        "parent_effective_cutoff mismatch")
    if previous_token in ("first", "unknown"):
        require(prev_dt is None, "first/unknown requires prev_cutoff_bj=null")
    else:
        require(prev_dt is not None and _instant(previous_token) == _instant(doc["prev_cutoff_bj"]),
                "prev_cutoff_bj/previous mismatch")

    check_receipt(doc, checker_version="xwire-3")

    # Validate audit pages strictly (paths, hashes, counts)
    seen_task_tags = set()
    for t in detail["tasks"]:
        require(isinstance(t, dict) and isinstance(t.get("tag"), str) and t["tag"]
                and t["tag"] not in seen_task_tags
                and t.get("kind") in ("exhaustive", "sample")
                and type(t.get("met")) is bool and type(t.get("tail")) is bool
                and type(t.get("effective_unknown")) is bool and type(t.get("valid_content")) is bool
                and is_int(t.get("count")) and t["count"] >= 0
                and is_int(t.get("pages")) and t["pages"] >= 0
                and isinstance(t.get("reasons"), list)
                and all(isinstance(r, str) and r for r in t["reasons"])
                and t["met"] == (not t["reasons"])
                and isinstance(t.get("uncovered"), list)
                and isinstance(t.get("ids"), list)
                and all(match(ID, tid) for tid in t["ids"])
                and len(set(t["ids"])) == len(t["ids"]),
                "invalid v3 task detail")
        if not t["tag"].startswith("counts_"):
            require(t["count"] == len(t["ids"]), "task count/ids mismatch")
        if t["tag"] == "by_ids":
            require(t.get("target") is None, "by_ids target must be null")
        else:
            _validate_interval(t.get("target"), f"task {t['tag']} target")
        for u in t["uncovered"]:
            _validate_interval(u, f"task {t['tag']} uncovered")
        seen_task_tags.add(t["tag"])

    require("list" in seen_task_tags and detail["tasks"][0]["tag"] == "list", "primary list task missing")
    require(doc["groups"] == [{"tag": t["tag"], "count": t["count"]} for t in detail["groups_check"]]
            if "groups_check" in detail else
            doc["groups"] == [{"tag": t["tag"], "count": t["count"]} for t in detail["tasks"]],
            "groups summary mismatch")

    for p in audit["pages"]:
        require(isinstance(p, dict) and match(HASH, p.get("sha256"))
                and isinstance(p.get("task"), str) and bool(p["task"])
                and is_int(p.get("page")) and p["page"] >= 1
                and is_int(p.get("raw")) and p["raw"] >= 0
                and is_int(p.get("valid")) and p["valid"] >= 0
                and is_int(p.get("discarded")) and p["discarded"] >= 0
                and p["raw"] == p["valid"] + p["discarded"],
                "invalid v3 page audit")
        _validate_safe_relpath(p.get("path"))
        if "prior_run" not in p:
            require(p["task"] in seen_task_tags, f"page for undeclared task {p['task']!r}")
        else:
            require(match(RUN_ID, p["prior_run"]), "invalid prior_run")

    # Validate active_gaps, expired_gaps, history_warnings
    active_gaps = detail.get("active_gaps")
    expired_gaps = detail.get("expired_gaps")
    warnings = detail.get("history_warnings")
    require(isinstance(active_gaps, list) and isinstance(expired_gaps, list) and isinstance(warnings, list),
            "missing v3 history gap lists")
    for row in active_gaps:
        _validate_gap_entry(row, expired=False)
    for row in expired_gaps:
        _validate_gap_entry(row, expired=True)
    for row in warnings:
        _validate_history_warning(row)

    # Recompute effective_cutoff, plan_status, run_status invariants
    list_task = detail["tasks"][0]
    require(type(detail.get("list_met")) is bool and type(detail.get("list_explicit_empty")) is bool
            and is_int(detail.get("queryable_horizon_days")) and detail["queryable_horizon_days"] >= 1
            and is_int(detail.get("retention_days_bj")) and detail["retention_days_bj"] >= 1
            and is_int(detail.get("main_count")) and is_int(detail.get("evidence_count")),
            "invalid v3 coverage_detail scalars")
    if detail["list_explicit_empty"]:
        require(list_task["valid_content"] is True and list_task["count"] == 0,
                "invalid list_explicit_empty state")
    expected_eff = (end if list_task["valid_content"] else prev_dt)
    actual_eff_raw = detail.get("effective_cutoff")
    if expected_eff is None:
        require(actual_eff_raw is None, "effective_cutoff must be null when list failed and prev is null")
    else:
        require(actual_eff_raw is not None and _instant(actual_eff_raw) == _instant(expected_eff.isoformat()),
                "effective_cutoff recomputation mismatch")

    # plan_status reflects ONLY current run's tasks and selection readiness (NEVER locked by historical gaps!)
    all_tasks_met = all(t["met"] for t in detail["tasks"])
    selection_missing = "selection" in cov["incomplete_groups"]
    expected_plan = "met" if (all_tasks_met and not selection_missing) else "partial"
    require(detail["plan_status"] == expected_plan, "plan_status recomputation mismatch")

    # Recompute incomplete_groups & run_status
    has_unverified = any(g["status"] == "rechecked_unverified" for g in active_gaps)
    has_active_unresolved = any(g["status"] == "active" for g in active_gaps)
    has_history_issue = bool(active_gaps or expired_gaps or warnings)
    expected_incomplete = [t["tag"] for t in detail["tasks"] if not t["met"] or t["tail"] or t["effective_unknown"]]
    if has_history_issue:
        expected_incomplete.append("history")
    if selection_missing:
        expected_incomplete.append("selection")
    require(cov["incomplete_groups"] == expected_incomplete, "incomplete_groups recomputation mismatch")

    if previous_token == "unknown" and not active_gaps and not expired_gaps:
        expected_hstatus = "unknown_origin"
    elif has_active_unresolved:
        expected_hstatus = "active_gaps"
    elif has_unverified:
        expected_hstatus = "unverified_only"
    elif expired_gaps or any(w["kind"] in ("unknown_origin", "expired_summary_only") for w in warnings):
        expected_hstatus = "expired_warnings" if expired_gaps else "unknown_origin"
    else:
        expected_hstatus = "clean"
    require(detail["history_status"] == expected_hstatus, "history_status recomputation mismatch")

    origins = {(p["task"], p["sha256"]) for p in audit["pages"]}
    seen = _validate_tweets_common(doc, start, end, origins)
    n = len(doc["tweets"])
    e = len(doc["evidence_tweets"])
    require(is_int(doc.get("merged_unique_tweets")) and doc["merged_unique_tweets"] == n
            and detail["main_count"] == n and detail["evidence_count"] == e,
            "inconsistent v3 tweet/evidence counts")
    expected_status = "partial" if expected_incomplete else ("complete" if n else "empty")
    require(status == expected_status, "run_status recomputation mismatch")
    require(doc["verification"]["unique_status_ids"] <= len(seen), "citation count exceeds seen tweets")
    return doc


def validate(doc, *, profile=None, date=None, environment=None):
    """Strict version-dispatched validator for Box v2 packs (v2 read-only, v3 full)."""
    require(isinstance(doc, dict) and is_int(doc.get("bundle_version")), "unknown bundle version")
    bv = doc["bundle_version"]
    if bv == 2:
        require(environment is None, "v2 bundle does not bind environment")
        return _validate_v2(doc, profile=profile, date=date)
    if bv == 3:
        return _validate_v3(doc, profile=profile, date=date, environment=environment)
    raise ValueError(f"unsupported bundle_version: {bv!r}")


def _subtract_intervals(intervals, cover_start, cover_end):
    out = []
    for a, b in intervals:
        if cover_end <= a or cover_start >= b:
            out.append((a, b))
        else:
            if a < cover_start:
                out.append((a, min(b, cover_start)))
            if cover_end < b:
                out.append((max(a, cover_end), b))
    return out


def reconcile_cross_day_continuation(parent_state, candidate_doc, *, require_hourly=None):
    """Verify whether a v3 candidate bundle reconciles list continuity `[P, T)` from `parent_state`.

    Per Route A §4.2.5: cross-day advancement requires only list-cursor continuity (list + gap,
    plus counts_list + counts_gap when hourly reconciliation is required). Missing intermediate-day
    search samples or hotspots do NOT block advancing the list cursor and are reported separately.
    """
    validate_parent_state(parent_state)
    validate(candidate_doc, profile=parent_state["profile"], environment=parent_state["environment"])
    require(candidate_doc["bundle_version"] == 3, "cross-day reconciliation requires v3 candidate")

    audit = candidate_doc["audit"]
    detail = candidate_doc["coverage_detail"]
    pid = audit.get("parent_identity")
    dpi = parent_state["data_parent_identity"]
    require(isinstance(pid, dict)
            and pid["revision"] == dpi["revision"]
            and pid["data_state_sha256"] == dpi["data_state_sha256"],
            "candidate parent_identity mismatch")

    lc = parent_state["last_confirmed"]
    require(lc is not None, "cross-day continuation requires confirmed parent")
    require(audit["sequence"] == lc["sequence"] + 1, "candidate sequence mismatch")
    list_task = detail["tasks"][0]
    require(list_task["tag"] == "list" and list_task["valid_content"] is True,
            "main list has no valid content; cannot advance cursor")

    end_dt = _instant(candidate_doc["cutoff_bj"])
    p_raw = lc.get("effective_cutoff")
    require(p_raw is not None, "unknown parent effective_cutoff requires explicit migration")
    p_dt = _instant(p_raw)
    require(p_dt <= end_dt, "effective_cutoff regression")

    # Every segment of [P, T) must be accounted for by list/gap tasks or explicit active/expired gaps.
    remaining = [(p_dt, end_dt)] if p_dt < end_dt else []
    tasks_by_tag = {t["tag"]: t for t in detail["tasks"]}
    hourly_needed = (
        ("counts_list" in tasks_by_tag)
        if require_hourly is None
        else bool(require_hourly)
    )
    if hourly_needed:
        require("counts_list" in tasks_by_tag, "missing counts_list for hourly reconciliation")
        if "gap" in tasks_by_tag:
            require("counts_gap" in tasks_by_tag, "missing counts_gap for hourly reconciliation")

    for tag in ("list", "gap"):
        t = tasks_by_tag.get(tag)
        if not t or not t.get("target"):
            continue
        ta, tb = _validate_interval(t["target"], f"{tag}.target")
        # Subtract segments covered by task minus its uncovered holes
        covered = [(ta, tb)]
        for u in t["uncovered"]:
            ua, ub = _validate_interval(u, f"{tag}.uncovered")
            covered = _subtract_intervals(covered, ua, ub)
        for ca, cb in covered:
            remaining = _subtract_intervals(remaining, ca, cb)

    # Also subtract explicitly recorded active/expired list gaps so disclosed holes are accounted for
    for g in detail["active_gaps"]:
        if g["source_family"] == "list":
            ga, gb = _validate_interval(g["interval"], "active_gap")
            remaining = _subtract_intervals(remaining, ga, gb)
    for g in detail["expired_gaps"]:
        if g["source_family"] == "list":
            ga, gb = _instant(g["earliest_utc"]), _instant(g["latest_utc"])
            remaining = _subtract_intervals(remaining, ga, gb)

    require(not remaining, f"unrecorded list interval segments in [P, T): {[(a.isoformat(), b.isoformat()) for a, b in remaining]}")

    # Check intermediate days missed for non-list delivery alerting
    parent_day = dt.date.fromisoformat(lc["report_date"])
    cand_day = dt.date.fromisoformat(candidate_doc["report_date"])
    require(cand_day >= parent_day, "report_date regression")
    skipped_days = []
    cur_d = parent_day + dt.timedelta(days=1)
    while cur_d < cand_day:
        skipped_days.append(cur_d.isoformat())
        cur_d += dt.timedelta(days=1)
    return {
        "reconciled": True,
        "parent_report_date": lc["report_date"],
        "candidate_report_date": candidate_doc["report_date"],
        "new_effective_cutoff": detail["effective_cutoff"],
        "undelivered_intermediate_dates": skipped_days,
        "non_list_intermediate_note": (
            "intermediate non-list search/hotspot outputs remain undelivered and do not block list cursor advancement"
            if skipped_days
            else None
        ),
    }


def verify_managed_pack_against_state(
    raw_bytes,
    doc,
    state,
    *,
    report_date=None,
    today_bj=None,
    retention_days_bj=7,
):
    """Verify a pack file against confirmed Mac parent state.json before consumer import."""
    validate_parent_state(state)
    expected_profile = state["profile"]
    expected_env = state["environment"]
    bv = doc.get("bundle_version") if isinstance(doc, dict) else None
    validate(
        doc,
        profile=expected_profile,
        date=report_date,
        environment=expected_env if bv == 3 else None,
    )
    rdate = doc["report_date"]
    if report_date is not None:
        require(rdate == report_date, "report_date filename mismatch")
    managed = state.get("managed_dates") or {}
    entry = managed.get(rdate)
    require(isinstance(entry, dict), f"managed date {rdate} not confirmed in state.json")
    require(entry.get("received_confirmed") is True, f"managed date {rdate} not received_confirmed")
    require(entry.get("pack_delivery_confirmed") is True, f"managed date {rdate} pack_delivery_confirmed is false")
    require(entry.get("expired", False) is not True, f"managed date {rdate} marked expired")

    if today_bj is None:
        today_bj = dt.datetime.now(BJ).date()
    rdate_obj = dt.date.fromisoformat(rdate)
    earliest_retained = today_bj - dt.timedelta(days=retention_days_bj - 1)
    require(earliest_retained <= rdate_obj <= today_bj,
            f"managed date {rdate} outside {retention_days_bj}-day BJ retention window")

    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    require(actual_sha == entry["bundle_sha256"] and len(raw_bytes) == entry["bundle_bytes"],
            f"managed pack SHA-256 or size mismatch for {rdate}")
    require(doc["bundle_version"] == entry["bundle_version"]
            and doc["audit"]["run_id"] == entry["run_id"],
            f"managed pack version/run_id mismatch for {rdate}")
    return entry

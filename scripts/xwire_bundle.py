"""Shared, standard-library-only reader and strict validator for Box v2 (bundle v2/v3) evidence packs."""
from __future__ import annotations

from bisect import bisect_left
import datetime as dt
import hashlib
import json
import math
from pathlib import Path
import re

BJ = dt.timezone(dt.timedelta(hours=8))
UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)
RETENTION_DAYS_BJ = 7
# Rolling automatic scan budget for unknown capabilities, independent of artifact retention.
UNVERIFIED_SCAN_DAYS = 7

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
    "release_id",
    "history_status",
}
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
ID = re.compile(r"[0-9]{1,20}")
HASH = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
PROFILE_RE = re.compile(r"[A-Za-z0-9_-]{1,48}")
RELEASE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
ALLOWED_ENVIRONMENTS = ("shadow", "prod")
GAP_STATUSES = ("active", "rechecked_unverified", "horizon_unverified")
HISTORY_STATUSES = ("clean", "active_gaps", "unverified_only", "expired_warnings", "unknown_origin")
SOURCE_FAMILY_SITE_RE = re.compile(r"site:[A-Za-z][A-Za-z0-9_]{0,47}")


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
    require(isinstance(row, dict) and isinstance(row.get("source"), str)
            and row.get("source_family") == _source_family(row["source"])
            and (row.get("query") is None or isinstance(row["query"], str)), "invalid gap record")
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
    elif row["status"] == "horizon_unverified":
        require(isinstance(row.get("unverified_reason"), str) and bool(row["unverified_reason"].strip()),
                "invalid horizon_unverified gap")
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
        require(match(RUN_ID, lc.get("run_id")), "invalid last_confirmed.run_id")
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
            require(match(HASH, lc.get("brief_sha256")), "invalid last_confirmed.brief_sha256")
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


def _family_horizon_days(source_queryable_days, family):
    if not isinstance(source_queryable_days, dict):
        return None
    val = source_queryable_days.get(family)
    return val if is_int(val) and val >= 1 else None


def _auto_gap_start(prev, start, end, verified_days):
    """Compute automatic backfill start for [prev, start).

    - Verified finite `verified_days`: bound automatic backfill to `end - verified_days`.
    - Unverified (`None`): bound automatic backfill to `end - UNVERIFIED_SCAN_DAYS` while keeping
      anything older tracked as `horizon_unverified` (never falsely expired as recoverable=False).
    """
    if prev is None or prev >= start:
        return start
    bound_days = verified_days if verified_days is not None else UNVERIFIED_SCAN_DAYS
    return min(start, max(prev.astimezone(UTC), end.astimezone(UTC) - dt.timedelta(days=bound_days)))


def _validate_source_queryable_days(sqd, *, tasks, hourly):
    require(isinstance(sqd, dict), "missing or invalid source_queryable_days")
    require("list" in sqd, "source_queryable_days missing list")
    if hourly:
        require("counts" in sqd, "source_queryable_days missing counts")
    for fam, days in sqd.items():
        require(
            isinstance(fam, str)
            and (fam in ("list", "counts", "hotspot") or SOURCE_FAMILY_SITE_RE.fullmatch(fam) is not None),
            f"invalid source_queryable_days family: {fam!r}",
        )
        require(days is None or (is_int(days) and 1 <= days <= 3650),
                f"invalid source_queryable_days value for {fam!r}")
    for t in tasks:
        fam = _source_family(t["tag"])
        if fam != "by_ids":
            require(fam in sqd, f"source_queryable_days missing task family {fam!r}")


def _hourly_observations(bounds, slices, stamps):
    """Clip UTC hours at request boundaries as well as at the task edges."""
    stamps = sorted(stamps)
    edges = sorted(set(bounds).union(*slices))
    for cursor, stop in zip(edges, edges[1:]):
        while cursor < stop:
            edge = min(stop, cursor.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1))
            yield cursor, edge, bisect_left(stamps, edge) - bisect_left(stamps, cursor)
            cursor = edge


def _check_tasks(doc, pages, start, end, prev):
    detail = doc["coverage_detail"]
    tasks = {t["tag"]: t for t in detail["tasks"]}
    rows = {r["id"]: r for r in doc["tweets"] + doc["evidence_tweets"]}
    current = {(p["task"], p["sha256"]) for p in pages}
    count_slices = {}
    ids = {tag: set() for tag in tasks}
    for tid, row in rows.items():
        sources = {o["source"] for o in row["origins"] if (o["source"], o["page_sha256"]) in current}
        require(sources, "tweet without current source")
        for tag in sources:
            ids[tag].add(tid)
    requested = doc["audit"]["choices"].get("by_ids", [])
    require(isinstance(requested, list) and all(match(ID, tid) for tid in requested)
            and len(set(requested)) == len(requested) and bool(requested) == ("by_ids" in tasks),
            "invalid by_ids selection")
    for tag, task in tasks.items():
        ps = [p for p in pages if p["task"] == tag]
        require(task["pages"] == len(ps) and (ps or not task["met"])
                and set(task["ids"]) == ids[tag] and len(ids[tag]) <= sum(p["valid"] for p in ps),
                "task pages or source IDs mismatch")
        if tag == "by_ids":
            missing_ids = sorted(set(requested) - ids[tag])
            require(ids[tag] <= set(requested) and task.get("missing_ids") == missing_ids
                    and bool(missing_ids) == ("missing_ids" in task["reasons"]), "ID reconciliation mismatch")
            require(all(re.fullmatch(r"by_ids/[A-Za-z0-9_-]+_p" + str(p["page"]) + r"\.json", p["path"])
                        for p in ps), "invalid ID page path")
        else:
            target = _validate_interval(task["target"])
            if tag not in ("list", "gap", "counts_list", "counts_gap"):
                require(target == (start, end), "wrong site target")
            require(not task["met"] or not task["uncovered"], "met task has holes")
            ranges = {}
            unknown = False
            folder = (tag if tag in ("list", "gap") else
                      "counts/" + tag[7:] if tag.startswith("counts_") else "site/" + tag)
            for page in ps:
                path = Path(page["path"])
                m = re.fullmatch(r"(\d{8}T\d{6}Z)_(\d{8}T\d{6}Z)_p([1-9]\d*)\.json", path.name)
                require(m and str(path.parent) == folder and int(m[3]) == page["page"]
                        and type(page.get("next")) is bool and isinstance(page.get("effective"), list)
                        and len(page["effective"]) == 2, "invalid task page binding")
                bounds = tuple(dt.datetime.strptime(x, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC) for x in m.groups()[:2])
                require(target[0] <= bounds[0] < bounds[1] <= target[1], "slice outside task")
                ranges.setdefault(bounds, []).append(page)
                for value, edge in zip(page["effective"], bounds):
                    if value is None:
                        unknown = True
                    else:
                        require(_instant(value) == edge or not task["met"], "echo mismatch")
            tails = [bounds for bounds, chain in ranges.items() if max(chain, key=lambda p: p["page"])["next"]]
            require(task["tail"] == bool(tails), "task tail mismatch")
            if tails and task["kind"] == "exhaustive":
                require(not task["met"] and not _subtract_ranges(tails, _normalize_intervals(task["uncovered"])),
                        "unfinished pagination omitted from gaps")
            if tag.startswith("counts_"):
                count_slices[tag] = ranges
            require(task["effective_unknown"] == unknown, "time echo status mismatch")
            if task["met"]:
                cursor = target[0]
                for (a, b), chain in sorted(ranges.items()):
                    chain.sort(key=lambda p: p["page"])
                    require(a == cursor and all(p["page"] == i + 1 and (p["next"] or i == len(chain) - 1)
                                                for i, p in enumerate(chain))
                            and (task["kind"] == "sample" or not chain[-1]["next"]), "broken slice chain")
                    cursor = b
                require(cursor == target[1], "missing slice")
        if not tag.startswith("counts_"):
            # A valid empty lookup still leaves every requested ID unresolved.
            empty_ok = task["met"] or (tag == "by_ids" and task["reasons"] == ["missing_ids"])
            require(type(task.get("explicit_empty")) is bool
                    and (not task["explicit_empty"] or (ps and empty_ok and all(p["raw"] == 0 for p in ps)))
                    and (not task["valid_content"] or task["explicit_empty"] or task["ids"]),
                    "invalid task content")
    if doc["profile"] == "ai":
        require("counts_list" in tasks, "missing AI counts")
    require(detail["list_explicit_empty"] == tasks["list"]["explicit_empty"]
            and (not tasks["list"]["met"] or tasks["list"]["valid_content"]), "empty list mismatch")
    hourly = tasks["list"].get("reconciliation") != "not_required"
    sqd = detail["source_queryable_days"]
    _validate_source_queryable_days(sqd, tasks=detail["tasks"], hourly=hourly)

    targets = {"list": (start, end)}
    counts_targets = {"counts_list": (start, end)} if hourly else {}
    if prev and prev < start:
        gap_start = _auto_gap_start(prev, start, end, _family_horizon_days(sqd, "list"))
        if gap_start < start:
            targets["gap"] = (gap_start, start)
            if hourly:
                cgap_start = max(gap_start, _auto_gap_start(prev, start, end, _family_horizon_days(sqd, "counts")))
                if cgap_start < start:
                    counts_targets["counts_gap"] = (cgap_start, start)
    require(("gap" in tasks) == ("gap" in targets)
            and {k for k in tasks if k.startswith("counts_")} == set(counts_targets),
            "wrong continuation tasks")
    for tag, (a, b) in targets.items():
        t = tasks[tag]
        require(_validate_interval(t["target"]) == (a, b) and t["kind"] == "exhaustive"
                and isinstance(t.get("query"), str) and t["query"] == tasks["list"]["query"],
                "wrong list target or query")
        if not hourly:
            require(t.get("reconciliation") == "not_required", "unexpected reconciliation")
            continue
        ctag = "counts_" + tag
        if ctag not in counts_targets:
            require(tag == "gap" and t.get("reconciliation") == "horizon_expired",
                    "unexpected missing counts reconciliation")
            continue
        ca, cb = counts_targets[ctag]
        ct = tasks[ctag]
        expected_t_rec = (
            "partial_horizon"
            if (tag == "gap" and ca > a and ct.get("reconciliation") == "matched")
            else ct.get("reconciliation")
        )
        require(_validate_interval(ct["target"]) == (ca, cb) and ct.get("query") == t["query"]
                and ct.get("reconciliation") in ("matched", "missing", "invalid", "mismatch")
                and t.get("reconciliation") == expected_t_rec
                and ct["met"] == (ct["reconciliation"] == "matched")
                and isinstance(ct.get("buckets"), list), "counts binding mismatch")
        stamps = [_instant(rows[tid]["created_at_utc"]) for tid in t["ids"]]
        observations = _hourly_observations((ca, cb), count_slices[ctag], stamps)
        for bucket, (cursor, edge, observed) in zip(ct["buckets"], observations, strict=True):
            require(isinstance(bucket, dict) and _validate_interval(bucket.get("span")) == (cursor, edge)
                    and is_int(bucket.get("observed")) and bucket["observed"] == observed
                    and "expected" in bucket and (bucket["expected"] is None or
                        (is_int(bucket["expected"]) and bucket["expected"] >= 0))
                    and (not ct["met"] or bucket["observed"] == bucket["expected"]), "invalid hourly bucket")
        require(not ct["met"] or ct["count"] == len(ct["buckets"]) ==
                sum(p["valid"] for p in pages if p["task"] == ctag), "hourly coverage mismatch")
    require(detail["list_met"] == (tasks["list"]["met"] and (not hourly or tasks["counts_list"]["met"])),
            "list_met mismatch")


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
    require("parent_identity" in audit, "missing parent_identity")
    parent_id = audit.get("parent_identity")
    if parent_id is None:
        if previous_token in ("first", "unknown"):
            require(prev_dt is None and audit["sequence"] == 1,
                    "unanchored initial run requires prev_cutoff_bj=null and sequence=1")
        else:
            require(prev_dt is not None and audit["sequence"] >= 2,
                    "direct parent-bundle continuation requires prev_cutoff_bj and sequence>=2")
    else:
        require(isinstance(parent_id, dict)
                and is_int(parent_id.get("revision")) and parent_id["revision"] >= 0
                and match(HASH, parent_id.get("data_state_sha256"))
                and is_int(parent_id.get("parent_sequence")) and parent_id["parent_sequence"] >= 0
                and type(parent_id.get("summary_only")) is bool,
                "invalid audit.parent_identity")
        require(audit["sequence"] == parent_id["parent_sequence"] + 1, "sequence continuity mismatch")
        if parent_id["revision"]:
            require(_valid_date_str(parent_id.get("parent_report_date")) and parent_id["parent_report_date"] <= day
                    and parent_id["parent_sequence"] > 0 and match(RUN_ID, parent_id.get("parent_run_id")),
                    "invalid confirmed parent")
            age = (dt.date.fromisoformat(day) - dt.date.fromisoformat(parent_id["parent_report_date"])).days
            require(parent_id["summary_only"] == (age >= RETENTION_DAYS_BJ), "wrong parent retention mode")
        if parent_id["revision"] == 0:
            require(previous_token in ("first", "unknown") and prev_dt is None and parent_id["parent_sequence"] == 0
                    and not parent_id["summary_only"] and parent_id.get("parent_run_id") is None
                    and parent_id.get("parent_report_date") is None and parent_id.get("parent_effective_cutoff") is None,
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
    require(digest(doc["groups"]) == digest([{"tag": t["tag"], "count": t["count"]} for t in detail["tasks"]]),
            "groups summary mismatch")
    current = {}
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
            require(p["path"] not in current, "duplicate page path")
            current[p["path"]] = p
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
            and "queryable_horizon_days" not in detail
            and isinstance(detail.get("source_queryable_days"), dict)
            and is_int(detail.get("retention_days_bj")) and detail["retention_days_bj"] == RETENTION_DAYS_BJ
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
    has_history_issue = bool(active_gaps or expired_gaps or warnings)
    expected_incomplete = [t["tag"] for t in detail["tasks"] if not t["met"] or t["tail"] or t["effective_unknown"]]
    if has_history_issue:
        expected_incomplete.append("history")
    if selection_missing:
        expected_incomplete.append("selection")
    require(cov["incomplete_groups"] == expected_incomplete, "incomplete_groups recomputation mismatch")

    inherited = [w for w in warnings if w["kind"] in ("unknown_origin", "expired_summary_only")]
    if previous_token == "unknown":
        require(any(w["kind"] == "unknown_origin" for w in inherited), "missing unknown origin warning")
    if parent_id and parent_id["summary_only"]:
        require(any(w["kind"] == "expired_summary_only" for w in inherited), "missing parent expiry warning")
    for gap in active_gaps:
        days = _family_horizon_days(detail["source_queryable_days"], gap["source_family"])
        a, b = _validate_interval(gap["interval"])
        if gap["status"] == "horizon_unverified":
            require(days is None and b <= end - UNVERIFIED_SCAN_DAYS * DAY, "wrong unverified interval")
        else:
            require(a >= end - (days or UNVERIFIED_SCAN_DAYS) * DAY, "unsplit historical gap")
    _, _, expected_warnings, expected_hstatus, view = _history_summary(
        active_gaps, expired_gaps, inherited, previous_token)
    require(detail["history_status"] == expected_hstatus and digest(warnings) == digest(expected_warnings)
            and digest(detail.get("unscanned_history")) == digest(view), "history summary mismatch")

    origins = {(p["task"], p["sha256"]) for p in audit["pages"]}
    seen = _validate_tweets_common(doc, start, end, origins)
    _check_tasks(doc, current.values(), start.astimezone(UTC), end.astimezone(UTC), prev_dt)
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


def _span(a, b):
    return [a.isoformat(), b.isoformat()]


def _source_family(tag):
    if tag in ("list", "gap"):
        return "list"
    if tag in ("counts_list", "counts_gap"):
        return "counts"
    if tag == "by_ids":
        return "by_ids"
    if tag.startswith("hot_"):
        return "hotspot"
    base = tag[:-6] if tag.endswith("_extra") else tag
    return f"site:{base}"


def _normalize_intervals(intervals):
    parsed = sorted(
        (a if isinstance(a, dt.datetime) else _instant(a), b if isinstance(b, dt.datetime) else _instant(b))
        for a, b in intervals
    )
    merged = []
    for a, b in parsed:
        if a >= b:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    return merged


def _subtract_ranges(base, covers):
    rem = list(base)
    for ca, cb in covers:
        nxt = []
        for a, b in rem:
            if cb <= a or ca >= b:
                nxt.append((a, b))
            else:
                if a < ca:
                    nxt.append((a, min(b, ca)))
                if cb < b:
                    nxt.append((max(a, cb), b))
        rem = nxt
    return rem


def _compact_expired(items):
    """Compact expired gaps into content-free summary records by (source_family, source, query, policy_sha256)."""
    grouped = {}
    for item in items:
        key = (item["source_family"], item["source"], item.get("query"), item["policy_sha256"])
        a = _instant(item["earliest_utc"])
        b = _instant(item["latest_utc"])
        if key not in grouped:
            grouped[key] = {
                "source_family": item["source_family"],
                "source": item["source"],
                "query": item.get("query"),
                "policy_sha256": item["policy_sha256"],
                "earliest": a,
                "latest": b,
                "interval_count": int(item["interval_count"]),
                "reasons": set(item["reasons"]),
            }
        else:
            g = grouped[key]
            g["earliest"] = min(g["earliest"], a)
            g["latest"] = max(g["latest"], b)
            g["interval_count"] += int(item["interval_count"])
            g["reasons"].update(item["reasons"])
    out = []
    for key in sorted(grouped, key=lambda k: (k[0], k[1], k[2] or "", k[3])):
        g = grouped[key]
        out.append({
            "source_family": g["source_family"],
            "source": g["source"],
            "query": g["query"],
            "policy_sha256": g["policy_sha256"],
            "earliest_utc": g["earliest"].isoformat(),
            "latest_utc": g["latest"].isoformat(),
            "interval_count": g["interval_count"],
            "reasons": sorted(g["reasons"]),
            "recoverable": False,
        })
    return out


def _ai_hourly_proved_for_intersection(tag, ix_a, ix_b, tasks_by_tag, require_hourly):
    if not require_hourly:
        return True, False
    ct = tasks_by_tag.get("counts_" + tag)
    if not ct or ct.get("reconciliation") != "matched" or not ct["met"]:
        return False, False
    buckets = ct.get("buckets") or []
    covered = []
    for b in buckets:
        ba, bb = _instant(b["span"][0]), _instant(b["span"][1])
        if bb <= ix_a or ba >= ix_b:
            continue
        if b.get("observed") != b.get("expected"):
            return False, False
        covered.append((max(ba, ix_a), min(bb, ix_b)))
    if _subtract_ranges([(ix_a, ix_b)], _normalize_intervals(covered)):
        return False, False
    return True, bool(ct.get("effective_unknown"))


def carry_v3(
    *,
    parent_state,
    parent_bundle,
    tasks,
    start,
    end,
    prev,
    previous_token,
    contract,
    policy_sha,
    source_queryable_days,
):
    """Inherit, reconcile, split, mark unverified, and expire history gaps without locking current plan_status."""
    active = []
    expired_raw = []
    base_warnings = []

    if parent_state is not None:
        active = [dict(row) for row in parent_state.get("active_gaps", [])]
        expired_raw = [dict(row) for row in parent_state.get("expired_gaps", [])]
        for w in parent_state.get("history_warnings", []):
            if w.get("kind") in ("unknown_origin", "expired_summary_only"):
                base_warnings.append(dict(w))
    elif parent_bundle is not None:
        if parent_bundle.get("bundle_version") == 3:
            pb_detail = parent_bundle["coverage_detail"]
            active = [dict(row) for row in pb_detail.get("active_gaps", [])]
            expired_raw = [dict(row) for row in pb_detail.get("expired_gaps", [])]
            for w in pb_detail.get("history_warnings", []):
                if w.get("kind") in ("unknown_origin", "expired_summary_only"):
                    base_warnings.append(dict(w))
        else:
            # Migration/diagnostic seed from a verified v2 bundle when no v3 state existed
            old_pol = parent_bundle["audit"]["contract_sha256"]
            for row in parent_bundle["coverage_detail"].get("unscanned_history", []):
                iv = row.get("interval")
                if iv is None:
                    base_warnings.append(dict(kind="unknown_origin", source="history", reason="unknown_previous_cutoff"))
                elif row.get("expired"):
                    expired_raw.append(dict(
                        source_family=_source_family(row["source"]),
                        source=row["source"],
                        query=None,
                        policy_sha256=old_pol,
                        earliest_utc=_instant(iv[0]).isoformat(),
                        latest_utc=_instant(iv[1]).isoformat(),
                        interval_count=1,
                        reasons=[row.get("reason", "expired")],
                        recoverable=False,
                    ))
                else:
                    active.append(dict(
                        source_family=_source_family(row["source"]),
                        source=row["source"],
                        query=contract["list_query"] if _source_family(row["source"]) in ("list", "counts") else None,
                        policy_sha256=old_pol,
                        reason=row.get("reason", "unscanned"),
                        interval=list(iv),
                        status="active",
                        recheck_count=0,
                    ))

    if previous_token == "unknown":
        base_warnings.append(dict(kind="unknown_origin", source="history", reason="unknown_previous_cutoff"))
    if parent_state is not None and parent_state.get("last_confirmed") and parent_state["last_confirmed"].get("summary_only"):
        base_warnings.append(dict(
            kind="expired_summary_only",
            source="history",
            reason="parent_artifacts_expired_reverify_unavailable",
        ))

    tasks_by_tag = {t["tag"]: t for t in tasks}
    require_hourly = bool(contract["hourly"])

    # 1) Deduct / re-evaluate inherited active gaps against THIS run's met non-tail tasks
    for t in tasks:
        tag = t["tag"]
        fam = _source_family(tag)
        if (not t["met"] or t["tail"] or not t.get("target")
                or fam in ("by_ids", "hotspot")
                or (fam.startswith("site:") and t["kind"] != "exhaustive")):
            continue
        ta, tb = _instant(t["target"][0]), _instant(t["target"][1])
        if fam == "list" and require_hourly:
            counts = tasks_by_tag.get("counts_" + tag)
            if not counts or not counts["met"]:
                continue
            # Split at the counts boundary before proving the intersection bucket by bucket.
            ca, cb = _validate_interval(counts["target"])
            ta, tb = max(ta, ca), min(tb, cb)
            if ta >= tb:
                continue
        updated = []
        for row in active:
            if (row["source_family"] != fam
                    or row.get("query") != t.get("query")
                    or row["policy_sha256"] != policy_sha):
                updated.append(row)
                continue
            ga, gb = _instant(row["interval"][0]), _instant(row["interval"][1])
            if tb <= ga or ta >= gb:
                updated.append(row)
                continue
            ia, ib = max(ga, ta), min(gb, tb)
            if ga < ia:
                updated.append(dict(row, interval=_span(ga, ia)))
            if ib < gb:
                updated.append(dict(row, interval=_span(ib, gb)))
            # Evaluate intersection [ia, ib)
            if fam == "list":
                hourly_ok, counts_unknown = _ai_hourly_proved_for_intersection(tag, ia, ib, tasks_by_tag, require_hourly)
                if not hourly_ok:
                    updated.append(dict(row, interval=_span(ia, ib)))
                elif not t["effective_unknown"] and not counts_unknown:
                    # Proven coverage with echoed bounds (and AI bucket match): retire [ia, ib)!
                    pass
                else:
                    rechecked = dict(
                        row,
                        interval=_span(ia, ib),
                        status="rechecked_unverified",
                        recheck_count=int(row.get("recheck_count", 0)) + 1,
                        unverified_reason="no_time_echo",
                    )
                    updated.append(rechecked)
            else:
                if not t["effective_unknown"]:
                    pass
                else:
                    rechecked = dict(
                        row,
                        interval=_span(ia, ib),
                        status="rechecked_unverified",
                        recheck_count=int(row.get("recheck_count", 0)) + 1,
                        unverified_reason="no_time_echo",
                    )
                    updated.append(rechecked)
        active = updated

    # 2) Record THIS run's unmet tasks into active_gaps
    for t in tasks:
        if not t["met"] and t.get("target"):
            fam = _source_family(t["tag"])
            for iv in (t["uncovered"] or [t["target"]]):
                active.append({
                    "source_family": fam,
                    "source": t["tag"],
                    "query": t.get("query"),
                    "policy_sha256": policy_sha,
                    "reason": ",".join(t["reasons"]),
                    "interval": list(iv),
                    "status": "active",
                    "recheck_count": 0,
                })

    # 3) Apply per-source verified queryable horizons (distinct from BJ retention window).
    # Only sources with an explicit verified finite horizon expire to recoverable=False.
    # Sources with unverified/unknown horizon (None) NEVER fabricate expired/recoverable=False;
    # intervals older than the automatic scan window stay tracked as horizon_unverified with content-free warnings.
    scan_cutoff = end - dt.timedelta(days=UNVERIFIED_SCAN_DAYS)

    def _record_prev_remainder(fam, source, query, verified_days):
        if prev is None:
            return
        if verified_days is not None:
            horizon = end - dt.timedelta(days=verified_days)
            if prev < min(start, horizon):
                expired_raw.append({
                    "source_family": fam,
                    "source": source,
                    "query": query,
                    "policy_sha256": policy_sha,
                    "earliest_utc": prev.isoformat(),
                    "latest_utc": min(start, horizon).isoformat(),
                    "interval_count": 1,
                    "reasons": ["expired_beyond_queryable_horizon"],
                    "recoverable": False,
                })
        elif prev < min(start, scan_cutoff):
            active.append({
                "source_family": fam,
                "source": source,
                "query": query,
                "policy_sha256": policy_sha,
                "reason": "unverified_queryable_horizon",
                "interval": _span(prev, min(start, scan_cutoff)),
                "status": "horizon_unverified",
                "recheck_count": 0,
                "unverified_reason": "queryable_horizon_unverified",
            })

    _record_prev_remainder("list", "gap", contract["list_query"],
                           _family_horizon_days(source_queryable_days, "list"))
    if require_hourly:
        _record_prev_remainder("counts", "counts_gap", contract["list_query"],
                               _family_horizon_days(source_queryable_days, "counts"))

        # A longer counts window cannot be reconciled without corresponding list pages.
        # Preserve the skipped prefix separately from expired or unknown capability.
        list_start = _auto_gap_start(prev, start, end, _family_horizon_days(source_queryable_days, "list"))
        counts_start = _auto_gap_start(prev, start, end, _family_horizon_days(source_queryable_days, "counts"))
        if counts_start < list_start:
            active.append(dict(source_family="counts", source="counts_gap", query=contract["list_query"],
                               policy_sha256=policy_sha, reason="no_corresponding_list_window",
                               interval=_span(counts_start, list_start), status="active", recheck_count=0))

    def _restore_within_verified(row):
        restored = dict(row)
        if restored["status"] == "horizon_unverified":
            if int(restored.get("recheck_count", 0)) >= 1:
                restored["status"] = "rechecked_unverified"
                restored["unverified_reason"] = "no_time_echo"
            else:
                restored["status"] = "active"
                restored.pop("unverified_reason", None)
        return restored

    still_active = []
    for row in active:
        ga, gb = _instant(row["interval"][0]), _instant(row["interval"][1])
        verified_days = _family_horizon_days(source_queryable_days, row["source_family"])
        if verified_days is not None:
            horizon = end - dt.timedelta(days=verified_days)
            if gb <= horizon:
                expired_raw.append({
                    "source_family": row["source_family"],
                    "source": row["source"],
                    "query": row.get("query"),
                    "policy_sha256": row["policy_sha256"],
                    "earliest_utc": ga.isoformat(),
                    "latest_utc": gb.isoformat(),
                    "interval_count": 1,
                    "reasons": [row["reason"]],
                    "recoverable": False,
                })
            elif ga < horizon < gb:
                expired_raw.append({
                    "source_family": row["source_family"],
                    "source": row["source"],
                    "query": row.get("query"),
                    "policy_sha256": row["policy_sha256"],
                    "earliest_utc": ga.isoformat(),
                    "latest_utc": horizon.isoformat(),
                    "interval_count": 1,
                    "reasons": [row["reason"]],
                    "recoverable": False,
                })
                still_active.append(_restore_within_verified(dict(row, interval=_span(horizon, gb))))
            else:
                still_active.append(_restore_within_verified(row))
        else:
            if gb <= scan_cutoff:
                still_active.append(dict(
                    row,
                    status="horizon_unverified",
                    unverified_reason="queryable_horizon_unverified",
                ))
            elif ga < scan_cutoff < gb:
                still_active.append(dict(
                    row,
                    interval=_span(ga, scan_cutoff),
                    status="horizon_unverified",
                    unverified_reason="queryable_horizon_unverified",
                ))
                still_active.append(dict(row, interval=_span(scan_cutoff, gb)))
            else:
                still_active.append(row)

    # Deduplicate active_gaps deterministically (keeping highest recheck_count on identical keys)
    dedup_active = {}
    for row in still_active:
        key = (
            row["source_family"],
            row["source"],
            row.get("query"),
            row["policy_sha256"],
            row["reason"],
            row["interval"][0],
            row["interval"][1],
            row["status"],
            row.get("unverified_reason"),
        )
        prev_row = dedup_active.get(key)
        if prev_row is None or int(row.get("recheck_count", 0)) > int(prev_row.get("recheck_count", 0)):
            dedup_active[key] = row
    final_active = [dedup_active[k] for k in sorted(dedup_active, key=lambda x: (x[0], x[1], x[5], x[6], x[4]))]
    final_expired = _compact_expired(expired_raw)

    return _history_summary(final_active, final_expired, base_warnings, previous_token)


def _history_summary(final_active, final_expired, base_warnings, previous_token):
    # Build content-free history_warnings
    warnings_by_dig = {}
    for w in base_warnings:
        warnings_by_dig[digest(w)] = w
    for row in final_active:
        if row["status"] == "rechecked_unverified":
            w = {
                "kind": "rechecked_unverified",
                "source": row["source"],
                "reason": row.get("unverified_reason", "no_time_echo"),
                "interval": list(row["interval"]),
            }
            warnings_by_dig[digest(w)] = w
        elif row["status"] == "horizon_unverified":
            w = {
                "kind": "horizon_unverified",
                "source": row["source"],
                "reason": row.get("unverified_reason", "queryable_horizon_unverified"),
                "interval": list(row["interval"]),
            }
            warnings_by_dig[digest(w)] = w
    for row in final_expired:
        w = {
            "kind": "expired_gap",
            "source": row["source"],
            "reason": ",".join(row["reasons"]),
            "earliest_utc": row["earliest_utc"],
            "latest_utc": row["latest_utc"],
            "interval_count": row["interval_count"],
            "recoverable": False,
        }
        warnings_by_dig[digest(w)] = w
    final_warnings = [warnings_by_dig[k] for k in sorted(warnings_by_dig)]

    # Determine history_status independently of the current plan.
    has_active_unresolved = any(g["status"] == "active" for g in final_active)
    has_unverified = any(g["status"] in ("rechecked_unverified", "horizon_unverified") for g in final_active)
    if previous_token == "unknown" and not final_active and not final_expired:
        hstatus = "unknown_origin"
    elif has_active_unresolved:
        hstatus = "active_gaps"
    elif has_unverified:
        hstatus = "unverified_only"
    elif final_expired or any(w["kind"] in ("unknown_origin", "expired_summary_only") for w in final_warnings):
        hstatus = "expired_warnings" if final_expired else "unknown_origin"
    else:
        hstatus = "clean"

    # Compatibility summary view for digest display
    unscanned_view = []
    for w in final_warnings:
        if w["kind"] in ("unknown_origin", "expired_summary_only"):
            unscanned_view.append(dict(source=w["source"], reason=w["reason"], interval=None))
    for g in final_active:
        unscanned_view.append(dict(source=g["source"], reason=g["reason"], interval=g["interval"], status=g["status"]))
    for g in final_expired:
        unscanned_view.append(dict(source=g["source"], reason=",".join(g["reasons"]),
                                   interval=[g["earliest_utc"], g["latest_utc"]], expired=True))

    return final_active, final_expired, final_warnings, hstatus, unscanned_view


def reconcile_cross_day_continuation(parent_state, candidate_doc, *, require_hourly=None, source_queryable_days=None):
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

    require(pid.get("parent_report_date") == lc["report_date"] and pid.get("parent_run_id") == lc.get("run_id")
            and pid.get("summary_only") == lc.get("summary_only", False)
            and _instant(pid.get("parent_effective_cutoff")) == p_dt, "parent metadata mismatch")
    hourly = "counts_list" in {t["tag"] for t in detail["tasks"]}
    if require_hourly is not None:
        require(hourly == require_hourly, "hourly policy mismatch")
    sqd = detail["source_queryable_days"]
    if source_queryable_days is None:
        require(all(days is None for days in sqd.values()), "finite horizons require trusted source_queryable_days")
    else:
        require(digest(sqd) == digest(source_queryable_days), "source_queryable_days policy mismatch")
    expected = carry_v3(parent_state=parent_state, parent_bundle=None, tasks=detail["tasks"],
                        start=end_dt - DAY, end=end_dt, prev=p_dt, previous_token=audit["previous"],
                        contract={"hourly": hourly, "list_query": list_task["query"]},
                        policy_sha=audit["contract_sha256"], source_queryable_days=sqd)
    for key, value in zip(("active_gaps", "expired_gaps", "history_warnings", "history_status", "unscanned_history"), expected):
        require(digest(detail.get(key)) == digest(value), "continuation mismatch: " + key)

    # Check intermediate days missed for non-list delivery alerting
    parent_day = dt.date.fromisoformat(lc["report_date"])
    cand_day = dt.date.fromisoformat(candidate_doc["report_date"])
    require(cand_day > parent_day, "cross-day reconciliation requires a newer day")
    require(pid["summary_only"] == ((cand_day - parent_day).days >= RETENTION_DAYS_BJ),
            "parent retention mismatch")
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
    retention_days_bj=RETENTION_DAYS_BJ,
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

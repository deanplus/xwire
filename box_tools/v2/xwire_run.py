"""Offline evaluation of declared free-connector tasks (Box v2 / bundle_version=3). No network or publication."""
from collections import defaultdict
import datetime as dt
import hashlib
import json
from pathlib import Path
import re

from xwire_bundle import (
    BJ,
    DAY,
    HANDLE,
    ID,
    UTC,
    digest,
    loads,
    match,
    require,
    timestamp,
    validate,
    validate_parent_state,
)

SLICE = re.compile(r"(\d{8}T\d{6}Z)_(\d{8}T\d{6}Z)_p([1-9]\d*)\.json")
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,47}")
QUERYABLE_HORIZON_DAYS = 7
RETENTION_DAYS_BJ = 7


def instant(text):
    return timestamp(text).astimezone(UTC)


def span(a, b):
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
    return f"site:{tag}"


def _normalize_intervals(intervals):
    parsed = sorted(
        (a if isinstance(a, dt.datetime) else instant(a), b if isinstance(b, dt.datetime) else instant(b))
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


def _subtract_intervals(base, covers):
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


def history(directory, profile, read):
    """Read-only diagnostic reader for legacy exports/. Never used to advance formal progress."""
    docs = []
    if not directory.is_dir():
        return None
    for path in sorted(directory.iterdir()):
        require(path.suffix == ".json", "unexpected export")
        doc = validate(loads(read(path)), profile=profile)
        require(path.stem == doc["audit"]["run_id"], "run identity")
        docs.append(doc)
    return max(docs, key=lambda d: (instant(d["cutoff_bj"]), d["audit"]["sequence"]), default=None)


def guard(old, new):
    """Strict same-day anti-regression guard comparing real gap ranges, unknown scopes, IDs, origins, and text."""
    if not old:
        return
    require(instant(old["cutoff_bj"]) <= instant(new["cutoff_bj"]), "cutoff regression")
    if old["report_date"] != new["report_date"]:
        return
    require(old["audit"]["contract_sha256"] == new["audit"]["contract_sha256"], "policy changed on rerun")
    require(set(new["coverage"]["incomplete_groups"]) <= set(old["coverage"]["incomplete_groups"])
            and (old["run_status"] == "partial" or new["run_status"] != "partial")
            and (old["coverage_detail"]["plan_status"] == "partial"
                 or new["coverage_detail"]["plan_status"] != "partial"),
            "same-day coverage regression")

    # Compare per-task real uncovered intervals, reasons, and effective_unknown scope
    old_tasks = {t["tag"]: t for t in old["coverage_detail"]["tasks"]}
    for nt in new["coverage_detail"]["tasks"]:
        tag = nt["tag"]
        ot = old_tasks.get(tag)
        if ot is None:
            require(nt["met"] and not nt["uncovered"], "same-day new task uncovered regression")
            continue
        require(set(nt["reasons"]) <= set(ot["reasons"]), "same-day task reason regression")
        if ot.get("effective_unknown") is False:
            require(nt.get("effective_unknown") is False, "same-day effective_unknown regression")
        old_unc = _normalize_intervals(
            ot.get("uncovered") or ([ot["target"]] if (not ot["met"] and ot.get("target")) else [])
        )
        new_unc = _normalize_intervals(
            nt.get("uncovered") or ([nt["target"]] if (not nt["met"] and nt.get("target")) else [])
        )
        require(not _subtract_intervals(new_unc, old_unc), "same-day uncovered range expanded")

    # Compare active gap ranges if old bundle carries v3 active_gaps
    if "active_gaps" in old["coverage_detail"] and "active_gaps" in new["coverage_detail"]:
        old_by_fam = defaultdict(list)
        for g in old["coverage_detail"]["active_gaps"]:
            old_by_fam[g["source_family"]].append(g["interval"])
        for g in new["coverage_detail"]["active_gaps"]:
            fam_old = _normalize_intervals(old_by_fam.get(g["source_family"], []))
            fam_new = _normalize_intervals([g["interval"]])
            require(not _subtract_intervals(fam_new, fam_old), "same-day active_gaps range expanded")

    incoming = {r["id"]: r for r in new["tweets"] + new["evidence_tweets"]}
    for zone in ("tweets", "evidence_tweets"):
        for r in old[zone]:
            newer = incoming.get(r["id"])
            require(newer and set(r["sources"]) <= set(newer["sources"])
                    and {o["source"] for o in r["origins"]} <= {o["source"] for o in newer["origins"]}
                    and all(r[k] == newer[k] for k in ("author_id", "username", "created_at_utc"))
                    and len(newer["text"]) >= len(r["text"]), "same-day evidence regression")


def validate_choices(d, c, previous):
    fields = {"hotspots", "reason", "extra", "by_ids", "selected", "omitted", "adjustments"}
    require(isinstance(d, dict) and set(d) <= fields, "invalid tasks")
    prior = previous["choices"] if previous else {}
    for k in fields:
        if k == "reason":
            require(isinstance(d.get(k, ""), str) and (k not in prior or d.get(k) == prior[k]), "reason changed")
        elif k in ("omitted", "adjustments", "hotspots"):
            v = d.get(k, {})
            require(isinstance(v, dict) and all(v.get(key) == val for key, val in prior.get(k, {}).items()),
                    "task withdrawn")
        else:
            v = d.get(k, [])
            require(isinstance(v, list) and all(isinstance(x, str) for x in v)
                    and len(set(v)) == len(v) and set(prior.get(k, [])) <= set(v), "invalid selection")
    require(all(match(ID, i) for i in d.get("by_ids", [])), "invalid ID")
    require(all(isinstance(s, str) and s.strip() for s in d.get("omitted", {}).values()), "omission reason")
    hot = d.get("hotspots", {})
    require(c["hotspot_kind"] or not (hot or "reason" in d), "unexpected hotspot")
    events = set()
    for key, item in hot.items():
        require(match(NAME, key) and key.startswith("hot_") and isinstance(item, dict)
                and set(item) == {"event", "query"} and all(isinstance(x, str) and x.strip() for x in item.values()),
                "invalid event/query")
        events.add(item["event"])
    require(len(events) <= c["max_events"], "too many events")
    return d, len(events)


def choices(work, c, previous):
    path = work / "tasks.json"
    d = loads(path.read_bytes()) if path.exists() else {}
    return validate_choices(d, c, previous)


def discover(work):
    result = defaultdict(lambda: defaultdict(dict))
    for file in sorted(work.rglob("*")):
        rel = file.relative_to(work)
        if rel.parts[0] == "retry" or str(rel) == "tasks.json":
            continue
        require(rel.parts[0] in ("list", "gap", "site", "counts", "by_ids"), "unknown directory")
        if file.is_dir():
            continue
        parts = rel.parts
        if parts[0] in ("site", "counts"):
            require(len(parts) == 3, "expected site/group or counts/list or counts/gap")
            tag = parts[1] if parts[0] == "site" else "counts_" + parts[1]
            require(parts[0] != "site" or tag not in ("list", "gap", "by_ids") and not tag.startswith("counts_"),
                    "reserved site group")
        else:
            require(len(parts) == 2, "nested inputs")
            tag = parts[0]
        if tag == "by_ids":
            m = re.fullmatch(r"([A-Za-z0-9_-]+)_p([1-9]\d*)\.json", file.name)
            require(m, "invalid ID page")
            key, num = m[1], int(m[2])
        else:
            m = SLICE.fullmatch(file.name)
            require(m, "expected UTCstart_UTCend_pN.json")
            key = tuple(dt.datetime.strptime(x, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC) for x in m.groups()[:2])
            require(key[0] < key[1], "empty slice")
            num = int(m[3])
        raw = file.read_bytes()
        data = loads(raw)
        require(isinstance(data, dict) and num not in result[tag][key], "duplicate or invalid page")
        result[tag][key][num] = (str(rel), hashlib.sha256(raw).hexdigest(), data)
    return result


def bind(users, aid, handle):
    require(match(ID, aid) and match(HANDLE, handle) and handle.lower() != "i", "invalid author")
    require(users.setdefault(aid, handle.lower()) == handle.lower(), "conflicting author")


class Evidence:
    def __init__(self, lib, c, selection, frozen_by_ids=()):
        self.lib, self.c, self.selection = lib, c, selection
        self.frozen_by_ids = set(frozen_by_ids)
        self.pages, self.users, self.rows, self.notes = [], {}, {}, set()
        self.identities = {}

    def add(self, item, tag, sha, bounds):
        if not isinstance(item, dict) or not match(ID, item.get("id")):
            return None, "malformed_item"
        tid = item["id"]
        raw_author = item.get("author")
        if raw_author is not None and not isinstance(raw_author, dict):
            return None, "malformed_item"
        author = raw_author or {}
        aid = item.get("author_id", author.get("id"))
        require(author.get("id", aid) == aid, "embedded author conflict")
        if not match(ID, aid):
            return None, "malformed_item"
        for h in (item.get("username"), author.get("username"), author.get("screen_name")):
            if h is not None:
                bind(self.users, aid, h)
        require(self.identities.setdefault(tid, aid) == aid, "conflicting status author")
        if aid not in self.users or "fx_author" in item or item.get("provider") == "fxtwitter":
            return None, "malformed_item"
        raw_note = item.get("note_tweet")
        if raw_note is not None and not isinstance(raw_note, dict):
            return None, "malformed_item"
        text = (raw_note or {}).get("text") or item.get("text")
        if not isinstance(text, str) or not text.strip():
            return None, "malformed_item"
        raw = item.get("created_at", item.get("created_at_utc"))
        if raw is None and tag == "by_ids" and tid in self.rows:
            raw = self.rows[tid]["created_at_utc"]
        try:
            created = instant(raw)
        except ValueError:
            return None, "malformed_item"
        if tid in self.rows:
            require(instant(self.rows[tid]["created_at_utc"]) == created, "conflicting status time")
        if tag != "by_ids":
            if not (bounds[0] <= created < bounds[1]):
                return None, "filtered_out_of_window"
            if self.lib._is_reply_or_pure_rt(item):
                return None, "filtered_reply_or_rt"
        elif tid not in self.frozen_by_ids:
            raise ValueError("preview ID selection first")
        normalized = self.lib._normalize_tweet(dict(item, author_id=aid, username=self.users[aid],
                                                   created_at=created.isoformat()), {}, tag)
        if not normalized:
            return None, "malformed_item"
        row, note = normalized
        row["created_at_utc"] = created.isoformat()
        if tid in self.rows:
            self.lib._merge_tweet_into(self.rows[tid], row, tag, note, self.notes)
        else:
            self.rows[tid] = row
            row["origins"] = []
            if note:
                self.notes.add(tid)
        self.rows[tid]["origins"].append(dict(source=tag, page_sha256=sha))
        return tid, None

    def task(self, tag, chains, bounds, query, order, kind="exhaustive"):
        counts = tag.startswith("counts_")
        errors, ids, buckets, pages, missing = set(), set(), {}, [], []
        cursor = bounds[0]
        ok = tail = unknown = False
        explicit_empty_pages = 0
        non_empty_raw_pages = 0
        for key, chain in sorted(chains.items()):
            if tag != "by_ids":
                a, b = key
                require(bounds[0] <= a < b <= bounds[1], "slice outside target")
                if cursor != a:
                    errors.add("slice_gap" if cursor < a else "overlap")
                    if cursor < a:
                        missing.append(span(cursor, a))
                cursor = max(cursor, b)
                if tag == "gap" and b - a > DAY:
                    errors.add("unsplit_gap")
            token, tokens = None, set()
            for expected, (num, (path, sha, data)) in enumerate(sorted(chain.items()), 1):
                meta = data.get("meta", {})
                require(isinstance(meta, dict), "invalid meta")

                def echo(k):
                    values = [obj[k] for obj in (data, meta, data.get("request", {})) if k in obj]
                    require(not values or all(v == values[0] for v in values), "conflicting " + k)
                    return values[0] if values else None

                require(isinstance(data.get("request", {}), dict) and not ("data" in data and "tweets" in data),
                        "ambiguous page")
                invalid = data.get("errors") or data.get("error") or meta.get("errors") or echo("truncated")
                if invalid:
                    errors.add("errors_or_truncation")
                if echo("query") not in (None, query) or echo("sort_order") not in (None, order):
                    errors.add("query_or_sort_conflict")
                    invalid = True
                if echo("page_num") is not None:
                    require(type(echo("page_num")) is int, "invalid page number")
                if echo("page_num") not in (None, num) or expected != num or (expected > 1 and not token):
                    errors.add("broken_pagination")
                incoming = echo("pagination_token")
                if incoming is not None and incoming != token:
                    errors.add("cursor_mismatch")
                token = echo("next_token")
                if token is not None:
                    require(isinstance(token, str) and token.strip(), "invalid token")
                    if token in tokens:
                        errors.add("cursor_loop")
                    tokens.add(token)
                actual = [None, None]
                adj = self.selection.get("adjustments", {}).get(path, {})
                require(isinstance(adj, dict) and set(adj) <= {"start_time", "end_time", "truncated"}, "adjustment")
                if adj.get("truncated"):
                    errors.add("reported_truncation")
                if tag != "by_ids":
                    for i, field in enumerate(("start_time", "end_time")):
                        value = echo(field)
                        if value is None:
                            unknown = True
                        else:
                            actual[i] = instant(value).isoformat()
                        for v in (value, adj.get(field)):
                            if v is not None and instant(v) != key[i]:
                                errors.add("adjusted_range")
                                edge = instant(v)
                                if i == 0 and edge > a:
                                    missing.append(span(a, min(b, edge)))
                                elif i == 1 and edge < b:
                                    missing.append(span(max(a, edge), b))
                data_rows = data.get("data", data.get("tweets", []))
                require(isinstance(data_rows, list), "invalid data")
                n = len(data_rows)
                size = echo("result_count")
                if (size is not None and (type(size) is not int or n != size)) or (not n and size != 0):
                    errors.add("result_count")
                    invalid = True
                if not counts and n > (self.c["max_by_ids"] if tag == "by_ids" else self.c["max_items_per_page"]):
                    errors.add("over_limit")
                entry = dict(path=path, sha256=sha, task=tag, page=num, raw=n, valid=0, next=bool(token),
                             binding="echoed" if echo("query") and echo("sort_order") else "declared",
                             incoming="echoed" if incoming else "unknown", effective=actual)
                pages.append(entry)
                self.pages.append(entry)
                if counts:
                    bucket_sum = 0
                    all_counts_valid = True
                    for bucket in data_rows:
                        if not isinstance(bucket, dict) or not {"start", "end", "tweet_count"} <= set(bucket):
                            errors.add("invalid_bucket")
                            all_counts_valid = False
                            continue
                        try:
                            s, e = instant(bucket["start"]), instant(bucket["end"])
                        except ValueError:
                            errors.add("invalid_bucket")
                            all_counts_valid = False
                            continue
                        count = bucket["tweet_count"]
                        if (not a <= s < e <= b or type(count) is not int or count < 0
                                or (s, e) in buckets):
                            errors.add("invalid_bucket")
                            all_counts_valid = False
                            continue
                        buckets[s, e] = count
                        bucket_sum += count
                        entry["valid"] += 1
                    total = meta.get("total_tweet_count")
                    if total is not None and (type(total) is not int or not all_counts_valid or total != bucket_sum):
                        errors.add("invalid_total")
                else:
                    inc_obj = data.get("includes")
                    require(inc_obj is None or isinstance(inc_obj, dict), "invalid includes")
                    inc_users = (inc_obj or {}).get("users", [])
                    top_users = data.get("users", [])
                    require(isinstance(inc_users, list) and isinstance(top_users, list), "invalid users")
                    for user in inc_users + top_users:
                        require(isinstance(user, dict) and "id" in user and "username" in user, "invalid user")
                        bind(self.users, user["id"], user["username"])
                    if not n and type(size) is int and size == 0 and not token and not invalid:
                        ok = True
                        explicit_empty_pages += 1
                    else:
                        non_empty_raw_pages += 1
                    discard_reasons = defaultdict(int)
                    for item in data_rows:
                        tid, reason = self.add(item, tag, sha, key)
                        if tid:
                            ok |= not bool(invalid)
                            ids.add(tid)
                            entry["valid"] += 1
                        else:
                            discard_reasons[reason] += 1
                            if reason == "malformed_item":
                                errors.add("malformed_item")
                    if discard_reasons:
                        entry["discard_reasons"] = dict(sorted(discard_reasons.items()))
                entry["discarded"] = n - entry["valid"]
            tail |= bool(token)
            if kind == "exhaustive" and token:
                errors.add("tail")
            if kind == "sample" and (len(chain) > 1 or len(chains) > 1):
                errors.add("extra_screen")
        if not chains:
            errors.add("missing")
        elif not counts and not ok:
            errors.add("no_valid_content")
        if tag != "by_ids" and cursor < bounds[1]:
            missing.append(span(cursor, bounds[1]))
            errors.add("slice_gap")
        explicit_empty = (
            not counts
            and bool(chains)
            and explicit_empty_pages > 0
            and non_empty_raw_pages == 0
            and len(ids) == 0
            and not errors
            and not tail
        )
        task = dict(tag=tag, kind=kind, target=span(*bounds) if tag != "by_ids" else None,
                    query=query, order=order, count=len(ids), pages=len(pages), tail=tail,
                    effective_unknown=unknown, uncovered=missing, reasons=sorted(errors),
                    met=not errors, valid_content=ok, explicit_empty=explicit_empty, ids=sorted(ids))
        return task, buckets

    def reconcile(self, tag, chains, bounds, source):
        t, buckets = self.task("counts_" + tag, chains, bounds, self.c["list_query"], None)
        spans = self.lib._canonical_utc_hour_spans(*bounds)
        observed = defaultdict(int)
        for tid in source["ids"]:
            stamp = instant(self.rows[tid]["created_at_utc"])
            observed[stamp.replace(minute=0, second=0, microsecond=0)] += 1
        t["buckets"] = [dict(span=span(a, b), expected=buckets.get((a, b)),
                             observed=observed[a.replace(minute=0, second=0, microsecond=0)]) for a, b in spans]
        state = "matched"
        if not chains:
            state = "missing"
        elif t["reasons"] or set(spans) != set(buckets):
            state = "invalid" if t["reasons"] or set(buckets) - set(spans) else "missing"
        elif any(r["observed"] != r["expected"] for r in t["buckets"]):
            state = "mismatch"
        t.update(reconciliation=state, met=state == "matched", count=len(buckets))
        if not t["met"]:
            t["reasons"] = sorted(set(t["reasons"]) | {"hourly_" + state})
        return t


def _compact_expired(items):
    """Compact expired gaps into content-free summary records by (source_family, source, query, policy_sha256)."""
    grouped = {}
    for item in items:
        key = (item["source_family"], item["source"], item.get("query"), item["policy_sha256"])
        a = instant(item["earliest_utc"])
        b = instant(item["latest_utc"])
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
        ba, bb = instant(b["span"][0]), instant(b["span"][1])
        if bb <= ix_a or ba >= ix_b:
            continue
        if b.get("observed") != b.get("expected"):
            return False, False
        covered.append((max(ba, ix_a), min(bb, ix_b)))
    if _subtract_intervals([(ix_a, ix_b)], _normalize_intervals(covered)):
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
    queryable_horizon_days=QUERYABLE_HORIZON_DAYS,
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
                    earliest_utc=instant(iv[0]).isoformat(),
                    latest_utc=instant(iv[1]).isoformat(),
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
        ta, tb = instant(t["target"][0]), instant(t["target"][1])
        updated = []
        for row in active:
            if (row["source_family"] != fam
                    or row.get("query") != t.get("query")
                    or row["policy_sha256"] != policy_sha):
                updated.append(row)
                continue
            ga, gb = instant(row["interval"][0]), instant(row["interval"][1])
            if tb <= ga or ta >= gb:
                updated.append(row)
                continue
            ia, ib = max(ga, ta), min(gb, tb)
            if ga < ia:
                updated.append(dict(row, interval=span(ga, ia)))
            if ib < gb:
                updated.append(dict(row, interval=span(ib, gb)))
            # Evaluate intersection [ia, ib)
            if fam == "list":
                hourly_ok, counts_unknown = _ai_hourly_proved_for_intersection(tag, ia, ib, tasks_by_tag, require_hourly)
                if not hourly_ok:
                    updated.append(dict(row, interval=span(ia, ib)))
                elif not t["effective_unknown"] and not counts_unknown:
                    # Proven coverage with echoed bounds (and AI bucket match): retire [ia, ib)!
                    pass
                else:
                    rechecked = dict(
                        row,
                        interval=span(ia, ib),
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
                        interval=span(ia, ib),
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

    # 3) Split out intervals beyond connector queryable horizon into expired_gaps
    horizon = end - dt.timedelta(days=queryable_horizon_days)
    if prev is not None and prev < min(start, horizon):
        exp_end = min(start, horizon)
        expired_raw.append({
            "source_family": "list",
            "source": "gap",
            "query": contract["list_query"],
            "policy_sha256": policy_sha,
            "earliest_utc": prev.isoformat(),
            "latest_utc": exp_end.isoformat(),
            "interval_count": 1,
            "reasons": ["expired_beyond_queryable_horizon"],
            "recoverable": False,
        })
        if require_hourly:
            expired_raw.append({
                "source_family": "counts",
                "source": "counts_gap",
                "query": contract["list_query"],
                "policy_sha256": policy_sha,
                "earliest_utc": prev.isoformat(),
                "latest_utc": exp_end.isoformat(),
                "interval_count": 1,
                "reasons": ["expired_beyond_queryable_horizon"],
                "recoverable": False,
            })

    still_active = []
    for row in active:
        ga, gb = instant(row["interval"][0]), instant(row["interval"][1])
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
            still_active.append(dict(row, interval=span(horizon, gb)))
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

    # Determine history_status (matches xwire_bundle._validate_v3 recomputation)
    has_active_unresolved = any(g["status"] == "active" for g in final_active)
    has_unverified = any(g["status"] == "rechecked_unverified" for g in final_active)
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


def require_registered(c, tag, frozen):
    if tag in {g["id"] for g in c["groups"] if g["when"] == "list_gap"}:
        require(tag in frozen.get("selected", []), "preview conditional selection first")
    if tag.startswith("hot_"):
        require(tag in frozen.get("hotspots", {}), "preview hotspot selection first")
    if tag.endswith("_extra"):
        require(tag[:-6] in frozen.get("extra", []), "preview additional screen first")
    if tag == "by_ids":
        require(bool(frozen.get("by_ids")), "preview ID selection first")


def evaluate(args, work, manifest, lib, parent_state, parent_bundle, previous):
    c = manifest["collection_contract"]
    start, end = instant(args.start), instant(args.end)
    require(end - start == DAY and not start.microsecond and not end.microsecond, "invalid window")
    report_date = end.astimezone(BJ).date().isoformat()
    p = args.prev_cutoff

    parent_identity = None
    sequence = 1
    prev = None if p in ("first", "unknown") else instant(p)
    require(not prev or (not prev.microsecond and prev <= end), "cutoff regression")
    if parent_state is not None:
        validate_parent_state(parent_state, profile=args.profile, environment=c["environment"])
        lc = parent_state["last_confirmed"]
        dpi = parent_state["data_parent_identity"]
        if lc is None:
            require(p == parent_state["initial_mode"], "prev_cutoff does not match initial parent state")
            parent_identity = {
                "revision": parent_state["revision"],
                "data_state_sha256": dpi["data_state_sha256"],
                "parent_run_id": None,
                "parent_report_date": None,
                "parent_sequence": 0,
                "parent_effective_cutoff": None,
                "summary_only": False,
            }
            sequence = 1
        else:
            valid = lc.get("effective_cutoff")
            require((valid is None and p == "unknown")
                    or (valid is not None and p not in ("first", "unknown") and instant(p) == instant(valid)),
                    "previous effective cutoff changed")
            if lc["report_date"] == report_date:
                require(not lc.get("summary_only", False),
                        "cannot replace same-day report when parent is summary_only")
                require(parent_bundle is not None,
                        "same-day rerun requires verified --parent-bundle matching parent state")
            parent_identity = {
                "revision": parent_state["revision"],
                "data_state_sha256": dpi["data_state_sha256"],
                "parent_run_id": lc.get("run_id"),
                "parent_report_date": lc["report_date"],
                "parent_sequence": lc["sequence"],
                "parent_effective_cutoff": valid,
                "summary_only": bool(lc.get("summary_only", False)),
            }
            sequence = lc["sequence"] + 1
    else:
        require(p in ("first", "unknown"), "confirmed --parent-state required for explicit prev_cutoff")
        require(parent_bundle is None, "--parent-bundle requires --parent-state")

    choices_doc, events = choices(work, c, previous)
    files = discover(work)
    frozen = previous["choices"] if previous else {}
    frozen_by_ids = frozen.get("by_ids", [])
    for tag in files:
        require_registered(c, tag, frozen)
    ev = Evidence(lib, c, choices_doc, frozen_by_ids)
    tasks = []

    def collect(tag, bounds, query, order, kind="exhaustive"):
        t, _ = ev.task(tag, files.pop(tag, {}), bounds, query, order, kind)
        tasks.append(t)
        return t

    gap_start = max(prev, end - dt.timedelta(days=QUERYABLE_HORIZON_DAYS)) if prev else start
    windows = {"list": (start, end)}
    if gap_start < start:
        windows["gap"] = (gap_start, start)
    for tag, bounds in windows.items():
        t = collect(tag, bounds, c["list_query"], "recency")
        if c["hourly"]:
            counted = ev.reconcile(tag, files.pop("counts_" + tag, {}), bounds, t)
            t["reconciliation"] = counted["reconciliation"]
            tasks.append(counted)
        else:
            t["reconciliation"] = "not_required"
    list_ok = tasks[0]["met"] and tasks[0]["reconciliation"] in ("matched", "not_required")
    required = {g["id"] for g in c["groups"] if g["when"] == "always"}
    conditional = {g["id"] for g in c["groups"] if g["when"] == "list_gap"}
    selected = set(choices_doc.get("selected", []))
    omitted = set(choices_doc.get("omitted", {}))
    extra = set(choices_doc.get("extra", []))
    require(not selected & omitted and selected | omitted <= (set() if list_ok else conditional)
            and extra <= selected | required, "unexpected conditional selection")
    for g in c["groups"]:
        tag = g["id"]
        if tag in required | selected:
            collect(tag, (start, end), g["query"], g["sort_order"], g["kind"])
            if tag in extra:
                require(g["extra_order"], "extra order not allowed")
                collect(tag + "_extra", (start, end), g["query"], g["extra_order"], "sample")
    ready = list_ok or conditional == selected | omitted
    if c["hotspot_kind"]:
        ready = events >= 3 or bool(choices_doc.get("reason", "").strip())
        for tag, item in choices_doc.get("hotspots", {}).items():
            collect(tag, (start, end), item["query"], c["hotspot_order"], c["hotspot_kind"])
    if args.action == "seal":
        require(ready, "declare all selections and reasons before sealing")
    requested = set(choices_doc.get("by_ids", []))
    if requested:
        t = collect("by_ids", (start, end), None, None)
        t["missing_ids"] = sorted(requested - set(t["ids"]))
        if t["missing_ids"]:
            t["reasons"].append("missing_ids")
            t["met"] = False
    require(not files, "undeclared inputs: " + str(list(files)))
    require(set(choices_doc.get("adjustments", {})) <= {r["path"] for r in ev.pages}, "unknown adjustment")
    require(any(t["valid_content"] for t in tasks if t["tag"] in required | {"list"}), "no successful primary page")

    active_gaps, expired_gaps, history_warnings, history_status, unscanned_view = carry_v3(
        parent_state=parent_state,
        parent_bundle=parent_bundle,
        tasks=tasks,
        start=start,
        end=end,
        prev=prev,
        previous_token=p,
        contract=c,
        policy_sha=manifest["contract_sha256"],
        queryable_horizon_days=QUERYABLE_HORIZON_DAYS,
    )

    incomplete = [t["tag"] for t in tasks if not t["met"] or t["tail"] or t["effective_unknown"]]
    if active_gaps or expired_gaps or history_warnings:
        incomplete.append("history")
    if not ready:
        incomplete.append("selection")

    # Separate plan_status (current run's plan tasks & selections) from historical gaps!
    plan = "met" if ready and all(t["met"] for t in tasks) else "partial"

    tweets, evidence = [], []
    for row in ev.rows.values():
        in_window = start <= instant(row["created_at_utc"]) < end
        (tweets if in_window else evidence).append(row)
    if parent_bundle and parent_bundle["report_date"] == report_date:
        # On a rolling same-day window, bind freshly re-read IDs to their prior list/site origins.
        prior = {r["id"]: r for r in parent_bundle["tweets"] + parent_bundle["evidence_tweets"]}
        retained = set()
        for r in evidence:
            old = prior.get(r["id"])
            if not old or "by_ids" not in r["sources"]:
                continue
            for origin in old["origins"]:
                if origin not in r["origins"]:
                    r["origins"].append(origin)
                    retained.add((origin["source"], origin["page_sha256"]))
                if origin["source"] not in r["sources"]:
                    r["sources"].append(origin["source"])
        for page in parent_bundle["audit"]["pages"]:
            key = (page["task"], page["sha256"])
            if key in retained:
                ev.pages.append(dict(page, prior_run=page.get("prior_run", parent_bundle["audit"]["run_id"])))
                retained.remove(key)

    status = "partial" if incomplete else "complete" if tweets else "empty"
    fixed = dict(
        manifest=digest(manifest),
        start=args.start,
        end=args.end,
        prev=p,
        run=args.run_id,
        parent_identity=parent_identity,
        parent_bundle_digest=digest(parent_bundle) if parent_bundle is not None else None,
        main={r["path"]: r["sha256"] for r in ev.pages if r["task"] == "list" and "prior_run" not in r},
    )
    eff_cutoff = (
        (end if tasks[0]["valid_content"] else prev).astimezone(BJ).isoformat()
        if (tasks[0]["valid_content"] or prev)
        else None
    )
    detail = dict(
        version=3,
        plan_status=plan,
        history_status=history_status,
        tasks=tasks,
        active_gaps=active_gaps,
        expired_gaps=expired_gaps,
        history_warnings=history_warnings,
        unscanned_history=unscanned_view,
        effective_cutoff=eff_cutoff,
        list_met=list_ok,
        list_explicit_empty=bool(tasks[0].get("explicit_empty", False)),
        queryable_horizon_days=QUERYABLE_HORIZON_DAYS,
        retention_days_bj=RETENTION_DAYS_BJ,
        events=events,
        selected_subgroups=len(selected),
        logical_groups=len(required) + bool(selected),
        skipped=sorted(conditional - selected),
        main_count=len(tweets),
        evidence_count=len(evidence),
    )
    body = dict(
        bundle_version=3,
        environment=c["environment"],
        release_id=c["release_id"],
        profile=args.profile,
        collector="grok-box",
        run_status=status,
        report_date=report_date,
        cutoff_bj=end.astimezone(BJ).isoformat(),
        window_start_bj=start.astimezone(BJ).isoformat(),
        prev_cutoff_bj=prev.astimezone(BJ).isoformat() if prev else None,
        coverage=dict(status=status, incomplete_groups=incomplete),
        groups=[dict(tag=t["tag"], count=t["count"]) for t in tasks],
        coverage_detail=detail,
        audit=dict(
            run_id=args.run_id,
            environment=c["environment"],
            release_id=c["release_id"],
            parent_identity=parent_identity,
            pages=ev.pages,
            choices=choices_doc,
            previous=p,
            sequence=sequence,
            contract_sha256=manifest["contract_sha256"],
            baseline=digest(fixed),
        ),
        merged_unique_tweets=len(tweets),
        tweets=tweets,
        evidence_tweets=evidence,
    )
    return body, fixed, choices_doc


def reader(body, args, lib):
    detail = body["coverage_detail"]
    lines = [
        f"# {body['report_date']} 预览 {body['run_status']} / 计划 {detail['plan_status']} / 历史 {detail['history_status']}",
        f"主窗 {detail['main_count']}，窗外 {detail['evidence_count']}，逻辑组 {detail['logical_groups']}，"
        f"条件子组 {detail['selected_subgroups']}，热点事件 {detail['events']}",
        "活动缺口 " + json.dumps(detail["active_gaps"], ensure_ascii=False),
        "过期缺口 " + json.dumps(detail["expired_gaps"], ensure_ascii=False),
        "历史警示 " + json.dumps(detail["history_warnings"], ensure_ascii=False),
    ]
    for t in detail["tasks"]:
        lines.append("- " + json.dumps({k: v for k, v in t.items() if k != "ids"}, ensure_ascii=False))
    heavy = {x.lower().lstrip("@") for x in args.heavy_authors.split(",")}
    for zone, rows in (("主窗", body["tweets"]), ("空档列表", [r for r in body["evidence_tweets"] if "gap" in r["sources"]]),
                       ("窗外补读", [r for r in body["evidence_tweets"] if "gap" not in r["sources"]])):
        lines.append("## " + zone)
        for r in rows:
            text = "折叠" if lib._should_fold_heavy(r, heavy) else r["text"]
            lines.append(f"- {r['created_at_bj']} {r['sources']} {r['url']} {text}")
    return "\n".join(lines) + "\n"

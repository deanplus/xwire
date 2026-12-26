"""Offline evaluation of declared free-connector tasks. No network or publication."""
from collections import defaultdict
import datetime as dt
import hashlib
import json
from pathlib import Path
import re

from xwire_bundle import BJ, HANDLE, ID, digest, loads, match, require, timestamp, validate

UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)
SLICE = re.compile(r"(\d{8}T\d{6}Z)_(\d{8}T\d{6}Z)_p([1-9]\d*)\.json")
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_]{0,47}")


def instant(text):
    return timestamp(text).astimezone(UTC)


def span(a, b):
    return [a.isoformat(), b.isoformat()]


def history(directory, profile, read):
    docs = []
    for path in sorted(directory.iterdir()):
        require(path.suffix == ".json", "unexpected export")
        doc = validate(loads(read(path)), profile=profile)
        require(path.stem == doc["audit"]["run_id"], "run identity")
        docs.append(doc)
    return max(docs, key=lambda d: (instant(d["cutoff_bj"]), d["audit"]["sequence"]), default=None)


def guard(old, new):
    if not old:
        return
    require(instant(old["cutoff_bj"]) <= instant(new["cutoff_bj"]), "cutoff regression")
    if old["report_date"] != new["report_date"]:
        return
    def gaps(doc):
        return {(t["tag"], reason) for t in doc["coverage_detail"]["tasks"] for reason in t["reasons"]}
    require(set(new["coverage"]["incomplete_groups"]) <= set(old["coverage"]["incomplete_groups"])
            and gaps(new) <= gaps(old) and (old["run_status"] == "partial" or new["run_status"] != "partial"),
            "same-day coverage regression")
    incoming = {r["id"]: r for r in new["tweets"] + new["evidence_tweets"]}
    require(old["audit"]["contract_sha256"] == new["audit"]["contract_sha256"], "policy changed on rerun")
    for zone in ("tweets", "evidence_tweets"):
        for r in old[zone]:
            newer = incoming.get(r["id"])
            require(newer and set(r["sources"]) <= set(newer["sources"])
                    and all(r[k] == newer[k] for k in ("author_id", "username", "created_at_utc"))
                    and len(newer["text"]) >= len(r["text"]), "same-day evidence regression")


def choices(work, c, previous):
    path = work / "tasks.json"
    d = loads(path.read_bytes()) if path.exists() else {}
    return validate_choices(d, c, previous)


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
        for key, chain in sorted(chains.items()):
            if tag != "by_ids":
                a, b = key
                require(bounds[0] <= a < b <= bounds[1], "slice outside target")
                if cursor != a:
                    errors.add("slice_gap" if cursor < a else "overlap")
                    if cursor < a:
                        missing.append(span(cursor, a))
                cursor = max(cursor, b)
                if tag == "gap" and b-a > DAY:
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
        task = dict(tag=tag, kind=kind, target=span(*bounds) if tag != "by_ids" else None,
                    query=query, order=order, count=len(ids), pages=len(pages), tail=tail,
                    effective_unknown=unknown, uncovered=missing, reasons=sorted(errors),
                    met=not errors, valid_content=ok, ids=sorted(ids))
        return task, buckets

    def reconcile(self, tag, chains, bounds, source):
        t, buckets = self.task("counts_"+tag, chains, bounds, self.c["list_query"], None)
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
            state = "invalid" if t["reasons"] or set(buckets)-set(spans) else "missing"
        elif any(r["observed"] != r["expected"] for r in t["buckets"]):
            state = "mismatch"
        t.update(reconciliation=state, met=state == "matched", count=len(buckets))
        if not t["met"]:
            t["reasons"] = sorted(set(t["reasons"]) | {"hourly_" + state})
        return t

def carry(previous, tasks, end, unknown_history):
    """Only proven list ranges can retire earlier list holes. Keep expired ones explicit."""
    history = [dict(row) for row in previous["coverage_detail"]["unscanned_history"]] if previous else []
    if unknown_history:
        history.append(dict(source="history", reason="unknown", interval=None))
    if previous:
        for t in previous["coverage_detail"]["tasks"]:
            if not t["met"] and t["target"]:
                for window in t["uncovered"] or [t["target"]]:
                    history.append(dict(source=t["tag"], reason=",".join(t["reasons"]), interval=window))
    for t in tasks:
        if not t["met"] or t["effective_unknown"] or not t["target"] or t["tag"] not in ("list", "gap", "counts_list", "counts_gap"):
            continue
        begin, stop = map(instant, t["target"])
        pending = []
        for row in history:
            if not row["interval"] or row["source"] not in (("list", "gap") if t["tag"] in ("list", "gap")
                                                          else ("counts_list", "counts_gap")):
                pending.append(row)
                continue
            a, b = map(instant, row["interval"])
            for left, right in ((a, min(b, begin)), (max(stop, a), b)):
                if left < right:
                    pending.append(dict(row, interval=span(left, right)))
        history = pending
    for t in tasks:
        if t["met"] and not t["effective_unknown"] and t["target"]:
            history = [row for row in history if not (row["source"] == t["tag"] and row["interval"] == t["target"])]
    for row in history:
        if row["interval"] and instant(row["interval"][1]) <= end-7*DAY:
            row["expired"] = True
    return list({digest(r): r for r in history}.values())


def require_registered(c, tag, frozen):
    if tag in {g["id"] for g in c["groups"] if g["when"] == "list_gap"}:
        require(tag in frozen.get("selected", []), "preview conditional selection first")
    if tag.startswith("hot_"):
        require(tag in frozen.get("hotspots", {}), "preview hotspot selection first")
    if tag.endswith("_extra"):
        require(tag[:-6] in frozen.get("extra", []), "preview additional screen first")
    if tag == "by_ids":
        require(bool(frozen.get("by_ids")), "preview ID selection first")


def evaluate(args, work, manifest, lib, last, previous):
    c = manifest["collection_contract"]
    start, end = instant(args.start), instant(args.end)
    require(end-start == DAY and not end.microsecond, "invalid window")
    p = args.prev_cutoff
    if last:
        valid = last["coverage_detail"]["effective_cutoff"]
        require((valid is None and p == "unknown") or (valid and instant(p) == instant(valid)),
                "previous effective cutoff changed")
    prev = None if p in ("first", "unknown") else instant(p)
    require(not prev or prev <= end, "cutoff regression")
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

    gap_start = max(prev, end-7*DAY) if prev else start
    windows = {"list": (start, end)}
    if gap_start < start:
        windows["gap"] = (gap_start, start)
    for tag, bounds in windows.items():
        t = collect(tag, bounds, c["list_query"], "recency")
        if c["hourly"]:
            counted = ev.reconcile(tag, files.pop("counts_"+tag, {}), bounds, t)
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
                collect(tag+"_extra", (start, end), g["query"], g["extra_order"], "sample")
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
    history_rows = carry(last, tasks, end, p == "unknown")
    if prev and prev < gap_start:
        history_rows.append(dict(source="gap", reason="expired", interval=span(prev, gap_start), expired=True))
    incomplete = [t["tag"] for t in tasks if not t["met"] or t["tail"] or t["effective_unknown"]]
    if history_rows:
        incomplete.append("history")
    if not ready:
        incomplete.append("selection")
    plan = "met" if ready and not history_rows and all(t["met"] for t in tasks) else "partial"
    tweets, evidence = [], []
    for row in ev.rows.values():
        in_window = start <= instant(row["created_at_utc"]) < end
        (tweets if in_window else evidence).append(row)
    if last and last["report_date"] == end.astimezone(BJ).date().isoformat():
        # On a rolling same-day window, bind freshly re-read IDs to their prior list/site origins.
        # Never copy missing posts or count these historical sources as current observations.
        prior = {r["id"]: r for r in last["tweets"] + last["evidence_tweets"]}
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
        for page in last["audit"]["pages"]:
            key = (page["task"], page["sha256"])
            if key in retained:
                ev.pages.append(dict(page, prior_run=page.get("prior_run", last["audit"]["run_id"])))
                retained.remove(key)
    status = "partial" if incomplete else "complete" if tweets else "empty"
    fixed = dict(manifest=digest(manifest), start=args.start, end=args.end, prev=p, run=args.run_id,
                 last=digest(last), main={r["path"]: r["sha256"] for r in ev.pages if r["task"] == "list" and "prior_run" not in r})
    detail = dict(version=2, plan_status=plan, tasks=tasks, unscanned_history=history_rows,
                  effective_cutoff=(end if tasks[0]["valid_content"] else prev).astimezone(BJ).isoformat()
                  if tasks[0]["valid_content"] or prev else None,
                  list_met=list_ok, events=events, selected_subgroups=len(selected),
                  logical_groups=len(required)+bool(selected), skipped=sorted(conditional-selected),
                  main_count=len(tweets), evidence_count=len(evidence))
    body = dict(bundle_version=2, profile=args.profile, collector="grok-box", run_status=status,
                report_date=end.astimezone(BJ).date().isoformat(), cutoff_bj=end.astimezone(BJ).isoformat(),
                window_start_bj=start.astimezone(BJ).isoformat(),
                prev_cutoff_bj=prev.astimezone(BJ).isoformat() if prev else None,
                coverage=dict(status=status, incomplete_groups=incomplete),
                groups=[dict(tag=t["tag"], count=t["count"]) for t in tasks], coverage_detail=detail,
                audit=dict(run_id=args.run_id, pages=ev.pages, choices=choices_doc, previous=p,
                           sequence=last["audit"]["sequence"]+1 if last else 1,
                           contract_sha256=manifest["contract_sha256"], baseline=digest(fixed)),
                merged_unique_tweets=len(tweets), tweets=tweets, evidence_tweets=evidence)
    return body, fixed, choices_doc


def reader(body, args, lib):
    detail = body["coverage_detail"]
    lines = [f"# {body['report_date']} 预览 {body['run_status']} / 计划 {detail['plan_status']}",
             f"主窗 {detail['main_count']}，窗外 {detail['evidence_count']}，逻辑组 {detail['logical_groups']}，"
             f"条件子组 {detail['selected_subgroups']}，热点事件 {detail['events']}",
             "未结区间 " + json.dumps(detail["unscanned_history"], ensure_ascii=False)]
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

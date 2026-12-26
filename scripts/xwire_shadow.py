"""Isolated Fx timeline evaluation. No xurl requests, ledger, cache writes or publication."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import sys
import time

import xurl_daily as daily
import xurl_fx
import xwire_config
from xwire_bundle import BJ, HANDLE, ID, RUN_ID, digest, loads, match, require, timestamp


def freeze(profile, path, key_accounts, busy, probe):
    raw = path.read_bytes()
    doc = loads(raw)
    require(doc.get("profile") == profile["name"] and doc.get("list_id") == profile["list_id"]
            and doc.get("roster_completeness") == "complete_snapshot" and doc.get("pagination_exhausted") is True
            and isinstance(doc.get("source"), str) and doc["source"].strip(), "unverified roster source or pagination")
    exported = timestamp(doc["exported_at"])
    require(exported <= dt.datetime.now(dt.timezone.utc), "future export")
    users = {}
    for row in doc["members"]:
        aid, handle = row["id"], row["handle"]
        require(match(ID, aid) and aid not in users and match(HANDLE, handle) and handle.lower() != "i",
                "invalid or duplicate member")
        users[aid] = handle.lower()
    require(users and len(users) == len(set(users.values())) == doc["count"] and type(doc["count"]) is int,
            "inconsistent roster count")
    if "handles" in doc:
        require(sorted(h.lower() for h in doc["handles"]) == sorted(users.values()), "handle list mismatch")
    critical = [h.strip().lstrip("@").lower() for h in key_accounts if isinstance(h, str) and h.strip()]
    require(critical and len(critical) == len(key_accounts) and set(critical) <= set(users.values())
            and type(busy) is int and busy > 0, "unknown key account or busy day")
    require(set(profile["list_filter"].split()) == {"-is:reply", "-is:retweet"}, "unsupported filters")
    require(probe.get("profile") == profile["name"] and all(probe.get(k) is True for k in
            ("endpoint", "identity", "replies", "retweets", "long_text", "pinned", "pagination"))
            and isinstance(probe.get("evidence"), str) and probe["evidence"].strip(), "probe not accepted")
    return dict(version=1, profile=profile["name"], roster_sha256=hashlib.sha256(raw).hexdigest(),
                exported_at=exported.isoformat(), source=doc["source"], users=users, probe_review=probe,
                critical=sorted(set(critical)), high_volume=busy, post_rate=daily.RATE_POST_READ,
                list_query=f"list:{profile['list_id']} {profile['list_filter']}", batch=10, pages=2, size=100,
                cap=min(50, max(10, len(users)//4)), deadline=90, frozen_at=dt.datetime.now(dt.timezone.utc).isoformat())


def official(root, policy):
    """Reuse one existing full official list only, never execute a fallback."""
    m = loads((root/"manifest.json").read_bytes())
    daily._published_tweets(root, m)
    plan = m.get("collection_plan", {})
    require(m.get("profile") == policy["profile"] and m.get("list_backend") == "xurl"
            and plan.get("roster_sha256") == policy["roster_sha256"]
            and plan["target_start"] == plan["effective_start"], "baseline unknown: roster/backend/window")
    tasks = [t for t in plan["tasks"] if t["kind"] == "list"]
    require(len(tasks) == 1 and tasks[0]["query"] == policy["list_query"], "baseline unknown: list identity")
    g = next(g for g in m["fetch_groups"] if g["tag"] == tasks[0]["tag"])
    a, b = timestamp(g["start_time"]), timestamp(g["end_time"])
    require(g["status"] in ("complete", "empty") and g["stop_reason"] == "exhausted"
            and not g.get("has_more_token") and not g.get("out_of_window_dropped") and g["pages"] > 0
            and g["query"] == policy["list_query"] and b-a == dt.timedelta(days=1)
            and b == timestamp(m["cutoff_bj"]) and timestamp(policy["frozen_at"]) <= b
            and b <= dt.datetime.now(dt.timezone.utc), "baseline unknown: incomplete official list or timing")
    rows, malformed, _ = daily.load_and_validate_group_pages(root/"pages", g)
    require(not malformed and not g.get("partial_errors_count"), "baseline unknown: invalid rows")
    ids = {}
    for row in rows:
        aid = row["author_id"]
        require(match(ID, aid) and ids.setdefault(row["id"], aid) == aid, "unknown official identity")
    return dict(ids=ids, start=a.isoformat(), end=b.isoformat(), report_date=b.astimezone(BJ).date().isoformat(),
                baseline=m["fetch_baseline_id"], group_sha256=digest(g))


def compare(policy, base, sample, elapsed):
    users, truth = policy["users"], base["ids"]
    identities, bad = {}, []
    for row in sample["tweets"]:
        tid, aid = row["id"], row.get("author_id")
        if (not match(ID, tid) or aid not in users or users[aid] != row.get("username", "").lower()
                or truth.get(tid, aid) != aid or identities.setdefault(tid, aid) != aid):
            bad.append(tid)
    outside = sorted(k for k, aid in truth.items() if aid not in users)
    missing = sorted(truth.keys() - identities.keys())
    extra = sorted(identities.keys() - truth.keys())
    succeeded = {h.lower() for h in sample["succeeded_handles"]}
    fallback = {h.lower() for h in sample["failed_handles"]} | {h.lower() for h in sample["truncated_handles"]}
    bound = (math.ceil(len(fallback)/policy["batch"]) * policy["pages"] * policy["size"] * policy["post_rate"])
    by_user = {}
    unknown_identity = []
    for aid, handle in users.items():
        evidence = sample.get("handle_evidence", {}).get(handle, {})
        claimed = evidence.get("asserted_authors", [])
        if handle in succeeded and (not claimed or any(tuple(pair) != (aid, handle) for pair in claimed)):
            unknown_identity.append(handle)
        official_ids = {i for i, uid in truth.items() if uid == aid}
        free = {i for i, uid in identities.items() if uid == aid}
        by_user[handle] = dict(official=len(official_ids), free=len(free), missed=sorted(official_ids-free),
                               extra=sorted(free-official_ids), succeeded=handle in succeeded, evidence=evidence)
    faults = []
    if (sample["contract_error_handles"] or bad or outside or unknown_identity or len(fallback) > policy["cap"]
            or any(h not in succeeded | fallback for h in users.values())):
        faults.append("contract_identity_or_cap")
    if sample["rate_limited"] or elapsed > policy["deadline"] or any(
            v in ("deadline", "timeout", "rate_limited") for v in sample["errors"].values()):
        faults.append("timeout_or_breaker")
    if any(by_user[h]["missed"] for h in policy["critical"]):
        faults.append("critical_miss")
    n = len(truth)
    return dict(date=base["report_date"], policy=digest(policy), baseline=base["baseline"],
                group_sha256=base["group_sha256"], window=[base["start"], base["end"]],
                official=n, intersection=n-len(missing), recall=(n-len(missing))/n if n else None,
                missed=missing, extra=extra, official_outside_roster=outside, mismatched_ids=bad, unknown_identity=unknown_identity,
                explanations="unknown unless independently established", by_handle=by_user,
                elapsed=elapsed, faults=faults, rate_limited=sample["rate_limited"], errors=sample["errors"],
                truncated=sample["truncated_handles"], contract_errors=sample["contract_error_handles"],
                fallback_count=len(fallback), fallback_gross_upper=round(bound, 6),
                official_gross_estimate=round(n*policy["post_rate"], 6))


def screen(policy, days):
    require(all(d["policy"] == digest(policy) for d in days), "mixed experiment")
    require(len(days) == len({d["date"] for d in days}), "duplicate day")
    paired = [d for d in days if d.get("official") is not None]
    n = sum(d["official"] for d in paired)
    recall = sum(d["intersection"] for d in paired)/n if n else None
    gross = sum(d["official_gross_estimate"] for d in paired)
    reduction = 1-sum(d["fallback_gross_upper"] for d in paired)/gross if gross else None
    failed = [d["date"] for d in days if d["faults"] or (d.get("recall") is not None and d["recall"] < .98)]
    eligible = (not failed and len(paired) >= 7 and n >= 500 and max(d["official"] for d in paired)
                >= policy["high_volume"] and recall >= .99 and reduction >= .30)
    return dict(profile=policy["profile"], days=len(paired), official=n, recall=recall, failed=failed,
                unknown=[d["date"] for d in days if d not in paired], estimated_reduction=reduction,
                candidate_for_controlled_trial=eligible, actual_savings=None, switch_authorized=False)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", required=True)
    parser.add_argument("--experiment", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    init = commands.add_parser("init")
    init.add_argument("--probe-review", required=True, type=Path)
    init.add_argument("--critical", nargs="+", required=True)
    init.add_argument("--high-volume", type=int, required=True)
    pair = commands.add_parser("pair")
    pair.add_argument("--date", required=True)
    pair.add_argument("--baseline", type=Path, required=True)
    commands.add_parser("summary")
    args = parser.parse_args()
    profile = xwire_config.to_xurl_profile_dict(xwire_config.load_profile(args.profile))
    require(match(RUN_ID, args.experiment), "experiment name")
    shadow_root = profile["data_root"] / "fx-shadow"
    prof_root = shadow_root / args.profile
    root = prof_root / args.experiment
    require(not any(p.is_symlink() for p in (shadow_root, prof_root, root))
            and root.resolve().is_relative_to(profile["data_root"].resolve()),
            "unsafe experiment directory")
    path = root / "policy.json"
    if args.action == "init":
        policy = freeze(profile, profile["roster_file"], args.critical, args.high_volume,
                        loads(args.probe_review.read_bytes()))
        root.mkdir(parents=True, exist_ok=False)
        daily.atomic_write_text(path, json.dumps(policy, indent=2))
        path.chmod(0o400)
        print(digest(policy))
        return
    policy = loads(path.read_bytes())
    require(policy["profile"] == args.profile and not path.is_symlink(), "profile mismatch")
    if args.action == "summary":
        print(json.dumps(screen(policy, [loads(f.read_bytes()) for f in sorted(root.glob("day-*.json"))])))
        return
    require(os.environ.get("XURL_NO_FX") != "1", "Fx disabled")
    require(dt.date.fromisoformat(args.date).isoformat() == args.date, "invalid day")
    out = root / ("day-" + args.date + ".json")
    result = dict(date=args.date, policy=digest(policy), faults=["interrupted"])
    with out.open("x") as f:
        json.dump(result, f)
    try:
        require(hashlib.sha256(profile["roster_file"].read_bytes()).hexdigest() == policy["roster_sha256"],
                "roster changed")
        base = official(args.baseline, policy)
        require(base["report_date"] == args.date, "wrong official date")
        env, noproxy = daily._fx_env_resolver()()
        start = time.monotonic()
        sample = xurl_fx.fetch_handle_timelines(list(policy["users"].values()), start_dt=timestamp(base["start"]),
                                               end_dt=timestamp(base["end"]), env=env, noproxy=noproxy,
                                               total_timeout=policy["deadline"])
        result = compare(policy, base, sample, time.monotonic()-start)
        result["observed_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    except (OSError, ValueError, KeyError, TypeError, StopIteration, SystemExit, daily.ProxyConfigError) as exc:
        result["faults"] = ["unknown_baseline_or_run:" + type(exc).__name__]
        if isinstance(exc, ValueError):
            result["reason"] = str(exc)[:180]
    daily.atomic_write_text(out, json.dumps(result, indent=2))
    print(json.dumps(result))
    return int(bool(result["faults"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, OSError, TypeError) as exc:
        sys.exit(f"shadow blocked: {exc}")

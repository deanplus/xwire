#!/usr/bin/env python3
"""Grok Box X page post-processor: deduplicate, window-filter, reconcile, fold, and export bundle.

CLI contract:
  Multiple page paths for --list / --site / --byids can be passed under a single flag
  (e.g. --site g2=a.json g3=b.json). Repeating the flag is also safely merged.
"""

from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

TZ_BJ = dt.timezone(dt.timedelta(hours=8))


def parse_iso_utc(raw: str) -> dt.datetime:
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s.replace(" ", "T"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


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


def _extract_users(payload: Any) -> dict[str, dict[str, str]]:
    users: dict[str, dict[str, str]] = {}
    if not isinstance(payload, dict):
        return users
    includes = payload.get("includes")
    if isinstance(includes, dict) and isinstance(includes.get("users"), list):
        for u in includes["users"]:
            if isinstance(u, dict) and u.get("id"):
                users[str(u["id"])] = {
                    "username": str(u.get("username") or "").lstrip("@"),
                    "name": str(u.get("name") or ""),
                }
    return users


def _extract_tweets(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        for key in ("data", "tweets"):
            val = payload.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
    return []


def _is_reply_or_pure_rt(tw: dict[str, Any]) -> bool:
    refs = tw.get("referenced_tweets") or []
    if isinstance(refs, list):
        for r in refs:
            if isinstance(r, dict) and r.get("type") in ("replied_to", "retweeted"):
                return True
    text = str(tw.get("text") or "")
    if text.startswith("RT @"):
        return True
    return False


def _normalize_tweet(tw: dict[str, Any], users: dict[str, dict[str, str]], tag: str) -> dict[str, Any] | None:
    tid = str(tw.get("id") or "").strip()
    if not tid or not tid.isdigit():
        return None
    created_raw = str(tw.get("created_at") or tw.get("created_at_utc") or "").strip()
    if not created_raw:
        return None
    try:
        created_dt = parse_iso_utc(created_raw)
    except ValueError:
        return None
    created_utc = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    created_bj = created_dt.astimezone(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S")

    aid = str(tw.get("author_id") or "")
    uinfo = users.get(aid, {})
    username = str(tw.get("username") or uinfo.get("username") or "").lstrip("@")
    name = str(tw.get("name") or uinfo.get("name") or "")

    note = tw.get("note_tweet")
    text = str(note["text"]) if isinstance(note, dict) and note.get("text") else str(tw.get("text") or "")

    urls: list[str] = []
    for container in (tw, note if isinstance(note, dict) else {}):
        ent = container.get("entities")
        if isinstance(ent, dict) and isinstance(ent.get("urls"), list):
            for u in ent["urls"]:
                if isinstance(u, dict) and isinstance(u.get("expanded_url"), str):
                    urls.append(u["expanded_url"])
    if isinstance(tw.get("urls"), list):
        urls.extend(str(u) for u in tw["urls"] if isinstance(u, str))
    urls = list(dict.fromkeys(urls))

    pm = tw.get("public_metrics") if isinstance(tw.get("public_metrics"), dict) else {}
    refs = tw.get("referenced_tweets") if isinstance(tw.get("referenced_tweets"), list) else []
    conv_id = str(tw.get("conversation_id") or "")
    url = f"https://x.com/{username}/status/{tid}" if username else f"https://x.com/i/web/status/{tid}"

    return {
        "id": tid,
        "author_id": aid,
        "username": username,
        "name": name,
        "created_at_utc": created_utc,
        "created_at_bj": created_bj,
        "text": text,
        "public_metrics": pm,
        "conversation_id": conv_id,
        "referenced_tweets": refs,
        "urls": urls,
        "url": url,
        "sources": [tag],
    }


def _flatten(nested: list[list[str]] | None) -> list[str]:
    out: list[str] = []
    for group in nested or []:
        out.extend(group)
    return out


def _should_fold_heavy(tw: dict[str, Any], heavy_set: set[str]) -> bool:
    uname = str(tw.get("username") or "").lower()
    if not uname or uname not in heavy_set:
        return False
    pm = tw.get("public_metrics") or {}
    return (
        int(pm.get("like_count") or 0) < 20
        and int(pm.get("retweet_count") or 0) < 5
        and int(pm.get("bookmark_count") or 0) < 10
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Post-process Grok Box X pages into digest, summary, and bundle.")
    parser.add_argument("--start", required=True, help="Window start (ISO UTC or +08:00)")
    parser.add_argument("--end", required=True, help="Window end (ISO UTC or +08:00)")
    parser.add_argument("--list", dest="list_pages", action="append", nargs="+", default=[], help="List page JSON files")
    parser.add_argument("--list-tag", default="list", help="Group tag for --list pages (e.g. ai_list, bot; default: list)")
    parser.add_argument("--site", dest="site_pages", action="append", nargs="+", default=[], help="Site search tag=path pairs")
    parser.add_argument("--byids", dest="byids_pages", action="append", nargs="+", default=[], help="By-IDs lookup JSON files")
    parser.add_argument("--counts", dest="counts_pages", action="append", nargs="+", default=[], help="Optional hourly counts JSON file(s)")
    parser.add_argument("--out", required=True, help="Output directory for digest.md, tweets.json, summary.json")
    parser.add_argument("--export-bundle", help="Optional normalized bundle JSON output path")
    parser.add_argument("--profile", default="unknown", help="Profile name for bundle metadata")
    parser.add_argument("--heavy-authors", default="", help="Comma-separated handles to fold when low-engagement")
    parser.add_argument("--prev-cutoff", default=None, help="Optional previous run cutoff (ISO UTC or +08:00)")
    parser.add_argument(
        "--run-status",
        choices=("auto", "complete", "partial", "empty", "failed"),
        default="auto",
        help="Bundle run_status override (default: auto)",
    )
    parser.add_argument(
        "--incomplete-group",
        dest="incomplete_groups",
        action="append",
        nargs="+",
        default=[],
        help="Group tag(s) whose pagination/collection was incomplete",
    )
    parser.add_argument("--unrecoverable-gap", default=None, help="Optional description of an unrecoverable gap")
    parser.add_argument(
        "--include-out-of-window-byids",
        action="store_true",
        help="Include brand-new tweets from --byids even when created_at is outside [start, end)",
    )
    args = parser.parse_args(argv)

    start_dt = parse_iso_utc(args.start)
    end_dt = parse_iso_utc(args.end)
    if start_dt >= end_dt:
        sys.exit("Error: --start must be earlier than --end")

    list_tag = (args.list_tag or "list").strip() or "list"
    heavy_set = {h.strip().lstrip("@").lower() for h in args.heavy_authors.split(",") if h.strip()}

    sources: list[tuple[str, Path, bool]] = []
    for p in _flatten(args.list_pages):
        sources.append((list_tag, Path(p), True))
    for spec in _flatten(args.site_pages):
        if "=" not in spec:
            sys.exit(f"Invalid --site spec (expected tag=path): {spec!r}")
        tag, path_str = spec.split("=", 1)
        sources.append((tag.strip(), Path(path_str.strip()), True))
    for p in _flatten(args.byids_pages):
        sources.append(("by_ids", Path(p), False))

    by_id: dict[str, dict[str, Any]] = {}
    group_stats: dict[str, dict[str, Any]] = {}
    list_hourly: Counter[str] = Counter()

    for tag, path, enforce_filter in sources:
        st = group_stats.setdefault(
            tag,
            {
                "tag": tag,
                "pages": 0,
                "pages_with_next_token": 0,
                "has_more": False,
                "raw_count": 0,
                "out_of_window_dropped": 0,
                "reply_rt_dropped": 0,
            },
        )
        if not path.exists():
            sys.exit(f"Input page not found: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        st["pages"] += 1
        if isinstance(payload, dict) and isinstance(payload.get("meta"), dict) and payload["meta"].get("next_token"):
            st["pages_with_next_token"] += 1
        users = _extract_users(payload)
        for raw_tw in _extract_tweets(payload):
            if enforce_filter and _is_reply_or_pure_rt(raw_tw):
                st["reply_rt_dropped"] += 1
                continue
            norm = _normalize_tweet(raw_tw, users, tag)
            if norm is None:
                continue
            ts = parse_iso_utc(norm["created_at_utc"])
            in_win = start_dt <= ts < end_dt
            tid = norm["id"]
            if tag == "by_ids":
                if tid not in by_id and not in_win and not args.include_out_of_window_byids:
                    st["out_of_window_dropped"] += 1
                    continue
                st["raw_count"] += 1
            else:
                if enforce_filter and not in_win:
                    st["out_of_window_dropped"] += 1
                    continue
                st["raw_count"] += 1
                if tag == list_tag:
                    list_hourly[ts.strftime("%Y-%m-%dT%H:00:00Z")] += 1

            if tid not in by_id:
                by_id[tid] = norm
            else:
                cur = by_id[tid]
                if tag not in cur["sources"]:
                    cur["sources"].append(tag)
                if len(norm["text"]) > len(cur["text"]):
                    cur["text"] = norm["text"]
                if not cur["username"] and norm["username"]:
                    cur["username"] = norm["username"]
                    cur["url"] = norm["url"]
                for u in norm["urls"]:
                    if u not in cur["urls"]:
                        cur["urls"].append(u)

    auto_incomplete_groups: list[str] = []
    for tag, st in group_stats.items():
        if tag != list_tag and tag != "by_ids" and st["pages"] > 0 and st["pages_with_next_token"] == st["pages"]:
            st["has_more"] = True
            auto_incomplete_groups.append(tag)

    merged = sorted(by_id.values(), key=lambda x: (x["created_at_utc"], x["id"]), reverse=True)

    counts_reconciliation: dict[str, Any] = {}
    counts_paths = [Path(p) for p in _flatten(args.counts_pages)]
    if counts_paths:
        bucket_by_span: dict[tuple[str, str], tuple[str, int]] = {}
        for counts_path in counts_paths:
            if not counts_path.exists():
                sys.exit(f"Counts file not found: {counts_path}")
            c_payload = json.loads(counts_path.read_text(encoding="utf-8"))
            for row in c_payload.get("data", []) if isinstance(c_payload, dict) else []:
                if isinstance(row, dict) and row.get("start"):
                    st_dt = parse_iso_utc(str(row["start"]))
                    st_iso = st_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
                    en_raw = row.get("end")
                    en_iso = parse_iso_utc(str(en_raw)).strftime("%Y-%m-%dT%H:%M:%SZ") if en_raw else ""
                    hr = st_dt.strftime("%Y-%m-%dT%H:00:00Z")
                    bucket_by_span[(st_iso, en_iso)] = (hr, int(row.get("tweet_count") or 0))
        expected_hourly: dict[str, int] = {}
        for hr, cnt in bucket_by_span.values():
            expected_hourly[hr] = expected_hourly.get(hr, 0) + cnt
        diffs = {}
        for hr in sorted(set(expected_hourly) | set(list_hourly)):
            exp = expected_hourly.get(hr, 0)
            got = list_hourly.get(hr, 0)
            if exp != got:
                diffs[hr] = {"expected": exp, "actual": got, "delta": got - exp}
        counts_reconciliation = {
            "files": len(counts_paths),
            "expected_total": sum(expected_hourly.values()),
            "actual_list_total": sum(list_hourly.values()),
            "hourly_diffs": diffs,
        }

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(out_dir / "tweets.json", json.dumps(merged, ensure_ascii=False, indent=2))

    summary_doc = {
        "profile": args.profile,
        "window_start_utc": start_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_end_utc": end_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "merged_unique_tweets": len(merged),
        "groups": group_stats,
        "counts_reconciliation": counts_reconciliation,
    }
    atomic_write_text(out_dir / "summary.json", json.dumps(summary_doc, ensure_ascii=False, indent=2))

    lines = [
        f"# X Digest ({args.profile})",
        f"- Window: {start_dt.astimezone(TZ_BJ).isoformat()} -> {end_dt.astimezone(TZ_BJ).isoformat()}",
        f"- Merged unique tweets (all groups incl. by_ids): {len(merged)}",
        f"- Groups: {', '.join(sorted(group_stats.keys()))}",
        "",
    ]
    for idx, tw in enumerate(merged, 1):
        who = f"@{tw['username']}" if tw["username"] else f"uid:{tw['author_id']}"
        body = tw["text"].replace("\n", " ").strip()
        pm = tw.get("public_metrics") or {}
        if _should_fold_heavy(tw, heavy_set):
            lines.append(
                f"{idx}. [FOLD] [{tw['created_at_bj']}] {who} ({tw['id']}) | {body[:120]} | {tw['url']}"
            )
        else:
            lines.append(
                f"{idx}. [{tw['created_at_bj']}] {who} ({tw['id']}) "
                f"[L:{pm.get('like_count', 0)} RT:{pm.get('retweet_count', 0)} "
                f"BM:{pm.get('bookmark_count', 0)}] [{','.join(tw['sources'])}]\n"
                f"   {body}\n   {tw['url']}"
            )
    atomic_write_text(out_dir / "digest.md", "\n".join(lines) + "\n")

    if args.export_bundle:
        prev_cutoff_bj = (
            parse_iso_utc(args.prev_cutoff).astimezone(TZ_BJ).isoformat(timespec="seconds")
            if args.prev_cutoff
            else None
        )
        incomplete_groups = list(
            dict.fromkeys(
                [g.strip() for g in _flatten(args.incomplete_groups) if g.strip()]
                + auto_incomplete_groups
            )
        )
        unrecoverable_gap = (
            args.unrecoverable_gap.strip()
            if isinstance(args.unrecoverable_gap, str) and args.unrecoverable_gap.strip()
            else None
        )
        has_partial_signal = bool(
            incomplete_groups or unrecoverable_gap or counts_reconciliation.get("hourly_diffs")
        )
        if args.run_status != "auto":
            run_status = args.run_status
        elif has_partial_signal:
            run_status = "partial"
        elif not merged:
            run_status = "empty"
        else:
            run_status = "complete"
        coverage_status = run_status

        bundle = {
            "profile": args.profile,
            "collector": "grok-box",
            "report_date": end_dt.astimezone(TZ_BJ).strftime("%Y-%m-%d"),
            "run_status": run_status,
            "cutoff_bj": end_dt.astimezone(TZ_BJ).isoformat(timespec="seconds"),
            "window_start_bj": start_dt.astimezone(TZ_BJ).isoformat(timespec="seconds"),
            "prev_cutoff_bj": prev_cutoff_bj,
            "coverage": {
                "status": coverage_status,
                "omitted_sources": ["list_replies_and_retweets(-is:reply -is:retweet)"],
                "incomplete_groups": incomplete_groups,
                "unrecoverable_gap": unrecoverable_gap,
                "unscanned_history": [],
            },
            "merged_unique_tweets": len(merged),
            "groups": list(group_stats.values()),
            "tweets": merged,
        }
        atomic_write_text(Path(args.export_bundle), json.dumps(bundle, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

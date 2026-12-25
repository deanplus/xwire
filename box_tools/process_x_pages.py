#!/usr/bin/env python3
"""Grok Box X page post-processor: deduplicate, window-filter, reconcile, fold, and export bundle.

CLI contract:
  Multiple page paths for --list / --site / --byids can be passed under a single flag
  (e.g. --site g2=a.json g3=b.json). Repeating the flag is also safely merged.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Any

TZ_BJ = dt.timezone(dt.timedelta(hours=8))
_PAGE_SUFFIX_EXPLICIT_RE = re.compile(r"^(.*?)[_-]?(?:p|page)(\d+)$", re.IGNORECASE)
_PAGE_SUFFIX_NUMERIC_RE = re.compile(r"^(.+?)[_-](\d+)$")


def parse_iso_utc(raw: str) -> dt.datetime:
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(s.replace(" ", "T"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _parse_tz_aware_utc(raw: Any) -> dt.datetime | None:
    """Strictly parse an ISO timestamp with explicit timezone into UTC (rejects naive strings)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(s.replace(" ", "T"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.timezone.utc)


def _canonical_utc_hour_spans(
    start_dt: dt.datetime, end_dt: dt.datetime
) -> list[tuple[dt.datetime, dt.datetime]]:
    """Build the unique canonical clipped UTC-hour partition of [start_dt, end_dt)."""
    spans: list[tuple[dt.datetime, dt.datetime]] = []
    h = start_dt.replace(minute=0, second=0, microsecond=0)
    while h < end_dt:
        s = max(start_dt, h)
        e = min(end_dt, h + dt.timedelta(hours=1))
        if s < e:
            spans.append((s, e))
        h = h + dt.timedelta(hours=1)
    return spans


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


def _parse_optional_token(raw: Any, field_name: str) -> tuple[str | None, str | None]:
    if raw is None:
        return None, None
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, f"blank_{field_name}"
        return s, None
    return None, f"invalid_{field_name}_type"


def _is_valid_raw_record(item: Any, *, require_created_at: bool = True) -> bool:
    if not isinstance(item, dict):
        return False
    tid = str(item.get("id") or "").strip()
    if not tid or not tid.isdigit():
        return False
    if require_created_at:
        created_raw = str(item.get("created_at") or item.get("created_at_utc") or "").strip()
        if not created_raw:
            return False
        try:
            parse_iso_utc(created_raw)
        except ValueError:
            return False
    return True


def _classify_page_payload(payload: Any, *, require_created_at: bool = True) -> tuple[bool, str | None]:
    """Validate whether a response payload satisfies known X response contracts with no errors.

    Returns (is_valid_complete_page, error_reason).
    Partial valid tweets inside a malformed/mixed payload are still ingested by callers,
    but the page itself cannot prove complete coverage (fails closed to partial).
    """
    if isinstance(payload, list):
        for item in payload:
            if not _is_valid_raw_record(item, require_created_at=require_created_at):
                return False, "malformed_list_record"
        return True, None
    if not isinstance(payload, dict):
        return False, "non_object_payload"
    if payload.get("errors") or payload.get("error"):
        return False, "payload_contains_errors"
    status = payload.get("status")
    if isinstance(status, int) and not isinstance(status, bool) and status >= 400:
        return False, f"http_status_{status}"

    meta = payload.get("meta")
    if "meta" in payload and not isinstance(meta, dict):
        return False, "invalid_meta_type"
    meta_dict = meta if isinstance(meta, dict) else {}

    if "next_token" in meta_dict:
        _, tok_err = _parse_optional_token(meta_dict.get("next_token"), "next_token")
        if tok_err:
            return False, tok_err
    ptok_val = None
    if "pagination_token" in payload:
        ptok_val, ptok_err = _parse_optional_token(payload.get("pagination_token"), "pagination_token")
        if ptok_err:
            return False, ptok_err
    mptok_val = None
    if "pagination_token" in meta_dict:
        mptok_val, mptok_err = _parse_optional_token(meta_dict.get("pagination_token"), "pagination_token")
        if mptok_err:
            return False, mptok_err
    if ptok_val and mptok_val and ptok_val != mptok_val:
        return False, "pagination_token_mismatch"

    raw_records_opt: list[Any] | None = None
    if "data" in payload:
        val = payload.get("data")
        if not isinstance(val, list):
            return False, "invalid_data_type"
        raw_records_opt = val
    elif "tweets" in payload:
        val = payload.get("tweets")
        if not isinstance(val, list):
            return False, "invalid_tweets_type"
        raw_records_opt = val
    elif (
        "result_count" in meta_dict
        and not isinstance(meta_dict.get("result_count"), bool)
        and meta_dict.get("result_count") == 0
    ):
        raw_records_opt = []

    if raw_records_opt is None:
        return False, "unknown_or_empty_payload_contract"

    if "result_count" in meta_dict:
        rc = meta_dict.get("result_count")
        if not isinstance(rc, int) or isinstance(rc, bool) or rc < 0:
            return False, "invalid_result_count"
        if rc != len(raw_records_opt):
            return False, f"result_count_mismatch:{rc}!={len(raw_records_opt)}"

    for item in raw_records_opt:
        if not _is_valid_raw_record(item, require_created_at=require_created_at):
            return False, "malformed_record_item"

    return True, None


def _valid_page_num(v: Any) -> int | None:
    return v if (isinstance(v, int) and not isinstance(v, bool) and v >= 1) else None


def _infer_chain_and_page(payload: Any, path: Path) -> tuple[str, int | None]:
    """Identify the pagination chain/slice and 1-based page index for a page file.

    Files without an explicit page number suffix use their own stem as a distinct chain
    (page 1) so unrelated unnumbered slices never collapse into a shared _default chain.
    If payload or meta explicitly declares `page_num`, validate it strictly before any
    filename fallback so invalid values (e.g. `true`, `null`, `0`) fail closed.
    """
    stem = path.stem
    m = _PAGE_SUFFIX_EXPLICIT_RE.match(stem)
    m2 = _PAGE_SUFFIX_NUMERIC_RE.match(stem) if not m else None
    if m:
        stem_chain = m.group(1).rstrip("_-") or "_default"
        stem_page: int | None = int(m.group(2))
    elif m2:
        stem_chain = m2.group(1).rstrip("_-") or "_default"
        stem_page = int(m2.group(2))
    else:
        stem_chain = stem
        stem_page = 1

    if isinstance(payload, dict):
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        explicit_chain = (
            payload.get("slice_id")
            or payload.get("chain_id")
            or meta.get("slice_id")
            or meta.get("chain_id")
        )
        chain_name = (
            explicit_chain.strip()
            if isinstance(explicit_chain, str) and explicit_chain.strip()
            else None
        )
        has_top_page = "page_num" in payload
        has_meta_page = "page_num" in meta
        if has_top_page or has_meta_page:
            top_valid = _valid_page_num(payload["page_num"]) if has_top_page else None
            meta_valid = _valid_page_num(meta["page_num"]) if has_meta_page else None
            if has_top_page and has_meta_page:
                resolved_page = top_valid if (top_valid is not None and top_valid == meta_valid) else None
            else:
                resolved_page = top_valid if has_top_page else meta_valid
            return (chain_name or stem_chain), resolved_page
        if chain_name is not None:
            return chain_name, None

    return stem_chain, stem_page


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


def _normalize_tweet(
    tw: dict[str, Any],
    users: dict[str, dict[str, str]],
    tag: str,
    *,
    allow_missing_created_at: bool = False,
) -> tuple[dict[str, Any], bool] | None:
    tid = str(tw.get("id") or "").strip()
    if not tid or not tid.isdigit():
        return None
    created_raw = str(tw.get("created_at") or tw.get("created_at_utc") or "").strip()
    created_utc = ""
    created_bj = ""
    if created_raw:
        try:
            created_dt = parse_iso_utc(created_raw)
        except ValueError:
            if not allow_missing_created_at:
                return None
        else:
            created_utc = created_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            created_bj = created_dt.astimezone(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S")
    elif not allow_missing_created_at:
        return None

    aid = str(tw.get("author_id") or "")
    uinfo = users.get(aid, {})
    author_obj = tw.get("author") if isinstance(tw.get("author"), dict) else {}
    username = str(tw.get("username") or author_obj.get("username") or uinfo.get("username") or "").lstrip("@")
    name = str(tw.get("name") or author_obj.get("name") or uinfo.get("name") or "")

    note = tw.get("note_tweet")
    has_note_tweet = isinstance(note, dict) and bool(note.get("text"))
    text = str(note["text"]) if has_note_tweet else str(tw.get("text") or "")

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

    pm = dict(tw["public_metrics"]) if isinstance(tw.get("public_metrics"), dict) else {}
    refs = list(tw["referenced_tweets"]) if isinstance(tw.get("referenced_tweets"), list) else []
    conv_id = str(tw.get("conversation_id") or "")
    url = f"https://x.com/{username}/status/{tid}" if username else f"https://x.com/i/web/status/{tid}"

    return (
        {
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
        },
        has_note_tweet,
    )


def _merge_tweet_into(
    cur: dict[str, Any],
    inc: dict[str, Any],
    tag: str,
    inc_has_note: bool,
    has_note_tweet_ids: set[str],
) -> None:
    """Enrich an existing tweet without clobbering already-verified timestamp or valid metadata."""
    tid = cur["id"]
    if tag not in cur["sources"]:
        cur["sources"].append(tag)

    # Prefer explicit full note_tweet.text over non-note_tweet preview even when shorter
    if inc_has_note:
        if tid not in has_note_tweet_ids or len(inc["text"]) > len(cur["text"]):
            cur["text"] = inc["text"]
            has_note_tweet_ids.add(tid)
    elif tid not in has_note_tweet_ids and len(inc["text"]) > len(cur["text"]):
        cur["text"] = inc["text"]

    if not cur.get("author_id") and inc.get("author_id"):
        cur["author_id"] = inc["author_id"]
    if not cur.get("username") and inc.get("username"):
        cur["username"] = inc["username"]
        cur["url"] = inc["url"]
    if not cur.get("name") and inc.get("name"):
        cur["name"] = inc["name"]
    if not cur.get("conversation_id") and inc.get("conversation_id"):
        cur["conversation_id"] = inc["conversation_id"]
    if isinstance(inc.get("public_metrics"), dict):
        cur_pm = cur.setdefault("public_metrics", {})
        for k, v in inc["public_metrics"].items():
            if v is not None and (k not in cur_pm or cur_pm[k] is None):
                cur_pm[k] = v
    if not cur.get("referenced_tweets") and inc.get("referenced_tweets"):
        cur["referenced_tweets"] = list(inc["referenced_tweets"])
    for u in inc.get("urls") or []:
        if u not in cur["urls"]:
            cur["urls"].append(u)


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
        help="Bundle run_status override (default: auto; explicit complete/empty cannot mask detected gaps)",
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
    has_note_tweet_ids: set[str] = set()
    group_stats: dict[str, dict[str, Any]] = {}
    group_chains: dict[str, dict[str, list[dict[str, Any]]]] = {}
    list_tweet_times: dict[str, dt.datetime] = {}

    for cli_idx, (tag, path, enforce_filter) in enumerate(sources):
        st = group_stats.setdefault(
            tag,
            {
                "tag": tag,
                "pages": 0,
                "pages_with_next_token": 0,
                "error_pages": 0,
                "has_more": False,
                "chains": {},
                "raw_count": 0,
                "out_of_window_dropped": 0,
                "reply_rt_dropped": 0,
            },
        )
        if not path.exists():
            sys.exit(f"Input page not found: {path}")
        payload = json.loads(path.read_text(encoding="utf-8"))
        st["pages"] += 1
        meta = payload.get("meta") if isinstance(payload, dict) and isinstance(payload.get("meta"), dict) else {}
        next_token_raw = meta.get("next_token")
        next_token, next_tok_err = _parse_optional_token(next_token_raw, "next_token")
        has_next_token = bool(next_token)
        if has_next_token:
            st["pages_with_next_token"] += 1
        req_token_raw = None
        if isinstance(payload, dict) and payload.get("pagination_token") is not None:
            req_token_raw = payload.get("pagination_token")
        elif meta.get("pagination_token") is not None:
            req_token_raw = meta.get("pagination_token")
        pagination_token, pag_tok_err = _parse_optional_token(req_token_raw, "pagination_token")
        is_valid_page, payload_err = _classify_page_payload(payload, require_created_at=(tag != "by_ids"))
        if is_valid_page and (next_tok_err or pag_tok_err):
            is_valid_page = False
            payload_err = next_tok_err or pag_tok_err
        is_err_page = not is_valid_page
        if is_err_page:
            st["error_pages"] += 1
        if tag != "by_ids":
            chain_id, page_num = _infer_chain_and_page(payload, path)
            group_chains.setdefault(tag, {}).setdefault(chain_id, []).append(
                {
                    "cli_index": cli_idx,
                    "page_num": page_num,
                    "has_next_token": has_next_token,
                    "next_token": next_token,
                    "pagination_token": pagination_token,
                    "is_error_page": is_err_page,
                    "payload_error": payload_err,
                }
            )
        users = _extract_users(payload)
        for raw_tw in _extract_tweets(payload):
            if enforce_filter and _is_reply_or_pure_rt(raw_tw):
                st["reply_rt_dropped"] += 1
                continue

            if tag == "by_ids":
                raw_tid = str(raw_tw.get("id") or "").strip()
                if raw_tid.isdigit() and raw_tid in by_id:
                    res = _normalize_tweet(raw_tw, users, tag, allow_missing_created_at=True)
                    if res is None:
                        continue
                    norm, inc_has_note = res
                    st["raw_count"] += 1
                    _merge_tweet_into(by_id[raw_tid], norm, tag, inc_has_note, has_note_tweet_ids)
                    continue
                res = _normalize_tweet(raw_tw, users, tag, allow_missing_created_at=False)
                if res is None:
                    continue
                norm, inc_has_note = res
                ts = parse_iso_utc(norm["created_at_utc"])
                in_win = start_dt <= ts < end_dt
                if not in_win and not args.include_out_of_window_byids:
                    st["out_of_window_dropped"] += 1
                    continue
                st["raw_count"] += 1
                by_id[norm["id"]] = norm
                if inc_has_note:
                    has_note_tweet_ids.add(norm["id"])
                continue

            res = _normalize_tweet(raw_tw, users, tag, allow_missing_created_at=False)
            if res is None:
                continue
            norm, inc_has_note = res
            ts = parse_iso_utc(norm["created_at_utc"])
            in_win = start_dt <= ts < end_dt
            if enforce_filter and not in_win:
                st["out_of_window_dropped"] += 1
                continue
            st["raw_count"] += 1
            tid = norm["id"]
            if tag == list_tag and tid not in list_tweet_times:
                list_tweet_times[tid] = ts

            if tid not in by_id:
                by_id[tid] = norm
                if inc_has_note:
                    has_note_tweet_ids.add(tid)
            else:
                _merge_tweet_into(by_id[tid], norm, tag, inc_has_note, has_note_tweet_ids)

    auto_incomplete_groups: list[str] = []
    for tag, st in group_stats.items():
        if tag == "by_ids":
            continue
        chains_map = group_chains.get(tag) or {}
        group_incomplete = False
        for chain_id, page_list in chains_map.items():
            all_numbered = all(p["page_num"] is not None for p in page_list)
            if all_numbered:
                ordered = sorted(page_list, key=lambda p: (int(p["page_num"]), p["cli_index"]))
            else:
                ordered = sorted(page_list, key=lambda p: p["cli_index"])
            err_cnt = sum(1 for p in ordered if p["is_error_page"])
            last_page = ordered[-1]
            chain_has_more = bool(last_page["has_next_token"])

            sequence_ok = False
            gap_reasons: list[str] = []
            if not ordered:
                gap_reasons.append("empty_chain")
            elif not all_numbered:
                gap_reasons.append("missing_page_num")
            else:
                page_nums = [int(p["page_num"]) for p in ordered]
                expected_nums = list(range(1, len(ordered) + 1))
                if page_nums != expected_nums:
                    gap_reasons.append(f"non_contiguous_pages:{page_nums}")
                else:
                    sequence_ok = True
                    if ordered[0].get("pagination_token"):
                        sequence_ok = False
                        gap_reasons.append("starting_page_has_pagination_token")
                    for prev_p, cur_p in zip(ordered, ordered[1:]):
                        if not prev_p["has_next_token"]:
                            sequence_ok = False
                            gap_reasons.append(f"broken_next_token_before_p{cur_p['page_num']}")
                        elif (
                            prev_p.get("next_token")
                            and cur_p.get("pagination_token")
                            and prev_p["next_token"] != cur_p["pagination_token"]
                        ):
                            sequence_ok = False
                            gap_reasons.append(f"cursor_mismatch_at_p{cur_p['page_num']}")

            if err_cnt > 0:
                gap_reasons.append(f"error_pages:{err_cnt}")
            if chain_has_more:
                gap_reasons.append("trailing_next_token")

            chain_complete = (
                len(ordered) > 0
                and sequence_ok
                and err_cnt == 0
                and not last_page["is_error_page"]
                and not chain_has_more
            )
            st["chains"][chain_id] = {
                "pages": len(ordered),
                "has_more": chain_has_more,
                "error_pages": err_cnt,
                "sequence_ok": sequence_ok,
                "complete": chain_complete,
                "gap_reasons": gap_reasons,
            }
            if chain_has_more:
                st["has_more"] = True
            if not chain_complete:
                group_incomplete = True
        if group_incomplete:
            auto_incomplete_groups.append(tag)

    if "by_ids" in group_stats and int(group_stats["by_ids"].get("error_pages") or 0) > 0:
        auto_incomplete_groups.append("by_ids")

    merged = sorted(by_id.values(), key=lambda x: (x["created_at_utc"], x["id"]), reverse=True)

    counts_reconciliation: dict[str, Any] = {}
    counts_paths = [Path(p) for p in _flatten(args.counts_pages)]
    if counts_paths:
        expected_spans = _canonical_utc_hour_spans(start_dt, end_dt)
        expected_spans_set = set(expected_spans)
        observed_counts: dict[tuple[dt.datetime, dt.datetime], int] = {}
        counts_errors: list[str] = []
        out_of_window_buckets = 0

        for counts_path in counts_paths:
            if not counts_path.exists():
                sys.exit(f"Counts file not found: {counts_path}")
            try:
                c_payload = json.loads(counts_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                counts_errors.append(f"counts_invalid_json:{counts_path.name}:{exc}")
                continue
            if not isinstance(c_payload, dict):
                counts_errors.append(f"counts_non_object_payload:{counts_path.name}")
                continue
            if c_payload.get("errors") or c_payload.get("error"):
                counts_errors.append(f"counts_payload_errors:{counts_path.name}")
            c_status = c_payload.get("status")
            if isinstance(c_status, int) and not isinstance(c_status, bool) and c_status >= 400:
                counts_errors.append(f"counts_http_status_{c_status}:{counts_path.name}")
            if "meta" in c_payload:
                c_meta = c_payload["meta"]
                if not isinstance(c_meta, dict):
                    counts_errors.append(f"counts_invalid_meta:{counts_path.name}")
                elif "next_token" in c_meta and c_meta.get("next_token") is not None:
                    nt_val, nt_err = _parse_optional_token(c_meta.get("next_token"), "next_token")
                    if nt_err:
                        counts_errors.append(f"counts_{nt_err}:{counts_path.name}")
                    elif nt_val:
                        counts_errors.append(f"counts_has_next_token:{counts_path.name}")
            c_data = c_payload.get("data")
            if not isinstance(c_data, list):
                counts_errors.append(f"counts_missing_data_list:{counts_path.name}")
                continue

            for idx_row, row in enumerate(c_data):
                if not isinstance(row, dict):
                    counts_errors.append(f"counts_non_dict_bucket:{counts_path.name}[{idx_row}]")
                    continue
                st_dt = _parse_tz_aware_utc(row.get("start"))
                en_dt = _parse_tz_aware_utc(row.get("end"))
                if st_dt is None or en_dt is None or st_dt >= en_dt:
                    counts_errors.append(f"counts_invalid_bucket_bounds:{counts_path.name}[{idx_row}]")
                    continue
                tc = row.get("tweet_count")
                if not isinstance(tc, int) or isinstance(tc, bool) or tc < 0:
                    counts_errors.append(f"counts_invalid_tweet_count:{counts_path.name}[{idx_row}]")
                    continue
                if en_dt <= start_dt or st_dt >= end_dt:
                    out_of_window_buckets += 1
                    continue
                if (st_dt < start_dt < en_dt) or (st_dt < end_dt < en_dt):
                    counts_errors.append(
                        f"counts_straddling_window_boundary:"
                        f"{st_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}..{en_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                    )
                    continue
                span = (st_dt, en_dt)
                if span not in expected_spans_set:
                    counts_errors.append(
                        f"counts_non_canonical_span:"
                        f"{st_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}..{en_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                    )
                    continue
                if span in observed_counts:
                    if observed_counts[span] != tc:
                        counts_errors.append(
                            f"counts_conflicting_span:"
                            f"{st_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}..{en_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                            f"({observed_counts[span]}!={tc})"
                        )
                else:
                    observed_counts[span] = tc

        missing_intervals = [
            f"{sp_s.strftime('%Y-%m-%dT%H:%M:%SZ')}..{sp_e.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            for (sp_s, sp_e) in expected_spans
            if (sp_s, sp_e) not in observed_counts
        ]
        if missing_intervals:
            counts_errors.append(f"counts_missing_interval:{len(missing_intervals)}")

        diffs: dict[str, dict[str, Any]] = {}
        for sp_s, sp_e in expected_spans:
            if (sp_s, sp_e) not in observed_counts:
                continue
            exp = observed_counts[(sp_s, sp_e)]
            got = sum(1 for ts in list_tweet_times.values() if sp_s <= ts < sp_e)
            if exp != got:
                key = sp_s.strftime("%Y-%m-%dT%H:%M:%SZ")
                diffs[key] = {
                    "start": sp_s.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "end": sp_e.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "expected": exp,
                    "actual": got,
                    "delta": got - exp,
                }
        counts_reconciliation = {
            "files": len(counts_paths),
            "expected_total": sum(observed_counts.values()),
            "actual_list_total": len(list_tweet_times),
            "out_of_window_buckets": out_of_window_buckets,
            "missing_intervals": missing_intervals,
            "errors": counts_errors,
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
            incomplete_groups
            or unrecoverable_gap
            or counts_reconciliation.get("hourly_diffs")
            or counts_reconciliation.get("errors")
        )
        if args.run_status in ("complete", "empty") and has_partial_signal:
            print(
                f"WARNING: --run-status {args.run_status} cannot mask detected coverage gaps; forcing run_status=partial",
                file=sys.stderr,
            )
            run_status = "partial"
        elif args.run_status != "auto":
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

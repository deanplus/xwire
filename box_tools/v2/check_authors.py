#!/usr/bin/env python3
"""Verify that @handle/status/<id> pairs in a brief match dumped structured X author metadata.

Asset discovery & fail-closed contract (100% aligned with check_links.py):
- Explicit CLI file args:
    .json  -> strict single JSON document
    .jsonl -> strict JSONL with >= 1 valid JSON line
    .txt   -> explicit structured JSON or JSONL (trailing logs/wrappers fail closed)
    other  -> unsupported non-structured asset -> parse_errors, fail-closed
- Directory walk (rglob, default):
    .json / .jsonl -> strict parse (failure -> parse_errors, fail-closed)
    .txt / .md / other -> skipped into ignored_non_structured_files
- Directory walk with --include-json-txt:
    .json / .jsonl / .txt -> strict parse (any non-JSON/wrapped/log .txt fails closed)
    .md / other -> skipped into ignored_non_structured_files
- Two-pass extraction isolates user tables from fetched tweets, rejects fabricated/unknown status IDs
  (unverified_pairs) and anonymous /i/(web/)?status/<id> links (anonymous_links).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

PAIR_RE = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/([0-9]{1,20})\b",
    re.IGNORECASE,
)
ANON_STATUS_RE = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/i/(?:web/)?status/([0-9]{1,20})\b",
    re.IGNORECASE,
)
ANY_STATUS_URL_RE = re.compile(
    r"https?://[^\s)\]>\"'`]+/status/([0-9]{1,20})\b",
    re.IGNORECASE,
)


def _reject_json_constant(val: str) -> None:
    raise ValueError(f"invalid non-finite JSON constant: {val}")


def _parse_strict_json_file(path: Path) -> tuple[list[object], str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"{path}: read/utf8 error: {exc}"
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.strip():
        return [], f"{path}: empty JSON file"
    try:
        return [json.loads(text, parse_constant=_reject_json_constant)], None
    except (json.JSONDecodeError, ValueError) as exc:
        return [], f"{path}: invalid JSON: {exc}"


def _parse_strict_jsonl_file(path: Path) -> tuple[list[object], str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"{path}: read/utf8 error: {exc}"
    if text.startswith("\ufeff"):
        text = text[1:]
    objs: list[object] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            objs.append(json.loads(stripped, parse_constant=_reject_json_constant))
        except (json.JSONDecodeError, ValueError) as exc:
            return [], f"{path}: invalid JSONL line {lineno}: {exc}"
    if not objs:
        return [], f"{path}: empty JSONL file"
    return objs, None


def _parse_strict_json_or_jsonl_file(path: Path) -> tuple[list[object], str | None]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [], f"{path}: read/utf8 error: {exc}"
    if text.startswith("\ufeff"):
        text = text[1:]
    if not text.strip():
        return [], f"{path}: empty structured .txt file"
    try:
        return [json.loads(text, parse_constant=_reject_json_constant)], None
    except (json.JSONDecodeError, ValueError):
        pass
    objs: list[object] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            objs.append(json.loads(stripped, parse_constant=_reject_json_constant))
        except (json.JSONDecodeError, ValueError) as exc:
            return [], f"{path}: non-JSON or malformed structured .txt: {exc}"
    if not objs:
        return [], f"{path}: empty structured .txt file"
    return objs, None


def _is_fetched_tweet_obj(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    tid = obj.get("id")
    if not isinstance(tid, str) or not tid.isdigit():
        return False
    if isinstance(obj.get("text"), str):
        return True
    if isinstance(obj.get("note_tweet"), dict):
        return True
    if isinstance(obj.get("raw_text"), dict):
        return True
    aid = obj.get("author_id")
    if isinstance(aid, str) and aid.isdigit():
        return True
    return False


def _is_pure_user_obj(obj: object) -> bool:
    if not isinstance(obj, dict) or _is_fetched_tweet_obj(obj):
        return False
    uid = obj.get("id")
    uname = obj.get("username")
    return (
        isinstance(uid, str)
        and uid.isdigit()
        and isinstance(uname, str)
        and bool(uname.strip().lstrip("@"))
    )


def _collect_users_pass1(payload: object, users: dict[str, str]) -> None:
    """Pass 1: collect user_id -> username ONLY from user tables/objects (never populates id_to_handles)."""
    def _record_user(u: object) -> None:
        if not _is_pure_user_obj(u):
            return
        assert isinstance(u, dict)
        clean = str(u["username"]).strip().lstrip("@").lower()
        if clean and clean != "i":
            uid = str(u["id"])
            # Keep conflicts sticky across pages, even if a later row repeats a handle.
            users[uid] = clean if users.get(uid, clean) == clean else "!conflict"

    if isinstance(payload, list):
        for item in payload:
            _record_user(item)
        return

    if not isinstance(payload, dict):
        return

    includes = payload.get("includes")
    if isinstance(includes, dict) and isinstance(includes.get("users"), list):
        for u in includes["users"]:
            _record_user(u)

    if isinstance(payload.get("users"), list):
        for u in payload["users"]:
            _record_user(u)

    data = payload.get("data")
    if isinstance(data, list):
        for item in data:
            _record_user(item)
    elif _is_pure_user_obj(data):
        _record_user(data)

    if _is_pure_user_obj(payload):
        _record_user(payload)


def _iter_fetched_tweets(payload: object) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []

    def _add_tweet(candidate: object) -> None:
        if not _is_fetched_tweet_obj(candidate):
            return
        assert isinstance(candidate, dict)
        found.append(candidate)
        fx_q = candidate.get("fx_quote")
        if _is_fetched_tweet_obj(fx_q):
            assert isinstance(fx_q, dict)
            found.append(fx_q)

    if isinstance(payload, list):
        for item in payload:
            _add_tweet(item)
        return found

    if not isinstance(payload, dict):
        return found

    data = payload.get("data")
    if isinstance(data, list):
        for item in data:
            _add_tweet(item)
    elif _is_fetched_tweet_obj(data):
        _add_tweet(data)

    tweets_val = payload.get("tweets")
    if isinstance(tweets_val, list):
        for item in tweets_val:
            _add_tweet(item)

    includes = payload.get("includes")
    if isinstance(includes, dict) and isinstance(includes.get("tweets"), list):
        for item in includes["tweets"]:
            _add_tweet(item)

    if _is_fetched_tweet_obj(payload.get("status")):
        _add_tweet(payload.get("status"))
    if _is_fetched_tweet_obj(payload.get("tweet")):
        _add_tweet(payload.get("tweet"))
    if _is_fetched_tweet_obj(payload):
        _add_tweet(payload)

    return found


def _collect_tweet_handles_pass2(
    payload: object,
    users: dict[str, str],
    id_to_handles: dict[str, set[str]],
) -> None:
    """Pass 2: map fetched tweet IDs to normalized author handles."""
    def _add_handle(tid: str, raw: object) -> None:
        if not isinstance(raw, str):
            return
        clean = raw.strip().lstrip("@").lower()
        if clean and clean != "i":
            id_to_handles.setdefault(tid, set()).add(clean)

    for tw in _iter_fetched_tweets(payload):
        tid = str(tw["id"])
        _add_handle(tid, tw.get("username"))
        author_obj = tw.get("author")
        if isinstance(author_obj, dict):
            if tw.get("author_id") and author_obj.get("id") and str(tw["author_id"]) != str(author_obj["id"]):
                _add_handle(tid, "!conflict")
            _add_handle(tid, author_obj.get("username"))
            _add_handle(tid, author_obj.get("screen_name"))
        fx_author = tw.get("fx_author")
        if isinstance(fx_author, dict):
            _add_handle(tid, fx_author.get("username"))
            _add_handle(tid, fx_author.get("screen_name"))
        aid = str(tw.get("author_id") or (author_obj.get("id") if isinstance(author_obj, dict) else "") or "")
        if aid and aid in users:
            _add_handle(tid, users[aid])


def _load_structured_assets(
    targets: list[Path],
    *,
    include_json_txt: bool = False,
) -> tuple[list[object], list[str], list[str], int]:
    parsed_objects: list[object] = []
    parse_errors: list[str] = []
    ignored_non_structured: list[str] = []
    structured_files_parsed = 0

    for target in targets:
        if target.is_file():
            suf = target.suffix.lower()
            if suf == ".json":
                objs, err = _parse_strict_json_file(target)
            elif suf == ".jsonl":
                objs, err = _parse_strict_jsonl_file(target)
            elif suf == ".txt":
                objs, err = _parse_strict_json_or_jsonl_file(target)
            else:
                parse_errors.append(
                    f"{target}: explicit non-structured asset file extension '{suf or '(none)'}' rejected"
                )
                continue
            if err is not None:
                parse_errors.append(err)
            else:
                structured_files_parsed += 1
                parsed_objects.extend(objs)
            continue

        for f in sorted(target.rglob("*")):
            if not f.is_file():
                continue
            suf = f.suffix.lower()
            if suf == ".json":
                objs, err = _parse_strict_json_file(f)
            elif suf == ".jsonl":
                objs, err = _parse_strict_jsonl_file(f)
            elif suf == ".txt" and include_json_txt:
                objs, err = _parse_strict_json_or_jsonl_file(f)
            else:
                ignored_non_structured.append(str(f))
                continue
            if err is not None:
                parse_errors.append(err)
            else:
                structured_files_parsed += 1
                parsed_objects.extend(objs)

    if structured_files_parsed == 0:
        parse_errors.append(
            "no valid structured asset files parsed (pass .json/.jsonl assets, explicit .txt files, "
            "or --include-json-txt for pure-JSON .txt directories)"
        )

    return parsed_objects, parse_errors, ignored_non_structured, structured_files_parsed


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Verify that @handle/status/<id> pairs in a brief match dumped structured X author metadata."
    )
    parser.add_argument(
        "--include-json-txt",
        action="store_true",
        help="Also strictly parse directory-walk .txt files as JSON/JSONL (fails closed on non-JSON/wrapped logs)",
    )
    parser.add_argument("brief", help="Path to brief Markdown file")
    parser.add_argument("assets", nargs="+", help="One or more structured asset files or directories")
    args = parser.parse_intermixed_args(argv)

    brief_path = Path(args.brief)
    if not brief_path.is_file():
        sys.exit(f"Brief file not found: {brief_path}")

    asset_paths: list[Path] = []
    for target in args.assets:
        p = Path(target)
        if not p.exists():
            sys.exit(f"Asset path not found: {p}")
        asset_paths.append(p)

    objs, parse_errors, ignored, structured_files_parsed = _load_structured_assets(
        asset_paths, include_json_txt=bool(args.include_json_txt)
    )
    users: dict[str, str] = {}
    for obj in objs:
        _collect_users_pass1(obj, users)
        for row in _iter_fetched_tweets(obj):
            author = row.get("author")
            top_aid = str(row.get("author_id") or "")
            emb_aid = str(author.get("id") or "") if isinstance(author, dict) else ""
            if top_aid and emb_aid and top_aid != emb_aid:
                continue
            aid = top_aid or emb_aid
            if not aid:
                continue
            fx_author = row.get("fx_author")
            raw_handles = [row.get("username")]
            if isinstance(author, dict):
                raw_handles.extend((author.get("username"), author.get("screen_name")))
            if isinstance(fx_author, dict):
                raw_handles.extend((fx_author.get("username"), fx_author.get("screen_name")))
            for raw_h in raw_handles:
                if not isinstance(raw_h, str):
                    continue
                clean = raw_h.strip().lstrip("@").lower()
                if clean and clean != "i":
                    users[aid] = clean if users.get(aid, clean) == clean else "!conflict"

    id_to_handles: dict[str, set[str]] = {}
    author_ids: dict[str, str] = {}
    for obj in objs:
        _collect_tweet_handles_pass2(obj, users, id_to_handles)
        for row in _iter_fetched_tweets(obj):
            tid = str(row["id"])
            author = row.get("author")
            aid = row.get("author_id") or (author.get("id") if isinstance(author, dict) else None)
            if aid and author_ids.setdefault(tid, str(aid)) != str(aid):
                id_to_handles.setdefault(tid, set()).add("!conflict")

    brief_text = brief_path.read_text(encoding="utf-8")
    mismatches: list[dict[str, str]] = []
    unverified_pairs: list[dict[str, str]] = []
    anonymous_links: list[dict[str, str]] = []
    checked = 0

    for m in ANY_STATUS_URL_RE.finditer(brief_text):
        raw_url = m.group(0)
        anon_m = ANON_STATUS_RE.fullmatch(raw_url)
        if anon_m:
            anonymous_links.append({"status_id": anon_m.group(1), "url": raw_url})
            continue
        pair_m = PAIR_RE.fullmatch(raw_url)
        if pair_m:
            handle, tid = pair_m.group(1), pair_m.group(2)
            if handle.lower() == "i":
                anonymous_links.append({"status_id": tid, "url": raw_url})
                continue
            checked += 1
            expected = id_to_handles.get(tid)
            if not expected:
                unverified_pairs.append({"status_id": tid, "brief_handle": handle})
            elif expected != {handle.lower()}:
                mismatches.append(
                    {
                        "status_id": tid,
                        "brief_handle": handle,
                        "expected_handles": ",".join(sorted(expected)),
                    }
                )
            continue
        # Unrecognized host or non-standard status path: never silently skip
        checked += 1
        unverified_pairs.append({"status_id": m.group(1), "brief_handle": "", "url": raw_url})

    ok = (
        len(mismatches) == 0
        and len(unverified_pairs) == 0
        and len(anonymous_links) == 0
        and len(parse_errors) == 0
        and structured_files_parsed > 0
    )
    result = {
        "brief": str(brief_path),
        "checked_pairs": checked,
        "mismatches": mismatches,
        "unverified_pairs": unverified_pairs,
        "anonymous_links": anonymous_links,
        "parse_errors": parse_errors,
        "ignored_non_structured_files": ignored,
        "structured_files_parsed": structured_files_parsed,
        "ok": ok,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()

def strict_authors(pairs, rows):
    handles, users = {}, {}
    for row in rows:
        handle = row["username"].lower()
        if (not handle or handle == "i" or users.setdefault(row["author_id"], handle) != handle
                or handles.setdefault(row["id"], handle) != handle):
            raise ValueError("conflicting author")
    if any(handles.get(tid) != handle for handle, tid in pairs):
        raise ValueError("unverified citation author")
    return dict(total_status_links=len(pairs), unique_status_ids=len({tid for _, tid in pairs}))

#!/usr/bin/env python3
"""Verify that every X /status/<id> link in a brief exists in dumped structured X assets.

Asset discovery & fail-closed contract (shared with check_authors.py):
- Explicit CLI file args:
    .json  -> strict single JSON document (parse failure -> parse_errors, fail-closed)
    .jsonl -> strict JSONL with >= 1 valid JSON line (empty/invalid -> parse_errors, fail-closed)
    .txt   -> explicit structured JSON or JSONL (trailing logs/wrappers -> parse_errors, fail-closed)
    other  -> unsupported non-structured asset -> parse_errors, fail-closed
- Directory walk (rglob, default):
    .json / .jsonl -> strict parse (failure -> parse_errors, fail-closed)
    .txt / .md / other -> skipped into ignored_non_structured_files (never regex-scanned)
- Directory walk with --include-json-txt:
    .json / .jsonl / .txt -> strict parse (any non-JSON/wrapped/log .txt -> parse_errors, fail-closed)
    .md / other -> skipped into ignored_non_structured_files
- If structured_files_parsed == 0, fails closed into parse_errors.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys

STATUS_ID_RE = re.compile(r"/status/([0-9]{1,20})\b")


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
    """Strictly distinguish fetched tweet objects from /2/users or referenced_tweets stubs."""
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


def _iter_fetched_tweets(payload: object) -> list[dict[str, object]]:
    """Extract fetched tweet dicts ONLY from known tweet containers (never users or referenced_tweets)."""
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


def _load_structured_assets(
    targets: list[Path],
    *,
    include_json_txt: bool = False,
) -> tuple[list[object], list[str], list[str], int]:
    """Load structured JSON/JSONL/(optional .txt) assets under fail-closed rules."""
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


def collect_asset_ids(
    assets_path: Path,
    *,
    include_json_txt: bool = False,
) -> tuple[set[str], list[str], list[str], int]:
    if not assets_path.exists():
        return set(), [f"Asset path not found: {assets_path}"], [], 0
    objs, parse_errors, ignored, count = _load_structured_assets(
        [assets_path], include_json_txt=include_json_txt
    )
    ids: set[str] = set()
    for obj in objs:
        for tw in _iter_fetched_tweets(obj):
            ids.add(str(tw["id"]))
    return ids, parse_errors, ignored, count


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Verify that every X /status/<id> link in a brief exists in dumped structured X assets."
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
    known_ids: set[str] = set()
    for obj in objs:
        for tw in _iter_fetched_tweets(obj):
            known_ids.add(str(tw["id"]))

    brief_text = brief_path.read_text(encoding="utf-8")
    brief_ids = STATUS_ID_RE.findall(brief_text)

    missing = sorted({tid for tid in brief_ids if tid not in known_ids})
    ok = len(missing) == 0 and len(parse_errors) == 0 and structured_files_parsed > 0
    result = {
        "brief": str(brief_path),
        "total_status_links": len(brief_ids),
        "unique_status_ids": len(set(brief_ids)),
        "missing_from_assets": missing,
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

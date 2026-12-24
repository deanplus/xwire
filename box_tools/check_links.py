#!/usr/bin/env python3
"""Verify that every X /status/<id> link in a brief exists in dumped raw X assets."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

STATUS_ID_RE = re.compile(r"/status/([0-9]{1,20})\b")


def collect_asset_ids(assets_dir: Path) -> set[str]:
    ids: set[str] = set()
    if not assets_dir.exists():
        return ids
    files = [assets_dir] if assets_dir.is_file() else sorted(assets_dir.rglob("*"))
    for p in files:
        if not p.is_file():
            continue
        if p.suffix.lower() not in (".json", ".jsonl", ".txt", ".md"):
            continue
        text = p.read_text(encoding="utf-8", errors="ignore")
        ids.update(STATUS_ID_RE.findall(text))
        if p.suffix.lower() == ".json":
            try:
                obj = json.loads(text)
            except Exception:
                continue
            _walk_ids(obj, ids)
    return ids


def _walk_ids(obj: object, ids: set[str]) -> None:
    if isinstance(obj, dict):
        tid = obj.get("id")
        if isinstance(tid, str) and tid.isdigit():
            ids.add(tid)
        for v in obj.values():
            _walk_ids(v, ids)
    elif isinstance(obj, list):
        for item in obj:
            _walk_ids(item, ids)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        sys.exit("Usage: check_links.py <brief.md> <assets_dir_or_file...>")
    brief_path = Path(args[0])
    if not brief_path.is_file():
        sys.exit(f"Brief file not found: {brief_path}")

    known_ids: set[str] = set()
    for target in args[1:]:
        p = Path(target)
        if not p.exists():
            sys.exit(f"Asset path not found: {p}")
        known_ids.update(collect_asset_ids(p))

    brief_text = brief_path.read_text(encoding="utf-8")
    brief_ids = STATUS_ID_RE.findall(brief_text)

    missing = sorted({tid for tid in brief_ids if tid not in known_ids})
    result = {
        "brief": str(brief_path),
        "total_status_links": len(brief_ids),
        "unique_status_ids": len(set(brief_ids)),
        "missing_from_assets": missing,
        "ok": len(missing) == 0,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if missing:
        sys.exit(1)


if __name__ == "__main__":
    main()

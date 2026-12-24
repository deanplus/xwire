#!/usr/bin/env python3
"""Verify that @handle/status/<id> pairs in a brief match dumped X author metadata."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

PAIR_RE = re.compile(
    r"https?://(?:(?:www|mobile)\.)?(?:x|twitter)\.com/([A-Za-z0-9_]{1,15})/status/([0-9]{1,20})\b"
)


def _extract_id_to_handle(obj: object, mapping: dict[str, set[str]], users: dict[str, str]) -> None:
    if isinstance(obj, dict):
        includes = obj.get("includes")
        if isinstance(includes, dict) and isinstance(includes.get("users"), list):
            for u in includes["users"]:
                if isinstance(u, dict) and u.get("id") and u.get("username"):
                    users[str(u["id"])] = str(u["username"]).lstrip("@").lower()
        tid = obj.get("id")
        if isinstance(tid, str) and tid.isdigit():
            uname = obj.get("username")
            if isinstance(uname, str) and uname.strip():
                mapping.setdefault(tid, set()).add(uname.strip().lstrip("@").lower())
            aid = str(obj.get("author_id") or "")
            if aid and aid in users:
                mapping.setdefault(tid, set()).add(users[aid])
        for v in obj.values():
            _extract_id_to_handle(v, mapping, users)
    elif isinstance(obj, list):
        for item in obj:
            _extract_id_to_handle(item, mapping, users)


def main(argv: list[str] | None = None) -> None:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        sys.exit("Usage: check_authors.py <brief.md> <assets_dir_or_file...>")
    brief_path = Path(args[0])
    if not brief_path.is_file():
        sys.exit(f"Brief file not found: {brief_path}")

    id_to_handles: dict[str, set[str]] = {}
    users: dict[str, str] = {}
    for target in args[1:]:
        p = Path(target)
        if not p.exists():
            sys.exit(f"Asset path not found: {p}")
        files = [p] if p.is_file() else sorted(p.rglob("*.json"))
        for f in files:
            if not f.is_file():
                continue
            try:
                obj = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            _extract_id_to_handle(obj, id_to_handles, users)

    brief_text = brief_path.read_text(encoding="utf-8")
    mismatches: list[dict[str, str]] = []
    checked = 0
    for handle, tid in PAIR_RE.findall(brief_text):
        if handle.lower() == "i":
            continue
        checked += 1
        expected = id_to_handles.get(tid)
        if expected and handle.lower() not in expected:
            mismatches.append(
                {
                    "status_id": tid,
                    "brief_handle": handle,
                    "expected_handles": ",".join(sorted(expected)),
                }
            )

    result = {
        "brief": str(brief_path),
        "checked_pairs": checked,
        "mismatches": mismatches,
        "ok": len(mismatches) == 0,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if mismatches:
        sys.exit(1)


if __name__ == "__main__":
    main()

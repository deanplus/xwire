"""Shared, standard-library-only reader for Box v2 evidence packs."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import re

BJ = dt.timezone(dt.timedelta(hours=8))
MARKERS = {"bundle_version", "verification", "audit", "evidence_tweets", "coverage_detail", "plan_status"}
HANDLE = re.compile(r"[A-Za-z0-9_]{1,15}")
ID = re.compile(r"[0-9]{1,20}")
HASH = re.compile(r"[0-9a-f]{64}")
RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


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


def check_receipt(doc):
    receipt = doc.get("verification")
    require(isinstance(receipt, dict), "missing receipt")
    require(receipt.get("receipt_sha256") == digest({k: v for k, v in receipt.items() if k != "receipt_sha256"}),
            "receipt integrity")
    require(receipt.get("body_sha256") == digest({k: v for k, v in doc.items() if k != "verification"}),
            "body integrity")
    require(receipt.get("citations_verified") is True and receipt.get("checker_version") == "xwire-2"
            and match(HASH, receipt.get("brief_sha256")), "invalid verification")
    unique, total = receipt.get("unique_status_ids"), receipt.get("total_status_links")
    require(type(total) is int and type(unique) is int and 0 <= unique <= total and bool(unique) == bool(total),
            "invalid citation counts")


def validate(doc, *, profile=None, date=None):
    """Validate the same in-memory object used for author hints or offline citation checks."""
    require(isinstance(doc, dict) and type(doc.get("bundle_version")) is int
            and doc["bundle_version"] == 2 and doc.get("collector") == "grok-box", "unknown bundle version")
    name = doc.get("profile")
    require(isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,48}", name)
            and (profile is None or name == profile), "wrong profile")
    start, end = timestamp(doc.get("window_start_bj")), timestamp(doc.get("cutoff_bj"))
    day = end.astimezone(BJ).date().isoformat()
    require(end - start == dt.timedelta(days=1) and doc.get("report_date") == day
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
    check_receipt(doc)
    require(all(isinstance(t, dict) and isinstance(t.get("tag"), str) and t["tag"]
                and type(t.get("met")) is bool and isinstance(t.get("reasons"), list)
                and t["met"] == (not t["reasons"]) for t in detail["tasks"]), "invalid task detail")
    require(detail["plan_status"] != "met" or (all(t["met"] for t in detail["tasks"])
            and not detail.get("unscanned_history")), "unresolved gaps")
    require(all(isinstance(p, dict) and match(HASH, p.get("sha256")) and isinstance(p.get("task"), str)
                for p in audit["pages"]), "invalid page audit")
    origins = {(p["task"], p["sha256"]) for p in audit["pages"]}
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
    n = len(doc["tweets"])
    require(type(doc.get("merged_unique_tweets")) is int and doc["merged_unique_tweets"] == n
            and (status == "partial" or (status == "empty") == (n == 0))
            and doc["verification"]["unique_status_ids"] <= len(seen), "inconsistent tweet count")
    return doc

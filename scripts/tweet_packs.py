"""Local daily tweet packs. Provider evidence stays in its native directories."""
from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta
import fcntl
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
from time import monotonic
from urllib.parse import parse_qs

import xwire_bundle as bundle
import xwire_coverage as plans
from xwire_bundle import BJ, digest, loads, require

ROOT = Path(__file__).resolve().parents[1] / "data"
FIRST = "2026-12-31"
STOPS = {"boundary", "gap", "stalled", "timeout", "error", "rate_limited", "login"}
ERRORS = (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError,
          RecursionError, plans.BaselineError)


def target(root, profile, day, layer="tweet-packs"):
    require(profile in ("ai", "crypto") and date.fromisoformat(day).isoformat() == day
            and day >= FIRST, "unexpected profile or pre-cutover date")
    return root / layer / profile / (day + ".json")


def save(path, obj, *, exclusive=False):
    path.parent.parent.mkdir(mode=0o700, exist_ok=True)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    body = json.dumps(dict(obj, content_sha256=digest(obj)), ensure_ascii=False,
                      indent=2, allow_nan=False).encode() + b"\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".tmp.", delete=False) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(body)
            tmp.close()
            (os.link if exclusive else os.replace)(name, path)
        finally:
            name.unlink(missing_ok=True)
    require(path.read_bytes() == body, "write verification failed")


def read(path, schema, profile, day):
    obj = loads(path.read_bytes())
    require(isinstance(obj, dict), "invalid pack")
    checksum = obj.pop("content_sha256")
    require(checksum == digest(obj) and obj["schema"] == schema and obj["profile"] == profile
            and obj["report_date"] == day and len(obj["tweets"]) == obj["count"], "pack mismatch")
    return obj


def sidebar(payload, profile, day, list_id):
    require(isinstance(payload, dict), "expected object")
    require(payload["profile"] == profile and payload["report_date"] == day
            and payload["list_id"] == list_id, "wrong list or date")
    end = datetime.combine(date.fromisoformat(day), time(6, 15), BJ)
    start = end - timedelta(days=1)
    rows, coverage = payload["tweets"], payload["coverage"]
    require(isinstance(rows, list) and rows and isinstance(coverage, dict)
            and type(coverage["window_total_seen"]) is int
            and len(rows) == coverage["window_total_seen"] and coverage["stop"] in STOPS
            and isinstance(coverage["gaps"], str) and coverage["gaps"].strip(), "coverage mismatch")
    ids, tweets = set(), []
    for row in rows:
        ident = row["id"]
        require(re.fullmatch(r"[1-9][0-9]{17,19}", ident) and ident not in ids, "bad or duplicate ID")
        ids.add(ident)
        when = datetime.fromtimestamp(((int(ident) >> 22) + 1288834974657) / 1000, BJ)
        require(start <= when < end, "outside window")
        author, text, status = row.get("username"), row.get("text"), row["text_status"]
        if author in ("i", "I"):  # /i/status/... is a permalink without a handle.
            author = None
        require(author is None or re.fullmatch(r"[A-Za-z0-9_]{1,15}", author), "bad author")
        require((status in ("visible", "truncated") and isinstance(text, str) and text.strip())
                or (status in ("media_only", "unavailable") and text is None), "text status mismatch")
        kind = row.get("kind", "unknown")
        require(kind in ("post", "thread", "reply", "repost", "pinned", "unknown"), "bad kind")
        urls = row.get("urls")
        require(urls is None or (isinstance(urls, list) and all(
            isinstance(u, str) and u.startswith(("https://", "http://")) for u in urls)), "bad URLs")
        tweets.append(dict(id=ident, username=author, text=text, text_status=status,
                           truncated=status == "truncated", kind=kind, urls=urls,
                           url=f"https://x.com/{author or 'i'}/status/{ident}",
                           created_at_bj=when.isoformat(timespec="milliseconds")))
    return dict(schema="sidebar-v2", profile=profile, report_date=day, list_id=list_id,
                window_start_bj=start.isoformat(), cutoff_bj=end.isoformat(), run_status="partial",
                coverage=coverage, count=len(tweets), tweets=tweets)


def xurl(path, profile, day):
    root = path.parent
    m = loads(plans.checked(path, root))
    require(m["profile"] == profile and m["report_date"] == day, "wrong xurl snapshot")
    data = plans.checked(root / m["tweets_file"], root)
    require(hashlib.sha256(data).hexdigest() == m["tweets_sha256"], "bad xurl SHA")
    plans.verify(root, m)
    rows = loads(data)
    require(isinstance(rows, list) and len(rows) == m["merged_unique_tweets"], "xurl count")
    require(m["window_start_bj"] and m["cutoff_bj"] and m["run_status"] in
            ("complete", "empty", "partial"), "xurl metadata")
    for row in rows:
        ident = row["id"]
        require(bundle.match(bundle.ID, ident) and isinstance(row.get("text"), (str, type(None))),
                "bad xurl record")
        article = root / "articles" / (ident + ".json")
        if article.exists():
            try:
                a = loads(plans.checked(article, root))
                require(a["post_id"] == ident and type(a["partial"]) is bool
                        and isinstance(a["text"], str), "article mismatch")
                row["article"] = {k: a.get(k) for k in ("title", "text", "partial", "issues", "source")}
            except ERRORS:
                print(f"[WARN] invalid article {ident}, using verified post only", file=sys.stderr)
    return dict(m, tweets=rows)


def source(path, name, profile, day):
    if name == "sidebar":
        obj = read(path, "sidebar-v2", profile, day)
    elif name.startswith("grok"):
        obj = loads(path.read_bytes())
        bundle.validate(obj, profile=profile, date=day, environment="prod")
    else:
        obj = xurl(path, profile, day)
    keys = ("run_id", "release_id", "list_id", "cutoff_bj", "window_start_bj", "run_status",
            "coverage", "coverage_detail", "evidence_tweets", "tweets")
    part = {k: obj[k] for k in keys if k in obj}
    if name.endswith("_partial"):
        part["run_status"] = "partial"
    part["snapshot_sha256"] = digest(part)
    return part


def quality(state, text):
    return ({"visible": 3, "truncated": 2, "media_only": 1}.get(state, 0), len(text or ""))


def combine(parts):
    merged = {}
    for name, part in sorted(parts.items()):
        for row in part["tweets"]:
            ident = row["id"]
            require(bundle.match(bundle.ID, ident), "bad source ID")
            t = merged.setdefault(ident, dict.fromkeys((
                "username", "name", "author_id", "created_at_bj", "created_at_utc", "url",
                "urls", "kind", "public_metrics", "conversation_id", "referenced_tweets",
                "text", "text_status", "truncated", "text_source", "article")))
            t["id"] = ident
            t.setdefault("sources", []).append(name)
            for key in ("username", "name", "author_id", "created_at_bj", "created_at_utc",
                        "url", "urls", "kind", "public_metrics", "conversation_id", "referenced_tweets"):
                if row.get(key) and not t[key]:
                    t[key] = row[key]
            if (t["url"] == f"https://x.com/i/status/{ident}" and row.get("username")
                    and row.get("url") == f"https://x.com/{row['username']}/status/{ident}"):
                t["url"] = row["url"]
            status = row.get("text_status") or ("visible" if row.get("text") else "unavailable")
            if not t["text_status"] or quality(status, row.get("text")) > quality(t["text_status"], t["text"]):
                t.update(text=row.get("text") or None, text_status=status,
                         truncated=status == "truncated", text_source=name)
            a = row.get("article")
            if a and (not t["article"] or (not a["partial"], len(a["text"])) >
                      (not t["article"]["partial"], len(t["article"]["text"]))):
                t["article"] = a
    return sorted(merged.values(), key=lambda r: int(r["id"]), reverse=True)


def refresh(root, profile, day):
    dest = target(root, profile, day)
    dest.parent.parent.mkdir(mode=0o700, exist_ok=True)
    dest.parent.mkdir(mode=0o700, exist_ok=True)
    grok = root / "grok-packs" / profile
    api = root / (profile + "-daily-xurl") / day
    paths = dict(sidebar=target(root, profile, day, "sidebar-packs"), grok=grok / (day + ".json"),
                 grok_partial=grok / (day + ".partial.json"), xurl=api / "manifest.json",
                 xurl_partial=api / "manifest.partial.json")
    with (dest.parent / ".refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        prior = read(dest, "tweet-pack-v1", profile, day) if dest.exists() else {}
        parts = dict(prior.get("sources", {}))
        for name, path in paths.items():
            if not path.exists():
                if name in parts:
                    print(f"[WARN] {name} missing, kept previous validated snapshot", file=sys.stderr)
                continue
            try:
                parts[name] = source(path, name, profile, day)
            except ERRORS as e:
                print(f"[WARN] rejected {name} ({type(e).__name__}), retained prior if available", file=sys.stderr)
        require(parts, "no valid source")
        if parts != prior.get("sources"):
            rows = combine(parts)
            save(dest, dict(schema="tweet-pack-v1", profile=profile, report_date=day,
                            run_status="partial", count=len(rows), tweets=rows, sources=parts))
        return read(dest, "tweet-pack-v1", profile, day)


def ingest(root, profile, day, list_id, payload):
    raw = sidebar(payload, profile, day, list_id)
    save(target(root, profile, day, "sidebar-packs"), raw, exclusive=True)
    pack = refresh(root, profile, day)
    require(pack["sources"]["sidebar"]["tweets"] == raw["tweets"], "sidebar readback failed")
    return f"OK {profile} {day}: sidebar {raw['count']}, unified {pack['count']}"


def serve(root, profile, day, list_id, timeout=180):
    """One browser form, no script, persistent listener or file name from the client."""
    dest = target(root, profile, day, "sidebar-packs")
    require(not dest.exists(), "sidebar already saved")
    route = "/" + secrets.token_urlsafe(24)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(max(.1, min(8, deadline - monotonic())))

        def log_message(self, *args):
            pass

        def reply(self, status, text):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(text.encode())

        def valid(self):
            return self.path == route and self.headers.get("Host") == addr

        def do_GET(self):
            if not self.valid():
                return self.reply(404, "Not found")
            self.reply(200, f"<title>Import {profile}</title><h1>{profile} {day} {list_id}</h1>"
                       '<form method="post"><label>JSON<textarea name="data"></textarea></label>'
                       '<button>保存原始推文</button></form>')

        def do_POST(self):
            if not self.valid() or self.headers.get("Origin") != origin:
                return self.reply(403, "Forbidden")
            try:
                size = int(self.headers["Content-Length"])
                require(self.headers.get_content_type() == "application/x-www-form-urlencoded"
                        and 0 < size <= 64 * 1024**2, "invalid request")
                data = parse_qs(self.rfile.read(size).decode(), strict_parsing=True,
                                errors="strict", max_num_fields=1)["data"][0]
                server.receipt = ingest(root, profile, day, list_id, loads(data))
            except ERRORS as exc:
                if dest.exists():
                    server.failed = True
                    return self.reply(409, "Sidebar file exists. Do not resubmit. Check file and refresh offline.")
                print(f"Import rejected: {type(exc).__name__}", file=sys.stderr, flush=True)
                return self.reply(400, "Rejected. Check input and saved files.")
            self.reply(200, server.receipt)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        addr = f"127.0.0.1:{server.server_port}"
        origin = "http://" + addr
        server.receipt = None
        server.failed = False
        deadline = monotonic() + timeout
        print(origin + route, flush=True)
        while not server.receipt and not server.failed and monotonic() < deadline:
            server.timeout = max(0, deadline - monotonic())
            server.handle_request()
        require(not server.failed, "sidebar file exists, verify it and refresh offline, do not resubmit")
        require(server.receipt, "import timed out")
        print(server.receipt)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("serve", "refresh", "check"))
    parser.add_argument("profile", choices=("ai", "crypto"))
    parser.add_argument("date")
    parser.add_argument("--show", action="store_true")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    profile, day = args.profile, args.date
    path = target(ROOT, profile, day)
    if args.action == "serve":
        from xwire_config import load_profile
        return serve(ROOT, profile, day, load_profile(profile)["source_identity"]["list_id"])
    pack = (refresh(ROOT, profile, day) if args.action == "refresh" else
            read(path, "tweet-pack-v1", profile, day))
    summary = {k: {f: v for f, v in src.items() if f not in ("tweets", "evidence_tweets")}
               for k, src in pack["sources"].items()}
    result = dict(path=str(path), count=pack["count"], sources=summary)
    if args.show:
        require(args.offset >= 0 and (args.limit is None or args.limit > 0), "invalid page")
        end = None if args.limit is None else args.offset + args.limit
        result["tweets"] = pack["tweets"][args.offset:end]
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except ERRORS as err:
        sys.exit(f"Pack operation failed: {err}")

"""Per-command public supplements. Never reserve X credits or change paid ledgers."""
from __future__ import annotations

from collections import Counter
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sys
import tempfile
import uuid

import xurl_fx

# A thread miss measures one fallback search, not the number of posts it might return.
KINDS = {"profile", "status", "thread", "article", "local"}
RATES = {"user": 10, "post": 5}  # thousandths of a dollar
FALLBACK = {"profile": "/2/users", "status": "/2/tweets", "thread": "/2/tweets/search/recent"}


def _checksum(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()


class Run:
    def __init__(self, out_dir, command, app, enabled, *, env_resolver=None, config_error_types=()):
        self.out_dir, self.command, self.app, self.enabled = out_dir, command, app, enabled
        self.credit_run_id = None
        self.events = []
        self._articles = {}
        self._responses = {}
        self.article_failures = 0
        self.article_partial_count = 0
        self._env_resolver = env_resolver
        self._config_error_types = tuple(config_error_types)
        self._resolved_proxy = None

    def __enter__(self):
        return self

    def _event(self, kind, hits=(), misses=(), cached=(), *, partial_hits=None, partial_cached=None):
        if kind != "article" and (partial_hits is not None or partial_cached is not None):
            raise ValueError("partial counts are only valid for article events")
        if hits or misses or cached:
            entry = {
                "kind": kind,
                "utc_day": dt.datetime.now(dt.timezone.utc).date().isoformat(),
                "hits": list(hits),
                "misses": list(misses),
                "cached": list(cached),
            }
            if partial_hits:
                entry["partial_hits"] = list(partial_hits)
            if partial_cached:
                entry["partial_cached"] = list(partial_cached)
            self.events.append(entry)

    def record_local(self, ids):
        self._event("local", cached=ids)

    def _proxy_kwargs(self):
        if self._env_resolver is None:
            return {}
        if self._resolved_proxy is None:
            self._resolved_proxy = self._env_resolver()
        curl_env, curl_noproxy = self._resolved_proxy
        return {"env": curl_env, "noproxy": curl_noproxy}

    def _get(self, kind, ids, seconds):
        kwargs = self._proxy_kwargs()
        try:
            docs, _errors = xurl_fx.fetch_many(kind, list(ids), seconds=seconds, **kwargs)
            return docs
        except Exception as exc:
            if self._config_error_types and isinstance(exc, self._config_error_types):
                raise
            print(f"[Fx] {kind} unavailable ({type(exc).__name__})", file=sys.stderr)
            return {}

    def _lookup(self, kind, ids, parse):
        if not self.enabled or not ids:
            return {}
        docs = self._get(kind, ids, 20)
        found = {}
        for key in ids:
            try:
                found[key] = parse(docs[key], key)
                if kind == "status" and xurl_fx.article_id(found[key]):
                    self._responses[key] = docs[key]
            except (ValueError, KeyError, TypeError, OverflowError):
                continue
        self._event(kind, found, [key for key in ids if key not in found])
        return found

    def profiles(self, ids):
        return self._lookup("profile", ids, xurl_fx.profile)

    def posts(self, ids):
        return self._lookup("status", ids, xurl_fx.post)

    def thread(self, root_id, handle, start_dt, end_dt, capacity):
        if not self.enabled or capacity <= 0:
            return None
        docs = self._get("thread", [root_id], 20)
        try:
            chain = xurl_fx.thread(docs[root_id], root_id, handle)
            rows = [t for t in chain if start_dt <= dt.datetime.fromisoformat(
                t["created_at"].replace("Z", "+00:00")) < end_dt]
            if 0 < len(rows) <= capacity:
                for t, status in zip(chain, docs[root_id]["thread"]):
                    if xurl_fx.article_id(t) and status.get("article"):
                        self._responses[t["id"]] = {"code": 200, "status": status, "author": status["author"]}
                self._event("thread", hits=[t["id"] for t in rows])
                return rows
        except (ValueError, KeyError, TypeError, OverflowError):
            pass
        self._event("thread", misses=[root_id])
        return None

    def queue_articles(self, tweets):
        if self.enabled:
            for t in tweets:
                if xurl_fx.article_id(t):
                    self._articles[t["id"]] = t

    def _supplement(self):
        cached, partial_cached = [], []
        for i, t in self._articles.items():
            rec = xurl_fx.read_article(self.out_dir, t)
            if rec:
                cached.append(i)
                if rec.get("partial"):
                    partial_cached.append(i)
        pending = [i for i in self._articles if i not in cached]
        needed = [i for i in pending if i not in self._responses]
        if needed:
            self._responses.update(self._get("status", needed, 45))
        saved, partial_hits, missing = [], [], []
        for i in pending:
            try:
                rec = xurl_fx.save_article(self.out_dir, self._articles[i], self._responses[i])
                saved.append(i)
                if isinstance(rec, dict) and rec.get("partial"):
                    partial_hits.append(i)
            except (KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
                missing.append(i)
                print(f"[Fx] article unavailable for post {i} ({type(exc).__name__})", file=sys.stderr)
        self.article_failures = len(missing)
        self.article_partial_count = len(partial_hits) + len(partial_cached)
        self._event(
            "article",
            saved,
            missing,
            cached,
            partial_hits=partial_hits,
            partial_cached=partial_cached,
        )

    def __exit__(self, *_):
        # The inner CreditWindow has already released the payer lock. Keep the directory lock.
        if self._articles:
            try:
                self._supplement()
            except Exception as exc:
                self.article_failures = len(self._articles)
                self._event("article", misses=self._articles)
                print(f"[Fx] article processing failed ({type(exc).__name__})", file=sys.stderr)
        if not self.events:
            return
        try:
            folder = self.out_dir / "fx_runs"
            if folder.is_symlink():
                raise ValueError("unsafe directory")
            folder.mkdir(mode=0o700, exist_ok=True)
            doc = {"id": uuid.uuid4().hex, "command": self.command, "app": self.app or "default",
                   "credit_run_id": self.credit_run_id, "events": self.events}
            doc["sha256"] = _checksum(doc)
            f = tempfile.NamedTemporaryFile("w", dir=folder, delete=False, encoding="utf-8")
            try:
                with f:
                    json.dump(doc, f)
                Path(f.name).replace(folder / (doc["id"] + ".json"))
            finally:
                Path(f.name).unlink(missing_ok=True)
            for event in self.events:
                parts = []
                for key, partial_key in (("hits", "partial_hits"), ("cached", "partial_cached"), ("misses", None)):
                    part = f"{key}={len(event[key])}"
                    if partial_key and event.get(partial_key):
                        part += f" (partial={len(event[partial_key])})"
                    parts.append(part)
                print("[Fx]", event["kind"], *parts, file=sys.stderr)
        except Exception as exc:
            print(f"[WARN] Fx receipt not saved ({type(exc).__name__})", file=sys.stderr)


def _events(path):
    if path.is_symlink() or not re.fullmatch(r"[0-9a-f]{32}", path.stem):
        raise ValueError("invalid receipt path")
    doc = json.loads(path.read_text(encoding="utf-8"))
    digest = doc.pop("sha256")
    if (doc["id"] != path.stem or digest != _checksum(doc) or not isinstance(doc["app"], str)
            or not isinstance(doc["events"], list) or not doc["events"]):
        raise ValueError("invalid receipt")
    for event in doc["events"]:
        dt.date.fromisoformat(event["utc_day"])
        if event["kind"] not in KINDS or any(
            not isinstance(event[k], list) or any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+", v) for v in event[k])
            for k in ("hits", "misses", "cached")
        ):
            raise ValueError("invalid event")
        for partial_key, base_key in (("partial_hits", "hits"), ("partial_cached", "cached")):
            if partial_key in event:
                if event["kind"] != "article":
                    raise ValueError("invalid event")
                vals = event[partial_key]
                if (not isinstance(vals, list)
                        or any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+", v) for v in vals)
                        or len(set(vals)) != len(vals)
                        or not set(vals) <= set(event[base_key])):
                    raise ValueError("invalid event")
    return doc["app"], doc["events"], doc["credit_run_id"]


def report(out_dir, roots, utc_day=None):
    """Recompute the possible read value from local evidence, never sum per-report estimates."""
    standard = {d.resolve() for root in roots for d in root.glob("????-??-??")
                if d.is_dir() and not d.is_symlink()}
    local = out_dir.resolve() if out_dir else None
    cross = utc_day is not None or local in standard
    scan = standard if cross else set()
    if local:
        scan.add(local)
    counts, candidates, paid = {}, set(), set()
    damaged = unknown = 0
    pending, fallbacks = set(), set()
    fallback_calls = 0
    for d in scan:
        if utc_day is None and d != local:
            continue
        folder = d / "fx_runs"
        if folder.is_symlink():
            damaged += 1
            continue
        for path in folder.glob("*.json"):
            try:
                app, events, run_id = _events(path)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
                damaged += 1
                continue
            for e in events:
                day, kind = e["utc_day"], e["kind"]
                if utc_day is not None and day != utc_day:
                    continue
                counts.setdefault(kind, Counter()).update({k: len(e[k]) for k in ("hits", "misses", "cached")})
                if kind in FALLBACK and e["misses"] and isinstance(run_id, str):
                    fallbacks.add((d, run_id, FALLBACK[kind]))
                if kind not in ("profile", "status", "thread"):
                    continue
                if not app or app == "default":
                    unknown += len(e["hits"])
                    continue
                resource = "user" if kind == "profile" else "post"
                candidates.update((app, day, resource, i) for i in e["hits"])
    days = {key[1] for key in candidates}
    if days or fallbacks:
        for d in scan:
            path = d / "cost_ledger.jsonl"
            try:
                if path.is_symlink():
                    raise ValueError("unsafe ledger")
                if not path.exists():
                    continue
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
                settled = {r["res_id"] for r in rows if r.get("kind") != "reservation" and r.get("res_id")}
                for row in rows:
                    app, day = row.get("app") or "default", row["utc_day"]
                    if row.get("kind") == "reservation":
                        if row["res_id"] not in settled:
                            pending.add(app)
                    else:
                        if (d, row.get("credit_run_id"), row.get("endpoint")) in fallbacks:
                            fallback_calls += 1
                        if day in days:
                            for resource in RATES:
                                paid.update((app, day, resource, i) for i in row.get(resource + "_ids", []))
            except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
                damaged += 1
    unclear = bool(pending & ({key[0] for key in candidates} | {"default"}))
    unique = candidates - paid
    return {"scope": "combined_utc_day" if utc_day is not None else "report_directory",
            "paid_exclusion": "standard_profiles_and_selected_directory" if cross else "selected_directory_only",
            "counts": counts, "unattributed_hits": unknown, "damaged_files": damaged, "unsettled": unclear,
            "already_paid": len(candidates & paid), "fallback_ledger_calls": fallback_calls,
            "estimated_avoided_read_upper_bound_usd": None if damaged or unclear or unknown or not counts
            else sum(RATES[k[2]] for k in unique) / 1000}

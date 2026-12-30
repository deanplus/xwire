"""Batch 2 acceptance tests: v3 bundle contract, candidate seal, continuation, gap lifecycle, and consumers."""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml
import render_prompt
import xurl_daily as daily
import xwire_bundle as bundle
import xwire_config as config
from test_box_v2 import tweet, write

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "box_tools/v2/process_x_pages.py"
BOOTSTRAP = ROOT / "box_tools/v2/bootstrap.py"
UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)


def _hourly_buckets(a: dt.datetime, b: dt.datetime, tweet_times: list[dt.datetime]) -> list[dict]:
    buckets = []
    s = a
    while s < b:
        e = min(s.replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1), b)
        cnt = sum(1 for ts in tweet_times if s <= ts < e)
        buckets.append(dict(start=s.isoformat(), end=e.isoformat(), tweet_count=cnt))
        s = e
    return buckets


class TestBatch2V3AndConsumers(unittest.TestCase):
    def _setup_box(self, *, hourly: bool = True, hot: bool = False, source_queryable_days: dict | None = None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        root.chmod(0o700)
        raw = yaml.safe_load((ROOT / "profiles/example.yaml").read_text(encoding="utf-8"))
        box = raw["grok_box"]
        for dep in box["runtime_deps"]:
            dep["box_target_path"] = dep["box_target_path"].replace(box["box_workdir"], str(root))
        box["box_workdir"] = str(root)
        box["collection_policy"]["require_hourly_reconciliation"] = hourly
        if source_queryable_days is not None:
            box["collection_policy"]["source_queryable_days"] = source_queryable_days
        if hot:
            box["search_groups"] = []
            box["collection_policy"].update(
                strategy="list_first_hotspot_followup",
                hotspot_followup_only=True,
                hotspot_kind="exhaustive",
                hotspot_order="recency",
            )
        else:
            box["search_groups"][0].update(id="main_search", when="always", extra_order="recency")
        cfg = config.load_profile(profile_file=write(root / "profile.yaml", raw))
        pub = render_prompt.publish_release(cfg, release_out_dir=root / "published")
        launch = [
            sys.executable, "-I", "-B", str(BOOTSTRAP),
            "--machine-id", box["mac_machine_id"],
            "--profile", cfg["profile"],
            "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
            "--box-workdir", str(root),
        ]
        subprocess.run([*launch, "--index-source", pub["index_path"], "--staging-dir", pub["release_stage_dir"]],
                       capture_output=True, check=True)
        manifest = Path(cfg["grok_box"]["manifest_box_target_path"])
        exec_base = [sys.executable, "-I", "-B", str(manifest.parent / "scripts/process_x_pages.py")]
        return root, cfg, manifest, exec_base

    def _run_cmd(self, exec_base, manifest, profile, action, extra, *, ok=True):
        cmd = [*exec_base, action, "--manifest", str(manifest), "--profile", profile, *extra]
        res = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(res.returncode == 0, ok, res.stderr + res.stdout[:400])
        return json.loads(res.stdout) if (ok and res.stdout.strip()) else res.stderr

    def _stage_page(self, work: Path, folder: str, rows: list, start: dt.datetime, end: dt.datetime,
                    *, num: int = 1, echoed: bool = True, **meta):
        file = work / folder / f"{start:%Y%m%dT%H%M%SZ}_{end:%Y%m%dT%H%M%SZ}_p{num}.json"
        m = dict(result_count=len(rows), **meta)
        if echoed:
            m["start_time"] = start.isoformat()
            m["end_time"] = end.isoformat()
        return write(file, dict(meta=m, data=rows))

    def test_v2_receipt_replay_readonly(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ai_pack = Path(tmp.name) / "sample.json"
        ai_brief = Path(tmp.name) / "sample.md"
        ai_brief.write_text("https://x.com/alice/status/1", encoding="utf-8")
        row = dict(id="1", author_id="2", username="alice", text="text",
                   sources=["list"], origins=[dict(source="list", page_sha256="b"*64)], created_at_utc="2026-12-25T05:00:00Z")
        doc = dict(bundle_version=2, profile="ai", collector="grok-box", report_date="2026-12-26",
                   cutoff_bj="2026-12-26T08:00:00+08:00", window_start_bj="2026-12-25T08:00:00+08:00",
                   prev_cutoff_bj=None, merged_unique_tweets=1, run_status="partial",
                   groups=[{"tag": "list"}], coverage=dict(status="partial", incomplete_groups=[]),
                   coverage_detail=dict(version=2, plan_status="met", tasks=[dict(
                       tag="list", met=True, reasons=[], buckets=[{"count": 1}])]),
                   audit=dict(run_id="sample", contract_sha256="a"*64, pages=[{"sha256":"b"*64, "task":"list"}, {"sha256":"c"*64, "task":"gap"}]),
                   tweets=[row], evidence_tweets=[dict(row, id="3", author_id="4", username="bob", sources=["gap"],
                       origins=[dict(source="gap", page_sha256="c"*64)],
                       created_at_utc="2026-12-24T05:00:00Z")])
        receipt = dict(body_sha256=bundle.digest(doc), brief_sha256=hashlib.sha256(ai_brief.read_bytes()).hexdigest(), checker_version="xwire-2",
                       citations_verified=True, total_status_links=1, unique_status_ids=1)
        doc["verification"] = dict(receipt, receipt_sha256=bundle.digest(receipt))
        write(ai_pack, doc)
        before_sha = hashlib.sha256(ai_pack.read_bytes()).hexdigest()
        res = subprocess.run(
            [sys.executable, "-I", "-B", str(ENTRY), "verify", str(ai_pack),
             "--profile", "ai", "--date", "2026-12-26", "--brief", str(ai_brief)],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        out = json.loads(res.stdout)
        self.assertTrue(out["integrity"])
        self.assertEqual(out["bundle_version"], 2)
        self.assertTrue(out["brief_hash_match"])
        self.assertTrue(out["citations_verified"])
        self.assertEqual(out["unique_status_ids"], 1)
        doc = json.loads(ai_pack.read_bytes())
        self.assertEqual(len(doc["tweets"]), 1)
        self.assertEqual(len(doc["evidence_tweets"]), 1)
        buckets_total = sum(len(t.get("buckets", [])) for t in doc["coverage_detail"]["tasks"])
        self.assertEqual(buckets_total, 1)
        self.assertEqual(hashlib.sha256(ai_pack.read_bytes()).hexdigest(), before_sha)

    def test_multiday_gap_lifecycle_no_echo_recheck_close_and_expire(self):
        """Replay: Day 1 missing slice -> Day 2 no-echo bucket match (still unverified, plan met!)
        -> Day 2b mismatched counts cannot close -> Day 3 echoed evidence closes OR Day 9 expires cleanly."""
        root, cfg, manifest, exec_base = self._setup_box(hourly=True)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d1_s = dt.datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
        d1_e = d1_s + DAY

        # Day 1: list missing [d1_s + 12h, d1_e) -> active gap!
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day1"])
        w1 = base / "runs/day1"
        t1 = d1_s + dt.timedelta(hours=2)
        self._stage_page(w1, "list", [tweet(101, t1)], d1_s, d1_s + dt.timedelta(hours=12), echoed=True)
        self._stage_page(w1, "counts/list", _hourly_buckets(d1_s, d1_e, [t1]), d1_s, d1_e, echoed=True)
        self._stage_page(w1, "site/main_search", [tweet(101, t1)], d1_s, d1_e, echoed=True)
        p1 = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day1", "--start", d1_s.isoformat(), "--end", d1_e.isoformat(), "--prev-cutoff", "first"
        ])
        self.assertEqual(p1["plan_status"], "partial")
        self.assertEqual(p1["history_status"], "active_gaps")
        self.assertEqual(len(p1["active_gaps"]), 1)
        self.assertEqual(p1["active_gaps"][0]["source_family"], "list")
        self.assertEqual(p1["active_gaps"][0]["status"], "active")
        b1_md = write(root / "b1.md", "")
        b1_md.write_text("https://x.com/alice/status/101\n", encoding="utf-8")
        s1 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "day1", "--start", d1_s.isoformat(), "--end", d1_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(b1_md),
        ])
        # Seal writes ONLY to candidates/, never exports/
        self.assertFalse((base / "exports/day1.json").exists())
        self.assertTrue((base / "candidates/day1/candidate.json").is_file())
        cand1_bundle = Path(s1["bundle_path"])
        cand1_brief = Path(s1["brief_path"])

        # A rolling window overlaps the prior hole without changing the confirmed cursor.
        d2_s = d1_s + dt.timedelta(hours=12)
        d2_e = d2_s + DAY
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day2_noecho"])
        w2 = base / "runs/day2_noecho"
        t2 = d2_s + dt.timedelta(hours=8)
        tg = d2_s + dt.timedelta(hours=3)
        self._stage_page(w2, "list", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=False)
        self._stage_page(w2, "counts/list", _hourly_buckets(d2_s, d2_e, [t2, tg]), d2_s, d2_e, echoed=False)
        self._stage_page(w2, "site/main_search", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=False)
        p2 = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day2_noecho", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d1_e.isoformat(),
            "--parent-bundle", str(cand1_bundle),
            "--parent-brief", str(cand1_brief),
        ])
        self.assertEqual(p2["plan_status"], "met", "historical unverified gap must NOT lock current plan_status")
        self.assertEqual(p2["history_status"], "unverified_only")
        self.assertEqual(len(p2["active_gaps"]), 1)
        self.assertEqual(p2["active_gaps"][0]["status"], "rechecked_unverified")
        self.assertEqual(p2["active_gaps"][0]["recheck_count"], 1)
        self.assertEqual(p2["active_gaps"][0]["unverified_reason"], "no_time_echo")
        b2_md = root / "b2.md"
        b2_md.write_text("https://x.com/alice/status/201\nhttps://x.com/alice/status/150\n", encoding="utf-8")
        s2 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "day2_noecho", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d1_e.isoformat(),
            "--parent-bundle", str(cand1_bundle),
            "--parent-brief", str(cand1_brief), "--brief", str(b2_md),
        ])
        d2_doc = json.loads(Path(s2["bundle_path"]).read_bytes())
        self.assertEqual(d2_doc["run_status"], "partial")
        self.assertEqual(d2_doc["coverage_detail"]["plan_status"], "met")

        # Day 2 counterexample: echoed gap WITHOUT matching AI hourly counts cannot close list gap!
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day2_badcounts"])
        w2b = base / "runs/day2_badcounts"
        self._stage_page(w2b, "list", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        bad_buckets = _hourly_buckets(d2_s, d2_e, [t2, tg])
        # Missing bucket / wrong count on counts/list -> mismatch -> list gap must stay active!
        bad_buckets[0]["tweet_count"] += 9
        self._stage_page(w2b, "counts/list", bad_buckets, d2_s, d2_e)
        self._stage_page(w2b, "site/main_search", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        p2b = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day2_badcounts", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d1_e.isoformat(),
            "--parent-bundle", str(cand1_bundle),
            "--parent-brief", str(cand1_brief),
        ])
        self.assertTrue(any(g["source_family"] == "list" and g["status"] == "active" for g in p2b["active_gaps"]))

        # Path A (New echoed evidence closes the rechecked_unverified interval!)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day3_echo_close"])
        w3 = base / "runs/day3_echo_close"
        self._stage_page(w3, "list", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        self._stage_page(w3, "counts/list", _hourly_buckets(d2_s, d2_e, [t2, tg]), d2_s, d2_e, echoed=True)
        self._stage_page(w3, "site/main_search", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        p3 = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day3_echo_close", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d2_e.isoformat(),
            "--parent-bundle", s2["bundle_path"],
            "--parent-brief", s2["brief_path"],
        ])
        self.assertEqual(p3["active_gaps"], [])
        self.assertEqual(p3["history_status"], "clean")
        self.assertEqual(p3["plan_status"], "met")

        # Path B1 (Unverified horizon default after >7 days): NEVER fabricate expired/recoverable=False!
        # Gaps older than BJ retention stay tracked as horizon_unverified with content-free warnings,
        # never locking current plan_status.
        d9_s = d1_s + 9 * DAY
        d9_e = d9_s + DAY
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day9_unver_horizon"])
        w9 = base / "runs/day9_unver_horizon"
        for i in range(6):
            a = d9_s - (i + 1) * DAY
            self._stage_page(w9, "gap", [], a, a + DAY)
            self._stage_page(w9, "counts/gap", _hourly_buckets(a, a + DAY, []), a, a + DAY)
        t9 = d9_s + dt.timedelta(hours=4)
        self._stage_page(w9, "list", [tweet(901, t9)], d9_s, d9_e, echoed=True)
        self._stage_page(w9, "counts/list", _hourly_buckets(d9_s, d9_e, [t9]), d9_s, d9_e, echoed=True)
        self._stage_page(w9, "site/main_search", [tweet(901, t9)], d9_s, d9_e, echoed=True)
        p9_unver = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day9_unver_horizon", "--start", d9_s.isoformat(), "--end", d9_e.isoformat(),
            "--prev-cutoff", d2_e.isoformat(), "--parent-bundle", s2["bundle_path"],
        ])
        self.assertEqual(p9_unver["plan_status"], "met")
        self.assertEqual(p9_unver["expired_gaps"], [])
        self.assertEqual(len(p9_unver["active_gaps"]), 3)
        self.assertTrue(all(g["status"] == "horizon_unverified" for g in p9_unver["active_gaps"]))
        self.assertEqual(p9_unver["history_status"], "unverified_only")
        self.assertTrue(any(w["kind"] == "horizon_unverified" for w in p9_unver["history_warnings"]))

        # Path B2 (Explicit verified 7d horizon): intervals beyond verified 7d expire to compacted
        # expired_gaps (recoverable=False), never falsely complete, never locking plan_status!
        root_v, cfg_v, manifest_v, exec_v = self._setup_box(
            hourly=True,
            source_queryable_days={"list": 7, "counts": 7, "site:main_search": 7},
        )
        base_v = root_v / "shadow" / cfg_v["profile"]
        self._run_cmd(exec_v, manifest_v, cfg_v["profile"], "init-run", ["--run-id", "day9_expire"])
        w9v = base_v / "runs/day9_expire"
        for i in range(6):
            a = d9_s - (i + 1) * DAY
            self._stage_page(w9v, "gap", [], a, a + DAY)
            self._stage_page(w9v, "counts/gap", _hourly_buckets(a, a + DAY, []), a, a + DAY)
        self._stage_page(w9v, "list", [tweet(901, t9)], d9_s, d9_e, echoed=True)
        self._stage_page(w9v, "counts/list", _hourly_buckets(d9_s, d9_e, [t9]), d9_s, d9_e, echoed=True)
        self._stage_page(w9v, "site/main_search", [tweet(901, t9)], d9_s, d9_e, echoed=True)
        p9 = self._run_cmd(exec_v, manifest_v, cfg_v["profile"], "preview", [
            "--run-id", "day9_expire", "--start", d9_s.isoformat(), "--end", d9_e.isoformat(),
            "--prev-cutoff", d2_e.isoformat(), "--parent-bundle", s2["bundle_path"],
        ])
        self.assertEqual(p9["plan_status"], "met")
        self.assertEqual(p9["active_gaps"], [])
        self.assertEqual(len(p9["expired_gaps"]), 3)
        self.assertFalse(p9["expired_gaps"][0]["recoverable"])
        self.assertEqual(p9["history_status"], "expired_warnings")

    def test_hotspot_tail_requires_same_query_policy_window_and_full_proof(self):
        a = dt.datetime(2026, 12, 25, tzinfo=UTC)
        b = a + DAY
        span = [a.isoformat(), b.isoformat()]
        old = dict(source_family="hotspot", source="hot_4", query="launch", policy_sha256="a" * 64,
                   reason="tail", status="active", interval=span, recheck_count=0)
        parent = dict(bundle_version=3, coverage_detail={"active_gaps": [old]})
        task = dict(tag="hot_1", kind="exhaustive", query="launch", target=span,
                    met=True, tail=False, effective_unknown=False)
        for changes, policy, clears in (
                ({}, "a", True), ({"kind": "sample"}, "a", False), ({"tail": True}, "a", False),
                ({"effective_unknown": True}, "a", False), ({"query": "other"}, "a", False),
                ({"target": [(a + DAY / 2).isoformat(), (b + DAY / 2).isoformat()]}, "a", False),
                ({}, "b", False)):
            active, *_ = bundle.carry_v3(parent_bundle=parent, tasks=[dict(task, **changes)],
                                         start=a, end=b, prev=b, previous_token=b.isoformat(),
                                         contract={"list_query": "q", "hourly": False}, policy_sha=policy * 64,
                                         source_queryable_days={"list": None, "hotspot": None})
            self.assertEqual(active, [] if clears else [old], changes)

    def test_counts_outside_list_and_partial_hourly_proof(self):
        end = dt.datetime(2026, 12, 30, 0, 30, tzinfo=UTC)
        start, prev = end - DAY, end - 8 * DAY
        def span(a, b):
            return [a.isoformat(), b.isoformat()]
        args = dict(parent_bundle=None, start=start, end=end, prev=prev,
                    previous_token=prev.isoformat(), contract={"list_query": "q", "hourly": True},
                    policy_sha="a" * 64)
        for days in (1, 3, None):
            with self.subTest(list_days=days):
                active, *_ = bundle.carry_v3(**args, tasks=[],
                                             source_queryable_days={"list": days, "counts": 10})
                self.assertEqual([g["interval"] for g in active if g["source_family"] == "counts"],
                                 [span(prev, end - (days or 7) * DAY)])
        cut = end - 4 * DAY
        old = dict(source_family="list", source="gap", query="q", policy_sha256=args["policy_sha"],
                   status="active", reason="missing", interval=span(prev, start), recheck_count=0)
        gap = dict(tag="gap", met=True, tail=False, target=span(prev, start), query="q", effective_unknown=False)
        counts = dict(gap, tag="counts_gap", target=span(cut, start), reconciliation="matched",
                      buckets=[dict(span=[b["start"], b["end"]], observed=0, expected=0)
                               for b in _hourly_buckets(cut, start, [])])
        args["parent_bundle"] = dict(bundle_version=3, coverage_detail={"active_gaps": [old]})
        active, *_ = bundle.carry_v3(**args, tasks=[gap, counts],
                                     source_queryable_days={"list": 10, "counts": 4})
        self.assertEqual([g["interval"] for g in active], [span(prev, cut)])

    def test_per_source_queryable_horizons_decoupled_from_bj_retention(self):
        # Distinct per-source verified horizons:
        # - list: 10d (LONGER than 7d BJ retention -> 8d gap is still queried & recoverable!)
        # - counts: 4d (SHORTER than 7d BJ retention -> counts_gap only fetches [end-4d, start), older counts expire!)
        # - site:main_search: 3d (SHORTER than 7d BJ retention -> 5d site gap expires inside BJ retention!)
        sqd = {"list": 10, "counts": 4, "site:main_search": 3}
        root, cfg, manifest, exec_base = self._setup_box(hourly=True, source_queryable_days=sqd)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        manifest_doc = json.loads(manifest.read_bytes())
        self.assertEqual(manifest_doc["collection_contract"]["source_queryable_days"], sqd)

        end = dt.datetime(2026, 12, 30, 0, 30, tzinfo=UTC)
        start = end - DAY
        prev = end - 8 * DAY  # Older than local retention, inside the 10-day list horizon.
        # Seal a real earlier report. Half the list and the whole search task are missing.
        prior = ["--run-id", "prior", "--start", (prev - DAY).isoformat(), "--end", prev.isoformat(),
                 "--prev-cutoff", "first"]
        self._run_cmd(exec_base, manifest, profile, "init-run", prior[:2])
        w0 = base / "runs/prior"
        half = prev - DAY / 2
        self._stage_page(w0, "list", [tweet(700, half)], half, prev)
        self._stage_page(w0, "counts/list", _hourly_buckets(prev - DAY, prev, [half]), prev - DAY, prev)
        self._run_cmd(exec_base, manifest, profile, "preview", prior)
        brief = root / "prior.md"
        brief.write_text("https://x.com/alice/status/700\n")
        sealed = self._run_cmd(exec_base, manifest, profile, "seal", [*prior, "--brief", str(brief)])
        list_gap_9d = [(prev - DAY).isoformat(), half.isoformat()]

        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "multi_horizon"])
        w = base / "runs/multi_horizon"
        # gap covers FULL 7 days [end-8d, start) (exceeding 7d BJ retention because list=10d!)
        for i in range(7):
            a = prev + i * DAY
            # The last pre-counts tweet shares the UTC hour with the clipped first bucket.
            rows = [tweet(702, a + DAY - dt.timedelta(minutes=1))] if i == 3 else []
            self._stage_page(w, "gap", rows, a, a + DAY, echoed=True)
        # counts_gap covers ONLY 3 days [end-4d, start) (because counts=4d!)
        for i in range(3):
            a = (end - 4 * DAY) + i * DAY
            self._stage_page(w, "counts/gap", _hourly_buckets(a, a + DAY, []), a, a + DAY, echoed=True)
        t_now = start + dt.timedelta(hours=3)
        self._stage_page(w, "list", [tweet(701, t_now)], start, end, echoed=True)
        self._stage_page(w, "counts/list", _hourly_buckets(start, end, [t_now]), start, end, echoed=True)
        self._stage_page(w, "site/main_search", [tweet(701, t_now)], start, end, echoed=True)

        p = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "multi_horizon", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev.isoformat(), "--parent-bundle", sealed["bundle_path"],
        ])
        self.assertEqual(p["plan_status"], "met", [(t["tag"], t["reasons"]) for t in p["tasks"]])
        br = root / "multi_brief.md"
        br.write_text("# Multi\n- https://x.com/Alice/status/701\n", encoding="utf-8")
        s = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "multi_horizon", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev.isoformat(), "--parent-bundle", sealed["bundle_path"], "--brief", str(br),
        ])
        doc = json.loads(Path(s["bundle_path"]).read_bytes())
        detail = doc["coverage_detail"]
        tasks_by_tag = {t["tag"]: t for t in detail["tasks"]}
        self.assertEqual(detail["source_queryable_days"], sqd)
        self.assertEqual(detail["retention_days_bj"], 7)
        self.assertEqual(tasks_by_tag["gap"]["target"], [prev.isoformat(), start.isoformat()])
        self.assertEqual(tasks_by_tag["counts_gap"]["target"], [(end - 4 * DAY).isoformat(), start.isoformat()])
        self.assertEqual(tasks_by_tag["gap"]["reconciliation"], "partial_horizon")
        self.assertEqual(tasks_by_tag["counts_gap"]["reconciliation"], "matched")
        # Site gap expired (>3d verified) + counts [end-8d, end-4d) expired (>4d verified)
        exp_fams = {g["source_family"]: g for g in detail["expired_gaps"]}
        self.assertEqual(set(exp_fams), {"site:main_search", "counts"})
        self.assertEqual(exp_fams["counts"]["earliest_utc"], prev.isoformat())
        self.assertEqual(exp_fams["counts"]["latest_utc"], (end - 4 * DAY).isoformat())
        # list 9d gap was inside list=10d -> still active.
        self.assertEqual(len(detail["active_gaps"]), 1)
        self.assertEqual(detail["active_gaps"][0]["source_family"], "list")
        self.assertEqual(detail["active_gaps"][0]["status"], "active")
        self.assertEqual(detail["active_gaps"][0]["interval"], list_gap_9d)

        bad = copy.deepcopy(doc)
        bad["coverage_detail"]["history_warnings"] = []
        ver = bad.pop("verification")
        ver["body_sha256"] = bundle.digest(bad)
        ver["receipt_sha256"] = bundle.digest({k: v for k, v in ver.items() if k != "receipt_sha256"})
        bad["verification"] = ver
        with self.assertRaises(ValueError):
            bundle.validate(bad)

        bundle.validate(doc, profile=profile, environment="shadow")

        # counts=1d with prev=end-3d -> gap runs [end-3d, start), NO counts_gap task, gap.reconciliation=horizon_expired
        sqd2 = {"list": 7, "counts": 1, "site:main_search": None}
        r2, c2, m2, ex2 = self._setup_box(hourly=True, source_queryable_days=sqd2)
        b2 = r2 / "shadow" / c2["profile"]
        prev2 = end - 3 * DAY
        self._run_cmd(ex2, m2, c2["profile"], "init-run", ["--run-id", "p_d0"])
        self._stage_page(b2 / "runs/p_d0", "list", [tweet(710, prev2 - dt.timedelta(hours=1))], prev2 - DAY, prev2)
        self._stage_page(b2 / "runs/p_d0", "counts/list", _hourly_buckets(prev2 - DAY, prev2, [prev2 - dt.timedelta(hours=1)]), prev2 - DAY, prev2)
        self._stage_page(b2 / "runs/p_d0", "site/main_search", [tweet(710, prev2 - dt.timedelta(hours=1))], prev2 - DAY, prev2)
        self._run_cmd(ex2, m2, c2["profile"], "preview", [
            "--run-id", "p_d0", "--start", (prev2 - DAY).isoformat(), "--end", prev2.isoformat(),
            "--prev-cutoff", "first",
        ])
        br0 = r2 / "br0.md"
        br0.write_text("# D0\n- https://x.com/Alice/status/710\n", encoding="utf-8")
        s0 = self._run_cmd(ex2, m2, c2["profile"], "seal", [
            "--run-id", "p_d0", "--start", (prev2 - DAY).isoformat(), "--end", prev2.isoformat(),
            "--prev-cutoff", "first", "--brief", str(br0),
        ])
        self._run_cmd(ex2, m2, c2["profile"], "init-run", ["--run-id", "counts_1d"])
        w2 = b2 / "runs/counts_1d"
        for i in range(2):
            a = prev2 + i * DAY
            self._stage_page(w2, "gap", [], a, a + DAY, echoed=True)
        self._stage_page(w2, "list", [tweet(711, t_now)], start, end, echoed=True)
        self._stage_page(w2, "counts/list", _hourly_buckets(start, end, [t_now]), start, end, echoed=True)
        self._stage_page(w2, "site/main_search", [tweet(711, t_now)], start, end, echoed=True)
        self._run_cmd(ex2, m2, c2["profile"], "preview", [
            "--run-id", "counts_1d", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev2.isoformat(),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"],
        ])
        br2 = r2 / "br2.md"
        br2.write_text("# D3\n- https://x.com/Alice/status/711\n", encoding="utf-8")
        s2 = self._run_cmd(ex2, m2, c2["profile"], "seal", [
            "--run-id", "counts_1d", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev2.isoformat(),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"], "--brief", str(br2),
        ])
        d2 = json.loads(Path(s2["bundle_path"]).read_bytes())
        t2_map = {t["tag"]: t for t in d2["coverage_detail"]["tasks"]}
        self.assertNotIn("counts_gap", t2_map)
        self.assertEqual(t2_map["gap"]["reconciliation"], "horizon_expired")
        self.assertEqual([g["source_family"] for g in d2["coverage_detail"]["expired_gaps"]], ["counts"])

        # Invalid source_queryable_days rejected by xwire_config
        for bad_sqd in ({"unknown_fam": 7}, {"list": True}, {"list": 0}, {"list": -3}, {"counts": "7"}):
            with self.assertRaises(config.ConfigError):
                self._setup_box(hourly=True, source_queryable_days=bad_sqd)

    def test_parent_boundaries_missing_artifacts_sameday_guard_and_crossday_reconcile(self):
        root, cfg, manifest, exec_base = self._setup_box(hourly=True)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d0_s = dt.datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
        d0_e = d0_s + DAY

        # 1) Explicit RFC3339 prev_cutoff without --parent-bundle fails closed (even if exports/ has files!)
        (base / "exports").mkdir(parents=True, exist_ok=True)
        (base / "exports/stale.json").write_text('{"report_date":"2026-12-25"}', encoding="utf-8")
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "no_parent"])
        self._stage_page(base / "runs/no_parent", "list", [tweet(1, d0_s)], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "no_parent", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_s.isoformat(),
        ], ok=False)

        # 1b) First run followed by a verified parent bundle and brief.
        direct_p0 = subprocess.run([*exec_base, "preview", "--manifest", str(manifest), "--profile", profile,
                                    "--run-id", "no_parent", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
                                    "--prev-cutoff", "first"], capture_output=True, text=True)
        self.assertEqual(direct_p0.returncode, 0, direct_p0.stderr + direct_p0.stdout[:300])
        direct_b0 = root / "direct_b0.md"
        direct_b0.write_text("https://x.com/alice/status/1\n", encoding="utf-8")
        self._stage_page(base / "runs/no_parent", "counts/list", _hourly_buckets(d0_s, d0_e, [d0_s]), d0_s, d0_e)
        self._stage_page(base / "runs/no_parent", "site/main_search", [tweet(1, d0_s)], d0_s, d0_e)
        subprocess.run([*exec_base, "preview", "--manifest", str(manifest), "--profile", profile,
                        "--run-id", "no_parent", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
                        "--prev-cutoff", "first"], capture_output=True, text=True, check=True)
        direct_s0_proc = subprocess.run([*exec_base, "seal", "--manifest", str(manifest), "--profile", profile,
                                         "--run-id", "no_parent", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
                                         "--prev-cutoff", "first", "--brief", str(direct_b0)],
                                        capture_output=True, text=True)
        self.assertEqual(direct_s0_proc.returncode, 0, direct_s0_proc.stderr + direct_s0_proc.stdout[:300])
        direct_s0 = json.loads(direct_s0_proc.stdout)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "direct_d1"])
        wd1 = base / "runs/direct_d1"
        d1_s = d0_e
        d1_e = d1_s + DAY
        self._stage_page(wd1, "list", [tweet(2, d1_s + dt.timedelta(hours=1))], d1_s, d1_e)
        self._stage_page(wd1, "counts/list", _hourly_buckets(d1_s, d1_e, [d1_s + dt.timedelta(hours=1)]), d1_s, d1_e)
        self._stage_page(wd1, "site/main_search", [tweet(2, d1_s + dt.timedelta(hours=1))], d1_s, d1_e)
        direct_p1 = subprocess.run([*exec_base, "preview", "--manifest", str(manifest), "--profile", profile,
                                    "--run-id", "direct_d1", "--start", d1_s.isoformat(), "--end", d1_e.isoformat(),
                                    "--prev-cutoff", d0_e.isoformat(), "--parent-bundle", direct_s0["bundle_path"],
                                    "--parent-brief", direct_s0["brief_path"]], capture_output=True, text=True)
        self.assertEqual(direct_p1.returncode, 0, direct_p1.stderr + direct_p1.stdout[:300])
        direct_b1 = root / "direct_b1.md"
        direct_b1.write_text("https://x.com/alice/status/2\n", encoding="utf-8")
        direct_s1_proc = subprocess.run([*exec_base, "seal", "--manifest", str(manifest), "--profile", profile,
                                         "--run-id", "direct_d1", "--start", d1_s.isoformat(), "--end", d1_e.isoformat(),
                                         "--prev-cutoff", d0_e.isoformat(), "--parent-bundle", direct_s0["bundle_path"],
                                         "--parent-brief", direct_s0["brief_path"], "--brief", str(direct_b1)],
                                        capture_output=True, text=True)
        self.assertEqual(direct_s1_proc.returncode, 0, direct_s1_proc.stderr + direct_s1_proc.stdout[:300])
        direct_b1_doc = json.loads(Path(json.loads(direct_s1_proc.stdout)["bundle_path"]).read_bytes())
        self.assertEqual(direct_b1_doc["audit"]["sequence"], 2)
        bundle.validate(direct_b1_doc, profile=profile, environment="shadow")

        # 2) Confirmed Day 0 candidate
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "d0"])
        w0 = base / "runs/d0"
        self._stage_page(w0, "list", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._stage_page(w0, "counts/list", _hourly_buckets(d0_s, d0_e, [d0_s + dt.timedelta(hours=1)]), d0_s, d0_e)
        self._stage_page(w0, "site/main_search", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "d0", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        b0 = root / "b0.md"
        b0.write_text("https://x.com/alice/status/10\n", encoding="utf-8")
        s0 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "d0", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(b0),
        ])

        # 3) An explicit cutoff requires the actual parent bundle.
        d2_s = d0_e + DAY  # D2 skips D1!
        d2_e = d2_s + DAY
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "d2_missing_pb"])
        self._stage_page(base / "runs/d2_missing_pb", "list", [tweet(20, d2_s)], d2_s, d2_e)
        err_missing = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "d2_missing_pb", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(),
        ], ok=False)
        self.assertIn("verified --parent-bundle", err_missing)
        err_retired = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "d2_missing_pb", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", "first", "--parent-state", "retired.json",
        ], ok=False)
        self.assertIn("--parent-state retired", err_retired)

        # 5) P > T fails closed
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "p_gt_t"])
        self._stage_page(base / "runs/p_gt_t", "list", [tweet(10, d0_s)], d0_s, d0_e)
        err_gt = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "p_gt_t", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", (d0_e + dt.timedelta(hours=2)).isoformat(),
        ], ok=False)
        self.assertIn("cutoff regression", err_gt)

        # 6) Cross-day same-parent D0 -> D2 (skipping D1): list + gap + counts_list + counts_gap reconcile [D0, D2)
        #    while D1's non-list search samples remain undelivered and do NOT block advancing list cursor!
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "d2_from_d0"])
        w2 = base / "runs/d2_from_d0"
        t_d1 = d0_e + dt.timedelta(hours=5)
        t_d2 = d2_s + dt.timedelta(hours=5)
        self._stage_page(w2, "list", [tweet(20, t_d2)], d2_s, d2_e)
        self._stage_page(w2, "counts/list", _hourly_buckets(d2_s, d2_e, [t_d2]), d2_s, d2_e)
        self._stage_page(w2, "gap", [tweet(15, t_d1)], d0_e, d2_s)
        self._stage_page(w2, "counts/gap", _hourly_buckets(d0_e, d2_s, [t_d1]), d0_e, d2_s)
        self._stage_page(w2, "site/main_search", [tweet(20, t_d2)], d2_s, d2_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "d2_from_d0", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"],
        ])
        b2 = root / "b2_d2.md"
        b2.write_text("https://x.com/alice/status/20\nhttps://x.com/alice/status/15\n", encoding="utf-8")
        s2 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "d2_from_d0", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"], "--brief", str(b2),
        ])
        valid = bundle.validate(json.loads(Path(s2["bundle_path"]).read_bytes()))
        self.assertEqual(valid["audit"]["sequence"], 2)
        self.assertTrue(valid["coverage_detail"]["list_met"])

        bad = json.loads(Path(s2["bundle_path"]).read_bytes())
        bad["coverage_detail"]["tasks"][1]["buckets"][0]["expected"] = 999
        ver = bad.pop("verification")
        ver["body_sha256"] = bundle.digest(bad)
        ver["receipt_sha256"] = bundle.digest({k: v for k, v in ver.items() if k != "receipt_sha256"})
        bad["verification"] = ver
        with self.assertRaises(ValueError):
            bundle.validate(bad)

        # 7) Same-day guard rejects expanded uncovered gap range EVEN WITH SAME REASON LABEL ("slice_gap")!
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "sd_gap1"])
        wg1 = base / "runs/sd_gap1"
        self._stage_page(wg1, "list", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_s + dt.timedelta(hours=20))
        self._stage_page(wg1, "counts/list", _hourly_buckets(d0_s, d0_e, [d0_s + dt.timedelta(hours=1)]), d0_s, d0_e)
        self._stage_page(wg1, "site/main_search", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "sd_gap1", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        sg1 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "sd_gap1", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(b0),
        ])
        # Rerun on same day with LARGER slice_gap (missing 10h instead of 4h -> same reason "slice_gap"!)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "sd_gap_worse"])
        wg2 = base / "runs/sd_gap_worse"
        self._stage_page(wg2, "list", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_s + dt.timedelta(hours=14))
        self._stage_page(wg2, "counts/list", _hourly_buckets(d0_s, d0_e, [d0_s + dt.timedelta(hours=1)]), d0_s, d0_e)
        self._stage_page(wg2, "site/main_search", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "sd_gap_worse", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(),
            "--parent-bundle", sg1["bundle_path"], "--parent-brief", sg1["brief_path"],
        ])
        err_worse = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "sd_gap_worse", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(),
            "--parent-bundle", sg1["bundle_path"], "--parent-brief", sg1["brief_path"], "--brief", str(b0),
        ], ok=False)
        self.assertIn("uncovered range expanded", err_worse)

        # 8) Main list failure (valid_content=False) does NOT advance effective_cutoff
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "list_fail"])
        wf = base / "runs/list_fail"
        self._stage_page(wf, "list", [dict(tweet(99, d0_s), referenced_tweets=[{"type": "replied_to", "id": "1"}])],
                         d0_s, d0_e)
        self._stage_page(wf, "counts/list", _hourly_buckets(d0_s, d0_e, []), d0_s, d0_e)
        self._stage_page(wf, "site/main_search", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        pf_res = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "list_fail", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        self.assertIsNone(pf_res["effective_cutoff"])
        self.assertFalse(pf_res["list_explicit_empty"])

        # A parent with no usable list cutoff is still valid evidence for the next report.
        prior = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "list_fail", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(b0)])
        args = ["--run-id", "recover", "--start", d0_e.isoformat(), "--end", (d0_e + DAY).isoformat(),
                "--prev-cutoff", "unknown", "--parent-bundle", prior["bundle_path"]]
        self._run_cmd(exec_base, manifest, profile, "init-run", args[:2])
        self._stage_page(base / "runs/recover", "list", [tweet(10, d0_e)], d0_e, d0_e + DAY)
        self._run_cmd(exec_base, manifest, profile, "preview", args)
        out = self._run_cmd(exec_base, manifest, profile, "seal", [*args, "--brief", str(b0)])
        self.assertEqual(json.loads(Path(out["bundle_path"]).read_bytes())["audit"]["sequence"], 2)
        verified = self._run_cmd(exec_base, manifest, profile, "verify", [out["bundle_path"], "--brief", str(b0)])
        self.assertTrue(verified["citations_verified"])

    def test_v3_bundle_strict_validation_counterexamples(self):
        root, cfg, manifest, exec_base = self._setup_box(hourly=False)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d0_s = dt.datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        d0_e = d0_s + DAY
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "v3_valid"])
        w = base / "runs/v3_valid"
        self._stage_page(w, "list", [tweet(1, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._stage_page(w, "site/main_search", [tweet(1, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "v3_valid", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        br = root / "br.md"
        br.write_text("https://x.com/alice/status/1\n", encoding="utf-8")
        s = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "v3_valid", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(br),
        ])
        good = json.loads(Path(s["bundle_path"]).read_bytes())
        bundle.validate(good, profile=profile, environment="shadow")

        def resign(d):
            d = copy.deepcopy(d)
            ver = d.pop("verification")
            ver["body_sha256"] = bundle.digest(d)
            ver["receipt_sha256"] = bundle.digest({k: v for k, v in ver.items() if k != "receipt_sha256"})
            d["verification"] = ver
            return d

        index = Path(s["candidate_index_path"])
        idx = json.loads(index.read_bytes())
        idx["delivery_status"]["mac_received"] = True
        write(index, idx)
        self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "v3_valid", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(br),
        ], ok=False)

        bad_cases = [
            lambda d: d["audit"].update(parent_identity={"parent_sequence": 0, "parent_run_id": "phantom"}),
            lambda d: d["audit"]["choices"].update(by_ids=["99"]),
            lambda d: d["coverage_detail"]["tasks"][0].update(tail=True),
            lambda d: d["audit"]["pages"][0].update(path="gap/wrong_p1.json"),
            lambda d: d["audit"]["pages"][0].update(effective=[None, None]),
            lambda d: d["groups"][0].update(count=True),
            lambda d: d["coverage_detail"]["tasks"][0].update(ids=["99"]),
            lambda d: d["coverage_detail"]["tasks"][0].update(pages=0),
            lambda d: d["coverage_detail"]["tasks"][0]["target"].__setitem__(0, (d0_s - DAY).isoformat()),
            lambda d: d.__setitem__("bundle_version", 4),
            lambda d: d.__setitem__("bundle_version", True),
            lambda d: d.__setitem__("environment", "prod"),
            lambda d: d["audit"].__setitem__("sequence", True),
            lambda d: d["audit"]["pages"][0].__setitem__("path", "../escape.json"),
            lambda d: d["audit"]["pages"][0].__setitem__("raw", 99),
            lambda d: d["coverage_detail"].__setitem__("effective_cutoff", None),
            lambda d: d["coverage_detail"].__setitem__("source_queryable_days", {"list": True}),
            lambda d: d["coverage_detail"].__setitem__("queryable_horizon_days", 7),
            lambda d: d["verification"].__setitem__("checker_version", "xwire-2"),
        ]
        for mut in bad_cases:
            bad = copy.deepcopy(good)
            mut(bad)
            if bad["verification"].get("checker_version") == "xwire-3":
                bad = resign(bad)
            with self.assertRaises(ValueError):
                bundle.validate(bad, profile=profile, environment="shadow")

        # Duplicate JSON key & NaN rejected by loads
        with self.assertRaises(ValueError):
            bundle.loads('{"a": 1, "a": 2}')
        with self.assertRaises(ValueError):
            bundle.loads('{"a": NaN}')

    def test_direct_packs_legacy_fallback_and_retired_receiver_refusal(self):
        root, cfg, manifest, exec_base = self._setup_box(hourly=False)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d_s = dt.datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        d_e = d_s + DAY  # report_date = 2026-12-26 (BJ)

        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "direct_d26"])
        w = base / "runs/direct_d26"
        self._stage_page(w, "list", [tweet(1, d_s + dt.timedelta(hours=1))], d_s, d_e)
        self._stage_page(w, "site/main_search", [tweet(1, d_s + dt.timedelta(hours=1))], d_s, d_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "direct_d26", "--start", d_s.isoformat(), "--end", d_e.isoformat(), "--prev-cutoff", "first"
        ])
        br = root / "br26.md"
        br.write_text("https://x.com/alice/status/1\n", encoding="utf-8")
        s = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "direct_d26", "--start", d_s.isoformat(), "--end", d_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(br),
        ])
        cand_bundle = Path(s["bundle_path"])

        pack_dir = root / "data/grok-packs" / profile
        leg_dir = root / "wiki/tmp/grok-example_ai"
        pack_dir.mkdir(parents=True)
        leg_dir.mkdir(parents=True)
        delivered_pack = pack_dir / "2026-12-26.json"
        shutil.copy(cand_bundle, delivered_pack)
        # Valid legacy pack (2026-12-24) and same-name poison in legacy dir (2026-12-26)
        write(leg_dir / "2026-12-24.json", {
            "profile": profile, "report_date": "2026-12-24", "run_status": "complete",
            "tweets": [{"id": "88", "author_id": "202", "username": "pre_cut_user", "text": "ok"}],
        })
        write(leg_dir / "2026-12-26.json", {
            "profile": profile, "report_date": "2026-12-26", "run_status": "complete",
            "tweets": [{"id": "99", "author_id": "999", "username": "legacy_poison", "text": "poison"}],
        })

        prof = dict(name=profile, grok_pack_dir=pack_dir, legacy_grok_pack_dir=leg_dir)
        collect = daily.collect_authors_from_local_packs
        self.assertEqual(set(collect(profile=prof)), {"101", "202"})
        explicit = dict(profile=prof, include_default_packs=False, strict_extra=True)
        self.assertEqual(set(collect(**explicit, extra_files=[delivered_pack])), {"101"})
        plain = write(root / "extra/people.json", [{"id": "303", "username": "new_user"}])
        self.assertEqual(set(collect(**explicit, extra_files=[plain])), {"303"})
        for invalid in (cand_bundle, Path(s["candidate_index_path"]),
                        write(root / "index.json", json.loads(Path(s["candidate_index_path"]).read_bytes())),
                        write(root / "2026-12-25.json", json.loads(cand_bundle.read_bytes()))):
            with self.assertRaises(SystemExit):
                collect(**explicit, extra_files=[invalid])
        delivered_pack.chmod(0o600)
        write(delivered_pack, {"bundle_version": 3, "tweets": [{"author_id": "102", "username": "poison"}]})
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(set(collect(profile=prof)), {"202"})
        with self.assertRaises(SystemExit):
            collect(**explicit, extra_files=[delivered_pack])
        for directory in (pack_dir, leg_dir, plain.parent):
            marker = directory / ".xwire-managed.json"
            marker.symlink_to("missing")
            with self.assertRaisesRegex(SystemExit, "Retired receiver"):
                collect(profile=prof, extra_files=[plain])
            marker.unlink()
        raw = json.loads((root / "profile.yaml").read_bytes())
        raw["paths"]["managed_cutover_date"] = "2026-12-26"
        with self.assertRaisesRegex(config.ConfigError, "retired"):
            config.load_profile(profile_file=write(root / "retired.yaml", raw))

        (pack_dir / ".xwire-managed.json").touch()
        cache = root / "cache.json"
        with mock.patch.object(daily, "_collect_profile_inventory", return_value=([(profile, prof)], [])):
            with self.assertRaisesRegex(SystemExit, "Retired receiver"):
                daily.maybe_seed_local_authors(cache, profile=prof)
            with self.assertRaisesRegex(SystemExit, "Retired receiver"):
                daily.cmd_seed_authors(prof, mock.Mock(cache_file=cache, from_file=[], no_default_packs=False))
        self.assertFalse(cache.exists())

    def test_missing_referenced_tweet_error_does_not_trigger_partial(self):
        root, cfg, manifest, exec_base = self._setup_box(hourly=True)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d0_s = dt.datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
        d0_e = d0_s + DAY
        t1 = d0_s + dt.timedelta(hours=1)
        deleted_ref_err = {
            "resource_id": "1000000000000000099",
            "parameter": "referenced_tweets.id",
            "resource_type": "tweet",
            "section": "includes",
            "title": "Not Found Error",
            "value": "1000000000000000099",
            "detail": "Could not find tweet with referenced_tweets.id: [1000000000000000099].",
            "type": "https://api.twitter.com/2/problems/resource-not-found",
        }
        tw = dict(tweet(10, t1), referenced_tweets=[{"type": "quoted", "id": "1000000000000000099"}])
        fname = f"{d0_s:%Y%m%dT%H%M%SZ}_{d0_e:%Y%m%dT%H%M%SZ}_p1.json"

        # 1) Benign top-level deleted referenced tweet error on list page must NOT trigger errors_or_truncation
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "ref_missing"])
        wf = base / "runs/ref_missing"
        write(wf / "list" / fname, {
            "meta": {"result_count": 1, "start_time": d0_s.isoformat(), "end_time": d0_e.isoformat()},
            "data": [tw],
            "errors": [deleted_ref_err],
        })
        self._stage_page(wf, "counts/list", _hourly_buckets(d0_s, d0_e, [t1]), d0_s, d0_e)
        pf_ok = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "ref_missing", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        list_ok = next(t for t in pf_ok["tasks"] if t["tag"] == "list")
        self.assertNotIn("errors_or_truncation", list_ok.get("reasons", []))
        self.assertTrue(list_ok["met"])
        b_ref = root / "b_ref.md"
        b_ref.write_text("https://x.com/alice/status/10\n", encoding="utf-8")
        sealed_ok = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "ref_missing", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(b_ref),
        ])
        list_page = next(p for p in json.loads(Path(sealed_ok["bundle_path"]).read_bytes())["audit"]["pages"]
                         if p["task"] == "list")
        self.assertEqual(list_page["missing_ref_errors"], 1)

        # A missing expansion never excuses a mismatch in the main list itself.
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "ref_mismatch"])
        mismatch = base / "runs/ref_mismatch"
        write(mismatch / "list" / fname, json.loads((wf / "list" / fname).read_bytes()))
        self._stage_page(mismatch, "counts/list", _hourly_buckets(d0_s, d0_e, []), d0_s, d0_e)
        preview = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "ref_mismatch", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", "first",
        ])
        main = next(t for t in preview["tasks"] if t["tag"] == "list")
        self.assertEqual(main["reconciliation"], "mismatch")
        self.assertFalse(next(t for t in preview["tasks"] if t["tag"] == "counts_list")["met"])

        # 2) Mixed error (deleted ref + real error) must STILL fail closed
        mixed_err = {"title": "Rate Limit", "detail": "Too Many Requests",
                     "type": "https://api.twitter.com/2/problems/too-many-requests"}
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "ref_mixed"])
        wm = base / "runs/ref_mixed"
        write(wm / "list" / fname, {
            "meta": {"result_count": 1, "start_time": d0_s.isoformat(), "end_time": d0_e.isoformat()},
            "data": [tw],
            "errors": [deleted_ref_err, mixed_err],
        })
        self._stage_page(wm, "counts/list", _hourly_buckets(d0_s, d0_e, [t1]), d0_s, d0_e)
        self._stage_page(wm, "site/main_search", [tw], d0_s, d0_e)
        pf_bad = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "ref_mixed", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        list_bad = next(t for t in pf_bad["tasks"] if t["tag"] == "list")
        self.assertIn("errors_or_truncation", list_bad.get("reasons", []))
        self.assertFalse(list_bad["met"])

        # 3) meta.errors with deleted_ref_err shape must STILL fail closed
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "ref_meta_err"])
        wmeta = base / "runs/ref_meta_err"
        self._stage_page(wmeta, "list", [tw], d0_s, d0_e, errors=[deleted_ref_err])
        self._stage_page(wmeta, "counts/list", _hourly_buckets(d0_s, d0_e, [t1]), d0_s, d0_e)
        self._stage_page(wmeta, "site/main_search", [tw], d0_s, d0_e)
        pf_meta = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "ref_meta_err", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(), "--prev-cutoff", "first"
        ])
        list_meta = next(t for t in pf_meta["tasks"] if t["tag"] == "list")
        self.assertIn("errors_or_truncation", list_meta.get("reasons", []))
        self.assertFalse(list_meta["met"])


if __name__ == "__main__":
    unittest.main()

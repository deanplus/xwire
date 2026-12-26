"""Batch 2 acceptance tests: v3 bundle contract, candidate seal, continuation, gap lifecycle, and consumers."""
from __future__ import annotations

import contextlib
import copy
import datetime as dt
import hashlib
import io
import json
import os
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
from test_box_v2 import make_parent_state, tweet, write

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
        exec_base = [*launch, "--offline", "--exec-process"]
        manifest = Path(cfg["grok_box"]["manifest_box_target_path"])
        return root, cfg, manifest, exec_base

    def _run_cmd(self, exec_base, manifest, profile, action, extra, *, ok=True):
        if "first" in extra and "--parent-state" not in extra:
            initial = make_parent_state(manifest.parent.parent.parent / "initial.json", profile=profile, revision=0)
            extra = [*extra, "--parent-state", str(initial)]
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

        # Confirmed parent state after Day 1; check delivery flags don't alter data_state_sha256
        ps1_path = make_parent_state(root / "ps1.json", profile=profile, revision=1,
                                     bundle_path=cand1_bundle, brief_path=cand1_brief)
        ps1_obj = json.loads(ps1_path.read_bytes())
        sha_before = bundle.compute_data_state_sha256(ps1_obj)
        ps1_obj["managed_dates"][ps1_obj["last_confirmed"]["report_date"]]["wiki_delivery_confirmed"] = True
        self.assertEqual(bundle.compute_data_state_sha256(ps1_obj), sha_before)

        # A rolling window overlaps the prior hole without changing the confirmed cursor.
        d2_s = d1_s + dt.timedelta(hours=12)
        d2_e = d2_s + DAY
        ps1_gap_path = ps1_path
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
            "--parent-state", str(ps1_gap_path), "--parent-bundle", str(cand1_bundle),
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
            "--parent-state", str(ps1_gap_path), "--parent-bundle", str(cand1_bundle),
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
            "--parent-state", str(ps1_gap_path), "--parent-bundle", str(cand1_bundle),
            "--parent-brief", str(cand1_brief),
        ])
        self.assertTrue(any(g["source_family"] == "list" and g["status"] == "active" for g in p2b["active_gaps"]))

        # Path A (New echoed evidence closes the rechecked_unverified interval!)
        ps2_unver = make_parent_state(
            root / "ps2_unver.json",
            profile=profile,
            revision=2,
            bundle_path=Path(s2["bundle_path"]),
            brief_path=Path(s2["brief_path"]),
        )
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "day3_echo_close"])
        w3 = base / "runs/day3_echo_close"
        self._stage_page(w3, "list", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        self._stage_page(w3, "counts/list", _hourly_buckets(d2_s, d2_e, [t2, tg]), d2_s, d2_e, echoed=True)
        self._stage_page(w3, "site/main_search", [tweet(201, t2), tweet(150, tg)], d2_s, d2_e, echoed=True)
        p3 = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "day3_echo_close", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d2_e.isoformat(),
            "--parent-state", str(ps2_unver), "--parent-bundle", s2["bundle_path"],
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
        ps_old = make_parent_state(
            root / "ps_old.json",
            profile=profile,
            revision=2,
            effective_cutoff=d2_e.isoformat(),
            report_date=d2_e.astimezone(bundle.BJ).date().isoformat(),
            summary_only=True,
            active_gaps=d2_doc["coverage_detail"]["active_gaps"],
        )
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
            "--prev-cutoff", d2_e.isoformat(), "--parent-state", str(ps_old),
        ])
        self.assertEqual(p9_unver["plan_status"], "met")
        self.assertEqual(p9_unver["expired_gaps"], [])
        self.assertEqual(len(p9_unver["active_gaps"]), 3)
        self.assertTrue(all(g["status"] == "horizon_unverified" for g in p9_unver["active_gaps"]))
        self.assertEqual(p9_unver["history_status"], "unverified_only")
        self.assertTrue(any(w["kind"] == "horizon_unverified" for w in p9_unver["history_warnings"]))
        self.assertTrue(any(w["kind"] == "expired_summary_only" for w in p9_unver["history_warnings"]))

        # Path B2 (Explicit verified 7d horizon): intervals beyond verified 7d expire to compacted
        # expired_gaps (recoverable=False), never falsely complete, never locking plan_status!
        root_v, cfg_v, manifest_v, exec_v = self._setup_box(
            hourly=True,
            source_queryable_days={"list": 7, "counts": 7, "site:main_search": 7},
        )
        base_v = root_v / "shadow" / cfg_v["profile"]
        ps_old_v = make_parent_state(
            root_v / "ps_old_v.json",
            profile=cfg_v["profile"],
            revision=2,
            effective_cutoff=d2_e.isoformat(),
            report_date=d2_e.astimezone(bundle.BJ).date().isoformat(),
            summary_only=True,
            active_gaps=d2_doc["coverage_detail"]["active_gaps"],
        )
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
            "--prev-cutoff", d2_e.isoformat(), "--parent-state", str(ps_old_v),
        ])
        self.assertEqual(p9["plan_status"], "met")
        self.assertEqual(p9["active_gaps"], [])
        self.assertEqual(len(p9["expired_gaps"]), 3)
        self.assertFalse(p9["expired_gaps"][0]["recoverable"])
        self.assertEqual(p9["history_status"], "expired_warnings")
        self.assertTrue(any(w["kind"] == "expired_summary_only" for w in p9["history_warnings"]))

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
                active, *_ = bundle.carry_v3(**args, parent_state=None, tasks=[],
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
        active, *_ = bundle.carry_v3(**args, parent_state={"active_gaps": [old]}, tasks=[gap, counts],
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
        pol_sha = manifest_doc["contract_sha256"]
        self.assertEqual(manifest_doc["collection_contract"]["source_queryable_days"], sqd)

        end = dt.datetime(2026, 12, 30, 0, 30, tzinfo=UTC)
        start = end - DAY
        prev = end - 8 * DAY  # 8 days old -> summary_only=True (>7d BJ retention), yet inside list=10d horizon!
        site_gap_5d = [
            (end - 5 * DAY).isoformat(),
            (end - 4 * DAY).isoformat(),
        ]
        # Inherited horizon_unverified list gap at [end-9d, end-8d): inside newly verified list=10d -> restored active!
        list_gap_9d = [
            (end - 9 * DAY).isoformat(),
            (end - 8 * DAY).isoformat(),
        ]
        ps = make_parent_state(
            root / "ps_multi.json",
            profile=profile,
            revision=2,
            effective_cutoff=prev.isoformat(),
            report_date=prev.astimezone(bundle.BJ).date().isoformat(),
            summary_only=True,
            active_gaps=[
                {
                    "source_family": "site:main_search",
                    "source": "main_search",
                    "query": cfg["grok_box"]["search_groups"][0]["query"],
                    "policy_sha256": pol_sha,
                    "reason": "missing",
                    "interval": site_gap_5d,
                    "status": "active",
                    "recheck_count": 0,
                },
                {
                    "source_family": "list",
                    "source": "gap",
                    "query": cfg["source_identity"]["list_query"],
                    "policy_sha256": pol_sha,
                    "reason": "unverified_queryable_horizon",
                    "interval": list_gap_9d,
                    "status": "horizon_unverified",
                    "recheck_count": 0,
                    "unverified_reason": "queryable_horizon_unverified",
                },
            ],
        )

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
            "--prev-cutoff", prev.isoformat(), "--parent-state", str(ps),
        ])
        self.assertEqual(p["plan_status"], "met", [(t["tag"], t["reasons"]) for t in p["tasks"]])
        br = root / "multi_brief.md"
        br.write_text("# Multi\n- https://x.com/Alice/status/701\n", encoding="utf-8")
        s = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "multi_horizon", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev.isoformat(), "--parent-state", str(ps), "--brief", str(br),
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
        # site:main_search 5d gap expired (<7d BJ retention, >3d verified) + counts [end-8d, end-4d) expired (>4d verified)
        exp_fams = {g["source_family"]: g for g in detail["expired_gaps"]}
        self.assertEqual(set(exp_fams), {"site:main_search", "counts"})
        self.assertEqual(exp_fams["counts"]["earliest_utc"], prev.isoformat())
        self.assertEqual(exp_fams["counts"]["latest_utc"], (end - 4 * DAY).isoformat())
        # list 9d gap was inside list=10d -> NOT expired, restored to active!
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

        # A candidate cannot authorize its own finite capability claims.
        with self.assertRaises(ValueError):
            bundle.reconcile_cross_day_continuation(json.loads(ps.read_bytes()), doc, require_hourly=True)
        # Cross-day continuation passes with matching sqd and rejects mismatched sqd
        rec = bundle.reconcile_cross_day_continuation(
            json.loads(ps.read_bytes()), doc, require_hourly=True, source_queryable_days=sqd
        )
        self.assertTrue(rec["reconciled"])
        with self.assertRaises(ValueError):
            bundle.reconcile_cross_day_continuation(
                json.loads(ps.read_bytes()), doc, require_hourly=True,
                source_queryable_days={"list": 7, "counts": 7, "site:main_search": 7},
            )

        # counts=1d with prev=end-3d -> gap runs [end-3d, start), NO counts_gap task, gap.reconciliation=horizon_expired
        sqd2 = {"list": 7, "counts": 1, "site:main_search": None}
        r2, c2, m2, ex2 = self._setup_box(hourly=True, source_queryable_days=sqd2)
        b2 = r2 / "shadow" / c2["profile"]
        prev2 = end - 3 * DAY
        ps2_in = make_parent_state(
            r2 / "ps2_base.json", profile=c2["profile"], revision=0
        )
        self._run_cmd(ex2, m2, c2["profile"], "init-run", ["--run-id", "p_d0"])
        self._stage_page(b2 / "runs/p_d0", "list", [tweet(710, prev2 - dt.timedelta(hours=1))], prev2 - DAY, prev2)
        self._stage_page(b2 / "runs/p_d0", "counts/list", _hourly_buckets(prev2 - DAY, prev2, [prev2 - dt.timedelta(hours=1)]), prev2 - DAY, prev2)
        self._stage_page(b2 / "runs/p_d0", "site/main_search", [tweet(710, prev2 - dt.timedelta(hours=1))], prev2 - DAY, prev2)
        self._run_cmd(ex2, m2, c2["profile"], "preview", [
            "--run-id", "p_d0", "--start", (prev2 - DAY).isoformat(), "--end", prev2.isoformat(),
            "--prev-cutoff", "first", "--parent-state", str(ps2_in),
        ])
        br0 = r2 / "br0.md"
        br0.write_text("# D0\n- https://x.com/Alice/status/710\n", encoding="utf-8")
        s0 = self._run_cmd(ex2, m2, c2["profile"], "seal", [
            "--run-id", "p_d0", "--start", (prev2 - DAY).isoformat(), "--end", prev2.isoformat(),
            "--prev-cutoff", "first", "--parent-state", str(ps2_in), "--brief", str(br0),
        ])
        ps2 = make_parent_state(r2 / "ps2.json", profile=c2["profile"], bundle_path=s0["bundle_path"], brief_path=s0["brief_path"])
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
            "--prev-cutoff", prev2.isoformat(), "--parent-state", str(ps2),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"],
        ])
        br2 = r2 / "br2.md"
        br2.write_text("# D3\n- https://x.com/Alice/status/711\n", encoding="utf-8")
        s2 = self._run_cmd(ex2, m2, c2["profile"], "seal", [
            "--run-id", "counts_1d", "--start", start.isoformat(), "--end", end.isoformat(),
            "--prev-cutoff", prev2.isoformat(), "--parent-state", str(ps2),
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

        # 1) Explicit RFC3339 prev_cutoff without --parent-state fails closed (even if exports/ has files!)
        (base / "exports").mkdir(parents=True, exist_ok=True)
        (base / "exports/stale.json").write_text('{"report_date":"2026-12-25"}', encoding="utf-8")
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "no_parent"])
        self._stage_page(base / "runs/no_parent", "list", [tweet(1, d0_s)], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "no_parent", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_s.isoformat(),
        ], ok=False)

        # 1b) Direct mode (without --parent-state): --prev-cutoff first succeeds directly, and
        #     direct --parent-bundle (+ --parent-brief) continuation succeeds without --parent-state.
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
        ps0 = make_parent_state(root / "ps0.json", profile=profile, revision=1,
                                bundle_path=Path(s0["bundle_path"]), brief_path=Path(s0["brief_path"]))

        # 3) In-retention non-summary parent missing --parent-bundle fails closed ("期内缺件")
        d2_s = d0_e + DAY  # D2 skips D1!
        d2_e = d2_s + DAY
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "d2_missing_pb"])
        self._stage_page(base / "runs/d2_missing_pb", "list", [tweet(20, d2_s)], d2_s, d2_e)
        err_missing = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "d2_missing_pb", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps0),
        ], ok=False)
        self.assertIn("missing --parent-bundle", err_missing)

        # 4) summary_only=True forbids same-day replacement!
        ps0_sum = make_parent_state(root / "ps0_sum.json", profile=profile, revision=1,
                                    effective_cutoff=d0_e.isoformat(), report_date="2026-12-21", summary_only=True)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "sameday_sum"])
        self._stage_page(base / "runs/sameday_sum", "list", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        err_sum = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "sameday_sum", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps0_sum),
        ], ok=False)
        self.assertIn("summary_only", err_sum)

        # 5) P > T fails closed
        ps_future = make_parent_state(root / "ps_future.json", profile=profile, revision=1,
                                      effective_cutoff=(d0_e + dt.timedelta(hours=2)).isoformat(),
                                      report_date="2026-12-21", summary_only=True)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "p_gt_t"])
        self._stage_page(base / "runs/p_gt_t", "list", [tweet(10, d0_s)], d0_s, d0_e)
        err_gt = self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "p_gt_t", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", (d0_e + dt.timedelta(hours=2)).isoformat(), "--parent-state", str(ps_future),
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
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps0),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"],
        ])
        b2 = root / "b2_d2.md"
        b2.write_text("https://x.com/alice/status/20\nhttps://x.com/alice/status/15\n", encoding="utf-8")
        s2 = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "d2_from_d0", "--start", d2_s.isoformat(), "--end", d2_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps0),
            "--parent-bundle", s0["bundle_path"], "--parent-brief", s0["brief_path"], "--brief", str(b2),
        ])
        rec = bundle.reconcile_cross_day_continuation(
            json.loads(ps0.read_bytes()),
            json.loads(Path(s2["bundle_path"]).read_bytes()),
            require_hourly=True,
        )
        self.assertTrue(rec["reconciled"])
        self.assertEqual(rec["undelivered_intermediate_dates"], ["2026-12-22"])
        self.assertIsNotNone(rec["non_list_intermediate_note"])

        bad = json.loads(Path(s2["bundle_path"]).read_bytes())
        bad["coverage_detail"]["tasks"][1]["buckets"][0]["expected"] = 999
        ver = bad.pop("verification")
        ver["body_sha256"] = bundle.digest(bad)
        ver["receipt_sha256"] = bundle.digest({k: v for k, v in ver.items() if k != "receipt_sha256"})
        bad["verification"] = ver
        with self.assertRaises(ValueError):
            bundle.reconcile_cross_day_continuation(json.loads(ps0.read_bytes()), bad, require_hourly=True)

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
        ps_g1 = make_parent_state(root / "ps_g1.json", profile=profile, revision=1,
                                  bundle_path=Path(sg1["bundle_path"]), brief_path=Path(sg1["brief_path"]))
        # Rerun on same day with LARGER slice_gap (missing 10h instead of 4h -> same reason "slice_gap"!)
        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "sd_gap_worse"])
        wg2 = base / "runs/sd_gap_worse"
        self._stage_page(wg2, "list", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_s + dt.timedelta(hours=14))
        self._stage_page(wg2, "counts/list", _hourly_buckets(d0_s, d0_e, [d0_s + dt.timedelta(hours=1)]), d0_s, d0_e)
        self._stage_page(wg2, "site/main_search", [tweet(10, d0_s + dt.timedelta(hours=1))], d0_s, d0_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "sd_gap_worse", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps_g1),
            "--parent-bundle", sg1["bundle_path"], "--parent-brief", sg1["brief_path"],
        ])
        err_worse = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "sd_gap_worse", "--start", d0_s.isoformat(), "--end", d0_e.isoformat(),
            "--prev-cutoff", d0_e.isoformat(), "--parent-state", str(ps_g1),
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
            lambda d: d["audit"]["parent_identity"].update(parent_sequence=0, parent_run_id="phantom"),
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

    def test_consumer_managed_gating_prewarm_seed_authors_and_no_bypass(self):
        root, cfg, manifest, exec_base = self._setup_box(hourly=False)
        profile = cfg["profile"]
        base = root / "shadow" / profile
        d_s = dt.datetime(2026, 12, 25, 0, 0, tzinfo=UTC)
        d_e = d_s + DAY  # report_date = 2026-12-26 (BJ)
        today_bj = dt.date(2026, 12, 26)

        self._run_cmd(exec_base, manifest, profile, "init-run", ["--run-id", "managed_d26"])
        w = base / "runs/managed_d26"
        self._stage_page(w, "list", [tweet(1, d_s + dt.timedelta(hours=1))], d_s, d_e)
        self._stage_page(w, "site/main_search", [tweet(1, d_s + dt.timedelta(hours=1))], d_s, d_e)
        self._run_cmd(exec_base, manifest, profile, "preview", [
            "--run-id", "managed_d26", "--start", d_s.isoformat(), "--end", d_e.isoformat(), "--prev-cutoff", "first"
        ])
        br = root / "br26.md"
        br.write_text("https://x.com/alice/status/1\n", encoding="utf-8")
        s = self._run_cmd(exec_base, manifest, profile, "seal", [
            "--run-id", "managed_d26", "--start", d_s.isoformat(), "--end", d_e.isoformat(),
            "--prev-cutoff", "first", "--brief", str(br),
        ])
        cand_bundle = Path(s["bundle_path"])
        cand_brief = Path(s["brief_path"])

        pack_dir = root / "data/grok-packs" / profile
        leg_dir = root / "wiki/tmp/grok-example_ai"
        pack_dir.mkdir(parents=True)
        leg_dir.mkdir(parents=True)
        delivered_pack = pack_dir / "2026-12-26.json"
        shutil.copy(cand_bundle, delivered_pack)
        # Pre-cutover legacy valid pack (2026-12-24) and same-name poison in legacy dir (2026-12-26)
        write(leg_dir / "2026-12-24.json", {
            "profile": profile, "report_date": "2026-12-24", "run_status": "complete",
            "tweets": [{"id": "88", "author_id": "202", "username": "pre_cut_user", "text": "ok"}],
        })
        write(leg_dir / "2026-12-26.json", {
            "profile": profile, "report_date": "2026-12-26", "run_status": "complete",
            "tweets": [{"id": "99", "author_id": "999", "username": "legacy_poison", "text": "poison"}],
        })

        state_file = root / "data/box-receiver/shadow/example_ai/state.json"
        make_parent_state(state_file, profile=profile, revision=1,
                          bundle_path=delivered_pack, brief_path=cand_brief)
        # Add cutover_date to state.json and recompute digest
        st_obj = json.loads(state_file.read_bytes())
        st_obj["cutover_date"] = "2026-12-26"
        st_obj["data_parent_identity"]["data_state_sha256"] = bundle.compute_data_state_sha256(st_obj)
        write(state_file, st_obj)

        prof_cfg = {
            "name": profile,
            "grok_pack_dir": pack_dir,
            "legacy_grok_pack_dir": leg_dir,
            "managed_cutover_date": "2026-12-26",
            "managed_environment": "shadow",
            "managed_state_file": state_file,
        }

        # 1) Confirmed managed pack + pre-cutover legacy pack BOTH imported; poison legacy 2026-12-26 ignored!
        with contextlib.redirect_stderr(io.StringIO()):
            authors = daily.collect_authors_from_local_packs(
                profile=prof_cfg, data_root=root / "data", today_bj=today_bj
            )
        self.assertEqual(set(authors), {"101", "202"})
        self.assertNotIn("999", authors)

        # 2) pack_delivery_confirmed=False -> managed date rejected AND legacy fallback blocked!
        st_unconf = copy.deepcopy(st_obj)
        st_unconf["managed_dates"]["2026-12-26"]["pack_delivery_confirmed"] = False
        write(state_file, st_unconf)
        with contextlib.redirect_stderr(io.StringIO()):
            authors_unconf = daily.collect_authors_from_local_packs(
                profile=prof_cfg, data_root=root / "data", today_bj=today_bj
            )
        self.assertEqual(set(authors_unconf), {"202"})  # only pre-cutover 2026-12-24!

        errors = []
        with contextlib.redirect_stderr(io.StringIO()):
            daily.collect_authors_from_local_packs(profile=prof_cfg, data_root=root / "data",
                                                   today_bj=today_bj, managed_errors=errors)
        self.assertTrue(errors)
        # 3) Expired outside 7-day BJ retention window -> rejected!
        write(state_file, st_obj)
        with contextlib.redirect_stderr(io.StringIO()):
            authors_exp = daily.collect_authors_from_local_packs(
                profile=prof_cfg, data_root=root / "data", today_bj=dt.date(2027, 1, 5)
            )
        self.assertEqual(set(authors_exp), {"202"})

        # 4) Missing state.json -> managed chain halted, NO legacy fallback even if pack_dir is missing 2026-12-26!
        state_file.unlink()
        delivered_pack.unlink()
        with contextlib.redirect_stderr(io.StringIO()):
            authors_nostate = daily.collect_authors_from_local_packs(
                profile=prof_cfg, data_root=root / "data", today_bj=today_bj
            )
        self.assertEqual(authors_nostate, {})

        # 5) Managed marker (.xwire-managed.json) without config -> halted, no bypass!
        write(pack_dir / ".xwire-managed.json", {"managed": True, "profile": profile, "cutover_date": "2026-12-26"})
        unconf_cfg = {"name": profile, "grok_pack_dir": pack_dir, "legacy_grok_pack_dir": leg_dir}
        with contextlib.redirect_stderr(io.StringIO()):
            authors_marker = daily.collect_authors_from_local_packs(
                profile=unconf_cfg, data_root=root / "data", today_bj=today_bj
            )
        self.assertEqual(authors_marker, {})
        (pack_dir / ".xwire-managed.json").unlink()

        # 6) seed-authors --from-file cannot bypass with uncommitted candidate OR unconfirmed v3 bundle,
        #    while plain non-pack JSON input works!
        write(state_file, st_obj)
        shutil.copy(cand_bundle, delivered_pack)
        cache_path = root / "author_cache.json"
        # Uncommitted candidate path rejected (strict_extra -> SystemExit, cache untouched!)
        with self.assertRaises(SystemExit):
            daily.collect_authors_from_local_packs(
                extra_files=[cand_bundle], strict_extra=True, profile=prof_cfg,
                include_default_packs=False, today_bj=today_bj,
            )
        self.assertFalse(cache_path.exists())
        # Confirmed delivered v3 pack via --from-file passes!
        ok_from = daily.collect_authors_from_local_packs(
            extra_files=[delivered_pack], strict_extra=True, profile=prof_cfg,
            include_default_packs=False, today_bj=today_bj,
        )
        self.assertEqual(set(ok_from), {"101"})
        renamed = write(root / "2026-12-24.json", json.loads((leg_dir / "2026-12-26.json").read_bytes()))
        with self.assertRaises(SystemExit):
            daily.collect_authors_from_local_packs(
                extra_files=[renamed], strict_extra=True, extra_profiles=[prof_cfg],
                include_default_packs=False, today_bj=today_bj,
            )
        # Plain non-pack JSON via --from-file preserved!
        plain_json = write(root / "plain_authors.json", {"tweets": [{"id": "7", "author_id": "707", "username": "plain_u"}]})
        ok_plain = daily.collect_authors_from_local_packs(
            extra_files=[plain_json], strict_extra=True, profile=prof_cfg,
            include_default_packs=False, today_bj=today_bj,
        )
        self.assertEqual(set(ok_plain), {"707"})
        # Tampered delivered pack (hash mismatch vs state.json) rejected even via --from-file!
        tampered = root / "tampered_v3.json"
        tampered.write_bytes(delivered_pack.read_bytes() + b"\n")
        with self.assertRaises(SystemExit):
            daily.collect_authors_from_local_packs(
                extra_files=[tampered], strict_extra=True, profile=prof_cfg,
                include_default_packs=False, today_bj=today_bj,
            )
        # Auto-prewarm maybe_seed_local_authors writes ONLY confirmed authors; diagnostic verify never writes cache
        with mock.patch.object(daily, "DATA_ROOT", root / "data"), \
             mock.patch.object(daily, "_EXPLICIT_WIKI_ROOT", None), \
             mock.patch.object(daily, "_now_bj", return_value=dt.datetime(2026, 12, 26, 9, 0, tzinfo=daily.TZ_BJ)), \
             mock.patch.object(daily, "_collect_profile_inventory", return_value=([(profile, prof_cfg)], {})), \
             contextlib.redirect_stderr(io.StringIO()):
            seeded = daily.maybe_seed_local_authors(cache_path, enabled=True, profile=prof_cfg)
        self.assertEqual(set(seeded), {"101", "202"})

        # 7) Unmanaged direct mode (no managed_state_file, no .xwire-managed.json):
        #    accepts verified dated v3 packs directly, rejects candidate.json index & tampered v3 packs.
        unmanaged_dir = root / "data/grok-packs-direct" / profile
        unmanaged_dir.mkdir(parents=True)
        shutil.copy(cand_bundle, unmanaged_dir / "2026-12-26.json")
        shutil.copy(Path(s["candidate_index_path"]), unmanaged_dir / "candidate.json")
        tampered_direct = json.loads(cand_bundle.read_bytes())
        tampered_direct["tweets"][0]["text"] = "tampered"
        write(unmanaged_dir / "2026-12-25.json", tampered_direct)
        direct_cfg = {"name": profile, "grok_pack_dir": unmanaged_dir}
        with contextlib.redirect_stderr(io.StringIO()):
            direct_authors = daily.collect_authors_from_local_packs(
                profile=direct_cfg, data_root=root / "data", today_bj=today_bj
            )
        self.assertEqual(set(direct_authors), {"101"})
        with self.assertRaises(SystemExit):
            daily.collect_authors_from_local_packs(
                extra_files=[Path(s["candidate_index_path"])], strict_extra=True,
                profile=direct_cfg, include_default_packs=False, today_bj=today_bj,
            )


if __name__ == "__main__":
    unittest.main()

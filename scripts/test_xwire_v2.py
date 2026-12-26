"""Offline regression scenarios for the v2 collection and evidence contract."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import xurl_daily as daily
import xurl_fx
import xwire_bundle as bundle

ROOT = Path(__file__).resolve().parents[1]


class V2Safety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_contract_block_separates_payment_and_publication(self):
        root = self.root
        old = daily.PROFILES.copy()
        self.addCleanup(lambda: (daily.PROFILES.clear(), daily.PROFILES.update(old)))
        daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
        roster = root / "roster.json"
        roster.write_text(json.dumps(dict(profile="ai", list_id="1000000000000000001",
            roster_completeness="complete_snapshot", handles=["alice", "bob", "carol"])))
        now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=daily.TZ_BJ)
        tweet = dict(id="1", author_id="2", text="free", created_at="2026-12-22T12:00:00Z",
                     provider="fxtwitter", public_metrics={"like_count": 99})
        with mock.patch.object(daily, "_now_bj", return_value=now), \
             mock.patch.object(daily, "resolve_xurl_bin", return_value="offline"), \
             mock.patch.object(daily, "_call_xurl", side_effect=AssertionError("paid")), \
             mock.patch.object(xurl_fx, "fetch_handle_timelines") as scan, \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            for case in ("mixed", "auto", "empty", "failed", "prior", "cap"):
                out = root / case
                mixed = case in ("mixed", "cap")
                scan.return_value = dict(tweets=[] if case in ("empty", "failed") else [tweet],
                    succeeded_handles=[] if case == "failed" else ["alice"], authors={},
                    contract_error_handles=["bob"], failed_handles=["carol"] if mixed else [],
                    truncated_handles=[], errors={}, rate_limited=False)
                argv = ["--profile", "ai", "collect", "--list-backend", "fx-hybrid",
                        "--roster-file", str(roster), "--no-seed-local", "--out-dir", str(out),
                        "--cache-file", str(root / "cache.json"), "--app", "fixture",
                        "--mode", "full" if mixed else "list-only", "--prev-cutoff",
                        "2026-12-22 06:00:00" if mixed else "2026-12-22 08:00:00",
                        "--resolve-authors", "all" if mixed else "auto" if case == "auto" else "none"]
                if mixed:
                    argv += ["--extra-query", "example", "--fx-max-fallback-handles", "0" if case == "cap" else "1"]
                manifest = out / "manifest.json"
                if case == "prior":
                    daily.main(argv + ["--cutoff", "2026-12-23 08:00:00"])
                    prior = manifest.read_bytes()
                with self.assertRaises(SystemExit) as exit_info:
                    daily.main(argv + ["--cutoff", "2026-12-23 08:01:00" if case == "prior" else "2026-12-23 08:00:00"])
                self.assertEqual(exit_info.exception.code, 1)
                if case == "prior":
                    self.assertEqual(manifest.read_bytes(), prior)
                else:
                    self.assertFalse(manifest.exists())
                diag = json.loads((out / ("last_failed_run.json" if case == "failed" else "manifest.partial.json")).read_text())
                self.assertTrue(diag["fx_hybrid"]["paid_blocked"])
                self.assertEqual(diag["cost"]["total_calls"], 0)
                self.assertFalse((out / "cost_ledger.jsonl").exists())
                if mixed:
                    self.assertEqual(diag["fx_hybrid"]["skipped_fallback_handles"], ["carol"])
                    skipped = [g for g in diag["groups"] if g["tag"] != "ai_list_main"]
                    self.assertTrue({"extra_01", "ai_list_gap"} <= {g["tag"] for g in skipped})
                    self.assertEqual({g["status"] for g in skipped},
                                     {"skipped_fx_fallback_cap" if case == "cap" else "skipped_fx_contract"})

    def test_pack_reader_and_conflicts(self):
        root = self.root
        old = root / "old"
        old.mkdir()
        cfg = dict(name="ai", grok_pack_dir=root, legacy_grok_pack_dir=old)
        row = dict(id="1", author_id="2", username="alice", text="text",
                   sources=["list"], origins=[dict(source="list", page_sha256="b"*64)], created_at_utc="2026-12-25T05:00:00Z")
        doc = dict(bundle_version=2, profile="ai", collector="grok-box", report_date="2026-12-26",
                   cutoff_bj="2026-12-26T08:00:00+08:00", window_start_bj="2026-12-25T08:00:00+08:00",
                   prev_cutoff_bj=None, merged_unique_tweets=1, run_status="partial",
                   groups=[{"tag": "list"}], coverage=dict(status="partial", incomplete_groups=[]),
                   coverage_detail=dict(version=2, plan_status="met", tasks=[dict(tag="list", met=True, reasons=[])]),
                   audit=dict(run_id="sample", contract_sha256="a"*64, pages=[{"sha256":"b"*64, "task":"list"}, {"sha256":"c"*64, "task":"gap"}]),
                   tweets=[row], evidence_tweets=[dict(row, id="3", author_id="4", username="bob", sources=["gap"],
                       origins=[dict(source="gap", page_sha256="c"*64)],
                       created_at_utc="2026-12-24T05:00:00Z")])
        receipt = dict(body_sha256=bundle.digest(doc), brief_sha256="b"*64, checker_version="xwire-2",
                       citations_verified=True, total_status_links=1, unique_status_ids=1)
        doc["verification"] = dict(receipt, receipt_sha256=bundle.digest(receipt))
        target = root / "2026-12-26.json"
        target.write_text(json.dumps(doc))
        fake = json.dumps({"tweets": [dict(row, author_id="5")]})
        for name in ("2026-12-26.partial.json", "2026-02-30.json", "temp.json"):
            (root / name).write_text(fake)
        (root / "2026-12-24.json").symlink_to(root / "temp.json")
        (old / target.name).write_text(fake)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(set(daily.collect_authors_from_local_packs(profile=cfg)), {"2"})
            for changed in (dict(doc, bundle_version=3), dict(doc, verification={}), dict(doc, profile="crypto"),
                            dict(doc, tweets=[]), dict(doc, report_date="2026-12-25")):
                target.write_text(json.dumps(changed))
                self.assertEqual(daily.collect_authors_from_local_packs(profile=cfg), {})
        brief = root / "test.md"
        brief.write_text("https://x.com/alice/status/1")
        for conflict in (
            [row, dict(row, username="bob")],
            [row, dict(row, author_id="7")],
            [row, dict(row, id="9", username="bob")],
            {"includes": {"users": [{"id": "2", "username": "bob"}]},
             "data": [{"id": "1", "text": "text", "author": {"id": "2", "username": "alice"}}]},
        ):
            target.write_text(json.dumps(conflict))
            proc = subprocess.run([sys.executable, str(ROOT / "box_tools/v2/check_authors.py"),
                                   str(brief), str(target)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)
            self.assertTrue(json.loads(proc.stdout)["mismatches"])

        # Non-string fields in v2 bundle must raise ValueError (not TypeError).
        for bad_doc in (
            dict(doc, audit=dict(doc["audit"], run_id=123)),
            dict(doc, tweets=[dict(row, id=123)]),
        ):
            with self.assertRaises(ValueError):
                bundle.validate(bad_doc)

        # Unnamed profile dict must still load legacy packs without profile mismatch.
        legacy_dir = root / "legacy_unnamed"
        legacy_dir.mkdir()
        (legacy_dir / "2026-12-26.json").write_text(json.dumps({"profile": "ai", "tweets": [row]}))
        self.assertEqual(
            set(daily.collect_authors_from_local_packs(profile={"grok_pack_dir": legacy_dir})),
            {"2"},
        )

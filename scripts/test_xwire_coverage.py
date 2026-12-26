"""End-to-end offline checks for immutable xurl plans and isolated shadow screening."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import xurl_daily as daily
import xwire_coverage as plans
import xwire_shadow as shadow


class V2Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = self.root = Path(tmp.name)
        old = daily.PROFILES.copy()
        self.addCleanup(lambda: (daily.PROFILES.clear(), daily.PROFILES.update(old)))
        daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
        self.cfg = daily.PROFILES["ai"]
        self.out = root / "run"
        self.opts = ["--out-dir", str(self.out), "--cache-file", str(root / "cache"), "--no-seed-local"]
        self.at = dt.datetime(2026, 12, 23, 8, 1, tzinfo=daily.TZ_BJ)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.log = io.StringIO()
        for ctx in (mock.patch.object(daily.xurl_credits, "probe", return_value=dict(
                        at=daily.xurl_credits._utc(), total_balance="20", prepaid_balance="20", free_balance="0")),
                    mock.patch.object(daily, "DEFAULT_SHARED_CACHE", root/"data/cache.json"),
                    mock.patch.object(daily, "_now_bj", return_value=self.at),
                    mock.patch.object(daily, "resolve_xurl_bin", return_value="offline"),
                    contextlib.redirect_stdout(self.log), contextlib.redirect_stderr(self.log)):
            self.stack.enter_context(ctx)
        self.request = self.stack.enter_context(mock.patch.object(daily, "run_xurl"))
        self.request.return_value = dict(data=[dict(id="1", author_id="2", text="test",
                                                    created_at="2026-12-22T12:00:00Z")],
                                         meta=dict(result_count=1, next_token="more"))

    def fetch(self, mode):
        daily.main(["--profile", "ai", "fetch", "--mode", mode, "--cutoff", "2026-12-23 08:00:00",
                    "--list-max-pages", "1", "--resolve-authors", "none", "--no-fx", *self.opts])
        return json.loads((self.out/"manifest.json").read_bytes())

    def test_sample_tail_and_immutable_plan(self):
        m = self.fetch("search-only")
        self.assertEqual(m["run_status"], "partial")
        self.assertEqual(m["coverage_detail"]["plan_status"], "met")
        self.assertTrue(all(t["tail"] for t in m["coverage_detail"]["tasks"]))
        self.request.side_effect = AssertionError("no network")
        self.cfg["search_groups"] = []
        daily.main(["--profile", "ai", "merge", *self.opts])
        m2 = json.loads((self.out/"manifest.json").read_bytes())
        self.assertEqual(m2["coverage_detail"], m["coverage_detail"])
        self.assertEqual(m2["collection_plan_sha256"], m["collection_plan_sha256"])
        self.assertEqual(m2["fetch_baseline_id"], m["run_id"])
        baseline = self.out/"runs"/(m["run_id"]+"_manifest.json")
        saved = baseline.read_bytes()
        baseline.unlink()
        with self.assertRaises(plans.BaselineError):
            daily.main(["--profile", "ai", "merge", *self.opts])
        baseline.write_bytes(saved)
        changed = dict(m2, collection_plan=dict(m2["collection_plan"], tasks=[]))
        (self.out/"manifest.json").write_text(json.dumps(changed))
        with self.assertRaises(plans.BaselineError):
            daily.main(["--profile", "ai", "collect", "--offline-only", "--date", "2026-12-23", *self.opts])

    def test_list_tail_and_errors(self):
        m = self.fetch("list-only")
        self.assertEqual(m["coverage_detail"]["plan_status"], "partial")
        p = m["collection_plan"]
        task = dict(p["tasks"][0], kind="sample")
        detail = plans.assess(dict(p, tasks=[task]), [dict(m["groups"][0], partial_errors_count=1)], {})
        self.assertEqual(detail["plan_status"], "partial")
        self.assertIn("clipped", plans.assess(dict(p, target_start="earlier"), m["groups"], {})["gaps"])

    def test_empty_not_partial(self):
        self.request.return_value = dict(meta=dict(result_count=0))
        m = self.fetch("list-only")
        self.assertEqual(m["run_status"], "empty")
        daily.main(["--profile", "ai", "collect", "--offline-only", "--date", "2026-12-23", *self.opts])
        self.assertNotIn("partial snapshot", self.log.getvalue())
        self.assertIn("Plan: met", (self.out/"digest.md").read_text())

    def test_shadow_never_calls_paid_or_hides_failures(self):
        cfg = self.cfg
        roster = cfg["roster_file"] = self.root / "members.json"
        doc = dict(profile="ai", list_id=cfg["list_id"], source="fixture", pagination_exhausted=True,
                   count=1, members=[dict(id="2", handle="alice")], exported_at="2026-12-20T00:00:00Z")
        review = dict(profile="ai", endpoint=True, identity=True, replies=True, retweets=True,
                      long_text=True, pinned=True, pagination=True, evidence="fixture only")
        roster.write_text(json.dumps(dict(doc, roster_completeness="partial_seed")))
        with self.assertRaises(ValueError):
            shadow.freeze(cfg, roster, ["alice"], 70, review)
        roster.write_text(json.dumps(dict(doc, roster_completeness="complete_snapshot")))
        with self.assertRaises(ValueError):
            shadow.freeze(cfg, roster, ["alice"], 70, dict(review, endpoint=False))
        policy = shadow.freeze(cfg, roster, ["alice"], 70, review)
        policy["frozen_at"] = "2026-12-21T00:00:00Z"
        self.request.return_value["meta"].pop("next_token")
        self.fetch("list-only")
        self.request.side_effect = AssertionError("paid")
        base = shadow.official(self.out, policy)
        self.assertEqual(base["ids"], {"1":"2"})
        sample = dict(tweets=[], succeeded_handles=[], failed_handles=["alice"], truncated_handles=[],
                      contract_error_handles=[], rate_limited=True, errors={"alice":"rate_limited"})
        fail = shadow.compare(policy, base, sample, 91)
        self.assertIn("critical_miss", fail["faults"])
        self.assertEqual(fail["fallback_gross_upper"], 1.0)
        sample.update(tweets=[dict(id=str(n), author_id="2", username="alice") for n in range(80)],
                      succeeded_handles=["alice"], failed_handles=[], rate_limited=False, errors={},
                      handle_evidence={"alice": dict(asserted_authors=[("2", "alice")])})
        base["ids"] = {str(n):"2" for n in range(80)}
        ok = shadow.compare(policy, base, sample, 30)
        days = [dict(ok, date=f"2026-12-{i:02d}") for i in range(1, 8)]
        self.assertTrue(shadow.screen(policy, days)["candidate_for_controlled_trial"])
        self.assertFalse(shadow.screen(policy, days + [fail])["candidate_for_controlled_trial"])
        self.assertIsNone(shadow.screen(policy, [])["actual_savings"])

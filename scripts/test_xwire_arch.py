#!/usr/bin/env python3
"""Comprehensive offline acceptance tests for xwire Stage A + Stage C architecture.

Covers:
  - B1: Strict YAML loader (duplicate keys, NaN/inf/bool, reserve>budget, path escape, production fail-fast)
  - B2: Deterministic prompt rendering, physical xurl isolation, Rule Coverage Gate, Box drift detection
  - B3: Independent billing-root registry Fail-Closed invariant & register-billing-root CLI
  - B4: migrate-author-cache priority merge (users_api > entity_url > fxtwitter > grok_pack) & zero-valid guard
  - B5: box_tools/{process_x_pages,check_links,check_authors}.py offline verification
  - Stage C: xurl_fx.fetch_handle_timelines (window, reply/RT, truncation, 429 circuit breaker) &
             xurl_daily.py --list-backend fx-hybrid (0-cost free path + failed/truncated xurl fallback batching)
"""

from __future__ import annotations

import argparse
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
import threading
import unittest
from unittest import mock

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
BOX_TOOLS_DIR = REPO_ROOT / "box_tools"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import render_prompt
import xurl_credits
import xurl_daily
import xurl_fx
import xwire_config

_X_SCHEME = "https://" + "x.com"


class TestXwireConfigB1(unittest.TestCase):
    def test_example_yaml_loads_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            loaded = xwire_config.load_profile(
                profile_file=REPO_ROOT / "profiles" / "example.yaml",
                project_root=REPO_ROOT,
                data_root_arg=Path(tmp) / "data",
                wiki_root_arg=Path(tmp) / "wiki",
            )
            self.assertEqual(loaded["profile"], "example_ai")
            self.assertEqual(loaded["source_identity"]["list_id"], "1000000000000000001")
            xdict = xwire_config.to_xurl_profile_dict(loaded)
            self.assertEqual(xdict["name"], "example_ai")
            self.assertEqual(xdict["list_id"], "1000000000000000001")

    def test_duplicate_yaml_key_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "dup.yaml"
            bad.write_text("schema_version: 1\nschema_version: 2\n", encoding="utf-8")
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.load_yaml_strict(bad)

    def test_nan_inf_bool_negative_and_reserve_gt_budget_rejected(self) -> None:
        for bad_val in (float("nan"), float("inf"), float("-inf"), True, False, -0.01):
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.validate_finite_nonneg(bad_val, "budget")

        example_raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
        bad_doc = copy.deepcopy(example_raw)
        bad_doc["xurl"]["default_budget_usd"] = 1.0
        bad_doc["xurl"]["search_reserve_usd"] = 1.5
        with self.assertRaises(xwire_config.ConfigError):
            xwire_config.validate_profile(bad_doc, project_root=REPO_ROOT)

    def test_path_escape_rejected(self) -> None:
        example_raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
        bad_doc = copy.deepcopy(example_raw)
        bad_doc["paths"]["roster_file"] = "../../etc/passwd"
        with self.assertRaises(xwire_config.ConfigError):
            xwire_config.validate_profile(bad_doc, project_root=REPO_ROOT)

    def test_production_missing_profile_fails_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.load_profile(name="nonexistent_profile_xyz", project_root=Path(tmp))


class TestPromptRenderB2(unittest.TestCase):
    def test_deterministic_build_and_xurl_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "build"
            loaded = xwire_config.load_profile(
                profile_file=REPO_ROOT / "profiles" / "example.yaml",
                project_root=REPO_ROOT,
                data_root_arg=Path(tmp) / "data",
                wiki_root_arg=Path(tmp) / "wiki",
            )
            r1 = render_prompt.render_profile(
                loaded,
                project_root=REPO_ROOT,
                out_dir=out_dir,
            )
            p1_path = out_dir / "grok-bot-example_ai.md"
            p1_bytes = p1_path.read_bytes()
            h1 = hashlib.sha256(p1_bytes).hexdigest()

            r2 = render_prompt.render_profile(
                loaded,
                project_root=REPO_ROOT,
                out_dir=out_dir,
            )
            p2_bytes = (out_dir / "grok-bot-example_ai.md").read_bytes()
            h2 = hashlib.sha256(p2_bytes).hexdigest()

            self.assertEqual(h1, h2)
            text = p1_bytes.decode("utf-8")
            self.assertIn("LOCKED / READ-ONLY", text)
            self.assertIn("Part A", text)
            self.assertIn("Part B", text)
            # Physical isolation: xurl-only config keys must not leak into Grok Box prompt
            self.assertNotIn("default_budget_usd", text)
            self.assertNotIn("search_reserve_usd", text)
            self.assertNotIn("gap_max_pages", text)

            # Box drift detection
            sync_dir = Path(tmp) / "sync_state"
            sync_dir.mkdir()
            (sync_dir / "example_ai.json").write_text(
                json.dumps({"last_verified_box_sha256": h1, "last_verified_box_text": text}),
                encoding="utf-8",
            )
            drift_ok = render_prompt.check_box_drift(
                profile="example_ai",
                current_box_text=text,
                sync_state_dir=sync_dir,
            )
            self.assertFalse(drift_ok["drift_detected"], drift_ok)

            # Mutate prompt and verify drift is caught
            drift_bad = render_prompt.check_box_drift(
                profile="example_ai",
                current_box_text=text + "\n<!-- drift -->\n",
                sync_state_dir=sync_dir,
            )
            self.assertTrue(drift_bad["drift_detected"], drift_bad)


class TestBillingRootRegistryB3(unittest.TestCase):
    def test_fail_closed_billing_root_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            data_a = Path(tmp) / "data_a"
            data_b = Path(tmp) / "data_b"
            proj.mkdir()
            data_a.mkdir()
            data_b.mkdir()

            # Unregistered app must fail closed when require_registered=True
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.verify_billing_root(
                    "prod_app", data_a, project_root=proj, require_registered=True
                )

            # Register app -> data_a
            reg = xwire_config.register_billing_root("prod_app", data_a, project_root=proj)
            self.assertEqual(Path(reg["canonical_data_root"]).resolve(), data_a.resolve())

            # Matching root passes
            xwire_config.verify_billing_root(
                "prod_app", data_a, project_root=proj, require_registered=True
            )

            # Mismatched root fails closed
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.verify_billing_root(
                    "prod_app", data_b, project_root=proj, require_registered=True
                )

            # Rebinding without force fails closed
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.register_billing_root("prod_app", data_b, project_root=proj, force=False)

            # Rebinding with force=True succeeds
            xwire_config.register_billing_root("prod_app", data_b, project_root=proj, force=True)
            xwire_config.verify_billing_root(
                "prod_app", data_b, project_root=proj, require_registered=True
            )


class TestMigrateAuthorCacheB4(unittest.TestCase):
    def test_migrate_priority_and_zero_valid_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src1 = root / "legacy1.json"
            src2 = root / "legacy2.json"
            target = root / "shared" / "author_cache.json"

            src1.write_text(
                json.dumps(
                    {
                        "1001": {"username": "low_src", "source": "grok_pack", "updated_at": "2026-12-20T00:00:00+08:00"},
                        "1002": {"username": "older_fx", "source": "fxtwitter", "updated_at": "2026-12-19T00:00:00+08:00"},
                    }
                ),
                encoding="utf-8",
            )
            src2.write_text(
                json.dumps(
                    {
                        "1001": {"username": "high_api", "source": "users_api", "updated_at": "2026-12-18T00:00:00+08:00"},
                        "1002": {"username": "newer_fx", "source": "fxtwitter", "updated_at": "2026-12-21T00:00:00+08:00"},
                    }
                ),
                encoding="utf-8",
            )

            # Dry run must not create target
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                xurl_daily.main([
                    "migrate-author-cache",
                    "--from", str(src1),
                    "--from", str(src2),
                    "--to", str(target),
                    "--dry-run",
                ])
            self.assertFalse(target.exists())

            # Real migration merges by priority + updated_at
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                xurl_daily.main([
                    "migrate-author-cache",
                    "--from", str(src1),
                    "--from", str(src2),
                    "--to", str(target),
                ])
            merged = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(merged["1001"]["username"], "high_api")
            self.assertEqual(merged["1002"]["username"], "newer_fx")

            # Non-empty source with 0 valid entries must exit non-zero
            bad_src = root / "bad.json"
            bad_src.write_text(json.dumps({"not_numeric": {"username": "bad!!!"}}), encoding="utf-8")
            with self.assertRaises(SystemExit) as cm:
                xurl_daily.main([
                    "migrate-author-cache",
                    "--from", str(bad_src),
                    "--to", str(target),
                ])
            self.assertNotEqual(cm.exception.code, 0)


class TestBoxToolsB5(unittest.TestCase):
    def test_process_check_links_and_check_authors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / "page1.json"
            page.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "90001",
                                "author_id": "555",
                                "author": {"username": "example_lab_1"},
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Major release announcement for xwire",
                                "public_metrics": {"like_count": 120, "retweet_count": 30, "bookmark_count": 40},
                            },
                            {
                                "id": "90002",
                                "author": {"username": "heavy_poster"},
                                "created_at": "2026-12-22T06:00:00Z",
                                "text": "Low engagement noise post",
                                "public_metrics": {"like_count": 2, "retweet_count": 0, "bookmark_count": 1},
                            },
                            {
                                "id": "90003",
                                "author": {"username": "example_lab_1"},
                                "created_at": "2026-12-22T07:00:00Z",
                                "text": "RT @someone: excluded retweet",
                                "public_metrics": {"like_count": 500},
                            },
                            {
                                "id": "90004",
                                "author": {"username": "example_lab_1"},
                                "created_at": "2026-12-21T23:59:59Z",
                                "text": "Out of window post",
                                "public_metrics": {"like_count": 500},
                            },
                        ],
                        "includes": {"users": [{"id": "555", "username": "example_lab_1"}]},
                    }
                ),
                encoding="utf-8",
            )
            assets_dir = root / "assets"
            assets_dir.mkdir()
            page_in_assets = assets_dir / "list_p1.json"
            page_in_assets.write_text(page.read_text(encoding="utf-8"), encoding="utf-8")
            out_dir_box = root / "box_out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--list", str(page_in_assets),
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--heavy-authors", "heavy_poster",
                    "--out", str(out_dir_box),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertTrue(bundle.exists())
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            tweets_list = bdoc.get("tweets") or bdoc.get("items") or []
            ids = [t["id"] for t in tweets_list]
            self.assertEqual(set(ids), {"90001", "90002"})
            self.assertTrue((out_dir_box / "posts.json").is_file() or any(out_dir_box.iterdir()))

            # check_links.py: <brief.md> <assets_dir>
            good_md = root / "good.md"
            good_md.write_text(f"See {_X_SCHEME}/example_lab_1/status/90001\n", encoding="utf-8")
            p_ok = subprocess.run(
                [sys.executable, str(BOX_TOOLS_DIR / "check_links.py"), str(good_md), str(assets_dir)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)

            bad_md = root / "bad.md"
            bad_md.write_text(f"Fabricated {_X_SCHEME}/example_lab_1/status/999999999\n", encoding="utf-8")
            p_bad = subprocess.run(
                [sys.executable, str(BOX_TOOLS_DIR / "check_links.py"), str(bad_md), str(assets_dir)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_bad.returncode, 0)

            # check_authors.py: <brief.md> <assets_dir>
            p_auth_ok = subprocess.run(
                [sys.executable, str(BOX_TOOLS_DIR / "check_authors.py"), str(good_md), str(assets_dir)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_auth_ok.returncode, 0, p_auth_ok.stdout + p_auth_ok.stderr)

            wrong_author_md = root / "wrong_author.md"
            wrong_author_md.write_text(f"Wrong {_X_SCHEME}/someone_else/status/90001\n", encoding="utf-8")
            p_auth_bad = subprocess.run(
                [sys.executable, str(BOX_TOOLS_DIR / "check_authors.py"), str(wrong_author_md), str(assets_dir)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(p_auth_bad.returncode, 0)


class TestStageCFxHybrid(unittest.TestCase):
    def test_fetch_handle_timelines_window_truncation_and_429_breaker(self) -> None:
        start_dt = dt.datetime(2026, 12, 22, 0, 0, 0, tzinfo=dt.timezone.utc)
        end_dt = dt.datetime(2026, 12, 23, 0, 0, 0, tzinfo=dt.timezone.utc)

        # 1. Normal + truncated + reply/RT exclusion
        def fake_req(endpoint, deadline, stopped, **kwargs):
            if endpoint == "user/alice/tweets":
                return {
                    "code": 200,
                    "tweets": [
                        {"id": "101", "text": "in window", "created_at": "2026-12-22T12:00:00Z", "author": {"id": "1", "screen_name": "alice"}, "likes": 10},
                        {"id": "102", "text": "RT @bob: skip me", "created_at": "2026-12-22T11:00:00Z", "author": {"id": "1", "screen_name": "alice"}},
                        {"id": "103", "text": "reply skip", "replying_to": "bob", "created_at": "2026-12-22T10:00:00Z", "author": {"id": "1", "screen_name": "alice"}},
                        {"id": "104", "text": "older than window", "created_at": "2026-12-21T20:00:00Z", "author": {"id": "1", "screen_name": "alice"}},
                    ],
                }, None
            if endpoint == "user/bob/tweets":
                # Oldest tweet is still >= start_dt -> must be marked truncated!
                return {
                    "code": 200,
                    "tweets": [
                        {"id": "201", "text": "very active poster", "created_at": "2026-12-22T22:00:00Z", "author": {"id": "2", "screen_name": "bob"}, "likes": 50},
                    ],
                }, None
            return None, "http_404"

        res = xurl_fx.fetch_handle_timelines(
            ["alice", "bob", "missing_user"],
            start_dt=start_dt,
            end_dt=end_dt,
            max_workers=2,
            request_fn=fake_req,
        )
        self.assertEqual([t["id"] for t in res["tweets"]], ["101", "201"])
        self.assertEqual(res["succeeded_handles"], ["alice", "bob"])
        self.assertEqual(res["truncated_handles"], ["bob"])
        self.assertEqual(res["failed_handles"], ["missing_user"])
        self.assertFalse(res["rate_limited"])

        # 2. 429 Circuit Breaker stops remaining requests immediately
        calls = []
        lock = threading.Lock()

        def fake_429(endpoint, deadline, stopped, **kwargs):
            with lock:
                calls.append(endpoint)
            stopped.set()
            return None, "rate_limited"

        res_429 = xurl_fx.fetch_handle_timelines(
            [f"user_{i}" for i in range(12)],
            start_dt=start_dt,
            end_dt=end_dt,
            max_workers=1,
            request_fn=fake_429,
        )
        self.assertTrue(res_429["rate_limited"])
        self.assertEqual(len(calls), 1, f"Circuit breaker should stop after 1st 429, got {len(calls)}")
        self.assertEqual(len(res_429["failed_handles"]), 12)

    def test_cmd_fetch_fx_hybrid_zero_cost_and_fallback_batching(self) -> None:
        now = dt.datetime(2026, 12, 23, 8, 0, 0, tzinfo=xurl_daily.TZ_BJ)
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        xurl_daily.use_fixture_profiles()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster = root / "roster.json"
            roster.write_text(json.dumps({"handles": ["alice", "bob", "charlie"]}), encoding="utf-8")

            # Case A: 100% free success -> 0 paid xurl calls, $0.00 cost
            out_free = root / "free_run"
            mock_fx_ok = {
                "tweets": [
                    {
                        "id": "50001",
                        "text": "Free tweet from alice",
                        "created_at": "2026-12-22T12:00:00.000Z",
                        "author_id": "101",
                        "username": "alice",
                        "public_metrics": {"like_count": 42, "retweet_count": 5, "reply_count": 1, "quote_count": 0, "bookmark_count": 10, "impression_count": 1000},
                    }
                ],
                "authors": {"101": {"username": "alice", "source": "fxtwitter", "updated_at": "2026-12-23T00:00:00Z"}},
                "succeeded_handles": ["alice", "bob", "charlie"],
                "failed_handles": [],
                "truncated_handles": [],
                "errors": {},
                "rate_limited": False,
                "total_handles": 3,
            }
            xurl_calls = []

            def fail_if_called(path, **kwargs):
                xurl_calls.append(path)
                return {"data": [], "meta": {"result_count": 0}}

            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=mock_fx_ok), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=fail_if_called), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto", "fetch",
                    "--mode", "list-only",
                    "--list-backend", "fx-hybrid",
                    "--roster-file", str(roster),
                    "--cutoff", "2026-12-23 08:00:00",
                    "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_free),
                    "--cache-file", str(root / "c1.json"),
                    "--no-seed-local",
                    "--resolve-authors", "none",
                ])

            self.assertEqual(xurl_calls, [], "100% free fx-hybrid run must make 0 paid xurl calls")
            manifest = json.loads((out_free / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["list_backend"], "fx-hybrid")
            self.assertEqual(manifest["merged_unique_tweets"], 1)
            self.assertEqual(manifest["cost"]["est_cost_dedup_usd"], 0.0)
            self.assertEqual(manifest["fx_hybrid"]["fallback_batches"], 0)

            # Case B: failed + truncated handles batched into paid xurl fallback and merged with free tweets
            out_fb = root / "fb_run"
            mock_fx_partial = {
                "tweets": [
                    {
                        "id": "50001",
                        "text": "Free tweet from alice",
                        "created_at": "2026-12-22T12:00:00.000Z",
                        "author_id": "101",
                        "username": "alice",
                        "public_metrics": {"like_count": 42, "retweet_count": 5, "reply_count": 1, "quote_count": 0, "bookmark_count": 10, "impression_count": 1000},
                    }
                ],
                "authors": {"101": {"username": "alice", "source": "fxtwitter", "updated_at": "2026-12-23T00:00:00Z"}},
                "succeeded_handles": ["alice", "bob"],
                "failed_handles": ["charlie"],
                "truncated_handles": ["bob"],
                "errors": {"charlie": "http_404"},
                "rate_limited": False,
                "total_handles": 3,
            }
            fb_paths = []

            def fake_xurl_fb(path, **kwargs):
                fb_paths.append(path)
                return {
                    "data": [
                        {
                            "id": "50002",
                            "text": "Fallback tweet from charlie",
                            "created_at": "2026-12-22T15:00:00Z",
                            "author_id": "103",
                        }
                    ],
                    "meta": {"result_count": 1},
                }

            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_credits, "probe", return_value={"at": xurl_credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=mock_fx_partial), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=fake_xurl_fb), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto", "fetch",
                    "--mode", "list-only",
                    "--list-backend", "fx-hybrid",
                    "--roster-file", str(roster),
                    "--cutoff", "2026-12-23 08:00:00",
                    "--prev-cutoff", "2026-12-22 08:00:00",
                    "--app", "demo",
                    "--out-dir", str(out_fb),
                    "--cache-file", str(root / "c2.json"),
                    "--no-seed-local",
                    "--no-fx",
                    "--resolve-authors", "none",
                ])

            self.assertEqual(len(fb_paths), 1, fb_paths)
            self.assertIn("charlie", fb_paths[0])
            self.assertIn("bob", fb_paths[0])
            self.assertNotIn("alice", fb_paths[0])
            manifest_fb = json.loads((out_fb / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_fb["merged_unique_tweets"], 2)
            self.assertEqual(manifest_fb["fx_hybrid"]["fallback_batches"], 1)
            self.assertEqual(manifest_fb["fx_hybrid"]["failed_handles"], ["charlie"])
            self.assertEqual(manifest_fb["fx_hybrid"]["truncated_handles"], ["bob"])


class TestRound1ReviewFixes(unittest.TestCase):
    """Regression tests for all 6 Round-1 review blockers + 2 code optimizations."""

    def test_blocker1_cross_profile_budget_unregistered_unset_and_no_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            other_root = root / "other_data"
            data_root.mkdir()
            other_root.mkdir()

            # Register app 'prod' to data_root
            xwire_config.register_billing_root("prod", data_root, project_root=root)

            # 1) Even when XURL_APP_UTC_BUDGET_USD is unset, mismatched data_root must fail closed
            #    AND XWIRE_SKIP_BILLING_REGISTRY_TEST=1 must have zero effect.
            other_ledger_path = other_root / "ai-daily-xurl" / "2026-12-24" / "cost_ledger.jsonl"
            other_ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                    mock.patch.object(xurl_daily, "DATA_ROOT", other_root), \
                    mock.patch.dict(
                        os.environ,
                        {"XURL_APP_UTC_BUDGET_USD": "", "XWIRE_SKIP_BILLING_REGISTRY_TEST": "1"},
                    ):
                lg_bad = xurl_daily.CostLedger(other_ledger_path)
                with self.assertRaises(SystemExit) as cm_bad:
                    lg_bad.reserve(tag="t", endpoint="/2/users", query=None, reserved_usd=0.01, app="prod")
                self.assertIn("Billing root registry", str(cm_bad.exception))

            # 2) Cross-profile aggregation even when PROFILES only holds 'ai' in memory
            #    while 'crypto' ledger lives on disk under data_root.
            crypto_ledger_path = data_root / "crypto-daily-xurl" / "2026-12-24" / "cost_ledger.jsonl"
            crypto_ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                    mock.patch.object(xurl_daily, "DATA_ROOT", data_root), \
                    mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": ""}):
                xurl_daily.CostLedger(crypto_ledger_path).record(
                    tag="bot_main",
                    endpoint="/2/tweets/search/recent",
                    query="list:123",
                    post_ids=[str(i) for i in range(1, 21)],  # 20 * 0.005 = $0.10
                    user_ids=[],
                    app="prod",
                )
            ai_ledger_path = data_root / "ai-daily-xurl" / "2026-12-24" / "cost_ledger.jsonl"
            ai_ledger_path.parent.mkdir(parents=True, exist_ok=True)

            orig_profiles = dict(xurl_daily.PROFILES)
            try:
                xurl_daily.use_fixture_profiles(data_root=data_root, wiki_root=root)
                xurl_daily.PROFILES.pop("crypto", None)  # Only 'ai' loaded in memory!
                with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                        mock.patch.object(xurl_daily, "DATA_ROOT", data_root), \
                        mock.patch.object(
                            xurl_daily, "DEFAULT_SHARED_CACHE", data_root / "xurl-daily" / "author_cache.json"
                        ), \
                        mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "0.10"}):
                    lg_ai = xurl_daily.CostLedger(ai_ledger_path)
                    with self.assertRaises(xurl_daily.SharedBudgetCapError) as cm_cap:
                        lg_ai.reserve(tag="t", endpoint="/2/users", query=None, reserved_usd=0.01, app="prod")
                    self.assertIn("cap reached", str(cm_cap.exception))
            finally:
                xurl_daily.PROFILES.clear()
                xurl_daily.PROFILES.update(orig_profiles)

    def test_blocker2_fx_hybrid_clean_rerun_and_fallback_failure_preservation(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            roster = root / "roster.json"
            roster.write_text(json.dumps({"handles": ["alice", "bob"]}), encoding="utf-8")
            out_dir = root / "out"
            now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)

            def _run_fetch(fx_res, xurl_side_effect=None, cutoff="2026-12-23 08:00:00", prev_cutoff="2026-12-22 08:00:00"):
                with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                        mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                        mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                        mock.patch.object(
                            xurl_credits,
                            "probe",
                            return_value={
                                "at": xurl_credits._utc(),
                                "total_balance": "20.00",
                                "prepaid_balance": "20.00",
                                "free_balance": "0.00",
                            },
                        ), \
                        mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_res), \
                        mock.patch.object(
                            xurl_daily,
                            "_call_xurl",
                            side_effect=xurl_side_effect or AssertionError("unexpected paid X call"),
                        ), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    xurl_daily.main([
                        "--profile", "crypto", "fetch",
                        "--mode", "list-only",
                        "--list-backend", "fx-hybrid",
                        "--roster-file", str(roster),
                        "--cutoff", cutoff,
                        "--prev-cutoff", prev_cutoff,
                        "--app", "demo",
                        "--out-dir", str(out_dir),
                        "--cache-file", str(root / "c.json"),
                        "--no-seed-local",
                        "--no-fx",
                        "--resolve-authors", "none",
                    ])

            fx_clean_1 = {
                "tweets": [{"id": "60001", "text": "t1", "created_at": "2026-12-22T12:00:00Z", "author_id": "101"}],
                "authors": {},
                "succeeded_handles": ["alice", "bob"],
                "failed_handles": [],
                "contract_error_handles": [],
                "truncated_handles": [],
                "rate_limited": False,
                "errors": {},
            }
            _run_fetch(fx_clean_1, cutoff="2026-12-23 08:00:00", prev_cutoff="2026-12-22 08:00:00")
            m1 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m1["run_status"], "complete")

            # Clean all-free rerun must publish normally (NOT degraded_rerun)
            fx_clean_2 = {
                "tweets": [
                    {"id": "60001", "text": "t1", "created_at": "2026-12-22T12:00:00Z", "author_id": "101"},
                    {"id": "60002", "text": "t2", "created_at": "2026-12-22T13:00:00Z", "author_id": "102"},
                ],
                "authors": {},
                "succeeded_handles": ["alice", "bob"],
                "failed_handles": [],
                "contract_error_handles": [],
                "truncated_handles": [],
                "rate_limited": False,
                "errors": {},
            }
            _run_fetch(fx_clean_2, cutoff="2026-12-23 08:01:00", prev_cutoff="2026-12-22 08:01:00")
            m2 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m2["run_status"], "complete")
            self.assertEqual(m2["merged_unique_tweets"], 2)
            self.assertIsNotNone(m2["fx_hybrid"]["roster_sha256"])

            # Paid fallback failure after free tweets obtained: must NOT abort as zero queries;
            # must protect prior manifest AND preserve new free tweets in *.partial.json.
            fx_with_fb = {
                "tweets": [{"id": "60003", "text": "t3", "created_at": "2026-12-22T14:00:00Z", "author_id": "101"}],
                "authors": {},
                "succeeded_handles": ["alice"],
                "failed_handles": ["bob"],
                "contract_error_handles": [],
                "truncated_handles": [],
                "rate_limited": False,
                "errors": {"bob": "http_500"},
            }
            with self.assertRaises(SystemExit) as cm:
                _run_fetch(
                    fx_with_fb,
                    xurl_side_effect=RuntimeError("HTTP 429 rate limited"),
                    cutoff="2026-12-23 08:02:00",
                    prev_cutoff="2026-12-22 08:02:00",
                )
            self.assertEqual(cm.exception.code, 1)
            # Prior published manifest untouched
            self.assertEqual(json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))["merged_unique_tweets"], 2)
            # New free tweets preserved in tweets_merged.partial.json
            partial_tweets = json.loads((out_dir / "tweets_merged.partial.json").read_text(encoding="utf-8"))
            self.assertEqual([t["id"] for t in partial_tweets], ["60003"])
            self.assertFalse((out_dir / "last_failed_run.json").exists())

    def test_blocker3_fx_contract_error_fail_closed_no_paid_fallback(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        start_dt = dt.datetime(2026, 12, 22, 8, 0, tzinfo=xurl_daily.TZ_BJ)
        end_dt = dt.datetime(2026, 12, 23, 8, 0, tzinfo=xurl_daily.TZ_BJ)
        bad_payload = {
            "tweets": [
                {"id": "70001", "text": "broken date", "created_at": "NOT-A-VALID-DATE", "author": {"id": "1", "screen_name": "alice"}}
            ]
        }
        with self.assertRaises(ValueError) as cm:
            xurl_fx.parse_handle_timeline(bad_payload, handle="alice", start_dt=start_dt, end_dt=end_dt)
        self.assertIn("contract_malformed_items", str(cm.exception))

        # fetch_handle_timelines must place alice in contract_error_handles, NOT failed_handles
        res = xurl_fx.fetch_handle_timelines(
            ["alice"],
            start_dt=start_dt,
            end_dt=end_dt,
            max_workers=1,
            request_fn=lambda *a, **kw: (bad_payload, None),
        )
        self.assertEqual(res["contract_error_handles"], ["alice"])
        self.assertEqual(res["failed_handles"], [])
        self.assertEqual(res["succeeded_handles"], [])

        # cmd_fetch must NOT route contract_error_handles to paid X API fallback
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            roster = root / "roster.json"
            roster.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")
            out_dir = root / "out"
            now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(
                        xurl_credits,
                        "probe",
                        return_value={"at": xurl_credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"},
                    ), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=res), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=AssertionError("contract error must not trigger paid fallback")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exit_cm:
                    xurl_daily.main([
                        "--profile", "crypto", "fetch",
                        "--mode", "list-only",
                        "--list-backend", "fx-hybrid",
                        "--roster-file", str(roster),
                        "--cutoff", "2026-12-23 08:00:00",
                        "--prev-cutoff", "2026-12-22 08:00:00",
                        "--app", "demo",
                        "--out-dir", str(out_dir),
                        "--cache-file", str(root / "c.json"),
                        "--no-seed-local",
                        "--no-fx",
                        "--resolve-authors", "none",
                    ])
            self.assertEqual(exit_cm.exception.code, 1)
            self.assertTrue((out_dir / "last_failed_run.json").exists())

    def test_blocker4_author_cache_merge_strict_utc_timestamp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "author_cache.json"
            xurl_daily.merge_author_cache_with_stats(
                cache_path,
                {
                    "1001": {
                        "username": "NewerOfficial",
                        "name": "New",
                        "source": "users_api",
                        "updated_at": "2026-12-24T08:00:00+08:00",
                    },
                    "1002": {
                        "username": "OlderGrok",
                        "name": "OldG",
                        "source": "grok_pack",
                        "updated_at": "2026-12-20T08:00:00+08:00",
                    },
                },
            )
            merged, stats = xurl_daily.merge_author_cache_with_stats(
                cache_path,
                {
                    # Older users_api MUST NOT overwrite newer users_api
                    "1001": {
                        "username": "OlderOfficial",
                        "name": "Old",
                        "source": "users_api",
                        "updated_at": "2026-12-20T08:00:00+08:00",
                    },
                    # Newer same-rank grok_pack MUST update older grok_pack
                    "1002": {
                        "username": "NewerGrok",
                        "name": "NewG",
                        "source": "grok_pack",
                        "updated_at": "2026-12-24T08:00:00+08:00",
                    },
                },
            )
            self.assertEqual(merged["1001"]["username"], "NewerOfficial")
            self.assertEqual(merged["1002"]["username"], "NewerGrok")
            self.assertEqual(stats["updated"], 1)
            self.assertEqual(stats["conflicts"], 2)

    def test_blocker5_box_preflight_rejects_bad_sha_and_missing_roster(self) -> None:
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            raw["grok_box"]["runtime_deps"][0]["expected_sha256"] = "0" * 64
            profile_yml = root / "profiles" / "demo.yaml"
            profile_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

            # render_profile must reject mismatched declared_sha256
            loaded_bad = xwire_config.load_profile(profile_file=profile_yml, project_root=root)
            with self.assertRaises(render_prompt.RenderError):
                render_prompt.render_profile(loaded_bad, project_root=root, out_dir=root / "build")

            # Fix sha256 -> render succeeds, then verify preflight & missing roster rejection
            dep_src = root / raw["grok_box"]["runtime_deps"][0]["source_in_repo"]
            real_sha = hashlib.sha256(dep_src.read_bytes()).hexdigest()
            raw["grok_box"]["runtime_deps"][0]["expected_sha256"] = real_sha
            profile_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            loaded_ok = xwire_config.load_profile(profile_file=profile_yml, project_root=root)
            res = render_prompt.render_profile(loaded_ok, project_root=root, out_dir=root / "build")
            manifest = res["manifest"]

            # Build a mock box filesystem matching box_target_path
            box_fs = root / "box_fs"
            def _box_path(bp: str) -> Path:
                return box_fs / bp.lstrip("/")
            def _box_resolver(bp: str) -> bytes | None:
                p = _box_path(bp)
                return p.read_bytes() if p.is_file() else None
            prompt_box_dst = _box_path(manifest["prompt"]["box_target_path"])
            prompt_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(res["prompt_path"], prompt_box_dst)
            for dep in manifest["runtime_deps"]:
                dst = _box_path(dep["box_target_path"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / dep["source_in_repo"], dst)
            self.assertTrue(render_prompt.verify_box_preflight(manifest, box_file_resolver=_box_resolver, repo_root=root)["ok"])

            # Missing roster (exists=False / sha256=None) must fail preflight
            manifest_missing_roster = copy.deepcopy(manifest)
            manifest_missing_roster["roster"]["exists"] = False
            manifest_missing_roster["roster"]["sha256"] = None
            pf = render_prompt.verify_box_preflight(manifest_missing_roster, box_file_resolver=_box_resolver, repo_root=root)
            self.assertFalse(pf["ok"])
            self.assertTrue(any("roster" in e.lower() for e in pf["blocking_errors"]))

            # Bad declared_sha256 on required dep in manifest must fail preflight
            manifest_bad_dep = copy.deepcopy(manifest)
            manifest_bad_dep["runtime_deps"][0]["declared_sha256"] = "0" * 64
            pf2 = render_prompt.verify_box_preflight(manifest_bad_dep, box_file_resolver=_box_resolver, repo_root=root)
            self.assertFalse(pf2["ok"])
            self.assertTrue(any("declared SHA-256 mismatch" in e for e in pf2["blocking_errors"]))

    def test_blocker6_and_opt1_opt2_wiki_root_packs_fingerprint_and_reuse(self) -> None:
        import yaml
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            yaml_wiki = root / "yaml_wiki"
            yaml_wiki.mkdir()
            data_root = root / "data"
            data_root.mkdir()
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo"
            raw["paths"]["wiki_root"] = str(yaml_wiki)
            raw["paths"]["roster_file"] = "rosters/demo.json"
            raw["paths"]["grok_pack_subdir"] = "grok-packs/demo"
            raw["paths"]["legacy_grok_pack_subdir"] = "tmp/grok-demo"
            profile_yml = root / "profiles" / "demo.yaml"
            profile_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

            orig_profiles = dict(xurl_daily.PROFILES)
            try:
                xurl_daily.PROFILES.clear()
                clean_env = {k: v for k, v in os.environ.items() if k != "XWIRE_WIKI_ROOT"}
                with mock.patch.dict(os.environ, clean_env, clear=True), \
                        mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                        mock.patch.object(xurl_daily, "DATA_ROOT", data_root), \
                        mock.patch.object(xurl_daily, "_EXPLICIT_WIKI_ROOT", None):
                    cfg = xurl_daily.load_runtime_profile("demo")
                self.assertEqual(Path(cfg["wiki_root"]), yaml_wiki.resolve())

                # New pack takes precedence over legacy pack (same batch name + same author_id)
                new_pack = Path(cfg["grok_pack_dir"])
                leg_pack = Path(cfg["legacy_grok_pack_dir"])
                new_pack.mkdir(parents=True, exist_ok=True)
                leg_pack.mkdir(parents=True, exist_ok=True)
                (new_pack / "2026-12-24.json").write_text(
                    json.dumps({"tweets": [{"author_id": "9001", "username": "NewUser"}]}),
                    encoding="utf-8",
                )
                (leg_pack / "2026-12-24.json").write_text(
                    json.dumps({"tweets": [{"author_id": "9001", "username": "LegacyStale"}]}),
                    encoding="utf-8",
                )
                (leg_pack / "2026-12-23.json").write_text(
                    json.dumps({"tweets": [{"author_id": "9002", "username": "LegacyOnly"}]}),
                    encoding="utf-8",
                )
                authors = xurl_daily.collect_authors_from_local_packs(Path(cfg["wiki_root"]), profile=cfg)
                self.assertEqual(authors["9001"]["username"], "NewUser")
                self.assertEqual(authors["9002"]["username"], "LegacyOnly")
            finally:
                xurl_daily.PROFILES.clear()
                xurl_daily.PROFILES.update(orig_profiles)

            # Opt 1: fingerprint independent of checkout path
            root_b = root / "checkout_b"
            shutil.copytree(root / "templates", root_b / "templates")
            shutil.copytree(root / "rosters", root_b / "rosters")
            shutil.copytree(root / "box_tools", root_b / "box_tools")
            shutil.copytree(root / "profiles", root_b / "profiles")
            p1 = xwire_config.load_profile(profile_file=root / "profiles" / "demo.yaml", project_root=root)
            p2 = xwire_config.load_profile(profile_file=root_b / "profiles" / "demo.yaml", project_root=root_b)
            r1 = render_prompt.render_profile(p1, project_root=root, out_dir=root / "build")
            r2 = render_prompt.render_profile(p2, project_root=root_b, out_dir=root_b / "build")
            self.assertEqual(r1["manifest"]["source_sha256"], r2["manifest"]["source_sha256"])

            # Opt 2: _check_reuse_compatibility rejects mismatched list_backend & roster_file
            existing_manifest = {
                "cutoff_bj": "2026-12-23T08:00:00+08:00",
                "mode": "list-only",
                "list_backend": "fx-hybrid",
                "fx_hybrid": {
                    "roster_file": "demo.json",
                    "roster_sha256": hashlib.sha256((root / "rosters" / "demo.json").read_bytes()).hexdigest(),
                },
            }
            ns_bad_backend = argparse.Namespace(
                cutoff=None, mode=None, prev_cutoff=None, extra_query=None, group3_query=None,
                list_backend="xurl", roster_file=None,
            )
            with self.assertRaises(SystemExit) as cm1:
                xurl_daily._check_reuse_compatibility(existing_manifest, ns_bad_backend, None, None)
            self.assertIn("list_backend mismatch", str(cm1.exception))

            other_roster = root / "rosters" / "other.json"
            other_roster.write_text(json.dumps({"handles": ["bob"]}), encoding="utf-8")
            ns_bad_roster = argparse.Namespace(
                cutoff=None, mode=None, prev_cutoff=None, extra_query=None, group3_query=None,
                list_backend="fx-hybrid", roster_file=str(other_roster),
            )
            with self.assertRaises(SystemExit) as cm2:
                xurl_daily._check_reuse_compatibility(existing_manifest, ns_bad_roster, None, None)
            self.assertIn("roster_file mismatch", str(cm2.exception))


class TestRound2ReviewFixes(unittest.TestCase):
    """Regression tests for all Round-2 review blockers + Opt 1."""

    def test_r2_blocker1_billing_root_never_inferred_from_out_dir_and_lock_anchored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_a = root / "data_a"
            data_b = root / "data_b"
            data_a.mkdir()
            data_b.mkdir()
            xwire_config.register_billing_root("prod", data_a, project_root=root)

            # 1) --data-root B with --out-dir inside A MUST fail closed (cannot infer A from --out-dir)
            ledger_in_a = data_a / "ai-daily-xurl" / "2026-12-24" / "cost_ledger.jsonl"
            ledger_in_a.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                    mock.patch.object(xurl_daily, "DATA_ROOT", data_b), \
                    mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "1.00"}):
                with self.assertRaises(SystemExit) as cm:
                    xurl_daily.CostLedger(ledger_in_a).reserve(
                        tag="t", endpoint="/2/users", query=None, reserved_usd=0.01, app="prod"
                    )
                self.assertIn("Billing root registry", str(cm.exception))

            # 2) --data-root A with --out-dir inside B MUST also fail closed for registered app
            ledger_in_b = data_b / "ai-daily-xurl" / "2026-12-24" / "cost_ledger.jsonl"
            ledger_in_b.parent.mkdir(parents=True, exist_ok=True)
            with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                    mock.patch.object(xurl_daily, "DATA_ROOT", data_a), \
                    mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": ""}):
                with self.assertRaises(SystemExit) as cm2:
                    xurl_daily.CostLedger(ledger_in_b).reserve(
                        tag="t", endpoint="/2/users", query=None, reserved_usd=0.01, app="prod"
                    )
                self.assertIn("outside canonical DATA_ROOT", str(cm2.exception))

            # 3) Shared lock is strictly anchored under DATA_ROOT/xurl-daily/.ledger.lock
            decoy_cache = root / "decoy_cache" / "author_cache.json"
            with mock.patch.object(xurl_daily, "PROJECT_ROOT", root), \
                    mock.patch.object(xurl_daily, "DATA_ROOT", data_a), \
                    mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", decoy_cache), \
                    mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": ""}):
                xurl_daily.CostLedger(ledger_in_a).record(
                    tag="t", endpoint="/2/users", query=None, post_ids=[], user_ids=["1"], app="prod"
                )
            self.assertTrue((data_a / "xurl-daily" / ".ledger.lock").is_file())
            self.assertFalse((decoy_cache.parent / ".ledger.lock").exists())

    def test_r2_blocker2a_http200_non_json_is_contract_error_not_paid_fallback(self) -> None:
        start_dt = dt.datetime(2026, 12, 22, 0, 0, tzinfo=dt.timezone.utc)
        end_dt = dt.datetime(2026, 12, 23, 0, 0, tzinfo=dt.timezone.utc)

        def fake_subprocess_run(cmd, **kwargs):
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_bytes(b"<html>200 OK error page</html>")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"200", stderr=b"")

        with mock.patch.object(xurl_fx.subprocess, "run", side_effect=fake_subprocess_run):
            res = xurl_fx.fetch_handle_timelines(
                ["alice"],
                start_dt=start_dt,
                end_dt=end_dt,
                max_workers=1,
            )
        self.assertEqual(res["contract_error_handles"], ["alice"])
        self.assertEqual(res["failed_handles"], [])
        self.assertEqual(res["errors"]["alice"], "contract_error:bad_json")

    def test_r2_blocker2b_all_fx_and_fallback_failed_aborts_without_publishing(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            roster = root / "roster.json"
            roster.write_text(json.dumps({"handles": ["alice", "bob"]}), encoding="utf-8")
            out_dir = root / "first_run"
            now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)
            fx_all_failed = {
                "tweets": [],
                "authors": {},
                "succeeded_handles": [],
                "failed_handles": ["alice", "bob"],
                "contract_error_handles": [],
                "truncated_handles": [],
                "rate_limited": False,
                "errors": {"alice": "http_500", "bob": "http_500"},
            }
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(
                        xurl_credits,
                        "probe",
                        return_value={"at": xurl_credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"},
                    ), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_all_failed), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=RuntimeError("HTTP 503 down")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    xurl_daily.main([
                        "--profile", "crypto", "fetch",
                        "--mode", "list-only",
                        "--list-backend", "fx-hybrid",
                        "--roster-file", str(roster),
                        "--cutoff", "2026-12-23 08:00:00",
                        "--prev-cutoff", "2026-12-22 08:00:00",
                        "--app", "demo",
                        "--out-dir", str(out_dir),
                        "--cache-file", str(root / "c.json"),
                        "--no-seed-local",
                        "--no-fx",
                        "--resolve-authors", "none",
                    ])
            self.assertEqual(cm.exception.code, 1)
            self.assertFalse((out_dir / "manifest.json").exists())
            self.assertTrue((out_dir / "last_failed_run.json").exists())

    def test_r2_blocker2c_partial_contract_error_allows_cmd_merge_cleanly(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            roster = root / "roster.json"
            roster.write_text(json.dumps({"handles": ["alice", "bob"]}), encoding="utf-8")
            out_dir = root / "partial_contract_run"
            now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)
            fx_partial_ce = {
                "tweets": [
                    {
                        "id": "80001",
                        "text": "Good tweet from alice",
                        "created_at": "2026-12-22T12:00:00.000Z",
                        "author_id": "101",
                        "username": "alice",
                        "public_metrics": {"like_count": 10, "retweet_count": 1, "reply_count": 0, "quote_count": 0, "bookmark_count": 2, "impression_count": 100},
                    }
                ],
                "authors": {},
                "succeeded_handles": ["alice"],
                "failed_handles": [],
                "contract_error_handles": ["bob"],
                "truncated_handles": [],
                "rate_limited": False,
                "errors": {"bob": "contract_error:bad_json"},
            }
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_partial_ce), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=AssertionError("no paid fallback")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto", "fetch",
                    "--mode", "list-only",
                    "--list-backend", "fx-hybrid",
                    "--roster-file", str(roster),
                    "--cutoff", "2026-12-23 08:00:00",
                    "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_dir),
                    "--cache-file", str(root / "c.json"),
                    "--no-seed-local",
                    "--no-fx",
                    "--resolve-authors", "none",
                ])
            m1 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m1["run_status"], "partial")
            self.assertEqual(m1["groups"][0]["malformed_count"], 0)
            self.assertEqual(m1["groups"][0]["contract_error_handles_count"], 1)
            self.assertIn("bot_main", m1["coverage"]["incomplete_groups"])

            # Subsequent cmd_merge must succeed cleanly without malformed_count mismatch
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_dir),
                    "--cache-file", str(root / "c.json"),
                    "--no-seed-local",
                ])
            m2 = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m2["run_status"], "partial")
            self.assertIn("bot_main", m2["coverage"]["incomplete_groups"])

    def test_r2_blocker3a_preflight_disk_roster_required_deps_and_optional_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            roster_file = root / "rosters" / "demo.json"
            roster_file.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            # Opt 1: single-read load_roster_handles_with_sha256
            handles, r_sha = xwire_config.load_roster_handles_with_sha256(roster_file)
            self.assertEqual(handles, ["alice"])
            self.assertEqual(r_sha, hashlib.sha256(roster_file.read_bytes()).hexdigest())

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            profile_yml = root / "profiles" / "demo.yaml"
            profile_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            loaded = xwire_config.load_profile(profile_file=profile_yml, project_root=root)
            res = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "build")
            manifest = res["manifest"]

            box_fs = root / "box_fs"
            def _box_path(bp: str) -> Path:
                return box_fs / bp.lstrip("/")
            def _box_resolver(bp: str) -> bytes | None:
                p = _box_path(bp)
                return p.read_bytes() if p.is_file() else None
            prompt_box_dst = _box_path(manifest["prompt"]["box_target_path"])
            prompt_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(res["prompt_path"], prompt_box_dst)
            for dep in manifest["runtime_deps"]:
                dst = _box_path(dep["box_target_path"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / dep["source_in_repo"], dst)

            # Clean pass with repo_root + expected_profile
            pf_ok = render_prompt.verify_box_preflight(
                manifest, box_file_resolver=_box_resolver, repo_root=root, expected_profile=loaded
            )
            self.assertTrue(pf_ok["ok"], pf_ok)

            # 1) Tamper on-disk roster -> must fail preflight
            roster_file.write_text(json.dumps({"handles": ["tampered"]}), encoding="utf-8")
            pf_tamper = render_prompt.verify_box_preflight(
                manifest, box_file_resolver=_box_resolver, repo_root=root, expected_profile=loaded
            )
            self.assertFalse(pf_tamper["ok"])
            self.assertTrue(any("SHA-256 mismatch on disk" in e for e in pf_tamper["blocking_errors"]))
            roster_file.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            # 2) Delete required process_x_pages from manifest -> must fail even without expected_profile
            m_no_req = copy.deepcopy(manifest)
            m_no_req["runtime_deps"] = [d for d in m_no_req["runtime_deps"] if d["name"] != "process_x_pages"]
            pf_no_req = render_prompt.verify_box_preflight(m_no_req, box_file_resolver=_box_resolver, repo_root=root)
            self.assertFalse(pf_no_req["ok"])
            self.assertTrue(any("process_x_pages" in e for e in pf_no_req["blocking_errors"]))

            # 3) Optional dep declared_sha256 mismatch -> degraded_disclosures, NOT verified
            m_opt_bad = copy.deepcopy(manifest)
            for d in m_opt_bad["runtime_deps"]:
                if not d.get("required"):
                    d["declared_sha256"] = "0" * 64
                    opt_name = d["name"]
                    break
            pf_opt = render_prompt.verify_box_preflight(
                m_opt_bad, box_file_resolver=_box_resolver, repo_root=root, expected_profile=loaded
            )
            self.assertTrue(pf_opt["ok"])
            self.assertNotIn(opt_name, pf_opt["verified"])
            self.assertTrue(
                any(x["name"] == opt_name and x["status"] == "declared_hash_mismatch" for x in pf_opt["degraded_disclosures"])
            )

    def test_r2_blocker3b_reuse_fails_closed_on_missing_roster_or_sha(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster = root / "demo.json"
            roster.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")
            ns_missing = argparse.Namespace(
                cutoff=None, mode=None, prev_cutoff=None, extra_query=None, group3_query=None,
                list_backend="fx-hybrid", roster_file=str(root / "nonexistent_dir" / "demo.json"),
            )
            m_with_sha = {
                "cutoff_bj": "2026-12-23T08:00:00+08:00",
                "mode": "list-only",
                "list_backend": "fx-hybrid",
                "fx_hybrid": {"roster_file": "demo.json", "roster_sha256": "a" * 64},
            }
            with self.assertRaises(SystemExit) as cm1:
                xurl_daily._check_reuse_compatibility(m_with_sha, ns_missing, None, None)
            self.assertIn("does not exist", str(cm1.exception))

            m_no_sha = {
                "cutoff_bj": "2026-12-23T08:00:00+08:00",
                "mode": "list-only",
                "list_backend": "fx-hybrid",
                "fx_hybrid": {"roster_file": "demo.json"},
            }
            ns_present = argparse.Namespace(
                cutoff=None, mode=None, prev_cutoff=None, extra_query=None, group3_query=None,
                list_backend="fx-hybrid", roster_file=str(roster),
            )
            with self.assertRaises(SystemExit) as cm2:
                xurl_daily._check_reuse_compatibility(m_no_sha, ns_present, None, None)
            self.assertIn("lacks fx_hybrid.roster_sha256", str(cm2.exception))


class TestRound3ReviewFixes(unittest.TestCase):
    """Regression tests for Round-3 default-entry fail-closed verify_box_preflight."""

    def test_r3_default_entry_preflight_fail_closed_roster_deps_and_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            roster_file = root / "rosters" / "demo.json"
            roster_file.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            # Mark check_links as required=True in addition to process_x_pages
            for d in raw["grok_box"]["runtime_deps"]:
                if d["name"] == "check_links":
                    d["required"] = True
            profile_yml = root / "profiles" / "demo.yaml"
            profile_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

            loaded = xwire_config.load_profile(profile_file=profile_yml, project_root=root)
            res = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "build")
            manifest = res["manifest"]

            box_fs = root / "box_fs"
            def _box_path(bp: str) -> Path:
                return box_fs / bp.lstrip("/")
            def _box_resolver(bp: str) -> bytes | None:
                p = _box_path(bp)
                return p.read_bytes() if p.is_file() else None
            prompt_box_dst = _box_path(manifest["prompt"]["box_target_path"])
            prompt_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(res["prompt_path"], prompt_box_dst)
            for dep in manifest["runtime_deps"]:
                dst = _box_path(dep["box_target_path"])
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(root / dep["source_in_repo"], dst)

            # Bare default call verify_box_preflight(manifest, resolver) anchored to PROJECT_ROOT
            with mock.patch.object(xwire_config, "PROJECT_ROOT", root):
                # 1) Clean pass on default entry
                pf_ok = render_prompt.verify_box_preflight(manifest, _box_resolver)
                self.assertTrue(pf_ok["ok"], pf_ok)
                self.assertIn("roster", pf_ok["verified"])
                self.assertIn("prompt", pf_ok["verified"])
                self.assertIn("check_links", pf_ok["verified"])

                # 2) Tamper roster on disk -> default entry MUST fail and NOT mark roster verified
                roster_file.write_text(json.dumps({"handles": ["tampered"]}), encoding="utf-8")
                pf_tamper = render_prompt.verify_box_preflight(manifest, _box_resolver)
                self.assertFalse(pf_tamper["ok"])
                self.assertNotIn("roster", pf_tamper["verified"])
                self.assertTrue(any("SHA-256 mismatch on disk" in e for e in pf_tamper["blocking_errors"]))

                # 3) Delete roster on disk -> default entry MUST fail and NOT mark roster verified
                roster_file.unlink()
                pf_deleted = render_prompt.verify_box_preflight(manifest, _box_resolver)
                self.assertFalse(pf_deleted["ok"])
                self.assertNotIn("roster", pf_deleted["verified"])
                self.assertTrue(any("verification failed on disk" in e for e in pf_deleted["blocking_errors"]))
                roster_file.write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

                # 4) Remove profile-required check_links from manifest -> default entry MUST fail
                m_drop_cl = copy.deepcopy(manifest)
                m_drop_cl["runtime_deps"] = [d for d in m_drop_cl["runtime_deps"] if d["name"] != "check_links"]
                pf_drop_cl = render_prompt.verify_box_preflight(m_drop_cl, _box_resolver)
                self.assertFalse(pf_drop_cl["ok"])
                self.assertTrue(any("check_links" in e for e in pf_drop_cl["blocking_errors"]))

                # 5) Downgraded required dep must NOT appear in verified
                m_downgraded = copy.deepcopy(manifest)
                for d in m_downgraded["runtime_deps"]:
                    if d["name"] == "check_links":
                        d["required"] = False
                pf_down = render_prompt.verify_box_preflight(m_downgraded, _box_resolver)
                self.assertFalse(pf_down["ok"])
                self.assertNotIn("check_links", pf_down["verified"])
                self.assertTrue(any("downgraded" in e for e in pf_down["blocking_errors"]))

                # 6) Default-loaded YAML internal profile != manifest.profile -> fail-closed early return, 0 resolver calls
                resolver_calls = []
                def _counting_resolver(bp: str) -> bytes | None:
                    resolver_calls.append(bp)
                    return _box_resolver(bp)
                raw_mismatch = copy.deepcopy(raw)
                raw_mismatch["profile"] = "other_fixture"
                profile_yml.write_text(yaml.safe_dump(raw_mismatch, sort_keys=False), encoding="utf-8")
                pf_id_mismatch = render_prompt.verify_box_preflight(manifest, _counting_resolver)
                self.assertFalse(pf_id_mismatch["ok"])
                self.assertEqual(pf_id_mismatch["verified"], [])
                self.assertEqual(resolver_calls, [])
                self.assertTrue(any("Manifest profile mismatch" in e for e in pf_id_mismatch["blocking_errors"]))

                # 7) Missing authoritative profile YAML -> fail-closed early return, 0 resolver calls
                profile_yml.unlink()
                pf_no_prof = render_prompt.verify_box_preflight(manifest, _counting_resolver)
                self.assertFalse(pf_no_prof["ok"])
                self.assertEqual(pf_no_prof["verified"], [])
                self.assertEqual(resolver_calls, [])
                self.assertTrue(any("fail-closed" in e for e in pf_no_prof["blocking_errors"]))


class TestGrokPreflightFixes(unittest.TestCase):
    """Regression tests for Grok Bot Round 1 preflight blockers & optimizations."""

    def test_process_x_pages_list_tag_multi_counts_and_partial_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            page = root / "list_p1.json"
            page.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "91001",
                                "author_id": "555",
                                "created_at": "2026-12-22T05:10:00Z",
                                "text": "Tweet in hour 05",
                                "public_metrics": {"like_count": 30},
                            }
                        ],
                        "includes": {"users": [{"id": "555", "username": "alice"}]},
                    }
                ),
                encoding="utf-8",
            )
            c1 = root / "c1.json"
            c1.write_text(
                json.dumps(
                    {
                        "data": [
                            {"start": "2026-12-22T05:00:00Z", "end": "2026-12-22T06:00:00Z", "tweet_count": 1},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            c2 = root / "c2.json"
            c2.write_text(
                json.dumps(
                    {
                        "data": [
                            {"start": "2026-12-22T05:00:00Z", "end": "2026-12-22T06:00:00Z", "tweet_count": 1},
                            {"start": "2026-12-22T06:00:00Z", "end": "2026-12-22T07:00:00Z", "tweet_count": 2},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "ai",
                    "--list-tag", "ai_list",
                    "--list", str(page),
                    "--counts", str(c1), str(c2),
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--prev-cutoff", "2026-12-22T00:00:00+08:00",
                    "--incomplete-group", "g3_media",
                    "--unrecoverable-gap", "hour 06 missing 2 tweets",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("ai_list", summary["groups"])
            self.assertEqual(summary["counts_reconciliation"]["files"], 2)
            self.assertEqual(summary["counts_reconciliation"]["expected_total"], 3)
            self.assertEqual(summary["counts_reconciliation"]["actual_list_total"], 1)
            self.assertIn("2026-12-22T06:00:00Z", summary["counts_reconciliation"]["hourly_diffs"])

            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            self.assertEqual(
                set(bdoc.keys()),
                {
                    "profile",
                    "collector",
                    "report_date",
                    "run_status",
                    "cutoff_bj",
                    "window_start_bj",
                    "prev_cutoff_bj",
                    "coverage",
                    "merged_unique_tweets",
                    "groups",
                    "tweets",
                },
            )
            self.assertEqual(bdoc["run_status"], "partial")
            self.assertEqual(bdoc["coverage"]["status"], "partial")
            self.assertEqual(bdoc["prev_cutoff_bj"], "2026-12-22T00:00:00+08:00")
            self.assertEqual(bdoc["coverage"]["incomplete_groups"], ["g3_media"])
            self.assertEqual(bdoc["coverage"]["unrecoverable_gap"], "hour 06 missing 2 tweets")
            self.assertEqual(bdoc["tweets"][0]["sources"], ["ai_list"])

    def test_render_prompt_manifest_box_path_and_conditional_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo_reconcile"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            raw["grok_box"]["box_workdir"] = "/home/box/demo-daily"
            raw["grok_box"]["collection_policy"]["require_hourly_reconciliation"] = True
            p_true_yml = root / "profiles" / "demo_reconcile.yaml"
            p_true_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

            loaded_true = xwire_config.load_profile(profile_file=p_true_yml, project_root=root)
            res_true = render_prompt.render_profile(loaded_true, project_root=root, out_dir=root / "build")
            self.assertEqual(
                res_true["manifest"]["manifest_box_target_path"],
                "/home/box/demo-daily/manifest-demo_reconcile.json",
            )
            text_true = Path(res_true["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("/home/box/demo-daily/manifest-demo_reconcile.json", text_true)
            self.assertIn("本配置要求按小时计数对账", text_true)
            self.assertIn("--profile demo_reconcile", text_true)
            self.assertIn("build/manifest-demo_reconcile.json", text_true)
            self.assertIn("启动自动检查更新", text_true)

            raw_false = copy.deepcopy(raw)
            raw_false["profile"] = "demo_norec"
            raw_false["grok_box"]["collection_policy"]["require_hourly_reconciliation"] = False
            raw_false["grok_box"]["collection_policy"]["hotspot_followup_only"] = True
            raw_false["grok_box"]["search_groups"] = []
            p_false_yml = root / "profiles" / "demo_norec.yaml"
            p_false_yml.write_text(yaml.safe_dump(raw_false, sort_keys=False), encoding="utf-8")

            loaded_false = xwire_config.load_profile(profile_file=p_false_yml, project_root=root)
            res_false = render_prompt.render_profile(loaded_false, project_root=root, out_dir=root / "build")
            text_false = Path(res_false["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("/home/box/demo-daily/manifest-demo_norec.json", text_false)
            self.assertIn("本配置不要求按小时计数对账", text_false)
            self.assertIn("--profile demo_norec", text_false)
            self.assertIn("build/manifest-demo_norec.json", text_false)

    def test_check_links_accepts_multiple_asset_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a1 = root / "page1.json"
            a2 = root / "page2.json"
            a1.write_text(json.dumps({"data": [{"id": "92001", "text": "one"}]}), encoding="utf-8")
            a2.write_text(json.dumps({"data": [{"id": "92002", "text": "two"}]}), encoding="utf-8")
            brief = root / "brief.md"
            brief.write_text(
                f"See {_X_SCHEME}/alice/status/92001 and {_X_SCHEME}/bob/status/92002\n",
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(BOX_TOOLS_DIR / "check_links.py"), str(brief), str(a1), str(a2)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertEqual(out["unique_status_ids"], 2)


    def test_process_x_pages_auto_partial_next_token_and_byids_window_filter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_p1 = root / "list_p1.json"
            list_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "93001",
                                "author_id": "10",
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Short truncated...",
                            }
                        ],
                        "includes": {"users": [{"id": "10", "username": "alice"}]},
                        "meta": {"next_token": "tok_list_2"},
                    }
                ),
                encoding="utf-8",
            )
            list_p2 = root / "list_p2.json"
            list_p2.write_text(json.dumps({"data": [], "meta": {}}), encoding="utf-8")

            site_g2 = root / "site_g2.json"
            site_g2.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "93002",
                                "author_id": "20",
                                "created_at": "2026-12-22T06:00:00Z",
                                "text": "Site g2 sample post",
                            }
                        ],
                        "includes": {"users": [{"id": "20", "username": "bob"}]},
                        "meta": {"next_token": "tok_g2_next"},
                    }
                ),
                encoding="utf-8",
            )
            site_g3 = root / "site_g3.json"
            site_g3.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "93003",
                                "author_id": "30",
                                "created_at": "2026-12-22T07:00:00Z",
                                "text": "Site g3 complete post",
                            }
                        ],
                        "includes": {"users": [{"id": "30", "username": "carol"}]},
                        "meta": {},
                    }
                ),
                encoding="utf-8",
            )
            byids_p = root / "byids.json"
            byids_p.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "93001",
                                "author_id": "10",
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Short truncated...",
                                "note_tweet": {"text": "Full expanded long note_tweet body for 93001"},
                            },
                            {
                                "id": "93004",
                                "author_id": "40",
                                "created_at": "2026-12-22T08:00:00Z",
                                "text": "New in-window by_ids tweet",
                            },
                            {
                                "id": "93005",
                                "author_id": "50",
                                "created_at": "2026-12-21T20:00:00Z",
                                "text": "Out-of-window leaked by_ids tweet",
                            },
                        ],
                        "includes": {
                            "users": [
                                {"id": "10", "username": "alice"},
                                {"id": "40", "username": "dave"},
                                {"id": "50", "username": "eve"},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )

            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "ai",
                    "--list-tag", "ai_list",
                    "--list", str(list_p1), str(list_p2),
                    "--site", f"g2={site_g2}", f"g3={site_g3}",
                    "--byids", str(byids_p),
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            self.assertEqual(bdoc["run_status"], "partial")
            self.assertEqual(bdoc["coverage"]["status"], "partial")
            self.assertEqual(bdoc["coverage"]["incomplete_groups"], ["g2"])

            by_tid = {t["id"]: t for t in bdoc["tweets"]}
            self.assertEqual(set(by_tid.keys()), {"93001", "93002", "93003", "93004"})
            self.assertIn("Full expanded long note_tweet body", by_tid["93001"]["text"])
            self.assertIn("by_ids", by_tid["93001"]["sources"])
            self.assertNotIn("93005", by_tid)

            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["groups"]["by_ids"]["out_of_window_dropped"], 1)
            self.assertTrue(summary["groups"]["g2"]["has_more"])
            self.assertFalse(summary["groups"]["g3"]["has_more"])
            self.assertFalse(summary["groups"]["ai_list"]["has_more"])

            digest_txt = (out_dir / "digest.md").read_text(encoding="utf-8")
            self.assertIn("Merged unique tweets (all groups incl. by_ids): 4", digest_txt)

            out_dir2 = root / "out2"
            bundle2 = root / "bundle2.json"
            proc2 = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "ai",
                    "--list-tag", "ai_list",
                    "--list", str(list_p1), str(list_p2),
                    "--site", f"g3={site_g3}",
                    "--byids", str(byids_p),
                    "--include-out-of-window-byids",
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir2),
                    "--export-bundle", str(bundle2),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            bdoc2 = json.loads(bundle2.read_text(encoding="utf-8"))
            self.assertEqual(bdoc2["run_status"], "complete")
            self.assertEqual(bdoc2["coverage"]["incomplete_groups"], [])
            self.assertIn("93005", {t["id"] for t in bdoc2["tweets"]})

    def test_render_prompt_includes_explicit_data_pack_path_and_or_parens_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo_path"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            raw["paths"]["grok_pack_subdir"] = "grok-packs/demo_path"
            raw["grok_box"]["editorial"]["schedule_prompt"] = "Sync pack to {{grok_pack_dir_display}}/"
            p_yml = root / "profiles" / "demo_path.yaml"
            p_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
            loaded = xwire_config.load_profile(
                profile_file=p_yml,
                project_root=root,
                data_root_arg=root / "custom_data",
            )
            res = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "build")
            rendered = Path(res["prompt_path"]).read_text(encoding="utf-8")
            expected_pack_dir = render_prompt._display_host_path((root / "custom_data" / "grok-packs" / "demo_path").resolve())
            self.assertIn(f"{expected_pack_dir}/YYYY-MM-DD.json", rendered)
            self.assertIn(f"Sync pack to {expected_pack_dir}/", rendered)
            self.assertIn("禁止通过查找昨日文件是否存在来猜测目录", rendered)
            self.assertIn("所有 `OR` 子句必须用圆括号包裹", rendered)


class TestPostCutoverRound2ReviewFixes(unittest.TestCase):
    """Regression tests for post-cutover validation."""

    def test_mf1_multi_slice_error_page_and_forced_partial_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # List has two slices: s1 stops with next_token (no p2); s2 finishes cleanly on p2.
            s1_p1 = root / "list_s1_p1.json"
            s1_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "94001",
                                "author_id": "10",
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Slice 1 tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "10", "username": "alice"}]},
                        "meta": {"next_token": "tok_s1_next"},
                    }
                ),
                encoding="utf-8",
            )
            s2_p1 = root / "list_s2_p1.json"
            s2_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "94002",
                                "author_id": "20",
                                "created_at": "2026-12-22T06:00:00Z",
                                "text": "Slice 2 tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "20", "username": "bob"}]},
                        "meta": {"next_token": "tok_s2_p2"},
                    }
                ),
                encoding="utf-8",
            )
            s2_p2 = root / "list_s2_p2.json"
            s2_p2.write_text(json.dumps({"data": [], "meta": {}}), encoding="utf-8")

            # Site g2 has p1 with next_token followed by an error-only p2 (NOT a valid terminal empty page).
            g2_p1 = root / "site_g2_p1.json"
            g2_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "94003",
                                "author_id": "30",
                                "created_at": "2026-12-22T07:00:00Z",
                                "text": "Site g2 tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "30", "username": "carol"}]},
                        "meta": {"next_token": "tok_g2_p2"},
                    }
                ),
                encoding="utf-8",
            )
            g2_p2 = root / "site_g2_p2.json"
            g2_p2.write_text(
                json.dumps({"errors": [{"detail": "Too Many Requests", "title": "Rate Limit"}]}),
                encoding="utf-8",
            )

            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "ai",
                    "--list-tag", "ai_list",
                    "--list", str(s1_p1), str(s2_p1), str(s2_p2),
                    "--site", f"g2={g2_p1}", f"g2={g2_p2}",
                    "--run-status", "complete",  # Must be forced to partial!
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARNING", proc.stderr)
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            self.assertEqual(bdoc["run_status"], "partial")
            self.assertEqual(bdoc["coverage"]["status"], "partial")
            self.assertIn("ai_list", bdoc["coverage"]["incomplete_groups"])
            self.assertIn("g2", bdoc["coverage"]["incomplete_groups"])

            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertTrue(summary["groups"]["ai_list"]["has_more"])
            self.assertEqual(summary["groups"]["g2"]["error_pages"], 1)
            self.assertFalse(summary["groups"]["g2"]["chains"]["site_g2"]["complete"])

    def test_mf2_byids_enrichment_missing_created_at_note_tweet_and_backfill(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            list_p1 = root / "list_p1.json"
            list_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "95001",
                                "author_id": "10",
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Preview text with long suffix padding that is longer than note_tweet...",
                                "public_metrics": {"like_count": 5},
                            }
                        ],
                        "meta": {},
                    }
                ),
                encoding="utf-8",
            )
            byids_p = root / "byids.json"
            byids_p.write_text(
                json.dumps(
                    {
                        "data": [
                            # Known ID: omits created_at, provides shorter note_tweet.text, backfills user & metrics
                            {
                                "id": "95001",
                                "author_id": "10",
                                "text": "Preview...",
                                "note_tweet": {"text": "Canonical note_tweet body"},
                                "conversation_id": "95001",
                                "public_metrics": {"like_count": 50, "bookmark_count": 12},
                                "referenced_tweets": [{"type": "quoted", "id": "88888"}],
                                "entities": {"urls": [{"expanded_url": "https://example.com/post"}]},
                            },
                            # Brand-new ID without created_at -> must be dropped
                            {
                                "id": "95002",
                                "author_id": "20",
                                "text": "New by_ids tweet missing created_at",
                            },
                        ],
                        "includes": {
                            "users": [
                                {"id": "10", "username": "alice_verified", "name": "Alice Verified"},
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "crypto",
                    "--list-tag", "bot_main",
                    "--list", str(list_p1),
                    "--byids", str(byids_p),
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            by_tid = {t["id"]: t for t in bdoc["tweets"]}
            self.assertEqual(set(by_tid.keys()), {"95001"})
            t1 = by_tid["95001"]
            self.assertEqual(t1["created_at_utc"], "2026-12-22T05:00:00Z")
            self.assertEqual(t1["text"], "Canonical note_tweet body")
            self.assertEqual(t1["username"], "alice_verified")
            self.assertEqual(t1["name"], "Alice Verified")
            self.assertEqual(t1["conversation_id"], "95001")
            self.assertEqual(t1["public_metrics"]["like_count"], 5)
            self.assertEqual(t1["public_metrics"]["bookmark_count"], 12)
            self.assertEqual(t1["referenced_tweets"], [{"type": "quoted", "id": "88888"}])
            self.assertEqual(t1["urls"], ["https://example.com/post"])
            self.assertIn("by_ids", t1["sources"])

    def test_mf3_cross_home_determinism_and_opt2_b3_prompt_hash_check(self) -> None:
        self.assertEqual(
            render_prompt._display_host_path(Path("/Users/alice/work/example/grok-packs/ai")),
            "~/work/example/grok-packs/ai",
        )
        self.assertEqual(
            render_prompt._display_host_path(Path("/home/box/data/grok-packs/crypto")),
            "~/data/grok-packs/crypto",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "rosters").mkdir()
            (root / "profiles").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
            raw["profile"] = "demo_home"
            raw["paths"]["roster_file"] = "rosters/demo.json"
            p_yml = root / "profiles" / "demo_home.yaml"
            p_yml.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

            fake_data_root = Path("/Users/fakeuser/custom_xwire_data")
            loaded = xwire_config.load_profile(
                profile_file=p_yml,
                project_root=root,
                data_root_arg=fake_data_root,
            )
            with mock.patch.dict(os.environ, {"HOME": "/tmp/sandbox_home_a"}):
                r1 = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "b1")
            with mock.patch.dict(os.environ, {"HOME": "/Users/fakeuser"}):
                r2 = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "b2")
            t1 = Path(r1["prompt_path"]).read_text(encoding="utf-8")
            t2 = Path(r2["prompt_path"]).read_text(encoding="utf-8")
            self.assertEqual(t1, t2)
            self.assertNotIn("/Users/fakeuser/", t1)
            self.assertIn("~/custom_xwire_data/grok-packs/example_ai/YYYY-MM-DD.json", t1)
            # Opt 2: B3 manifest-match branch verifies Box prompt body SHA-256
            self.assertIn("prompt.box_target_path", t1)
            self.assertIn("prompt.sha256", t1)


class TestPostCutoverRound3ReviewFixes(unittest.TestCase):
    """Regression tests for pagination continuity and empty payloads."""

    def test_mf1_unnumbered_slices_and_missing_intermediate_page_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Unnumbered slices in the same group must NOT collapse into a shared _default chain.
            slice_morning = root / "slice_morning.json"
            slice_morning.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "96001",
                                "author_id": "10",
                                "created_at": "2026-12-22T05:00:00Z",
                                "text": "Morning slice tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "10", "username": "alice"}]},
                        "meta": {"next_token": "tok_morning_more"},
                    }
                ),
                encoding="utf-8",
            )
            slice_afternoon = root / "slice_afternoon.json"
            slice_afternoon.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "96002",
                                "author_id": "20",
                                "created_at": "2026-12-22T06:00:00Z",
                                "text": "Afternoon slice tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "20", "username": "bob"}]},
                        "meta": {},
                    }
                ),
                encoding="utf-8",
            )
            # 2) Missing intermediate page (s1_p1 + s1_p3, missing p2) must fail closed.
            s1_p1 = root / "s1_p1.json"
            s1_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "96003",
                                "author_id": "30",
                                "created_at": "2026-12-22T07:00:00Z",
                                "text": "Page 1 tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "30", "username": "carol"}]},
                        "meta": {"next_token": "tok_p2"},
                    }
                ),
                encoding="utf-8",
            )
            s1_p3 = root / "s1_p3.json"
            s1_p3.write_text(json.dumps({"data": [], "meta": {}}), encoding="utf-8")

            # 3) Explicit cursor mismatch between p1.next_token and p2.pagination_token must fail closed.
            c_p1 = root / "cur_p1.json"
            c_p1.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "96004",
                                "author_id": "40",
                                "created_at": "2026-12-22T08:00:00Z",
                                "text": "Cursor p1 tweet",
                            }
                        ],
                        "includes": {"users": [{"id": "40", "username": "dave"}]},
                        "meta": {"next_token": "tok_expected_p2"},
                    }
                ),
                encoding="utf-8",
            )
            c_p2 = root / "cur_p2.json"
            c_p2.write_text(
                json.dumps({"data": [], "pagination_token": "tok_wrong_p2", "meta": {}}),
                encoding="utf-8",
            )

            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "ai",
                    "--list-tag", "ai_list",
                    "--list", str(slice_morning), str(slice_afternoon),
                    "--site", f"g2={s1_p1}", f"g2={s1_p3}", f"g3={c_p1}", f"g3={c_p2}",
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            self.assertEqual(bdoc["run_status"], "partial")
            self.assertEqual(set(bdoc["coverage"]["incomplete_groups"]), {"ai_list", "g2", "g3"})

            summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
            self.assertIn("slice_morning", summary["groups"]["ai_list"]["chains"])
            self.assertIn("slice_afternoon", summary["groups"]["ai_list"]["chains"])
            self.assertFalse(summary["groups"]["ai_list"]["chains"]["slice_morning"]["complete"])
            self.assertTrue(summary["groups"]["ai_list"]["chains"]["slice_afternoon"]["complete"])
            self.assertFalse(summary["groups"]["g2"]["chains"]["s1"]["sequence_ok"])
            self.assertFalse(summary["groups"]["g3"]["chains"]["cur"]["sequence_ok"])

    def test_mf2_malformed_payloads_mixed_data_errors_and_empty_override_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_obj = root / "g_empty_obj.json"
            empty_obj.write_text("{}", encoding="utf-8")
            null_payload = root / "g_null.json"
            null_payload.write_text("null", encoding="utf-8")
            msg_payload = root / "g_msg.json"
            msg_payload.write_text(json.dumps({"message": "truncated"}), encoding="utf-8")
            mixed_payload = root / "g_mixed.json"
            mixed_payload.write_text(
                json.dumps(
                    {
                        "data": [
                            {
                                "id": "96101",
                                "author_id": "10",
                                "created_at": "2026-12-22T09:00:00Z",
                                "text": "Partial tweet preserved despite errors array",
                            }
                        ],
                        "includes": {"users": [{"id": "10", "username": "alice"}]},
                        "errors": [{"detail": "Partial hydration failure"}],
                    }
                ),
                encoding="utf-8",
            )

            out_dir = root / "out"
            bundle = root / "bundle.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(BOX_TOOLS_DIR / "process_x_pages.py"),
                    "--profile", "crypto",
                    "--list-tag", "bot_main",
                    "--list", str(empty_obj),
                    "--site",
                    f"g_null={null_payload}",
                    f"g_msg={msg_payload}",
                    f"g_mixed={mixed_payload}",
                    "--run-status", "empty",  # Must NOT mask detected gaps!
                    "--start", "2026-12-22T00:00:00Z",
                    "--end", "2026-12-23T00:00:00Z",
                    "--out", str(out_dir),
                    "--export-bundle", str(bundle),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("WARNING: --run-status empty cannot mask detected coverage gaps", proc.stderr)
            bdoc = json.loads(bundle.read_text(encoding="utf-8"))
            self.assertEqual(bdoc["run_status"], "partial")
            self.assertEqual(bdoc["coverage"]["status"], "partial")
            self.assertEqual(
                set(bdoc["coverage"]["incomplete_groups"]),
                {"bot_main", "g_null", "g_msg", "g_mixed"},
            )
            # Partial valid tweet from mixed data+errors payload is still preserved!
            self.assertEqual([t["id"] for t in bdoc["tweets"]], ["96101"])


class TestPostCutoverRound4ReviewFixes(unittest.TestCase):
    """Regression tests for strict payload & cursor contract (5 negative cases + positive control)."""

    def _run_case(self, root: Path, name: str, p1_doc: dict, p2_doc: dict | None = None, *, p1_name: str = "s_p1.json", p2_name: str = "s_p2.json"):
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        p1 = d / p1_name
        p1.write_text(json.dumps(p1_doc), encoding="utf-8")
        pages = [str(p1)]
        if p2_doc is not None:
            p2 = d / p2_name
            p2.write_text(json.dumps(p2_doc), encoding="utf-8")
            pages.append(str(p2))
        out_dir = d / "out"
        bundle = d / "bundle.json"
        proc = subprocess.run(
            [
                sys.executable,
                str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai",
                "--list-tag", "ai_list",
                "--list", *pages,
                "--start", "2026-12-22T00:00:00Z",
                "--end", "2026-12-23T00:00:00Z",
                "--out", str(out_dir),
                "--export-bundle", str(bundle),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"{name}: {proc.stderr}")
        return json.loads(bundle.read_text(encoding="utf-8")), json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))

    def test_five_fail_closed_cases_and_positive_control(self) -> None:
        valid_p1 = {
            "data": [
                {
                    "id": "97001",
                    "author_id": "10",
                    "created_at": "2026-12-22T05:00:00Z",
                    "text": "Valid tweet p1",
                }
            ],
            "includes": {"users": [{"id": "10", "username": "alice"}]},
            "meta": {"result_count": 1, "next_token": "tok_p2"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # (1) List element is null
            b1, _ = self._run_case(root, "c1_null_elem", valid_p1, {"data": [None], "meta": {"result_count": 1}})
            self.assertEqual(b1["run_status"], "partial")
            self.assertIn("ai_list", b1["coverage"]["incomplete_groups"])
            self.assertEqual([t["id"] for t in b1["tweets"]], ["97001"])

            # (2) Unidentifiable record mixed with valid tweet -> preserves valid tweet, marks partial
            b2, _ = self._run_case(
                root,
                "c2_unidentified",
                valid_p1,
                {
                    "data": [
                        {"text": "unidentified"},
                        {"id": "97002", "author_id": "10", "created_at": "2026-12-22T06:00:00Z", "text": "Valid tweet p2"},
                    ],
                    "includes": {"users": [{"id": "10", "username": "alice"}]},
                    "meta": {"result_count": 2},
                },
            )
            self.assertEqual(b2["run_status"], "partial")
            self.assertIn("ai_list", b2["coverage"]["incomplete_groups"])
            self.assertEqual({t["id"] for t in b2["tweets"]}, {"97001", "97002"})

            # (3) meta.result_count contradicts raw record count
            b3, _ = self._run_case(root, "c3_count_mismatch", valid_p1, {"data": [], "meta": {"result_count": 2}})
            self.assertEqual(b3["run_status"], "partial")
            self.assertIn("ai_list", b3["coverage"]["incomplete_groups"])

            # (4) Non-string next_token (123) on terminal page
            b4, _ = self._run_case(
                root,
                "c4_non_str_next_token",
                valid_p1,
                {
                    "data": [
                        {"id": "97003", "author_id": "10", "created_at": "2026-12-22T07:00:00Z", "text": "Valid tweet p2"},
                    ],
                    "includes": {"users": [{"id": "10", "username": "alice"}]},
                    "meta": {"result_count": 1, "next_token": 123},
                },
            )
            self.assertEqual(b4["run_status"], "partial")
            self.assertIn("ai_list", b4["coverage"]["incomplete_groups"])
            self.assertEqual({t["id"] for t in b4["tweets"]}, {"97001", "97003"})

            # (5) Starting page p1 carries pagination_token (missing prefix)
            p1_with_cursor = {
                "data": [
                    {"id": "97004", "author_id": "10", "created_at": "2026-12-22T08:00:00Z", "text": "Skipped prefix tweet"},
                ],
                "includes": {"users": [{"id": "10", "username": "alice"}]},
                "pagination_token": "tok_skipped_prefix",
                "meta": {"result_count": 1},
            }
            b5, s5 = self._run_case(root, "c5_p1_with_cursor", p1_with_cursor)
            self.assertEqual(b5["run_status"], "partial")
            self.assertIn("ai_list", b5["coverage"]["incomplete_groups"])
            self.assertIn("starting_page_has_pagination_token", s5["groups"]["ai_list"]["chains"]["s"]["gap_reasons"])

            # Positive control: valid p1 -> p2 with matching cursor, reply/RT filter drop, out-of-window drop
            b_ok, s_ok = self._run_case(
                root,
                "pos_ok",
                {
                    "data": [
                        {"id": "97101", "author_id": "10", "created_at": "2026-12-22T05:00:00Z", "text": "In-window original"},
                        {"id": "97102", "author_id": "10", "created_at": "2026-12-22T05:30:00Z", "text": "RT @someone: pure rt"},
                        {"id": "97103", "author_id": "10", "created_at": "2026-12-21T20:00:00Z", "text": "Out-of-window valid tweet"},
                    ],
                    "includes": {"users": [{"id": "10", "username": "alice"}]},
                    "meta": {"result_count": 3, "next_token": "tok_p2"},
                },
                {
                    "data": [],
                    "pagination_token": "tok_p2",
                    "meta": {"result_count": 0},
                },
            )
            self.assertEqual(b_ok["run_status"], "complete")
            self.assertEqual(b_ok["coverage"]["incomplete_groups"], [])
            self.assertEqual([t["id"] for t in b_ok["tweets"]], ["97101"])
            self.assertEqual(s_ok["groups"]["ai_list"]["reply_rt_dropped"], 1)
            self.assertEqual(s_ok["groups"]["ai_list"]["out_of_window_dropped"], 1)

            # Defensive hardening (Round 4 optional items):
            # (a) Explicit meta.result_count: null fails closed
            b_null_rc, _ = self._run_case(
                root,
                "c6_null_result_count",
                valid_p1,
                {"data": [], "meta": {"result_count": None}},
            )
            self.assertEqual(b_null_rc["run_status"], "partial")
            self.assertIn("ai_list", b_null_rc["coverage"]["incomplete_groups"])

            # (b) Mismatched top-level and meta pagination_token fails closed
            b_ptok_mismatch, _ = self._run_case(
                root,
                "c7_ptok_mismatch",
                valid_p1,
                {
                    "data": [],
                    "pagination_token": "tok_p2",
                    "meta": {"result_count": 0, "pagination_token": "tok_other"},
                },
            )
            self.assertEqual(b_ptok_mismatch["run_status"], "partial")
            self.assertIn("ai_list", b_ptok_mismatch["coverage"]["incomplete_groups"])


if __name__ == "__main__":
    unittest.main()

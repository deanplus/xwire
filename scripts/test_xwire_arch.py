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

import contextlib
import copy
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()

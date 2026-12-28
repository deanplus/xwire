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
import time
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
from test_xwire_v2 import V2Safety
from test_box_v2 import V2Box
from test_box_v2_batch1 import TestBatch1StorageAndBootstrap
from test_box_v2_batch2 import TestBatch2V3AndConsumers
from test_xwire_coverage import V2Local

_X_SCHEME = "https://" + "x.com"


def legacy_example():
    """Retain v1 fixtures for diagnostic and optional-dependency regression tests."""
    raw = yaml.safe_load((REPO_ROOT / "profiles" / "example.yaml").read_text(encoding="utf-8"))
    box = raw["grok_box"]
    box["collection_policy"].pop("contract_version")
    deps = {d["name"]: d for d in box["runtime_deps"]}
    links = deps["check_links"]
    authors = dict(links, name="check_authors", source_in_repo="box_tools/check_authors.py",
                   box_target_path=links["box_target_path"].replace("check_links.py", "check_authors.py"))
    box["runtime_deps"] = [deps["process_x_pages"], links, authors]
    for dep in box["runtime_deps"]:
        dep["source_in_repo"] = dep["source_in_repo"].replace("/v2/", "/")
    for dep in box["runtime_deps"][1:]:
        dep["required"] = False
    return raw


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

        example_raw = legacy_example()
        bad_doc = copy.deepcopy(example_raw)
        bad_doc["xurl"]["default_budget_usd"] = 1.0
        bad_doc["xurl"]["search_reserve_usd"] = 1.5
        with self.assertRaises(xwire_config.ConfigError):
            xwire_config.validate_profile(bad_doc, project_root=REPO_ROOT)

    def test_path_escape_rejected(self) -> None:
        example_raw = legacy_example()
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
            roster.write_text(
                json.dumps(
                    {
                        "profile": "crypto",
                        "list_id": "1000000000000000002",
                        "roster_completeness": "complete_snapshot",
                        "handles": ["alice", "bob", "charlie"],
                    }
                ),
                encoding="utf-8",
            )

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
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"):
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
            roster.write_text(
                json.dumps(
                    {
                        "profile": "crypto",
                        "list_id": "1000000000000000002",
                        "roster_completeness": "complete_snapshot",
                        "handles": ["alice", "bob"],
                    }
                ),
                encoding="utf-8",
            )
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
            roster.write_text(
                json.dumps(
                    {
                        "profile": "crypto",
                        "list_id": "1000000000000000002",
                        "roster_completeness": "complete_snapshot",
                        "handles": ["alice"],
                    }
                ),
                encoding="utf-8",
            )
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

            raw = legacy_example()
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
            roster_box_dst = _box_path(manifest["roster"]["box_target_path"])
            roster_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / manifest["roster"]["source_in_repo"], roster_box_dst)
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

            raw = legacy_example()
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
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"):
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
            roster.write_text(
                json.dumps(
                    {
                        "profile": "crypto",
                        "list_id": "1000000000000000002",
                        "roster_completeness": "complete_snapshot",
                        "handles": ["alice", "bob"],
                    }
                ),
                encoding="utf-8",
            )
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
            roster.write_text(
                json.dumps(
                    {
                        "profile": "crypto",
                        "list_id": "1000000000000000002",
                        "roster_completeness": "complete_snapshot",
                        "handles": ["alice", "bob"],
                    }
                ),
                encoding="utf-8",
            )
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

            raw = legacy_example()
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
            roster_box_dst = _box_path(manifest["roster"]["box_target_path"])
            roster_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / manifest["roster"]["source_in_repo"], roster_box_dst)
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

            raw = legacy_example()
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
            roster_box_dst = _box_path(manifest["roster"]["box_target_path"])
            roster_box_dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / manifest["roster"]["source_in_repo"], roster_box_dst)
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

            raw = legacy_example()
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

            raw = legacy_example()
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

            raw = legacy_example()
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


class TestFullReviewFixesWS1toWS4(unittest.TestCase):
    """Comprehensive Plan v4 WS7 regression tests covering WS1, WS2, WS3, and WS4."""

    def _make_profile_yaml(self, base: dict, *, name: str, work_subdir: str, list_id: str, wiki_root: Path, legacy_subdir: str | None = None, max_results: int = 100) -> dict:
        doc = copy.deepcopy(base)
        doc["profile"] = name
        doc["source_identity"]["list_id"] = list_id
        doc["source_identity"]["list_tag_prefix"] = f"{name}_list"
        doc["paths"]["wiki_root"] = str(wiki_root)
        doc["paths"]["roster_file"] = f"rosters/{name}.json"
        doc["paths"]["grok_pack_subdir"] = f"grok-packs/{name}"
        if legacy_subdir is not None:
            doc["paths"]["legacy_grok_pack_subdir"] = legacy_subdir
        else:
            doc["paths"].pop("legacy_grok_pack_subdir", None)
        doc["xurl"]["work_subdir"] = work_subdir
        doc["xurl"]["max_results"] = max_results
        doc["grok_box"]["box_workdir"] = f"/home/box/{name}-daily"
        doc["grok_box"]["box_prompt_filename"] = f"grok-bot-{name}.md"
        for dep in doc["grok_box"]["runtime_deps"]:
            dep["box_target_path"] = f"/home/box/{name}-daily/tools/{dep['name']}.py"
        return doc

    def test_ws1_multi_profile_inventory_nested_override_symlinks_shared_seed_cli_credits_summary(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        orig_proj = xurl_daily.PROJECT_ROOT
        orig_data = xurl_daily.DATA_ROOT
        orig_wiki = xurl_daily.WIKI_ROOT
        orig_exp_wiki = xurl_daily._EXPLICIT_WIKI_ROOT
        orig_cache = xurl_daily.DEFAULT_SHARED_CACHE
        def _restore():
            xurl_daily.PROFILES.clear()
            xurl_daily.PROFILES.update(orig_profiles)
            xurl_daily.PROJECT_ROOT = orig_proj
            xurl_daily.DATA_ROOT = orig_data
            xurl_daily.WIKI_ROOT = orig_wiki
            xurl_daily._EXPLICIT_WIKI_ROOT = orig_exp_wiki
            xurl_daily.DEFAULT_SHARED_CACHE = orig_cache
        self.addCleanup(_restore)

        base_yaml = legacy_example()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            wiki_a = root / "wiki_a"
            wiki_b = root / "wiki_b"
            for d in (root / "profiles", root / "rosters", data_root, wiki_a, wiki_b):
                d.mkdir(parents=True, exist_ok=True)
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")

            (root / "rosters" / "ai.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")
            (root / "rosters" / "crypto.json").write_text(json.dumps({"handles": ["bob"]}), encoding="utf-8")

            ai_doc = self._make_profile_yaml(base_yaml, name="ai", work_subdir="ai-daily-xurl", list_id="1001", wiki_root=wiki_a, legacy_subdir="tmp/grok-ai")
            crypto_doc = self._make_profile_yaml(base_yaml, name="crypto", work_subdir="historical/crypto", list_id="1002", wiki_root=wiki_b, legacy_subdir="tmp/grok-crypto")
            (root / "profiles" / "ai.yaml").write_text(yaml.safe_dump(ai_doc, sort_keys=False), encoding="utf-8")
            (root / "profiles" / "crypto.yaml").write_text(yaml.safe_dump(crypto_doc, sort_keys=False), encoding="utf-8")

            # Same-name override profile pointing to a different work_root B
            override_doc = self._make_profile_yaml(base_yaml, name="crypto", work_subdir="override-crypto", list_id="1002", wiki_root=wiki_b, legacy_subdir="tmp/grok-crypto")
            override_file = root / "override_crypto.yaml"
            override_file.write_text(yaml.safe_dump(override_doc, sort_keys=False), encoding="utf-8")

            # Seed cost ledgers in ai, nested historical/crypto, and override-crypto
            for rel_dir, app_name, posts in (
                ("ai-daily-xurl/2026-12-25", "app1", 4),
                ("historical/crypto/2026-12-25", "app1", 6),
                ("override-crypto/2026-12-25", "app1", 2),
            ):
                lp = data_root / rel_dir / "cost_ledger.jsonl"
                lp.parent.mkdir(parents=True, exist_ok=True)
                lp.write_text(
                    json.dumps(
                        {
                            "kind": "call",
                            "ts_utc": "2026-12-25T02:00:00Z",
                            "utc_day": "2026-12-25",
                            "app": app_name,
                            "tag": "main",
                            "endpoint": "/2/tweets/search/recent",
                            "posts": posts,
                            "users": 0,
                            "post_ids": [f"{rel_dir}_{i}" for i in range(posts)],
                            "user_ids": [],
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )

            # Symlink file & symlink directory negatives outside data_root (must be skipped!)
            outside = root / "outside"
            (outside / "day").mkdir(parents=True)
            ext_ledger = outside / "day" / "cost_ledger.jsonl"
            ext_ledger.write_text(
                json.dumps({"kind": "call", "utc_day": "2026-12-25", "app": "app1", "posts": 999, "users": 0}) + "\n",
                encoding="utf-8",
            )
            os.symlink(outside, data_root / "symlink_dir")
            (data_root / "sym_wrap" / "2026-12-25").mkdir(parents=True)
            os.symlink(ext_ledger, data_root / "sym_wrap" / "2026-12-25" / "cost_ledger.jsonl")

            xurl_daily.PROJECT_ROOT = root
            xurl_daily.DATA_ROOT = data_root
            xurl_daily._EXPLICIT_WIKI_ROOT = None
            xurl_daily.DEFAULT_SHARED_CACHE = data_root / "xurl-daily" / "author_cache.json"

            # 1) Empty PROFILES -> CLI cost --all-profiles with same-name override retains nested A + B + ai
            xurl_daily.PROFILES.clear()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto",
                    "--profile-file", str(override_file),
                    "--data-root", str(data_root),
                    "cost", "--all-profiles", "--date", "2026-12-25",
                ])
            cost_out = json.loads(buf.getvalue())
            self.assertIn("ai", cost_out["per_profile_report_date"])
            self.assertIn("crypto", cost_out["per_profile_report_date"])
            self.assertIn("crypto(override)", cost_out["per_profile_report_date"])
            self.assertEqual(cost_out["combined_report_date_dedup"]["dedup_posts_utc_day"], 12)

            # 2) Recursive budget root discovery finds nested historical/crypto, skips symlink file/dir, dedups roots
            roots = xurl_daily._discover_budget_roots(data_root / "ai-daily-xurl" / "2026-12-25" / "cost_ledger.jsonl", data_root)
            self.assertIn((data_root / "historical" / "crypto").resolve(), roots)
            self.assertIn((data_root / "ai-daily-xurl").resolve(), roots)
            self.assertIn((data_root / "override-crypto").resolve(), roots)
            self.assertNotIn(outside.resolve(), roots)
            self.assertNotIn((data_root / "sym_wrap").resolve(), roots)

            # 3) _validate_digest_out protects nested work_root A even when override is active
            with self.assertRaises(SystemExit):
                xurl_daily._validate_digest_out(
                    data_root / "historical" / "crypto" / "2026-12-25" / "manifest.json",
                    data_root / "override-crypto" / "2026-12-25",
                    data_root / "xurl-daily" / "author_cache.json",
                )

            # 4) Malformed profiles/*.yaml fails closed (not silently skipped)
            bad_yml = root / "profiles" / "broken.yaml"
            bad_yml.write_text("schema_version: 999\nprofile: broken\n", encoding="utf-8")
            with self.assertRaises(SystemExit):
                xurl_daily._collect_profile_inventory(data_root=data_root, strict=True)
            bad_yml.unlink()

            # 5) Cross-profile shared author seeding with NO global WIKI_ROOT override + two distinct legacy dirs
            (wiki_a / "tmp" / "grok-ai").mkdir(parents=True)
            (wiki_a / "tmp" / "grok-ai" / "2026-12-24.json").write_text(
                json.dumps({"tweets": [{"id": "1", "author_id": "9001", "username": "ai_legacy_user"}]}),
                encoding="utf-8",
            )
            (wiki_b / "tmp" / "grok-crypto").mkdir(parents=True)
            (wiki_b / "tmp" / "grok-crypto" / "2026-12-24.json").write_text(
                json.dumps({"tweets": [{"id": "2", "author_id": "9002", "username": "crypto_leg_usr"}]}),
                encoding="utf-8",
            )
            (data_root / "grok-packs" / "ai").mkdir(parents=True)
            (data_root / "grok-packs" / "ai" / "2026-12-25.json").write_text(
                json.dumps({"tweets": [{"id": "3", "author_id": "9003", "username": "ai_new_user"}]}),
                encoding="utf-8",
            )
            xurl_daily.PROFILES.clear()
            xurl_daily._EXPLICIT_WIKI_ROOT = None
            seed_cache = root / "seeded_authors.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto",
                    "--data-root", str(data_root),
                    "seed-authors", "--cache-file", str(seed_cache),
                ])
            seeded = xurl_daily.load_author_cache(seed_cache)
            self.assertEqual(seeded["9001"]["username"], "ai_legacy_user")
            self.assertEqual(seeded["9002"]["username"], "crypto_leg_usr")
            self.assertEqual(seeded["9003"]["username"], "ai_new_user")

            # --no-default-packs disables all default scanning
            only_extra = root / "extra_seed.json"
            only_extra.write_text(json.dumps({"tweets": [{"id": "4", "author_id": "9004", "username": "extra_only"}]}), encoding="utf-8")
            seed_cache2 = root / "seeded_only_extra.json"
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "crypto", "--data-root", str(data_root),
                    "seed-authors", "--no-default-packs", "--from-file", str(only_extra), "--cache-file", str(seed_cache2),
                ])
            seeded2 = xurl_daily.load_author_cache(seed_cache2)
            self.assertEqual(set(seeded2.keys()), {"9004"})

            # 6) register-billing-root: top-level --data-root, subcommand --data-root, and conflicting both
            dr_a = root / "dr_a"
            dr_b = root / "dr_b"
            dr_a.mkdir()
            dr_b.mkdir()
            with contextlib.redirect_stdout(io.StringIO()):
                xurl_daily.main(["--data-root", str(dr_a), "register-billing-root", "--app", "app_top"])
            self.assertEqual(Path(xwire_config.read_billing_roots(root)["app_top"]["canonical_data_root"]).resolve(), dr_a.resolve())
            with contextlib.redirect_stdout(io.StringIO()):
                xurl_daily.main(["register-billing-root", "--app", "app_sub", "--data-root", str(dr_b)])
            self.assertEqual(Path(xwire_config.read_billing_roots(root)["app_sub"]["canonical_data_root"]).resolve(), dr_b.resolve())
            with self.assertRaises(SystemExit):
                xurl_daily.main(["--data-root", str(dr_a), "register-billing-root", "--app", "app_conflict", "--data-root", str(dr_b)])

            # 7) xurl_credits accepts custom profile names like example_ai
            cred_dir = root / "custom_cred_day"
            (cred_dir / "credit_runs").mkdir(parents=True)
            lg_custom = xurl_daily.CostLedger(cred_dir / "cost_ledger.jsonl")
            uid = "a" * 32
            receipt_doc = {
                "id": uid,
                "profile": "example_ai",
                "command": "fetch",
                "app": "app_custom",
                "state": "finished",
                "before": {"at": "2026-12-25T00:00:00Z", "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"},
                "after": {"at": "2026-12-25T00:01:00Z", "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"},
                "row_count": 0,
            }
            receipt_doc["sha256"] = xurl_credits._checksum(receipt_doc, [])
            (cred_dir / "credit_runs" / f"{uid}.json").write_text(json.dumps(receipt_doc), encoding="utf-8")
            obs = xurl_credits.collect_balance_observations(lg_custom)
            self.assertEqual(len(obs), 2)
            rec = xurl_credits.report(lg_custom)
            self.assertEqual(rec["runs"][0]["profile"], "example_ai")

            # 8) cmd_summary fails closed on corrupt/empty manifest.json, keeps orphan no-manifest compatibility
            bad_man_dir = root / "bad_man_day"
            bad_man_dir.mkdir()
            (bad_man_dir / "tweets_merged.json").write_text(json.dumps([{"id": "1", "text": "hi", "created_at_utc": "2026-12-25T00:00:00Z"}]), encoding="utf-8")
            (bad_man_dir / "manifest.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(SystemExit):
                xurl_daily.main(["--profile", "ai", "--data-root", str(data_root), "summary", "--out-dir", str(bad_man_dir), "--no-seed-local"])

            orphan_dir = root / "orphan_day"
            orphan_dir.mkdir()
            (orphan_dir / "tweets_merged.json").write_text(
                json.dumps([{"id": "1", "text": "orphan ok", "created_at_utc": "2026-12-25T00:00:00Z", "created_at_bj": "2026-12-25 08:00:00", "author_id": "10", "username": "alice", "url": "https://x.com/alice/status/1", "sources": ["ai_list_main"], "public_metrics": {}}]),
                encoding="utf-8",
            )
            buf_o = io.StringIO()
            with contextlib.redirect_stdout(buf_o):
                xurl_daily.main(["--profile", "ai", "--data-root", str(data_root), "summary", "--out-dir", str(orphan_dir), "--no-seed-local"])
            self.assertIn("orphan ok", buf_o.getvalue())

    def test_ws2_fx_hybrid_hardening_full_mode_cap_abort_and_roster_gate(self) -> None:
        orig_profiles = dict(xurl_daily.PROFILES)
        self.addCleanup(lambda: (xurl_daily.PROFILES.clear(), xurl_daily.PROFILES.update(orig_profiles)))
        start_dt = dt.datetime(2026, 12, 22, 8, 0, tzinfo=xurl_daily.TZ_BJ)
        end_dt = dt.datetime(2026, 12, 23, 8, 0, tzinfo=xurl_daily.TZ_BJ)
        now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)

        # 1) parse_handle_timeline: reposts, reposted_by, _public, _incomplete, facets, note_tweet, provider/fx_author
        good_doc = {
            "code": 200,
            "tweets": [
                {
                    "id": "90001",
                    "created_at": "2026-12-22T12:00:00Z",
                    "reposts": 17,
                    "likes": 40,
                    "is_note_tweet": True,
                    "raw_text": {
                        "text": "Long note tweet body",
                        "facets": [{"type": "url", "original": "https://t.co/abc", "replacement": "https://example.com/spec"}],
                    },
                    "author": {"id": "701", "screen_name": "alice_fx", "name": "Alice FX"},
                },
                {
                    "id": "90002",
                    "created_at": "2026-12-22T12:10:00Z",
                    "text": "Reposted item",
                    "reposted_by": {"screen_name": "alice_fx"},
                    "author": {"id": "702", "screen_name": "other"},
                },
            ],
        }
        parsed = xurl_fx.parse_handle_timeline(good_doc, "alice_fx", start_dt=start_dt, end_dt=end_dt)
        self.assertEqual(len(parsed["tweets"]), 1)
        tw = parsed["tweets"][0]
        self.assertEqual(tw["public_metrics"]["retweet_count"], 17)
        self.assertEqual(tw["provider"], "fxtwitter")
        self.assertEqual(tw["fx_author"]["username"], "alice_fx")
        self.assertEqual(tw["note_tweet"]["text"], "Long note tweet body")
        self.assertEqual(tw["entities"]["urls"][0]["expanded_url"], "https://example.com/spec")

        # Non-public & incomplete items must fail closed
        for bad_item in (
            {"id": "90003", "created_at": "2026-12-22T12:00:00Z", "text": "sec", "protected": True},
            {"id": "90004", "created_at": "2026-12-22T12:00:00Z", "text": "cut", "truncated": True},
        ):
            with self.assertRaises(ValueError):
                xurl_fx.parse_handle_timeline({"code": 200, "tweets": [bad_item]}, "alice_fx", start_dt=start_dt, end_dt=end_dt)

        # harvest_authors_from_tweets must NEVER promote fxtwitter to entity_url(3); merge_and_dedup_tweets falls back to fx_author when author_id absent
        c_mem: dict = {}
        xurl_daily.harvest_authors_from_tweets([tw], c_mem)
        self.assertEqual(c_mem["701"]["source"], "fxtwitter")
        tw_no_aid = {"id": "90005", "text": "no aid", "created_at": "2026-12-22T12:00:00Z", "provider": "fxtwitter", "fx_author": {"username": "no_aid_user", "name": "NA", "source": "fxtwitter"}, "public_metrics": {}}
        merged_no_aid = xurl_daily.merge_and_dedup_tweets([{"tag": "ai_list_main", "tweets": [tw_no_aid]}], {})
        self.assertEqual(merged_no_aid[0]["username"], "no_aid_user")
        self.assertEqual(merged_no_aid[0]["url"], "https://x.com/no_aid_user/status/90005")

        # 2) HTTP 400/401/403/405/422 -> contract_error; all-404/410 -> contract_error; JSON code=429 -> circuit breaker
        for code in (400, 401, 403, 405, 422):
            def _fake_subproc(cmd, **kw):
                return subprocess.CompletedProcess(cmd, 0, stdout=str(code).encode("ascii"))
            with mock.patch.object(subprocess, "run", side_effect=_fake_subproc):
                doc, err = xurl_fx._request_endpoint("user/alice/tweets", time.monotonic() + 5.0, threading.Event())
            self.assertIsNone(doc)
            self.assertEqual(err, f"contract_error:http_{code}")

        res_all404 = xurl_fx.fetch_handle_timelines(["alice", "bob"], start_dt=start_dt, end_dt=end_dt, request_fn=lambda *a, **k: (None, "http_404"))
        self.assertEqual(res_all404["failed_handles"], [])
        self.assertEqual(set(res_all404["contract_error_handles"]), {"alice", "bob"})

        # JSON body code=429 trips stopped immediately
        def _fake_json429(cmd, **kw):
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text(json.dumps({"code": 429, "message": "rate limit"}), encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"200")
        ev = threading.Event()
        with mock.patch.object(subprocess, "run", side_effect=_fake_json429):
            doc429, err429 = xurl_fx._request_endpoint("user/alice/tweets", time.monotonic() + 5.0, ev)
        self.assertIsNone(doc429)
        self.assertEqual(err429, "rate_limited")
        self.assertTrue(ev.is_set())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            complete_ai_roster = root / "ai_complete.json"
            complete_ai_roster.write_text(
                json.dumps({"profile": "ai", "list_id": "1000000000000000001", "roster_completeness": "complete_snapshot", "handles": ["alice", "bob", "carol"]}),
                encoding="utf-8",
            )
            partial_ai_roster = root / "ai_partial.json"
            partial_ai_roster.write_text(
                json.dumps({"profile": "ai", "list_id": "1000000000000000001", "roster_completeness": "partial_seed", "handles": ["alice"]}),
                encoding="utf-8",
            )
            wrong_prof_roster = root / "wrong_prof.json"
            wrong_prof_roster.write_text(
                json.dumps({"profile": "crypto", "list_id": "1000000000000000001", "roster_completeness": "partial_seed", "handles": ["alice"]}),
                encoding="utf-8",
            )

            # 3) --no-fx / XURL_NO_FX=1 / --auth oauth2 block fx-hybrid BEFORE budget_policy.json
            for extra_args, extra_env in (
                (["--no-fx"], {}),
                ([], {"XURL_NO_FX": "1"}),
                (["--auth", "oauth2", "--username", "me"], {}),
            ):
                blk_dir = root / f"blk_{len(extra_args)}_{extra_env.get('XURL_NO_FX', '0')}"
                with mock.patch.dict(os.environ, extra_env), self.assertRaises(SystemExit):
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                        "--roster-file", str(complete_ai_roster), "--cutoff", "2026-12-23 08:00:00",
                        "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(blk_dir), "--no-seed-local",
                    ] + extra_args)
                self.assertFalse((blk_dir / "budget_policy.json").exists())

            # 4) ProxyConfigError fails closed to last_failed_run.json (preflight_blocked), 0 paid calls
            proxy_dir = root / "proxy_blk"
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "sh.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_daily, "resolve_proxy_plan", side_effect=xurl_daily.ProxyConfigError("bad proxy")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm_p:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                        "--roster-file", str(complete_ai_roster), "--cutoff", "2026-12-23 08:00:00",
                        "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(proxy_dir), "--no-seed-local",
                    ])
            self.assertEqual(cm_p.exception.code, 1)
            self.assertEqual(json.loads((proxy_dir / "last_failed_run.json").read_text())["run_status"], "preflight_blocked")

            # 5) In-memory cache sync prevents redundant /2/users paid lookup, AND passes curl_env/curl_noproxy
            captured_fx_kwargs: dict = {}
            def _capture_fx(*a, **kw):
                captured_fx_kwargs.update(kw)
                return {
                    "tweets": [{"id": "91001", "text": "fx post", "created_at": "2026-12-22T12:00:00Z", "author_id": "8801", "provider": "fxtwitter", "fx_author": {"username": "fx_alice", "name": "Alice", "source": "fxtwitter"}, "public_metrics": {"like_count": 50}}],
                    "authors": {"8801": {"username": "fx_alice", "name": "Alice", "source": "fxtwitter", "updated_at": "2026-12-23T00:00:00Z"}},
                    "succeeded_handles": ["alice", "bob", "carol"],
                    "failed_handles": [],
                    "contract_error_handles": [],
                    "truncated_handles": [],
                    "errors": {},
                    "rate_limited": False,
                }
            fake_plan = xurl_daily.ProxyPlan(xurl_env={"X": "1"}, curl_env={"C": "2"}, curl_noproxy="localhost", source="test", redacted_url="http://127.0.0.1:7890", use_proxy=True)
            sync_dir = root / "cache_sync_dir"
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "sh2.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_daily, "resolve_proxy_plan", return_value=fake_plan), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", side_effect=_capture_fx), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=AssertionError("redundant /2/users must not run")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                    "--roster-file", str(complete_ai_roster), "--cutoff", "2026-12-23 08:00:00",
                    "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(sync_dir),
                    "--cache-file", str(root / "sync_cache.json"), "--no-seed-local", "--resolve-authors", "all",
                ])
            self.assertEqual(captured_fx_kwargs["env"], {"C": "2"})
            self.assertEqual(captured_fx_kwargs["noproxy"], "localhost")
            self.assertEqual(json.loads((sync_dir / "manifest.json").read_text())["author_resolution"]["api_resolved"], 0)

            # 6) --mode full hitting --fx-max-fallback-handles: strictly 0 reservations / 0 paid calls (search+gap+authors), protects prior snapshot!
            cap_dir = root / "cap_full_dir"
            fx_cap_res = {
                "tweets": [{"id": "92001", "text": "free partial", "created_at": "2026-12-22T12:00:00Z", "author_id": "8999", "provider": "fxtwitter", "public_metrics": {"like_count": 99}}],
                "authors": {},
                "succeeded_handles": ["alice"],
                "failed_handles": ["bob", "carol"],
                "contract_error_handles": [],
                "truncated_handles": [],
                "errors": {"bob": "http_500", "carol": "http_500"},
                "rate_limited": False,
            }
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "sh3.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_cap_res), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=AssertionError("cap abort must make 0 paid X calls in full mode")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm_cap:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "full", "--list-backend", "fx-hybrid",
                        "--roster-file", str(complete_ai_roster), "--fx-max-fallback-handles", "1",
                        "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 06:00:00",
                        "--out-dir", str(cap_dir), "--cache-file", str(root / "cap_c.json"),
                        "--no-seed-local", "--resolve-authors", "all",
                    ])
            self.assertEqual(cm_cap.exception.code, 1)
            self.assertFalse((cap_dir / "manifest.json").exists())
            self.assertTrue((cap_dir / "manifest.partial.json").exists())
            p_man = json.loads((cap_dir / "manifest.partial.json").read_text())
            self.assertTrue(p_man["fx_hybrid"]["fallback_cap_exceeded"])
            self.assertEqual(p_man["cost"]["total_calls"], 0)
            self.assertTrue(all(g["status"] == "skipped_fx_fallback_cap" for g in p_man["groups"] if g["tag"] != "ai_list_main"))

            # 7) Roster gate: partial_seed rejected by default, conflicting profile rejected even with --allow-partial-roster,
            #    --allow-partial-roster marks partial and survives cmd_merge reload, and --reuse-existing discloses completeness warning!
            with self.assertRaises(SystemExit):
                xurl_daily.main(["--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid", "--roster-file", str(partial_ai_roster), "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(root / "r_deny"), "--no-seed-local"])
            with self.assertRaises(SystemExit):
                xurl_daily.main(["--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid", "--roster-file", str(wrong_prof_roster), "--allow-partial-roster", "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(root / "r_wrong"), "--no-seed-local"])

            part_dir = root / "partial_roster_run"
            fx_one = {
                "tweets": [{"id": "93001", "text": "partial roster tweet", "created_at": "2026-12-22T12:00:00Z", "author_id": "101", "provider": "fxtwitter", "fx_author": {"username": "alice", "name": "A", "source": "fxtwitter"}, "public_metrics": {}}],
                "authors": {"101": {"username": "alice", "name": "A", "source": "fxtwitter", "updated_at": "2026-12-23T00:00:00Z"}},
                "succeeded_handles": ["alice"], "failed_handles": [], "contract_error_handles": [], "truncated_handles": [], "errors": {}, "rate_limited": False,
            }
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "sh4.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_one), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                    "--roster-file", str(partial_ai_roster), "--allow-partial-roster",
                    "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(part_dir), "--cache-file", str(root / "pr_c.json"),
                    "--no-seed-local", "--resolve-authors", "none",
                ])
                xurl_daily.main(["--profile", "ai", "merge", "--out-dir", str(part_dir), "--cache-file", str(root / "pr_c.json"), "--no-seed-local"])
            pm_after_merge = json.loads((part_dir / "manifest.json").read_text())
            self.assertEqual(pm_after_merge["run_status"], "partial")
            self.assertIn("ai_list_main", pm_after_merge["coverage"]["incomplete_groups"])

            # Reuse disclosure on pre-gate/partial fx-hybrid snapshot
            reuse_buf = io.StringIO()
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared_state" / "sh4.json"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    contextlib.redirect_stdout(reuse_buf), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "ai", "collect", "--offline-only", "--list-backend", "fx-hybrid",
                    "--date", "2026-12-23",
                    "--out-dir", str(part_dir), "--cache-file", str(root / "pr_c.json"), "--no-seed-local",
                ])
            self.assertIn("Roster warning", reuse_buf.getvalue())
            self.assertIn("Roster warning:", (part_dir / "digest.md").read_text(encoding="utf-8"))

            # Prior valid snapshot with empty list + non-empty search MUST be protected on fallback-cap rerun!
            prot_dir = root / "prot_empty_list_search"
            prot_dir.mkdir()
            prev_tweets = json.dumps([
                {"id": "94001", "created_at_utc": "2026-12-22T10:00:00Z", "created_at_bj": "2026-12-22 18:00:00", "window_bucket": "main", "text": "search hit", "author_id": "201", "username": "s_user", "url": "https://x.com/s_user/status/94001", "sources": ["g1a_tools"], "public_metrics": {}}
            ])
            prev_sha = hashlib.sha256(prev_tweets.encode("utf-8")).hexdigest()
            (prot_dir / "tweets_merged.json").write_text(prev_tweets, encoding="utf-8")
            (prot_dir / "manifest.json").write_text(json.dumps({
                "profile": "ai", "report_date": "2026-12-23", "run_id": "prev1", "fetch_baseline_id": "prev1",
                "run_status": "complete", "tweets_file": "tweets_merged.json", "tweets_sha256": prev_sha,
                "cutoff_bj": "2026-12-23T08:00:00+08:00", "window_start_bj": "2026-12-22T08:00:00+08:00",
                "merged_unique_tweets": 1, "fetch_groups": [{"tag": "ai_list_main", "raw_count": 0, "status": "empty"}, {"tag": "g1a_tools", "raw_count": 1, "status": "complete"}],
                "groups": [{"tag": "ai_list_main", "raw_count": 0, "status": "empty"}, {"tag": "g1a_tools", "raw_count": 1, "status": "complete"}],
            }), encoding="utf-8")
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared_state" / "sh5.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_cap_res), \
                    mock.patch.object(xurl_daily, "_call_xurl", side_effect=AssertionError("0 paid X calls")), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm_prot:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "full", "--list-backend", "fx-hybrid",
                        "--roster-file", str(complete_ai_roster), "--fx-max-fallback-handles", "1",
                        "--cutoff", "2026-12-23 08:01:00", "--prev-cutoff", "2026-12-22 08:00:00",
                        "--out-dir", str(prot_dir), "--cache-file", str(root / "pr2_c.json"),
                        "--no-seed-local", "--resolve-authors", "all",
                    ])
            self.assertEqual(cm_prot.exception.code, 1)
            self.assertEqual(json.loads((prot_dir / "manifest.json").read_text())["run_id"], "prev1")
            self.assertTrue((prot_dir / "manifest.partial.json").exists())

    def test_ws3_process_x_pages_canonical_counts_and_box_checkers_txt_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1) Canonical clipped UTC-hour partition (25 buckets, Grok AI live shape 22:44:08Z -> 22:44:08Z)
            start_s = "2026-12-23T22:44:08Z"
            end_s = "2026-12-24T22:44:08Z"
            p1 = root / "list_p1.json"
            p2 = root / "list_p2.json"
            # Duplicate tweet 101 across p1 & p2 must NOT be double-counted!
            p1.write_text(json.dumps({
                "data": [{"id": "101", "author_id": "10", "created_at": "2026-12-23T22:50:00Z", "text": "hello"}],
                "includes": {"users": [{"id": "10", "username": "alice"}]},
                "meta": {"result_count": 1, "next_token": "tok2"},
            }), encoding="utf-8")
            p2.write_text(json.dumps({
                "data": [{"id": "101", "author_id": "10", "created_at": "2026-12-23T22:50:00Z", "text": "hello"}],
                "includes": {"users": [{"id": "10", "username": "alice"}]},
                "pagination_token": "tok2",
                "meta": {"result_count": 1},
            }), encoding="utf-8")
            spans = []
            h = dt.datetime(2026, 12, 23, 22, 0, tzinfo=dt.timezone.utc)
            s_dt = dt.datetime(2026, 12, 23, 22, 44, 8, tzinfo=dt.timezone.utc)
            e_dt = dt.datetime(2026, 12, 24, 22, 44, 8, tzinfo=dt.timezone.utc)
            while h < e_dt:
                bs, be = max(s_dt, h), min(e_dt, h + dt.timedelta(hours=1))
                spans.append({"start": bs.strftime("%Y-%m-%dT%H:%M:%SZ"), "end": be.strftime("%Y-%m-%dT%H:%M:%SZ"), "tweet_count": 1 if bs == s_dt else 0})
                h += dt.timedelta(hours=1)
            self.assertEqual(len(spans), 25)
            # Duplicate identical canonical span must deduplicate cleanly
            c_ok = root / "counts_ok.json"
            c_ok.write_text(json.dumps({"data": spans + [spans[0]], "meta": {"total_tweet_count": 1}}), encoding="utf-8")
            out_ok = root / "out_ok"
            b_ok = root / "b_ok.json"
            proc = subprocess.run([
                sys.executable, str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai", "--list-tag", "ai_list", "--list", str(p1), str(p2),
                "--counts", str(c_ok), "--start", start_s, "--end", end_s,
                "--out", str(out_ok), "--export-bundle", str(b_ok),
            ], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(b_ok.read_text())["run_status"], "complete")
            self.assertEqual(json.loads((out_ok / "summary.json").read_text())["counts_reconciliation"]["actual_list_total"], 1)

            # 2) Contradictory sub-hour buckets ([10:00,10:30)=1, [10:30,11:00)=1 vs 2 tweets in first half-hour) -> rejected!
            sub_p = root / "sub_p1.json"
            sub_p.write_text(json.dumps({
                "data": [
                    {"id": "201", "author_id": "10", "created_at": "2026-12-24T10:05:00Z", "text": "a"},
                    {"id": "202", "author_id": "10", "created_at": "2026-12-24T10:10:00Z", "text": "b"},
                ],
                "meta": {"result_count": 2},
            }), encoding="utf-8")
            c_sub = root / "counts_sub.json"
            c_sub.write_text(json.dumps({
                "data": [
                    {"start": "2026-12-24T10:00:00Z", "end": "2026-12-24T10:30:00Z", "tweet_count": 1},
                    {"start": "2026-12-24T10:30:00Z", "end": "2026-12-24T11:00:00Z", "tweet_count": 1},
                ]
            }), encoding="utf-8")
            b_sub = root / "b_sub.json"
            out_sub = root / "out_sub"
            subprocess.run([
                sys.executable, str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai", "--list-tag", "ai_list", "--list", str(sub_p),
                "--counts", str(c_sub), "--start", "2026-12-24T10:00:00Z", "--end", "2026-12-24T11:00:00Z",
                "--run-status", "complete", "--out", str(out_sub), "--export-bundle", str(b_sub),
            ], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(b_sub.read_text())["run_status"], "partial")
            self.assertTrue(any("counts_non_canonical_span" in e for e in json.loads((out_sub / "summary.json").read_text())["counts_reconciliation"]["errors"]))

            # 3) by_ids error page forces partial; page_num: true rejected
            bad_byids = root / "bad_byids.json"
            bad_byids.write_text(json.dumps({"errors": [{"detail": "not found"}]}), encoding="utf-8")
            bool_page = root / "bool_chain.json"
            bool_page.write_text(json.dumps({"slice_id": "s1", "page_num": True, "data": [], "meta": {"result_count": 0}}), encoding="utf-8")
            b_err = root / "b_err.json"
            subprocess.run([
                sys.executable, str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai", "--list-tag", "ai_list", "--list", str(bool_page), "--byids", str(bad_byids),
                "--start", "2026-12-24T10:00:00Z", "--end", "2026-12-24T11:00:00Z",
                "--out", str(root / "out_err"), "--export-bundle", str(b_err),
            ], capture_output=True, text=True, check=True)
            b_err_doc = json.loads(b_err.read_text())
            self.assertEqual(b_err_doc["run_status"], "partial")
            self.assertIn("by_ids", b_err_doc["coverage"]["incomplete_groups"])
            self.assertIn("ai_list", b_err_doc["coverage"]["incomplete_groups"])

            # 4) check_links.py & check_authors.py: Plan v4 extension-driven + --include-json-txt contract
            mixed_dir = root / "mixed_work"
            mixed_dir.mkdir()
            (mixed_dir / "tweets.json").write_text(json.dumps([
                {"id": "555", "text": "verified tweet", "author": {"username": "real_alice"}, "fx_quote": {"id": "556", "text": "quoted", "fx_author": {"username": "quoted_bob"}}},
            ]), encoding="utf-8")
            # /2/users object with created_at + public_metrics MUST NOT count as fetched tweet!
            (mixed_dir / "users_resp.json").write_text(json.dumps({
                "data": [{"id": "777", "username": "only_user", "created_at": "2020-01-01T00:00:00Z", "public_metrics": {"followers_count": 100}}],
            }), encoding="utf-8")
            # AI postproc-run.txt shape: starts with '{' followed by non-JSON log line
            (mixed_dir / "postproc-run.txt").write_text('{"merged_unique_tweets": 1}\nINFO finished successfully\n', encoding="utf-8")
            # Crypto 2026-12-14..17 legacy wrapped page shape: starts with '{' + trailing tool text
            (mixed_dir / "legacy_wrapped.txt").write_text('{"data": [{"id": "888", "text": "wrapped"}]} [bytes omitted]\n', encoding="utf-8")
            # digest.md containing unverified external status link (must NOT count as evidence!)
            (mixed_dir / "digest.md").write_text("See https://x.com/fake/status/999\n", encoding="utf-8")

            good_brief = root / "good_brief.md"
            good_brief.write_text("Main: https://x.com/real_alice/status/555 and https://x.com/quoted_bob/status/556\n", encoding="utf-8")

            # Default directory walk skips .txt/.md cleanly and passes!
            for tool in ("check_links.py", "check_authors.py"):
                r_ok = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(good_brief), str(mixed_dir)], capture_output=True, text=True, check=False)
                self.assertEqual(r_ok.returncode, 0, f"{tool}: {r_ok.stdout} {r_ok.stderr}")
                doc = json.loads(r_ok.stdout)
                self.assertTrue(doc["ok"])
                self.assertEqual(doc["structured_files_parsed"], 2)
                self.assertTrue(any("postproc-run.txt" in x for x in doc["ignored_non_structured_files"]))
                self.assertTrue(any("legacy_wrapped.txt" in x for x in doc["ignored_non_structured_files"]))

            # --include-json-txt on mixed_dir MUST fail closed on postproc-run.txt & legacy_wrapped.txt
            for tool in ("check_links.py", "check_authors.py"):
                r_strict = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), "--include-json-txt", str(good_brief), str(mixed_dir)], capture_output=True, text=True, check=False)
                self.assertEqual(r_strict.returncode, 1, tool)
                self.assertTrue(len(json.loads(r_strict.stdout)["parse_errors"]) >= 2)

            # Pure JSON .txt directory (Crypto 2026-12-24 shape): fails closed in default walk (0 structured files), passes with --include-json-txt or explicit .txt!
            txt_only_dir = root / "crypto_2026_12_24"
            txt_only_dir.mkdir()
            pure_txt = txt_only_dir / "list_p1.txt"
            pure_txt.write_text(json.dumps({"data": [{"id": "555", "text": "t", "author_id": "10"}], "includes": {"users": [{"id": "10", "username": "real_alice"}]}}), encoding="utf-8")
            brief_555 = root / "brief_555.md"
            brief_555.write_text("https://x.com/real_alice/status/555\n", encoding="utf-8")
            for tool in ("check_links.py", "check_authors.py"):
                r_def = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(brief_555), str(txt_only_dir)], capture_output=True, text=True, check=False)
                self.assertEqual(r_def.returncode, 1)
                self.assertEqual(json.loads(r_def.stdout)["structured_files_parsed"], 0)
                r_opt = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), "--include-json-txt", str(brief_555), str(txt_only_dir)], capture_output=True, text=True, check=False)
                self.assertEqual(r_opt.returncode, 0, r_opt.stdout)
                r_exp = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(brief_555), str(pure_txt)], capture_output=True, text=True, check=False)
                self.assertEqual(r_exp.returncode, 0, r_exp.stdout)

            # Reject /2/users id (777), digest.md id (999), fabricated id (404), and /i/web/status/555
            bad_brief = root / "bad_brief.md"
            bad_brief.write_text("https://x.com/only_user/status/777 https://x.com/fake/status/999 https://x.com/i/web/status/555\n", encoding="utf-8")
            r_cl_bad = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / "check_links.py"), str(bad_brief), str(mixed_dir)], capture_output=True, text=True, check=False)
            self.assertEqual(r_cl_bad.returncode, 1)
            self.assertEqual(json.loads(r_cl_bad.stdout)["missing_from_assets"], ["777", "999"])
            r_ca_bad = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / "check_authors.py"), str(bad_brief), str(mixed_dir)], capture_output=True, text=True, check=False)
            self.assertEqual(r_ca_bad.returncode, 1)
            ca_doc = json.loads(r_ca_bad.stdout)
            self.assertEqual(len(ca_doc["unverified_pairs"]), 2)
            self.assertEqual(len(ca_doc["anonymous_links"]), 1)

            # Empty .jsonl and explicit .md file fail closed into parse_errors
            empty_jsonl = root / "empty.jsonl"
            empty_jsonl.write_text("\n   \n", encoding="utf-8")
            for tool in ("check_links.py", "check_authors.py"):
                r_ej = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(brief_555), str(empty_jsonl)], capture_output=True, text=True, check=False)
                self.assertEqual(r_ej.returncode, 1)
                self.assertTrue(json.loads(r_ej.stdout)["parse_errors"])
                r_md = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(brief_555), str(mixed_dir / "digest.md")], capture_output=True, text=True, check=False)
                self.assertEqual(r_md.returncode, 1)
                self.assertTrue(json.loads(r_md.stdout)["parse_errors"])

    def test_ws4_config_preflight_cli_symlink_box_root_and_export_roster(self) -> None:
        base_yaml = legacy_example()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(REPO_ROOT / "templates", root / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", root / "box_tools")
            (root / "profiles").mkdir()
            (root / "rosters").mkdir()
            (root / "rosters" / "demo.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")

            # 1) Trailing slash in box_workdir normalizes cleanly; invalid paths, collisions, string 'false', bad max_results rejected
            ok_raw = copy.deepcopy(base_yaml)
            ok_raw["profile"] = "demo"
            ok_raw["paths"]["roster_file"] = "rosters/demo.json"
            ok_raw["grok_box"]["box_workdir"] = "/home/box/demo-daily/"
            ok_raw["xurl"]["max_results"] = 50
            loaded_ok = xwire_config.validate_profile(ok_raw, project_root=root)
            self.assertEqual(loaded_ok["grok_box"]["box_workdir"], "/home/box/demo-daily")
            self.assertEqual(xwire_config.to_xurl_profile_dict(loaded_ok)["list_max_results"], 50)

            for mut_fn in (
                lambda d: d["grok_box"].__setitem__("box_workdir", "/home/box/../escape"),
                lambda d: d["grok_box"]["runtime_deps"][0].__setitem__("required", "false"),
                lambda d: d["grok_box"].__setitem__("box_roster_path", d["grok_box"]["runtime_deps"][0]["box_target_path"]),
                lambda d: d["xurl"].__setitem__("max_results", 5),
                lambda d: d["xurl"].__setitem__("max_results", True),
            ):
                bad = copy.deepcopy(ok_raw)
                mut_fn(bad)
                with self.assertRaises(xwire_config.ConfigError):
                    xwire_config.validate_profile(bad, project_root=root)

            # 2) Render + verify_box_preflight rejects string 'false', missing Box roster, required_dep_names, --box-root symlink escape
            prof_yml = root / "profiles" / "demo.yaml"
            prof_yml.write_text(yaml.safe_dump(ok_raw, sort_keys=False), encoding="utf-8")
            loaded = xwire_config.load_profile(profile_file=prof_yml, project_root=root)
            res = render_prompt.render_profile(loaded, project_root=root, out_dir=root / "build")
            manifest = res["manifest"]
            self.assertIn("box_target_path", manifest["roster"])

            # Malformed runtime_deps entry & string 'false' handled safely into blocking_errors (never crashes!)
            m_mal = copy.deepcopy(manifest)
            m_mal["runtime_deps"].append("not_a_dict")
            m_mal["runtime_deps"][0]["required"] = "false"
            pf_mal = render_prompt.verify_box_preflight(m_mal, lambda _: None, repo_root=root, expected_profile=loaded)
            self.assertFalse(pf_mal["ok"])
            self.assertTrue(any("non-boolean" in e for e in pf_mal["blocking_errors"]))

            # CLI --verify-preflight with --box-root valid vs symlink escape
            box_root = root / "sim_box"
            def _stage(bp: str, src: Path):
                dst = box_root / bp.lstrip("/")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            _stage(manifest["prompt"]["box_target_path"], Path(res["prompt_path"]))
            _stage(manifest["roster"]["box_target_path"], root / manifest["roster"]["source_in_repo"])
            for dep in manifest["runtime_deps"]:
                _stage(dep["box_target_path"], root / dep["source_in_repo"])

            with mock.patch.object(xwire_config, "PROJECT_ROOT", root):
                buf_pf = io.StringIO()
                with contextlib.redirect_stdout(buf_pf):
                    render_prompt.main(["--verify-preflight", res["manifest_path"], "--box-root", str(box_root)])
                pf_cli = json.loads(buf_pf.getvalue())
                self.assertTrue(pf_cli["ok"], pf_cli)
                self.assertEqual(pf_cli["mode"], "box_root")

                # Replace roster on Box with symlink pointing outside -> must exit 1!
                roster_on_box = box_root / manifest["roster"]["box_target_path"].lstrip("/")
                ext_target = root / "outside_roster.json"
                shutil.copyfile(roster_on_box, ext_target)
                roster_on_box.unlink()
                os.symlink(ext_target, roster_on_box)
                with self.assertRaises(SystemExit) as cm_sym, contextlib.redirect_stdout(io.StringIO()):
                    render_prompt.main(["--verify-preflight", res["manifest_path"], "--box-root", str(box_root)])
                self.assertEqual(cm_sym.exception.code, 1)

            # 3) CLI --export-roster (fallback rejects --complete-snapshot; markdown_table accepts)
            fb_md = root / "fb.md"
            fb_md.write_text("from:alice from:bob\n", encoding="utf-8")
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                render_prompt.main(["--export-roster", str(fb_md), "--roster-out", str(root / "out_fb.json"), "--profile", "demo", "--list-id", "12345", "--complete-snapshot"])
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                render_prompt.main(["--export-roster", str(fb_md), "--roster-out", str(root / "out_fb.json"), "--profile", "demo", "--list-id", "12345"])
            fb_doc = json.loads((root / "out_fb.json").read_text())
            self.assertEqual(fb_doc["parse_mode"], "from_regex_fallback")
            self.assertEqual(fb_doc["roster_completeness"], "partial_seed")

            tbl_md = root / "tbl.md"
            tbl_md.write_text("| Handle | Note |\n| --- | --- |\n| @alice | A |\n| @bob | B |\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                render_prompt.main(["--export-roster", str(tbl_md), "--roster-out", str(root / "out_tbl.json"), "--profile", "demo", "--list-id", "12345", "--complete-snapshot"])
            tbl_doc = json.loads((root / "out_tbl.json").read_text())
            self.assertEqual(tbl_doc["parse_mode"], "markdown_table")
            self.assertEqual(tbl_doc["roster_completeness"], "complete_snapshot")

            # 4) CLI --check-drift returns 0 when matched, 2 when drifted
            sync_dir = root / "sync_state"
            sync_dir.mkdir()
            prompt_file = Path(res["prompt_path"])
            prompt_txt = prompt_file.read_text(encoding="utf-8")
            (sync_dir / "demo.json").write_text(json.dumps({"last_verified_box_sha256": render_prompt.sha256_bytes(prompt_txt.encode("utf-8")), "last_verified_box_text": prompt_txt}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                render_prompt.main(["--check-drift", "demo", "--box-prompt-file", str(prompt_file), "--sync-state-dir", str(sync_dir)])
            drifted_file = root / "drifted.md"
            drifted_file.write_text(prompt_txt + "\n# local edit\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as cm_dr, contextlib.redirect_stdout(io.StringIO()):
                render_prompt.main(["--check-drift", "demo", "--box-prompt-file", str(drifted_file), "--sync-state-dir", str(sync_dir)])
            self.assertEqual(cm_dr.exception.code, 2)

    def test_pipeline_and_configuration_regressions(self) -> None:
        """Exercise configuration, offline integrity and roster validation."""
        orig_profiles = dict(xurl_daily.PROFILES)
        orig_proj = xurl_daily.PROJECT_ROOT
        orig_data = xurl_daily.DATA_ROOT
        orig_exp_wiki = xurl_daily._EXPLICIT_WIKI_ROOT
        orig_cache = xurl_daily.DEFAULT_SHARED_CACHE
        def _restore():
            xurl_daily.PROFILES.clear()
            xurl_daily.PROFILES.update(orig_profiles)
            xurl_daily.PROJECT_ROOT = orig_proj
            xurl_daily.DATA_ROOT = orig_data
            xurl_daily._EXPLICIT_WIKI_ROOT = orig_exp_wiki
            xurl_daily.DEFAULT_SHARED_CACHE = orig_cache
        self.addCleanup(_restore)

        base_yaml = legacy_example()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = dt.datetime(2026, 12, 23, 8, 5, tzinfo=xurl_daily.TZ_BJ)

            # B1: Empty official snapshot (0 rows, run_status=empty) MUST NOT regress to partial on --allow-partial-roster rerun
            xurl_daily.use_fixture_profiles(data_root=root / "b1_data", wiki_root=root / "b1_wiki")
            complete_r = root / "b1_complete.json"
            complete_r.write_text(
                json.dumps({"profile": "ai", "list_id": "1000000000000000001", "roster_completeness": "complete_snapshot", "count": 1, "handles": ["alice"]}),
                encoding="utf-8",
            )
            partial_r = root / "b1_partial.json"
            partial_r.write_text(
                json.dumps({"profile": "ai", "list_id": "1000000000000000001", "roster_completeness": "partial_seed", "count": 1, "handles": ["alice"]}),
                encoding="utf-8",
            )
            fx_empty = {
                "tweets": [], "authors": {}, "succeeded_handles": ["alice"],
                "failed_handles": [], "contract_error_handles": [], "truncated_handles": [],
                "errors": {}, "rate_limited": False,
            }
            b1_dir = root / "b1_empty_official"
            with mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "b1_shared" / "sh.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_fx, "fetch_handle_timelines", return_value=fx_empty), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                    "--roster-file", str(complete_r), "--cutoff", "2026-12-23 08:00:00",
                    "--prev-cutoff", "2026-12-22 08:00:00", "--out-dir", str(b1_dir),
                    "--cache-file", str(root / "b1_c.json"), "--no-seed-local", "--resolve-authors", "none",
                ])
                m_empty = json.loads((b1_dir / "manifest.json").read_text())
                self.assertEqual(m_empty["run_status"], "empty")
                self.assertEqual(m_empty["merged_unique_tweets"], 0)

                # Degraded rerun (--allow-partial-roster) MUST protect official empty manifest & exit 1
                with self.assertRaises(SystemExit) as cm_b1:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "fx-hybrid",
                        "--roster-file", str(partial_r), "--allow-partial-roster",
                        "--cutoff", "2026-12-23 08:01:00", "--prev-cutoff", "2026-12-22 08:00:00",
                        "--out-dir", str(b1_dir), "--cache-file", str(root / "b1_c.json"),
                        "--no-seed-local", "--resolve-authors", "none",
                    ])
                self.assertEqual(cm_b1.exception.code, 1)
                self.assertEqual(json.loads((b1_dir / "manifest.json").read_text())["run_status"], "empty")
                self.assertTrue((b1_dir / "manifest.partial.json").exists())

            # B2: Local --verify-preflight binds strictly to canonical grok-bot-<profile>.md (rejects build_file swap),
            #     and B3 runbook references canonical Mac build/grok-bot-<profile>.md when box_prompt_filename differs.
            b2_repo = root / "b2_repo"
            shutil.copytree(REPO_ROOT / "templates", b2_repo / "templates")
            shutil.copytree(REPO_ROOT / "box_tools", b2_repo / "box_tools")
            (b2_repo / "profiles").mkdir()
            (b2_repo / "rosters").mkdir()
            (b2_repo / "rosters" / "example.md").write_text("| Handle |\n| --- |\n| @alice |\n", encoding="utf-8")
            b2_raw = copy.deepcopy(base_yaml)  # profile=example_ai, box_prompt_filename=grok-bot-example.md
            b2_yml = b2_repo / "profiles" / "example_ai.yaml"
            b2_yml.write_text(yaml.safe_dump(b2_raw, sort_keys=False), encoding="utf-8")
            b2_loaded = xwire_config.load_profile(profile_file=b2_yml, project_root=b2_repo)
            b2_res = render_prompt.render_profile(b2_loaded, project_root=b2_repo, out_dir=b2_repo / "build")
            b2_prompt_text = Path(b2_res["prompt_path"]).read_text(encoding="utf-8")
            self.assertIn("build/grok-bot-example_ai.md", b2_prompt_text)
            self.assertNotIn("build/grok-bot-example.md", b2_prompt_text)

            # Remove canonical grok-bot-example_ai.md, put previous.md with matching hash in manifest -> MUST FAIL!
            prev_md = b2_repo / "build" / "previous.md"
            shutil.move(b2_res["prompt_path"], prev_md)
            tampered_man = copy.deepcopy(b2_res["manifest"])
            tampered_man["prompt"]["build_file"] = "previous.md"
            tampered_man_path = b2_repo / "build" / "manifest-tampered.json"
            tampered_man_path.write_text(json.dumps(tampered_man, indent=2), encoding="utf-8")
            with mock.patch.object(xwire_config, "PROJECT_ROOT", b2_repo), \
                    self.assertRaises(SystemExit) as cm_b2, contextlib.redirect_stdout(io.StringIO()):
                render_prompt.main(["--verify-preflight", str(tampered_man_path)])
            self.assertEqual(cm_b2.exception.code, 1)

            # B3: Mixed-case host (X.com / TWITTER.COM) must NOT bypass check_authors.py!
            b3_dir = root / "b3_assets"
            b3_dir.mkdir()
            (b3_dir / "tweets.json").write_text(json.dumps([
                {"id": "12345", "text": "real", "author": {"username": "alice"}},
            ]), encoding="utf-8")
            b3_wrong = root / "b3_wrong.md"
            b3_wrong.write_text("Link: https://X.com/bob/status/12345\n", encoding="utf-8")
            b3_right = root / "b3_right.md"
            b3_right.write_text("Link: https://TWITTER.COM/Alice/status/12345\n", encoding="utf-8")
            r_b3_bad = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / "check_authors.py"), str(b3_wrong), str(b3_dir)], capture_output=True, text=True, check=False)
            self.assertEqual(r_b3_bad.returncode, 1)
            d_b3_bad = json.loads(r_b3_bad.stdout)
            self.assertEqual(d_b3_bad["checked_pairs"], 1)
            self.assertEqual(len(d_b3_bad["mismatches"]), 1)
            r_b3_ok = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / "check_authors.py"), str(b3_right), str(b3_dir)], capture_output=True, text=True, check=False)
            self.assertEqual(r_b3_ok.returncode, 0, r_b3_ok.stdout)
            self.assertEqual(json.loads(r_b3_ok.stdout)["checked_pairs"], 1)

            # B4: page_num: true without explicit slice_id AND counts.meta: null must BOTH fail closed to partial!
            b4_p_bool = root / "list_p1.json"
            b4_p_bool.write_text(json.dumps({
                "page_num": True,
                "data": [{"id": "1", "author_id": "10", "created_at": "2026-12-24T10:10:00Z", "text": "t"}],
                "meta": {"result_count": 1},
            }), encoding="utf-8")
            b4_bundle1 = root / "b4_b1.json"
            subprocess.run([
                sys.executable, str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai", "--list-tag", "ai_list", "--list", str(b4_p_bool),
                "--start", "2026-12-24T10:00:00Z", "--end", "2026-12-24T11:00:00Z",
                "--out", str(root / "b4_o1"), "--export-bundle", str(b4_bundle1),
            ], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(b4_bundle1.read_text())["run_status"], "partial")

            b4_p_ok = root / "ok_p1.json"
            b4_p_ok.write_text(json.dumps({
                "data": [{"id": "1", "author_id": "10", "created_at": "2026-12-24T10:10:00Z", "text": "t"}],
                "meta": {"result_count": 1},
            }), encoding="utf-8")
            b4_c_null = root / "c_null_meta.json"
            b4_c_null.write_text(json.dumps({
                "data": [{"start": "2026-12-24T10:00:00Z", "end": "2026-12-24T11:00:00Z", "tweet_count": 1}],
                "meta": None,
            }), encoding="utf-8")
            b4_bundle2 = root / "b4_b2.json"
            subprocess.run([
                sys.executable, str(BOX_TOOLS_DIR / "process_x_pages.py"),
                "--profile", "ai", "--list-tag", "ai_list", "--list", str(b4_p_ok),
                "--counts", str(b4_c_null), "--start", "2026-12-24T10:00:00Z", "--end", "2026-12-24T11:00:00Z",
                "--out", str(root / "b4_o2"), "--export-bundle", str(b4_bundle2),
            ], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(b4_bundle2.read_text())["run_status"], "partial")
            self.assertTrue(any("counts_invalid_meta" in e for e in json.loads((root / "b4_o2" / "summary.json").read_text())["counts_reconciliation"]["errors"]))

            # B5: Two disk YAMLs declaring the SAME profile name with distinct work_subdir retain BOTH roots in cost & digest protection!
            b5_repo = root / "b5_repo"
            b5_data = b5_repo / "data"
            (b5_repo / "profiles").mkdir(parents=True)
            (b5_repo / "rosters").mkdir()
            b5_data.mkdir()
            shutil.copytree(REPO_ROOT / "box_tools", b5_repo / "box_tools")
            (b5_repo / "rosters" / "dup.json").write_text(json.dumps({"handles": ["alice"]}), encoding="utf-8")
            d1 = self._make_profile_yaml(base_yaml, name="dup", work_subdir="old/work", list_id="1001", wiki_root=root)
            d2 = self._make_profile_yaml(base_yaml, name="dup", work_subdir="new/work", list_id="1001", wiki_root=root)
            (b5_repo / "profiles" / "a_dup.yaml").write_text(yaml.safe_dump(d1, sort_keys=False), encoding="utf-8")
            (b5_repo / "profiles" / "b_dup.yaml").write_text(yaml.safe_dump(d2, sort_keys=False), encoding="utf-8")
            xurl_daily.PROJECT_ROOT = b5_repo
            xurl_daily.DATA_ROOT = b5_data
            xurl_daily.PROFILES.clear()
            entries_b5, roots_b5 = xurl_daily._collect_profile_inventory(data_root=b5_data, strict=True)
            self.assertIn((b5_data / "old" / "work").resolve(), roots_b5)
            self.assertIn((b5_data / "new" / "work").resolve(), roots_b5)
            self.assertEqual(len(entries_b5), 2)
            with self.assertRaises(SystemExit):
                xurl_daily._validate_digest_out(
                    b5_data / "old" / "work" / "2026-12-25" / "manifest.json",
                    b5_data / "new" / "work" / "2026-12-25",
                    b5_data / "xurl-daily" / "author_cache.json",
                )

            # B6: Historical summary --snapshot rejects explicit tweets_sha256: null / "", keeps genuine key absence compatible
            b6_dir = root / "b6_hist"
            b6_dir.mkdir()
            snap_tw = b6_dir / "r1_tweets.json"
            snap_tw.write_text("[]", encoding="utf-8")
            snap_mf = b6_dir / "r1_manifest.json"
            xurl_daily.use_fixture_profiles(data_root=root / "b6_data", wiki_root=root / "b6_wiki")
            for bad_sha in (None, "", "not-a-sha"):
                snap_mf.write_text(json.dumps({"profile": "ai", "tweets_sha256": bad_sha}), encoding="utf-8")
                with self.assertRaises(SystemExit):
                    xurl_daily.main(["--profile", "ai", "summary", "--snapshot", str(snap_tw), "--no-seed-local"])
            snap_mf.write_text(json.dumps({"profile": "ai"}), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                xurl_daily.main(["--profile", "ai", "summary", "--snapshot", str(snap_tw), "--no-seed-local"])

            # B7(a): Roster count mismatch fails closed; absent count stays compatible
            b7_bad_r = root / "b7_bad_roster.json"
            b7_bad_r.write_text(
                json.dumps({"profile": "ai", "list_id": "1001", "roster_completeness": "complete_snapshot", "count": 2, "handles": ["alice"]}),
                encoding="utf-8",
            )
            with self.assertRaises(xwire_config.ConfigError):
                xwire_config.load_roster_for_fx_hybrid(b7_bad_r, expected_profile="ai", expected_list_id="1001")
            b7_no_cnt = root / "b7_nocnt_roster.json"
            b7_no_cnt.write_text(
                json.dumps({"profile": "ai", "list_id": "1001", "roster_completeness": "complete_snapshot", "handles": ["alice"]}),
                encoding="utf-8",
            )
            h_nc, _, meta_nc = xwire_config.load_roster_for_fx_hybrid(b7_no_cnt, expected_profile="ai", expected_list_id="1001")
            self.assertEqual(h_nc, ["alice"])
            self.assertTrue(meta_nc["is_complete"])

            # B7(b): Non-finite JSON constants (NaN / Infinity) rejected by BOTH check_links.py and check_authors.py
            b7_nan_dir = root / "b7_nan"
            b7_nan_dir.mkdir()
            (b7_nan_dir / "tweets.json").write_text('[{"id": "1", "text": "x", "author": {"username": "alice"}, "likes": NaN}]', encoding="utf-8")
            b7_brief = root / "b7_brief.md"
            b7_brief.write_text("https://x.com/alice/status/1\n", encoding="utf-8")
            for tool in ("check_links.py", "check_authors.py"):
                r_nan = subprocess.run([sys.executable, str(BOX_TOOLS_DIR / tool), str(b7_brief), str(b7_nan_dir)], capture_output=True, text=True, check=False)
                self.assertEqual(r_nan.returncode, 1, tool)
                self.assertTrue(json.loads(r_nan.stdout)["parse_errors"], tool)

            # B8: Damaged drift baseline ({} or corrupt JSON) returns invalid_baseline + exit 2, while absent baseline returns no_prior_baseline
            b8_sync = root / "b8_sync"
            b8_sync.mkdir()
            b8_prompt = root / "b8_prompt.md"
            b8_prompt.write_text("hello prompt\n", encoding="utf-8")
            # Absent baseline -> ok / no_prior_baseline
            r_abs = render_prompt.check_box_drift(profile="demo", current_box_text="hello prompt\n", sync_state_dir=b8_sync)
            self.assertFalse(r_abs["drift_detected"])
            self.assertEqual(r_abs["reason"], "no_prior_baseline")
            # Empty {} baseline -> drift_detected=True, reason=invalid_baseline, CLI exits 2
            (b8_sync / "demo.json").write_text("{}", encoding="utf-8")
            r_empty_b = render_prompt.check_box_drift(profile="demo", current_box_text="hello prompt\n", sync_state_dir=b8_sync)
            self.assertTrue(r_empty_b["drift_detected"])
            self.assertEqual(r_empty_b["reason"], "invalid_baseline")
            with self.assertRaises(SystemExit) as cm_b8, contextlib.redirect_stdout(io.StringIO()):
                render_prompt.main(["--check-drift", "demo", "--box-prompt-file", str(b8_prompt), "--sync-state-dir", str(b8_sync)])
            self.assertEqual(cm_b8.exception.code, 2)
            # Corrupt JSON baseline -> invalid_baseline
            (b8_sync / "demo.json").write_text("{corrupt", encoding="utf-8")
            r_corrupt = render_prompt.check_box_drift(profile="demo", current_box_text="hello prompt\n", sync_state_dir=b8_sync)
            self.assertTrue(r_corrupt["drift_detected"])
            self.assertEqual(r_corrupt["reason"], "invalid_baseline")

    def test_main_list_exhausted_monotonicity(self) -> None:
        """Real cmd_fetch + paginate_recent_search + CostLedger regression for B1 R2 edge:
        a verified official empty/complete main-list snapshot must not be replaced by an
        unfinished (max_pages_reached / search-only) rerun, while normal exhaustive complete/empty
        reruns and intentional 1-page relevancy search sampling remain allowed.
        """
        orig_profiles = dict(xurl_daily.PROFILES)
        orig_proj = xurl_daily.PROJECT_ROOT
        orig_data = xurl_daily.DATA_ROOT
        orig_exp_wiki = xurl_daily._EXPLICIT_WIKI_ROOT
        orig_cache = xurl_daily.DEFAULT_SHARED_CACHE

        def _restore():
            xurl_daily.PROFILES.clear()
            xurl_daily.PROFILES.update(orig_profiles)
            xurl_daily.PROJECT_ROOT = orig_proj
            xurl_daily.DATA_ROOT = orig_data
            xurl_daily._EXPLICIT_WIKI_ROOT = orig_exp_wiki
            xurl_daily.DEFAULT_SHARED_CACHE = orig_cache

        self.addCleanup(_restore)

        now = dt.datetime(2026, 12, 23, 9, 0, tzinfo=xurl_daily.TZ_BJ)
        tw1 = {
            "id": "900000000000000001",
            "author_id": "1001",
            "created_at": "2026-12-22T23:30:00Z",
            "text": "main list tweet 1",
            "public_metrics": {"like_count": 5, "retweet_count": 1, "reply_count": 0, "quote_count": 0},
        }
        tw2 = {
            "id": "900000000000000002",
            "author_id": "1002",
            "created_at": "2026-12-22T23:45:00Z",
            "text": "relevancy search tweet 2",
            "public_metrics": {"like_count": 9, "retweet_count": 2, "reply_count": 0, "quote_count": 0},
        }
        empty_page = {"meta": {"result_count": 0}}
        trunc_page = {"data": [tw1], "meta": {"result_count": 1, "next_token": "tok_more_1"}}
        done_page = {"data": [tw1], "meta": {"result_count": 1}}
        rel_trunc_page = {"data": [tw2], "meta": {"result_count": 1, "next_token": "tok_rel_more"}}

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xurl_daily.use_fixture_profiles(data_root=root / "data", wiki_root=root / "wiki")
            out_zero = root / "zero_ctrl"
            cache_zero = root / "cache_zero.json"

            with mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "", "XURL_NO_FX": "1"}), \
                    mock.patch.object(xurl_daily, "_credit_window", side_effect=lambda *a: contextlib.nullcontext()), \
                    mock.patch.object(xurl_daily, "DEFAULT_SHARED_CACHE", root / "shared" / "sh.json"), \
                    mock.patch.object(xurl_daily, "resolve_xurl_bin", return_value="xurl"), \
                    mock.patch.object(xurl_daily, "_now_bj", return_value=now), \
                    mock.patch.object(xurl_daily, "_call_xurl", return_value=empty_page) as call_xurl, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                # 1. Zero-row control baseline: 08:00 exhausted empty official snapshot
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                    "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                    "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_zero), "--cache-file", str(cache_zero), "--no-seed-local",
                ])
                orig_manifest_bytes = (out_zero / "manifest.json").read_bytes()
                orig_tweets_bytes = (out_zero / "tweets_merged.json").read_bytes()
                m0 = json.loads(orig_manifest_bytes)
                self.assertEqual(m0["run_status"], "empty")
                self.assertEqual(m0["merged_unique_tweets"], 0)

                # 2. 08:01 max_pages_reached partial rerun MUST be PROTECTED (exit 1, official pair preserved, partial sidecar written)
                call_xurl.return_value = trunc_page
                with self.assertRaises(SystemExit) as cm_trunc:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                        "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                        "--cutoff", "2026-12-23 08:01:00", "--prev-cutoff", "2026-12-22 08:00:00",
                        "--out-dir", str(out_zero), "--cache-file", str(cache_zero), "--no-seed-local",
                    ])
                self.assertEqual(cm_trunc.exception.code, 1)
                self.assertEqual((out_zero / "manifest.json").read_bytes(), orig_manifest_bytes)
                self.assertEqual((out_zero / "tweets_merged.json").read_bytes(), orig_tweets_bytes)
                self.assertTrue((out_zero / "manifest.partial.json").exists())
                self.assertTrue((out_zero / "tweets_merged.partial.json").exists())
                mp = json.loads((out_zero / "manifest.partial.json").read_text(encoding="utf-8"))
                self.assertEqual(mp["run_status"], "partial")
                self.assertEqual(mp["groups"][0]["stop_reason"], "max_pages_reached")

                # 3. 08:01 search-only rerun (omitting main list) MUST also be PROTECTED
                call_xurl.return_value = done_page
                with self.assertRaises(SystemExit) as cm_so:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "search-only", "--list-backend", "xurl",
                        "--no-fx", "--resolve-authors", "none",
                        "--cutoff", "2026-12-23 08:01:00", "--prev-cutoff", "2026-12-22 08:00:00",
                        "--out-dir", str(out_zero), "--cache-file", str(cache_zero), "--no-seed-local",
                    ])
                self.assertEqual(cm_so.exception.code, 1)
                self.assertEqual((out_zero / "manifest.json").read_bytes(), orig_manifest_bytes)

                # 4. 08:02 normal exhaustive empty replacement MUST succeed (exit 0, still empty)
                call_xurl.return_value = empty_page
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                    "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                    "--cutoff", "2026-12-23 08:02:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_zero), "--cache-file", str(cache_zero), "--no-seed-local",
                ])
                m2 = json.loads((out_zero / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(m2["run_status"], "empty")
                self.assertEqual(m2["cutoff_bj"], "2026-12-23T08:02:00+08:00")

                # 5. 08:03 full mode where main list is exhausted empty AND relevancy search groups hit 1-page next_token MUST succeed
                call_xurl.side_effect = lambda url, **kw: rel_trunc_page if "relevancy" in url else empty_page
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "full", "--list-backend", "xurl",
                    "--no-fx", "--resolve-authors", "none",
                    "--cutoff", "2026-12-23 08:03:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_zero), "--cache-file", str(cache_zero), "--no-seed-local",
                ])
                m3 = json.loads((out_zero / "manifest.json").read_text(encoding="utf-8"))
                self.assertEqual(m3["cutoff_bj"], "2026-12-23T08:03:00+08:00")
                self.assertEqual(m3["merged_unique_tweets"], 1)

                # 6. Separate zero-row -> exhaustive nonempty complete replacement & nonempty -> truncated partial control
                out_ne = root / "nonempty_ctrl"
                cache_ne = root / "cache_ne.json"
                call_xurl.side_effect = None
                call_xurl.return_value = empty_page
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                    "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                    "--cutoff", "2026-12-23 08:00:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_ne), "--cache-file", str(cache_ne), "--no-seed-local",
                ])
                call_xurl.return_value = done_page
                xurl_daily.main([
                    "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                    "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                    "--cutoff", "2026-12-23 08:01:00", "--prev-cutoff", "2026-12-22 08:00:00",
                    "--out-dir", str(out_ne), "--cache-file", str(cache_ne), "--no-seed-local",
                ])
                ne_orig_bytes = (out_ne / "manifest.json").read_bytes()
                m_ne = json.loads(ne_orig_bytes)
                self.assertEqual(m_ne["run_status"], "complete")
                self.assertEqual(m_ne["merged_unique_tweets"], 1)

                call_xurl.return_value = trunc_page
                with self.assertRaises(SystemExit) as cm_ne_trunc:
                    xurl_daily.main([
                        "--profile", "ai", "fetch", "--mode", "list-only", "--list-backend", "xurl",
                        "--list-max-pages", "1", "--no-fx", "--resolve-authors", "none",
                        "--cutoff", "2026-12-23 08:02:00", "--prev-cutoff", "2026-12-22 08:00:00",
                        "--out-dir", str(out_ne), "--cache-file", str(cache_ne), "--no-seed-local",
                    ])
                self.assertEqual(cm_ne_trunc.exception.code, 1)
                self.assertEqual((out_ne / "manifest.json").read_bytes(), ne_orig_bytes)
                self.assertTrue((out_ne / "manifest.partial.json").exists())


if __name__ == "__main__":
    unittest.main()

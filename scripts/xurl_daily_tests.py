"""Offline regression tests. Use the caller module so the CLI and wrapper patch the same objects."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import urllib.parse
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from unittest import mock


def run_self_test(core):
    import urllib.request as _ur

    clean_proxy_env = {
        "HTTPS_PROXY": "",
        "https_proxy": "",
        "HTTP_PROXY": "",
        "http_proxy": "",
        "ALL_PROXY": "",
        "all_proxy": "",
        "NO_PROXY": "",
        "no_proxy": "",
        "XURL_APP": "",
        "XURL_LOW_BALANCE_USD": "",
    }
    with mock.patch.dict(os.environ, clean_proxy_env), \
            mock.patch.object(_ur, "getproxies_macosx_sysconf", return_value={}), \
            mock.patch.object(_ur, "proxy_bypass_macosx_sysconf", return_value=False):
        with mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "", "XURL_NO_FX": "1"}), \
                mock.patch.object(core, "_credit_window", side_effect=lambda *args: contextlib.nullcontext()):
            with tempfile.TemporaryDirectory() as tmp, \
                    mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(tmp) / "authors.json"), \
                    mock.patch.object(core, "resolve_xurl_bin", return_value="xurl"):
                _legacy_tests(core)
            _regressions(core)
        with mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "", "XURL_CREDIT_LOCK_TIMEOUT": "10", "XURL_NO_FX": "1"}):
            _credit_regressions(core)
        _fx_regressions(core)
        _proxy_preflight_and_balance_regressions(core)
        _ai_batch2_regressions(core)
        _collect_regressions(core)


def _legacy_tests(core) -> None:
    import io
    import shutil
    from unittest import mock

    suite_count = 0

    def _done() -> None:
        nonlocal suite_count
        suite_count += 1

    # 1. Verify all profile queries fit within X API 512-char limit, exclude expansions,
    #    and check profile default_mode (crypto=list-only, ai=full)
    assert core.PROFILES["crypto"]["default_mode"] == "list-only"
    assert core.PROFILES["ai"]["default_mode"] == "full"
    for pname, pcfg in core.PROFILES.items():
        list_q = f"list:{pcfg['list_id']} {pcfg['list_filter']}".strip()
        assert len(list_q) <= 512, f"List query too long for {pname}"
        for g in pcfg["search_groups"]:
            assert len(g["query"]) <= 512, f"Query too long: {pname}.{g['id']} ({len(g['query'])})"
            path = core.build_recent_search_path(
                g["query"],
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=g["max_results"],
                sort_order=g.get("sort_order"),
            )
            assert "expansions=" not in path, f"Must not expand author_id: {pname}.{g['id']}"
            assert "note_tweet" in path, f"Must include note_tweet: {pname}.{g['id']}"
    _done()

    # 2. Verify Beijing time conversion, [S, T) boundary check & cutoff regex
    t_bj = core.parse_bj_time("2026-12-16 08:30:00")
    assert core.to_x_utc(t_bj) == "2026-12-16T00:30:00Z"
    s_bj = t_bj - dt.timedelta(hours=24)
    assert core.in_half_open_window("2026-12-15T00:30:00Z", s_bj, t_bj)
    assert not core.in_half_open_window("2026-12-16T00:30:00Z", s_bj, t_bj)  # exact T excluded
    _done()

    sandbox_root = Path(tempfile.mkdtemp(prefix="xurl_daily_selftest_"))
    fixed_test_now = dt.datetime(2026, 12, 16, 12, 0, 0, tzinfo=core.TZ_BJ)
    _clock_patch = mock.patch.object(
        core, "_now_bj", return_value=fixed_test_now
    )
    _clock_patch.start()
    try:
        rep_dir = sandbox_root / "reports"
        rep_dir.mkdir()
        (rep_dir / "2026-12-15.md").write_text(
            "> 截止时间：2026-12-15 06:45:21（UTC+8）｜覆盖情况：部分\n", encoding="utf-8"
        )
        assert core.detect_prev_cutoff(rep_dir, "2026-12-16") == core.parse_bj_time(
            "2026-12-15 06:45:21"
        )

        # 3. Verify free author harvesting, locked merge, priority rules & validation
        cache_file = sandbox_root / "author_cache.json"
        sample_tweets = [
            {
                "id": "123456",
                "author_id": "999",
                "entities": {
                    "urls": [
                        {"expanded_url": "https://x.com/OpenAI/status/123456/photo/1"}
                    ]
                },
            },
            {
                "id": "789012",
                "author_id": "888",
                "entities": {
                    "urls": [
                        {"expanded_url": "https://x.com/OtherUser/status/555555"}
                    ]
                },
            },
        ]
        c_a: dict[str, dict[str, str]] = {}
        upd_a: dict[str, dict[str, str]] = {}
        assert core.harvest_authors_from_tweets(sample_tweets, c_a, updates=upd_a) == 1
        assert c_a["999"]["username"] == "OpenAI" and "888" not in c_a
        core.merge_and_save_author_cache(cache_file, upd_a)
        core.merge_and_save_author_cache(cache_file, {"777": {"username": "Other", "name": ""}})
        final_cache = core.load_author_cache(cache_file)
        assert "999" in final_cache and "777" in final_cache

        # Priority: users_api > entity_url > grok_pack; entity_url upgrades grok_pack; invalid rejected
        core.merge_and_save_author_cache(
            cache_file,
            {
                "1001": {"username": "OfficialName", "name": "Off", "source": "users_api"},
                "1002": {"username": "StaleGrok", "name": "SG", "source": "grok_pack"},
            },
        )
        merged_c, st_c = core.merge_author_cache_with_stats(
            cache_file,
            {
                "1001": {"username": "WrongGrok", "name": "", "source": "grok_pack"},
                "bad_id": {"username": "ValidUser", "name": "", "source": "grok_pack"},
                "1003": {"username": "i", "name": "", "source": "grok_pack"},
                "1004": {"username": "bad handle!", "name": "", "source": "grok_pack"},
            },
        )
        assert merged_c["1001"]["username"] == "OfficialName"
        assert st_c["conflicts"] == 1
        assert st_c["skipped_invalid"] == 3
        assert "1003" not in merged_c and "1004" not in merged_c
        # harvest_authors_from_tweets upgrades grok_pack -> entity_url
        upd_upg: dict[str, dict[str, str]] = {}
        assert (
            core.harvest_authors_from_tweets(
                [
                    {
                        "id": "555111",
                        "author_id": "1002",
                        "entities": {
                            "urls": [
                                {"expanded_url": "https://x.com/RealEntity/status/555111"}
                            ]
                        },
                    }
                ],
                merged_c,
                updates=upd_upg,
            )
            == 1
        )
        merged_c2, st_c2 = core.merge_author_cache_with_stats(cache_file, upd_upg)
        assert merged_c2["1002"]["username"] == "RealEntity"
        assert merged_c2["1002"]["source"] == "entity_url"
        assert st_c2["upgraded"] == 1
        _done()

        # 4. Verify app-scoped UTC-day deduplicated cost math
        lg = core.CostLedger(sandbox_root / "cost_ledger.jsonl")
        lg.record(
            tag="list",
            endpoint="/2/tweets/search/recent",
            query="q",
            post_ids=["1", "2"],
            user_ids=[],
            app="appA",
        )
        lg.record(
            tag="srch",
            endpoint="/2/tweets/search/recent",
            query="q2",
            post_ids=["2", "3"],
            user_ids=[],
            app="appA",
        )
        lg.record(
            tag="other_app",
            endpoint="/2/tweets/search/recent",
            query="q3",
            post_ids=["2"],
            user_ids=[],
            app="appB",
        )
        lg.record(
            tag="usr",
            endpoint="/2/users",
            query="u",
            post_ids=[],
            user_ids=["u1", "u2"],
            app="appA",
        )
        s = lg.summarize()
        assert s["gross_posts"] == 5 and s["dedup_posts_utc_day"] == 4
        assert s["dedup_users_utc_day"] == 2
        assert abs(s["est_cost_dedup_usd"] - (4 * 0.005 + 2 * 0.010)) < 1e-9
        _done()

        # 5. Verify run_xurl: errors+meta raises, --auth/--username passthrough, OAuth2-without-bearer works,
        #    and credential redaction sanitizes secrets
        fake_proc = subprocess.CompletedProcess(
            args=["xurl"],
            returncode=0,
            stdout=json.dumps({"errors": [{"detail": "bad"}], "meta": {"result_count": 0}}),
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=fake_proc):
            try:
                core.run_xurl("/2/tweets/search/recent?query=test")
                raise AssertionError("Expected RuntimeError on errors+meta response")
            except RuntimeError as exc:
                assert "X API error response" in str(exc)

        # Auth passthrough + OAuth2 without bearer & no --auth succeeds
        captured_cmds: list[list[str]] = []

        def fake_subproc_ok(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured_cmds.append(cmd)
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"data": [], "meta": {"result_count": 0}}),
                stderr="",
            )

        with mock.patch("subprocess.run", side_effect=fake_subproc_ok):
            core.run_xurl("/2/tweets/search/recent?query=a", app="oauth_only_app")
            core.run_xurl(
                "/2/tweets/search/recent?query=b",
                app="my_app",
                auth="oauth2",
                username="alice",
            )
        assert captured_cmds[0] == ["xurl", "--app", "oauth_only_app", "/2/tweets/search/recent?query=a"]
        assert captured_cmds[1] == [
            "xurl",
            "--app",
            "my_app",
            "--auth",
            "oauth2",
            "--username",
            "alice",
            "/2/tweets/search/recent?query=b",
        ]

        # --username rejected unless --auth oauth2
        for bad_auth_args in (
            ["--profile", "crypto", "fetch", "--username", "alice", "--dry-run"],
            ["--profile", "crypto", "fetch", "--auth", "app", "--username", "alice", "--dry-run"],
        ):
            try:
                core.main(bad_auth_args)
                raise AssertionError(f"Expected exit 2 for {bad_auth_args}")
            except SystemExit as exc:
                assert exc.code == 2

        # Error text sanitization of Bearer / refresh_token / client_secret + NoAuthMethod hint
        secret_proc = subprocess.CompletedProcess(
            args=["xurl"],
            returncode=1,
            stdout="",
            stderr=(
                "NoAuthMethod: Authorization: Bearer AAAA_SUPER_SECRET_123 "
                'refresh_token="rt_secret_xyz" client_secret=cs_secret_999'
            ),
        )
        with mock.patch("subprocess.run", return_value=secret_proc):
            try:
                core.run_xurl("/2/tweets", app="demo")
                raise AssertionError("Expected RuntimeError")
            except RuntimeError as exc:
                emsg = str(exc)
                assert "AAAA_SUPER_SECRET_123" not in emsg
                assert "rt_secret_xyz" not in emsg
                assert "cs_secret_999" not in emsg
                assert "[REDACTED]" in emsg
                assert "xurl auth app-only --app demo -" in emsg
        _done()

        # 6. Verify pre-request budget cap (--budget-usd 0.10), main-before-gap priority, [S,T) filtering
        out_budget = sandbox_root / "budget_test"
        called_paths: list[str] = []

        def fake_run_xurl_budget(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            called_paths.append(path)
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
            req_max = int(qs.get("max_results", ["10"])[0])
            tweets = [
                {
                    "id": str(1000 + i),
                    "author_id": "999",
                    "created_at": "2026-12-16T00:00:00Z"
                    if i == 0
                    else "2026-12-15T12:00:00Z",
                    "text": f"t{i}",
                }
                for i in range(req_max)
            ]
            return {
                "data": tweets,
                "meta": {"result_count": len(tweets), "next_token": "tok1"},
            }

        with mock.patch.object(
            core, "run_xurl", side_effect=fake_run_xurl_budget
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_budget),
                    "--cache-file", str(cache_file),
                    "--budget-usd", "0.10",
                    "--resolve-authors", "all",
                    "--no-seed-local",
                ]
            )
        m_budget = json.loads((out_budget / "manifest.json").read_text(encoding="utf-8"))
        assert len(called_paths) == 1
        assert "max_results=20" in called_paths[0]
        assert m_budget["groups"][0]["tag"] == "ai_list_main"
        assert m_budget["groups"][0]["out_of_window_dropped"] == 1
        assert m_budget["cost"]["est_cost_dedup_usd"] <= 0.10 + 1e-9
        _done()

        # 7. Verify all-failed rerun preserves prior valid artifacts and persists budget_policy.json
        prev_merged_bytes = (out_budget / "tweets_merged.json").read_bytes()
        prev_manifest_bytes = (out_budget / "manifest.json").read_bytes()
        with mock.patch.object(
            core, "run_xurl", side_effect=RuntimeError("429 rate limited")
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_budget),
                        "--cache-file", str(cache_file),
                        "--budget-usd", "1.00",
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on all-failed rerun")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_budget / "tweets_merged.json").read_bytes() == prev_merged_bytes
        assert (out_budget / "manifest.json").read_bytes() == prev_manifest_bytes
        assert (out_budget / "last_failed_run.json").exists()
        _done()

        # 8. Verify query --tweet-ids respects --budget-usd 0
        with mock.patch.object(core, "run_xurl") as m_xurl:
            try:
                core.main(
                    [
                        "--profile", "ai", "query",
                        "--tag", "q_test",
                        "--tweet-ids", "111,222",
                        "--out-dir", str(out_budget),
                        "--cache-file", str(cache_file),
                        "--budget-usd", "0",
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on --budget-usd 0")
            except SystemExit:
                pass
            assert m_xurl.call_count == 0
        _done()

        # 9. Verify search-only --skip-gap does NOT pull stale gap pages, list-only --skip-gap tracks next_token
        out_gap = sandbox_root / "gap_test"
        (out_gap / "pages").mkdir(parents=True)
        (out_gap / "pages" / "ai_list_gap_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "5001",
                            "author_id": "999",
                            "created_at": "2026-12-14T23:00:00Z",
                            "text": "in gap",
                        },
                        {
                            "id": "5002",
                            "author_id": "999",
                            "created_at": "2026-12-14T10:00:00Z",
                            "text": "too old",
                        },
                    ],
                    "meta": {"result_count": 2, "next_token": "more_gap"},
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"data": [], "meta": {"result_count": 0}},
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "search-only",
                    "--skip-gap",
                    "--cutoff", "2026-12-16 07:59:59",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_gap),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            assert json.loads((out_gap / "tweets_merged.json").read_text(encoding="utf-8")) == []

            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "list-only",
                    "--skip-gap",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_gap),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            m_gap = json.loads((out_gap / "manifest.json").read_text(encoding="utf-8"))
            merged_gap = json.loads((out_gap / "tweets_merged.json").read_text(encoding="utf-8"))
            assert [t["id"] for t in merged_gap] == ["5001"]
            gap_meta = next(g for g in m_gap["groups"] if g["tag"] == "ai_list_gap")
            assert gap_meta["has_more_token"] is True
            assert gap_meta["status"] == "partial"
        _done()

        # 10. Verify 7-day gap clamp records unrecoverable_gap
        out_7d = sandbox_root / "clamp_7d"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"data": [], "meta": {"result_count": 0}},
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "list-only",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-01 06:00:00",
                    "--out-dir", str(out_7d),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            m_7d = json.loads((out_7d / "manifest.json").read_text(encoding="utf-8"))
            assert m_7d["coverage"]["unrecoverable_gap"] is not None
            assert (
                m_7d["coverage"]["unrecoverable_gap"]["reason"]
                == "exceeds_x_recent_search_7d_limit"
            )
        _done()

        # 11. Verify partial-failure rerun does NOT overwrite prior valid tweets_merged.json
        call_n = {"n": 0}

        def partial_fail_xurl(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            call_n["n"] += 1
            if call_n["n"] == 2:
                return {"data": [], "meta": {"result_count": 0}}
            raise RuntimeError("429 rate limited")

        with mock.patch.object(
            core, "run_xurl", side_effect=partial_fail_xurl
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_budget),
                        "--cache-file", str(cache_file),
                        "--budget-usd", "2.00",
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on partial-failure degraded rerun")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_budget / "tweets_merged.json").read_bytes() == prev_merged_bytes
        assert (out_budget / "tweets_merged.partial.json").exists()
        _done()

        # 12. Verify NaN / Inf / negative budget is rejected before any API call
        with mock.patch.object(core, "run_xurl") as m_nan:
            for bad_b in ("nan", "inf", "-1"):
                try:
                    core.main(
                        [
                            "--profile", "ai", "query",
                            "--tag", "bad_b",
                            "--tweet-ids", "111",
                            "--out-dir", str(out_budget),
                            "--cache-file", str(cache_file),
                            "--budget-usd", bad_b,
                            "--no-seed-local",
                        ]
                    )
                    raise AssertionError(f"Expected SystemExit for budget={bad_b}")
                except SystemExit:
                    pass
            assert m_nan.call_count == 0
        _done()

        # 13. Verify --skip-gap with NO saved gap pages marks run_status=partial
        out_skip_empty = sandbox_root / "skip_empty_gap"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "6001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "ok",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "list-only",
                    "--skip-gap",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_skip_empty),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            m_se = json.loads((out_skip_empty / "manifest.json").read_text(encoding="utf-8"))
            assert m_se["run_status"] == "partial"
            assert "ai_list_gap" in m_se["coverage"]["incomplete_groups"]
        _done()

        # 14. Verify AI default mode=full runs all 6 search groups even when list returns empty,
        #     and active search groups execute BEFORE historical gap backfill
        out_order = sandbox_root / "order_test"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"data": [], "meta": {"result_count": 0}},
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_order),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            m_ord = json.loads((out_order / "manifest.json").read_text(encoding="utf-8"))
            tags = [g["tag"] for g in m_ord["groups"]]
            assert tags[0] == "ai_list_main" and tags[-1] == "ai_list_gap"
            for sg in core.AI_SEARCH_GROUPS:
                assert sg["id"] in tags, f"AI group {sg['id']} must not be skipped"
        _done()

        # 15. Verify lookup-users mid-batch failure still saves batch 1, records error & refreshes manifest cost
        batch_i = {"i": 0}

        def lookup_fail_second(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            batch_i["i"] += 1
            if batch_i["i"] == 1:
                return {"data": [{"id": "200000", "username": "user0", "name": "U0"}]}
            raise RuntimeError("503 upstream")

        many_ids = ",".join(str(200000 + i) for i in range(105))
        with mock.patch.object(
            core, "run_xurl", side_effect=lookup_fail_second
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "lookup-users",
                        "--user-ids", many_ids,
                        "--out-dir", str(out_order),
                        "--cache-file", str(cache_file),
                    ]
                )
                raise AssertionError("Expected SystemExit on batch 2 failure")
            except SystemExit:
                pass
        assert "200000" in core.load_author_cache(cache_file)
        m_ord_after = json.loads((out_order / "manifest.json").read_text(encoding="utf-8"))
        assert m_ord_after["cost"]["dedup_users_utc_day"] == 1
        assert m_ord_after["cost"]["errors"] == 1
        _done()

        # 16. Verify mid-pagination error & earlier-cutoff rerun both protect prior valid artifacts
        out_prot = sandbox_root / "protect_test"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "7001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "ok1",
                    },
                    {
                        "id": "7002",
                        "author_id": "999",
                        "created_at": "2026-12-15T13:00:00Z",
                        "text": "ok2",
                    },
                ],
                "meta": {"result_count": 2},
            },
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "list-only",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_prot),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        prot_merged_orig = (out_prot / "tweets_merged.json").read_bytes()
        prot_manifest_orig = (out_prot / "manifest.json").read_bytes()
        mid_call = {"n": 0}

        def mid_page_fail(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            mid_call["n"] += 1
            if mid_call["n"] == 1:
                return {
                    "data": [
                        {
                            "id": "7001",
                            "author_id": "999",
                            "created_at": "2026-12-15T12:00:00Z",
                            "text": "ok1",
                        }
                    ],
                    "meta": {"result_count": 1, "next_token": "tok2"},
                }
            raise RuntimeError("429 on page 2")

        with mock.patch.object(
            core, "run_xurl", side_effect=mid_page_fail
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--mode", "list-only",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_prot),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on mid-page failure")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_prot / "tweets_merged.json").read_bytes() == prot_merged_orig
        assert (out_prot / "manifest.json").read_bytes() == prot_manifest_orig

        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "7003",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "ok3",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--mode", "list-only",
                        "--cutoff", "2026-12-16 07:00:00",
                        "--prev-cutoff", "2026-12-15 07:00:00",
                        "--out-dir", str(out_prot),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on earlier cutoff rerun")
            except SystemExit as exc:
                assert "later cutoff" in str(exc)
        assert (out_prot / "manifest.json").read_bytes() == prot_manifest_orig
        _done()

        # 17. Verify cost ledger records spend BEFORE raw page write fails
        out_wf = sandbox_root / "write_fail"
        lg_wf = core.CostLedger(out_wf / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "8001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "x",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ), mock.patch.object(
            core, "atomic_write_text", side_effect=OSError("disk full")
        ):
            try:
                core.paginate_recent_search(
                    tag="wf",
                    query="test",
                    start_time="2026-12-15T00:00:00Z",
                    end_time="2026-12-16T00:00:00Z",
                    max_results=10,
                    max_pages=1,
                    sort_order=None,
                    pages_dir=out_wf / "pages",
                    ledger=lg_wf,
                    budget_usd=1.0,
                    app=None,
                )
                raise AssertionError("Expected OSError")
            except OSError:
                pass
        assert core.CostLedger(out_wf / "cost_ledger.jsonl").summarize()["dedup_posts_utc_day"] == 1
        _done()

        # 18. Verify --skip-gap reads ONLY page_files listed in _meta.json (ignoring stale p02)
        out_stale = sandbox_root / "stale_p02"
        (out_stale / "pages").mkdir(parents=True)
        (out_stale / "pages" / "ai_list_gap_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "9001",
                            "author_id": "999",
                            "created_at": "2026-12-14T23:00:00Z",
                            "text": "p1",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_stale / "pages" / "ai_list_gap_p02.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "9002",
                            "author_id": "999",
                            "created_at": "2026-12-14T22:30:00Z",
                            "text": "stale p2",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_stale / "pages" / "ai_list_gap_meta.json").write_text(
            json.dumps(
                {
                    "tag": "ai_list_gap",
                    "query": f"list:{core.PROFILES['ai']['list_id']} -is:reply -is:retweet",
                    "start_time": "2026-12-14T22:00:00Z",
                    "end_time": "2026-12-15T00:00:00Z",
                    "page_files": ["ai_list_gap_p01.json"],
                    "has_more_token": False,
                    "status": "complete",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"data": [], "meta": {"result_count": 0}},
        ):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--mode", "list-only",
                    "--skip-gap",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_stale),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        stale_merged = json.loads((out_stale / "tweets_merged.json").read_text(encoding="utf-8"))
        assert [t["id"] for t in stale_merged] == ["9001"]
        _done()

        # 19. Verify versioned snapshot + sibling _manifest.json exist & unscanned_history -> partial
        m_ord_check = json.loads((out_order / "manifest.json").read_text(encoding="utf-8"))
        assert m_ord_check["run_status"] == "partial"
        assert m_ord_check["tweets_file"].startswith("runs/")
        assert (out_order / m_ord_check["tweets_file"]).exists()
        sib_m = out_order / f"runs/{m_ord_check['run_id']}_manifest.json"
        assert sib_m.exists()
        _done()

        # 20. Verify pre-request reservation blocks double-spend if post-call settlement write fails
        out_res = sandbox_root / "reserve_fail"
        lg_res = core.CostLedger(out_res / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": str(980000 + i),
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "x",
                    }
                    for i in range(10)
                ],
                "meta": {"result_count": 10},
            },
        ), mock.patch.object(lg_res, "record", side_effect=OSError("disk full on settle")):
            try:
                core.paginate_recent_search(
                    tag="rf",
                    query="test",
                    start_time="2026-12-15T00:00:00Z",
                    end_time="2026-12-16T00:00:00Z",
                    max_results=10,
                    max_pages=1,
                    sort_order=None,
                    pages_dir=out_res / "pages",
                    ledger=lg_res,
                    budget_usd=0.05,
                    app=None,
                )
                raise AssertionError("Expected OSError on settle")
            except OSError:
                pass
        lg_res_retry = core.CostLedger(out_res / "cost_ledger.jsonl")
        assert abs(lg_res_retry.summarize()["pending_reserved_usd"] - 0.05) < 1e-9
        with mock.patch.object(core, "run_xurl") as m_retry:
            res_retry = core.paginate_recent_search(
                tag="rf",
                query="test",
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=10,
                max_pages=1,
                sort_order=None,
                pages_dir=out_res / "pages",
                ledger=lg_res_retry,
                budget_usd=0.05,
                app=None,
            )
            assert m_retry.call_count == 0
            assert res_retry["status"] == "skipped_budget"
        _done()

        # 21. Verify partial API response (data+errors) AND malformed records both protect prior valid manifest
        (out_prot / "tweets_merged.json").unlink()
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "7999",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "partial",
                    }
                ],
                "errors": [{"detail": "partial error"}],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--mode", "list-only",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_prot),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on partial API error rerun")
            except SystemExit as exc:
                assert exc.code == 1
        m_part = json.loads((out_prot / "manifest.partial.json").read_text(encoding="utf-8"))
        assert m_part["tweets_file"] == "tweets_merged.partial.json"
        assert (out_prot / "manifest.json").read_bytes() == prot_manifest_orig

        # Malformed record in new fetch also triggers degraded protection (R3 P1 #2)
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "7998",
                        "author_id": "999",
                        "created_at": "not-a-timestamp",
                        "text": "bad ts",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--mode", "list-only",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_prot),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on malformed-record degraded rerun")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_prot / "manifest.json").read_bytes() == prot_manifest_orig
        _done()

        # 22. Verify cmd_summary detects SHA-256 tamper on manifest-referenced snapshot
        tamper_m = json.loads((out_prot / "manifest.json").read_text(encoding="utf-8"))
        (out_prot / tamper_m["tweets_file"]).write_text("[]", encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "ai", "summary",
                    "--out-dir", str(out_prot),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected SystemExit on SHA-256 mismatch")
        except SystemExit as exc:
            assert "Integrity error" in str(exc)
        _done()

        # 23. Verify fully expired >7d window sends 0 API calls and exits non-zero
        out_exp = sandbox_root / "expired_7d"
        with mock.patch.object(core, "run_xurl") as m_exp:
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--cutoff", "2026-12-01 08:00:00",
                        "--prev-cutoff", "2026-11-30 08:00:00",
                        "--out-dir", str(out_exp),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on fully expired window")
            except SystemExit as exc:
                assert exc.code == 1
            assert m_exp.call_count == 0
            assert (
                json.loads((out_exp / "last_failed_run.json").read_text(encoding="utf-8"))[
                    "run_status"
                ]
                == "expired_7d_window"
            )
        _done()

        # 24. R3 P1 #1: Billing ID vs created_at separation
        #     (a) valid numeric ID with broken created_at is STILL billed $0.005, counted as malformed
        #     (b) unidentifiable ID leaves pre-request reservation pending (never underestimates spend)
        out_bill = sandbox_root / "bill_sep"
        lg_bill = core.CostLedger(out_bill / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {"id": "81001", "author_id": "999", "created_at": "BROKEN", "text": "bad ts"}
                ],
                "meta": {"result_count": 1},
            },
        ):
            r_bad_ts = core.paginate_recent_search(
                tag="bad_ts",
                query="q",
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=10,
                max_pages=1,
                sort_order=None,
                pages_dir=out_bill / "pages",
                ledger=lg_bill,
                budget_usd=1.0,
                app=None,
            )
        assert r_bad_ts["malformed_count"] == 1
        assert r_bad_ts["status"] == "partial"
        assert abs(lg_bill.summarize()["est_cost_dedup_usd"] - 0.005) < 1e-9
        assert lg_bill.summarize()["pending_reserved_usd"] == 0.0

        out_unid = sandbox_root / "bill_unid"
        lg_unid = core.CostLedger(out_unid / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"text": "missing id completely"}],
                "meta": {"result_count": 1},
            },
        ):
            r_unid = core.paginate_recent_search(
                tag="unid",
                query="q",
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=10,
                max_pages=1,
                sort_order=None,
                pages_dir=out_unid / "pages",
                ledger=lg_unid,
                budget_usd=0.05,
                app=None,
            )
        assert r_unid["malformed_count"] == 1
        assert abs(lg_unid.summarize()["pending_reserved_usd"] - 0.05) < 1e-9
        assert abs(lg_unid.summarize()["effective_committed_usd"] - 0.05) < 1e-9
        _done()

        # 25. R2 P1 #3 + R3 P2 #2: Crypto default list-only reserves $0.90 across bot_main + bot_gap + auto authors;
        #     low-budget failed fetch persists budget_policy.json inherited by query; corrupt budget_policy fails closed
        out_resv = sandbox_root / "crypto_reserve"
        resv_calls: list[str] = []

        def fake_crypto_reserve(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            resv_calls.append(path)
            if path.startswith("/2/users"):
                return {"data": [{"id": "555001", "username": "u555", "name": "U"}]}
            # Return 20 tweets with uncached author -> costs $0.10, hitting list_budget_usd ($0.10 for total $1.00 - $0.90 reserve)
            return {
                "data": [
                    {
                        "id": str(30000 + i),
                        "author_id": str(555000 + i),
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": f"p{i}",
                    }
                    for i in range(20)
                ],
                "meta": {"result_count": 20},
            }

        with mock.patch.object(
            core, "run_xurl", side_effect=fake_crypto_reserve
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_resv),
                    "--cache-file", str(cache_file),
                    "--budget-usd", "1.00",
                    "--resolve-authors", "auto",
                    "--no-seed-local",
                ]
            )
        m_resv = json.loads((out_resv / "manifest.json").read_text(encoding="utf-8"))
        assert m_resv["mode"] == "list-only"  # crypto default!
        assert abs(m_resv["list_budget_usd"] - 0.10) < 1e-9  # 1.00 - 0.90 reserve
        # bot_gap and auto author lookup must NOT spend into the $0.90 hotspot reserve
        assert len(resv_calls) == 1, f"Expected only bot_main call, got {resv_calls}"
        assert m_resv["cost"]["est_cost_dedup_usd"] <= 0.10 + 1e-9
        # Follow-up hotspot query inherits $1.00 budget_policy.json and has $0.90 available!
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "39999",
                        "author_id": "999",
                        "created_at": "2026-12-15T14:00:00Z",
                        "text": "hotspot hit",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hotspot_check",
                    "--query", "aave",
                    "--out-dir", str(out_resv),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )

        # Low-budget failed fetch persists budget_policy.json; subsequent query inherits it (not $4.50!)
        out_lowfail = sandbox_root / "low_fail_policy"
        with mock.patch.object(
            core, "run_xurl", side_effect=RuntimeError("503 down")
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--cutoff", "2026-12-16 08:00:00",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_lowfail),
                        "--cache-file", str(cache_file),
                        "--budget-usd", "0.02",
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected fetch failure")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_lowfail / core.BUDGET_POLICY_FILE).exists()
        with mock.patch.object(core, "run_xurl") as m_lowq:
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "too_many",
                        "--tweet-ids", "1,2,3,4,5",  # $0.025 > inherited $0.02
                        "--out-dir", str(out_lowfail),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected inherited $0.02 budget cap block")
            except SystemExit:
                pass
            assert m_lowq.call_count == 0

        # Corrupt budget_policy.json fails closed (never falls back to $4.50)
        (out_lowfail / core.BUDGET_POLICY_FILE).write_text("{broken json", encoding="utf-8")
        with mock.patch.object(core, "run_xurl") as m_corrupt_bp:
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "after_corrupt",
                        "--tweet-ids", "1",
                        "--out-dir", str(out_lowfail),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected fail-closed exit on corrupt budget_policy.json")
            except SystemExit:
                pass
            assert m_corrupt_bp.call_count == 0
        _done()

        # 26. Verify --author-min-engagement filters low-engagement authors in auto mode (ignored in all)
        out_eng = sandbox_root / "eng_filter"
        eng_lookup_calls: list[str] = []

        def fake_eng_xurl(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if path.startswith("/2/users"):
                eng_lookup_calls.append(path)
                return {"data": [{"id": "66001", "username": "HighEng", "name": "H"}]}
            return {
                "data": [
                    {
                        "id": "41001",
                        "author_id": "66001",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "viral",
                        "public_metrics": {"like_count": 50, "retweet_count": 10},
                    },
                    {
                        "id": "41002",
                        "author_id": "66002",
                        "created_at": "2026-12-15T12:05:00Z",
                        "text": "quiet",
                        "public_metrics": {"like_count": 1, "retweet_count": 0},
                    },
                ],
                "meta": {"result_count": 2},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_eng_xurl):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_eng),
                    "--cache-file", str(cache_file),
                    "--resolve-authors", "auto",
                    "--author-min-engagement", "20",
                    "--no-seed-local",
                ]
            )
        assert len(eng_lookup_calls) == 1
        assert "66001" in eng_lookup_calls[0] and "66002" not in eng_lookup_calls[0]
        m_eng = json.loads((out_eng / "manifest.json").read_text(encoding="utf-8"))
        assert m_eng["author_resolution"]["skipped_low_engagement"] == 1
        assert m_eng["author_resolution"]["unresolved"] == 1
        _done()

        # 27. Verify seed-authors subcommand & pure read-only cmd_summary (never writes author_cache.json)
        seed_dir = sandbox_root / "seed_pack"
        (seed_dir / "tmp" / "grok-crypto").mkdir(parents=True)
        (seed_dir / "tmp" / "grok-crypto" / "2026-12-19.json").write_text(
            json.dumps(
                {
                    "tweets": [
                        {"id": "1", "author_id": "77001", "username": "SeededUser", "name": "SU"}
                    ]
                }
            ),
            encoding="utf-8",
        )
        ro_cache = sandbox_root / "ro_cache.json"
        # summary must NOT create or modify ro_cache even when local packs exist!
        with mock.patch.object(core, "WIKI_ROOT", seed_dir), mock.patch.dict(
            core.PROFILES["crypto"],
            {
                "wiki_root": seed_dir,
                "grok_pack_dir": seed_dir / "grok-packs" / "crypto",
                "legacy_grok_pack_dir": seed_dir / "tmp" / "grok-crypto",
            },
        ):
            out_ro_txt = sandbox_root / "ro_digest.txt"
            core.main(
                [
                    "--profile", "crypto", "summary",
                    "--out-dir", str(out_eng),
                    "--cache-file", str(ro_cache),
                    "--digest",
                    "--out", str(out_ro_txt),
                ]
            )
            assert not ro_cache.exists(), "cmd_summary must be strictly read-only!"
            # seed-authors writes to ro_cache
            core.main(
                [
                    "--profile", "crypto", "seed-authors",
                    "--cache-file", str(ro_cache),
                ]
            )
            assert ro_cache.exists()
            assert core.load_author_cache(ro_cache)["77001"]["username"] == "SeededUser"
        _done()

        # 28. Full chain: fetch -> query (same tag twice, different windows/status) -> merge ->
        #     query (--tweet-ids partial + full note_tweet + whole public_metrics snapshot) -> merge;
        #     verify fetch_baseline_id stability, window_bucket, reserved tag block, default cutoff inheritance,
        #     and R3 P1 #2 coverage regression guards (partial meta loss, zero-result failed group loss, snapshot tamper)
        out_chain = sandbox_root / "chain_merge"

        # Reject reserved fetch tag in query
        try:
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "bot_main",
                    "--query", "btc",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected exit 2 for reserved fetch tag")
        except SystemExit as exc:
            assert exc.code == 2

        # Step 1: fetch baseline (cutoff = 2026-12-16 08:00:00, window_start = 12-15 08:00:00, prev = 12-15 06:00:00)
        def fake_chain_fetch(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if "2026-12-14T22%3A00%3A00Z" in path:  # bot_gap
                return {
                    "data": [
                        {
                            "id": "90002",
                            "author_id": "999",
                            "created_at": "2026-12-14T23:00:00Z",
                            "text": "gap tweet",
                            "public_metrics": {"like_count": 5, "retweet_count": 0},
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            return {
                "data": [
                    {
                        "id": "90001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "short preview...",
                        "public_metrics": {"like_count": 50, "retweet_count": 1},  # score=52
                        "entities": {"urls": [{"expanded_url": "https://a.example/1"}]},
                    }
                ],
                "meta": {"result_count": 1},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_chain_fetch):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        m1 = json.loads((out_chain / "manifest.json").read_text(encoding="utf-8"))
        base_id = m1["fetch_baseline_id"]
        first_snap_path = out_chain / m1["tweets_file"]

        # Step 2a: Query #1 with tag="hotspot_a" (inherits cutoff_bj=2026-12-16T00:00:00Z, returns partial w/ next_token)
        seen_q_paths: list[str] = []

        def fake_q1(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            seen_q_paths.append(path)
            return {
                "data": [
                    {
                        "id": "90010",
                        "author_id": "999",
                        "created_at": "2026-12-15T15:00:00Z",
                        "text": "hotspot a partial",
                        "public_metrics": {"like_count": 3},
                    }
                ],
                "meta": {"result_count": 1, "next_token": "more_a"},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_q1):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hotspot_a",
                    "--query", "aave",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert "end_time=2026-12-16T00%3A00%3A00Z" in seen_q_paths[0], "query must inherit cutoff_bj"

        # Step 2b: Query #2 with SAME tag="hotspot_a" returning SAME ID 90010 but complete + post_cutoff tweet
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "90010",
                        "author_id": "999",
                        "created_at": "2026-12-15T15:00:00Z",
                        "text": "hotspot a complete",
                        "public_metrics": {"like_count": 3},
                    },
                    {
                        "id": "90011",
                        "author_id": "999",
                        "created_at": "2026-12-16T01:00:00Z",  # AFTER cutoff 00:00Z!
                        "text": "post cutoff news",
                        "public_metrics": {"like_count": 100},
                    },
                ],
                "meta": {"result_count": 2},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hotspot_a",
                    "--query", "aave v2",
                    "--end-time", "2026-12-16 10:00:00",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )

        # Step 2c: Query #3 zero-result failed query (must be preserved in coverage & guarded against deletion!)
        with mock.patch.object(
            core, "run_xurl", side_effect=RuntimeError("503 failed q")
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "hotspot_fail",
                        "--query", "broken",
                        "--out-dir", str(out_chain),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on failed query")
            except SystemExit:
                pass

        # Step 3: First merge
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_chain),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m2 = json.loads((out_chain / "manifest.json").read_text(encoding="utf-8"))
        assert m2["fetch_baseline_id"] == base_id
        assert m2["run_id"] != m1["run_id"]
        assert m2["run_status"] == "partial"
        assert "hotspot_a" in m2["coverage"]["incomplete_groups"]
        assert "hotspot_fail" in m2["coverage"]["incomplete_groups"]
        # Both hotspot_a runs kept as independent records
        ha_recs = [g for g in m2["groups"] if g["tag"] == "hotspot_a"]
        assert len(ha_recs) == 2
        assert {g["status"] for g in ha_recs} == {"partial", "complete"}

        # Step 4: Query #4 via --tweet-ids: partial return (requested 90001,90020,99999 -> missing 99999),
        #         90001 has note_tweet full text + extra URL + LOWER score (10 likes, 5 RT -> score 20 < 52)
        #         to verify whole real public_metrics snapshot (like=50, rt=1, NOT like=50 + rt=5!)
        #         90020 is an older out_of_window tweet
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "90001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "short preview...",
                        "note_tweet": {
                            "text": "FULL LONG NOTE TWEET TEXT WITH ALL EVIDENCE",
                            "entities": {"urls": [{"expanded_url": "https://b.example/2"}]},
                        },
                        "public_metrics": {"like_count": 10, "retweet_count": 5},
                    },
                    {
                        "id": "90020",
                        "author_id": "999",
                        "created_at": "2026-12-10T00:00:00Z",  # older than prev_cutoff
                        "text": "old evidence tweet",
                        "public_metrics": {"like_count": 2},
                    },
                ]
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "evidence_ids",
                    "--tweet-ids", "90001,90020,99999",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )

        # Step 5: Second merge (continuous fetch -> query -> merge -> query -> merge idempotency)
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_chain),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m3 = json.loads((out_chain / "manifest.json").read_text(encoding="utf-8"))
        assert m3["fetch_baseline_id"] == base_id
        ev_rec = next(g for g in m3["groups"] if g["tag"] == "evidence_ids")
        assert ev_rec["status"] == "partial"  # missing 99999!
        assert ev_rec["missing_ids"] == ["99999"]
        tweets_m3 = {
            t["id"]: t
            for t in json.loads((out_chain / "tweets_merged.json").read_text(encoding="utf-8"))
        }
        assert tweets_m3["90001"]["text"] == "FULL LONG NOTE TWEET TEXT WITH ALL EVIDENCE"
        assert tweets_m3["90001"]["urls"] == ["https://a.example/1", "https://b.example/2"]
        assert set(tweets_m3["90001"]["sources"]) == {"bot_main", "evidence_ids"}
        # Whole real snapshot preserved (NOT field-wise max {50, 5})!
        assert tweets_m3["90001"]["public_metrics"] == {"like_count": 50, "retweet_count": 1}
        assert tweets_m3["90001"]["window_bucket"] == "main"
        assert tweets_m3["90002"]["window_bucket"] == "gap"
        assert tweets_m3["90011"]["window_bucket"] == "post_cutoff"
        assert tweets_m3["90020"]["window_bucket"] == "out_of_window"

        # R3 P1 #2 Guard A: deleting the `partial` hotspot_a meta (even though `complete` still has ID 90010 & tag hotspot_a!)
        # MUST fail merge with exit 1 and preserve m3 snapshot!
        m3_bytes = (out_chain / "manifest.json").read_bytes()
        qdir = out_chain / "pages" / "queries"
        partial_ha_meta = next(
            p
            for p in qdir.glob("*hotspot_a_meta.json")
            if json.loads(p.read_text(encoding="utf-8"))["status"] == "partial"
        )
        saved_partial_text = partial_ha_meta.read_text(encoding="utf-8")
        partial_ha_meta.unlink()
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure when partial hotspot_a meta deleted")
        except SystemExit:
            pass
        assert (out_chain / "manifest.json").read_bytes() == m3_bytes
        partial_ha_meta.write_text(saved_partial_text, encoding="utf-8")

        # R3 P1 #2 Guard B: deleting zero-result failed group meta MUST fail merge!
        fail_meta = next(qdir.glob("*hotspot_fail_meta.json"))
        saved_fail_text = fail_meta.read_text(encoding="utf-8")
        fail_meta.unlink()
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure when zero-result failed group meta deleted")
        except SystemExit:
            pass
        assert (out_chain / "manifest.json").read_bytes() == m3_bytes
        fail_meta.write_text(saved_fail_text, encoding="utf-8")

        # Guard C: replacing a page file with empty `{}` MUST fail merge!
        ev_pf = out_chain / "pages" / ev_rec["page_files"][0]
        saved_ev_pf = ev_pf.read_text(encoding="utf-8")
        ev_pf.write_text("{}", encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure on empty {} page file")
        except SystemExit:
            pass
        assert (out_chain / "manifest.json").read_bytes() == m3_bytes
        ev_pf.write_text(saved_ev_pf, encoding="utf-8")

        # R3 P2 #1: summary --snapshot reads sibling _manifest.json (not current m3!)
        snap_out = sandbox_root / "snap_digest.txt"
        core.main(
            [
                "--profile", "crypto", "summary",
                "--snapshot", str(first_snap_path),
                "--cache-file", str(cache_file),
                "--digest",
                "--fold-short", "25",
                "--out", str(snap_out),
                "--no-seed-local",
            ]
        )
        snap_txt = snap_out.read_text(encoding="utf-8")
        assert "Total unique tweets: 2" in snap_txt  # m1 had 2 tweets, m3 has 5!
        assert "[SHORT]" in snap_txt and "id=90002" in snap_txt

        # Digest on m3 separates main/gap, post_cutoff, and out_of_window
        m3_digest = sandbox_root / "m3_digest.txt"
        core.main(
            [
                "--profile", "crypto", "summary",
                "--out-dir", str(out_chain),
                "--cache-file", str(cache_file),
                "--digest",
                "--out", str(m3_digest),
                "--no-seed-local",
            ]
        )
        m3_txt = m3_digest.read_text(encoding="utf-8")
        assert "当期主窗 (main)" in m3_txt
        assert "跨日空档 (gap)" in m3_txt
        assert "截止后新帖 (post_cutoff)" in m3_txt
        assert "窗外或历史补证 (out_of_window / unknown)" in m3_txt
        assert "FULL LONG NOTE TWEET TEXT WITH ALL EVIDENCE" in m3_txt
        _done()

        # 29. Verify new fetch isolates old queries & R3 P1 #3 legacy meta provenance check
        #     (a) New fetch with later cutoff on out_chain produces new fetch_baseline_id -> merge does NOT pull old queries
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "95001",
                        "author_id": "999",
                        "created_at": "2026-12-16T00:30:00Z",
                        "text": "fresh baseline tweet",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 09:00:00",
                    "--prev-cutoff", "2026-12-15 09:00:00",
                    "--out-dir", str(out_chain),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        m_fresh = json.loads((out_chain / "manifest.json").read_text(encoding="utf-8"))
        assert m_fresh["fetch_baseline_id"] != base_id
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_chain),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_fresh_merged = json.loads((out_chain / "manifest.json").read_text(encoding="utf-8"))
        fresh_ids = [
            t["id"]
            for t in json.loads((out_chain / "tweets_merged.json").read_text(encoding="utf-8"))
        ]
        assert fresh_ids == ["95001"]  # old queries from previous baseline isolated!
        assert len(m_fresh_merged["ignored_queries"]) >= 4

        # (b) Legacy manifest with one matching-end_time legacy hotspot and one mismatched-end_time legacy hotspot
        out_leg = sandbox_root / "legacy_prov"
        (out_leg / "pages").mkdir(parents=True)
        (out_leg / "runs").mkdir(parents=True)
        (out_leg / "pages" / "bot_main_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "71001",
                            "author_id": "999",
                            "created_at": "2026-12-15T12:00:00Z",
                            "text": "base",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_leg / "pages" / "hot_match_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "71002",
                            "author_id": "999",
                            "created_at": "2026-12-15T13:00:00Z",
                            "text": "matching legacy",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_leg / "pages" / "hot_match_meta.json").write_text(
            json.dumps(
                {
                    "tag": "hot_match",
                    "query": "q1",
                    "start_time": "2026-12-15T00:00:00Z",
                    "end_time": "2026-12-16T00:00:00Z",  # matches cutoff 2026-12-16 08:00:00
                    "pages": 1,
                    "page_files": ["hot_match_p01.json"],
                    "raw_count": 1,
                    "out_of_window_dropped": 0,
                    "status": "complete",
                    "stop_reason": "exhausted",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                }
            ),
            encoding="utf-8",
        )
        (out_leg / "pages" / "hot_old_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "71003",
                            "author_id": "999",
                            "created_at": "2026-12-15T11:00:00Z",
                            "text": "old T1 legacy",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_leg / "pages" / "hot_old_meta.json").write_text(
            json.dumps(
                {
                    "tag": "hot_old",
                    "query": "q2",
                    "start_time": "2026-12-14T22:00:00Z",
                    "end_time": "2026-12-15T22:00:00Z",  # MISMATCHES cutoff!
                    "pages": 1,
                    "page_files": ["hot_old_p01.json"],
                    "raw_count": 1,
                    "out_of_window_dropped": 0,
                    "status": "complete",
                    "stop_reason": "exhausted",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                }
            ),
            encoding="utf-8",
        )
        leg_base_tweets = json.dumps(
            [
                {
                    "id": "71001",
                    "author_id": "999",
                    "username": "OpenAI",
                    "name": "",
                    "created_at_utc": "2026-12-15T12:00:00Z",
                    "created_at_bj": "2026-12-15 20:00:00",
                    "text": "base",
                    "public_metrics": {},
                    "conversation_id": "",
                    "referenced_tweets": [],
                    "urls": [],
                    "url": "https://x.com/OpenAI/status/71001",
                    "sources": ["bot_main"],
                }
            ],
            ensure_ascii=False,
            indent=2,
        )
        (out_leg / "runs" / "leg1_tweets.json").write_text(leg_base_tweets, encoding="utf-8")
        (out_leg / "tweets_merged.json").write_text(leg_base_tweets, encoding="utf-8")
        (out_leg / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "crypto",
                    "report_date": "2026-12-16",
                    "run_id": "leg1",
                    "run_status": "partial",
                    "tweets_file": "runs/leg1_tweets.json",
                    "tweets_sha256": hashlib.sha256(leg_base_tweets.encode("utf-8")).hexdigest(),
                    "cutoff_bj": "2026-12-16T08:00:00+08:00",
                    "window_start_bj": "2026-12-15T08:00:00+08:00",
                    "prev_cutoff_bj": None,
                    "budget_usd": 4.5,
                    "list_budget_usd": 3.6,
                    "mode": "list-only",
                    "coverage": {
                        "status": "partial",
                        "omitted_sources": [],
                        "incomplete_groups": [],
                        "unrecoverable_gap": {"start_bj": "2026-12-01T00:00:00+08:00", "end_bj": "2026-12-09T00:00:00+08:00", "reason": "test_gap"},
                        "unscanned_history": [{"scope": "test"}],
                    },
                    "groups": [
                        {
                            "tag": "bot_main",
                            "query": "list:1",
                            "start_time": "2026-12-15T00:00:00Z",
                            "end_time": "2026-12-16T00:00:00Z",
                            "pages": 1,
                            "page_files": ["bot_main_p01.json"],
                            "raw_count": 1,
                            "out_of_window_dropped": 0,
                            "status": "complete",
                            "stop_reason": "exhausted",
                            "has_more_token": False,
                            "partial_errors_count": 0,
                        }
                    ],
                    "cost": {},
                }
            ),
            encoding="utf-8",
        )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_leg),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_leg = json.loads((out_leg / "manifest.json").read_text(encoding="utf-8"))
        leg_tweets = json.loads((out_leg / "tweets_merged.json").read_text(encoding="utf-8"))
        assert {t["id"] for t in leg_tweets} == {"71001", "71002"}  # hot_old NOT auto-adopted!
        assert m_leg["adopted_legacy_queries"] == ["hot_match_meta.json"]
        assert len(m_leg["ignored_legacy_metas"]) == 1
        assert m_leg["coverage"]["unrecoverable_gap"]["reason"] == "test_gap"
        assert m_leg["coverage"]["unscanned_history"] == [{"scope": "test"}]
        # R3 P2 #4: legacy tweet metrics_observed_at_utc remains None (never fabricated!)
        t_leg_match = next(t for t in leg_tweets if t["id"] == "71002")
        assert t_leg_match["metrics_observed_at_utc"] is None
        _done()

        # 30. Verify fetch -> query -> lookup-users shared budget cap enforcement
        out_shared = sandbox_root / "shared_cap"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": str(88000 + i),
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": f"t{i}",
                    }
                    for i in range(10)
                ],
                "meta": {"result_count": 10},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_shared),
                    "--cache-file", str(cache_file),
                    "--budget-usd", "0.06",  # 10 posts = $0.05, leaves $0.01
                    "--no-seed-local",
                ]
            )
        # lookup-users for 2 uncached users ($0.02 > $0.01 remaining) must be blocked by inherited budget_policy.json!
        with mock.patch.object(core, "run_xurl") as m_lu_block:
            try:
                core.main(
                    [
                        "--profile", "crypto", "lookup-users",
                        "--user-ids", "888001,888002",
                        "--out-dir", str(out_shared),
                        "--cache-file", str(cache_file),
                    ]
                )
                raise AssertionError("Expected lookup-users budget cap exit")
            except SystemExit:
                pass
            assert m_lu_block.call_count == 0
        _done()

        # 31. P1-1: Anomalous payload {"meta": {"result_count": 1}} (missing data) keeps reservation pending,
        #     marks malformed & partial, and protects existing valid snapshot; {"meta": {"result_count": 0}} stays normal empty
        out_anom = sandbox_root / "anom_meta_only"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "91001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "valid existing tweet",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_anom),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        anom_orig_merged = (out_anom / "tweets_merged.json").read_bytes()
        anom_orig_manifest = (out_anom / "manifest.json").read_bytes()
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"meta": {"result_count": 1}},
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_anom),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection exit on missing-data result_count=1")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_anom / "tweets_merged.json").read_bytes() == anom_orig_merged
        assert (out_anom / "manifest.json").read_bytes() == anom_orig_manifest
        lg_anom = core.CostLedger(out_anom / "cost_ledger.jsonl").summarize()
        assert lg_anom["pending_reserved_usd"] > 0, "Anomalous response must keep reservation pending"
        # Legitimate X API v2 empty response {"meta": {"result_count": 0}} settles cleanly
        out_empty_ok = sandbox_root / "empty_meta_ok"
        lg_empty_ok = core.CostLedger(out_empty_ok / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={"meta": {"result_count": 0}},
        ):
            res_empty = core.paginate_recent_search(
                tag="empty_ok",
                query="q",
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=10,
                max_pages=1,
                sort_order=None,
                pages_dir=out_empty_ok / "pages",
                ledger=lg_empty_ok,
                budget_usd=1.0,
                app=None,
            )
        assert res_empty["status"] == "empty" and res_empty["malformed_count"] == 0
        assert lg_empty_ok.summarize()["pending_reserved_usd"] == 0.0
        _done()

        # 32. P1-2: Explicit --adopt-query-run-id persists across subsequent plain merges & resets on new fetch
        out_adopt = sandbox_root / "adopt_persist"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "92001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "orphan query tweet",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            # Query BEFORE fetch -> fetch_baseline_id is None
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "orphan_q",
                    "--query", "eth",
                    "--date", "2026-12-16",
                    "--end-time", "2026-12-16 08:00:00",
                    "--out-dir", str(out_adopt),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        orphan_meta_path = next((out_adopt / "pages" / "queries").glob("*orphan_q_meta.json"))
        orphan_qid = json.loads(orphan_meta_path.read_text(encoding="utf-8"))["query_run_id"]
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "92002",
                        "author_id": "999",
                        "created_at": "2026-12-15T13:00:00Z",
                        "text": "baseline tweet",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_adopt),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        # First merge explicitly adopts orphan_qid
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_adopt),
                "--cache-file", str(cache_file),
                "--adopt-query-run-id", orphan_qid,
                "--no-seed-local",
            ]
        )
        m_ad1 = json.loads((out_adopt / "manifest.json").read_text(encoding="utf-8"))
        assert orphan_qid in m_ad1["adopted_query_run_ids"]
        assert {
            t["id"]
            for t in json.loads((out_adopt / "tweets_merged.json").read_text(encoding="utf-8"))
        } == {"92001", "92002"}
        # Second PLAIN merge (no --adopt-query-run-id) MUST succeed idempotently!
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_adopt),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_ad2 = json.loads((out_adopt / "manifest.json").read_text(encoding="utf-8"))
        assert orphan_qid in m_ad2["adopted_query_run_ids"]
        # New fetch resets adopted_query_run_ids
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "92003",
                        "author_id": "999",
                        "created_at": "2026-12-16T00:30:00Z",
                        "text": "new baseline",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 09:00:00",
                    "--prev-cutoff", "2026-12-15 09:00:00",
                    "--out-dir", str(out_adopt),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert json.loads((out_adopt / "manifest.json").read_text(encoding="utf-8"))["adopted_query_run_ids"] == []
        _done()

        # 33. P1-3: Tampering query/start_time/partial_errors_count OR duplicate query_run_id fails merge
        out_cov = sandbox_root / "cov_tamper"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "93001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "base",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_cov),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hot_cov",
                    "--query", "orig_query",
                    "--out-dir", str(out_cov),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_cov),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        cov_m_orig = (out_cov / "manifest.json").read_bytes()
        cov_q_meta = next((out_cov / "pages" / "queries").glob("*hot_cov_meta.json"))
        cov_q_orig_txt = cov_q_meta.read_text(encoding="utf-8")
        cov_q_obj = json.loads(cov_q_orig_txt)
        # Mutate query, start_time, and partial_errors_count while keeping IDs/sources/page_files identical
        cov_q_obj["query"] = "tampered_query"
        cov_q_obj["start_time"] = "2026-12-14T00:00:00Z"
        cov_q_obj["partial_errors_count"] = 2
        cov_q_meta.write_text(json.dumps(cov_q_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_cov),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure on tampered query coverage record")
        except SystemExit:
            pass
        assert (out_cov / "manifest.json").read_bytes() == cov_m_orig
        cov_q_meta.write_text(cov_q_orig_txt, encoding="utf-8")
        # Duplicate query_run_id in second meta file must also be rejected
        dup_q_meta = out_cov / "pages" / "queries" / "dup_hot_cov_meta.json"
        dup_q_meta.write_text(cov_q_orig_txt, encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_cov),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure on duplicate query_run_id")
        except SystemExit:
            pass
        assert (out_cov / "manifest.json").read_bytes() == cov_m_orig
        dup_q_meta.unlink()
        _done()

        # 34. P1-4: Legacy 3-second cutoff drift NOT auto-adopted; legacy page invalid ID surfaces malformed_records>0 & partial;
        #     non-list data + non-dict meta cannot bypass meta validation
        out_p14 = sandbox_root / "p14_legacy"
        (out_p14 / "pages").mkdir(parents=True)
        (out_p14 / "runs").mkdir(parents=True)
        (out_p14 / "pages" / "bot_main_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {"id": "94001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "ok"}
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        # 3-second drift end_time -> must be ignored without --adopt-legacy-queries
        (out_p14 / "pages" / "hot_3s_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {"id": "94002", "author_id": "999", "created_at": "2026-12-15T12:30:00Z", "text": "drift"}
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        (out_p14 / "pages" / "hot_3s_meta.json").write_text(
            json.dumps(
                {
                    "tag": "hot_3s",
                    "query": "q",
                    "start_time": "2026-12-15T00:00:00Z",
                    "end_time": "2026-12-16T00:00:03Z",  # 3s drift!
                    "pages": 1,
                    "page_files": ["hot_3s_p01.json"],
                    "raw_count": 1,
                    "out_of_window_dropped": 0,
                    "status": "complete",
                    "stop_reason": "exhausted",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                }
            ),
            encoding="utf-8",
        )
        # Exact match legacy hotspot whose page contains an invalid tweet ID (no malformed_count key in legacy meta)
        (out_p14 / "pages" / "hot_mal_p01.json").write_text(
            json.dumps(
                {
                    "data": [
                        {"id": "94003", "author_id": "999", "created_at": "2026-12-15T12:30:00Z", "text": "good"},
                        {"id": "bad_id", "author_id": "999", "created_at": "2026-12-15T12:31:00Z", "text": "bad"},
                    ],
                    "meta": {"result_count": 2},
                }
            ),
            encoding="utf-8",
        )
        (out_p14 / "pages" / "hot_mal_meta.json").write_text(
            json.dumps(
                {
                    "tag": "hot_mal",
                    "query": "q2",
                    "start_time": "2026-12-15T00:00:00Z",
                    "end_time": "2026-12-16T00:00:00Z",  # exact match
                    "pages": 1,
                    "page_files": ["hot_mal_p01.json"],
                    "raw_count": 1,
                    "out_of_window_dropped": 0,
                    "status": "complete",
                    "stop_reason": "exhausted",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                }
            ),
            encoding="utf-8",
        )
        p14_base = json.dumps(
            [
                {
                    "id": "94001",
                    "author_id": "999",
                    "username": "OpenAI",
                    "name": "",
                    "created_at_utc": "2026-12-15T12:00:00Z",
                    "created_at_bj": "2026-12-15 20:00:00",
                    "text": "ok",
                    "public_metrics": {},
                    "conversation_id": "",
                    "referenced_tweets": [],
                    "urls": [],
                    "url": "https://x.com/OpenAI/status/94001",
                    "sources": ["bot_main"],
                }
            ],
            ensure_ascii=False,
            indent=2,
        )
        (out_p14 / "runs" / "p14_orig_tweets.json").write_text(p14_base, encoding="utf-8")
        (out_p14 / "tweets_merged.json").write_text(p14_base, encoding="utf-8")
        (out_p14 / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "crypto",
                    "report_date": "2026-12-16",
                    "run_id": "p14_orig",
                    "run_status": "complete",
                    "tweets_file": "runs/p14_orig_tweets.json",
                    "tweets_sha256": hashlib.sha256(p14_base.encode("utf-8")).hexdigest(),
                    "cutoff_bj": "2026-12-16T08:00:00+08:00",
                    "window_start_bj": "2026-12-15T08:00:00+08:00",
                    "prev_cutoff_bj": None,
                    "budget_usd": 4.5,
                    "list_budget_usd": 3.6,
                    "mode": "list-only",
                    "coverage": {"status": "complete", "omitted_sources": [], "incomplete_groups": []},
                    "groups": [
                        {
                            "tag": "bot_main",
                            "query": "list:1",
                            "start_time": "2026-12-15T00:00:00Z",
                            "end_time": "2026-12-16T00:00:00Z",
                            "pages": 1,
                            "page_files": ["bot_main_p01.json"],
                            "raw_count": 1,
                            "out_of_window_dropped": 0,
                            "status": "complete",
                            "stop_reason": "exhausted",
                            "has_more_token": False,
                            "partial_errors_count": 0,
                        }
                    ],
                    "cost": {},
                }
            ),
            encoding="utf-8",
        )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_p14),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_p14 = json.loads((out_p14 / "manifest.json").read_text(encoding="utf-8"))
        assert m_p14["adopted_legacy_queries"] == ["hot_mal_meta.json"]  # 3s drift rejected!
        assert len(m_p14["ignored_legacy_metas"]) == 1
        assert m_p14["coverage"]["malformed_records"] == 1
        assert m_p14["run_status"] == "partial"
        assert "hot_mal" in m_p14["coverage"]["incomplete_groups"]
        # P2-1 check: original legacy baseline sibling manifest preserved before replacing manifest.json!
        orig_sib_m = out_p14 / "runs" / "p14_orig_manifest.json"
        assert orig_sib_m.exists()
        assert json.loads(orig_sib_m.read_text(encoding="utf-8"))["run_id"] == "p14_orig"
        # Non-list data + non-dict meta cannot bypass meta validation even when malformed_count=1
        bad_dm_page = out_p14 / "pages" / "bad_dm_p01.json"
        bad_dm_page.write_text(json.dumps({"data": "not_a_list", "meta": "not_a_dict"}), encoding="utf-8")
        try:
            core.load_and_validate_group_pages(
                out_p14 / "pages",
                {
                    "tag": "bad_dm",
                    "start_time": "2026-12-15T00:00:00Z",
                    "end_time": "2026-12-16T00:00:00Z",
                    "pages": 1,
                    "page_files": ["bad_dm_p01.json"],
                    "raw_count": 0,
                    "out_of_window_dropped": 0,
                    "malformed_count": 1,
                },
            )
            raise AssertionError("Expected ValueError on non-dict meta with non-list data")
        except ValueError as exc:
            assert "Invalid 'meta'" in str(exc) or "malformed_count mismatch" in str(exc)
        _done()

        # 35. P1-5: Multi-batch author lookup re-checks effective_committed_usd before batch 2
        #     (101 users, budget $1.01, batch 1 returns 99 valid + 1 unidentifiable -> committed=$1.99 > $1.01 -> batch 2 MUST NOT run)
        out_mb = sandbox_root / "multibatch_budget"
        mb_calls_auto = {"n": 0}

        def fake_mb_users(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            mb_calls_auto["n"] += 1
            return {
                "data": [
                    {"id": str(500000 + i), "username": f"u{i}", "name": f"U{i}"}
                    for i in range(99)
                ]
                + [{"username": "no_id_record"}]
            }

        mb_tweets = [
            {
                "id": str(600000 + i),
                "author_id": str(500000 + i),
                "created_at": "2026-12-15T12:00:00Z",
                "text": "x",
            }
            for i in range(101)
        ]
        lg_mb_auto = core.CostLedger(out_mb / "auto_ledger.jsonl")
        with mock.patch.object(core, "run_xurl", side_effect=fake_mb_users):
            core.resolve_missing_authors(
                tweets=mb_tweets,
                cache={},
                cache_updates={},
                ledger=lg_mb_auto,
                budget_usd=1.01,
                mode="all",
                app=None,
            )
        assert mb_calls_auto["n"] == 1, f"resolve_missing_authors must stop before batch 2, got {mb_calls_auto['n']}"

        # Same check for cmd_lookup_users
        out_mb_cli = sandbox_root / "multibatch_cli"
        mb_calls_cli = {"n": 0}

        def fake_mb_cli(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            mb_calls_cli["n"] += 1
            return {
                "data": [
                    {"id": str(510000 + i), "username": f"v{i}", "name": f"V{i}"}
                    for i in range(99)
                ]
                + [{"username": "no_id_record"}]
            }

        cli_ids = ",".join(str(510000 + i) for i in range(101))
        with mock.patch.object(core, "run_xurl", side_effect=fake_mb_cli):
            try:
                core.main(
                    [
                        "--profile", "crypto", "lookup-users",
                        "--user-ids", cli_ids,
                        "--budget-usd", "1.01",
                        "--out-dir", str(out_mb_cli),
                        "--cache-file", str(sandbox_root / "mb_cache.json"),
                    ]
                )
                raise AssertionError("Expected SystemExit when batch 2 blocked by budget")
            except SystemExit:
                pass
        assert mb_calls_cli["n"] == 1, f"cmd_lookup_users must stop before batch 2, got {mb_calls_cli['n']}"
        _done()

        # 36. P1-6: Error text redaction covers JSON Basic Authorization, multi-param OAuth header,
        #     truncated client_secret missing closing quote, and sanitizes BEFORE truncation
        s_json_basic = '{"headers":{"Authorization":"Basic dXNlcjpzZWNyZXRwYXNz"}}'
        r_jb = core.sanitize_error_text(s_json_basic)
        assert "dXNlcjpzZWNyZXRwYXNz" not in r_jb and "[REDACTED]" in r_jb

        s_oauth = (
            'Authorization: OAuth oauth_consumer_key="ck123", oauth_token="tok_secret_777", '
            'oauth_signature="sig_secret_888"'
        )
        r_oa = core.sanitize_error_text(s_oauth)
        assert "tok_secret_777" not in r_oa and "sig_secret_888" not in r_oa and "ck123" not in r_oa

        s_trunc = '{"error":"bad","client_secret":"super_secret_unclosed_value'
        r_tr = core.sanitize_error_text(s_trunc)
        assert "super_secret_unclosed_value" not in r_tr and "[REDACTED]" in r_tr

        # Verify run_xurl sanitizes BEFORE truncating at 400 chars
        long_err_payload = {
            "errors": [{"detail": "x" * 360}],
            "client_secret": "TAIL_SECRET_SHOULD_NOT_LEAK_1234567890",
        }
        long_proc = subprocess.CompletedProcess(
            args=["xurl"],
            returncode=0,
            stdout=json.dumps(long_err_payload),
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=long_proc):
            try:
                core.run_xurl("/2/tweets")
                raise AssertionError("Expected RuntimeError")
            except RuntimeError as exc:
                assert "TAIL_SECRET_SHOULD_NOT_LEAK" not in str(exc)
        _done()

        # 37. P2-2 & P2-3: Strict ASCII numeric IDs, safe overflow timestamp handling,
        #     and list-only digest shows mode, omitted search groups, and per-query coverage
        assert not core.is_valid_numeric_id("١٢٣")  # Arabic-Indic digits rejected
        assert not core.is_valid_numeric_id("²³")   # Unicode superscript digits rejected
        ok_ovf, reason_ovf = core.validate_raw_tweet(
            {"id": "12345", "created_at": "9999-12-31T23:59:59Z"}
        )
        assert not ok_ovf and reason_ovf == "invalid_created_at"
        assert not core.in_half_open_window(
            "9999-12-31T23:59:59Z",
            core.parse_bj_time("2026-12-15 08:00:00"),
            core.parse_bj_time("2026-12-16 08:00:00"),
        )
        # Digest on out_p14 (mode=list-only) shows Mode, Omitted sources, active_search_groups_skipped, Groups & Queries
        p14_digest = sandbox_root / "p14_digest.txt"
        core.main(
            [
                "--profile", "crypto", "summary",
                "--out-dir", str(out_p14),
                "--cache-file", str(cache_file),
                "--digest",
                "--out", str(p14_digest),
                "--no-seed-local",
            ]
        )
        p14_dtxt = p14_digest.read_text(encoding="utf-8")
        assert "Mode: list-only" in p14_dtxt
        assert "active_search_groups_skipped" in p14_dtxt
        assert "Omitted sources:" in p14_dtxt
        assert "Groups & Queries (2):" in p14_dtxt
        assert "hot_mal" in p14_dtxt
        _done()

        # 38. R2 P1-1: Truncated / non-object JSON with xurl rc=0 raises UncertainXurlOutcomeError
        #     and keeps pending budget reservation across ALL 4 API call paths!
        trunc_proc = subprocess.CompletedProcess(
            args=["xurl"], returncode=0, stdout='{"data":[{"id":"1"', stderr=""
        )
        nonobj_proc = subprocess.CompletedProcess(
            args=["xurl"], returncode=0, stdout='["unexpected_list"]', stderr=""
        )
        # (a) Search pagination
        out_u1 = sandbox_root / "uncertain_search"
        lg_u1 = core.CostLedger(out_u1 / "cost_ledger.jsonl")
        with mock.patch("subprocess.run", return_value=trunc_proc):
            core.paginate_recent_search(
                tag="u_search",
                query="q",
                start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z",
                max_results=10,
                max_pages=1,
                sort_order=None,
                pages_dir=out_u1 / "pages",
                ledger=lg_u1,
                budget_usd=1.0,
                app=None,
            )
        assert abs(lg_u1.summarize()["pending_reserved_usd"] - 0.05) < 1e-9

        # (b) query --tweet-ids
        out_u2 = sandbox_root / "uncertain_tids"
        with mock.patch("subprocess.run", return_value=nonobj_proc):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "u_tids",
                        "--tweet-ids", "111,222",
                        "--out-dir", str(out_u2),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on non-object JSON")
            except SystemExit:
                pass
        assert abs(core.CostLedger(out_u2 / "cost_ledger.jsonl").summarize()["pending_reserved_usd"] - 0.01) < 1e-9

        # (c) auto author resolution
        out_u3 = sandbox_root / "uncertain_auto_u"
        lg_u3 = core.CostLedger(out_u3 / "cost_ledger.jsonl")
        with mock.patch("subprocess.run", return_value=trunc_proc):
            core.resolve_missing_authors(
                tweets=[{"id": "1", "author_id": "999111", "created_at": "2026-12-15T12:00:00Z"}],
                cache={},
                cache_updates={},
                ledger=lg_u3,
                budget_usd=1.0,
                mode="all",
                app=None,
            )
        assert abs(lg_u3.summarize()["pending_reserved_usd"] - 0.01) < 1e-9

        # (d) manual lookup-users
        out_u4 = sandbox_root / "uncertain_manual_u"
        with mock.patch("subprocess.run", return_value=nonobj_proc):
            try:
                core.main(
                    [
                        "--profile", "crypto", "lookup-users",
                        "--user-ids", "999222,999223",
                        "--out-dir", str(out_u4),
                        "--cache-file", str(sandbox_root / "u4_cache.json"),
                    ]
                )
                raise AssertionError("Expected SystemExit on non-object JSON in lookup-users")
            except SystemExit:
                pass
        assert abs(core.CostLedger(out_u4 / "cost_ledger.jsonl").summarize()["pending_reserved_usd"] - 0.02) < 1e-9
        _done()

        # 39. R2 P1-2: Unified page structure validation across fetch --skip-gap AND query --tweet-ids
        #     (a) fetch --skip-gap reusing corrupted gap page {"meta":{"result_count":1}} protects prior 2-tweet snapshot
        out_sg_bad = sandbox_root / "skip_gap_corrupt"
        def fake_sg_init(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if "2026-12-14T22%3A00%3A00Z" in path:
                return {
                    "data": [{"id": "72002", "author_id": "999", "created_at": "2026-12-14T23:00:00Z", "text": "gap"}],
                    "meta": {"result_count": 1},
                }
            return {
                "data": [{"id": "72001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            }
        with mock.patch.object(core, "run_xurl", side_effect=fake_sg_init):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_sg_bad),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        sg_orig_m = json.loads((out_sg_bad / "manifest.json").read_text(encoding="utf-8"))
        assert sg_orig_m["merged_unique_tweets"] == 2
        sg_orig_bytes = (out_sg_bad / "manifest.json").read_bytes()
        gap_pf = next(g["page_files"][0] for g in sg_orig_m["groups"] if g["tag"] == "bot_gap")
        # Corrupt saved gap page to {"meta": {"result_count": 1}}
        (out_sg_bad / "pages" / gap_pf).write_text(
            json.dumps({"meta": {"result_count": 1}}), encoding="utf-8"
        )
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "72001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--skip-gap",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_sg_bad),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection when --skip-gap reuses corrupt page")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_sg_bad / "manifest.json").read_bytes() == sg_orig_bytes

        # (b) query --tweet-ids returning valid data + invalid non-dict meta marks partial & malformed_count=1,
        #     keeps reservation pending, AND merges cleanly as partial with malformed_records=1
        out_tid_meta = sandbox_root / "tid_bad_meta"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "73001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "base"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_tid_meta),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "73002", "author_id": "999", "created_at": "2026-12-15T13:00:00Z", "text": "ok"}],
                "meta": "bad_meta_string",
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "tid_meta_q",
                    "--tweet-ids", "73002",
                    "--out-dir", str(out_tid_meta),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        tm_meta = json.loads(
            next((out_tid_meta / "pages" / "queries").glob("*tid_meta_q_meta.json")).read_text(encoding="utf-8")
        )
        assert tm_meta["status"] == "partial" and tm_meta["malformed_count"] == 1
        assert core.CostLedger(out_tid_meta / "cost_ledger.jsonl").summarize()["pending_reserved_usd"] > 0
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_tid_meta),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_tm = json.loads((out_tid_meta / "manifest.json").read_text(encoding="utf-8"))
        assert m_tm["run_status"] == "partial" and m_tm["coverage"]["malformed_records"] == 1
        _done()

        # 40. R2 P1-3: Mid-pagination budget_cap_reached triggers degraded protection and preserves prior complete snapshot
        out_midb = sandbox_root / "mid_budget_protect"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {"id": str(74000 + i), "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": f"t{i}"}
                    for i in range(100)
                ],
                "meta": {"result_count": 100},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_midb),
                    "--cache-file", str(cache_file),
                    "--budget-usd", "2.00",
                    "--no-seed-local",
                ]
            )
        midb_orig_m = (out_midb / "manifest.json").read_bytes()
        assert json.loads(midb_orig_m.decode("utf-8"))["merged_unique_tweets"] == 100
        # Rerun with tighter budget so page 1 returns 20 tweets + next_token and page 2 hits budget_cap_reached
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {"id": str(74500 + i), "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": f"p{i}"}
                    for i in range(20)
                ],
                "meta": {"result_count": 20, "next_token": "more_p2"},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_midb),
                        "--cache-file", str(cache_file),
                        "--budget-usd", "0.60",  # $0.50 already spent -> $0.10 rem -> 20 tweets then cap reached
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection on mid-pagination budget_cap_reached")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_midb / "manifest.json").read_bytes() == midb_orig_m
        _done()

        # 41. R2 P1-4: Tampering raw page file after merge (injecting errors & next_token while keeping IDs/counts)
        #     MUST be rejected by merge via BOTH page-evidence verification AND page SHA-256!
        out_ptamp = sandbox_root / "page_tamper_r2"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "75001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "ok"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_ptamp),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hot_p14",
                    "--query", "sol",
                    "--out-dir", str(out_ptamp),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_ptamp),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        ptamp_m_orig = (out_ptamp / "manifest.json").read_bytes()
        q_rec_p14 = next(
            g for g in json.loads(ptamp_m_orig.decode("utf-8"))["groups"] if g["tag"] == "hot_p14"
        )
        q_pf_path = out_ptamp / "pages" / q_rec_p14["page_files"][0]
        q_pf_obj = json.loads(q_pf_path.read_text(encoding="utf-8"))
        q_pf_obj["errors"] = [{"detail": "injected partial error"}]
        q_pf_obj["meta"]["next_token"] = "injected_token"
        q_pf_path.write_text(json.dumps(q_pf_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_ptamp),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure on tampered raw page evidence/SHA-256")
        except SystemExit:
            pass
        assert (out_ptamp / "manifest.json").read_bytes() == ptamp_m_orig
        _done()

        # 42. R2 P1-5, P2-1, P2-2:
        #     (a) P1-5: JSON object with escaped-quote multi-param OAuth Authorization & API error message embedding JSON secret
        #     (b) P2-1: fetch replacing legacy manifest preserves original sibling _manifest.json
        #     (c) P2-2: 0.9s sub-second drift on legacy end_time NOT auto-adopted
        nested_oauth_raw = (
            '{"Authorization": "OAuth oauth_consumer_key=\\"ck_nest_1\\", '
            'oauth_token=\\"tok_nest_2\\", oauth_signature=\\"sig_nest_3\\""}'
        )
        red_noa = core.sanitize_error_text(nested_oauth_raw)
        assert "ck_nest_1" not in red_noa and "tok_nest_2" not in red_noa and "sig_nest_3" not in red_noa

        embedded_err_payload = {
            "errors": [
                {
                    "message": json.dumps(
                        {
                            "client_secret": "EMBEDDED_CS_SECRET_999",
                            "Authorization": 'OAuth oauth_token="EMBEDDED_TOK_888", oauth_signature="EMBEDDED_SIG_777"',
                        }
                    )
                }
            ]
        }
        emb_proc = subprocess.CompletedProcess(
            args=["xurl"], returncode=0, stdout=json.dumps(embedded_err_payload), stderr=""
        )
        with mock.patch("subprocess.run", return_value=emb_proc):
            try:
                core.run_xurl("/2/tweets")
                raise AssertionError("Expected RuntimeError on error payload")
            except RuntimeError as exc:
                es = str(exc)
                assert "EMBEDDED_CS_SECRET_999" not in es
                assert "EMBEDDED_TOK_888" not in es
                assert "EMBEDDED_SIG_777" not in es

        # P2-1 via fetch: legacy manifest without sibling _manifest.json replaced by newer fetch -> sibling saved!
        out_f_sib = sandbox_root / "fetch_preserves_sib"
        (out_f_sib / "runs").mkdir(parents=True)
        leg_snap_txt = json.dumps(
            [{"id": "76001", "author_id": "999", "created_at_utc": "2026-12-15T12:00:00Z", "text": "old", "sources": ["bot_main"]}]
        )
        (out_f_sib / "runs" / "old_base_tweets.json").write_text(leg_snap_txt, encoding="utf-8")
        (out_f_sib / "tweets_merged.json").write_text(leg_snap_txt, encoding="utf-8")
        (out_f_sib / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "crypto",
                    "report_date": "2026-12-16",
                    "run_id": "old_base",
                    "run_status": "complete",
                    "tweets_file": "runs/old_base_tweets.json",
                    "tweets_sha256": hashlib.sha256(leg_snap_txt.encode("utf-8")).hexdigest(),
                    "cutoff_bj": "2026-12-16T08:00:00+08:00",
                    "window_start_bj": "2026-12-15T08:00:00+08:00",
                }
            ),
            encoding="utf-8",
        )
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "76002", "author_id": "999", "created_at": "2026-12-16T00:30:00Z", "text": "new"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 09:00:00",
                    "--prev-cutoff", "2026-12-15 09:00:00",
                    "--out-dir", str(out_f_sib),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert (out_f_sib / "runs" / "old_base_manifest.json").exists()

        # P2-2: 0.9-second sub-second drift in legacy end_time MUST NOT be auto-adopted
        out_subsec = sandbox_root / "subsec_legacy"
        (out_subsec / "pages").mkdir(parents=True)
        (out_subsec / "runs").mkdir(parents=True)
        (out_subsec / "pages" / "bot_main_p01.json").write_text(
            json.dumps({"data": [{"id": "77001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "b"}], "meta": {"result_count": 1}}),
            encoding="utf-8",
        )
        (out_subsec / "pages" / "hot_subsec_p01.json").write_text(
            json.dumps({"data": [{"id": "77002", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "s"}], "meta": {"result_count": 1}}),
            encoding="utf-8",
        )
        (out_subsec / "pages" / "hot_subsec_meta.json").write_text(
            json.dumps(
                {
                    "tag": "hot_subsec",
                    "query": "q",
                    "start_time": "2026-12-15T00:00:00Z",
                    "end_time": "2026-12-16T00:00:00.900000Z",  # 0.9s drift!
                    "pages": 1,
                    "page_files": ["hot_subsec_p01.json"],
                    "raw_count": 1,
                    "out_of_window_dropped": 0,
                    "status": "complete",
                    "stop_reason": "exhausted",
                    "has_more_token": False,
                    "partial_errors_count": 0,
                }
            ),
            encoding="utf-8",
        )
        sub_base = json.dumps(
            [{"id": "77001", "author_id": "999", "created_at_utc": "2026-12-15T12:00:00Z", "text": "b", "sources": ["bot_main"]}]
        )
        (out_subsec / "runs" / "sub1_tweets.json").write_text(sub_base, encoding="utf-8")
        (out_subsec / "tweets_merged.json").write_text(sub_base, encoding="utf-8")
        (out_subsec / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "crypto",
                    "report_date": "2026-12-16",
                    "run_id": "sub1",
                    "run_status": "complete",
                    "tweets_file": "runs/sub1_tweets.json",
                    "tweets_sha256": hashlib.sha256(sub_base.encode("utf-8")).hexdigest(),
                    "cutoff_bj": "2026-12-16T08:00:00+08:00",
                    "window_start_bj": "2026-12-15T08:00:00+08:00",
                    "prev_cutoff_bj": None,
                    "coverage": {"status": "complete", "omitted_sources": [], "incomplete_groups": []},
                    "groups": [
                        {
                            "tag": "bot_main",
                            "query": "list:1",
                            "start_time": "2026-12-15T00:00:00Z",
                            "end_time": "2026-12-16T00:00:00Z",
                            "pages": 1,
                            "page_files": ["bot_main_p01.json"],
                            "raw_count": 1,
                            "out_of_window_dropped": 0,
                            "status": "complete",
                            "stop_reason": "exhausted",
                            "has_more_token": False,
                            "partial_errors_count": 0,
                        }
                    ],
                    "cost": {},
                }
            ),
            encoding="utf-8",
        )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_subsec),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_sub = json.loads((out_subsec / "manifest.json").read_text(encoding="utf-8"))
        assert m_sub["adopted_legacy_queries"] == []
        assert len(m_sub["ignored_legacy_metas"]) == 1
        _done()

        # 43. R3 P1-1: Cross-version upgrade of pre-hash R1/R2 merged manifests (both query & legacy_query)
        #     backfills page_sha256s cleanly, and enforces page_sha256s on subsequent merges
        out_mig = sandbox_root / "prehash_upgrade"
        shutil.copytree(out_leg, out_mig)  # already merged legacy_query manifest
        # Also add a normal query and merge it, then strip page_sha256s from manifest & query meta to simulate R2 format
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "78001", "author_id": "999", "created_at": "2026-12-15T14:00:00Z", "text": "r2 q"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "r2_q",
                    "--query", "btc",
                    "--out-dir", str(out_mig),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_mig),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        # Simulate pre-hash R2 manifest & query meta by removing page_sha256s
        mig_m = json.loads((out_mig / "manifest.json").read_text(encoding="utf-8"))
        for g in mig_m.get("groups", []):
            g.pop("page_sha256s", None)
        for fg in mig_m.get("fetch_groups", []):
            fg.pop("page_sha256s", None)
        (out_mig / "manifest.json").write_text(json.dumps(mig_m, ensure_ascii=False, indent=2), encoding="utf-8")
        for qp in (out_mig / "pages" / "queries").glob("*_meta.json"):
            qo = json.loads(qp.read_text(encoding="utf-8"))
            qo.pop("page_sha256s", None)
            qp.write_text(json.dumps(qo, ensure_ascii=False, indent=2), encoding="utf-8")
        # Upgrading merge MUST succeed and backfill page_sha256s on all groups!
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_mig),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        mig_m_after = json.loads((out_mig / "manifest.json").read_text(encoding="utf-8"))
        assert all(g.get("page_sha256s") for g in mig_m_after["groups"] if g.get("pages", 0) > 0)
        # Tampering a page AFTER backfill MUST fail merge
        leg_pf = out_mig / "pages" / "hot_match_p01.json"
        leg_pf_obj = json.loads(leg_pf.read_text(encoding="utf-8"))
        leg_pf_obj["data"][0]["text"] = "tampered after backfill"
        leg_pf.write_text(json.dumps(leg_pf_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_mig),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure after post-backfill page tamper")
        except SystemExit:
            pass
        _done()

        # 44. R3 P1-2: --skip-gap protects prior valid snapshot when gap page is deleted AND
        #     strictly blocks escaping page paths without reading or writing their contents
        out_sg2 = sandbox_root / "skip_gap_r3"
        def fake_sg2(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if "2026-12-14T22%3A00%3A00Z" in path:
                return {
                    "data": [{"id": "79002", "author_id": "999", "created_at": "2026-12-14T23:00:00Z", "text": "gap2"}],
                    "meta": {"result_count": 1},
                }
            return {
                "data": [{"id": "79001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main2"}],
                "meta": {"result_count": 1},
            }
        with mock.patch.object(core, "run_xurl", side_effect=fake_sg2):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_sg2),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        sg2_orig_bytes = (out_sg2 / "manifest.json").read_bytes()
        sg2_gap_meta_path = out_sg2 / "pages" / "bot_gap_meta.json"
        sg2_gap_meta = json.loads(sg2_gap_meta_path.read_text(encoding="utf-8"))
        # (a) Delete the registered gap page -> --skip-gap MUST trigger degraded protection and keep 2 tweets
        (out_sg2 / "pages" / sg2_gap_meta["page_files"][0]).unlink()
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "79001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main2"}],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--skip-gap",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_sg2),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection when gap page deleted")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_sg2 / "manifest.json").read_bytes() == sg2_orig_bytes

        # (b) Point bot_gap_meta.json outside pages/ -> MUST NOT read or write external tweet into *.partial.json!
        ext_file = out_sg2 / "outside_synthetic.json"
        ext_file.write_text(
            json.dumps(
                {
                    "data": [
                        {
                            "id": "79999",
                            "author_id": "999",
                            "created_at": "2026-12-14T23:00:00Z",
                            "text": "EXTERNAL_DO_NOT_LEAK",
                        }
                    ],
                    "meta": {"result_count": 1},
                }
            ),
            encoding="utf-8",
        )
        sg2_gap_meta["page_files"] = ["../outside_synthetic.json"]
        sg2_gap_meta_path.write_text(json.dumps(sg2_gap_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "79001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main2"}],
                "meta": {"result_count": 1},
            },
        ) as blocked_request:
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--skip-gap",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_sg2),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection on escaping gap page path")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_sg2 / "manifest.json").read_bytes() == sg2_orig_bytes
        # v2 detects the missing bound page before requests or writing partial results.
        blocked_request.assert_not_called()
        assert not (out_sg2 / "tweets_merged.partial.json").exists()
        _done()

        # 45. R3 P1-3: Partial-success responses (valid data + errors with synthetic secret) redact
        #     errors BEFORE saving raw page files & computing page_sha256s (search + tweet-ids)
        out_redp = sandbox_root / "redact_partial_page"
        part_secret_payload = {
            "data": [
                {
                    "id": "80101",
                    "author_id": "999",
                    "created_at": "2026-12-15T12:00:00Z",
                    "text": "public tweet",
                }
            ],
            "errors": [
                {
                    "detail": 'Authorization: Bearer PARTIAL_SECRET_TOK_111 client_secret="PARTIAL_CS_222"'
                }
            ],
            "meta": {"result_count": 1},
        }
        part_proc = subprocess.CompletedProcess(
            args=["xurl"],
            returncode=0,
            stdout=json.dumps(part_secret_payload),
            stderr="",
        )
        with mock.patch("subprocess.run", return_value=part_proc):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_redp),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "tid_red",
                    "--tweet-ids", "80101",
                    "--out-dir", str(out_redp),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        for pf in (out_redp / "pages").glob("*.json"):
            ptxt = pf.read_text(encoding="utf-8")
            assert "PARTIAL_SECRET_TOK_111" not in ptxt, f"Secret leaked in {pf.name}"
            assert "PARTIAL_CS_222" not in ptxt, f"Secret leaked in {pf.name}"
        # Merge must still pass with matching page_sha256s!
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_redp),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        _done()

        # 46. R3 P1-4: Signal termination (rc=-15 / rc=143) raises UncertainXurlOutcomeError & keeps reservation pending
        out_sig = sandbox_root / "signal_kill"
        lg_sig = core.CostLedger(out_sig / "cost_ledger.jsonl")
        for sig_rc in (-15, 143):
            sig_proc = subprocess.CompletedProcess(args=["xurl"], returncode=sig_rc, stdout="", stderr="")
            with mock.patch("subprocess.run", return_value=sig_proc):
                core.paginate_recent_search(
                    tag=f"sig_{abs(sig_rc)}",
                    query="q",
                    start_time="2026-12-15T00:00:00Z",
                    end_time="2026-12-16T00:00:00Z",
                    max_results=10,
                    max_pages=1,
                    sort_order=None,
                    pages_dir=out_sig / "pages",
                    ledger=lg_sig,
                    budget_usd=1.0,
                    app=None,
                )
        assert abs(lg_sig.summarize()["pending_reserved_usd"] - 0.10) < 1e-9
        _done()

        # 47. R3 P2-1: Dict-shaped `errors` (e.g., 2 keys) counted identically (=1) by search & merge
        out_derr = sandbox_root / "dict_errors_count"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "80201", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "ok"}],
                "errors": {"code": 123, "msg": "non-list error object"},
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_derr),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        m_derr = json.loads((out_derr / "manifest.json").read_text(encoding="utf-8"))
        assert m_derr["groups"][0]["partial_errors_count"] == 1
        # Merge MUST accept the exact same count without mismatch!
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_derr),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        _done()

        # 48. R4 P1: --skip-gap trusts published manifest.json (including backfilled page_sha256s) over mutable
        #     bot_gap_meta.json; degraded rerun never overwrites bot_gap_meta.json; neither Counterexample A nor B
        #     can downgrade or tamper a published complete gap!
        out_r4a = sandbox_root / "r4_counterexample_a"
        def fake_r4a_ok(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if "2026-12-14T22%3A00%3A00Z" in path:  # bot_gap (2 tweets across 2 pages)
                if "next_token=gp2" in path:
                    return {
                        "data": [{"id": "81003", "author_id": "999", "created_at": "2026-12-14T22:30:00Z", "text": "gap_p2"}],
                        "meta": {"result_count": 1},
                    }
                return {
                    "data": [{"id": "81002", "author_id": "999", "created_at": "2026-12-14T23:00:00Z", "text": "gap_p1"}],
                    "meta": {"result_count": 1, "next_token": "gp2"},
                }
            return {
                "data": [{"id": "81001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            }
        # Run 1: complete fetch (3 tweets)
        with mock.patch.object(core, "run_xurl", side_effect=fake_r4a_ok):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_r4a),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert json.loads((out_r4a / "manifest.json").read_text(encoding="utf-8"))["merged_unique_tweets"] == 3
        def model_pre_plan_snapshot(m):
            # Historical R2/R3 counterexamples predate immutable plans. Use matching legacy identifiers.
            for k in ("collection_plan", "collection_plan_sha256", "baseline_sha256", "coverage_detail"):
                m.pop(k)
            current = out_r4a / m["tweets_file"]
            m["run_id"] = m["fetch_baseline_id"] = m["run_id"].removeprefix("v2_")
            m["tweets_file"] = f"runs/{m['run_id']}_tweets.json"
            (out_r4a / m["tweets_file"]).write_bytes(current.read_bytes())

        # Fixture: committed gap spans both later cutoffs. A shorter gap must not be reused.
        baseline = json.loads((out_r4a / "manifest.json").read_text())
        model_pre_plan_snapshot(baseline)
        for g in baseline["groups"] + baseline["fetch_groups"]:
            if g["tag"] == "bot_gap":
                g["end_time"] = "2026-12-15T00:00:02Z"
        (out_r4a / "manifest.json").write_text(json.dumps(baseline))
        r4a_gap_meta_before = (out_r4a / "pages" / "bot_gap_meta.json").read_bytes()

        # Run 2: fetch fails mid-pagination on gap page 2 -> degraded protection preserves 3-tweet snapshot & bot_gap_meta.json!
        def fake_r4a_fail_mid_gap(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            if "2026-12-14T22%3A00%3A00Z" in path:
                if "next_token=gp2" in path:
                    raise RuntimeError("503 mid gap page 2")
                return {
                    "data": [{"id": "81002", "author_id": "999", "created_at": "2026-12-14T23:00:00Z", "text": "gap_p1"}],
                    "meta": {"result_count": 1, "next_token": "gp2"},
                }
            return {
                "data": [{"id": "81001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            }
        with mock.patch.object(core, "run_xurl", side_effect=fake_r4a_fail_mid_gap):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--cutoff", "2026-12-16 08:00:01",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_r4a),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected degraded protection on Run 2")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_r4a / "pages" / "bot_gap_meta.json").read_bytes() == r4a_gap_meta_before

        # Run 3: fetch --skip-gap MUST still publish all 3 tweets (complete) from committed manifest evidence!
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "81001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--skip-gap",
                    "--cutoff", "2026-12-16 08:00:01",
                    "--prev-cutoff", "2026-12-15 06:00:00",
                    "--out-dir", str(out_r4a),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        m_r4a3 = json.loads((out_r4a / "manifest.json").read_text(encoding="utf-8"))
        assert m_r4a3["merged_unique_tweets"] == 3 and m_r4a3["run_status"] == "complete"

        # Counterexample B: Simulate legacy R2 data (no page_sha256s in manifest or bot_gap_meta.json),
        # run merge to backfill page_sha256s into manifest.json, then tamper a gap tweet's text (same ID/count):
        # BOTH merge AND fetch --skip-gap MUST reject the tamper!
        r4b_m = json.loads((out_r4a / "manifest.json").read_text(encoding="utf-8"))
        model_pre_plan_snapshot(r4b_m)
        for g in r4b_m["groups"]:
            g.pop("page_sha256s", None)
        for fg in r4b_m["fetch_groups"]:
            fg.pop("page_sha256s", None)
        (out_r4a / "manifest.json").write_text(json.dumps(r4b_m, ensure_ascii=False, indent=2), encoding="utf-8")
        gm_nohash = json.loads((out_r4a / "pages" / "bot_gap_meta.json").read_text(encoding="utf-8"))
        gm_nohash.pop("page_sha256s", None)
        (out_r4a / "pages" / "bot_gap_meta.json").write_text(json.dumps(gm_nohash, ensure_ascii=False, indent=2), encoding="utf-8")
        # Merge backfills page_sha256s into manifest.json (while bot_gap_meta.json still lacks hashes!)
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_r4a),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        r4b_committed = (out_r4a / "manifest.json").read_bytes()
        r4b_gap_p1 = out_r4a / "pages" / gm_nohash["page_files"][0]
        r4b_p1_obj = json.loads(r4b_gap_p1.read_text(encoding="utf-8"))
        r4b_p1_obj["data"][0]["text"] = "TAMPERED_GAP_TEXT"
        r4b_gap_p1.write_text(json.dumps(r4b_p1_obj, ensure_ascii=False, indent=2), encoding="utf-8")
        # Both merge AND fetch --skip-gap must reject tamper!
        try:
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_r4a),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
            raise AssertionError("Expected merge failure on tampered gap text")
        except SystemExit:
            pass
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "81001", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "main"}],
                "meta": {"result_count": 1},
            },
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "fetch",
                        "--skip-gap",
                        "--cutoff", "2026-12-16 08:00:02",
                        "--prev-cutoff", "2026-12-15 06:00:00",
                        "--out-dir", str(out_r4a),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected fetch --skip-gap failure on tampered gap text")
            except SystemExit as exc:
                assert exc.code == 1
        assert (out_r4a / "manifest.json").read_bytes() == r4b_committed
        assert "TAMPERED_GAP_TEXT" not in (out_r4a / "tweets_merged.json").read_text(encoding="utf-8")
        _done()

        # 49. v4 #1: Strict URL status parsing (non-str, malformed, userinfo, non-std port,
        #     reserved paths, all-digit handles, /i/web/status/<id>) & readonly author hints
        assert core._extract_status_url_info(None) is None
        assert core._extract_status_url_info(12345) is None
        assert core._extract_status_url_info("https://[::1") is None  # urlsplit ValueError
        assert core._extract_status_url_info("https://x.com:badport/alice/status/1") is None
        assert core._extract_status_url_info("https://user@x.com/alice/status/1") is None
        assert core._extract_status_url_info("https://x.com:8443/alice/status/1") is None
        assert core._extract_status_url_info("https://evil.com/alice/status/1") is None
        assert core._extract_status_url_info("https://x.com/i/web/status/12345") == (None, "12345", False)
        assert core._extract_status_url_info("https://twitter.com/i/status/12345") == (None, "12345", False)
        assert core._extract_status_url_info("https://twitter.com/search/status/12345") == (None, "12345", False)
        assert core._extract_status_url_info("https://twitter.com/615818451/status/12345") == (None, "12345", False)
        assert core._extract_status_url_info("https://x.com/alice/status/12345") == ("alice", "12345", False)
        assert core._extract_status_url_info("https://x.com/alice/status/12345/photo/1") == ("alice", "12345", True)
        assert core._extract_status_url_info("https://x.com/alice/status/12345/extra/path") is None

        # Self-link harvest rejects /i/, /search/, numeric handles, userinfo, non-std port
        bad_self_cache: dict[str, dict[str, str]] = {}
        bad_self_tweets = [
            {
                "id": "1001",
                "author_id": "5001",
                "entities": {
                    "urls": [
                        {"expanded_url": "https://twitter.com/i/status/1001"},
                        {"expanded_url": "https://twitter.com/search/status/1001"},
                        {"expanded_url": "https://twitter.com/615818451/status/1001"},
                        {"expanded_url": "https://user@x.com/spoof/status/1001"},
                        {"expanded_url": "https://x.com:8443/spoof2/status/1001"},
                    ]
                },
            },
            {
                "id": "1002",
                "author_id": "5002",
                "entities": {
                    "urls": [{"expanded_url": "https://x.com/valid_user/status/1002/photo/1"}]
                },
            },
        ]
        assert core.harvest_authors_from_tweets(bad_self_tweets, bad_self_cache) == 1
        assert "5001" not in bad_self_cache
        assert bad_self_cache["5002"]["username"] == "valid_user"

        # Readonly hints: unambiguous quoted URL succeeds; unquoted, mixed /i/+fake,
        # dual-handle conflict, and cross-tweet same-author conflict are all poisoned
        hint_tweets = [
            {"id": "2001", "author_id": "7001", "username": "", "urls": []},
            {"id": "2002", "author_id": "7002", "username": "", "urls": []},
            {"id": "2003", "author_id": "7003", "username": "", "urls": []},
            {"id": "2004", "author_id": "7004", "username": "", "urls": []},
            {"id": "2005", "author_id": "7004", "username": "", "urls": []},
            {"id": "2006", "author_id": "7005", "username": "", "urls": []},
            # Legit unambiguous quote of 2001
            {
                "id": "3001",
                "author_id": "8001",
                "username": "quoter1",
                "referenced_tweets": [{"type": "quoted", "id": "2001"}],
                "urls": ["https://x.com/real_author/status/2001"],
            },
            # Unquoted spoof of 2002 (no referenced_tweets) -> ignored
            {
                "id": "3002",
                "author_id": "8002",
                "username": "spoofer",
                "referenced_tweets": [],
                "urls": ["https://x.com/fake_author/status/2002"],
            },
            # Mixed /i/status/2003 + fake/status/2003 in same quoting tweet -> poisons 7003 globally
            {
                "id": "3003",
                "author_id": "8003",
                "username": "quoter_mix",
                "referenced_tweets": [{"type": "quoted", "id": "2003"}],
                "urls": [
                    "https://twitter.com/i/status/2003",
                    "https://x.com/fake_mix/status/2003",
                ],
            },
            # Clean second quote of 2003 cannot rescue globally poisoned author 7003
            {
                "id": "3004",
                "author_id": "8004",
                "username": "quoter_clean",
                "referenced_tweets": [{"type": "quoted", "id": "2003"}],
                "urls": ["https://x.com/real_mix/status/2003"],
            },
            # Cross-tweet conflict for same author 7004 (tweets 2004 & 2005)
            {
                "id": "3005",
                "author_id": "8005",
                "username": "q4a",
                "referenced_tweets": [{"type": "quoted", "id": "2004"}],
                "urls": ["https://x.com/handle_a/status/2004"],
            },
            {
                "id": "3006",
                "author_id": "8006",
                "username": "q4b",
                "referenced_tweets": [{"type": "quoted", "id": "2005"}],
                "urls": ["https://x.com/handle_b/status/2005"],
            },
            # Same-tweet conflicting handles for 2006 -> poisons 7005 even if another tweet quotes cleanly
            {
                "id": "3007",
                "author_id": "8007",
                "username": "q5a",
                "referenced_tweets": [{"type": "quoted", "id": "2006"}],
                "urls": [
                    "https://x.com/handle_x/status/2006",
                    "https://x.com/handle_y/status/2006",
                ],
            },
            {
                "id": "3008",
                "author_id": "8008",
                "username": "q5b",
                "referenced_tweets": [{"type": "quoted", "id": "2006"}],
                "urls": ["https://x.com/handle_x/status/2006"],
            },
        ]
        hints_out = core._collect_readonly_author_hints(hint_tweets)
        assert hints_out == {"7001": "real_author"}, f"Unexpected hints: {hints_out}"
        _done()

        # 50. v4 #2: FatalEnvXurlError classification via mocked subprocess.run + full-lifecycle fail-fast
        def _mk_cp(rc: int, stdout: str = "", stderr: str = "") -> Any:
            return subprocess.CompletedProcess(["xurl"], rc, stdout, stderr)

        # (a) FileNotFoundError -> FatalEnvXurlError
        with mock.patch.object(subprocess, "run", side_effect=FileNotFoundError("no xurl")):
            try:
                core.run_xurl("/2/tweets/search/recent")
                raise AssertionError("Expected FatalEnvXurlError on FileNotFoundError")
            except core.FatalEnvXurlError:
                pass
        # (b) rc=1 real NoAuthMethod sample -> FatalEnvXurlError
        with mock.patch.object(
            subprocess,
            "run",
            return_value=_mk_cp(
                1,
                stderr="Error: Auth Error: NoAuthMethod (cause: no authentication method available)",
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent")
                raise AssertionError("Expected FatalEnvXurlError on NoAuthMethod")
            except core.FatalEnvXurlError as exc:
                assert "Hint:" in str(exc)
        # (c) rc=1 real TLS x509 sample -> FatalEnvXurlError
        with mock.patch.object(
            subprocess,
            "run",
            return_value=_mk_cp(
                1,
                stderr='Error: HTTP Error: Get "https://api.x.com/2/tweets/search/recent": tls: failed to verify certificate: x509: OSStatus -26276',
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent")
                raise AssertionError("Expected FatalEnvXurlError on TLS x509")
            except core.FatalEnvXurlError:
                pass
        # (d) rc=0 long (>500 chars) JSON with status=401 at end -> FatalEnvXurlError before truncation
        long_401 = json.dumps({"detail": "x" * 520, "title": "Unauthorized", "status": 401})
        with mock.patch.object(subprocess, "run", return_value=_mk_cp(0, stdout=long_401)):
            try:
                core.run_xurl("/2/tweets/search/recent")
                raise AssertionError("Expected FatalEnvXurlError on long 401 JSON")
            except core.FatalEnvXurlError:
                pass
        # (e) rc=0 top-level status=400 with nested status=401 & x509/NoAuthMethod -> ordinary RuntimeError
        tricky_400 = json.dumps(
            {
                "status": 400,
                "detail": "bad query mentioning x509: and NoAuthMethod",
                "errors": [{"status": 401, "message": "nested"}],
            }
        )
        with mock.patch.object(subprocess, "run", return_value=_mk_cp(0, stdout=tricky_400)):
            try:
                core.run_xurl("/2/tweets/search/recent")
                raise AssertionError("Expected RuntimeError on top-level 400")
            except core.FatalEnvXurlError:
                raise AssertionError("Top-level 400 must NOT be FatalEnvXurlError")
            except RuntimeError:
                pass
        # (f) rc=1 JSON status=400 & HTTP 429 mentioning NoAuthMethod -> ordinary RuntimeError
        for non_fatal_stderr in (
            '{"status": 400, "detail": "NoAuthMethod inside query"}',
            "HTTP 429 Too Many Requests: diagnostic mentions NoAuthMethod",
        ):
            with mock.patch.object(
                subprocess, "run", return_value=_mk_cp(1, stderr=non_fatal_stderr)
            ):
                try:
                    core.run_xurl("/2/tweets/search/recent")
                    raise AssertionError("Expected RuntimeError on rc=1 400/429")
                except core.FatalEnvXurlError:
                    raise AssertionError(f"Must NOT classify {non_fatal_stderr!r} as fatal")
                except RuntimeError:
                    pass

        # (g) First-call fatal error aborts after exactly 1 call (not 8)
        out_ff1 = sandbox_root / "ff_first"
        ff1_calls = 0

        def fake_ff1(cmd: list[str], **kwargs: Any) -> Any:
            nonlocal ff1_calls
            ff1_calls += 1
            return _mk_cp(
                1,
                stderr="Error: Auth Error: NoAuthMethod (cause: no authentication method available)",
            )

        with mock.patch.object(subprocess, "run", side_effect=fake_ff1):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--cutoff", "2026-12-16 08:00:00",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_ff1),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected exit 1 on first-call fatal error")
            except SystemExit as exc:
                assert exc.code == 1
        assert ff1_calls == 1, f"Expected 1 call on fatal fail-fast, got {ff1_calls}"
        assert core.CostLedger(out_ff1 / "cost_ledger.jsonl").summarize()["errors"] == 1

        # (h) Mid-pagination partial fatal error skips remaining groups & paid /2/users calls,
        #     marks skipped_fatal_env in incomplete_groups, and preserves gap across merge
        out_ff2 = sandbox_root / "ff_mid"
        ff2_paths: list[str] = []

        def fake_ff2(cmd: list[str], **kwargs: Any) -> Any:
            p = cmd[-1]
            ff2_paths.append(p)
            if len(ff2_paths) == 1:
                return _mk_cp(
                    0,
                    stdout=json.dumps(
                        {
                            "data": [
                                {
                                    "id": "66001",
                                    "author_id": "66999",  # uncached author!
                                    "created_at": "2026-12-15T12:00:00Z",
                                    "text": "page 1 ok",
                                }
                            ],
                            "meta": {"result_count": 1, "next_token": "tok_p2"},
                        }
                    ),
                )
            return _mk_cp(
                1,
                stderr='Error: HTTP Error: Get "https://api.x.com/2/tweets/search/recent": tls: failed to verify certificate: x509: OSStatus -26276',
            )

        with mock.patch.object(subprocess, "run", side_effect=fake_ff2):
            core.main(
                [
                    "--profile", "ai", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_ff2),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert len(ff2_paths) == 2, f"Expected exactly 2 calls (p1 ok + p2 fatal), got {ff2_paths}"
        assert not any("/2/users" in p for p in ff2_paths), "Must NOT call /2/users after fatal env error"
        m_ff2 = json.loads((out_ff2 / "manifest.json").read_text(encoding="utf-8"))
        assert m_ff2["run_status"] == "partial"
        assert "ai_list_main" in m_ff2["coverage"]["incomplete_groups"]
        assert "g1a_tools" in m_ff2["coverage"]["incomplete_groups"]
        assert any(g["status"] == "skipped_fatal_env" for g in m_ff2["groups"])
        assert m_ff2["author_resolution"]["api_resolved"] == 0
        assert m_ff2["author_resolution"]["unresolved"] == 1
        # Merge preserves skipped_fatal_env in incomplete_groups
        core.main(
            [
                "--profile", "ai", "merge",
                "--out-dir", str(out_ff2),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_ff2_merged = json.loads((out_ff2 / "manifest.json").read_text(encoding="utf-8"))
        assert m_ff2_merged["run_status"] == "partial"
        assert "g1a_tools" in m_ff2_merged["coverage"]["incomplete_groups"]

        # (i) Existing valid snapshot is PROTECTED (*.partial.json) if rerun hits fatal error mid-run
        ff2_prev_bytes = (out_ff2 / "manifest.json").read_bytes()
        ff3_calls = 0

        def fake_ff3(cmd: list[str], **kwargs: Any) -> Any:
            nonlocal ff3_calls
            ff3_calls += 1
            if ff3_calls == 1:
                return _mk_cp(
                    0,
                    stdout=json.dumps(
                        {
                            "data": [
                                {
                                    "id": "66002",
                                    "author_id": "66999",
                                    "created_at": "2026-12-15T13:00:00Z",
                                    "text": "rerun p1 ok",
                                }
                            ],
                            "meta": {"result_count": 1},
                        }
                    ),
                )
            return _mk_cp(1, stderr="Error: Auth Error: RefreshTokenError")

        with mock.patch.object(subprocess, "run", side_effect=fake_ff3):
            try:
                core.main(
                    [
                        "--profile", "ai", "fetch",
                        "--cutoff", "2026-12-16 09:00:00",
                        "--prev-cutoff", "2026-12-15 08:00:00",
                        "--out-dir", str(out_ff2),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected PROTECTED exit 1 on degraded fatal rerun")
            except SystemExit as exc:
                assert exc.code == 1
        assert ff3_calls == 2
        assert (out_ff2 / "manifest.json").read_bytes() == ff2_prev_bytes
        assert (out_ff2 / "manifest.partial.json").exists()
        _done()

        # 51. v4 #3 & #4: Context-matched --app inheritance, runs/ snapshot report-root hint,
        #     unverified standalone snapshot IDs-only, shlex.quote, and cmd_merge unresolved refresh
        out_app = sandbox_root / "app dir with spaces"
        cache_app = sandbox_root / "cache with spaces.json"
        seen_apps: list[str | None] = []

        def fake_app_fetch(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            seen_apps.append(app)
            if "/2/users" in path:
                return {"data": [{"id": "77001", "username": "u77001", "name": "U1"}]}
            return {
                "data": [
                    {
                        "id": "77101",
                        "author_id": "77001",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "baseline with explicit app",
                    }
                ],
                "meta": {"result_count": 1},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_app_fetch):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                    "--app", "for-my-agent",
                    "--no-seed-local",
                ]
            )
        m_app1 = json.loads((out_app / "manifest.json").read_text(encoding="utf-8"))
        assert m_app1["author_resolution"]["unresolved"] == 0
        snap_in_runs = out_app / m_app1["tweets_file"]
        assert snap_in_runs.parent.name == "runs"

        # Query omitting --app inherits "for-my-agent" when profile & date match
        seen_apps.clear()

        def fake_app_query(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            seen_apps.append(app)
            return {
                "data": [
                    {
                        "id": "77102",
                        "author_id": "77002",  # unresolved!
                        "created_at": "2026-12-15T13:00:00Z",
                        "text": "hotspot uncached author",
                    }
                ],
                "meta": {"result_count": 1},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_app_query):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hs_app",
                    "--query", "btc",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                    "--no-seed-local",
                ]
            )
        assert seen_apps == ["for-my-agent"], f"Expected inherited app, got {seen_apps}"

        # Mismatched date does NOT inherit app
        seen_apps.clear()
        with mock.patch.object(core, "run_xurl", side_effect=fake_app_query):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "hs_mismatch_date",
                    "--query", "eth",
                    "--date", "2026-12-15",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                    "--no-seed-local",
                ]
            )
        assert seen_apps == [None], f"Mismatched date must not inherit app: {seen_apps}"

        # Mismatched profile does NOT inherit app
        seen_apps.clear()
        with mock.patch.object(core, "run_xurl", side_effect=fake_app_query):
            core.main(
                [
                    "--profile", "ai", "query",
                    "--tag", "hs_mismatch_prof",
                    "--query", "llm",
                    "--date", "2026-12-16",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                    "--no-seed-local",
                ]
            )
        assert seen_apps == [None], f"Mismatched profile must not inherit app: {seen_apps}"

        # Merge refreshes author_resolution.unresolved from 0 -> 1 without corrupting fetch counters
        buf_merge = io.StringIO()
        with contextlib.redirect_stdout(buf_merge):
            core.main(
                [
                    "--profile", "crypto", "merge",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                    "--no-seed-local",
                ]
            )
        m_app2 = json.loads((out_app / "manifest.json").read_text(encoding="utf-8"))
        assert m_app2["author_resolution"]["unresolved"] == 1
        assert m_app2["author_resolution"]["api_resolved"] == 1
        merge_out = buf_merge.getvalue()
        hint_line = [ln for ln in merge_out.splitlines() if ln.startswith("Lookup hint")][0]
        parsed_hint_cmd = shlex.split(hint_line.split(":", 1)[1].strip())
        assert "--app" in parsed_hint_cmd and parsed_hint_cmd[parsed_hint_cmd.index("--app") + 1] == "for-my-agent"
        assert "--out-dir" in parsed_hint_cmd and parsed_hint_cmd[parsed_hint_cmd.index("--out-dir") + 1] == str(out_app)
        assert "--cache-file" in parsed_hint_cmd and parsed_hint_cmd[parsed_hint_cmd.index("--cache-file") + 1] == str(cache_app)

        # Standard runs/*_tweets.json snapshot in non-digest summary points --out-dir to report root (NOT runs/)
        m2_snap = out_app / m_app2["tweets_file"]
        sum_snap_out = sandbox_root / "sum_snap.txt"
        core.main(
            [
                "--profile", "crypto", "summary",
                "--snapshot", str(m2_snap),
                "--date", "2026-12-20",  # different CLI date; must use snapshot's 2026-12-16!
                "--cache-file", str(cache_app),
                "--out", str(sum_snap_out),
                "--no-seed-local",
            ]
        )
        sum_snap_txt = sum_snap_out.read_text(encoding="utf-8")
        snap_hint_ln = [ln for ln in sum_snap_txt.splitlines() if ln.startswith("Lookup hint")][0]
        snap_hint_cmd = shlex.split(snap_hint_ln.split(":", 1)[1].strip())
        assert snap_hint_cmd[snap_hint_cmd.index("--date") + 1] == "2026-12-16"
        assert Path(snap_hint_cmd[snap_hint_cmd.index("--out-dir") + 1]).resolve() == out_app.resolve()
        assert "runs" not in Path(snap_hint_cmd[snap_hint_cmd.index("--out-dir") + 1]).name
        assert snap_hint_cmd[snap_hint_cmd.index("--app") + 1] == "for-my-agent"

        # Standalone unverified snapshot without sibling manifest prints IDs only (no runnable command)
        orphan_snap = sandbox_root / "orphan_tweets.json"
        orphan_snap.write_text(m2_snap.read_text(encoding="utf-8"), encoding="utf-8")
        orphan_out = sandbox_root / "orphan_sum.txt"
        core.main(
            [
                "--profile", "crypto", "summary",
                "--snapshot", str(orphan_snap),
                "--cache-file", str(cache_app),
                "--out", str(orphan_out),
                "--no-seed-local",
            ]
        )
        orphan_txt = orphan_out.read_text(encoding="utf-8")
        assert "Unresolved IDs" in orphan_txt and "77002" in orphan_txt
        assert "Lookup hint" not in orphan_txt

        # lookup-users omitting --app inherits "for-my-agent", then merge resets unresolved -> 0
        seen_apps.clear()

        def fake_app_lu(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            seen_apps.append(app)
            return {"data": [{"id": "77002", "username": "u77002", "name": "U2"}]}

        with mock.patch.object(core, "run_xurl", side_effect=fake_app_lu):
            core.main(
                [
                    "--profile", "crypto", "lookup-users",
                    "--user-ids", "77002",
                    "--out-dir", str(out_app),
                    "--cache-file", str(cache_app),
                ]
            )
        assert seen_apps == ["for-my-agent"]
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_app),
                "--cache-file", str(cache_app),
                "--no-seed-local",
            ]
        )
        m_app3 = json.loads((out_app / "manifest.json").read_text(encoding="utf-8"))
        assert m_app3["author_resolution"]["unresolved"] == 0

        # Legacy manifest missing author_resolution does NOT raise KeyError in cmd_merge
        m_no_ar = dict(m_app3)
        m_no_ar.pop("author_resolution", None)
        core.atomic_write_text(out_app / "manifest.json", json.dumps(m_no_ar, ensure_ascii=False, indent=2))
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_app),
                "--cache-file", str(cache_app),
                "--no-seed-local",
            ]
        )
        m_app4 = json.loads((out_app / "manifest.json").read_text(encoding="utf-8"))
        assert m_app4["author_resolution"] == {"unresolved": 0, "manual_resolved": 1, "ledger_unique_users": 2}, m_app4["author_resolution"]
        _done()

        # 52. v4 #5a: --tweet-ids 100-item batching, failure/cache-error/page-write/meta-write isolation
        out_batch = sandbox_root / "batch_tids"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "88000",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "base",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_batch),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )

        # (a) 120 IDs -> 2 batches (100 + 20), 2 page files, merge loads all 120 + 1 baseline = 121
        ids_120 = [str(88100 + i) for i in range(120)]
        batch_sizes: list[int] = []

        def fake_120(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            req_ids = qs["ids"][0].split(",")
            batch_sizes.append(len(req_ids))
            return {
                "data": [
                    {
                        "id": tid,
                        "author_id": "999",
                        "created_at": "2026-12-15T14:00:00Z",
                        "text": f"tw {tid}",
                    }
                    for tid in req_ids
                ],
                "meta": {},
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_120):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "tids_120",
                    "--tweet-ids", ",".join(ids_120),
                    "--out-dir", str(out_batch),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        assert batch_sizes == [100, 20]
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_batch),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        assert json.loads((out_batch / "manifest.json").read_text(encoding="utf-8"))["merged_unique_tweets"] == 121

        # (b) Batch 1 succeeds, Batch 2 fails AND author cache save raises -> batch 1 meta still published & mergeable
        ids_105 = [str(88500 + i) for i in range(105)]
        b2_calls = 0

        def fake_b2_fail(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            nonlocal b2_calls
            b2_calls += 1
            if b2_calls == 1:
                qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                return {
                    "data": [
                        {
                            "id": tid,
                            "author_id": "999",
                            "created_at": "2026-12-15T14:00:00Z",
                            "text": f"ok {tid}",
                        }
                        for tid in qs["ids"][0].split(",")
                    ]
                }
            raise RuntimeError("503 batch 2 down")

        with mock.patch.object(core, "run_xurl", side_effect=fake_b2_fail), mock.patch.object(
            core, "merge_and_save_author_cache", side_effect=OSError("disk full cache")
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "tids_b2_fail",
                        "--tweet-ids", ",".join(ids_105),
                        "--out-dir", str(out_batch),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected non-zero exit on batch 2 failure")
            except SystemExit as exc:
                assert exc.code != 0
        b2_metas = sorted((out_batch / "pages" / "queries").glob("*_tids_b2_fail_meta.json"))
        assert len(b2_metas) == 1
        b2_meta = json.loads(b2_metas[0].read_text(encoding="utf-8"))
        assert b2_meta["status"] == "partial"
        assert b2_meta["pages"] == 1 and b2_meta["raw_count"] == 100
        assert len(b2_meta["missing_ids"]) == 5
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_batch),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        assert json.loads((out_batch / "manifest.json").read_text(encoding="utf-8"))["merged_unique_tweets"] == 221

        # (c) Batch 1 malformed leaves unsettled reservation -> Batch 2 aborted by per-batch budget re-check
        out_b_bud = sandbox_root / "batch_budget"
        ids_102 = [str(89000 + i) for i in range(102)]
        bb_calls = 0

        def fake_bb(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            nonlocal bb_calls
            bb_calls += 1
            # Return malformed payload (missing data & no errors -> unsettled $0.50 reservation)
            return {"meta": {}}

        with mock.patch.object(core, "run_xurl", side_effect=fake_bb):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "tids_unsettled",
                        "--tweet-ids", ",".join(ids_102),
                        "--budget-usd", "0.51",  # 102 * 0.005 = 0.51 upfront ok; after $0.50 unsettled, rem=0.01 < 0.01? Wait: 2*0.005=0.01, so cap=0.51? Use 105 ids & cap 0.525 -> rem=0.025, wait use 106 ids & cap 0.52 -> upfront check fails!
                        "--out-dir", str(out_b_bud),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
            except SystemExit:
                pass
        # Explicit test: 102 IDs with 1 billable ID + 1 unidentifiable ID on batch 1 leaves
        # $0.50 unsettled + $0.005 billed = $0.505 committed -> remaining $0.005 < $0.010 for 2-ID batch 2!
        out_b_bud2 = sandbox_root / "batch_budget2"
        bb2_calls = 0

        def fake_bb2(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            nonlocal bb2_calls
            bb2_calls += 1
            return {
                "data": [
                    {"id": "89000", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "ok"},
                    {"id": "bad_non_numeric", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "bad"},
                ]
            }

        with mock.patch.object(core, "run_xurl", side_effect=fake_bb2):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "tids_unsettled2",
                        "--tweet-ids", ",".join(ids_102),
                        "--budget-usd", "0.51",  # upfront 0.51 ok; after b1: 0.505 committed, rem=0.005 < 0.010
                        "--out-dir", str(out_b_bud2),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected budget_cap_reached exit on batch 2")
            except SystemExit as exc:
                assert "budget_cap_reached" in str(exc)
        assert bb2_calls == 1

        # (d) Batch 2 page write failure preserves Batch 1 & cost; metadata write failure still refreshes cost
        out_b_io = sandbox_root / "batch_io"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [{"id": "89500", "author_id": "999", "created_at": "2026-12-15T12:00:00Z", "text": "b"}],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_b_io),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        orig_atomic = core.atomic_write_text

        def fail_p02(path: Path, text: str) -> None:
            if path.name.endswith("_p02.json"):
                raise OSError("p02 disk full")
            orig_atomic(path, text)

        with mock.patch.object(core, "run_xurl", side_effect=fake_120), mock.patch.object(
            core, "atomic_write_text", side_effect=fail_p02
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "tids_p2_io",
                        "--tweet-ids", ",".join(ids_105),
                        "--out-dir", str(out_b_io),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected non-zero exit on p02 write failure")
            except SystemExit as exc:
                assert "page_write_failed" in str(exc)
        p2io_meta = json.loads(
            sorted((out_b_io / "pages" / "queries").glob("*_tids_p2_io_meta.json"))[0].read_text(encoding="utf-8")
        )
        assert p2io_meta["pages"] == 1 and p2io_meta["status"] == "partial"
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_b_io),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        assert json.loads((out_b_io / "manifest.json").read_text(encoding="utf-8"))["merged_unique_tweets"] == 101

        # Metadata write failure still refreshes manifest cost and propagates OSError
        prev_cost_io = json.loads((out_b_io / "manifest.json").read_text(encoding="utf-8"))["cost"]["dedup_posts_utc_day"]

        def fail_meta_write(path: Path, text: str) -> None:
            if path.name.endswith("_tids_meta_io_meta.json"):
                raise OSError("meta write failed")
            orig_atomic(path, text)

        with mock.patch.object(core, "run_xurl", side_effect=fake_120), mock.patch.object(
            core, "atomic_write_text", side_effect=fail_meta_write
        ):
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "tids_meta_io",
                        "--tweet-ids", "89901,89902",
                        "--out-dir", str(out_b_io),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected OSError on metadata write failure")
            except OSError as exc:
                assert "meta write failed" in str(exc)
        new_cost_io = json.loads((out_b_io / "manifest.json").read_text(encoding="utf-8"))["cost"]["dedup_posts_utc_day"]
        assert new_cost_io == prev_cost_io + 2
        _done()

        # 53. v4 #5b: cmd_query 7-day window rejection & clamping (signature-protected across merge)
        out_q7 = sandbox_root / "q_7d"
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "87001",
                        "author_id": "999",
                        "created_at": "2026-12-15T12:00:00Z",
                        "text": "base 7d",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "fetch",
                    "--cutoff", "2026-12-16 08:00:00",
                    "--prev-cutoff", "2026-12-15 08:00:00",
                    "--out-dir", str(out_q7),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        # Fully expired (>7d before fixed_test_now 2026-12-16 12:00) -> 0 API calls
        with mock.patch.object(core, "run_xurl") as m_q7_exp:
            try:
                core.main(
                    [
                        "--profile", "crypto", "query",
                        "--tag", "q_exp",
                        "--query", "old",
                        "--start-time", "2026-12-01 00:00:00",
                        "--end-time", "2026-12-02 00:00:00",
                        "--out-dir", str(out_q7),
                        "--cache-file", str(cache_file),
                        "--no-seed-local",
                    ]
                )
                raise AssertionError("Expected SystemExit on expired query window")
            except SystemExit as exc:
                assert "7-day" in str(exc)
            assert m_q7_exp.call_count == 0
        # Straddling 7-day floor (2026-12-09 12:01:00+08:00) -> clamped, status=partial, stop_reason tagged
        with mock.patch.object(
            core,
            "run_xurl",
            return_value={
                "data": [
                    {
                        "id": "87002",
                        "author_id": "999",
                        "created_at": "2026-12-15T13:00:00Z",
                        "text": "clamped ok",
                    }
                ],
                "meta": {"result_count": 1},
            },
        ):
            core.main(
                [
                    "--profile", "crypto", "query",
                    "--tag", "q_clamp",
                    "--query", "recent",
                    "--start-time", "2026-12-05 00:00:00",
                    "--end-time", "2026-12-16 08:00:00",
                    "--out-dir", str(out_q7),
                    "--cache-file", str(cache_file),
                    "--no-seed-local",
                ]
            )
        clamp_meta = json.loads(
            sorted((out_q7 / "pages" / "queries").glob("*_q_clamp_meta.json"))[0].read_text(encoding="utf-8")
        )
        assert clamp_meta["status"] == "partial"
        assert "clamped_7d_window(requested_start=2026-12-04T16:00:00Z)" in clamp_meta["stop_reason"]
        core.main(
            [
                "--profile", "crypto", "merge",
                "--out-dir", str(out_q7),
                "--cache-file", str(cache_file),
                "--no-seed-local",
            ]
        )
        m_q7 = json.loads((out_q7 / "manifest.json").read_text(encoding="utf-8"))
        assert "q_clamp" in m_q7["coverage"]["incomplete_groups"]
        _done()

        # 54. v4 #6: Source-aware --search-author-min-engagement & default-omission backward compat
        out_sa_def = sandbox_root / "sa_default"
        sa_tweets = [
            {"id": "51001", "author_id": "51101", "public_metrics": {"like_count": 0}},   # list, eng=0
            {"id": "51002", "author_id": "51102", "public_metrics": {"like_count": 100}}, # search, eng=100
        ]
        # Default omission (search_min_engagement=None): 1-user budget ($0.01) resolves search eng=100 first!
        lg_sa_def = core.CostLedger(out_sa_def / "cost_ledger.jsonl")
        seen_uids_def: list[str] = []

        def fake_u_def(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            uids = qs["ids"][0].split(",")
            seen_uids_def.extend(uids)
            return {"data": [{"id": u, "username": f"u{u}", "name": u} for u in uids]}

        with mock.patch.object(core, "run_xurl", side_effect=fake_u_def):
            core.resolve_missing_authors(
                tweets=sa_tweets,
                cache={},
                cache_updates={},
                ledger=lg_sa_def,
                budget_usd=0.01,
                mode="auto",
                app=None,
                min_engagement=0,
                list_author_ids={"51101"},
                search_min_engagement=None,
            )
        assert seen_uids_def == ["51102"], f"Default omission must keep engagement-first order: {seen_uids_def}"

        # Explicit search_min_engagement=2: 1-user budget ($0.01) prioritizes list author 51101 over search 51102!
        out_sa_pri = sandbox_root / "sa_priority"
        lg_sa_pri = core.CostLedger(out_sa_pri / "cost_ledger.jsonl")
        seen_uids_pri: list[str] = []

        def fake_u_pri(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
            uids = qs["ids"][0].split(",")
            seen_uids_pri.extend(uids)
            return {"data": [{"id": u, "username": f"u{u}", "name": u} for u in uids]}

        with mock.patch.object(core, "run_xurl", side_effect=fake_u_pri):
            core.resolve_missing_authors(
                tweets=sa_tweets,
                cache={},
                cache_updates={},
                ledger=lg_sa_pri,
                budget_usd=0.01,
                mode="auto",
                app=None,
                min_engagement=0,
                list_author_ids={"51101"},
                search_min_engagement=2,
            )
        assert seen_uids_pri == ["51101"], f"Explicit search threshold must prioritize list author: {seen_uids_pri}"

        # Threshold filtering: list(0) + dual-source(0) + search(5) resolved; search(0) skipped; mode=all ignores threshold
        sa_mix_tweets = [
            {"id": "52001", "author_id": "52101", "public_metrics": {"like_count": 0}},  # list only
            {"id": "52002", "author_id": "52102", "public_metrics": {"like_count": 0}},  # dual source
            {"id": "52003", "author_id": "52103", "public_metrics": {"like_count": 0}},  # search only, 0
            {"id": "52004", "author_id": "52104", "public_metrics": {"like_count": 5}},  # search only, 5
        ]
        lg_sa_mix = core.CostLedger((sandbox_root / "sa_mix") / "cost_ledger.jsonl")
        seen_mix: list[str] = []
        with mock.patch.object(
            core,
            "run_xurl",
            side_effect=lambda p, **kw: (
                seen_mix.extend(urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)["ids"][0].split(",")),
                {"data": [{"id": u, "username": f"u{u}", "name": u} for u in urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)["ids"][0].split(",")]},
            )[1],
        ):
            r_auto = core.resolve_missing_authors(
                tweets=sa_mix_tweets,
                cache={},
                cache_updates={},
                ledger=lg_sa_mix,
                budget_usd=1.0,
                mode="auto",
                app=None,
                min_engagement=0,
                list_author_ids={"52101", "52102"},
                search_min_engagement=2,
            )
        assert set(seen_mix) == {"52101", "52102", "52104"}
        assert r_auto["skipped_low_engagement"] == 1 and r_auto["unresolved"] == 1

        seen_all: list[str] = []
        lg_sa_all = core.CostLedger((sandbox_root / "sa_all") / "cost_ledger.jsonl")
        with mock.patch.object(
            core,
            "run_xurl",
            side_effect=lambda p, **kw: (
                seen_all.extend(urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)["ids"][0].split(",")),
                {"data": [{"id": u, "username": f"u{u}", "name": u} for u in urllib.parse.parse_qs(urllib.parse.urlsplit(p).query)["ids"][0].split(",")]},
            )[1],
        ):
            r_all = core.resolve_missing_authors(
                tweets=sa_mix_tweets,
                cache={},
                cache_updates={},
                ledger=lg_sa_all,
                budget_usd=1.0,
                mode="all",
                app=None,
                min_engagement=0,
                list_author_ids={"52101", "52102"},
                search_min_engagement=2,
            )
        assert set(seen_all) == {"52101", "52102", "52103", "52104"}
        assert r_all["skipped_low_engagement"] == 0
        _done()

        # 55. v4 #7: summary --digest main/gap split, Links (self-media filtered), Refs,
        #     bookmark_count engagement sort, AI-4 --fold-authors (20/5/10), --fold-short precedence, readonly
        out_dig = sandbox_root / "digest_v4"
        out_dig.mkdir(parents=True, exist_ok=True)
        ro_cache_v4 = sandbox_root / "ro_cache_v4.json"
        dig_tweets = [
            {
                "id": "61001",
                "author_id": "61101",
                "username": "high_bm",
                "name": "High BM",
                "created_at_utc": "2026-12-15T12:00:00Z",
                "created_at_bj": "2026-12-15 20:00:00",
                "window_bucket": "main",
                "text": "High bookmark post with external link and self photo " + ("A" * 40),
                "public_metrics": {"like_count": 1, "retweet_count": 0, "quote_count": 0, "bookmark_count": 50},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61001",
                "referenced_tweets": [{"type": "quoted", "id": "61006"}],
                "urls": [
                    "https://x.com/high_bm/status/61001/photo/1",
                    "https://example.org/paper.pdf",
                    "https://x.com/quoted_hint_u/status/61006",
                ],
                "url": "https://x.com/high_bm/status/61001",
                "sources": ["ai_list_main"],
            },
            {
                "id": "61002",
                "author_id": "61102",
                "username": "normal_likes",
                "name": "Normal Likes",
                "created_at_utc": "2026-12-15T11:00:00Z",
                "created_at_bj": "2026-12-15 19:00:00",
                "window_bucket": "main",
                "text": "Medium likes post without bookmarks " + ("B" * 40),
                "public_metrics": {"like_count": 20, "retweet_count": 0, "quote_count": 0, "bookmark_count": 0},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61002",
                "referenced_tweets": [],
                "urls": [],
                "url": "https://x.com/normal_likes/status/61002",
                "sources": ["ai_list_main"],
            },
            {
                "id": "61003",
                "author_id": "61103",
                "username": "fixture_author_a",
                "name": "Adam",
                "created_at_utc": "2026-12-15T10:00:00Z",
                "created_at_bj": "2026-12-15 18:00:00",
                "window_bucket": "main",
                "text": "Low engagement long spam post " + ("C" * 130),
                "public_metrics": {"like_count": 19, "retweet_count": 4, "quote_count": 0, "bookmark_count": 9},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61003",
                "referenced_tweets": [],
                "urls": [],
                "url": "https://x.com/fixture_author_a/status/61003",
                "sources": ["ai_list_main"],
            },
            {
                "id": "61004",
                "author_id": "61103",
                "username": "fixture_author_a",
                "name": "Adam",
                "created_at_utc": "2026-12-15T09:00:00Z",
                "created_at_bj": "2026-12-15 17:00:00",
                "window_bucket": "main",
                "text": "RT threshold expanded post " + ("D" * 40),
                "public_metrics": {"like_count": 0, "retweet_count": 5, "quote_count": 0, "bookmark_count": 0},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61004",
                "referenced_tweets": [],
                "urls": [],
                "url": "https://x.com/fixture_author_a/status/61004",
                "sources": ["ai_list_main"],
            },
            {
                "id": "61005",
                "author_id": "61103",
                "username": "fixture_author_a",
                "name": "Adam",
                "created_at_utc": "2026-12-15T08:00:00Z",
                "created_at_bj": "2026-12-15 16:00:00",
                "window_bucket": "main",
                "text": "short spam",  # hits BOTH --fold-short 20 and --fold-authors -> [SHORT] wins
                "public_metrics": {"like_count": 1, "retweet_count": 0, "quote_count": 0, "bookmark_count": 0},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61005",
                "referenced_tweets": [],
                "urls": [],
                "url": "https://x.com/fixture_author_a/status/61005",
                "sources": ["ai_list_main"],
            },
            {
                "id": "61006",
                "author_id": "61106",
                "username": "",  # unresolved -> gets readonly hint:@quoted_hint_u?
                "name": "",
                "created_at_utc": "2026-12-14T23:00:00Z",
                "created_at_bj": "2026-12-15 07:00:00",
                "window_bucket": "gap",
                "text": "Gap post with unresolved author " + ("E" * 40),
                "public_metrics": {"like_count": 0, "retweet_count": 0, "quote_count": 0, "bookmark_count": 10},
                "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                "conversation_id": "61006",
                "referenced_tweets": [],
                "urls": [],
                "url": "https://x.com/i/web/status/61006",
                "sources": ["ai_list_gap"],
            },
        ]
        dig_json = json.dumps(dig_tweets, ensure_ascii=False, indent=2)
        dig_sha = hashlib.sha256(dig_json.encode("utf-8")).hexdigest()
        (out_dig / "tweets_merged.json").write_text(dig_json, encoding="utf-8")
        (out_dig / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "ai",
                    "report_date": "2026-12-16",
                    "run_status": "complete",
                    "tweets_file": "tweets_merged.json",
                    "tweets_sha256": dig_sha,
                    "cutoff_bj": "2026-12-16T08:00:00+08:00",
                    "window_start_bj": "2026-12-15T08:00:00+08:00",
                    "prev_cutoff_bj": "2026-12-15T06:00:00+08:00",
                    "mode": "full",
                    "app": "for-my-agent",
                    "coverage": {"status": "complete", "incomplete_groups": [], "malformed_records": 0},
                    "cost": {"est_cost_dedup_usd": 0.03, "est_cost_gross_usd": 0.03, "dedup_posts_utc_day": 6, "dedup_users_utc_day": 0},
                    "groups": [],
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        dig_out_file = sandbox_root / "dig_v4.txt"
        core.main(
            [
                "--profile", "ai", "summary",
                "--out-dir", str(out_dig),
                "--cache-file", str(ro_cache_v4),
                "--digest",
                "--fold-short", "20",
                "--fold-authors", "fixture_author_a",
                "--out", str(dig_out_file),
                "--no-seed-local",
            ]
        )
        assert not ro_cache_v4.exists(), "summary must remain strictly read-only!"
        dig_txt = dig_out_file.read_text(encoding="utf-8")
        assert "=== 当期主窗 (main) (5) ===" in dig_txt
        assert "=== 跨日空档 (gap) (1) ===" in dig_txt
        # bookmark_count=50 puts 61001 ahead of like_count=20 (61002)
        assert dig_txt.index("61001") < dig_txt.index("61002")
        # Links filters self-media photo/1 but keeps paper.pdf & quoted URL
        assert "Links: https://example.org/paper.pdf | https://x.com/quoted_hint_u/status/61006" in dig_txt
        assert "/status/61001/photo/1" not in dig_txt
        assert "Refs: quoted:61006" in dig_txt
        # AI-4 folding: 61003 folded ([FOLD]), 61004 expanded (RT=5), 61005 [SHORT] wins over [FOLD]
        assert "[FOLD]" in dig_txt and "id=61003" in dig_txt
        assert "RT threshold expanded post" in dig_txt and "id=61004" not in dig_txt
        assert "[SHORT]" in dig_txt and "id=61005" in dig_txt
        # Unresolved author 61106 gets readonly hint AND remains in Unresolved Authors
        assert "uid:61106 (hint:@quoted_hint_u?)" in dig_txt
        assert "=== Unresolved Authors ===" in dig_txt and "61106" in dig_txt.split("=== Unresolved Authors ===")[1]
        _done()

        # 56. R1 P1-1: Strict URL & handle validation blocks double-slash, trailing newline, empty port
        assert not core.is_valid_username("alice\n"), "Trailing newline must fail is_valid_username"
        assert not core.is_valid_numeric_id("12345\n"), "Trailing newline must fail is_valid_numeric_id"
        assert core._extract_status_url_info("https://x.com//alice/status/12345") is None
        assert core._extract_status_url_info("https://x.com/alice//status/12345") is None
        assert core._extract_status_url_info("https://x.com/alice/status/12345//") is None
        assert core._extract_status_url_info("https://x.com/alice\n/status/12345") is None
        assert core._extract_status_url_info("https://x.com/alice/status/12345\n") is None
        assert core._extract_status_url_info("https://x.com/al\tice/status/12345") is None
        assert core._extract_status_url_info(" https://x.com/alice/status/12345") is None
        assert core._extract_status_url_info("https://x.com/alice/status/12345 ") is None
        assert core._extract_status_url_info("https://x.com:/alice/status/12345") is None
        assert core._extract_status_url_info("https://x.com:0443/alice/status/12345") is None
        # Valid single trailing slash & default port still accepted
        assert core._extract_status_url_info("https://x.com/alice/status/12345/") == ("alice", "12345", False)
        assert core._extract_status_url_info("https://x.com:443/alice/status/12345") == ("alice", "12345", False)
        r1_cache: dict[str, dict[str, str]] = {}
        r1_added = core.harvest_authors_from_tweets(
            [
                {
                    "id": "12345",
                    "author_id": "91001",
                    "entities": {
                        "urls": [
                            {"expanded_url": "https://x.com//alice/status/12345"},
                            {"expanded_url": "https://x.com/alice\n/status/12345"},
                            {"expanded_url": "https://x.com:/alice/status/12345"},
                        ]
                    },
                }
            ],
            r1_cache,
        )
        assert r1_added == 0 and "91001" not in r1_cache
        _done()

        # 57. R1 P1-2: Malformed expanded_url (dict/list/int) & malformed entities never crash merge/harvest
        mal_tw = {
            "id": "92001",
            "author_id": "92101",
            "created_at": "2026-12-15T12:00:00Z",
            "text": "malformed url payload test",
            "entities": {
                "urls": [
                    {"expanded_url": {"nested": "dict"}},
                    {"expanded_url": ["https://example.org"]},
                    {"expanded_url": 12345},
                    {"expanded_url": "https://example.org/ok"},
                ]
            },
            "note_tweet": {"entities": {"urls": [{"expanded_url": {"bad": 1}}]}},
            "urls": [{"bad": 2}, "https://example.org/raw"],
        }
        ok_mal, _ = core.validate_raw_tweet(mal_tw)
        assert ok_mal
        mal_cache: dict[str, dict[str, str]] = {}
        assert core.harvest_authors_from_tweets([mal_tw], mal_cache) == 0
        mal_merged = core.merge_and_dedup_tweets(
            [{"tag": "mal_g", "recorded_at_utc": "2026-12-16T00:00:00Z", "tweets": [mal_tw]}],
            mal_cache,
        )
        assert len(mal_merged) == 1
        assert mal_merged[0]["urls"] == ["https://example.org/ok", "https://example.org/raw"]
        _done()

        # 58. R1 P1-3: Complete HTTP error classification (rc=0 status:401+meta -> FatalEnv; 501/599+NoAuthMethod -> non-fatal)
        with mock.patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=["xurl"],
                returncode=0,
                stdout=json.dumps({"status": 401, "meta": {"result_count": 0}}),
                stderr="",
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent?query=test")
                raise AssertionError("Expected FatalEnvXurlError for rc=0 status:401 with meta")
            except core.FatalEnvXurlError:
                pass
        with mock.patch.object(
            subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                args=["xurl"],
                returncode=0,
                stdout=json.dumps({"status": 501, "meta": {"result_count": 0}}),
                stderr="",
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent?query=test")
                raise AssertionError("Expected non-fatal RuntimeError for rc=0 status:501 with meta")
            except core.FatalEnvXurlError as exc:
                raise AssertionError(f"HTTP 501 must NOT be FatalEnvXurlError: {exc}") from exc
            except RuntimeError:
                pass
        assert not core._is_fatal_cli_error("Error: HTTP 501 Not Implemented: NoAuthMethod")
        assert not core._is_fatal_cli_error('{"status": 599, "detail": "NoAuthMethod x509:"}')
        assert not core._is_fatal_cli_error("HTTP/1.1 599 Server Error: RefreshTokenError")
        assert not core._is_fatal_payload_error({"status": 501, "errors": [{"status": 401}]})
        assert not core._is_fatal_payload_error({"status": 599, "errors": [{"status": 401}]})
        assert core._is_fatal_cli_error('{"status": 401, "title": "Unauthorized"}')
        _done()

        # 59. R1 P1-4: Default today folder containing yesterday's manifest MUST NOT inherit app when --date omitted
        fake_work_root = sandbox_root / "fake_ai_work"
        today_dir = fake_work_root / "2026-12-16"  # matches _FAKE_NOW_BJ
        today_dir.mkdir(parents=True, exist_ok=True)
        (today_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "profile": "ai",
                    "report_date": "2026-12-15",  # YESTERDAY!
                    "app": "yesterday-app",
                    "fetch_baseline_id": "yesterday-baseline",
                    "cutoff_bj": "2026-12-15 08:00:00",
                }
            ),
            encoding="utf-8",
        )
        seen_yest_apps: list[str | None] = []
        orig_ai_root = core.PROFILES["ai"]["work_root"]
        core.PROFILES["ai"]["work_root"] = fake_work_root
        try:
            with mock.patch.object(
                core,
                "run_xurl",
                side_effect=lambda path, app=None, **kw: (
                    seen_yest_apps.append(app),
                    {"data": [{"id": "93001", "author_id": "93101", "created_at": "2026-12-15T12:00:00Z", "text": "ok"}], "meta": {"result_count": 1}},
                )[1],
            ):
                core.main(
                    [
                        "--profile", "ai", "query",
                        "--tag", "yest_chk",
                        "--query", "llm",
                        "--cache-file", str(sandbox_root / "yest_cache.json"),
                        "--no-seed-local",
                    ]
                )
            with mock.patch.object(
                core,
                "run_xurl",
                side_effect=lambda path, app=None, **kw: (
                    seen_yest_apps.append(app),
                    {"data": [{"id": "93101", "username": "u93101", "name": "U"}]},
                )[1],
            ):
                core.main(
                    [
                        "--profile", "ai", "lookup-users",
                        "--user-ids", "93101",
                        "--cache-file", str(sandbox_root / "yest_cache.json"),
                    ]
                )
        finally:
            core.PROFILES["ai"]["work_root"] = orig_ai_root
        assert seen_yest_apps == [None, None], f"Yesterday manifest in today dir leaked app: {seen_yest_apps}"
        yest_meta_path = next((today_dir / "pages" / "queries").glob("*_meta.json"))
        yest_meta = json.loads(yest_meta_path.read_text(encoding="utf-8"))
        assert yest_meta["report_date"] == "2026-12-16"
        assert yest_meta["fetch_baseline_id"] is None
        assert yest_meta["end_time"] == core.to_x_utc(fixed_test_now - dt.timedelta(seconds=20))
        _done()

        # 60. R1 P2-5: Custom --out-dir without manifest.json emits Unresolved IDs only (no runnable lookup-users command)
        orphan_dir = sandbox_root / "orphan_dir_only"
        orphan_dir.mkdir(parents=True, exist_ok=True)
        (orphan_dir / "tweets_merged.json").write_text(
            json.dumps(
                [
                    {
                        "id": "94001",
                        "author_id": "94101",
                        "username": "",
                        "name": "",
                        "created_at_utc": "2026-12-15T12:00:00Z",
                        "created_at_bj": "2026-12-15 20:00:00",
                        "window_bucket": "main",
                        "text": "orphan dir tweet",
                        "public_metrics": {"like_count": 5},
                        "metrics_observed_at_utc": "2026-12-16T00:00:00Z",
                        "conversation_id": "94001",
                        "referenced_tweets": [],
                        "urls": [],
                        "url": "https://x.com/i/web/status/94001",
                        "sources": ["ai_list_main"],
                    }
                ]
            ),
            encoding="utf-8",
        )
        orphan_dir_out = sandbox_root / "orphan_dir_sum.txt"
        core.main(
            [
                "--profile", "ai", "summary",
                "--out-dir", str(orphan_dir),
                "--cache-file", str(sandbox_root / "orphan_ro_cache.json"),
                "--out", str(orphan_dir_out),
                "--no-seed-local",
            ]
        )
        orphan_dir_txt = orphan_dir_out.read_text(encoding="utf-8")
        assert "Unresolved IDs" in orphan_dir_txt and "94101" in orphan_dir_txt
        assert "Lookup hint" not in orphan_dir_txt
        _done()

        # 61. A date-named historical --out-dir must use its date for both app
        # inheritance and query metadata, otherwise merge ignores the paid page.
        historical_dir = sandbox_root / "custom-history" / "2026-12-15"
        historical_cache = sandbox_root / "historical_cache.json"
        historical_apps: list[str | None] = []

        def fake_historical(path: str, app: str | None = None, **kwargs: Any) -> dict[str, Any]:
            historical_apps.append(app)
            if "/2/tweets/search/recent" in path:
                return {
                    "data": [
                        {"id": "95101", "author_id": "95201", "created_at": "2026-12-14T12:00:00Z", "text": "baseline"}
                    ],
                    "meta": {"result_count": 1},
                }
            return {
                "data": [
                    {"id": "95102", "author_id": "95202", "created_at": "2026-12-14T13:00:00Z", "text": "follow-up"}
                ]
            }

        historical_args = [
            "--out-dir", str(historical_dir),
            "--cache-file", str(historical_cache), "--no-seed-local",
        ]
        with mock.patch.object(core, "run_xurl", side_effect=fake_historical):
            core.main([
                "--profile", "crypto", "fetch", "--cutoff", "2026-12-15 08:00:00",
                "--prev-cutoff", "2026-12-14 08:00:00", "--app", "historical-app",
                "--resolve-authors", "none", *historical_args,
            ])
            core.main([
                "--profile", "crypto", "query", "--tag", "history_followup",
                "--tweet-ids", "95102", *historical_args,
            ])
        historical_meta_path = next((historical_dir / "pages" / "queries").glob("*_meta.json"))
        historical_meta = json.loads(historical_meta_path.read_text(encoding="utf-8"))
        assert historical_meta["report_date"] == "2026-12-15"
        assert historical_apps == ["historical-app", "historical-app"]
        core.main(["--profile", "crypto", "merge", *historical_args])
        historical_manifest = json.loads((historical_dir / "manifest.json").read_text(encoding="utf-8"))
        assert historical_manifest["merged_unique_tweets"] == 2
        assert not historical_manifest["ignored_queries"]
        _done()

        # 62. Structured HTTP responses on stdout outrank contradictory stderr
        # diagnostics. Invalid status fields cannot cause an integer conversion crash.
        with mock.patch.object(
            subprocess, "run",
            return_value=subprocess.CompletedProcess(
                args=["xurl"], returncode=1,
                stdout=json.dumps({"status": 429, "detail": "rate limited"}),
                stderr="Error: Auth Error: NoAuthMethod",
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent?query=test")
                raise AssertionError("Expected ordinary RuntimeError for HTTP 429")
            except core.FatalEnvXurlError as exc:
                raise AssertionError("Structured HTTP 429 must outrank stderr diagnostics") from exc
            except RuntimeError as exc:
                assert "Hint:" not in str(exc)
        with mock.patch.object(
            subprocess, "run",
            return_value=subprocess.CompletedProcess(
                args=["xurl"], returncode=1,
                stdout=json.dumps({"status": 401, "title": "Unauthorized"}),
                stderr="generic diagnostic",
            ),
        ):
            try:
                core.run_xurl("/2/tweets/search/recent?query=test")
                raise AssertionError("Expected FatalEnvXurlError for structured HTTP 401")
            except core.FatalEnvXurlError:
                pass
        assert not core._is_non_fatal_http_status("9" * 5000)
        assert core._payload_http_error_status({"status": "9" * 5000}) is None
        _done()

        # Silence unused import lint check
        _ = io.StringIO()
    finally:
        _clock_patch.stop()
        shutil.rmtree(sandbox_root, ignore_errors=True)

    print(f"SELF-TEST PASSED ({suite_count}/{suite_count} regression suites)")


def _regressions(core):
    import io

    with mock.patch.dict(os.environ, {"XURL_BIN": "/nonexistent-xurl-explicit"}):
        try:
            core.resolve_xurl_bin()
            raise AssertionError("explicit XURL_BIN cannot fall back")
        except core.FatalEnvXurlError:
            pass
    with mock.patch.dict(os.environ, {"XURL_BIN": sys.executable}), \
            mock.patch.object(core.time, "sleep") as sleep:
        def reply(status, **fields):
            return subprocess.CompletedProcess([], 0, json.dumps(dict(status=status, **fields)), "")

        with mock.patch.object(subprocess, "run", side_effect=[
            reply(429, retry_after=2), reply(200, data=[{"id": "1"}])
        ]) as call:
            assert core.run_xurl("/test")["data"][0]["id"] == "1"
            assert call.call_count == 2 and call.call_args.kwargs["timeout"] <= 30
            sleep.assert_called_once_with(2)
        for response in (reply(429, retry_after=900), reply(401), reply(504),
                         reply(503, data=[{"id": "1"}]), reply(500, errors=[{"status": 403}])):
            with mock.patch.object(subprocess, "run", return_value=response) as call:
                try:
                    assert core.run_xurl("/test")["data"]
                except RuntimeError as exc:
                    assert isinstance(exc, core.UncertainXurlOutcomeError) == ('"status": 504' in response.stdout)
                assert call.call_count == 1
        with tempfile.TemporaryDirectory() as d, mock.patch.object(subprocess, "run", side_effect=[
            reply(503), subprocess.TimeoutExpired(["secret-data"], 30)
        ]) as call:
            ledger = core.CostLedger(Path(d) / "cost_ledger.jsonl")
            res = core.paginate_recent_search(tag="test", query="test", start_time="2026-12-15T00:00:00Z",
                end_time="2026-12-16T00:00:00Z", max_results=10, max_pages=1, sort_order=None,
                pages_dir=Path(d) / "pages", ledger=ledger, budget_usd=1, app="demo")
            assert "secret-data" not in str(res) and call.call_count == 2
            assert ledger.summarize()["pending_reserved_usd"] == .05

    entries = [dict(kind="reservation", utc_day="01", res_id="a", reserved_usd=.50),
               dict(kind="reservation", utc_day="01", res_id="b", reserved_usd=.02),
               dict(kind="settlement", utc_day="02", res_id="a", post_ids=["1"])]
    assert core.CostLedger.summarize_entries(list(core._ledger_day(entries, "01")))["pending_reserved_usd"] == .02
    assert core.CostLedger.summarize_entries(list(core._ledger_day(entries, "02")))["effective_committed_usd"] == .005
    with contextlib.redirect_stderr(io.StringIO()) as warnings:
        core.warn_similar_handles("from:Demo from:DeMO_ from:Unknown", {"1": {"username": "demo_"}}, core.PROFILES["ai"])
        assert warnings.getvalue().count("WARNING") == 1 and "@demo_" in warnings.getvalue()

    now = dt.datetime(2026, 12, 16, 12, tzinfo=core.TZ_BJ)
    sample = {"id": "23", "author_id": "32", "created_at": "2026-12-15T12:00:00Z", "text": "sample"}
    page = {"data": [sample], "meta": {"result_count": 1}}
    truncated = dict(page, meta={"result_count": 1, "next_token": "n"})
    for profile in ["ai", "crypto"]:
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="xurl"), \
                mock.patch.object(core, "_call_xurl", return_value=page) as fetch, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            root = Path(d)
            opts = ["--out-dir", d, "--cache-file", str(root/"cache.json"), "--no-seed-local"]
            cmd = ["--profile", profile, "fetch", "--cutoff", "2026-12-16 08:00:00",
                   "--prev-cutoff", "2026-12-15 08:00:00", "--resolve-authors", "none"] + opts
            core.main(cmd)
            def unchanged():
                return {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
            def blocked(err):
                files = unchanged()
                fetch.reset_mock()
                try:
                    core.main(cmd + ["--budget-usd", "7"])
                    raise AssertionError("same cutoff was published twice")
                except SystemExit as exc:
                    assert err in str(exc), exc
                assert not fetch.called and files == unchanged()

            blocked("later cutoff")
            core.main(["--profile", profile, "query", "--date", "2026-12-16", "--tag", "topic",
                       "--tweet-ids", "23"] + opts)
            blocked("later cutoff")
            core.main(["--profile", profile, "merge", "--date", "2026-12-16"] + opts)
            blocked("later cutoff")
            manifest = root / "manifest.json"
            original = manifest.read_bytes()
            cmd[4] = "2026-12-16 09:00:00"
            for result, args in [({"meta": {"result_count": 0}}, []), (truncated, ["--list-max-pages", "1"]),
                                 (truncated, []), (page, ["--mode", "search-only"])]:
                fetch.return_value = result
                try:
                    core.main(cmd + args)
                    raise AssertionError("lost main list")
                except SystemExit as exc:
                    assert exc.code == 1, exc
                assert manifest.read_bytes() == original and (root / "manifest.partial.json").exists()
            if profile == "ai":
                fetch.reset_mock()
                fetch.side_effect = lambda url, **kw: truncated if "relevancy" in url else page
                core.main(cmd)
                assert manifest.read_bytes() != original and fetch.call_count >= 7
            snap = root / json.loads(manifest.read_text())["tweets_file"]
            snap.write_text("[]")
            blocked("integrity")
    # Mid-run shared UTC app cap must preserve already-fetched pages/manifest as partial instead of aborting.
    with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="xurl"), \
            mock.patch.object(core, "_call_xurl", return_value=truncated) as fetch, \
            mock.patch.dict(os.environ, {"XURL_APP_UTC_BUDGET_USD": "0.50"}), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        orig_roots = {k: v["work_root"] for k, v in core.PROFILES.items()}
        orig_cache = core.DEFAULT_SHARED_CACHE
        orig_data_root = core.DATA_ROOT
        try:
            core.DATA_ROOT = root
            for k in core.PROFILES:
                core.PROFILES[k]["work_root"] = root / k
            core.DEFAULT_SHARED_CACHE = root / "shared_cache.json"
            core.main([
                "--profile", "crypto", "fetch", "--mode", "list-only",
                "--cutoff", "2026-12-16 08:00:00", "--prev-cutoff", "2026-12-15 08:00:00",
                "--app", "same-app", "--resolve-authors", "none",
                "--cache-file", str(root / "cache.json"), "--no-seed-local",
            ])
        finally:
            for k, v in orig_roots.items():
                core.PROFILES[k]["work_root"] = v
            core.DEFAULT_SHARED_CACHE = orig_cache
            core.DATA_ROOT = orig_data_root
        m_cap = json.loads((root / "crypto" / "2026-12-16" / "manifest.json").read_text())
        assert m_cap["run_status"] == "partial" and m_cap["merged_unique_tweets"] == 1
        assert fetch.call_count == 1
        assert "budget_cap_reached(shared:" in m_cap["groups"][0]["stop_reason"]
    _concurrent_cap(core)
    print("SHARED REGRESSIONS PASSED (preflight, retry, timeout, UTC, handles, AI/Crypto publication, concurrent cap)")


def _concurrent_cap(core):
    # Real independent interpreters race for the same reservation. No HTTP, real cache or user paths.
    child = """
import os, sys, time
from pathlib import Path
import xurl_daily as x
root = Path(sys.argv[1])
x.PROJECT_ROOT = root
x.DATA_ROOT = root
x.use_fixture_profiles(data_root=root, wiki_root=root)
x.DEFAULT_SHARED_CACHE = root / "xurl-daily" / "author_cache.json"
for name, cfg in x.PROFILES.items():
    cfg["work_root"] = root / name
ledger = x.CostLedger(root / sys.argv[2] / "2026-12-21" / "cost_ledger.jsonl")
(root / (sys.argv[2] + ".ready")).touch()
for i in range(500):
    if len(list(root.glob("*.ready"))) == 2:
        break
    time.sleep(.01)
else:
    sys.exit("coordination timeout")
with x.dir_run_lock(ledger.path.parent):
    ledger.reserve(tag="test", endpoint="/2/users", query=None, reserved_usd=.05, app="same")
"""
    with tempfile.TemporaryDirectory() as d:
        core.xwire_config.register_billing_root("same", Path(d), project_root=Path(d))
        env = dict(os.environ, XURL_APP_UTC_BUDGET_USD="0.05", XURL_BIN=sys.executable, XURL_NO_FX="1", XWIRE_DATA_ROOT=d)
        workers = [subprocess.Popen([sys.executable, "-B", "-c", child, d, profile],
                    cwd=Path(core.__file__).parent, env=env, stderr=subprocess.PIPE, text=True)
                   for profile in ("ai", "crypto")]
        try:
            errs = [p.communicate(timeout=10)[1] for p in workers]
            assert sorted(p.returncode for p in workers) == [0, 1] and "cap reached" in "".join(errs), errs
            assert len(list(Path(d).glob("*/*/cost_ledger.jsonl"))) == 1
        finally:
            for p in workers:
                if p.poll() is None:
                    p.kill()
                    p.wait()


def _credit_regressions(core):
    import io
    import shutil
    from decimal import Decimal
    credits = core.xurl_credits

    def balance(total, prepaid=None):
        prepaid = total if prepaid is None else prepaid
        return {"at": credits._utc(), "total_balance": total,
                "prepaid_balance": prepaid, "free_balance": str(Decimal(total)-Decimal(prepaid))}

    rows = [dict(kind=k, res_id="1", app="example") for k in ("reservation", "settlement")]
    doc = dict(id="1", command="query", profile="ai", app="example", before=balance("2.00"),
               after=balance("1.99"), state="finished", row_count=2)
    def evaluate(cost, **changes):
        return credits._evaluate(dict(doc, **changes), rows, Decimal(cost), Decimal(cost))
    assert evaluate(".01")["status"] == "matched"
    assert evaluate(".005")["status"] == "cent_precision"
    assert evaluate(".015", after=balance("2.00"))["reason"] == "zero_change_with_resources"
    assert evaluate("0", after=balance("2.00"))["status"] == "matched"
    assert evaluate(".01", after=balance("2.20"))["reason"] == "balance_component_increased"
    assert evaluate(".01", before=balance("2.00", "1.10"), after=balance("1.99", "1.15"))["status"] == "review"
    assert evaluate("2", after=balance("0", "-1"))["reason"] == "balance_floor"
    assert evaluate(".01", before=balance("0", "-2"))["reason"] == "balance_floor"
    assert evaluate(".20")["status"] == "review"
    assert evaluate(".01", state="in_progress")["reason"] == "in_progress_or_interrupted"
    with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0,
                '{"data":{"total_balance":3.240,"prepaid_balance":-1.005,"free_balance":4.245}}', "")) as reader:
        assert credits.probe("x", "explicit")["total_balance"] == "3.240"
        assert reader.call_args.args[0] == ["x", "--app", "explicit", "--auth", "app", "/2/usage/credits"]
    with mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("secret", 8)), \
            contextlib.redirect_stderr(io.StringIO()) as err:
        assert credits._sample("x", None)["error"] == "unavailable"
        assert "secret" not in err.getvalue()

    with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d)/"cache.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(credits, "probe", return_value=balance("2.00")) as probe, \
            mock.patch.object(core, "_call_xurl") as call, \
            contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
        root = Path(d)
        now = dt.datetime(2026, 12, 21, 10, tzinfo=core.TZ_BJ)
        base = ["--app", "example", "--out-dir", d, "--cache-file", str(root/"users.json")]
        fetch = ["fetch", "--cutoff", "2026-12-21 08:00:00", "--prev-cutoff", "2026-12-20 08:00:00",
                 "--no-seed-local", "--resolve-authors", "all"] + base
        def tweet(i):
            return {"author_id": "123", "id": str(i), "text": "test", "created_at": "2026-12-20T12:00:00Z"}
        with mock.patch.object(core, "_now_bj", return_value=now):
            core.main(fetch + ["--dry-run"])
            assert not probe.called and not (root/"credit_runs").exists()
            call.side_effect = [{"data":[tweet(10)], "meta":{"result_count":1,"next_token":"p2"}},
                                {"data":[tweet(11)], "meta":{"result_count":1}},
                                {"data":[{"id":"123","username":"alice","name":"A"}]}]
            probe.side_effect = [balance("2.00"), balance("1.98")]
            core.main(fetch)
            assert call.call_count == 3 and probe.call_count == 2
            assert all(c.args[1] == "example" for c in probe.call_args_list)
            ledger_path = root/"cost_ledger.jsonl"
            def report():
                return credits.report(core.CostLedger(ledger_path))
            assert report()["reconciled_usd"] == .02
            assert (root/"credit_runs").stat().st_mode & 0o777 == 0o700
            receipt = next((root/"credit_runs").glob("*.json"))
            assert receipt.stat().st_mode & 0o777 == 0o600
            probe.reset_mock()
            call.reset_mock()
            opts = ["--date", "2026-12-21"] + base[2:]
            core.main(["lookup-users", "--user-ids", "123"] + opts)
            core.main(["merge", "--no-seed-local"] + opts)
            core.main(["cost", "--date", "2026-12-21", "--out-dir", d])
            try:
                core.main(fetch)
                raise AssertionError("same window accepted")
            except SystemExit as exc:
                assert "later cutoff" in str(exc)
            assert not probe.called and not call.called
            probe.side_effect = [balance("1.98"), balance("1.97")]
            call.side_effect = [{"data":[{"id":"124","username":"bob","name":"B"}]}]
            core.main(["lookup-users","--user-ids","124"] + opts)
            assert probe.call_count == 2 and all(c.args[1]=="example" for c in probe.call_args_list)
            assert report()["reconciled_usd"] == report()["observed_net_decrease_usd"] == .03
            assert report()["runs"][1]["command"] == "lookup-users"
            probe.side_effect = [
                credits.CreditsReachableUnavailableError("credits unavailable"),
                credits.CreditsReachableUnavailableError("credits unavailable"),
            ]
            call.side_effect = [{"data":[tweet(12)], "meta":{"result_count":1}}]
            core.main(["query","--tag","new","--tweet-ids","12","--no-seed-local"] + opts)
            assert report()["reconciled_usd"] is None and report()["matched_subtotal_usd"] == .03
            assert report()["runs"][-1]["reason"] == "balance_unavailable"
            probe.side_effect = [balance("1.97"), balance("1.97")]
            call.side_effect = [core.UncertainXurlOutcomeError("unknown")]
            try:
                core.main(["query","--tag","bad","--tweet-ids","13","--no-seed-local"] + opts)
                raise AssertionError("business error must surface")
            except SystemExit:
                pass
            assert report()["runs"][-1]["reason"] == "unsettled"
            probe.side_effect = [balance("1.97"), balance("1.96")]
            call.side_effect = [{"data":[tweet(13),tweet(14)], "meta":{"result_count":2}}]
            core.main(["query","--tag","retry","--tweet-ids","13,14","--no-seed-local"] + opts)
            assert report()["runs"][-1]["status"] == "matched" and not report()["complete"]
            receipt.write_text("bad json")
            assert report()["matched_subtotal_usd"] == .02
            receipt.unlink()
            assert any(r.get("reason") == "missing_or_invalid_evidence" for r in report()["runs"])
            probe.reset_mock()
            with (root/".credits.lock").open("a") as lock, mock.patch.dict(os.environ, {"XURL_CREDIT_LOCK_TIMEOUT":"0"}):
                fcntl.flock(lock, fcntl.LOCK_EX)
                before = ledger_path.read_bytes()
                try:
                    core.main(["lookup-users", "--user-ids", "125"] + opts)
                    raise AssertionError("lock bypassed")
                except SystemExit as exc:
                    assert "Timed out" in str(exc)
                assert before == ledger_path.read_bytes() and not probe.called
            with mock.patch.object(core, "_check_app_budget", side_effect=core.SharedBudgetCapError("shared")):
                try:
                    core.main(["lookup-users", "--user-ids", "126"] + opts)
                except SystemExit:
                    pass
                assert not probe.called and before == ledger_path.read_bytes()

    # A stale search must be stopped before reservation even if it ages out during the probe.
    with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d)/"cache.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(credits, "probe", return_value=balance("2.00")) as probe, \
            contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        def reserve(ledger):
            return ledger.reserve(tag="test", endpoint="/2/tweets/search/recent", query="test",
                                  reserved_usd=.50, app="example", search_start=now-dt.timedelta(days=7))
        with core._credit_window(root, core.PROFILES["ai"], "query") as window:
            lg = core.CostLedger(root/"cost_ledger.jsonl", window)
            with mock.patch.object(core, "_now_bj", side_effect=[now, now+dt.timedelta(seconds=2)]):
                try:
                    reserve(lg)
                    raise AssertionError("expired request sent")
                except core.ExpiredSearchWindow:
                    pass
        assert probe.call_count == 2 and not lg.path.exists()
        assert credits.report(lg)["runs"][0]["reason"] == "no_request"
        # Check an interrupted window, unpaired historical rows and a UTC-boundary settlement.
        with core._credit_window(root, core.PROFILES["ai"], "query") as window:
            lg = core.CostLedger(root/"cost_ledger.jsonl", window)
            with mock.patch.object(core, "_now_bj", return_value=now):
                rid = reserve(lg)
            assert any(r.get("reason") == "in_progress_or_interrupted" for r in credits.report(lg)["runs"])
            lg.entries[-1]["utc_day"] = "2001-01-01"
            lg.record(tag="test", endpoint="/2/tweets/search/recent", query="test",
                      post_ids=[], user_ids=[], app="example", res_id=rid)
        assert credits.report(lg)["reconciled_usd"] == 0
        lg.entries.insert(0, {"utc_day":"2000-01-01", "post_ids":["2"]})
        assert credits.report(lg)["reconciled_usd"] is None and credits.report(lg)["legacy_rows"] == 1
        with mock.patch.object(core, "atomic_write_text", side_effect=PermissionError()):
            try:
                with core._credit_window(root, core.PROFILES["ai"], "query") as window:
                    lg = core.CostLedger(root/"unwritten.jsonl", window)
                    with mock.patch.object(core, "_now_bj", return_value=now):
                        reserve(lg)
                    raise SystemExit(17)
            except SystemExit as exc:
                assert exc.code == 17
        assert not credits.report(lg)["complete"]

    # Stage the real CLI and wrapper under a private Wiki root, including a local fake xurl.
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        scripts = root/"tmp"/"py-scripts"
        scripts.mkdir(parents=True)
        for name in ("xurl_daily.py", "xurl_crypto_daily.py", "xurl_credits.py", "xurl_fx.py", "xurl_fx_runs.py", "xwire_config.py", "xwire_bundle.py", "xwire_coverage.py"):
            shutil.copyfile(Path(core.__file__).with_name(name), scripts/name)
        prof_dir = scripts.parent / "profiles"
        prof_dir.mkdir(parents=True, exist_ok=True)
        import copy as _copy
        import yaml as _yaml
        example_doc = _yaml.safe_load((Path(core.__file__).resolve().parents[1] / "profiles" / "example.yaml").read_text(encoding="utf-8"))
        for pname, lid, tagp in (("ai", "1000000000000000002", "ai_list"), ("crypto", "1000000000000000001", "bot")):
            doc_copy = _copy.deepcopy(example_doc)
            doc_copy["profile"] = pname
            doc_copy["source_identity"]["list_id"] = lid
            doc_copy["source_identity"]["list_tag_prefix"] = tagp
            (prof_dir / f"{pname}.yaml").write_text(_yaml.safe_dump(doc_copy, sort_keys=False, allow_unicode=True), encoding="utf-8")
        stub = root/"xurl"
        stub.write_text("""#!/usr/bin/env python3
from pathlib import Path
import json, sys, time, os
root = Path(__file__).parent
app = sys.argv[sys.argv.index('--app')+1]
check = sys.argv[-1] == '/2/usage/credits'
with (root/'trace').open('a') as f: print(app, 'probe' if check else 'paid', file=f)
file = root/'balance'
n = int(file.read_text())
if check:
    assert sys.argv[sys.argv.index('--auth')+1]=='app'
    print(json.dumps({'data':{'total_balance': n/100, 'prepaid_balance':n/100,'free_balance':0}}))
else:
    time.sleep(.25)
    ids = ['10','11'] if app=='ai' else ['20','21','22','23']
    file.write_text(str(n-len(ids)//2))
    print(json.dumps({'data':[dict(id=i,author_id='1',text='post',created_at='2026-12-20T12:00:00Z') for i in ids]}))
""")
        stub.chmod(0o700)
        (root/"balance").write_text("1000")
        env = dict(
            os.environ,
            XURL_BIN=str(stub),
            XURL_APP_UTC_BUDGET_USD="",
            XURL_CREDIT_LOCK_TIMEOUT="10",
            XURL_NO_FX="1",
            HTTPS_PROXY="",
            https_proxy="",
            HTTP_PROXY="",
            http_proxy="",
            ALL_PROXY="",
            all_proxy="",
            NO_PROXY="",
            no_proxy="",
            XURL_LOW_BALANCE_USD="0",
        )
        def worker(profile):
            script = "xurl_daily.py" if profile == "ai" else "xurl_crypto_daily.py"
            ids = "10,11" if profile == "ai" else "20,21,22,23"
            return subprocess.Popen([sys.executable, "-B", str(scripts/script), "--profile", profile,
                "query", "--tag", "bytest", "--tweet-ids", ids, "--app", profile, "--auth", "oauth2",
                "--out-dir", str(root/profile), "--cache-file", str(root/(profile+".json")), "--no-seed-local"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, text=True)
        workers = [worker(profile) for profile in ["ai","crypto"]]
        try:
            for proc in workers:
                out, errors = proc.communicate(timeout=25)
                assert proc.returncode == 0, (out[-250:],errors[-250:])
        finally:
            for proc in workers:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        trace = (root/"trace").read_text().splitlines()
        assert trace in [[f"{app} {action}" for app in order for action in ["probe","paid","probe"]]
                         for order in [("ai","crypto"),("crypto","ai")]], trace
        assert (root/"balance").read_text()=="997"
        for profile, amount in [("ai",.01), ("crypto",.02)]:
            ledger = core.CostLedger(root/profile/"cost_ledger.jsonl")
            assert credits.report(ledger)["reconciled_usd"] == amount
            assert ledger.summarize()["total_calls"] == 1
    print("CREDIT REGRESSIONS PASSED (observations, failure paths, offline compatibility, concurrent CLI + wrapper)")


def _fx_regressions(core):
    """Exercise real CLI entry points with isolated network, credit and storage boundaries."""
    import copy
    import io
    from email.utils import format_datetime
    import xurl_fx as fx

    now = dt.datetime(2026, 12, 16, 12, tzinfo=core.TZ_BJ)
    utc = dt.timezone.utc
    at = dt.datetime(2026, 12, 15, 12, tzinfo=utc)
    author = dict(id="123", screen_name="Alice", name="Alice", protected=False,
                  type="profile", url="https://x.com/Alice")
    public_profile = dict(code=200, message="OK", user=author)

    def status(tid, *, created=at, user=author, parent=None, note=False):
        reply = None if parent is None else {
            "status": parent, "screen_name": "Alice",
            "url": f"https://x.com/Alice/status/{parent}", "profile_url": "https://x.com/Alice",
        }
        text = "A &amp; B https://t.co/test"
        raw = dict(text=text, display_text_range=[0, len(text)], facets=[
            dict(type="url", indices=[10, len(text)], original="https://t.co/test",
                 replacement=f"https://x.com/Alice/status/{tid}/photo/1", display="x.com/Alice")])
        return dict(type="status", id=tid, url=f"https://x.com/Alice/status/{tid}",
                    text="short display", raw_text=raw, author=copy.deepcopy(user),
                    created_at=format_datetime(created), created_timestamp=int(created.timestamp()),
                    replies=1, likes=50, reposts=4, bookmarks=2, quotes=0, views=100,
                    is_note_tweet=note, lang="en", replying_to=reply, provider="twitter",
                    reposted_by=None, media={})

    def doc(tid, **kwargs):
        s = status(tid, **kwargs)
        return dict(code=200, status=s, author=s["author"], thread=None)

    def official(tid, text="official", aid="123"):
        return dict(id=tid, author_id=aid, text=text, created_at="2026-12-15T12:00:00Z",
                    public_metrics={"like_count": 1})

    def rejected(fn, *args):
        try:
            fn(*args)
        except ValueError:
            return
        raise AssertionError("Malformed Fx response accepted")

    # Both transport and parser identity checks are required, even for plausible responses.
    assert fx.profile(public_profile, "123")["username"] == "Alice"
    rejected(fx.profile, public_profile, "124")
    rejected(fx.profile, dict(code=404, user=author), "123")
    rejected(fx.profile, dict(public_profile, user=dict(author, protected=True)), "123")
    normal = doc("101", note=True)
    parsed = fx.post(normal, "101")
    assert parsed["text"] == normal["status"]["raw_text"]["text"]
    assert parsed["note_tweet"]["text"] == parsed["text"]
    assert parsed["created_at"] == "2026-12-15T12:00:00Z"
    assert parsed["provider"] == "fxtwitter"
    assert parsed["public_metrics"]["like_count"] == 50
    assert parsed["fx_author"]["source"] == "fxtwitter"
    assert not parsed.get("conversation_id")
    for change in ({"id": "102"}, {"created_timestamp": 0},
                   {"author": dict(author, protected=True)}, {"author": dict(author, screen_name="bad handle")},
                   {"raw_text": {"text": ""}}):
        corrupted = copy.deepcopy(normal)
        corrupted["status"].update(change)
        rejected(fx.post, corrupted, "101")
    rejected(fx.post, dict(normal, code=429), "101")

    # A Fx URL must not upgrade the author source to entity_url; official content/metrics win.
    cache = {}
    core.harvest_authors_from_tweets([parsed], cache)
    assert cache.get("123", {}).get("source") != "entity_url"
    for rows in ([parsed, official("101")], [official("101"), parsed]):
        merged = core.merge_and_dedup_tweets(
            [{"tag": str(i), "tweets": [t]} for i, t in enumerate(rows)], {})[0]
        assert merged["text"] == "official" and merged["public_metrics"] == {"like_count": 1}
        assert set(merged["sources"]) == {"0", "1"}

    thread_doc = doc("201")
    thread_doc["thread"] = [thread_doc["status"], status("202", parent="201"),
                            status("203", parent="202", created=dt.datetime(2026, 12, 16, tzinfo=utc))]
    assert [t["id"] for t in fx.thread(thread_doc, "201", "Alice")] == ["201", "202", "203"]
    for bad in ([thread_doc["thread"][0], status("202", parent="999")],
                [thread_doc["thread"][0], status("202", parent="201", user=dict(author, id="124"))],
                [thread_doc["thread"][1], thread_doc["thread"][0]],
                [thread_doc["thread"][0], thread_doc["thread"][0]]):
        rejected(fx.thread, dict(thread_doc, thread=bad), "201", "Alice")

    article_doc = doc("301")
    article_doc["status"]["raw_text"]["facets"][0]["replacement"] = "https://x.com/i/article/701"
    article_doc["status"]["article"] = dict(
        id="701", title="Article title", content=dict(
            blocks=[dict(key="a", type="unstyled", text="Article full body", data={},
                         inlineStyleRanges=[], entityRanges=[])], entityMap={}))
    article_tweet = fx.post(article_doc, "301")
    with tempfile.TemporaryDirectory() as target:
        out = Path(target)
        wrong = copy.deepcopy(article_doc)
        wrong["status"]["article"]["id"] = "702"
        rejected(fx.save_article, out, article_tweet, wrong)
        wrong = copy.deepcopy(article_doc)
        wrong["status"]["article"]["content"]["blocks"] = []
        rejected(fx.save_article, out, article_tweet, wrong)
        wrong = copy.deepcopy(article_doc)
        wrong["status"]["author"]["id"] = "124"
        rejected(fx.save_article, out, article_tweet, wrong)
        assert fx.read_article(out, article_tweet) is None
        assert fx.article_id({"urls": ["https://x.com.evil.test/i/article/701"]}) is None

    available = {("status", "101"): normal, ("status", "301"): article_doc,
                 ("profile", "123"): public_profile, ("thread", "201"): thread_doc}

    def fake_fx(kind, ids, seconds=20, env=None, noproxy=None):
        ids = list(ids)
        found = {i: copy.deepcopy(available[kind, i]) for i in ids if (kind, i) in available}
        return found, {i: "not_found" for i in ids if i not in found}

    for profile in ("ai", "crypto"):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"XURL_NO_FX": "0", "XURL_APP_UTC_BUDGET_USD": ""}), \
                mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d)/"shared.json"), \
                mock.patch.dict(core.PROFILES, {k: dict(v, work_root=Path(d)/k) for k, v in core.PROFILES.items()}), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(fx, "fetch_many", side_effect=fake_fx) as free, \
                mock.patch.object(core, "_call_xurl") as paid, \
                mock.patch.object(core.xurl_credits, "probe", side_effect=AssertionError("unexpected balance read")) as probe, \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as rendered:
            root = Path(d)
            cache_file = root / "cache.json"

            def invoke(command, *options, out=root):
                args = ["--profile", profile, command, "--out-dir", str(out)]
                if command not in ("fetch", "fetch-articles"):
                    args += ["--date", "2026-12-16"]
                if command in ("fetch", "query", "merge", "lookup-users", "summary"):
                    args += ["--cache-file", str(cache_file)]
                if command in ("fetch", "query", "merge", "summary"):
                    args += ["--no-seed-local"]
                if command in ("fetch", "query", "lookup-users"):
                    args += ["--app", "offline-test"]
                core.main(args + list(options))

            def meta(tag, out=root):
                candidates = list((out/"pages"/"queries").glob(f"*_{tag}_meta.json"))
                assert len(candidates) == 1, candidates
                value = json.loads(candidates[0].read_text())
                for name, digest in value["page_sha256s"].items():
                    assert hashlib.sha256((out/"pages"/name).read_bytes()).hexdigest() == digest
                return value

            # All-free lookup: duplicate IDs, no fee ledger/probe, article body stored separately.
            paid.side_effect = AssertionError("unexpected paid request")
            invoke("query", "--tag", "free", "--tweet-ids", "101,101,301", "--budget-usd", "0")
            m = meta("free")
            assert m["requested_ids"] == ["101", "301"] and m["missing_ids"] == []
            assert m["raw_count"] == 2 and m["status"] == "complete"
            assert not paid.called and not probe.called
            assert not core.CostLedger(root/"cost_ledger.jsonl").entries
            assert core.load_author_cache(cache_file)["123"]["source"] == "fxtwitter"
            saved = fx.read_article(root, article_tweet)
            assert saved and saved["title"] == "Article title" and "Article full body" in saved["text"]
            assert len([c for c in free.call_args_list if c.args[0] == "status"]) == 1

            # Free subset survives budget refusal; only unresolved IDs remain missing.
            try:
                invoke("query", "--tag", "blocked", "--tweet-ids", "101,999",
                       "--budget-usd", "0")
            except SystemExit as exc:
                assert exc.code != 0
            else:
                raise AssertionError("unfunded fallback did not surface")
            m = meta("blocked")
            assert m["requested_ids"] == ["101", "999"] and m["missing_ids"] == ["999"]
            assert m["status"] == "partial" and m["raw_count"] == 1
            assert not paid.called and not probe.called

            # A dry-run must not contact either provider.
            free.reset_mock()
            invoke("fetch", "--cutoff", "2026-12-16 08:00:00", "--prev-cutoff",
                   "2026-12-15 08:00:00", "--mode", "list-only", "--resolve-authors", "all",
                   "--dry-run", out=root/"dry")
            assert not free.called and not paid.called and not probe.called

            # Paid paths use only the original credit/ledger code (mock the balance window).
            with mock.patch.object(core, "_credit_window", side_effect=lambda *a, **kw: contextlib.nullcontext()):
                def fake_paid(path, **kwargs):
                    if "/2/users?" in path:
                        return {"data": [{"id": "123", "username": "OfficialAlice", "name": "Official"}]}
                    if "/2/tweets?" in path:
                        ids = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["ids"][0].split(",")
                        return {"data": [official(i) for i in ids]}
                    return {"data": [official("500", aid="124")], "meta": {"result_count": 1}}

                paid.side_effect = fake_paid
                invoke("query", "--tag", "mixed", "--tweet-ids", "101,999",
                       "--budget-usd", "0.005")
                assert paid.call_count == 1 and "999" in paid.call_args.args[0] and "101" not in paid.call_args.args[0]
                m = meta("mixed")
                assert m["status"] == "complete" and m["raw_count"] == 2 and m["pages"] == 2

                # The paid fallback can fail after an Fx hit; the free page remains mergeable.
                paid.reset_mock()
                paid.side_effect = RuntimeError("offline fallback unavailable")
                try:
                    invoke("query", "--tag", "fallbackfailed", "--tweet-ids", "101,998")
                except SystemExit as exc:
                    assert exc.code != 0
                else:
                    raise AssertionError("failed paid fallback did not surface")
                m = meta("fallbackfailed")
                assert paid.call_count == 1 and m["status"] == "partial" and m["missing_ids"] == ["998"]

                # An uncached user fetch resolves via Fx; --no-fx rechecks the same low-trust cache.
                cache_file.unlink()
                free.reset_mock()
                paid.reset_mock()
                fetch_args = ["--cutoff", "2026-12-16 08:00:00", "--prev-cutoff",
                              "2026-12-15 08:00:00", "--mode", "list-only", "--resolve-authors", "all"]
                paid.side_effect = None
                paid.return_value = {"data": [official("500")], "meta": {"result_count": 1}}
                invoke("fetch", *fetch_args, out=root/"author")
                assert paid.call_count == 1 and free.call_count == 1 and free.call_args.args[0] == "profile"
                assert core.load_author_cache(cache_file)["123"]["source"] == "fxtwitter"
                # Manual verification upgrades cached Fx author; disabled query bypasses Fx.
                paid.side_effect = fake_paid
                free.reset_mock()
                paid.reset_mock()
                invoke("lookup-users", "--user-ids", "123")
                assert paid.call_count == 1 and not free.called
                assert core.load_author_cache(cache_file)["123"]["source"] == "users_api"
                paid.reset_mock()
                invoke("query", "--tag", "nofx", "--tweet-ids", "101", "--no-fx")
                assert paid.call_count == 1 and not free.called
                paid.reset_mock()
                invoke("query", "--tag", "private", "--tweet-ids", "101", "--auth", "oauth2")
                assert paid.call_count == 1 and not free.called

                cache_file.unlink()
                core.merge_and_save_author_cache(cache_file, {"123": {"username": "Alice", "source": "fxtwitter"}})
                paid.reset_mock()
                def fetch_disabled(path, **kwargs):
                    return fake_paid(path, **kwargs) if "/2/users?" in path else {
                        "data": [official("500")], "meta": {"result_count": 1}}
                paid.side_effect = fetch_disabled
                invoke("fetch", *fetch_args, "--no-fx", out=root/"author-disabled")
                assert paid.call_count == 2 and not free.called
                assert core.load_author_cache(cache_file)["123"]["source"] == "users_api"

                # Known author, note_tweet and article in an official fetch baseline.
                baseline = root/"baseline"
                base = [official("101"), official("301", aid="123")]
                base[0]["note_tweet"] = {"text": "Official note full text"}
                base[1]["entities"] = {"urls": [{"expanded_url": "https://x.com/i/article/701"}]}
                paid.side_effect = None
                paid.return_value = {"data": base, "meta": {"result_count": len(base)}}
                invoke("fetch", "--cutoff", "2026-12-16 08:00:00", "--prev-cutoff",
                       "2026-12-15 08:00:00", "--mode", "list-only", "--resolve-authors", "none",
                       "--no-fx", out=baseline)
                free.reset_mock()
                paid.reset_mock()
                paid.side_effect = AssertionError("unexpected paid request")
                invoke("query", "--tag", "cached", "--tweet-ids", "101", out=baseline)
                assert not free.called and not paid.called
                m = meta("cached", baseline)
                assert m["raw_count"] == 1
                invoke("query", "--tag", "thread", "--query", "conversation_id:201 from:Alice -is:retweet",
                       "--start-time", "2026-12-15T00:00:00Z", "--end-time", "2026-12-16T00:00:00Z", out=baseline)
                m = meta("thread", baseline)
                assert m["status"] == "partial" and m["raw_count"] == 2
                assert not paid.called

                # A chain over the official clamped page capacity must use the search path.
                long_chain = [thread_doc["thread"][0]]
                for i in range(210, 220):
                    long_chain.append(status(str(i), parent=long_chain[-1]["id"]))
                available["thread", "201"] = dict(thread_doc, thread=long_chain)
                paid.side_effect = fake_paid
                paid.reset_mock()
                invoke("query", "--tag", "overcapacity", "--query", "from:Alice conversation_id:201",
                       "--start-time", "2026-12-15T00:00:00Z", "--end-time", "2026-12-16T00:00:00Z",
                       "--max-results", "1", out=baseline)
                assert paid.call_count == 1 and meta("overcapacity", baseline)["status"] == "complete"
                available["thread", "201"] = thread_doc

                # Ordinary search, malformed thread chains and incompatible capacities retain official search.
                for tag, query, options in (
                    ("keyword", "from:Alice conversation_id:201 extra", []),
                    ("unlimited", "from:Alice conversation_id:201", ["--max-pages", "0"]),
                    ("wrongroot", "from:Alice conversation_id:999", []),
                    ("sort", "from:Alice conversation_id:201", ["--sort-order", "recency"]),
                ):
                    paid.reset_mock()
                    free.reset_mock()
                    invoke("query", "--tag", tag, "--query", query,
                           "--start-time", "2026-12-15T00:00:00Z", "--end-time", "2026-12-16T00:00:00Z",
                           *options, out=baseline)
                    assert paid.called == (tag != "unlimited"), tag
                    if tag != "wrongroot":
                        assert not free.called

                # Article backfill validates the published report; subsequent reads and merges stay offline.
                paid.reset_mock()
                paid.side_effect = AssertionError("unexpected paid request")
                invoke("fetch-articles", out=baseline)
                file = baseline/"articles"/"301.json"
                assert file.is_file()
                saved = file.read_bytes()
                free.reset_mock()
                invoke("fetch-articles", out=baseline)
                assert file.read_bytes() == saved and not free.called
                invoke("merge", out=baseline)
                assert json.loads((baseline/"manifest.json").read_text())["run_status"] == "partial"
                rendered.seek(0)
                rendered.truncate()
                invoke("summary", "--article", "301", out=baseline)
                assert "Article full body" in rendered.getvalue()
                rendered.seek(0)
                rendered.truncate()
                invoke("cost", out=baseline)
                assert "fxtwitter" in json.loads(rendered.getvalue())
                assert not paid.called and not free.called and not probe.called

    import xurl_fx_runs as runs
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        one, two = root/"2026-12-15", root/"2026-12-16"
        one.mkdir()
        two.mkdir()
        assert runs.report(one, [root])["estimated_avoided_read_upper_bound_usd"] is None
        for out in (one, two):
            with runs.Run(out, "query", "demo", True) as run:
                run._event("status", hits=["101", "102"])
                run._event("profile", hits=["123"])
                run._event("article", hits=["301"])
        day = dt.datetime.now(utc).date().isoformat()
        ledger = two/"cost_ledger.jsonl"
        ledger.write_text(json.dumps(dict(app="demo", utc_day=day, post_ids=["101"], user_ids=[])) + "\n")
        result = runs.report(one, [root], utc_day=day)
        assert result["already_paid"] == 1 and result["estimated_avoided_read_upper_bound_usd"] == .015
        assert result["counts"]["status"]["hits"] == 4 and result["counts"]["article"]["hits"] == 2
        assert runs.report(one, [root])["estimated_avoided_read_upper_bound_usd"] == .015
        with runs.Run(one, "query", None, True) as run:
            run._event("status", hits=["999"])
        result = runs.report(one, [root], utc_day=day)
        assert result["unattributed_hits"] == 1 and result["estimated_avoided_read_upper_bound_usd"] is None
        next((two/"fx_runs").glob("*.json")).write_text("bad json")
        result = runs.report(two, [root], utc_day=day)
        assert result["damaged_files"] == 1 and result["estimated_avoided_read_upper_bound_usd"] is None

    print("FX REGRESSIONS PASSED (identity, priority, fallback, thread, articles, offline, both profiles)")


def _proxy_preflight_and_balance_regressions(core):
    """Offline & loopback regressions for proxy alignment, preflight blocking, abort protection, and low-balance alerts."""
    import io
    import shutil
    import socket
    import threading
    import urllib.request as _ur
    from decimal import Decimal
    credits = core.xurl_credits

    # 1. Proxy URL strict validation, case conflicts, ALL_PROXY rejection, Go NO_PROXY semantics, socks5h rewrite
    for bad_url in (
        "",
        "http://%zz:1082",
        "http://[fe80::1%zz]:1082",
        "http://user\\name:pass@127.0.0.1:1082",
        "http://demo:part1@part2@127.0.0.1:1082",
        "http://127.0.0.1:badport",
        "http://127.0.0.1:",
        "http://127.0.0.1:70000",
        "http://127.0.0.1:1082/path",
        "http://127.0.0.1:1082?q=1",
        "ftp://127.0.0.1:1082",
        "http://127.0.0.1:1082\n",
    ):
        try:
            core._parse_proxy_url(bad_url)
            raise AssertionError(f"Expected ProxyConfigError for {bad_url!r}")
        except core.ProxyConfigError as exc:
            assert "part1" not in str(exc) and "part2" not in str(exc)

    assert core._parse_proxy_url("http://user:pass@127.0.0.1:1082") == "http://127.0.0.1:1082"
    assert core._parse_proxy_url("socks5://[::1]:1080") == "socks5://[::1]:1080"

    # Case conflict rejected
    try:
        core.resolve_proxy_plan({"HTTPS_PROXY": "http://127.0.0.1:1082", "https_proxy": "http://127.0.0.1:1083"})
        raise AssertionError("Expected ProxyConfigError on case conflict")
    except core.ProxyConfigError as exc:
        assert "proxy_env_case_conflict" in str(exc)

    # ALL_PROXY without HTTPS_PROXY rejected when not bypassed
    try:
        core.resolve_proxy_plan({"ALL_PROXY": "socks5://127.0.0.1:1080"})
        raise AssertionError("Expected ProxyConfigError on ALL_PROXY without HTTPS_PROXY")
    except core.ProxyConfigError as exc:
        assert "all_proxy_unsupported_by_xurl" in str(exc)

    # Go 1.24.13 NO_PROXY semantics
    assert core._matches_no_proxy("api.example.invalid", 443, "*.example.invalid") is True
    assert core._matches_no_proxy("api.example.invalid", 443, ".example.invalid") is True
    assert core._matches_no_proxy("api.example.invalid", 443, ".api.example.invalid") is False
    assert core._matches_no_proxy("api.example.invalid", 443, "api.example.invalid:443") is True
    assert core._matches_no_proxy("api.example.invalid", 443, "api.example.invalid:8443") is False
    assert not core._matches_no_proxy("api.example.invalid", 443, "api.example.invalid.")
    assert not core._matches_no_proxy("api.example.invalid", 443, "api.example.invalid:0443")
    assert core._matches_no_proxy("api.example.invalid", 443, "api.example.invalid:")
    assert core._matches_no_proxy("127.0.0.1", 443, "127.0.0.0/8") is True
    assert core._matches_no_proxy("api.x.com", 443, "*") is True

    # socks5:// -> socks5h:// rewrite for curl only + --noproxy alignment
    plan_socks = core.resolve_proxy_plan({"HTTPS_PROXY": "socks5://127.0.0.1:1080"}, target_host="api.x.com", target_port=443)
    assert plan_socks.xurl_env["HTTPS_PROXY"] == "socks5://127.0.0.1:1080"
    assert plan_socks.xurl_env["https_proxy"] == "socks5://127.0.0.1:1080"
    assert plan_socks.curl_env["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"
    assert plan_socks.curl_env["https_proxy"] == "socks5h://127.0.0.1:1080"
    assert plan_socks.curl_noproxy == ""

    plan_bypass = core.resolve_proxy_plan(
        {"HTTPS_PROXY": "http://127.0.0.1:1082", "NO_PROXY": "api.x.com:443"},
        target_host="api.x.com", target_port=443,
    )
    assert plan_bypass.use_proxy is False and plan_bypass.source == "no_proxy"
    assert plan_bypass.curl_noproxy == "*" and "HTTPS_PROXY" not in plan_bypass.curl_env

    # macOS sysconf inheritance (only when no explicit env)
    with mock.patch.object(core.sys, "platform", "darwin"), \
            mock.patch.object(_ur, "getproxies_macosx_sysconf", return_value={"https": "http://127.0.0.1:1082", "http": "http://127.0.0.1:1082"}), \
            mock.patch.object(_ur, "proxy_bypass_macosx_sysconf", return_value=False):
        plan_mac = core.resolve_proxy_plan({}, target_host="api.x.com", target_port=443)
        assert plan_mac.source == "macos_sysconf" and plan_mac.use_proxy is True
        assert plan_mac.xurl_env["HTTPS_PROXY"] == "http://127.0.0.1:1082"
        assert plan_mac.xurl_env["https_proxy"] == "http://127.0.0.1:1082"
        assert plan_mac.curl_noproxy == ""

    # Redaction for multi-@ proxy userinfo and Proxy-Authorization
    raw_secret = "proxy http://demo:part1@part2@127.0.0.1:1082 Proxy-Authorization: Basic c2VjcmV0"
    clean_d = core.sanitize_error_text(raw_secret)
    clean_c = credits._redact(raw_secret)
    for cleaned in (clean_d, clean_c):
        assert "part1" not in cleaned and "part2" not in cleaned and "c2VjcmV0" not in cleaned
        assert "http://[REDACTED]@127.0.0.1:1082" in cleaned

    # 2. Real loopback HTTP proxy tests for curl routing and xurl CONNECT 503 + TokenNotFound
    def _start_loopback_proxy(status_line: bytes):
        hits: list[bytes] = []
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        srv.settimeout(0.5)
        port = srv.getsockname()[1]
        stop = threading.Event()

        def _serve():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                with conn:
                    conn.settimeout(1.0)
                    try:
                        data = conn.recv(4096)
                    except OSError:
                        data = b""
                    hits.append(data)
                    try:
                        conn.sendall(status_line)
                    except OSError:
                        pass

        t = threading.Thread(target=_serve, daemon=True)
        t.start()
        return srv, port, hits, stop, t

    def _loopback_allowed() -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as ls:
                ls.bind(("127.0.0.1", 0))
                ls.listen(1)
                port = ls.getsockname()[1]
                with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                    return True
        except OSError:
            return False

    loopback_ok = _loopback_allowed()
    if shutil.which("curl") and loopback_ok:
        srv, pport, hits, stop, t = _start_loopback_proxy(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
        try:
            # Target bypassed via Go rule (api.example.invalid:443) -> curl must NOT hit proxy
            p_dir = core.resolve_proxy_plan(
                {"HTTPS_PROXY": f"http://127.0.0.1:{pport}", "NO_PROXY": "api.example.invalid:443"},
                target_host="api.example.invalid", target_port=443,
            )
            subprocess.run(
                ["curl", "-q", "--silent", "--connect-timeout", "1", "--max-time", "1",
                 "--noproxy", p_dir.curl_noproxy, "-o", os.devnull, "https://api.example.invalid/"],
                env=p_dir.curl_env, check=False,
            )
            assert len(hits) == 0, f"Bypassed curl unexpectedly hit proxy: {hits}"

            # Target NOT bypassed (.api.example.invalid does not match api.example.invalid in Go) -> curl MUST hit proxy
            p_prx = core.resolve_proxy_plan(
                {"HTTPS_PROXY": f"http://127.0.0.1:{pport}", "NO_PROXY": ".api.example.invalid"},
                target_host="api.example.invalid", target_port=443,
            )
            subprocess.run(
                ["curl", "-q", "--silent", "--connect-timeout", "2", "--max-time", "2",
                 "--noproxy", p_prx.curl_noproxy, "-o", os.devnull, "https://api.example.invalid/"],
                env=p_prx.curl_env, check=False,
            )
            assert len(hits) >= 1 and b"CONNECT api.example.invalid:443" in hits[0], hits
        finally:
            stop.set()
            srv.close()
            t.join(timeout=2)

    real_xurl = shutil.which("xurl") or ("/opt/homebrew/bin/xurl" if os.path.isfile("/opt/homebrew/bin/xurl") else None)
    if real_xurl:
        # 2a. Real xurl with empty HOME -> TokenNotFound -> CreditsLocalAuthMissingError
        with tempfile.TemporaryDirectory() as fake_home:
            env_empty = {**os.environ, "HOME": fake_home}
            try:
                credits.probe(real_xurl, "nonexistent-test-app", env=env_empty)
                raise AssertionError("Expected CreditsLocalAuthMissingError on empty HOME")
            except credits.CreditsLocalAuthMissingError:
                pass

        # 2b. Real xurl against loopback HTTP proxy returning CONNECT 503 -> retryable CreditsTransportError
        #     and zero ledger reservation / zero credit_runs receipt!
        if loopback_ok:
            srv, pport, hits, stop, t = _start_loopback_proxy(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n\r\n")
            try:
                with tempfile.TemporaryDirectory() as fake_home:
                    env_503 = {
                        **os.environ,
                        "HOME": fake_home,
                        "HTTPS_PROXY": f"http://127.0.0.1:{pport}",
                        "https_proxy": f"http://127.0.0.1:{pport}",
                        "NO_PROXY": "",
                        "no_proxy": "",
                    }
                    subprocess.run(
                        [real_xurl, "auth", "apps", "add", "testapp",
                         "--client-id", "syn_id", "--client-secret", "syn_sec"],
                        env=env_503, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                    )
                    subprocess.run(
                        [real_xurl, "auth", "app-only", "--app", "testapp", "-"],
                        input="synthetic_test_token_only\n", text=True,
                        env=env_503, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True,
                    )
                    try:
                        credits.probe(real_xurl, "testapp", env=env_503)
                        raise AssertionError("Expected CreditsTransportError on loopback CONNECT 503")
                    except credits.CreditsTransportError as exc:
                        assert exc.retryable is True, str(exc)
                        assert "synthetic_test_token_only" not in str(exc)
                    assert len(hits) >= 1 and b"CONNECT api.x.com:443" in hits[0], hits
                    for rule in ("api.x.com.", "api.x.com:0443"):
                        plan = core.resolve_proxy_plan(dict(env_503, NO_PROXY=rule, no_proxy=rule))
                        assert plan.use_proxy and plan.curl_noproxy == ""
                        previous_hits = len(hits)
                        try:
                            credits.probe(real_xurl, "testapp", env=plan.xurl_env)
                            raise AssertionError("Expected proxy 503")
                        except credits.CreditsTransportError as exc:
                            assert exc.retryable
                        assert len(hits) == previous_hits + 1
                    # Exercise the actual installed xurl via the normal paid entry point.
                    with tempfile.TemporaryDirectory() as report_tmp, \
                            mock.patch.dict(os.environ, env_503), \
                            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(report_tmp) / "shared.json"), \
                            mock.patch.object(core, "resolve_xurl_bin", return_value=real_xurl), \
                            mock.patch.object(credits.time, "sleep"), \
                            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        root = Path(report_tmp)
                        previous_hits = len(hits)
                        try:
                            core.main(["--profile", "crypto", "lookup-users", "--user-ids", "123",
                                       "--app", "testapp", "--out-dir", report_tmp,
                                       "--cache-file", str(root / "c.json")])
                            raise AssertionError("Expected preflight block")
                        except SystemExit as exc:
                            assert "preflight_blocked:" in str(exc)
                        assert len(hits) == previous_hits + 2
                        assert not (root / "cost_ledger.jsonl").exists()
                        assert not (root / "credit_runs").exists()

            finally:
                stop.set()
                srv.close()
                t.join(timeout=2)

    # 3. Preflight 3-state, zero-reservation blocking, post-call receipt integrity
    def _bal(total, prepaid=None):
        prepaid = total if prepaid is None else prepaid
        return {"at": credits._utc(), "total_balance": total,
                "prepaid_balance": prepaid, "free_balance": str(Decimal(total) - Decimal(prepaid))}

    now = dt.datetime(2026, 12, 22, 8, 0, 0, tzinfo=core.TZ_BJ)
    sample_tw = {"id": "90001", "author_id": "123", "created_at": "2026-12-21T12:00:00Z", "text": "hello"}

    # Exercise actual response classification rather than injecting pre-classified exceptions.
    for rc, output, error, expected, retryable in (
        (0, '{"errors":[{}],"status":503}', '', credits.CreditsTransportError, False),
        (0, '{"errors":[{}]}', '', credits.CreditsTransportError, False),
        (0, '{"data":{}}', '', credits.CreditsTransportError, False),
        (1, '{"status":503,"title":"Service Unavailable"}', '', credits.CreditsTransportError, False),
        (1, '', 'Error: HTTP Error: Service Unavailable', credits.CreditsTransportError, True),
        (1, '', 'Error: Auth Error: RefreshTokenError (cause: TokenNotFound)', credits.CreditsTransportError, False),
        (1, '', 'Error: Auth Error: TokenNotFound (cause: bearer token not found)', credits.CreditsLocalAuthMissingError, False),
        (1, '{"status":403,"title":"Forbidden"}', '', credits.CreditsReachableUnavailableError, False),
    ):
        with mock.patch.object(credits.subprocess, "run", return_value=subprocess.CompletedProcess([], rc, output, error)):
            try:
                credits.probe("fake", "demo")
                raise AssertionError("Expected probe failure")
            except expected as exc:
                assert getattr(exc, "retryable", False) == retryable

    # 3a. probe x509 / proxyconnect / TimeoutExpired x2 / bad 200 JSON -> zero reservation, zero credit_runs, NO curl
    for probe_exc in (
        credits.CreditsTransportError("tls: failed to verify certificate: x509: OSStatus -26276", retryable=False),
        credits.CreditsProbeTimeoutError("credits probe timed out"),
        credits.CreditsTransportError("credits probe returned non-JSON response", retryable=False),
    ):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(credits.time, "sleep"), \
                mock.patch.object(credits, "probe", side_effect=probe_exc) as m_probe, \
                mock.patch.object(core, "check_x_reachability", side_effect=AssertionError("curl must not override xurl transport failure")), \
                mock.patch.object(core, "_call_xurl", side_effect=AssertionError("must not call paid xurl")), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            root = Path(d)
            try:
                core.main([
                    "--profile", "crypto", "fetch", "--mode", "list-only",
                    "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 08:00:00",
                    "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"),
                    "--no-seed-local", "--no-fx",
                ])
                raise AssertionError("Expected SystemExit on preflight block")
            except SystemExit as exc:
                assert exc.code == 1
            assert not (root / "cost_ledger.jsonl").exists()
            assert not (root / "credit_runs").exists()
            assert (root / "last_failed_run.json").exists()
            expected_calls = 2 if isinstance(probe_exc, credits.CreditsProbeTimeoutError) else 1
            assert m_probe.call_count == expected_calls

    # 3b. TokenNotFound -> curl reachability check controls block vs allow
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", side_effect=credits.CreditsLocalAuthMissingError("missing")), \
            mock.patch.object(core, "check_x_reachability", return_value=(False, "http_connect=503")) as m_reach, \
            mock.patch.object(core, "_call_xurl", side_effect=AssertionError("must not call paid xurl")), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        try:
            core.main([
                "--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
                "--out-dir", d, "--cache-file", str(root / "c.json"),
            ])
            raise AssertionError("Expected SystemExit when curl reachability fails")
        except SystemExit as exc:
            assert "preflight_blocked" in str(exc)
        assert m_reach.call_count == 1
        assert not (root / "cost_ledger.jsonl").exists()
        assert not (root / "credit_runs").exists()

    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", side_effect=credits.CreditsLocalAuthMissingError("missing")), \
            mock.patch.object(core, "check_x_reachability", return_value=(True, "http_404")) as m_reach, \
            mock.patch.object(core, "_call_xurl", return_value={"data": [{"id": "123", "username": "alice", "name": "A"}]}), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        core.main([
            "--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
            "--out-dir", d, "--cache-file", str(root / "c.json"),
        ])
        assert m_reach.call_count == 1
        assert credits.report(core.CostLedger(root / "cost_ledger.jsonl"))["runs"][0]["reason"] == "balance_unavailable"

    # 3c. Post-call probe failure must STILL write finished + valid sha256 receipt!
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", side_effect=[_bal("15.00"), credits.CreditsProbeTimeoutError("exit timeout")]), \
            mock.patch.object(core, "_call_xurl", return_value={"data": [{"id": "123", "username": "alice", "name": "A"}]}), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        core.main([
            "--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
            "--out-dir", d, "--cache-file", str(root / "c.json"),
        ])
        receipt = next((root / "credit_runs").glob("*.json"))
        doc = json.loads(receipt.read_text(encoding="utf-8"))
        assert doc["state"] == "finished" and doc["after"]["error"] == "unavailable" and doc["row_count"] == 2
        rep = credits.report(core.CostLedger(root / "cost_ledger.jsonl"))
        assert rep["runs"][0]["reason"] == "balance_unavailable"
        assert rep["balance_alert"]["by_app"]["demo"]["total_balance_usd"] == 15.0
        assert rep["balance_alert"]["by_app"]["demo"]["latest_probe_failed"] is True

    # 4. FxTwitter lazy proxy + ProxyConfigError blocks paid fallback + partial Fx survives official preflight failure
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"XURL_NO_FX": "0", "XURL_APP_UTC_BUDGET_USD": ""}), \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        # 4a. ALL_PROXY set while NO_PROXY allows api.x.com -> FxTwitter ProxyConfigError MUST NOT trigger paid fallback
        with mock.patch.dict(os.environ, {"ALL_PROXY": "socks5://127.0.0.1:1080", "NO_PROXY": "api.x.com"}), \
                mock.patch.object(core, "_call_xurl", side_effect=AssertionError("ProxyConfigError must block paid fallback")):
            try:
                core.main([
                    "--profile", "crypto", "query", "--tag", "pxerr", "--tweet-ids", "101",
                    "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"), "--no-seed-local",
                ])
                raise AssertionError("Expected SystemExit on Fx ProxyConfigError")
            except SystemExit as exc:
                assert "preflight_blocked" in str(exc)
            assert not (root / "cost_ledger.jsonl").exists()
            try:
                core.main([
                    "--profile", "crypto", "query", "--tag", "pxth", "--query", "from:Alice conversation_id:201",
                    "--start-time", "2026-12-21T00:00:00Z", "--end-time", "2026-12-22T00:00:00Z",
                    "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"), "--no-seed-local",
                ])
                raise AssertionError("Expected SystemExit on Fx thread ProxyConfigError")
            except SystemExit as exc:
                assert "preflight_blocked" in str(exc)
            assert not (root / "cost_ledger.jsonl").exists()

        # 4b. FxTwitter partial hit + official fallback preflight blocked -> preserves Fx page & missing_ids, zero paid reserve
        fx_author = {"id": "123", "screen_name": "Alice", "name": "Alice", "protected": False, "url": "https://x.com/Alice"}
        fx_status = {
            "type": "status", "id": "101", "url": "https://x.com/Alice/status/101",
            "text": "hello", "raw_text": {"text": "hello", "display_text_range": [0, 5], "facets": []},
            "author": fx_author, "created_at": "Mon, 21 Dec 2026 12:00:00 +0000",
            "created_timestamp": int(dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc).timestamp()),
            "likes": 1, "reposts": 0, "quotes": 0, "replies": 0, "bookmarks": 0, "views": 10,
            "is_note_tweet": False, "provider": "twitter", "reposted_by": None,
        }
        fx_doc = {"code": 200, "status": fx_status, "author": fx_author}
        with mock.patch.object(core.xurl_fx, "fetch_many", return_value=({"101": fx_doc}, {"999": "not_found"})), \
                mock.patch.object(credits, "probe", side_effect=credits.CreditsTransportError("proxyconnect failed")), \
                mock.patch.object(core, "_call_xurl", side_effect=AssertionError("must not call paid xurl")):
            try:
                core.main([
                    "--profile", "crypto", "query", "--tag", "partialfx", "--tweet-ids", "101,999",
                    "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"), "--no-seed-local",
                ])
                raise AssertionError("Expected SystemExit on blocked fallback")
            except SystemExit as exc:
                assert "preflight_blocked" in str(exc)
            qmeta = json.loads(next((root / "pages" / "queries").glob("*_partialfx_meta.json")).read_text(encoding="utf-8"))
            assert qmeta["status"] == "partial" and qmeta["raw_count"] == 1 and qmeta["missing_ids"] == ["999"]
            assert "preflight_blocked:" in qmeta["stop_reason"]
            assert not (root / "cost_ledger.jsonl").exists()

    # 5. cmd_fetch abort & degraded protection (3 branches: first-run partial, mid-run uncertain stop, last-group gap preflight)
    # 5a. First-run AI fetch: group 1 succeeds (page 1) then group 2 hits UncertainXurlOutcomeError -> stops remaining 5 groups, writes *.partial.json, NO manifest.json, exits 1
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", return_value=_bal("20.00")), \
            mock.patch.object(core, "_call_xurl", side_effect=[
                {"data": [sample_tw], "meta": {"result_count": 1}},
                core.UncertainXurlOutcomeError("xurl timeout"),
            ]) as m_call, \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        try:
            core.main([
                "--profile", "ai", "fetch", "--cutoff", "2026-12-22 08:00:00",
                "--prev-cutoff", "2026-12-21 08:00:00", "--app", "demo",
                "--out-dir", d, "--cache-file", str(root / "c.json"),
                "--no-seed-local", "--no-fx",
            ])
            raise AssertionError("Expected SystemExit on first-run uncertain abort")
        except SystemExit as exc:
            assert exc.code == 1
        assert m_call.call_count == 2  # did NOT burn remaining 5 search groups
        assert not (root / "manifest.json").exists()
        pm = json.loads((root / "manifest.partial.json").read_text(encoding="utf-8"))
        assert pm["run_status"] == "partial"
        assert any(g["status"] == "skipped_uncertain_outcome" for g in pm["groups"])
        assert core.CostLedger(root / "cost_ledger.jsonl").summarize()["pending_reserved_usd"] == 0.1

    # 5b. Prior valid report + main list complete + LAST gap group page 2 hits PreflightBlockedError -> protects prior report!
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", return_value=_bal("20.00")), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        root = Path(d)
        with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_call_xurl", return_value={"data": [sample_tw], "meta": {"result_count": 1}}):
            core.main([
                "--profile", "crypto", "fetch", "--mode", "list-only",
                "--cutoff", "2026-12-22 07:00:00", "--prev-cutoff", "2026-12-21 07:00:00",
                "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"),
                "--no-seed-local", "--no-fx", "--resolve-authors", "none",
            ])
        orig_manifest = (root / "manifest.json").read_bytes()
        # Rerun at later cutoff with a gap window: main succeeds, gap page 1 returns next_token,
        # then resolve_xurl_bin fails before gap page 2 -> PreflightBlockedError on last group!
        calls = {"n": 0}
        def _bin_disappears():
            calls["n"] += 1
            if calls["n"] >= 3:
                raise core.FatalEnvXurlError("xurl disappeared")
            return "offline"

        gap_tw = {"id": "90002", "author_id": "123", "created_at": "2026-12-20T23:30:00Z", "text": "gap"}
        with mock.patch.object(core, "resolve_xurl_bin", side_effect=_bin_disappears), \
                mock.patch.object(core, "_call_xurl", side_effect=[
                    {"data": [sample_tw], "meta": {"result_count": 1}},
                    {"data": [gap_tw], "meta": {"result_count": 1, "next_token": "p2"}},
                ]):
            try:
                core.main([
                    "--profile", "crypto", "fetch", "--mode", "list-only",
                    "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 07:00:00",
                    "--app", "demo", "--out-dir", d, "--cache-file", str(root / "c.json"),
                    "--no-seed-local", "--no-fx", "--resolve-authors", "none",
                ])
                raise AssertionError("Expected SystemExit protecting prior report on last-group preflight failure")
            except SystemExit as exc:
                assert exc.code == 1
        assert (root / "manifest.json").read_bytes() == orig_manifest
        assert (root / "manifest.partial.json").exists()

    # 6. Low-balance alerts: validation, CreditWindow stderr, multi-app no-contradiction, damaged receipt ignored, cost stdout/stderr
    for bad_thr in ("-1", "nan", "inf", "abc"):
        with mock.patch.dict(os.environ, {"XURL_LOW_BALANCE_USD": bad_thr}):
            try:
                credits.low_balance_threshold()
                raise AssertionError(f"Expected ValueError for {bad_thr}")
            except ValueError:
                pass
    assert credits.low_balance_threshold("0") == Decimal("0")
    assert credits.low_balance_threshold(1e-7) == Decimal("0.0000001")
    assert credits.low_balance_threshold() == Decimal("10.0")

    # Invalid XURL_LOW_BALANCE_USD rejected before reservation (zero ledger/credit_runs)
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.dict(os.environ, {"XURL_LOW_BALANCE_USD": "-5"}), \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(credits, "probe", side_effect=AssertionError("must not probe on bad threshold")), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            core.main([
                "--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
                "--out-dir", d, "--cache-file", str(Path(d) / "c.json"),
            ])
            raise AssertionError("Expected SystemExit on bad XURL_LOW_BALANCE_USD")
        except SystemExit as exc:
            assert "preflight_blocked" in str(exc)
        assert not (Path(d) / "cost_ledger.jsonl").exists()

    # Multi-app balance_alert aggregation (A=$12, B=$3, C=failed-only) -> top-level status="low", total=3.0, app="B"
    t1 = dt.datetime(2026, 12, 21, 23, 50, 0, tzinfo=dt.timezone.utc)
    t2 = dt.datetime(2026, 12, 21, 23, 55, 0, tzinfo=dt.timezone.utc)
    obs = [
        {"app": "appA", "report_date": "2026-12-22", "credit_run_id": "a" * 32, "receipt_state": "finished",
         "at_dt": t2, "at_str": t2.isoformat(), "valid": True, "total": Decimal("12.00")},
        {"app": "appB", "report_date": "2026-12-22", "credit_run_id": "b" * 32, "receipt_state": "finished",
         "at_dt": t1, "at_str": t1.isoformat(), "valid": True, "total": Decimal("3.00")},
        {"app": "appC", "report_date": "2026-12-22", "credit_run_id": "c" * 32, "receipt_state": "finished",
         "at_dt": t2, "at_str": t2.isoformat(), "valid": False, "total": None},
    ]
    agg = credits.summarize_balance_alerts(obs, scope="scanned_ledgers", low_balance_usd="10")
    assert agg["status"] == "low" and agg["app"] == "appB" and agg["total_balance_usd"] == 3.0
    assert agg["low_apps"] == ["appB"]
    assert agg["by_app"]["appA"]["status"] == "ok"
    assert agg["by_app"]["appC"]["status"] == "unavailable" and agg["by_app"]["appC"]["latest_probe_failed"] is True
    disabled = credits.summarize_balance_alerts(obs, scope="scanned_ledgers", low_balance_usd="0")
    assert disabled["status"] == "disabled"
    assert disabled["by_app"]["appC"]["status"] == "unavailable"

    # CreditWindow stderr warning + cost JSON stdout + stderr single-line warning
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", side_effect=[_bal("7.20"), _bal("7.19")]), \
            mock.patch.object(core, "_call_xurl", return_value={"data": [{"id": "123", "username": "alice", "name": "A"}]}), \
            contextlib.redirect_stdout(io.StringIO()) as out_buf, contextlib.redirect_stderr(io.StringIO()) as err_buf:
        root = Path(d)
        core.main([
            "--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
            "--out-dir", d, "--cache-file", str(root / "c.json"),
        ])
        assert err_buf.getvalue().count("LOW BALANCE WARNING") == 2
        out_buf.seek(0); out_buf.truncate()
        err_buf.seek(0); err_buf.truncate()
        core.main(["--profile", "crypto", "cost", "--date", "2026-12-22", "--out-dir", d])
        cost_doc = json.loads(out_buf.getvalue())
        assert cost_doc["credits"]["balance_alert"]["status"] == "low"
        assert cost_doc["credits"]["balance_alert"]["total_balance_usd"] == 7.19
        assert "LOW BALANCE WARNING" in err_buf.getvalue()
        ledger = core.CostLedger(root / "cost_ledger.jsonl")
        receipt = next((root / "credit_runs").glob("*.json"))
        doc = json.loads(receipt.read_text())
        original = dict(doc)
        # No snapshot from a finished receipt is accepted if its other snapshot is malformed.
        doc["after"] = {"at": original["after"]["at"], "total_balance": "bad"}
        doc["sha256"] = credits._checksum(doc, ledger.entries)
        receipt.write_text(json.dumps(doc))
        assert not credits.collect_balance_observations(ledger)
        doc = dict(original, sha256="damaged")
        receipt.write_text(json.dumps(doc))
        assert not credits.collect_balance_observations(ledger)
        doc = dict(original, state="in_progress")
        receipt.write_text(json.dumps(doc))
        obs = credits.collect_balance_observations(ledger)
        assert len(obs) == 1 and obs[0]["total"] == Decimal("7.20")

    print("PROXY, PREFLIGHT & BALANCE ALERT REGRESSIONS PASSED")


def _ai_batch2_regressions(core):
    """Offline regressions for Batch 2: uncertain error summaries, article partial visibility,
    cross-directory UTC dedup diagnostics, and g1b_labs max_results=40."""
    import io
    from decimal import Decimal
    credits = core.xurl_credits
    fx = core.xurl_fx
    fx_runs = core.xurl_fx_runs
    utc = dt.timezone.utc

    # 1. UncertainXurlOutcomeError: ANSI/control/JSON-escaped redaction, body omission, classification preservation
    secret_tok = "FAKE\u200eTOKEN123"
    secret_zw = "FAKE\u200bTOKEN456"
    cleaned_native = core.sanitize_error_text(f"\x1b[31mBearer {secret_tok}\x1b[0m Bearer {secret_zw}")
    assert "TOKEN123" not in cleaned_native and "TOKEN456" not in cleaned_native
    assert "[31m" not in cleaned_native and "[0m" not in cleaned_native
    assert cleaned_native.count("Bearer [REDACTED]") == 2

    cleaned_json_esc = core.sanitize_error_text(r'Error: {"detail":"Bearer FAKE\u200eTOKEN123"}')
    assert "TOKEN123" not in cleaned_json_esc and "Bearer [REDACTED]" in cleaned_json_esc

    # Long URL query + EOF / dial tcp / statusless 503 + proxy userinfo + cause-only + whitespace stderr + dual stream
    long_url = (
        'Error: HTTP Error: Get "https://api.x.com/2/tweets/search/recent?query='
        + "from%3AOpenAI+OR+" * 20
        + 'max_results=100": EOF (cause: Get "https://api.x.com/2/tweets/search/recent?query='
        + "from%3AOpenAI+OR+" * 20
        + 'max_results=100": EOF)'
    )
    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "", long_url)):
        try:
            core.run_xurl("/2/tweets/search/recent", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            msg = str(exc)
            assert msg.startswith("xurl returned no definitive HTTP outcome:")
            assert "EOF" in msg and "https://api.x.com/2/tweets/search/recent?..." in msg
            assert "(cause:" not in msg  # duplicate cause collapsed
            assert len(msg) < 320

    # Unique cause-only info preserved + multi-@ proxy credential redacted + ANSI stripped
    cause_only = (
        '\x1b[31mError: HTTP Error\x1b[0m (cause: proxyconnect tcp: '
        'http://demo:p1@p2@127.0.0.1:1082 dial tcp 127.0.0.1:1082: connect: connection refused)'
    )
    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "", cause_only)):
        try:
            core.run_xurl("/2/tweets", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            msg = str(exc)
            assert "p1" not in msg and "p2" not in msg and "[31m" not in msg
            assert "http://[REDACTED]@127.0.0.1:1082" in msg and "dial tcp" in msg

    # Whitespace-only stderr falls back to stdout; dual-stream keeps stdout detail
    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "dial tcp 127.0.0.1:1082: i/o timeout", "   \n  ")):
        try:
            core.run_xurl("/2/tweets", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            assert "dial tcp" in str(exc) and "i/o timeout" in str(exc)

    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "upstream 503 proxy timeout", "Error: request failed")):
        try:
            core.run_xurl("/2/tweets", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            assert "Error: request failed" in str(exc) and "upstream 503 proxy timeout" in str(exc)

    # Early structured 504 + pure JSON rc=1 with data (never leaks tweet body)
    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess(
                [], 1, '{"status":504,"title":"Gateway Timeout","detail":"Bearer FAKE\\u200eTOKEN123"}', ""
            )):
        try:
            core.run_xurl("/2/tweets", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            msg = str(exc)
            assert msg.startswith("xurl gateway timeout or ambiguous partial response:")
            assert "504" in msg and "Gateway Timeout" in msg and "TOKEN123" not in msg

    with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess(
                [], 1, '{"data":[{"text":"SYNTHETIC_BODY_42"}]}', ""
            )):
        try:
            core.run_xurl("/2/tweets", app="demo", env={})
            raise AssertionError("Expected UncertainXurlOutcomeError")
        except core.UncertainXurlOutcomeError as exc:
            msg = str(exc)
            assert msg.startswith("xurl gateway timeout or ambiguous partial response:")
            assert "SYNTHETIC_BODY_42" not in msg

    # Prefixed JSON 504 / truncated JSON / consecutive multi-JSON must NEVER leak data body
    for raw_bad in (
        'Error: HTTP Error: {"status":504,"data":[{"text":"SYNTHETIC_BODY_42"}]}',
        '{"data":[{"text":"SYNTHETIC_BODY_42"},{"text":"SYNTHETIC_BODY_43"}]',
        'Error: {"status":504} {"data":[{"text":"SYNTHETIC_BODY_42"}]}',
    ):
        with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "", raw_bad)):
            try:
                core.run_xurl("/2/tweets", app="demo", env={})
                raise AssertionError(f"Expected UncertainXurlOutcomeError for {raw_bad}")
            except core.UncertainXurlOutcomeError as exc:
                msg = str(exc)
                assert "SYNTHETIC_BODY_42" not in msg and "SYNTHETIC_BODY_43" not in msg

    # The early partial branch must preserve stderr and filter nested diagnostics.
    for rc, stdout, stderr in (
        (1, '{"data":[{"text":"BODY42"}],"errors":[{"includes":{"text":"BODY42"}}]}', "dial tcp EOF"),
        (1, "", 'EOF {"status":504} { "text":"BODY42" }'),
        (1, "", 'EOF {"wrapper":{"data":[{"text":"BODY42"}]}}'),
        (0, '{"data":[{"text":"BODY42"}', "EOF"),
        (0, '["BODY42"]', ""),
        (-15, "", "dial tcp EOF"),
        (143, "", "EOF"),
        (1, "", r'Error: {"detail":"Bearer FAKE\u001b[31mTOKEN123"} EOF'),
    ):
        with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], rc, stdout, stderr)):
            try:
                core.run_xurl("/2/tweets", app="demo", env={})
                raise AssertionError("Expected uncertain response")
            except core.UncertainXurlOutcomeError as exc:
                msg = str(exc)
                assert "BODY42" not in msg and "TOKEN123" not in msg and "[31m" not in msg
                if stderr:
                    assert "EOF" in msg

    # R3 P1-1: Prefixed JSON 401/400/503 with data MUST preserve existing exception classification!
    for code, expected_cls in ((401, core.FatalEnvXurlError), (400, RuntimeError), (503, RuntimeError)):
        raw_prefixed = f'Error: HTTP Error: {{"status":{code},"data":[{{"text":"SYNTHETIC_BODY_42"}}]}}'
        with mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess([], 1, "", raw_prefixed)):
            try:
                core.run_xurl("/2/tweets", app="demo", env={})
                raise AssertionError(f"Expected {expected_cls} for prefixed {code}")
            except expected_cls as exc:
                assert not isinstance(exc, core.UncertainXurlOutcomeError)
                assert "SYNTHETIC_BODY_42" not in str(exc)
                if expected_cls is RuntimeError:
                    assert not isinstance(exc, core.FatalEnvXurlError)

    # Persisted ledger row must omit credentials and response bodies.
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(credits, "probe", return_value={"at": credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}), \
            mock.patch.object(core, "_invoke_xurl", return_value=subprocess.CompletedProcess(
                [], 1, "", r'Error: {"errors":[{"includes":{"text":"BODY42"}}],"detail":"Bearer FAKE\u200eTOKEN123"} EOF'
            )), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            core.main(["--profile", "crypto", "lookup-users", "--user-ids", "123", "--app", "demo",
                       "--out-dir", d, "--cache-file", str(Path(d) / "c.json")])
            raise AssertionError("Expected SystemExit on uncertain failure")
        except SystemExit:
            pass
        ledger_text = (Path(d) / "cost_ledger.jsonl").read_text(encoding="utf-8")
        assert "TOKEN123" not in ledger_text and "BODY42" not in ledger_text and "EOF" in ledger_text

    # 2. FxTwitter X Article partial visibility in fetch-articles, fx_runs receipts, and read-only summary
    def _mk_article_doc(tid, aid, art_id, title, *, partial=False):
        user = {"id": aid, "screen_name": "AuthorA", "name": "Author A", "protected": False}
        url = f"https://x.com/i/article/{art_id}"
        blocks = [{"text": "Full body paragraph."}]
        entities = []
        if partial:
            blocks.append({"type": "atomic", "text": " ", "entityRanges": [{"key": 0}]})
            entities.append({"key": "0", "value": {"type": "MEDIA", "data": {}}})
        row = {
            "id": tid, "type": "status", "provider": "twitter", "author": user,
            "raw_text": {"text": url, "facets": [{"type": "url", "original": url, "replacement": url}]},
            "created_at": "Mon, 21 Dec 2026 12:00:00 +0000",
            "created_timestamp": int(dt.datetime(2026, 12, 21, 12, 0, tzinfo=utc).timestamp()),
            "is_note_tweet": False,
            "article": {"id": art_id, "title": title, "content": {"blocks": blocks, "entityMap": entities}},
        }
        return {"code": 200, "author": user, "status": row}

    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        tw_p = {
            "id": "5001", "author_id": "77", "username": "AuthorA", "name": "Author A",
            "created_at_utc": "2026-12-21T12:00:00Z", "created_at_bj": "2026-12-21 20:00:00",
            "text": "https://x.com/i/article/801", "urls": ["https://x.com/i/article/801"],
            "sources": ["ai_list_main"], "public_metrics": {}, "referenced_tweets": [],
            "conversation_id": "5001", "url": "https://x.com/AuthorA/status/5001", "window_bucket": "main",
        }
        tw_c = {
            "id": "5002", "author_id": "77", "username": "AuthorA", "name": "Author A",
            "created_at_utc": "2026-12-21T12:05:00Z", "created_at_bj": "2026-12-21 20:05:00",
            "text": "https://x.com/i/article/802", "urls": ["https://x.com/i/article/802"],
            "sources": ["ai_list_main"], "public_metrics": {}, "referenced_tweets": [],
            "conversation_id": "5002", "url": "https://x.com/AuthorA/status/5002", "window_bucket": "main",
        }
        docs_map = {
            "5001": _mk_article_doc("5001", "77", "801", "Partial Article", partial=True),
            "5002": _mk_article_doc("5002", "77", "802", "Complete Article", partial=False),
        }
        # 2a. 100% partial single article allowed (R1 P2-2) + mixed partial + cached partial
        one_dir = root / "all_partial"
        one_dir.mkdir()
        err_1 = io.StringIO()
        with mock.patch.object(fx, "fetch_many", return_value=({"5001": docs_map["5001"]}, {})), \
                contextlib.redirect_stderr(err_1):
            with fx_runs.Run(one_dir, "fetch-articles", "demo", True) as run:
                run.queue_articles([tw_p])
        assert "[Fx] article hits=1 (partial=1) cached=0 misses=0" in err_1.getvalue(), err_1.getvalue()
        rec_file = next((one_dir / "fx_runs").glob("*.json"))
        _app, evs, _cid = fx_runs._events(rec_file)
        assert evs[0]["partial_hits"] == ["5001"]

        try:
            run._event("status", hits=["5001"], partial_hits=[])
            raise AssertionError("Non-article events must reject even empty partial fields")
        except ValueError:
            pass

        # Reject partial_hits on non-article, duplicates, or non-subset IDs
        bad_doc = json.loads(rec_file.read_text(encoding="utf-8"))
        for mutate in (
            lambda x: x["events"][0].update(kind="status", partial_hits=["5001"]),
            lambda x: x["events"][0].update(partial_hits=["5001", "5001"]),
            lambda x: x["events"][0].update(partial_hits=["9999"]),
        ):
            copy_doc = json.loads(json.dumps(bad_doc))
            mutate(copy_doc)
            copy_doc.pop("sha256", None)
            copy_doc["sha256"] = fx_runs._checksum(copy_doc)
            rec_file.write_text(json.dumps(copy_doc), encoding="utf-8")
            try:
                fx_runs._events(rec_file)
                raise AssertionError("Expected invalid event rejection")
            except ValueError:
                pass
        # Old receipt without partial_hits stays valid
        old_doc = json.loads(json.dumps(bad_doc))
        old_doc["events"][0].pop("partial_hits", None)
        old_doc.pop("sha256", None)
        old_doc["sha256"] = fx_runs._checksum(old_doc)
        rec_file.write_text(json.dumps(old_doc), encoding="utf-8")
        assert fx_runs._events(rec_file)[1][0]["hits"] == ["5001"]

        # 2b. Full fetch-articles + cached rerun + summary read-only display + legacy v1 upgrade
        rep_dir = root / "2026-12-22"
        rep_dir.mkdir()
        tweets_raw = json.dumps([tw_p, tw_c], ensure_ascii=False)
        (rep_dir / "tweets_merged.json").write_text(tweets_raw, encoding="utf-8")
        manifest = {
            "profile": "ai", "report_date": "2026-12-22", "run_status": "complete",
            "tweets_file": "tweets_merged.json",
            "tweets_sha256": hashlib.sha256(tweets_raw.encode("utf-8")).hexdigest(),
        }
        (rep_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        out_fa, err_fa = io.StringIO(), io.StringIO()
        with mock.patch.object(fx, "fetch_many", return_value=(docs_map, {})), \
                contextlib.redirect_stdout(out_fa), contextlib.redirect_stderr(err_fa):
            core.main(["--profile", "ai", "fetch-articles", "--date", "2026-12-22", "--out-dir", str(rep_dir)])
        assert "Article supplement complete (1 partial)" in out_fa.getvalue()
        assert "[Fx] article hits=2 (partial=1) cached=0 misses=0" in err_fa.getvalue()

        # Re-run on cached articles -> cached=2 (partial=1) and still 0 paid/fx calls
        out_fa2, err_fa2 = io.StringIO(), io.StringIO()
        with mock.patch.object(fx, "fetch_many", side_effect=AssertionError("should use cache")), \
                contextlib.redirect_stdout(out_fa2), contextlib.redirect_stderr(err_fa2):
            core.main(["--profile", "ai", "fetch-articles", "--date", "2026-12-22", "--out-dir", str(rep_dir)])
        assert "Article supplement complete (1 partial)" in out_fa2.getvalue()
        assert "[Fx] article hits=0 cached=2 (partial=1) misses=0" in err_fa2.getvalue()

        # Downgrade 5001 cache to legacy v1 on disk; summary must upgrade in memory & stay strictly read-only
        art_path = rep_dir / "articles" / "5001.json"
        v2_rec = json.loads(art_path.read_text(encoding="utf-8"))
        v1_rec = {k: v for k, v in v2_rec.items() if k not in ("text_version", "partial", "issues")}
        v1_rec["text"] = "Full body paragraph.\n\n "
        art_path.write_text(json.dumps(v1_rec), encoding="utf-8")
        v1_bytes = art_path.read_bytes()

        out_sum = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", root / "shared.json"), \
                contextlib.redirect_stdout(out_sum), contextlib.redirect_stderr(io.StringIO()):
            core.main(["--profile", "ai", "summary", "--date", "2026-12-22", "--out-dir", str(rep_dir), "--digest", "--no-seed-local"])
        sum_text = out_sum.getvalue()
        assert "Article: Partial Article [partial: article_non_text] |" in sum_text, sum_text
        assert "Article: Complete Article |" in sum_text and "Complete Article [partial:" not in sum_text
        assert art_path.read_bytes() == v1_bytes  # read-only preserved

    # 3. Cross-directory UTC-day dedup diagnostic in xurl_credits.report (never marks matched!)
    def _write_run(dir_path, uid, app, profile, b_at, a_at, b_bal, a_bal, rows, *, corrupt_sha=False, state="finished", row_count=None):
        cdir = dir_path / "credit_runs"
        cdir.mkdir(parents=True, exist_ok=True)
        doc = {
            "id": uid, "profile": profile, "command": "fetch", "app": app, "state": state,
            "before": {"at": b_at, "total_balance": b_bal, "prepaid_balance": b_bal, "free_balance": "0.00"},
            "after": {"at": a_at, "total_balance": a_bal, "prepaid_balance": a_bal, "free_balance": "0.00"},
            "row_count": len(rows) if row_count is None else row_count,
        }
        doc["sha256"] = "0" * 64 if corrupt_sha else credits._checksum(doc, rows)
        (cdir / f"{uid}.json").write_text(json.dumps(doc), encoding="utf-8")

    def _pair_rows(res_id, uid, app, day, ts_utc, post_ids=(), user_ids=(), *, error=None, res_day=None):
        r1 = {"kind": "reservation", "res_id": res_id, "ts_utc": ts_utc, "utc_day": res_day or day,
              "app": app, "tag": "t", "endpoint": "/2/tweets/search/recent", "reserved_usd": 0.1,
              "credit_run_id": uid}
        r2 = {"kind": "settlement", "res_id": res_id, "ts_utc": ts_utc, "utc_day": day,
              "app": app, "tag": "t", "endpoint": "/2/tweets/search/recent",
              "post_ids": list(post_ids), "user_ids": list(user_ids), "error": error,
              "credit_run_id": uid}
        return [r1, r2]

    with tempfile.TemporaryDirectory() as d:
        base = Path(d)
        ai_root = base / "ai-daily-xurl"
        cr_root = base / "crypto-daily-xurl"
        ai_22 = ai_root / "2026-12-22"
        ai_21 = ai_root / "2026-12-21"
        cr_22 = cr_root / "2026-12-22"
        cr_16 = cr_root / "2026-12-16"
        for p in (ai_22, ai_21, cr_22, cr_16):
            p.mkdir(parents=True)

        # Legacy 2026-12-16 without app/kind on unrelated day must NOT taint 2026-12-21
        (cr_16 / "cost_ledger.jsonl").write_text(
            json.dumps({"utc_day": "2026-12-16", "ts_utc": "2026-12-16T01:00:00Z", "post_ids": ["999"], "user_ids": []}) + "\n",
            encoding="utf-8",
        )
        # Sibling ai_21: legacy row without credit_run_id (1s truncation prior: 23:50:00Z < 23:53:04Z) has posts 1, 2
        # Plus an errored row with post 3 that MUST NOT count as prior resource
        (ai_21 / "cost_ledger.jsonl").write_text(
            "\n".join([
                json.dumps({"kind": "settlement", "ts_utc": "2026-12-21T23:50:00Z", "utc_day": "2026-12-21",
                            "app": "app1", "post_ids": ["1", "2"], "user_ids": [], "error": None}),
                json.dumps({"kind": "settlement", "ts_utc": "2026-12-21T23:50:05Z", "utc_day": "2026-12-21",
                            "app": "app1", "post_ids": ["3"], "user_ids": [], "error": "transient error"}),
            ]) + "\n",
            encoding="utf-8",
        )
        # Sibling cr_22: verified modern run (23:51:00Z..23:51:10Z) also has post 2 (later than ai_21 -> ai_21 wins attribution)
        # plus a valid zero-request receipt (must NOT mark damage)
        u_cr = "a" * 32
        cr_rows = _pair_rows("r_cr1", u_cr, "app1", "2026-12-21", "2026-12-21T23:51:05Z", post_ids=["2"])
        (cr_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in cr_rows) + "\n", encoding="utf-8")
        _write_run(cr_22, u_cr, "app1", "crypto", "2026-12-21T23:51:00.000000+00:00",
                   "2026-12-21T23:51:10.000000+00:00", "10.00", "9.995", cr_rows)
        _write_run(cr_22, "0" * 32, "app1", "crypto", "2026-12-21T23:49:00.000000+00:00",
                   "2026-12-21T23:49:01.000000+00:00", "10.00", "10.00", [], row_count=0)

        # Target ai_22: R2 P2-1 anti-double-deduction counterexample!
        # Local prior run already read post 1 ($0.005). Target run reads posts 1, 2, 3 -> single_dir_new = {2, 3} ($0.010).
        # Cross-dir prior has {1, 2}, so overlap on run_new is ONLY post 2 ($0.005), cross_dir_est = $0.005.
        u_local1 = "b" * 32
        u_local2 = "c" * 32
        rows_l1 = _pair_rows("r_l1", u_local1, "app1", "2026-12-21", "2026-12-21T23:52:00Z", post_ids=["1"])
        rows_l2 = _pair_rows("r_l2", u_local2, "app1", "2026-12-21", "2026-12-21T23:53:05Z", post_ids=["1", "2", "3"])
        (ai_22 / "cost_ledger.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows_l1 + rows_l2) + "\n", encoding="utf-8"
        )
        _write_run(ai_22, u_local1, "app1", "ai", "2026-12-21T23:52:00.000000+00:00",
                   "2026-12-21T23:52:02.000000+00:00", "9.995", "9.99", rows_l1)
        # 2-decimal cent_precision balance drop ($9.99 -> $9.98 = $0.01 vs $0.005? Let's test exact $0.005 first!)
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-21T23:53:10.000000+00:00", "9.990", "9.985", rows_l2)

        rep = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        r2 = next(r for r in rep["runs"] if r["id"] == u_local2)
        assert r2["status"] == "review" and r2["reason"] == "unexplained_change"
        assert rep["complete"] is False and rep["reconciled_usd"] is None
        aux = r2["cross_directory_utc_dedup"]
        assert aux["overlap_posts"] == 1 and aux["overlap_usd"] == 0.005
        assert aux["estimated_increment_usd"] == 0.005
        assert aux["match_kind"] == "exact" and aux["explains_balance_drop"] is True
        assert aux["evidence_complete"] is True
        assert aux["overlap_sources"] == [{"dir": "ai-daily-xurl/2026-12-21", "posts": 1, "users": 0}]

        # Invalid siblings cannot replace a valid local verdict or fabricate overlap.
        bad_path = cr_16 / "cost_ledger.jsonl"
        original = bad_path.read_bytes()
        for invalid in ({"post_ids": 123}, {"post_ids": "3"}, {"credit_run_id": None},
                        {"ts_utc": "2026-12-20T23:00:00Z"}):
            bad_path.write_text(json.dumps({"utc_day": "2026-12-21", "app": "app1",
                "ts_utc": "2026-12-21T23:00:00Z", "post_ids": ["3"], **invalid}))
            check = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
            target = next(r for r in check["runs"] if r["id"] == u_local2)
            assert target["reason"] == "unexplained_change"
            info = target["cross_directory_utc_dedup"]
            assert info["overlap_posts"] == 1 and info["damaged_other_ledgers"] == 1
            assert not info["evidence_complete"]
        bad_path.write_bytes(original)

        # Without extra_roots (isolated) -> no cross_directory_utc_dedup attached
        rep_iso = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"))
        assert "cross_directory_utc_dedup" not in next(r for r in rep_iso["runs"] if r["id"] == u_local2)

        # Cent precision (single_dir_est=$0.020, overlap=$0.005 -> cross_dir_est=$0.015, delta=$0.01 -> cent_precision)
        rows_cp = _pair_rows("r_lcp", u_local2, "app1", "2026-12-21", "2026-12-21T23:53:05Z", post_ids=["1", "2", "3", "4", "5"])
        (ai_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in rows_l1 + rows_cp) + "\n", encoding="utf-8")
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-21T23:53:10.000000+00:00", "9.99", "9.98", rows_cp)
        rep_cp = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        rcp = next(r for r in rep_cp["runs"] if r["id"] == u_local2)
        assert rcp["status"] == "review" and rcp["cross_directory_utc_dedup"]["match_kind"] == "cent_precision"
        assert rcp["cross_directory_utc_dedup"]["explains_balance_drop"] is True

        # Unexplained delta despite overlap ($9.99 -> $9.90 = $0.09 vs cross_dir_est $0.015 -> explains=False)
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-21T23:53:10.000000+00:00", "9.99", "9.90", rows_cp)
        rep_unex = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        runex = next(r for r in rep_unex["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert runex["match_kind"] == "unexplained" and runex["explains_balance_drop"] is False

        # Legacy 1s truncation boundary + concurrent sibling run + UTC midnight ambiguity
        # Add legacy row at 23:53:04Z (only 0.5s before 23:53:04.500000Z -> NOT prior, flagged concurrent!)
        (ai_21 / "cost_ledger.jsonl").write_text(
            "\n".join([
                json.dumps({"kind": "settlement", "ts_utc": "2026-12-21T23:50:00Z", "utc_day": "2026-12-21",
                            "app": "app1", "post_ids": ["1", "2"], "user_ids": [], "error": None}),
                json.dumps({"kind": "settlement", "ts_utc": "2026-12-21T23:53:04Z", "utc_day": "2026-12-21",
                            "app": "app1", "post_ids": ["3"], "user_ids": [], "error": None}),
            ]) + "\n",
            encoding="utf-8",
        )
        (ai_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in rows_l1 + rows_l2) + "\n", encoding="utf-8")
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-22T00:00:05.000000+00:00", "9.990", "9.985", rows_l2)
        rep_mc = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        aux_mc = next(r for r in rep_mc["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert aux_mc["overlap_posts"] == 1  # 23:53:04Z post 3 NOT counted as prior!
        assert aux_mc["concurrent_other_dirs"] is True
        assert aux_mc["midnight_ambiguous"] is True
        assert aux_mc["evidence_complete"] is False
        # Restore clean ai_21
        (ai_21 / "cost_ledger.jsonl").write_text(
            json.dumps({"kind": "settlement", "ts_utc": "2026-12-21T23:50:00Z", "utc_day": "2026-12-21",
                        "app": "app1", "post_ids": ["1", "2"], "user_ids": [], "error": None}) + "\n",
            encoding="utf-8",
        )

        # Zero-change with 100% overlap (reason=zero_change_with_resources) -> explained, still review
        rows_z = _pair_rows("r_lz", u_local2, "app1", "2026-12-21", "2026-12-21T23:53:05Z", post_ids=["2"])
        (ai_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in rows_l1 + rows_z) + "\n", encoding="utf-8")
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-21T23:53:10.000000+00:00", "9.99", "9.99", rows_z)
        rep_z = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        rz = next(r for r in rep_z["runs"] if r["id"] == u_local2)
        assert rz["status"] == "review" and rz["reason"] == "zero_change_with_resources"
        assert rz["cross_directory_utc_dedup"]["explains_balance_drop"] is True
        assert rz["cross_directory_utc_dedup"]["estimated_increment_usd"] == 0.0

        # Restore rows_l2 and test damaged/orphan sibling receipt NEVER falls back to ts_utc!
        (ai_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in rows_l1 + rows_l2) + "\n", encoding="utf-8")
        _write_run(ai_22, u_local2, "app1", "ai", "2026-12-21T23:53:04.500000+00:00",
                   "2026-12-21T23:53:10.000000+00:00", "9.990", "9.985", rows_l2)
        # Put post 3 in cr_22 with a CORRUPT receipt sha256 -> must NOT count post 3 as overlap AND must mark damaged_other_ledgers=1!
        u_bad = "d" * 32
        cr_bad_rows = _pair_rows("r_cr_bad", u_bad, "app1", "2026-12-21", "2026-12-21T23:51:20Z", post_ids=["3"])
        (cr_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in cr_rows + cr_bad_rows) + "\n", encoding="utf-8")
        _write_run(cr_22, u_bad, "app1", "crypto", "2026-12-21T23:51:15.000000+00:00",
                   "2026-12-21T23:51:25.000000+00:00", "9.995", "9.990", cr_bad_rows, corrupt_sha=True)
        rep_bad = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        aux_bad = next(r for r in rep_bad["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert aux_bad["overlap_posts"] == 1  # post 3 from corrupt receipt NOT included
        assert aux_bad["damaged_other_ledgers"] == 1 and aux_bad["evidence_complete"] is False

        # Restore clean cr_22, add orphan receipt with missing ledger rows (row_count=2, 0 ledger rows) -> damaged!
        (cr_22 / "cost_ledger.jsonl").write_text("\n".join(json.dumps(r) for r in cr_rows) + "\n", encoding="utf-8")
        (cr_22 / "credit_runs" / f"{u_bad}.json").unlink()
        u_orph = "e" * 32
        _write_run(cr_22, u_orph, "app1", "crypto", "2026-12-21T23:51:30.000000+00:00",
                   "2026-12-21T23:51:31.000000+00:00", "9.995", "9.995", [], row_count=2)
        rep_orph = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        aux_orph = next(r for r in rep_orph["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert aux_orph["damaged_other_ledgers"] == 1 and aux_orph["evidence_complete"] is False
        (cr_22 / "credit_runs" / f"{u_orph}.json").unlink()

        # Same-dir unsettled reservation before u_local2 -> unsettled_same_dir=True, evidence_complete=False
        pending_res = {"kind": "reservation", "res_id": "res_unsettled", "ts_utc": "2026-12-21T23:52:30Z",
                       "utc_day": "2026-12-21", "app": "app1", "tag": "t", "endpoint": "/2/tweets", "reserved_usd": 0.1}
        (ai_22 / "cost_ledger.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows_l1 + [pending_res] + rows_l2) + "\n", encoding="utf-8"
        )
        rep_un = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        aux_un = next(r for r in rep_un["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert aux_un["unsettled_same_dir"] is True and aux_un["unsettled_same_dir_count"] == 1
        assert aux_un["evidence_complete"] is False

        # Pair reservations against the entire directory, including a late settlement.
        late = dict(pending_res, kind="settlement", error="failed", post_ids=[], user_ids=[])
        with (ai_22 / "cost_ledger.jsonl").open("a") as out:
            out.write(json.dumps(late) + "\n")
        check = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        target = next(r for r in check["runs"] if r["id"] == u_local2)
        assert not target["cross_directory_utc_dedup"]["unsettled_same_dir"]

        # Same-dir damaged historical receipt -> damaged_same_dir=True, evidence_complete=False
        (ai_22 / "cost_ledger.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows_l1 + rows_l2) + "\n", encoding="utf-8"
        )
        _write_run(ai_22, u_local1, "app1", "ai", "2026-12-21T23:52:00.000000+00:00",
                   "2026-12-21T23:52:02.000000+00:00", "9.995", "9.99", rows_l1, corrupt_sha=True)
        rep_sd = credits.report(core.CostLedger(ai_22 / "cost_ledger.jsonl"), extra_roots=[ai_root, cr_root])
        aux_sd = next(r for r in rep_sd["runs"] if r["id"] == u_local2)["cross_directory_utc_dedup"]
        assert aux_sd["damaged_same_dir"] is True and aux_sd["evidence_complete"] is False

    # 4. g1b_labs max_results=40, budget reserve, tag alignment, request params, shrinkage, override
    ai_cfg = core.PROFILES["ai"]
    ai_groups = ai_cfg["search_groups"]
    assert [g["id"] for g in ai_groups] == [
        "g1a_tools", "g1b_labs", "g1c_cn", "g2_agents", "g3_zh", "g4_models_infra"
    ]
    g1b = next(g for g in ai_groups if g["id"] == "g1b_labs")
    assert g1b["max_results"] == 40
    assert all(len(g["query"]) <= 512 for g in ai_groups)
    total_search_gross = sum(g["max_results"] for g in ai_groups) * core.RATE_POST_READ
    assert total_search_gross <= ai_cfg["search_reserve_usd"] + 1e-9

    # Mock AI cmd_fetch: verify g1b_labs requests max_results=40, hits 40 + next_token -> partial,
    # budget shrinkage reduces max_results, and --max-search-results overrides 40.
    now = dt.datetime(2026, 12, 22, 8, 0, 0, tzinfo=core.TZ_BJ)
    seen_paths = []
    def _fake_ai_call(path, **kwargs):
        seen_paths.append(path)
        if "fixture_lab_a" in path:
            m = re.search(r"max_results=(\d+)", path)
            n = int(m.group(1)) if m else 20
            return {
                "data": [
                    {"id": str(80000 + i), "author_id": "123", "created_at": "2026-12-21T12:00:00Z", "text": f"lab {i}"}
                    for i in range(n)
                ],
                "meta": {"result_count": n, "next_token": "more_labs"},
            }
        return {"data": [], "meta": {"result_count": 0}}

    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", return_value={"at": credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}), \
            mock.patch.object(core, "_call_xurl", side_effect=_fake_ai_call), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        core.main([
            "--profile", "ai", "fetch", "--cutoff", "2026-12-22 08:00:00",
            "--prev-cutoff", "2026-12-21 08:00:00", "--app", "demo",
            "--out-dir", d, "--cache-file", str(Path(d) / "c.json"),
            "--no-seed-local", "--no-fx", "--resolve-authors", "none",
        ])
        g1b_paths = [p for p in seen_paths if "fixture_lab_a" in p]
        assert len(g1b_paths) == 1 and "max_results=40" in g1b_paths[0], g1b_paths
        m_doc = json.loads((Path(d) / "manifest.json").read_text(encoding="utf-8"))
        g1b_m = next(g for g in m_doc["groups"] if g["tag"] == "g1b_labs")
        assert g1b_m["raw_count"] == 40 and g1b_m["has_more_token"] is True and g1b_m["status"] == "partial"

    # Explicit --max-search-results 15 overrides 40
    seen_paths.clear()
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", return_value={"at": credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}), \
            mock.patch.object(core, "_call_xurl", side_effect=_fake_ai_call), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        core.main([
            "--profile", "ai", "fetch", "--cutoff", "2026-12-22 08:00:00",
            "--prev-cutoff", "2026-12-21 08:00:00", "--app", "demo",
            "--max-search-results", "15",
            "--out-dir", d, "--cache-file", str(Path(d) / "c.json"),
            "--no-seed-local", "--no-fx", "--resolve-authors", "none",
        ])
        g1b_paths = [p for p in seen_paths if "fixture_lab_a" in p]
        assert len(g1b_paths) == 1 and "max_results=15" in g1b_paths[0], g1b_paths

    # Budget-constrained shrinkage: budget=$0.15 on search-only after g1a_tools(0 posts) leaves $0.15 -> max_results shrinks to 30
    seen_paths.clear()
    with tempfile.TemporaryDirectory() as d, \
            mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
            mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
            mock.patch.object(core, "_now_bj", return_value=now), \
            mock.patch.object(credits, "probe", return_value={"at": credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}), \
            mock.patch.object(core, "_call_xurl", side_effect=_fake_ai_call), \
            contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        core.main([
            "--profile", "ai", "fetch", "--mode", "search-only", "--cutoff", "2026-12-22 08:00:00",
            "--prev-cutoff", "2026-12-21 08:00:00", "--app", "demo",
            "--budget-usd", "0.15",
            "--out-dir", d, "--cache-file", str(Path(d) / "c.json"),
            "--no-seed-local", "--no-fx", "--resolve-authors", "none",
        ])
        g1b_paths = [p for p in seen_paths if "fixture_lab_a" in p]
        assert len(g1b_paths) == 1 and "max_results=30" in g1b_paths[0], g1b_paths

    print("AI BATCH 2 REGRESSIONS PASSED (uncertain summary, article partial, cross-dir dedup, g1b_labs=40)")


def _collect_regressions(core):
    import io
    credits = core.xurl_credits
    now = dt.datetime(2026, 12, 22, 8, 0, 0, tzinfo=core.TZ_BJ)
    call_log = []

    def _fake_collect_call(path, **kwargs):
        call_log.append(path)
        if core.PROFILES["ai"]["list_id"] in path or core.PROFILES["crypto"]["list_id"] in path:
            return {
                "data": [
                    {
                        "id": "91001",
                        "author_id": "7001",
                        "created_at": "2026-12-21T15:00:00Z",
                        "text": "Low engagement aggregator post",
                        "public_metrics": {"like_count": 2, "retweet_count": 0, "reply_count": 0, "bookmark_count": 1},
                    },
                    {
                        "id": "91002",
                        "author_id": "7002",
                        "created_at": "2026-12-21T16:00:00Z",
                        "text": "High signal engineering post",
                        "public_metrics": {"like_count": 120, "retweet_count": 25, "reply_count": 10, "bookmark_count": 40},
                    },
                ],
                "meta": {"result_count": 2},
            }
        return {"data": [], "meta": {"result_count": 0}}

    probe_ok = {"at": credits._utc(), "total_balance": "20.00", "prepaid_balance": "20.00", "free_balance": "0.00"}

    # 1. collect --dry-run writes neither manifest.json nor digest.md
    with tempfile.TemporaryDirectory() as d:
        cache_p = Path(d) / "authors.json"
        buf = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--cutoff", "2026-12-22 08:00:00",
                "--prev-cutoff", "2026-12-21 08:00:00", "--app", "demo",
                "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx", "--dry-run",
            ])
        assert not (Path(d) / "manifest.json").exists()
        assert not (Path(d) / "digest.md").exists()
        assert len(call_log) == 0

    # 2. Normal AI collect with XURL_APP env fallback + default fold_authors=fixture_author_a
    #    followed by --reuse-existing (0 X calls), --reuse-existing --dry-run, no-fold-authors,
    #    cutoff<=prev failure protection, and tampered snapshot fail-closed.
    with tempfile.TemporaryDirectory() as d:
        cache_p = Path(d) / "authors.json"
        cache_p.write_text(
            json.dumps({
                "7001": {"username": "fixture_author_a", "name": "Adam", "source": "users_api"},
                "7002": {"username": "OpenAIDevs", "name": "OpenAI Devs", "source": "users_api"},
            }),
            encoding="utf-8",
        )
        call_log.clear()
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"XURL_APP": "envapp"}), \
                mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(credits, "probe", return_value=probe_ok), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--mode", "list-only",
                "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 08:00:00",
                "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx", "--resolve-authors", "none",
            ])
        out_text = buf.getvalue()
        assert "=== Collect Ready (profile=ai, date=2026-12-22, reused=false) ===" in out_text, out_text
        assert "fold_authors=fixture_author_a" in out_text, out_text
        m_doc = json.loads((Path(d) / "manifest.json").read_text(encoding="utf-8"))
        assert m_doc["app"] == "envapp", m_doc["app"]
        digest_p = Path(d) / "digest.md"
        assert digest_p.exists()
        digest_txt = digest_p.read_text(encoding="utf-8")
        assert "[FOLD]" in digest_txt and "@fixture_author_a" in digest_txt, digest_txt
        assert "High signal engineering post" in digest_txt
        assert len(call_log) > 0

        # 2b. --reuse-existing --dry-run: 0 X calls, does not touch digest.md
        call_log.clear()
        digest_p.write_text("SENTINEL", encoding="utf-8")
        buf2 = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf2), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--reuse-existing", "--dry-run",
                "--cutoff", "2026-12-22 08:00:00", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx",
            ])
        assert len(call_log) == 0
        assert "Would reuse verified existing snapshot" in buf2.getvalue()
        assert digest_p.read_text(encoding="utf-8") == "SENTINEL"

        # 2c. --reuse-existing --no-fold-authors: 0 X calls, refreshes digest without [FOLD]
        call_log.clear()
        buf3 = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf3), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--reuse-existing", "--no-fold-authors",
                "--cutoff", "2026-12-22 08:00:00", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx",
            ])
        assert len(call_log) == 0
        assert "reused=true" in buf3.getvalue()
        unfolded_txt = digest_p.read_text(encoding="utf-8")
        assert "[FOLD]" not in unfolded_txt and "Low engagement aggregator post" in unfolded_txt

        # 2d. Without --reuse-existing at same cutoff: fails closed, 0 X calls, preserves digest.md
        call_log.clear()
        digest_p.write_text("PRESERVED", encoding="utf-8")
        try:
            with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                    mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                    mock.patch.object(core, "_now_bj", return_value=now), \
                    mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                core.main([
                    "--profile", "ai", "collect", "--cutoff", "2026-12-22 08:00:00",
                    "--out-dir", d, "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
                ])
            raise AssertionError("Expected SystemExit when cutoff <= previous without --reuse-existing")
        except SystemExit as exc:
            assert "Already published" in str(exc), str(exc)
        assert len(call_log) == 0
        assert digest_p.read_text(encoding="utf-8") == "PRESERVED"

        # 2e. Tampered published snapshot with --reuse-existing: fails closed, does not overwrite digest
        (Path(d) / m_doc["tweets_file"]).write_text("[]", encoding="utf-8")
        try:
            with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                    mock.patch.object(core, "_now_bj", return_value=now), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                core.main([
                    "--profile", "ai", "collect", "--reuse-existing",
                    "--cutoff", "2026-12-22 08:00:00", "--out-dir", d, "--cache-file", str(cache_p),
                    "--no-seed-local", "--no-fx",
                ])
            raise AssertionError("Expected SystemExit on tampered snapshot")
        except SystemExit as exc:
            assert "Snapshot check failed" in str(exc), str(exc)
        assert digest_p.read_text(encoding="utf-8") == "PRESERVED"

    # 3. Invalid XURL_APP env var fails closed
    try:
        with mock.patch.dict(os.environ, {"XURL_APP": "bad app name!"}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            core.main(["--profile", "crypto", "collect", "--dry-run"])
        raise AssertionError("Expected SystemExit on invalid XURL_APP")
    except SystemExit as exc:
        assert "Invalid XURL_APP" in str(exc), str(exc)

    # 4. Crypto collect with --skip-digest creates manifest without digest.md
    with tempfile.TemporaryDirectory() as d:
        cache_p = Path(d) / "authors.json"
        buf4 = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(credits, "probe", return_value=probe_ok), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf4), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "crypto", "collect", "--skip-digest",
                "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 08:00:00",
                "--app", "demo", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx", "--resolve-authors", "none",
            ])
        assert (Path(d) / "manifest.json").exists()
        assert not (Path(d) / "digest.md").exists()
        assert "Digest               : (skipped)" in buf4.getvalue()

    # 5. Input validation regressions:
    #    5a. Explicit --cutoff / --mode mismatch with --reuse-existing fails closed (0 X/credits calls)
    #    5b. --offline-only fails closed when missing (0 X/credits calls), succeeds when present (0 calls)
    #    5c. digest.md carries Run ID + Snapshot SHA256; pinned snapshot rendering stays consistent
    #    5d. --digest-out rejects reserved files/dirs BEFORE any fetch/credits call
    #    5e. CRLF raw-byte tampering caught by read_bytes() SHA-256 check
    #    5f. Explicit --app "" / --app default rejected in collect
    #    5g. BJ midnight boundary locks single cutoff/report_date
    with tempfile.TemporaryDirectory() as d:
        cache_p = Path(d) / "authors.json"
        probe_calls = []
        def _count_probe(*a, **kw):
            probe_calls.append(1)
            return probe_ok

        # 5b(i). --offline-only on empty dir fails closed with 0 X & 0 credits calls
        call_log.clear()
        probe_calls.clear()
        try:
            with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                    mock.patch.object(core, "_now_bj", return_value=now), \
                    mock.patch.object(credits, "probe", side_effect=_count_probe), \
                    mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                core.main([
                    "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                    "--out-dir", d, "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
                ])
            raise AssertionError("Expected SystemExit for --offline-only on empty dir")
        except SystemExit as exc:
            assert "No verified snapshot found" in str(exc), str(exc)
        assert len(call_log) == 0 and len(probe_calls) == 0

        # 5d. --digest-out reserved path rejected BEFORE any fetch/credits call
        for bad_out in [
            Path(d) / "manifest.json",
            Path(d) / "tweets_merged.json",
            Path(d) / "cost_ledger.jsonl",
            Path(d) / "runs" / "evil.md",
            Path(d) / "pages" / "evil.md",
            cache_p,
        ]:
            call_log.clear()
            probe_calls.clear()
            try:
                with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                        mock.patch.object(core, "_now_bj", return_value=now), \
                        mock.patch.object(credits, "probe", side_effect=_count_probe), \
                        mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    core.main([
                        "--profile", "ai", "collect", "--mode", "list-only",
                        "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 08:00:00",
                        "--app", "demo", "--out-dir", d, "--cache-file", str(cache_p),
                        "--digest-out", str(bad_out), "--no-seed-local", "--no-fx",
                    ])
                raise AssertionError(f"Expected SystemExit for reserved --digest-out {bad_out}")
            except SystemExit as exc:
                assert "Invalid --digest-out" in str(exc), str(exc)
            assert len(call_log) == 0 and len(probe_calls) == 0

        # 5f. Explicit --app "" or --app default rejected before fetch
        for bad_app in ["", "   ", "default", "bad app!"]:
            call_log.clear()
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    core.main(["--profile", "crypto", "collect", "--app", bad_app, "--dry-run"])
                raise AssertionError(f"Expected SystemExit for --app {bad_app!r}")
            except SystemExit as exc:
                assert "Invalid --app" in str(exc), str(exc)
            assert len(call_log) == 0

        # Create a real partial AI list-only snapshot at 08:00
        call_log.clear()
        buf_init = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(credits, "probe", return_value=probe_ok), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf_init), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--mode", "list-only",
                "--cutoff", "2026-12-22 08:00:00", "--prev-cutoff", "2026-12-21 08:00:00",
                "--app", "demo", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx", "--resolve-authors", "none",
            ])
        m_doc = json.loads((Path(d) / "manifest.json").read_text(encoding="utf-8"))
        digest_txt = (Path(d) / "digest.md").read_text(encoding="utf-8")
        assert f"Run ID: {m_doc['run_id']}" in digest_txt
        assert f"Snapshot SHA256: {m_doc['tweets_sha256']}" in digest_txt
        assert f"Run ID               : {m_doc['run_id']}" in buf_init.getvalue()

        # 5a. Explicit --cutoff 20:00 or --mode full conflicts with 08:00 list-only snapshot -> fail closed (0 X calls)
        for conflict_args in [
            ["--cutoff", "2026-12-22 20:00:00"],
            ["--mode", "full"],
            ["--cutoff", "2026-12-22 20:00:00", "--mode", "full"],
        ]:
            call_log.clear()
            probe_calls.clear()
            try:
                with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                        mock.patch.object(core, "_now_bj", return_value=now), \
                        mock.patch.object(credits, "probe", side_effect=_count_probe), \
                        mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    core.main([
                        "--profile", "ai", "collect", "--reuse-existing", *conflict_args,
                        "--out-dir", d, "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
                    ])
                raise AssertionError(f"Expected SystemExit for conflict {conflict_args}")
            except SystemExit as exc:
                assert "does not match requested collection parameters" in str(exc), str(exc)
            assert len(call_log) == 0 and len(probe_calls) == 0

        # 5b(ii). --offline-only with compatible --mode bot-only (alias of list-only) succeeds with 0 X calls
        call_log.clear()
        probe_calls.clear()
        (Path(d) / "digest.md").write_text("STALE DIGEST", encoding="utf-8")
        buf_off = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "_now_bj", return_value=now), \
                mock.patch.object(credits, "probe", side_effect=_count_probe), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf_off), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                "--mode", "bot-only", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx",
            ])
        assert len(call_log) == 0 and len(probe_calls) == 0
        assert "This run X requests  : 0 (reused existing snapshot)" in buf_off.getvalue()
        assert f"Run ID: {m_doc['run_id']}" in (Path(d) / "digest.md").read_text(encoding="utf-8")

        # 5e. CRLF raw-byte tampering caught by read_bytes() SHA-256 check
        snap_p = Path(d) / m_doc["tweets_file"]
        orig_bytes = snap_p.read_bytes()
        assert b"\n" in orig_bytes and b"\r\n" not in orig_bytes
        snap_p.write_bytes(orig_bytes.replace(b"\n", b"\r\n"))
        try:
            with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                    mock.patch.object(core, "_now_bj", return_value=now), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                core.main([
                    "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                    "--out-dir", d, "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
                ])
            raise AssertionError("Expected SystemExit on CRLF raw-byte tampering")
        except SystemExit as exc:
            assert "Snapshot check failed" in str(exc), str(exc)

    # 5g. BJ midnight boundary: _now_bj ticking from 23:59:55 to 00:00:05 still uses locked single date
    with tempfile.TemporaryDirectory() as d:
        cache_p = Path(d) / "authors.json"
        ticks = iter([
            dt.datetime(2026, 12, 22, 23, 59, 55, tzinfo=core.TZ_BJ),
            dt.datetime(2026, 12, 23, 0, 0, 5, tzinfo=core.TZ_BJ),
            dt.datetime(2026, 12, 23, 0, 0, 6, tzinfo=core.TZ_BJ),
        ])
        def _tick():
            return next(ticks, dt.datetime(2026, 12, 23, 0, 0, 7, tzinfo=core.TZ_BJ))
        buf_mid = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "_now_bj", side_effect=_tick), \
                mock.patch.object(credits, "probe", return_value=probe_ok), \
                mock.patch.object(core, "_call_xurl", side_effect=_fake_collect_call), \
                contextlib.redirect_stdout(buf_mid), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "crypto", "collect", "--prev-cutoff", "2026-12-21 23:59:35",
                "--app", "demo", "--out-dir", d, "--cache-file", str(cache_p),
                "--no-seed-local", "--no-fx", "--resolve-authors", "none",
            ])
        assert "date=2026-12-22" in buf_mid.getvalue()
        assert (Path(d) / "digest.md").exists()

    # 6a. --digest-out guard: case-insensitive alias, .run.lock, adjacent-date manifest, runs/*.md, non-.md rejected; external .md allowed
    with tempfile.TemporaryDirectory() as d:
        work_root = Path(d) / "work"
        out_dir = work_root / "2026-12-22"
        adj_dir = work_root / "2026-12-21"
        out_dir.mkdir(parents=True)
        adj_dir.mkdir(parents=True)
        cache_p = Path(d) / "shared_state" / "authors.json"
        tweets_p = out_dir / "tweets_merged.json"
        tweets_raw = json.dumps([
            {"id": "610", "created_at_utc": "2026-12-22T01:00:00Z", "created_at_bj": "2026-12-22 09:00:00", "window_bucket": "main", "text": "Guard test tweet", "author_id": "1001", "username": "alice", "url": "status-610", "sources": ["ai_list_main"], "public_metrics": {}},
        ], ensure_ascii=False).encode("utf-8")
        tweets_p.write_bytes(tweets_raw)
        sha6 = hashlib.sha256(tweets_raw).hexdigest()
        (out_dir / "manifest.json").write_text(json.dumps({
            "run_id": "run_6a", "profile": "ai", "report_date": "2026-12-22",
            "app": "demo", "cutoff_bj": "2026-12-22T09:00:00+08:00",
            "window_start_bj": "2026-12-21T09:00:00+08:00",
            "prev_cutoff_bj": "2026-12-21T09:00:00+08:00",
            "tweets_file": "tweets_merged.json", "tweets_sha256": sha6,
            "run_status": "complete", "merged_unique_tweets": 1,
        }), encoding="utf-8")
        (adj_dir / "manifest.json").write_text("{}", encoding="utf-8")
        bad_targets = [
            out_dir / "Manifest.json",
            out_dir / ".run.lock",
            adj_dir / "manifest.json",
            out_dir / "runs" / "x.md",
            Path(d) / "exports" / "out.txt",
        ]
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared_state" / "shared.json"), \
                mock.patch.dict(core.PROFILES["ai"], {"work_root": work_root}), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"):
            for bad in bad_targets:
                try:
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        core.main([
                            "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                            "--out-dir", str(out_dir), "--cache-file", str(cache_p),
                            "--digest-out", str(bad), "--no-seed-local", "--no-fx",
                        ])
                    raise AssertionError(f"Expected SystemExit for bad --digest-out: {bad}")
                except SystemExit as exc:
                    assert "Invalid --digest-out" in str(exc), f"{bad}: {exc}"

            ext_md = Path(d) / "exports" / "custom_digest.md"
            buf_ext = io.StringIO()
            with contextlib.redirect_stdout(buf_ext), contextlib.redirect_stderr(io.StringIO()):
                core.main([
                    "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                    "--out-dir", str(out_dir), "--cache-file", str(cache_p),
                    "--digest-out", str(ext_md), "--no-seed-local", "--no-fx",
                ])
            assert ext_md.exists(), "External .md export should succeed"
            assert "Guard test tweet" in ext_md.read_text(encoding="utf-8")

    # 6b. Legacy snapshot concurrent swap: handoff and digest.md both stay bound to verified snapshot A
    with tempfile.TemporaryDirectory() as d:
        out_dir = Path(d) / "day"
        out_dir.mkdir()
        cache_p = Path(d) / "shared_state" / "authors.json"
        tweets_a = json.dumps([
            {"id": "620", "created_at_utc": "2026-12-22T01:00:00Z", "created_at_bj": "2026-12-22 09:00:00", "window_bucket": "main", "text": "Snap A text", "author_id": "1001", "username": "alice", "url": "status-620", "sources": ["ai_list_main"], "public_metrics": {}},
        ], ensure_ascii=False).encode("utf-8")
        sha_a = hashlib.sha256(tweets_a).hexdigest()
        (out_dir / "tweets_merged.json").write_bytes(tweets_a)
        (out_dir / "manifest.json").write_text(json.dumps({
            "run_id": "run_A", "profile": "ai", "report_date": "2026-12-22",
            "app": "appA", "cutoff_bj": "2026-12-22T09:00:00+08:00",
            "window_start_bj": "2026-12-21T09:00:00+08:00",
            "prev_cutoff_bj": "2026-12-21T09:00:00+08:00",
            "tweets_file": "tweets_merged.json", "tweets_sha256": sha_a,
            "run_status": "complete", "merged_unique_tweets": 1,
        }), encoding="utf-8")

        real_cmd_summary = core.cmd_summary
        def _swap_then_summary(profile_arg, args_arg, **kwargs):
            tweets_b = json.dumps([
                {"id": "621", "created_at_utc": "2026-12-22T02:00:00Z", "created_at_bj": "2026-12-22 10:00:00", "window_bucket": "main", "text": "Snap B text", "author_id": "1002", "username": "bob", "url": "status-621", "sources": ["ai_list_main"], "public_metrics": {}},
            ], ensure_ascii=False).encode("utf-8")
            sha_b = hashlib.sha256(tweets_b).hexdigest()
            (out_dir / "tweets_merged.json").write_bytes(tweets_b)
            (out_dir / "manifest.json").write_text(json.dumps({
                "run_id": "run_B", "profile": "ai", "report_date": "2026-12-22",
                "app": "appB", "cutoff_bj": "2026-12-22T09:00:00+08:00",
                "window_start_bj": "2026-12-21T09:00:00+08:00",
                "prev_cutoff_bj": "2026-12-21T09:00:00+08:00",
                "tweets_file": "tweets_merged.json", "tweets_sha256": sha_b,
                "run_status": "complete", "merged_unique_tweets": 1,
            }), encoding="utf-8")
            return real_cmd_summary(profile_arg, args_arg, **kwargs)

        buf_swap = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared_state" / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                mock.patch.object(core, "cmd_summary", side_effect=_swap_then_summary), \
                contextlib.redirect_stdout(buf_swap), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                "--out-dir", str(out_dir), "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
            ])
        out_text = buf_swap.getvalue()
        digest_text = (out_dir / "digest.md").read_text(encoding="utf-8")
        assert "run_A" in out_text and sha_a in out_text and "run_B" not in out_text, out_text
        assert "run_A" in digest_text and sha_a in digest_text and "Snap A text" in digest_text, digest_text
        assert "run_B" not in digest_text and "Snap B text" not in digest_text, digest_text

    # 6c. Mismatched sibling runs/<run_id>_manifest.json ignored in favor of verified manifest.json
    with tempfile.TemporaryDirectory() as d:
        out_dir = Path(d) / "day"
        runs_dir = out_dir / "runs"
        runs_dir.mkdir(parents=True)
        cache_p = Path(d) / "shared_state" / "authors.json"
        tweets_raw = json.dumps([
            {"id": "630", "created_at_utc": "2026-12-22T01:00:00Z", "created_at_bj": "2026-12-22 09:00:00", "window_bucket": "main", "text": "Sibling archive text", "author_id": "1001", "username": "alice", "url": "status-630", "sources": ["ai_list_main"], "public_metrics": {}},
        ], ensure_ascii=False).encode("utf-8")
        sha_c = hashlib.sha256(tweets_raw).hexdigest()
        (runs_dir / "run_A_tweets.json").write_bytes(tweets_raw)
        (runs_dir / "run_A_manifest.json").write_text(json.dumps({
            "run_id": "SPOOFED_RUN", "profile": "ai", "report_date": "2026-12-22",
            "app": "SPOOFED_APP", "cutoff_bj": "2026-12-22T09:00:00+08:00",
            "tweets_file": "runs/run_A_tweets.json", "tweets_sha256": sha_c,
            "run_status": "complete",
        }), encoding="utf-8")
        (out_dir / "manifest.json").write_text(json.dumps({
            "run_id": "run_A", "profile": "ai", "report_date": "2026-12-22",
            "app": "appA", "cutoff_bj": "2026-12-22T09:00:00+08:00",
            "window_start_bj": "2026-12-21T09:00:00+08:00",
            "prev_cutoff_bj": "2026-12-21T09:00:00+08:00",
            "tweets_file": "runs/run_A_tweets.json", "tweets_sha256": sha_c,
            "run_status": "complete", "merged_unique_tweets": 1,
        }), encoding="utf-8")

        buf_sib = io.StringIO()
        with mock.patch.object(core, "DEFAULT_SHARED_CACHE", Path(d) / "shared_state" / "shared.json"), \
                mock.patch.object(core, "resolve_xurl_bin", return_value="offline"), \
                contextlib.redirect_stdout(buf_sib), contextlib.redirect_stderr(io.StringIO()):
            core.main([
                "--profile", "ai", "collect", "--offline-only", "--date", "2026-12-22",
                "--out-dir", str(out_dir), "--cache-file", str(cache_p), "--no-seed-local", "--no-fx",
            ])
        digest_sib = (out_dir / "digest.md").read_text(encoding="utf-8")
        assert "run_A" in digest_sib and "appA" in digest_sib and sha_c in digest_sib, digest_sib
        assert "SPOOFED_RUN" not in digest_sib and "SPOOFED_APP" not in digest_sib, digest_sib

    print("COLLECT DECOUPLE REGRESSIONS PASSED")

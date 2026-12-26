"""Isolated clean-profile B3, Box, and offline Mac round trips (v3 candidate seal + parent state)."""
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import yaml
import render_prompt
import xwire_bundle as bundle
import xwire_config as config

ROOT = Path(__file__).resolve().parents[1]
ENTRY = ROOT / "box_tools/v2/process_x_pages.py"
START = dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc)
END = START + dt.timedelta(days=1)


def tweet(n, stamp=START):
    return dict(id=str(n), author_id="101", username="Alice", text=f"tweet {n}", created_at=stamp.isoformat())


def write(file, obj):
    file.parent.mkdir(exist_ok=True, parents=True)
    file.write_text(json.dumps(obj))
    return file


def make_parent_state(
    path,
    *,
    profile="example_ai",
    environment="shadow",
    release_id="r1",
    revision=1,
    bundle_path=None,
    brief_path=None,
    effective_cutoff=None,
    report_date=None,
    sequence=1,
    contract_sha256=None,
    summary_only=False,
    active_gaps=None,
    expired_gaps=None,
    history_warnings=None,
    initial_mode=None,
):
    if revision == 0:
        state = {
            "schema_version": 1,
            "protocol_version": 3,
            "profile": profile,
            "environment": environment,
            "current_release_id": release_id,
            "revision": 0,
            "initial_mode": initial_mode or "first",
            "last_confirmed": None,
            "active_gaps": list(active_gaps or []),
            "expired_gaps": list(expired_gaps or []),
            "history_warnings": list(history_warnings or []),
            "managed_dates": {},
        }
    else:
        b_sha = None
        b_bytes = None
        b_ver = 3
        run_id = "prior_run"
        if bundle_path is not None:
            raw_b = Path(bundle_path).read_bytes()
            b_doc = json.loads(raw_b)
            b_sha = hashlib.sha256(raw_b).hexdigest()
            b_bytes = len(raw_b)
            b_ver = b_doc["bundle_version"]
            run_id = b_doc["audit"]["run_id"]
            effective_cutoff = b_doc["coverage_detail"]["effective_cutoff"] if effective_cutoff is None else effective_cutoff
            report_date = b_doc["report_date"] if report_date is None else report_date
            sequence = b_doc["audit"]["sequence"]
            contract_sha256 = b_doc["audit"]["contract_sha256"]
            if active_gaps is None and "active_gaps" in b_doc["coverage_detail"]:
                active_gaps = b_doc["coverage_detail"]["active_gaps"]
            if expired_gaps is None and "expired_gaps" in b_doc["coverage_detail"]:
                expired_gaps = b_doc["coverage_detail"]["expired_gaps"]
            if history_warnings is None and "history_warnings" in b_doc["coverage_detail"]:
                history_warnings = b_doc["coverage_detail"]["history_warnings"]
        br_sha = hashlib.sha256(Path(brief_path).read_bytes()).hexdigest() if brief_path is not None else None
        state = {
            "schema_version": 1,
            "protocol_version": 3,
            "profile": profile,
            "environment": environment,
            "current_release_id": release_id,
            "revision": revision,
            "last_confirmed": {
                "run_id": run_id,
                "report_date": report_date or "2026-12-25",
                "sequence": sequence,
                "effective_cutoff": effective_cutoff,
                "contract_sha256": contract_sha256,
                "bundle_version": None if summary_only else b_ver,
                "bundle_sha256": None if summary_only else b_sha,
                "brief_sha256": None if summary_only else br_sha,
                "summary_only": summary_only,
            },
            "active_gaps": list(active_gaps or []),
            "expired_gaps": list(expired_gaps or []),
            "history_warnings": list(history_warnings or []),
            "managed_dates": (
                {
                    report_date: {
                        "delivery_id": f"del_{run_id}",
                        "run_id": run_id,
                        "bundle_version": b_ver,
                        "bundle_sha256": b_sha,
                        "bundle_bytes": b_bytes,
                        "brief_sha256": br_sha,
                        "brief_bytes": len(Path(brief_path).read_bytes()) if brief_path else 0,
                        "received_confirmed": True,
                        "pack_delivery_confirmed": True,
                        "wiki_delivery_confirmed": False,
                        "chat_delivery_confirmed": False,
                        "expired": False,
                    }
                }
                if (bundle_path is not None and not summary_only and report_date)
                else {}
            ),
        }
    state["data_parent_identity"] = {
        "revision": state["revision"],
        "data_state_sha256": bundle.compute_data_state_sha256(state),
    }
    return write(path, state)


class V2Box(unittest.TestCase):
    def setup_box(self, hot=False, hourly=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(tmp.name).resolve()
        root.chmod(0o700)
        raw = yaml.safe_load((ROOT / "profiles/example.yaml").read_text())
        box = raw["grok_box"]
        for dep in box["runtime_deps"]:
            dep["box_target_path"] = dep["box_target_path"].replace(box["box_workdir"], str(root))
        box["box_workdir"] = str(root)
        box["collection_policy"]["require_hourly_reconciliation"] = hourly
        group = box["search_groups"][0]
        group.update(id="main_search", when="always", extra_order="recency")
        self.query = group["query"]
        if hot:
            box["search_groups"] = []
            box["collection_policy"].update(strategy="list_first_hotspot_followup", hotspot_followup_only=True,
                                             hotspot_kind="exhaustive", hotspot_order="recency")
        self.raw = raw
        self.cfg = config.load_profile(profile_file=write(root / "fixture.yaml", raw))
        result = render_prompt.render_profile(self.cfg, out_dir=root / "rendered")
        self.m = m = result["manifest"]
        self.release_dir = Path(m["collection_contract"]["release_dir"])
        self.manifest = Path(m["manifest_box_target_path"])
        pub = render_prompt.publish_release(self.cfg, release_out_dir=root / "published")
        launch = [sys.executable, "-I", "-B", str(ROOT / "box_tools/v2/bootstrap.py"),
                  "--machine-id", box["mac_machine_id"], "--profile", self.cfg["profile"],
                  "--expected-bootstrap-sha256", pub["bootstrap_sha256"], "--box-workdir", str(root)]
        subprocess.run([*launch, "--index-source", pub["index_path"], "--staging-dir", pub["release_stage_dir"]],
                       capture_output=True, check=True)
        self.launch = [*launch, "--offline", "--exec-process"]
        self.base = root / "shadow/example_ai"
        self.brief = root / "brief.md"
        self.brief.write_text("")
        self.new("sample")

    def new(self, name, prev="first", *, parent_state=None, parent_bundle=None, parent_brief=None,
            start=START, end=END):
        self.work = self.base / "runs" / name
        subprocess.run([*self.launch, "init-run", "--manifest", str(self.manifest), "--profile", "example_ai",
                        "--run-id", name], capture_output=True, check=True)
        self.state = self.base / "state" / name
        self.cand_dir = self.base / "candidates" / name
        self.out = self.cand_dir / "bundle.json"
        self.opts = ["--manifest", str(self.manifest), "--profile", "example_ai", "--run-id", name,
                     "--start", start.isoformat(), "--end", end.isoformat(), "--prev-cutoff", prev]
        if prev == "first" and parent_state is None:
            parent_state = make_parent_state(self.root / "initial.json", revision=0)
        if parent_state is not None:
            self.opts.extend(["--parent-state", str(parent_state)])
        if parent_bundle is not None:
            self.opts.extend(["--parent-bundle", str(parent_bundle)])
        if parent_brief is not None:
            self.opts.extend(["--parent-brief", str(parent_brief)])

    def page(self, folder, rows, start=START, end=END, num=1, **meta):
        file = self.work / folder / f"{start:%Y%m%dT%H%M%SZ}_{end:%Y%m%dT%H%M%SZ}_p{num}.json"
        return write(file, dict(meta=dict(result_count=len(rows), start_time=start.isoformat(),
                                          end_time=end.isoformat(), **meta), data=rows))

    def invoke(self, action, ok=True, extra=()):
        cmd = [*self.launch, action, *self.opts]
        if action == "seal":
            cmd.extend(["--brief", str(self.brief)])
        if action == "verify":
            cmd = [sys.executable, "-I", "-B", str(ENTRY), action, str(self.out)]
        result = subprocess.run([*cmd, *extra], text=True, capture_output=True)
        self.assertEqual(result.returncode == 0, ok, result.stderr + result.stdout[:300])
        return json.loads(result.stdout) if result.stdout else None

    def test_empty_registered_ids_seal_as_partial(self):
        self.setup_box()
        self.page("list", [])
        self.page("site/main_search", [])
        write(self.work / "tasks.json", dict(by_ids=["42"]))
        self.invoke("preview")
        write(self.work / "by_ids/b1_p1.json", dict(meta=dict(result_count=0), data=[]))
        detail = self.invoke("preview")
        self.assertEqual(detail["tasks"][-1]["missing_ids"], ["42"])
        self.invoke("seal")
        self.assertEqual(json.loads(self.out.read_bytes())["run_status"], "partial")
        self.invoke("verify")

    def test_slice_hole_does_not_hide_unfinished_page_chain(self):
        self.setup_box()
        a, b = START + dt.timedelta(hours=8), START + dt.timedelta(hours=16)
        self.page("list", [tweet(1, START)], START, a, next_token="more")
        self.page("list", [], b, END)
        self.page("site/main_search", [])
        detail = self.invoke("preview")
        self.assertEqual([g["interval"] for g in detail["active_gaps"]],
                         [[START.isoformat(), b.isoformat()]])
        self.invoke("seal")

    def test_controls_and_tampering(self):
        self.setup_box()
        self.invoke("preview", False)
        self.invoke("seal", False)
        self.invoke("--export-bundle", False)
        path = self.page("list", [])
        write(path, {"data": []})
        self.invoke("preview", False)
        # Fresh run with valid empty list + wrong search query -> partial, and overwriting frozen page fails
        self.new("bad_search")
        self.page("list", [])
        self.assertEqual(self.invoke("preview")["plan_status"], "partial")
        self.page("site/main_search", [], query="wrong")
        self.assertEqual(self.invoke("preview")["plan_status"], "partial")
        # Overwriting an already-frozen page must be rejected (append-only invariant)
        self.page("site/main_search", [], query=self.query)
        self.invoke("preview", False)
        # Clean run with matching query -> met -> seal candidate
        self.new("clean_empty")
        self.page("list", [])
        self.page("site/main_search", [], query=self.query)
        self.invoke("seal", False)
        detail = self.invoke("preview")
        self.assertEqual(detail["plan_status"], "met")
        self.assertTrue(detail["list_explicit_empty"])
        self.assertTrue(Path(detail["digest_path"]).is_file())
        self.assertTrue(Path(detail["summary_path"]).is_file())
        self.assertTrue(Path(detail["current_path"]).is_file())
        sealed = self.invoke("seal")
        self.assertFalse(sealed["idempotent"])
        self.assertEqual(json.loads(self.out.read_bytes())["run_status"], "empty")
        self.assertEqual(json.loads(self.out.read_bytes())["bundle_version"], 3)
        # Idempotent re-seal with identical brief succeeds; different brief fails closed
        self.assertTrue(self.invoke("seal")["idempotent"])
        self.brief.write_text("changed brief")
        self.invoke("seal", False)
        self.brief.write_text("")
        # Continuation requires confirmed parent state
        pstate = make_parent_state(
            self.root / "pstate_empty.json",
            bundle_path=self.out,
            brief_path=self.cand_dir / "brief.md",
        )
        self.new("again", END.isoformat(), parent_state=pstate,
                 parent_bundle=self.out, parent_brief=self.cand_dir / "brief.md")
        self.page("list", [])
        self.invoke("preview")
        self.invoke("seal", False)
        self.page("list", [tweet(5)])
        self.invoke("preview", False)
        self.assertFalse(self.out.exists())
        (self.release_dir / "trusted.sha256").unlink()
        self.invoke("preview", False)
        self.m["collection_contract"]["hourly"] = True
        pf = render_prompt.verify_box_preflight(self.m, lambda p: Path(p).read_bytes(), expected_profile=self.cfg)
        self.assertFalse(pf["ok"])
        for k, v in (("connector", "paid"), ("max_items_per_page", True), ("strategy", "other")):
            policy = self.raw["grok_box"]["collection_policy"]
            old, policy[k] = policy[k], v
            with self.assertRaises(config.ConfigError):
                config.load_profile(profile_file=write(self.root / "bad.yaml", self.raw))
            policy[k] = old

    def test_gap_sample_receipt_and_replay(self):
        self.setup_box(hourly=True)
        prev = START - dt.timedelta(minutes=95)
        earlier = prev - dt.timedelta(days=1)
        self.new("parent", start=earlier, end=prev)
        self.page("list", [], earlier, prev)
        self.invoke("preview")
        self.invoke("seal")
        pstate = make_parent_state(self.root / "pstate_gap.json", bundle_path=self.out,
                                   brief_path=self.cand_dir / "brief.md")
        self.new("gap_run", prev.isoformat(), parent_state=pstate,
                 parent_bundle=self.out, parent_brief=self.cand_dir / "brief.md")
        self.page("list", [tweet(i) for i in range(1, 21)], next_token="secret")
        self.page("list", [tweet(i) for i in range(21, 32)], num=2, pagination_token="secret")
        self.page("gap", [tweet(32, prev), tweet(33, prev)], prev, START)
        self.page("site/main_search", [tweet(1)], next_token="tail-token")
        self.assertEqual(self.invoke("preview")["plan_status"], "partial")
        for label, a, b, n in [("list", START, END, 31), ("gap", prev, START, 2)]:
            buckets = []
            s = a
            while s < b:
                e = min(s.replace(minute=0) + dt.timedelta(hours=1), b)
                buckets.append(dict(start=s.isoformat(), end=e.isoformat(), tweet_count=n if s == a else 0))
                s = e
            self.page("counts/" + label, buckets, a, b)
        write(self.work / "tasks.json", dict(by_ids=["34", "35"]))
        self.assertEqual(self.invoke("preview")["plan_status"], "partial")
        write(self.work / "by_ids/b_p1.json", dict(data=[tweet(i, prev) for i in (34, 35)]))
        detail = self.invoke("preview")
        self.assertEqual(detail["plan_status"], "met")
        self.assertEqual((detail["main_count"], detail["evidence_count"]), (31, 4))
        self.brief.write_text("https://x.com/bob/status/34")
        self.invoke("seal", False)
        self.assertFalse(self.out.exists())
        links = "\n".join(f"https://x.com/ALICE/status/{i}" for i in [*range(1, 36), 1])
        self.brief.write_text(links)
        result = self.invoke("seal")
        self.assertEqual((result["unique_status_ids"], result["total_status_links"]), (35, 36))
        self.assertNotIn("secret", self.out.read_text())
        self.assertEqual(json.loads(self.out.read_text())["run_status"], "partial")
        self.assertIsNone(self.invoke("verify")["citations_verified"])
        args = ["--brief", str(self.brief)]
        self.assertTrue(self.invoke("verify", extra=args)["brief_hash_match"])
        self.brief.write_text(links + "\nother text")
        replay = self.invoke("verify", extra=args)
        self.assertEqual((replay["brief_hash_match"], replay["citations_verified"]), (False, True))
        for url in ("x.com/i/status/1", "x.com/alice/status/500", "bad.com/alice/status/1", "x.com/bob/status/1"):
            self.brief.write_text(links + "\nhttps://" + url)
            self.assertFalse(self.invoke("verify", False, args)["citations_verified"])
        doc = json.loads(self.out.read_text())
        doc["evidence_tweets"].pop()
        self.out.chmod(0o600)
        write(self.out, doc)
        self.invoke("verify", False)

    def test_hotspot_and_pagination(self):
        self.setup_box(hot=True)
        for n in range(3):
            self.page("list", [tweet(i) for i in range(1 + n * 21, min(63, 22 + n * 21))], num=n + 1,
                      **({"next_token": str(n + 1)} if n < 2 else {}))
        self.invoke("preview")
        self.invoke("seal", False)
        d = dict(hotspots=dict(hot_1=dict(event="launch", query="abc")), reason="one event")
        write(self.work / "tasks.json", d)
        self.invoke("preview")
        self.page("site/hot_1", [tweet(1)], next_token="later")
        self.assertEqual(self.invoke("preview")["plan_status"], "partial")
        self.page("site/hot_1", [tweet(2)], num=2, pagination_token="later")
        write(self.work / "tasks.json", {})
        self.invoke("preview", False)
        write(self.work / "tasks.json", d)
        self.assertEqual(self.invoke("preview")["plan_status"], "met")
        self.brief.write_text("\n".join(f"https://x.com/alice/status/{i}" for i in [*range(1, 63), *range(1, 30)]))
        result = self.invoke("seal")
        self.assertEqual((result["unique_status_ids"], result["total_status_links"]), (62, 91))
        # Separate run verifies bad pagination_token stays partial
        pstate = make_parent_state(self.root / "pstate_hot.json", bundle_path=self.out,
                                   brief_path=self.cand_dir / "brief.md")
        self.new("hot_bad_cursor", END.isoformat(), parent_state=pstate,
                 parent_bundle=self.out, parent_brief=self.cand_dir / "brief.md")
        self.page("list", [tweet(1)])
        write(self.work / "tasks.json", d)
        self.invoke("preview")
        self.page("site/hot_1", [tweet(1)], next_token="later")
        self.page("site/hot_1", [tweet(2)], num=2, pagination_token="wrong")
        detail_bad = self.invoke("preview")
        self.assertEqual(detail_bad["plan_status"], "partial")
        self.assertIn("cursor_mismatch", detail_bad["tasks"][1]["reasons"])

    def test_clipping_missing_middle_conflict_and_symlink(self):
        self.setup_box()
        self.page("list", [tweet(1)], end=START + dt.timedelta(hours=1))
        self.page("list", [], start=END - dt.timedelta(hours=1))
        site = self.page("site/main_search", [tweet(1)])
        d = dict(adjustments={str(site.relative_to(self.work)): dict(end_time=(END - dt.timedelta(seconds=29)).isoformat())})
        write(self.work / "tasks.json", d)
        detail = self.invoke("preview")
        self.assertIn("slice_gap", detail["tasks"][0]["reasons"])
        self.assertEqual(detail["tasks"][1]["uncovered"][0][0], (END - dt.timedelta(seconds=29)).isoformat())
        # Conflicting author in a fresh run fails preview
        self.new("conflict_author")
        self.page("list", [tweet(1)])
        self.page("site/main_search", [dict(tweet(1), username="bob")])
        self.invoke("preview", False)
        # Symlink input in a fresh run fails preview
        self.new("symlink_input")
        self.page("list", [tweet(1)])
        bad_site = self.work / "site/main_search" / f"{START:%Y%m%dT%H%M%SZ}_{END:%Y%m%dT%H%M%SZ}_p1.json"
        bad_site.parent.mkdir(parents=True, exist_ok=True)
        bad_site.symlink_to(self.manifest)
        self.invoke("preview", False)

    def test_filtered_items_punct_links_verify_profile_and_sameday_shift(self):
        self.setup_box()
        new_start = START + dt.timedelta(hours=1)
        new_end = END + dt.timedelta(hours=1)
        reply = dict(tweet(99, new_start), referenced_tweets=[{"type": "replied_to", "id": "1"}])
        out_of_win = tweet(98, START - dt.timedelta(seconds=1))
        self.page("list", [tweet(1, new_start), tweet(4, START), reply, out_of_win])
        self.page("site/main_search", [reply])
        detail = self.invoke("preview")
        self.assertTrue(detail["tasks"][0]["met"])
        self.assertFalse(detail["tasks"][1]["met"])
        self.assertIn("no_valid_content", detail["tasks"][1]["reasons"])
        # Fresh run with valid site/main_search + null optional fields + in-window by_ids tweet at START
        self.new("valid_filtered")
        self.page("list", [tweet(1, new_start), tweet(4, START), reply, out_of_win])
        self.page("site/main_search", [dict(tweet(2, new_start), author=None, note_tweet=None)])
        write(self.work / "tasks.json", dict(by_ids=["4"]))
        self.invoke("preview")
        write(self.work / "by_ids/b_p1.json", dict(data=[tweet(4, START)]))
        self.assertEqual(self.invoke("preview")["plan_status"], "met")
        self.brief.write_text("接口 GET /api/v1/status 正常；详见“https://x.com/alice/status/1”与 https://x.com/alice/status/2：完")
        self.invoke("seal")
        first_bundle, first_brief = self.out, self.cand_dir / "brief.md"
        self.invoke("verify", False, extra=["--manifest", str(self.manifest), "--profile", "wrong_profile"])
        self.assertTrue(self.invoke("verify", True, extra=["--manifest", str(self.manifest),
                                                           "--profile", "example_ai", "--brief", str(self.brief)])["citations_verified"])
        # Same-day cutoff shift via confirmed parent state
        pstate1 = make_parent_state(self.root / "pstate_shift1.json", bundle_path=first_bundle, brief_path=first_brief)
        self.new("shift", END.isoformat(), parent_state=pstate1, parent_bundle=first_bundle,
                 parent_brief=first_brief, start=new_start, end=new_end)
        self.page("list", [tweet(1, new_start), tweet(3, new_start)], start=new_start, end=new_end)
        self.page("site/main_search", [tweet(2, new_start)], start=new_start, end=new_end)
        write(self.work / "tasks.json", dict(by_ids=["4"]))
        self.invoke("preview")
        write(self.work / "by_ids/b_p1.json", dict(data=[tweet(4, START)]))
        self.assertEqual(self.invoke("preview")["plan_status"], "met")
        self.brief.write_text("https://x.com/alice/status/1\nhttps://x.com/alice/status/2\nhttps://x.com/alice/status/3\nhttps://x.com/alice/status/4")
        self.invoke("seal")
        shift_bundle, shift_brief = self.out, self.cand_dir / "brief.md"

        doc = json.loads(shift_bundle.read_bytes())
        moved = next(r for r in doc["evidence_tweets"] if r["id"] == "4")
        self.assertEqual(set(moved["sources"]), {"by_ids", "list"})
        self.assertNotIn("4", doc["coverage_detail"]["tasks"][0]["ids"])
        # Installed Box layout supports bootstrapped verify on both bundle.json and candidate.json
        for target_f in (shift_bundle, self.cand_dir / "candidate.json"):
            installed = subprocess.run([*self.launch, "verify", str(target_f),
                                        "--manifest", str(self.manifest), "--brief", str(self.brief)],
                                       text=True, capture_output=True)
            self.assertEqual(installed.returncode, 0, installed.stderr + installed.stdout)
            self.assertTrue(json.loads(installed.stdout)["citations_verified"])
        # Appending a second batch of by_ids after the first batch is fetched must preview cleanly
        pstate2 = make_parent_state(self.root / "pstate_shift2.json", revision=2,
                                    bundle_path=shift_bundle, brief_path=shift_brief)
        self.new("two_batch_byids", new_end.isoformat(), parent_state=pstate2, parent_bundle=shift_bundle,
                 parent_brief=shift_brief, start=new_start, end=new_end)
        self.page("list", [tweet(1, new_start)], start=new_start, end=new_end)
        self.page("site/main_search", [tweet(2, new_start)], start=new_start, end=new_end)
        write(self.work / "tasks.json", dict(by_ids=["4"]))
        self.invoke("preview")
        write(self.work / "by_ids/b1_p1.json", dict(data=[tweet(4, START)]))
        self.assertEqual(self.invoke("preview")["plan_status"], "met")
        write(self.work / "by_ids/b2_p1.json", dict(data=[tweet(5, START)]))
        self.invoke("preview", False)
        (self.work / "by_ids/b2_p1.json").unlink()
        write(self.work / "tasks.json", dict(by_ids=["4", "5"]))
        detail = self.invoke("preview")
        self.assertEqual(detail["plan_status"], "partial")
        write(self.work / "by_ids/b2_p1.json", dict(data=[tweet(5, START)]))
        self.assertEqual(self.invoke("preview")["plan_status"], "met")
        # A self-consistent copy of another runtime is not trusted for offline execution.
        dep = next(d for d in self.m["runtime_deps"] if d["name"] == "check_links")
        other = Path(dep["box_target_path"])
        for target in (other, self.manifest, self.release_dir / "trusted.sha256"):
            target.chmod(0o600)
        other.write_bytes(other.read_bytes() + b"\n# different build")
        dep["sha256"] = hashlib.sha256(other.read_bytes()).hexdigest()
        write(self.manifest, self.m)
        (self.release_dir / "trusted.sha256").write_text(hashlib.sha256(self.manifest.read_bytes()).hexdigest())
        self.invoke("verify", False, extra=["--manifest", str(self.manifest)])

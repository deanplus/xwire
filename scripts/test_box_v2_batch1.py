"""Batch 1 acceptance & fault-injection tests: ext4 workdir, trusted bootstrap, atomic preview, crash recovery."""
from __future__ import annotations

import datetime as dt
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml
import render_prompt
import xwire_config as config

ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ROOT / "box_tools/v2/bootstrap.py"
PROCESS = ROOT / "box_tools/v2/process_x_pages.py"
START = dt.datetime(2026, 12, 25, tzinfo=dt.timezone.utc)
END = START + dt.timedelta(days=1)


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tweet(n: int, stamp: dt.datetime = START) -> dict:
    return dict(id=str(n), author_id="101", username="Alice", text=f"tweet {n}", created_at=stamp.isoformat())


def _write_json(path: Path, obj: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path


def _make_profile(root: Path, *, layout: str = "ai", release_id: str = "r1") -> dict:
    raw = yaml.safe_load((ROOT / "profiles/example.yaml").read_text(encoding="utf-8"))
    box = raw["grok_box"]
    old_wd = box["box_workdir"]
    box["box_workdir"] = str(root)
    box["release_id"] = release_id
    box["environment"] = "shadow"
    if layout == "crypto":
        raw["profile"] = "example_crypto"
        box["box_prompt_filename"] = "grok-bot-example_crypto.md"
        box["search_groups"] = []
        box["collection_policy"].update(
            strategy="list_first_hotspot_followup",
            hotspot_followup_only=True,
            require_hourly_reconciliation=False,
            hotspot_kind="exhaustive",
            hotspot_order="recency",
        )
        for dep in box["runtime_deps"]:
            dep["box_target_path"] = f"{root}/releases/{release_id}/tools/{dep['name']}.py"
    else:
        for dep in box["runtime_deps"]:
            rel_tail = dep["box_target_path"].replace(f"{old_wd}/releases/r1/", "")
            dep["box_target_path"] = f"{root}/releases/{release_id}/{rel_tail}"
        box["search_groups"][0].update(id="main_search", when="always", extra_order="recency")
        box["collection_policy"]["require_hourly_reconciliation"] = False
    return raw


class TestBatch1StorageAndBootstrap(unittest.TestCase):
    def _setup_published_box(self, *, layout: str = "ai", release_id: str = "r1"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        box_workdir = base / "box_root"
        pub_dir = base / "mac_release"
        raw = _make_profile(box_workdir, layout=layout, release_id=release_id)
        prof_file = _write_json(base / "profile.yaml", raw)
        cfg = config.load_profile(profile_file=prof_file)
        pub = render_prompt.publish_release(cfg, release_out_dir=pub_dir)
        return base, box_workdir, pub_dir, cfg, pub

    def _run_pinned_bootstrap(self, bootstrap_path: Path, expected_sha: str, args: list[str], *, cwd: Path | None = None):
        # Single-process stdlib isolated pin check -> exec(compile(raw)) with python3 -I -B
        oneliner = (
            "import hashlib,os,sys;"
            "p,h=sys.argv[1],sys.argv[2];"
            "fd=os.open(p,os.O_RDONLY|getattr(os,'O_NOFOLLOW',0));"
            "raw=os.fdopen(fd,'rb').read();"
            "assert hashlib.sha256(raw).hexdigest()==h,'bootstrap pin mismatch';"
            "sys.argv=[p]+sys.argv[3:];"
            "exec(compile(raw,p,'exec'),{'__name__':'__main__','__file__':p})"
        )
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", oneliner, str(bootstrap_path), expected_sha, *args],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
        )

    def test_config_rejects_fuse_store_and_preserves_both_layouts(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            # Reject /cursor/stores in v2
            bad = _make_profile(Path("/cursor/stores/store-123/crypto-daily"), layout="crypto")
            with self.assertRaises(config.ConfigError):
                config.load_profile(profile_file=_write_json(base / "bad_store.yaml", bad))
            # Reject unauthorized environment
            bad_env = _make_profile(base / "w1", layout="ai")
            bad_env["grok_box"]["environment"] = "staging"
            with self.assertRaises(config.ConfigError):
                config.load_profile(profile_file=_write_json(base / "bad_env.yaml", bad_env))
            # Accept prod environment end-to-end (publish + pinned bootstrap + init-run under prod/<profile>)
            prod_wd = base / "prod_wd"
            prod_wd.mkdir(mode=0o700)
            prod_raw = _make_profile(prod_wd, layout="ai")
            prod_raw["grok_box"]["environment"] = "prod"
            prod_cfg = config.load_profile(profile_file=_write_json(base / "prod.yaml", prod_raw))
            prod_pub = render_prompt.publish_release(prod_cfg, release_out_dir=base / "prod_pub")
            self.assertEqual(prod_pub["index"]["authorized_state"], "prod_direct")
            prod_res = self._run_pinned_bootstrap(
                Path(prod_pub["bootstrap_path"]),
                prod_pub["bootstrap_sha256"],
                ["--machine-id", prod_cfg["grok_box"]["mac_machine_id"],
                 "--profile", prod_cfg["profile"],
                 "--environment", "prod",
                 "--expected-bootstrap-sha256", prod_pub["bootstrap_sha256"],
                 "--box-workdir", str(prod_wd),
                 "--index-source", prod_pub["index_path"],
                 "--staging-dir", prod_pub["release_stage_dir"],
                 "--exec-process", "init-run", "--manifest", prod_cfg["grok_box"]["manifest_box_target_path"],
                 "--profile", prod_cfg["profile"], "--run-id", "prod_smoke_1"],
            )
            self.assertEqual(prod_res.returncode, 0, prod_res.stderr + prod_res.stdout)
            self.assertTrue((prod_wd / "prod" / prod_cfg["profile"] / "runs" / "prod_smoke_1").is_dir())
            # Changing release_id or workdir changes contract_sha256
            cfg1 = config.load_profile(profile_file=_write_json(base / "p1.yaml", _make_profile(base / "w1", release_id="r1")))
            cfg2 = config.load_profile(profile_file=_write_json(base / "p2.yaml", _make_profile(base / "w1", release_id="r2")))
            cfg3 = config.load_profile(profile_file=_write_json(base / "p3.yaml", _make_profile(base / "w2", release_id="r1")))
            r1 = render_prompt.render_profile(cfg1, out_dir=base / "o1")["manifest"]
            r2 = render_prompt.render_profile(cfg2, out_dir=base / "o2")["manifest"]
            r3 = render_prompt.render_profile(cfg3, out_dir=base / "o3")["manifest"]
            self.assertEqual(len({r1["contract_sha256"], r2["contract_sha256"], r3["contract_sha256"]}), 3)

            # Both AI (scripts+tools) and Crypto (tools-only) layouts publish and preflight cleanly
            for layout in ("ai", "crypto"):
                bdir, bwd, pdir, cfg, pub = self._setup_published_box(layout=layout)
                res = self._run_pinned_bootstrap(
                    Path(pub["bootstrap_path"]),
                    pub["bootstrap_sha256"],
                    [
                        "--machine-id", cfg["grok_box"]["mac_machine_id"],
                        "--profile", cfg["profile"],
                        "--environment", "shadow",
                        "--box-workdir", str(bwd),
                        "--index-source", pub["index_path"],
                        "--staging-dir", pub["release_stage_dir"],
                        "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
                    ],
                )
                self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
                info = json.loads(res.stdout)
                self.assertTrue(info["installed_new"])
                self.assertEqual(stat.S_IMODE(os.lstat(bwd).st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(os.lstat(bwd / "control").st_mode), 0o700)
                self.assertTrue((bwd / "control" / "profile.lock").is_file())
                # Preflight with --box-root against the installed Box directory succeeds
                pf_cmd = subprocess.run(
                    [
                        sys.executable, str(ROOT / "scripts/render_prompt.py"),
                        "--profile-file", str(bdir / "profile.yaml"),
                        "--verify-preflight", info["manifest_path"],
                        "--box-root", str(bwd),
                    ],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(pf_cmd.returncode, 0, pf_cmd.stderr + pf_cmd.stdout)
                self.assertTrue(json.loads(pf_cmd.stdout)["ok"])

    def test_direct_install_and_same_id_update(self):
        for layout in ("ai", "crypto"):
            with self.subTest(layout=layout), tempfile.TemporaryDirectory() as td:
                base = Path(td).resolve()
                wd = base / "box"
                wd.mkdir(mode=0o700)
                (wd / "control").mkdir(mode=0o700)
                lock = wd / "control/profile.lock"
                lock.touch(mode=0o600)
                raw = _make_profile(wd, layout=layout)
                raw["grok_box"]["environment"] = "prod"
                manifest = wd / f"releases/r1/manifest-{raw['profile']}.json"
                release = manifest.parent
                entry = release / ("scripts" if layout == "ai" else "tools") / "process_x_pages.py"
                pin = release / "trusted.sha256"

                def run(action, *args, ok=True):
                    result = subprocess.run([sys.executable, "-I", "-B", str(entry), action,
                                             "--manifest", str(manifest), "--profile", raw["profile"], *args],
                                            text=True, capture_output=True)
                    self.assertEqual(result.returncode == 0, ok, result.stderr)
                    return json.loads(result.stdout) if ok else result.stderr

                for version in ("first", "updated"):
                    raw["grok_box"]["editorial"]["audience"] = version
                    cfg = config.load_profile(profile_file=_write_json(base / "profile.yaml", raw))
                    pub = render_prompt.publish_release(cfg, release_out_dir=base / version)
                    staged = shutil.copytree(pub["release_stage_dir"], release.with_name("new"))
                    expected = hashlib.sha256((staged / manifest.name).read_bytes()).hexdigest()
                    if release.exists():
                        old = pin.read_text()
                        self.assertNotEqual(expected, old)
                        release.rename(release.with_name("previous"))
                        (staged / "trusted.sha256").write_text(old)
                        (staged / "trusted.sha256").chmod(0o400)
                    staged.rename(release)
                    args = ["--run-id", version]
                    # No trust on first use, and a stale pin cannot authorize new bytes.
                    run("init-run", *args, ok=False)
                    pin.unlink(missing_ok=True)
                    pin.write_text(expected)
                    pin.chmod(0o400)
                    with lock.open("r+") as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX)
                        self.assertIn("busy", run("init-run", *args, ok=False))
                    run("init-run", *args)
                    filename = f"{START:%Y%m%dT%H%M%SZ}_{END:%Y%m%dT%H%M%SZ}_p1.json"
                    page = _write_json(base / "page.json", dict(data=[_tweet(1)], meta=dict(
                        result_count=1, start_time=START.isoformat(), end_time=END.isoformat())))
                    run("stage-page", *args, "--relpath", "list/" + filename, "--source", str(page))
                    if layout == "crypto":
                        tasks = _write_json(base / "tasks.json", {"reason": "no hotspots in fixture"})
                        run("stage-page", *args, "--relpath", "tasks.json", "--source", str(tasks))
                    else:
                        run("stage-page", *args, "--relpath", "site/main_search/" + filename, "--source", str(page))
                    args += ["--start", START.isoformat(), "--end", END.isoformat(), "--prev-cutoff", "first"]
                    self.assertEqual(run("preview", *args)["plan_status"], "met")
                    br = base / "brief.md"
                    br.write_text("https://x.com/Alice/status/1")
                    sealed = run("seal", *args, "--brief", str(br))
                    self.assertTrue(run("verify", sealed["bundle_path"], "--brief", str(br))["citations_verified"])

                (release / "tools/check_links.py").write_text("# tampered")
                self.assertIn("drift", run("init-run", "--run-id", "tampered", ok=False))
                lock.unlink()
                self.assertIn("profile.lock", run("init-run", "--run-id", "missing", ok=False))
                self.assertFalse(lock.exists())

    def test_shared_publish_directory(self):
        base, _, published, cfg, first = self._setup_published_box()
        crypto = config.load_profile(profile_file=_write_json(
            base / "crypto.yaml", _make_profile(base / "crypto", layout="crypto")))
        second = render_prompt.publish_release(crypto, release_out_dir=published)
        self.assertNotEqual(first["release_stage_dir"], second["release_stage_dir"])
        self.assertEqual(render_prompt.publish_release(cfg, release_out_dir=published)["index"], first["index"])
        (Path(first["release_stage_dir"]) / "extra.py").touch()
        with self.assertRaises(render_prompt.RenderError):
            render_prompt.publish_release(cfg, release_out_dir=published)

    def test_bootstrap_isolation_pin_shadow_pyc_drift_offline_and_index_race(self):
        base, bwd, pdir, cfg, pub = self._setup_published_box(layout="ai")
        b_args = [
            "--machine-id", cfg["grok_box"]["mac_machine_id"],
            "--profile", cfg["profile"],
            "--environment", "shadow",
            "--box-workdir", str(bwd),
            "--index-source", pub["index_path"],
            "--staging-dir", pub["release_stage_dir"],
            "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
        ]

        wrong_machine = list(b_args)
        wrong_machine[1] = "wrong"
        mismatch = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], wrong_machine)
        self.assertIn("machine mismatch", mismatch.stderr)
        self.assertFalse((bwd / "control/trusted.json").exists())

        # 1) Launching bootstrap without -I -B must fail closed
        non_iso = subprocess.run([sys.executable, pub["bootstrap_path"], *b_args], capture_output=True, text=True)
        self.assertNotEqual(non_iso.returncode, 0)
        self.assertIn("-I -B", non_iso.stderr)

        # 2) Blank Box offline mode must fail closed
        off_blank = self._run_pinned_bootstrap(
            Path(pub["bootstrap_path"]),
            pub["bootstrap_sha256"],
            [
                "--machine-id", cfg["grok_box"]["mac_machine_id"],
                "--profile", cfg["profile"],
                "--environment", "shadow",
                "--box-workdir", str(bwd),
                "--offline",
                "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
            ],
        )
        self.assertNotEqual(off_blank.returncode, 0)
        self.assertIn("blank Box", off_blank.stderr)

        # 3) Wrong bootstrap pin fails BEFORE executing bootstrap
        wrong_pin = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), "0" * 64, b_args)
        self.assertNotEqual(wrong_pin.returncode, 0)
        self.assertFalse((bwd / "releases" / "r1").exists())

        # 4) Same-name shadowing modules in cwd (json.py / hashlib.py / xwire_bundle.py) NEVER execute under -I -B
        poison_cwd = base / "poison_cwd"
        poison_cwd.mkdir()
        marker = base / "shadow_ran.txt"
        for mod_name in ("json.py", "hashlib.py", "xwire_bundle.py"):
            (poison_cwd / mod_name).write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('PWNED')\n", encoding="utf-8"
            )
        ok_res = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], b_args, cwd=poison_cwd)
        self.assertEqual(ok_res.returncode, 0, ok_res.stderr + ok_res.stdout)
        self.assertFalse(marker.exists(), "shadowed module in cwd executed!")

        # 5) Offline mode succeeds on verified installed Box (offline_candidate_only=True)
        off_ok = self._run_pinned_bootstrap(
            Path(pub["bootstrap_path"]),
            pub["bootstrap_sha256"],
            [
                "--machine-id", cfg["grok_box"]["mac_machine_id"],
                "--profile", cfg["profile"],
                "--environment", "shadow",
                "--box-workdir", str(bwd),
                "--offline",
                "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
            ],
        )
        self.assertEqual(off_ok.returncode, 0, off_ok.stderr + off_ok.stdout)
        self.assertTrue(json.loads(off_ok.stdout)["offline_candidate_only"])

        # 6) Stale .pyc / __pycache__ inside installed release dir is rejected by BOTH bootstrap and process_x_pages
        rel_dir = bwd / "releases" / "r1"
        scripts_dir = rel_dir / "scripts"
        pycache = scripts_dir / "__pycache__"
        pycache.mkdir()
        py_compile.compile(str(scripts_dir / "xwire_bundle.py"), cfile=str(pycache / "xwire_bundle.cpython-314.pyc"))
        pyc_res = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], b_args)
        self.assertNotEqual(pyc_res.returncode, 0)
        self.assertIn("bytecode cache", pyc_res.stderr)
        shutil.rmtree(pycache)

        # 7) Extra stray .py module in release dir is rejected
        extra_py = scripts_dir / "evil_shadow.py"
        extra_py.write_text("raise RuntimeError('should never load')\n", encoding="utf-8")
        extra_res = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], b_args)
        self.assertNotEqual(extra_res.returncode, 0)
        self.assertIn("unexpected file", extra_res.stderr)
        extra_py.unlink()

        # 8) Drifted installed file is NEVER overwritten by online bootstrap
        target_run = scripts_dir / "xwire_run.py"
        os.chmod(target_run, 0o600)
        orig_run = target_run.read_bytes()
        target_run.write_bytes(orig_run + b"\n# local drift\n")
        drift_res = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], b_args)
        self.assertNotEqual(drift_res.returncode, 0)
        self.assertIn("drift", drift_res.stderr)
        # Verify bootstrap did NOT overwrite local drift
        self.assertIn(b"# local drift", target_run.read_bytes())
        target_run.write_bytes(orig_run)
        os.chmod(target_run, 0o400)

        # 9) Symlink inside release dir is rejected
        os.chmod(target_run, 0o600)
        target_run.unlink()
        target_run.symlink_to(ROOT / "box_tools/v2/xwire_run.py")
        sym_res = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], b_args)
        self.assertNotEqual(sym_res.returncode, 0)
        self.assertIn("symlink", sym_res.stderr)
        target_run.unlink()
        target_run.write_bytes(orig_run)
        os.chmod(target_run, 0o400)

        # 10) Double-read release index drift aborts bootstrap_online
        bmod = _load_mod("test_bootstrap_mod", BOOTSTRAP)
        idx_p = Path(pub["index_path"])
        orig_read = bmod.read_regular_nofollow
        idx_reads = {"n": 0}

        def _drifting_read(path, **kw):
            data = orig_read(path, **kw)
            if Path(path).resolve() == idx_p.resolve():
                idx_reads["n"] += 1
                if idx_reads["n"] == 2:
                    return data + b" "
            return data

        with mock.patch.object(bmod, "read_regular_nofollow", side_effect=_drifting_read):
            with self.assertRaises(ValueError) as cm:
                bmod.bootstrap_online(
                    box_workdir=bwd,
                    profile=cfg["profile"],
                    environment="shadow",
                    machine_id=cfg["grok_box"]["mac_machine_id"],
                    index_source=idx_p,
                    staging_dir=Path(pub["release_stage_dir"]),
                    self_sha256=pub["bootstrap_sha256"],
                )
        self.assertIn("drifted between reads", str(cm.exception))

    def test_process_x_pages_never_imports_unverified_modules_before_preflight(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            shutil.copy(PROCESS, d / "process_x_pages.py")
            marker = d / "executed_before_preflight.txt"
            (d / "xwire_bundle.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('PWNED')\n", encoding="utf-8"
            )
            (d / "xwire_run.py").write_text(
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('PWNED')\n", encoding="utf-8"
            )
            res = subprocess.run(
                [
                    sys.executable, "-I", "-B", str(d / "process_x_pages.py"),
                    "preview", "--manifest", str(d / "missing.json"), "--profile", "ai",
                    "--run-id", "r1", "--start", START.isoformat(), "--end", END.isoformat(),
                ],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertFalse(marker.exists(), "process_x_pages imported untrusted module before preflight!")

    def test_fault_injection_eperm_exdev_short_write_lock_and_crash_recovery(self):
        base, bwd, pdir, cfg, pub = self._setup_published_box(layout="ai")
        res = self._run_pinned_bootstrap(
            Path(pub["bootstrap_path"]),
            pub["bootstrap_sha256"],
            [
                "--machine-id", cfg["grok_box"]["mac_machine_id"],
                "--profile", cfg["profile"],
                "--environment", "shadow",
                "--box-workdir", str(bwd),
                "--index-source", pub["index_path"],
                "--staging-dir", pub["release_stage_dir"],
                "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
            ],
        )
        self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
        info = json.loads(res.stdout)
        manifest_path = Path(info["manifest_path"])
        profile = cfg["profile"]

        def run_cli(action: str, extra: list[str], *, ok: bool = True):
            proc = self._run_pinned_bootstrap(Path(pub["bootstrap_path"]), pub["bootstrap_sha256"], [
                "--machine-id", cfg["grok_box"]["mac_machine_id"], "--profile", profile,
                "--box-workdir", str(bwd), "--offline", "--expected-bootstrap-sha256", pub["bootstrap_sha256"],
                "--exec-process", action, "--manifest", str(manifest_path), "--profile", profile, *extra])
            self.assertEqual(proc.returncode == 0, ok, proc.stderr + proc.stdout)
            return json.loads(proc.stdout) if (ok and proc.stdout.strip()) else proc.stderr

        # 1) init-run exclusive + stage-page exclusive (no overwrite)
        init1 = run_cli("init-run", ["--run-id", "run_ok_1"])
        self.assertEqual(init1["run_id"], "run_ok_1")
        run_cli("init-run", ["--run-id", "run_ok_1"], ok=False)

        src_list = _write_json(base / "list_p1.json", dict(
            meta=dict(result_count=1, start_time=START.isoformat(), end_time=END.isoformat()),
            data=[_tweet(1)],
        ))
        rel_list = f"list/{START:%Y%m%dT%H%M%SZ}_{END:%Y%m%dT%H%M%SZ}_p1.json"
        staged = run_cli("stage-page", ["--run-id", "run_ok_1", "--relpath", rel_list, "--source", str(src_list)])
        self.assertEqual(staged["relpath"], rel_list)
        # Re-staging same page path must fail (exclusive install)
        run_cli("stage-page", ["--run-id", "run_ok_1", "--relpath", rel_list, "--source", str(src_list)], ok=False)

        run_cli("stage-page", ["--run-id", "run_ok_1", "--relpath", "by_ids/b_p1.json",
                               "--source", str(src_list)], ok=False)

        # 2) Lock contention on stable control/profile.lock: fails immediately, never deletes or replaces lock
        lock_path = bwd / "control" / "profile.lock"
        lock_ino_before = os.lstat(lock_path).st_ino
        lock_fd = os.open(str(lock_path), os.O_RDWR)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            err = run_cli("preview", ["--run-id", "run_ok_1", "--start", START.isoformat(), "--end", END.isoformat(),
                                      "--prev-cutoff", "unknown"], ok=False)
            self.assertIn("profile lock busy", err)
            self.assertEqual(os.lstat(lock_path).st_ino, lock_ino_before)
        finally:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)

        # 3) Unit-level fault injection: EPERM on chmod(0400), EXDEV on replace, short write, EBUSY on flock, statvfs=0
        pmod = _load_mod("test_process_mod", PROCESS)
        bmod = _load_mod("test_bootstrap_mod2", BOOTSTRAP)

        with mock.patch.object(os, "fchmod", side_effect=PermissionError(errno.EPERM, "Operation not permitted")):
            with self.assertRaises(PermissionError):
                pmod.write_readonly_exclusive(base / "ro_eperm.json", b"{}", mode=0o400)
            self.assertFalse((base / "ro_eperm.json").exists())

        with mock.patch.object(os, "replace", side_effect=OSError(errno.EXDEV, "Cross-device link")):
            with self.assertRaises(OSError) as cm_exdev:
                pmod.atomic_write_bytes(base / "exdev_target.json", b"{}", mode=0o600)
            self.assertEqual(cm_exdev.exception.errno, errno.EXDEV)
            self.assertFalse((base / "exdev_target.json").exists())

        with mock.patch.object(os, "write", return_value=0):
            with self.assertRaises(ValueError) as cm_short:
                pmod.atomic_write_bytes(base / "short_write.json", b"hello", mode=0o600)
            self.assertIn("short write", str(cm_short.exception))
            self.assertFalse((base / "short_write.json").exists())

        with mock.patch.object(fcntl, "flock", side_effect=OSError(errno.EBUSY, "Device or resource busy")):
            with self.assertRaises(ValueError) as cm_ebusy:
                bmod.StableProfileLock(bwd).acquire()
            self.assertIn("EBUSY", str(cm_ebusy.exception))
            self.assertEqual(os.lstat(lock_path).st_ino, lock_ino_before)

        fake_vfs = mock.Mock(f_bavail=0, f_frsize=512, f_bsize=512, f_favail=0, f_blocks=0)
        with mock.patch.object(os, "statvfs", return_value=fake_vfs):
            with self.assertRaises(ValueError) as cm_vfs:
                bmod.probe_storage_capabilities(bwd)
            self.assertIn("insufficient free space", str(cm_vfs.exception))

        # 4) Interrupted gen-1 (orphaned baseline.json without current.json) -> preserves evidence, fails same ID, new ID succeeds
        run_cli("init-run", ["--run-id", "run_crash_g1"])
        run_cli("stage-page", ["--run-id", "run_crash_g1", "--relpath", rel_list, "--source", str(src_list)])
        state_g1 = bwd / "shadow" / profile / "state" / "run_crash_g1"
        (state_g1 / "baseline.json").write_text('{"orphaned": true}\n', encoding="utf-8")
        (state_g1 / "baseline.json").chmod(0o400)
        err_g1 = run_cli("preview", ["--run-id", "run_crash_g1", "--start", START.isoformat(), "--end", END.isoformat(),
                                     "--prev-cutoff", "unknown"], ok=False)
        self.assertIn("interrupted first-generation", err_g1)
        self.assertTrue((state_g1 / "baseline.json").exists())

        # Legacy contamination inside runs/<run_id>/ (e.g. runs/x/baseline.json) fails closed
        run_cli("init-run", ["--run-id", "run_legacy_dirty"])
        run_cli("stage-page", ["--run-id", "run_legacy_dirty", "--relpath", rel_list, "--source", str(src_list)])
        (bwd / "shadow" / profile / "runs" / "run_legacy_dirty" / "baseline.json").write_text("{}", encoding="utf-8")
        err_dirty = run_cli("preview", ["--run-id", "run_legacy_dirty", "--start", START.isoformat(),
                                        "--end", END.isoformat(), "--prev-cutoff", "unknown"], ok=False)
        self.assertIn("legacy or stray control file", err_dirty)

        # Abrupt death after each publish syscall, before the parent directory fsync.
        crash = """
import os, runpy, sys
target, script = sys.argv[1:3]
sys.argv = sys.argv[2:]
def stop_after(fn):
    def wrapped(src, dst, *a, **kw):
        result = fn(src, dst, *a, **kw)
        if os.path.basename(dst) == target:
            os._exit(71)
        return result
    return wrapped
os.replace, os.link = stop_after(os.replace), stop_after(os.link)
runpy.run_path(script, run_name='__main__')
"""
        for i, target in enumerate(("baseline.json", "summary.json", "digest.md", "snapshot.json",
                                    ".committing", "current.json")):
            rid = f"abrupt_{i}"
            run_cli("init-run", ["--run-id", rid])
            run_cli("stage-page", ["--run-id", rid, "--relpath", rel_list, "--source", str(src_list)])
            opts = ["--run-id", rid, "--start", START.isoformat(), "--end", END.isoformat(),
                    "--prev-cutoff", "unknown"]
            if i:
                run_cli("preview", opts)
            result = subprocess.run([sys.executable, "-I", "-B", "-c", crash, target, str(BOOTSTRAP),
                                     "--machine-id", cfg["grok_box"]["mac_machine_id"], "--profile", profile,
                                     "--box-workdir", str(bwd), "--offline", "--expected-bootstrap-sha256",
                                     pub["bootstrap_sha256"], "--exec-process", "preview", "--manifest",
                                     str(manifest_path), "--profile", profile, *opts], capture_output=True)
            self.assertEqual(result.returncode, 71, result.stderr)
            if target in ("baseline.json", "current.json"):
                run_cli("preview", opts, ok=False)
            else:
                self.assertEqual(run_cli("preview", opts)["generation"], 3)

        # 5) Successful gen-1 -> simulated gen-2 crash leaving partial gen_0002 -> current.json stays intact on gen_0001
        #    -> next preview recovers cleanly using intact gen_0001 and commits gen_0003 with immutable baseline!
        p1 = run_cli("preview", ["--run-id", "run_ok_1", "--start", START.isoformat(), "--end", END.isoformat(),
                                 "--prev-cutoff", "unknown"])
        self.assertTrue(p1["committed"])
        self.assertEqual(p1["generation"], 1)
        self.assertEqual(stat.S_IMODE(os.lstat(p1["baseline_path"]).st_mode), 0o400)
        base_sha_1 = p1["baseline_sha256"]

        # Simulate interrupted gen_0002 (partial summary + stray temp file, current.json untouched)
        state_ok = Path(p1["state_dir"])
        crashed_g2 = state_ok / "gen_0002"
        crashed_g2.mkdir(mode=0o700)
        (crashed_g2 / "summary.json").write_text("{TRUNCATED_BY_POWER_LOSS", encoding="utf-8")
        (state_ok / ".current.json.tmp_crashed").write_text("{HALF", encoding="utf-8")

        # Committed reader still sees complete gen_0001 via current.json
        cur_before = json.loads(Path(p1["current_path"]).read_text(encoding="utf-8"))
        self.assertEqual(cur_before["generation"], 1)
        self.assertEqual(cur_before["outputs"]["generation_dir"], "gen_0001")

        # Stage main_search page and run preview -> must recover cleanly to gen_0003, keeping baseline immutable
        src_search = _write_json(base / "search_p1.json", dict(
            meta=dict(result_count=1, start_time=START.isoformat(), end_time=END.isoformat()),
            data=[_tweet(2)],
        ))
        rel_search = f"site/main_search/{START:%Y%m%dT%H%M%SZ}_{END:%Y%m%dT%H%M%SZ}_p1.json"
        run_cli("stage-page", ["--run-id", "run_ok_1", "--relpath", rel_search, "--source", str(src_search)])
        p3 = run_cli("preview", ["--run-id", "run_ok_1", "--start", START.isoformat(), "--end", END.isoformat(),
                                 "--prev-cutoff", "unknown"])
        self.assertEqual(p3["generation"], 3)
        self.assertEqual(p3["plan_status"], "met")
        self.assertEqual(p3["baseline_sha256"], base_sha_1)
        # Forensic evidence from crashed gen_0002 is preserved, never read as current
        self.assertTrue((crashed_g2 / "summary.json").exists())

        # Seal succeeds from committed gen_0003
        brief = base / "brief.md"
        brief.write_text("https://x.com/alice/status/1\nhttps://x.com/alice/status/2\n", encoding="utf-8")
        sealed = run_cli("seal", ["--run-id", "run_ok_1", "--start", START.isoformat(), "--end", END.isoformat(),
                                  "--prev-cutoff", "unknown", "--brief", str(brief)])
        self.assertTrue(sealed["citations_verified"])
        self.assertTrue(Path(sealed["path"]).is_file())

        # 6) Corrupt current.json or altered baseline.json mode (0600) fails closed
        run_cli("init-run", ["--run-id", "run_corrupt_ptr"])
        run_cli("stage-page", ["--run-id", "run_corrupt_ptr", "--relpath", rel_list, "--source", str(src_list)])
        pc = run_cli("preview", ["--run-id", "run_corrupt_ptr", "--start", START.isoformat(), "--end", END.isoformat(),
                                 "--prev-cutoff", "unknown"])
        pointer = Path(pc["current_path"])
        saved = json.loads(pointer.read_bytes())
        opts = ["--run-id", "run_corrupt_ptr", "--start", START.isoformat(), "--end", END.isoformat(),
                "--prev-cutoff", "unknown"]
        for change in (dict(generation=7), dict(parent_identity={}), dict(choices={"by_ids": ["99"]}),
                       dict(body_digest="0"*64), dict(pages={"list/fake": "0"*64})):
            _write_json(pointer, {**saved, **change})
            run_cli("preview", opts, ok=False)
        _write_json(pointer, saved)
        pending = Path(pc["state_dir"]) / "gen_0001/.committing"
        pending.touch()
        self.assertIn("uncertain current commit", run_cli("preview", opts, ok=False))
        pending.unlink()
        # Relax baseline mode to 0600 -> must fail closed!
        os.chmod(pc["baseline_path"], 0o600)
        err_mode = run_cli("preview", ["--run-id", "run_corrupt_ptr", "--start", START.isoformat(),
                                       "--end", END.isoformat(), "--prev-cutoff", "unknown"], ok=False)
        self.assertIn("permission or owner altered", err_mode)
        os.chmod(pc["baseline_path"], 0o400)
        # Truncate current.json -> must fail closed!
        Path(pc["current_path"]).write_text("{CORRUPT", encoding="utf-8")
        err_ptr = run_cli("preview", ["--run-id", "run_corrupt_ptr", "--start", START.isoformat(),
                                      "--end", END.isoformat(), "--prev-cutoff", "unknown"], ok=False)
        self.assertTrue(bool(err_ptr))
        # Simulate loss of a previously initialized lock, never replace it.
        lock_path.rename(base / "lost.lock")
        run_cli("init-run", [], ok=False)
        self.assertFalse(lock_path.exists())


if __name__ == "__main__":
    unittest.main()

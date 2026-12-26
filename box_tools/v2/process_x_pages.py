#!/usr/bin/env python3
"""Box v2 preview/seal/init-run/stage-page, plus standalone offline verification.

Security & crash-safety invariants:
- ZERO non-stdlib imports at top level: all business modules (`xwire_bundle`, `xwire_run`,
  `check_links`, `check_authors`, `legacy_pages`) are loaded strictly from verified in-memory
  source bytes AFTER preflight verification completes (never from `sys.path` or `.pyc`).
- Uses stable `<box_workdir>/control/profile.lock` across releases (fail closed on lock
  contention/error; never delete or replace lock).
- Separates raw B3 input tree `shadow/<profile>/runs/<run_id>/` from derived control state
  `shadow/<profile>/state/<run_id>/`.
- Atomic single-pointer preview commit via `state/<run_id>/current.json` with immutable
  0400 `baseline.json` and append-only frozen input pages.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import tempfile
import types

HERE = Path(__file__).resolve().parent
HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")
RUN_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,80}\Z")
GEN_DIR_RE = re.compile(r"\Agen_([0-9]{4,})\Z")
SLICE_RE = re.compile(r"\A\d{8}T\d{6}Z_\d{8}T\d{6}Z_p[1-9]\d*\.json\Z")
BYIDS_RE = re.compile(r"\A[A-Za-z0-9_-]+_p[1-9]\d*\.json\Z")
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
LEGACY_CONTAMINATION = {"baseline.json", "preview.json", "current.json", "summary.json", "digest.md"}


def require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def loads(raw: bytes | str) -> object:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    def number(value: str) -> float:
        n = float(value)
        require(math.isfinite(n), "nonfinite number")
        return n

    return json.loads(raw, object_pairs_hook=unique, parse_float=number, parse_constant=number)


def digest(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _check_no_symlinks_under(path: Path, root: Path) -> Path:
    root_resolved = root.resolve()
    rel = path.relative_to(root)
    cur = root_resolved
    for part in rel.parts:
        require(part not in ("", ".", ".."), f"unsafe path {path.name}")
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            st = os.lstat(cur)
            require(not stat.S_ISLNK(st.st_mode), f"unsafe path {path.name}")
    resolved = cur.resolve()
    require(resolved.is_relative_to(root_resolved), f"unsafe path {path.name}")
    return resolved


def read(path: Path, *, root: Path | None = None, require_owner: bool = False) -> bytes:
    require(not path.is_symlink(), f"unsafe path {path.name}")
    if root is not None:
        resolved = _check_no_symlinks_under(path, root)
    else:
        resolved = path.resolve()
    fd = os.open(str(resolved), os.O_RDONLY | O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode), f"unsafe path {path.name}")
        if require_owner:
            require(st.st_uid == os.geteuid(), f"unexpected file owner {path.name}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> str:
    parent = path.parent
    expected = sha(data)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                require(n > 0, "short write")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        st = os.lstat(tmp_path)
        require(stat.S_IMODE(st.st_mode) == mode, f"mode check failed on {path.name}")
        require(sha(read(tmp_path, root=parent, require_owner=True)) == expected, "write readback mismatch")
        os.replace(tmp_name, path)
        fsync_dir(parent)
        return expected
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_readonly_exclusive(path: Path, data: bytes, *, mode: int = 0o400) -> str:
    """Temp write -> fsync -> chmod 0400 -> verify mode & readback SHA256 -> exclusive install -> dir fsync."""
    parent = path.parent
    expected = sha(data)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                require(n > 0, "short write")
                written += n
            os.fsync(fd)
            os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        st = os.lstat(tmp_path)
        require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == mode,
                f"readonly chmod verification failed: {oct(st.st_mode)}")
        readback = read(tmp_path, root=parent, require_owner=True)
        require(sha(readback) == expected, "readonly readback hash mismatch")
        os.link(tmp_name, str(path))
        os.unlink(tmp_name)
        fsync_dir(parent)
        return expected
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_exclusive_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> str:
    """Temp write -> fsync -> readback verify -> atomic exclusive install (never overwrites existing)."""
    parent = path.parent
    expected = sha(data)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            os.fchmod(fd, mode)
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                require(n > 0, "short write")
                written += n
            os.fsync(fd)
        finally:
            os.close(fd)
        readback = read(tmp_path, root=parent, require_owner=True)
        require(sha(readback) == expected, "exclusive write readback mismatch")
        os.link(tmp_name, str(path))
        os.unlink(tmp_name)
        fsync_dir(parent)
        return expected
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _ensure_private_dir(path: Path, *, mode: int = 0o700) -> None:
    require(not path.is_symlink(), f"symlink dir rejected: {path}")
    if path.exists():
        st = os.lstat(path)
        require(stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode), f"not a dir: {path}")
        require(st.st_uid == os.geteuid(), f"dir owned by uid={st.st_uid}: {path}")
    else:
        path.mkdir(parents=True, mode=mode)
        os.chmod(path, mode)
        st = os.lstat(path)
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == mode,
                f"private dir mode failed: {path}")
        fsync_dir(path.parent)


def _local_source_bytes(name: str) -> bytes:
    """Read local trusted source file directly via O_NOFOLLOW (for standalone offline verify)."""
    if name == "xwire_bundle":
        direct = HERE / "xwire_bundle.py"
        if direct.exists() or direct.is_symlink():
            return read(direct, root=HERE)
        scripts_dir = HERE.parents[1] / "scripts"
        return read(scripts_dir / "xwire_bundle.py", root=scripts_dir)
    direct = HERE / (name + ".py")
    if direct.exists() or direct.is_symlink():
        return read(direct, root=HERE)
    return read(HERE.parent / "tools" / (name + ".py"), root=HERE.parent)


def _exec_module(name: str, raw: bytes, *, injected: dict[str, types.ModuleType] | None = None) -> types.ModuleType:
    """Compile and execute verified source bytes without reading `.pyc` or searching untrusted dirs."""
    obj = types.ModuleType(name)
    saved_modules: dict[str, object] = {}
    saved_path = list(sys.path)
    blocked_dirs = {str(HERE), str(HERE.parent), "", "."}
    try:
        # Remove current/script directories from sys.path so same-name local files cannot shadow stdlib.
        sys.path[:] = [p for p in saved_path if p not in blocked_dirs and str(Path(p).resolve()) != str(HERE)]
        if injected:
            for mod_name, mod_obj in injected.items():
                if mod_name in sys.modules:
                    saved_modules[mod_name] = sys.modules[mod_name]
                sys.modules[mod_name] = mod_obj
        exec(compile(raw, f"<verified:{name}>", "exec"), obj.__dict__)
    finally:
        sys.path[:] = saved_path
        if injected:
            for mod_name in injected:
                if mod_name in saved_modules:
                    sys.modules[mod_name] = saved_modules[mod_name]  # type: ignore[assignment]
                else:
                    sys.modules.pop(mod_name, None)
    return obj


def _scan_release_dir_strict(release_dir: Path, expected_relpaths: set[str]) -> dict[str, bytes]:
    """Scan release_dir via O_DIRECTORY|O_NOFOLLOW fds; reject symlinks, .pyc, __pycache__, extra files."""
    dir_fd = os.open(str(release_dir), os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        root_stat = os.fstat(dir_fd)
        require(root_stat.st_uid == os.geteuid(), "release_dir wrong owner")
        found: dict[str, bytes] = {}

        def _walk(cur_fd: int, prefix: str) -> None:
            for name in sorted(os.listdir(cur_fd)):
                require(name != "__pycache__" and not name.endswith((".pyc", ".pyo")),
                        f"bytecode cache forbidden: {prefix}{name}")
                st = os.lstat(name, dir_fd=cur_fd)
                require(not stat.S_ISLNK(st.st_mode), f"symlink forbidden: {prefix}{name}")
                require(st.st_uid == os.geteuid(), f"wrong owner: {prefix}{name}")
                rel = f"{prefix}{name}"
                if stat.S_ISDIR(st.st_mode):
                    sub_fd = os.open(name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=cur_fd)
                    try:
                        _walk(sub_fd, rel + "/")
                    finally:
                        os.close(sub_fd)
                elif stat.S_ISREG(st.st_mode):
                    require(rel in expected_relpaths, f"unexpected file in release: {rel}")
                    f_fd = os.open(name, os.O_RDONLY | O_NOFOLLOW, dir_fd=cur_fd)
                    try:
                        f_st = os.fstat(f_fd)
                        require(stat.S_ISREG(f_st.st_mode) and f_st.st_uid == os.geteuid(),
                                f"unsafe release file: {rel}")
                        with os.fdopen(f_fd, "rb", closefd=False) as fh:
                            found[rel] = fh.read()
                    finally:
                        os.close(f_fd)
                else:
                    raise ValueError(f"unsupported file type in release: {rel}")

        _walk(dir_fd, "")
        path_stat = os.lstat(release_dir)
        require((path_stat.st_dev, path_stat.st_ino) == (root_stat.st_dev, root_stat.st_ino),
                "release_dir swapped during preflight")
    finally:
        os.close(dir_fd)
    missing = expected_relpaths - set(found)
    require(not missing, f"missing release files: {sorted(missing)}")
    return found


def _preflight_checked(path: Path, *, verified=None) -> tuple[dict[str, object], dict[str, types.ModuleType], str]:
    require(not path.is_symlink(), f"unsafe path {path.name}")
    bind_runtime = verified is not None
    manifest_path = path.resolve()
    if bind_runtime:
        require(str(path) == str(manifest_path) == verified[0]["manifest_box_target_path"],
                "manifest outside verified release")
    raw = read(manifest_path, require_owner=bind_runtime)
    manifest_sha = sha(raw)
    m = loads(raw)
    require(isinstance(m, dict), "untrusted B3 baseline")
    assert isinstance(m, dict)
    c = m.get("collection_contract")
    require(isinstance(c, dict), "untrusted B3 baseline")
    assert isinstance(c, dict)
    release_dir = manifest_path.parent
    env = m.get("environment")
    require(m.get("schema_version") == c.get("version") == 2
            and env in ("shadow", "prod")
            and c.get("mode") == env and c.get("environment") == env
            and m.get("release_id") == c.get("release_id")
            and m.get("profile") == c.get("profile") and c.get("connector") == "free_x_mcp"
            and m.get("contract_sha256") == digest(c), "untrusted B3 baseline")
    box_workdir = Path(str(c["workdir"])).resolve()
    expected_release_dir = (box_workdir / "releases" / str(c["release_id"])).resolve()
    require(Path(str(c["release_dir"])).resolve() == expected_release_dir == release_dir
            and manifest_path == Path(str(m["manifest_box_target_path"])).resolve(),
            "untrusted B3 release layout")
    trusted_sha_path = release_dir / "trusted.sha256"
    require_trusted_sha = bind_runtime or trusted_sha_path.exists()
    if require_trusted_sha:
        require(manifest_sha == read(trusted_sha_path, root=release_dir,
                                     require_owner=bind_runtime).decode("utf-8").strip(),
                "untrusted B3 baseline")

    if bind_runtime:
        trusted_rec_path = box_workdir / "control" / "trusted.json"
        require(m == verified[0] and raw == verified[1][manifest_path.name], "manifest changed after bootstrap")
        rec = loads(read(trusted_rec_path, root=box_workdir, require_owner=True))
        require(isinstance(rec, dict)
                and rec.get("profile") == m["profile"]
                and rec.get("environment") == c["environment"]
                and rec.get("release_id") == c["release_id"]
                and rec.get("box_workdir") == str(box_workdir)
                and rec.get("manifest_sha256") == manifest_sha
                and rec.get("contract_sha256") == m["contract_sha256"],
                "control/trusted.json mismatch")
    expected_by_rel: dict[str, tuple[str, str, Path]] = {}
    seen_names: set[str] = set()
    rel_contract_root = Path(str(c["release_dir"]))
    for dep in [dict(m["prompt"], name="prompt"), dict(m["roster"], name="roster"), *m["runtime_deps"]]:
        name = dep["name"]
        target = Path(dep["box_target_path"])
        require(target.is_relative_to(rel_contract_root) and ".." not in target.parts
                and name not in seen_names and dep.get("required", True) is True, "unsafe target")
        rel = str(target.relative_to(rel_contract_root))
        require(rel not in expected_by_rel, "target collision")
        expected_by_rel[rel] = (name, dep["sha256"], release_dir / rel)
        seen_names.add(name)

    manifest_rel = manifest_path.name
    expected_relpaths = set(expected_by_rel) | {manifest_rel}
    if require_trusted_sha:
        expected_relpaths.add("trusted.sha256")
    loaded = _scan_release_dir_strict(release_dir, expected_relpaths)
    if bind_runtime:
        require(loaded == verified[1], "release changed after bootstrap")
        loaded = verified[1]
    require(sha(loaded[manifest_rel]) == manifest_sha, "manifest changed during preflight")
    if require_trusted_sha:
        require(loaded["trusted.sha256"].decode("utf-8").strip() == manifest_sha, "trusted.sha256 changed")

    files: dict[str, bytes] = {}
    for rel, (name, exp_sha, mapped) in expected_by_rel.items():
        content = loaded[rel]
        require(sha(content) == exp_sha, f"drift: {name}")
        if bind_runtime and name in ("process_x_pages", "xwire_bundle", "xwire_run", "legacy_pages"):
            require(mapped.resolve() == (HERE / (name + ".py")).resolve(), "mixed runtime")
        files[name] = content

    require(digest(c).encode("utf-8") in files["prompt"], "mixed prompt")
    if bind_runtime:
        # Also verify our own running script file matches the verified bytes if present on disk.
        self_file = Path(__file__).resolve()
        if self_file.is_file():
            require(sha(read(self_file, root=release_dir, require_owner=True)) == sha(files["process_x_pages"]),
                    "running process_x_pages drift")

    if not bind_runtime:
        for name in ("check_links", "check_authors", "xwire_bundle"):
            require(files[name] == _local_source_bytes(name), "untrusted checker version")
        return m, {}, manifest_sha

    # Compile and execute strictly from verified in-memory bytes (xwire_bundle first, injected into xwire_run).
    mod_bundle = _exec_module("xwire_bundle", files["xwire_bundle"])
    mod_run = _exec_module("xwire_run", files["xwire_run"], injected={"xwire_bundle": mod_bundle})
    tools = {
        "xwire_bundle": mod_bundle,
        "xwire_run": mod_run,
        "check_links": _exec_module("check_links", files["check_links"]),
        "check_authors": _exec_module("check_authors", files["check_authors"]),
        "legacy_pages": _exec_module("legacy_pages", files["legacy_pages"]),
    }
    return m, tools, manifest_sha


def check(tools: dict[str, types.ModuleType], doc: dict[str, object], brief: bytes) -> dict[str, int]:
    rows = doc["tweets"] + doc["evidence_tweets"]  # type: ignore[operator]
    pairs = tools["check_links"].strict_links(brief.decode("utf-8"), rows)
    return tools["check_authors"].strict_authors(pairs, rows)


def _candidate_index(body, brief, raw_bundle):
    delivery_status = {
        "candidate_sealed": True,
        "transferred": False,
        "mac_received": False,
        "wiki_delivered": False,
        "chat_notified": False,
    }
    return {
        "schema_version": 1,
        "bundle_version": 3,
        "profile": body["profile"],
        "environment": body["environment"],
        "release_id": body["release_id"],
        "run_id": body["audit"]["run_id"],
        "report_date": body["report_date"],
        "cutoff_bj": body["cutoff_bj"],
        "contract_sha256": body["audit"]["contract_sha256"],
        "parent_identity": body["audit"]["parent_identity"],
        "brief": {"path": "brief.md", "sha256": sha(brief), "bytes": len(brief)},
        "bundle": {"path": "bundle.json", "sha256": sha(raw_bundle), "bytes": len(raw_bundle)},
        "receipt_sha256": body["verification"]["receipt_sha256"],
        "delivery_status": delivery_status,
    }


def verify(args: argparse.Namespace, verified=None) -> int:
    if args.manifest:
        m, tools, _ = _preflight_checked(args.manifest, verified=verified)
        profile = m["profile"]
        require(args.profile is None or args.profile == profile, "profile mismatch")
    else:
        profile = args.profile
    if verified is None:
        tools = {name: _exec_module(name, _local_source_bytes(name))
                 for name in ("xwire_bundle", "check_links", "check_authors")}
    pack = tools["xwire_bundle"]
    target_path = args.bundle
    raw = read(target_path)
    parsed = loads(raw)
    brief_path = args.brief
    candidate_index_verified = None

    # Support verifying either a bundle JSON (v2 or v3) or a candidate.json index read-only
    if isinstance(parsed, dict) and parsed.get("schema_version") == 1 and isinstance(parsed.get("bundle"), dict) and "bundle_version" in parsed and "tweets" not in parsed:
        cand_idx = parsed
        cand_dir = target_path.resolve().parent
        b_meta = cand_idx["bundle"]
        br_meta = cand_idx.get("brief")
        require(isinstance(b_meta, dict) and b_meta.get("path") == "bundle.json"
                and isinstance(br_meta, dict) and br_meta.get("path") == "brief.md",
                "invalid candidate.json layout")
        bundle_bytes = read(cand_dir / "bundle.json", root=cand_dir)
        brief_bytes_cand = read(cand_dir / "brief.md", root=cand_dir)
        require(sha(bundle_bytes) == b_meta.get("sha256") and len(bundle_bytes) == b_meta.get("bytes"),
                "candidate bundle.json hash/size mismatch")
        require(sha(brief_bytes_cand) == br_meta.get("sha256") and len(brief_bytes_cand) == br_meta.get("bytes"),
                "candidate brief.md hash/size mismatch")
        raw = bundle_bytes
        parsed = loads(raw)
        require(digest(cand_idx) == digest(_candidate_index(parsed, brief_bytes_cand, raw))
                and parsed["verification"]["brief_sha256"] == sha(brief_bytes_cand),
                "candidate bundle/index identity mismatch")
        if brief_path is None:
            brief_path = cand_dir / "brief.md"
        candidate_index_verified = True

    bv = parsed.get("bundle_version") if isinstance(parsed, dict) else None
    env_arg = m["environment"] if (args.manifest and bv == 3) else None
    doc = pack.validate(parsed, profile=profile, date=args.date, environment=env_arg)
    if args.manifest:
        require(m["contract_sha256"] == doc["audit"]["contract_sha256"], "wrong policy")
        if doc["bundle_version"] == 3:
            require(doc["environment"] == m["environment"] and doc["release_id"] == m["release_id"]
                    and doc["coverage_detail"]["source_queryable_days"] == m["collection_contract"]["source_queryable_days"],
                    "wrong release/environment/horizons")
    result: dict[str, object] = dict(
        integrity=True,
        bundle_version=doc["bundle_version"],
        file_sha256=sha(raw),
        brief_hash_match=None,
        citations_verified=None,
    )
    if candidate_index_verified is not None:
        result["candidate_index_verified"] = candidate_index_verified
    if brief_path:
        brief = read(brief_path)
        result["brief_hash_match"] = sha(brief) == doc["verification"]["brief_sha256"]
        try:
            stats = check(tools, doc, brief)
            if result["brief_hash_match"]:
                require(all(doc["verification"][k] == v for k, v in stats.items()), "receipt statistics")
            result.update(stats, citations_verified=True)
        except ValueError:
            result["citations_verified"] = False
    print(json.dumps(result))
    return int(result["citations_verified"] is False)


def _validate_stage_relpath(relpath: str) -> Path:
    require(isinstance(relpath, str) and bool(relpath) and not relpath.startswith("/"), "invalid relpath")
    rel = Path(relpath)
    parts = rel.parts
    require(parts and str(rel) == relpath and all(p not in ("", ".", "..") for p in parts), "unsafe relpath")
    if relpath == "tasks.json":
        return rel
    if parts[0] == "retry":
        require(len(parts) >= 2 and parts[-1].endswith(".json"), "invalid retry page path")
        return rel
    require(parts[0] in ("list", "gap", "site", "counts", "by_ids"), "disallowed input directory")
    if parts[0] in ("site", "counts"):
        require(len(parts) == 3, "expected site/<group>/<file> or counts/<list|gap>/<file>")
        if parts[0] == "counts":
            require(parts[1] in ("list", "gap"), "counts only accepts list or gap")
        else:
            require(parts[1] not in ("list", "gap", "by_ids") and not parts[1].startswith("counts_"),
                    "reserved site group")
        require(bool(SLICE_RE.fullmatch(parts[2])), "expected UTCstart_UTCend_pN.json")
    elif parts[0] == "by_ids":
        require(len(parts) == 2 and bool(BYIDS_RE.fullmatch(parts[1])), "invalid by_ids page name")
    else:
        require(len(parts) == 2 and bool(SLICE_RE.fullmatch(parts[1])), "expected UTCstart_UTCend_pN.json")
    return rel


def _cmd_init_run(args: argparse.Namespace, root: Path) -> None:
    run_id = args.run_id
    if not run_id:
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_id = f"{args.profile}_{stamp}_{secrets.token_hex(6)}"
    require(bool(RUN_ID_RE.fullmatch(run_id)), "invalid run_id")
    runs_root = _check_no_symlinks_under(root / "runs", root)
    state_root = _check_no_symlinks_under(root / "state", root)
    _ensure_private_dir(runs_root, mode=0o700)
    _ensure_private_dir(state_root, mode=0o700)
    run_dir = _check_no_symlinks_under(runs_root / run_id, runs_root)
    state_dir = _check_no_symlinks_under(state_root / run_id, state_root)
    require(not run_dir.exists() and not run_dir.is_symlink(), "run_id already exists")
    require(not state_dir.exists() and not state_dir.is_symlink(), "state_dir already exists")
    run_dir.mkdir(mode=0o700, exist_ok=False)
    fsync_dir(runs_root)
    state_dir.mkdir(mode=0o700, exist_ok=False)
    fsync_dir(state_root)
    print(json.dumps({"run_id": run_id, "run_dir": str(run_dir), "state_dir": str(state_dir)},
                     ensure_ascii=False, sort_keys=True))


def _cmd_stage_page(args: argparse.Namespace, root: Path, run, manifest, manifest_sha) -> None:
    require(bool(RUN_ID_RE.fullmatch(args.run_id)), "invalid run_id")
    work = _check_no_symlinks_under(root / "runs" / args.run_id, root)
    require(work.is_dir() and not work.is_symlink(), "run directory missing")
    state = _check_no_symlinks_under(root / "state" / args.run_id, root)
    require(state.is_dir(), "incomplete init-run")
    rel = _validate_stage_relpath(args.relpath)
    raw = read(args.source)
    parsed = loads(raw)
    require(isinstance(parsed, dict), "staged input must be a JSON object")
    require(not os.path.lexists(root / "candidates" / args.run_id), "run already sealed")
    previous = None
    if any(state.iterdir()):
        previous = _verify_committed_state(state, work, manifest, manifest_sha, args.run_id, args.profile)
    contract = manifest["collection_contract"]
    frozen = previous["choices"] if previous else {}
    if str(rel) == "tasks.json":
        run.validate_choices(parsed, contract, previous)
    elif rel.parts[0] in ("site", "by_ids"):
        tag = rel.parts[1] if rel.parts[0] == "site" else "by_ids"
        run.require_registered(contract, tag, frozen)
        if tag == "by_ids":
            rows = parsed.get("data", parsed.get("tweets", []))
            require(isinstance(rows, list) and all(isinstance(row, dict) and row.get("id") in frozen["by_ids"]
                                                    for row in rows), "preview ID selection first")
    elif rel.parts[0] == "list":
        require(previous is None, "main list already frozen")
    dst = _check_no_symlinks_under(work / rel, work)
    for parent in reversed(dst.parents):
        if parent != work and parent.is_relative_to(work):
            _ensure_private_dir(parent)
    if str(rel) == "tasks.json":
        digest_hex = atomic_write_bytes(dst, raw, mode=0o600)
    else:
        require(not dst.exists() and not dst.is_symlink(), f"frozen page already exists: {rel}")
        digest_hex = write_exclusive_bytes(dst, raw, mode=0o600)
    print(json.dumps({"relpath": str(rel), "path": str(dst), "sha256": digest_hex},
                     ensure_ascii=False, sort_keys=True))


def _verify_committed_state(
    state_dir: Path,
    work_dir: Path,
    manifest: dict[str, object],
    manifest_sha: str,
    run_id: str,
    profile: str,
) -> dict[str, object]:
    """Strictly verify committed `current.json`, 0400 `baseline.json`, generation outputs, and frozen inputs."""
    current_path = _check_no_symlinks_under(state_dir / "current.json", state_dir)
    current = loads(read(current_path, root=state_dir, require_owner=True))
    require(isinstance(current, dict) and current.get("schema_version") == 1,
            "corrupt current.json, use new run")
    assert isinstance(current, dict)
    c = manifest["collection_contract"]
    assert isinstance(c, dict)
    require(current.get("run_id") == run_id
            and current.get("profile") == profile
            and current.get("release_id") == c["release_id"]
            and current.get("manifest_sha256") == manifest_sha
            and current.get("contract_sha256") == manifest["contract_sha256"],
            "committed pointer identity mismatch, use new run")
    gen = current.get("generation")
    require(type(gen) is int and gen >= 1, "invalid committed generation, use new run")

    # Verify immutable 0400 baseline.json
    base_meta = current.get("baseline")
    require(isinstance(base_meta, dict) and base_meta.get("path") == "baseline.json"
            and isinstance(base_meta.get("sha256"), str) and bool(HASH_RE.fullmatch(base_meta["sha256"]))
            and isinstance(base_meta.get("digest"), str) and bool(HASH_RE.fullmatch(base_meta["digest"])),
            "invalid baseline metadata, use new run")
    assert isinstance(base_meta, dict)
    baseline_path = _check_no_symlinks_under(state_dir / "baseline.json", state_dir)
    require(baseline_path.exists() and not baseline_path.is_symlink(), "missing baseline.json, use new run")
    st_base = os.lstat(baseline_path)
    require(stat.S_ISREG(st_base.st_mode) and st_base.st_uid == os.geteuid()
            and stat.S_IMODE(st_base.st_mode) == 0o400,
            "baseline.json permission or owner altered, use new run")
    base_bytes = read(baseline_path, root=state_dir, require_owner=True)
    require(sha(base_bytes) == base_meta["sha256"], "baseline.json sha256 mismatch, use new run")
    base_doc = loads(base_bytes)
    require(digest(base_doc) == base_meta["digest"], "baseline.json digest mismatch, use new run")

    # Verify committed generation outputs
    outputs = current.get("outputs")
    require(isinstance(outputs, dict), "invalid committed outputs, use new run")
    assert isinstance(outputs, dict)
    gen_dir_name = outputs.get("generation_dir")
    require(gen_dir_name == f"gen_{gen:04d}",
            "invalid generation_dir, use new run")
    decoded = {}
    for key, filename in (("summary", "summary.json"), ("digest", "digest.md"), ("snapshot", "snapshot.json")):
        entry = outputs.get(key)
        require(isinstance(entry, dict) and isinstance(entry.get("path"), str)
                and isinstance(entry.get("sha256"), str) and bool(HASH_RE.fullmatch(entry["sha256"])),
                f"invalid committed output {key}, use new run")
        assert isinstance(entry, dict)
        require(entry["path"] == f"{gen_dir_name}/{filename}", "noncanonical committed output")
        p = _check_no_symlinks_under(state_dir / entry["path"], state_dir)
        require(p.parent.name == gen_dir_name, f"output outside generation dir: {key}")
        raw_out = read(p, root=state_dir, require_owner=True)
        require(sha(raw_out) == entry["sha256"], f"committed output {key} tampered, use new run")

        if key != "digest":
            decoded[key] = loads(raw_out)
    summary = decoded["summary"]
    audit = summary["audit"]
    require(digest(summary) == current["body_digest"] and audit["baseline"] == base_meta["digest"]
            and audit["choices"] == current["choices"]
            and {r["path"]: r["sha256"] for r in audit["pages"] if "prior_run" not in r} == current["pages"]
            and decoded["snapshot"] == dict(generation=gen, fixed=base_meta["digest"], body=digest(summary),
                                            choices=current["choices"], pages=current["pages"],
                                            parent_identity=current["parent_identity"])
            and current["parent_identity"]["prev_cutoff"] == base_doc["prev"]
            and current["parent_identity"]["parent_state_identity"] == base_doc["parent_identity"]
            and current["parent_identity"]["parent_bundle_digest"] == base_doc["parent_bundle_digest"],
            "inconsistent committed snapshot, use new run")
    require(not os.path.lexists(state_dir / gen_dir_name / ".committing"),
            "uncertain current commit, preserve evidence and use new run")

    # Verify every previously registered input page is still intact with identical SHA256
    pages = current.get("pages")
    require(isinstance(pages, dict) and bool(pages), "missing committed page hashes, use new run")
    assert isinstance(pages, dict)
    for rel, exp_sha in pages.items():
        require(isinstance(rel, str) and isinstance(exp_sha, str) and bool(HASH_RE.fullmatch(exp_sha)),
                "corrupt page hash table, use new run")
        p = _check_no_symlinks_under(work_dir / rel, work_dir)
        require(p.exists() and not p.is_symlink(), f"frozen page removed: {rel}")
        require(sha(read(p, root=work_dir)) == exp_sha, f"frozen page modified: {rel}")

    require(isinstance(current.get("choices"), dict)
            and isinstance(current.get("body_digest"), str)
            and bool(HASH_RE.fullmatch(current["body_digest"])),
            "corrupt committed metadata, use new run")
    return current


def _next_generation_number(state_dir: Path, committed_gen: int) -> int:
    highest = committed_gen
    for child in state_dir.iterdir():
        m = GEN_DIR_RE.fullmatch(child.name)
        if m:
            highest = max(highest, int(m.group(1)))
    return highest + 1


def _load_parent_inputs(args: argparse.Namespace, manifest: dict[str, object], pack):
    """Load and strictly verify confirmed Route A parent_state (and paired parent_bundle/brief if supplied)."""
    c = manifest["collection_contract"]
    assert isinstance(c, dict)
    parent_state = None
    parent_bundle = None
    if args.parent_state is not None:
        raw_state = read(args.parent_state)
        parent_state = pack.validate_parent_state(
            loads(raw_state),
            profile=args.profile,
            environment=c["environment"],
        )
        lc = parent_state["last_confirmed"]
        if lc is not None and not lc.get("summary_only", False):
            require(args.parent_bundle is not None,
                    "missing --parent-bundle for in-retention non-summary parent state")
            if lc.get("brief_sha256") is not None:
                require(args.parent_brief is not None,
                        "missing --parent-brief for in-retention non-summary parent state")
        if args.parent_bundle is not None:
            require(lc is not None and not lc.get("summary_only", False),
                    "unexpected --parent-bundle for initial or summary_only parent state")
            raw_pb = read(args.parent_bundle)
            require(sha(raw_pb) == lc["bundle_sha256"], "parent bundle SHA-256 mismatch against parent state")
            pb_doc = loads(raw_pb)
            bv = pb_doc.get("bundle_version") if isinstance(pb_doc, dict) else None
            require(bv == lc["bundle_version"], "parent bundle version mismatch against parent state")
            parent_bundle = pack.validate(
                pb_doc,
                profile=args.profile,
                date=lc["report_date"],
                environment=c["environment"] if bv == 3 else None,
            )
            require(parent_bundle["verification"]["brief_sha256"] == lc.get("brief_sha256"),
                    "parent brief not bound to bundle")
            if bv == 3:
                require(parent_bundle["audit"]["sequence"] == lc["sequence"]
                        and parent_bundle["coverage_detail"]["effective_cutoff"] == lc.get("effective_cutoff"),
                        "parent sequence or cutoff mismatch")
            if lc.get("run_id") is not None:
                require(parent_bundle["audit"]["run_id"] == lc["run_id"], "parent bundle run_id mismatch")
            if lc.get("contract_sha256") is not None:
                require(parent_bundle["audit"]["contract_sha256"] == lc["contract_sha256"],
                        "parent bundle contract_sha256 mismatch")
        if args.parent_brief is not None:
            require(lc is not None and not lc.get("summary_only", False) and lc.get("brief_sha256"),
                    "unexpected --parent-brief for parent state")
            raw_pbr = read(args.parent_brief)
            require(sha(raw_pbr) == lc["brief_sha256"], "parent brief SHA-256 mismatch against parent state")
    else:
        if args.parent_bundle is not None:
            raw_pb = read(args.parent_bundle)
            pb_doc = loads(raw_pb)
            bv = pb_doc.get("bundle_version") if isinstance(pb_doc, dict) else None
            require(bv in (2, 3), "parent bundle must be version 2 or 3")
            parent_bundle = pack.validate(
                pb_doc,
                profile=args.profile,
                environment=c["environment"] if bv == 3 else None,
            )
            if args.parent_brief is not None:
                raw_pbr = read(args.parent_brief)
                require(sha(raw_pbr) == parent_bundle["verification"]["brief_sha256"],
                        "parent brief SHA-256 mismatch against parent bundle")
        else:
            require(args.parent_brief is None, "--parent-brief requires --parent-bundle")
    return parent_state, parent_bundle


def _verify_existing_candidate(
    cand_dir: Path,
    *,
    run_id: str,
    profile: str,
    environment: str,
    release_id: str,
    contract_sha256: str,
    expected_brief_bytes: bytes,
    expected_body_digest: str,
    pack,
) -> dict[str, object]:
    """Verify an already-published candidate directory for exact idempotent readback."""
    idx_path = _check_no_symlinks_under(cand_dir / "candidate.json", cand_dir)
    require(idx_path.exists() and not idx_path.is_symlink(),
            "incomplete or interrupted candidate directory without candidate.json; use new run")
    idx = loads(read(idx_path, root=cand_dir, require_owner=True))
    require(isinstance(idx, dict)
            and idx.get("schema_version") == 1
            and idx.get("bundle_version") == 3
            and idx.get("profile") == profile
            and idx.get("environment") == environment
            and idx.get("release_id") == release_id
            and idx.get("run_id") == run_id
            and idx.get("contract_sha256") == contract_sha256,
            "existing candidate index identity mismatch")
    assert isinstance(idx, dict)
    brief_path = _check_no_symlinks_under(cand_dir / "brief.md", cand_dir)
    bundle_path = _check_no_symlinks_under(cand_dir / "bundle.json", cand_dir)
    cand_brief_bytes = read(brief_path, root=cand_dir, require_owner=True)
    cand_bundle_bytes = read(bundle_path, root=cand_dir, require_owner=True)
    require(cand_brief_bytes == expected_brief_bytes,
            "cannot overwrite existing candidate with different brief")
    require(idx["brief"] == {"path": "brief.md", "sha256": sha(cand_brief_bytes), "bytes": len(cand_brief_bytes)}
            and idx["bundle"] == {"path": "bundle.json", "sha256": sha(cand_bundle_bytes), "bytes": len(cand_bundle_bytes)},
            "existing candidate file hash/size mismatch")
    cand_doc = pack.validate(loads(cand_bundle_bytes), profile=profile, environment=environment)
    require(digest(idx) == digest(_candidate_index(cand_doc, cand_brief_bytes, cand_bundle_bytes)),
            "existing candidate index mismatch")
    require(cand_doc["verification"]["body_sha256"] == expected_body_digest
            and cand_doc["verification"]["brief_sha256"] == sha(expected_brief_bytes)
            and cand_doc["verification"]["receipt_sha256"] == idx.get("receipt_sha256"),
            "existing candidate body/receipt mismatch")
    receipt = cand_doc["verification"]
    return dict(
        idempotent=True,
        candidate_dir=str(cand_dir),
        candidate_index_path=str(idx_path),
        path=str(bundle_path),
        bundle_path=str(bundle_path),
        brief_path=str(brief_path),
        file_sha256=sha(cand_bundle_bytes),
        delivery_status=idx["delivery_status"],
        **receipt,
    )


def process(
    args: argparse.Namespace,
    root: Path,
    manifest: dict[str, object],
    manifest_sha: str,
    tools: dict[str, types.ModuleType],
) -> None:
    pack = tools["xwire_bundle"]
    run = tools["xwire_run"]
    lib = tools["legacy_pages"]
    c = manifest["collection_contract"]
    assert isinstance(c, dict)

    work = _check_no_symlinks_under(root / "runs" / args.run_id, root)
    require(work.is_dir() and all(not f.is_symlink() for f in work.rglob("*")), "unsafe input")
    # Reject legacy/stray control files mixed into runs/<run_id>/
    for name in LEGACY_CONTAMINATION:
        p = work / name
        require(not p.exists() and not p.is_symlink(),
                f"legacy or stray control file in runs dir ({name}); isolate and use new run")

    state_root = _check_no_symlinks_under(root / "state", root)
    _ensure_private_dir(state_root, mode=0o700)
    state_dir = _check_no_symlinks_under(state_root / args.run_id, state_root)
    sealing = args.action == "seal"

    current_path = state_dir / "current.json"
    baseline_path = state_dir / "baseline.json"

    committed: dict[str, object] | None = None
    if current_path.exists() or current_path.is_symlink():
        committed = _verify_committed_state(state_dir, work, manifest, manifest_sha, args.run_id, args.profile)
    else:
        require(not sealing, "preview required")
        require(state_dir.is_dir() and not any(state_dir.iterdir()),
                "interrupted first-generation state without current.json; preserve evidence and use new run")

    candidates_root = _check_no_symlinks_under(root / "candidates", root)
    _ensure_private_dir(candidates_root, mode=0o700)
    cand_dir = _check_no_symlinks_under(candidates_root / args.run_id, candidates_root)
    if not sealing:
        require(not os.path.lexists(cand_dir), "run already sealed")

    parent_state, parent_bundle = _load_parent_inputs(args, manifest, pack)
    prev_eval = {"choices": committed["choices"]} if committed is not None else None
    body, fixed, choices = run.evaluate(args, work, manifest, lib, parent_state, parent_bundle, prev_eval)

    # Verify immutable first-gen baseline and append-only frozen pages
    current_pages = {
        r["path"]: r["sha256"]
        for r in body["audit"]["pages"]
        if "prior_run" not in r
    }
    if committed is not None:
        base_doc = loads(read(baseline_path, root=state_dir, require_owner=True))
        require(base_doc == fixed and digest(fixed) == committed["baseline"]["digest"],  # type: ignore[index]
                "preview baseline changed")
        for rel, old_sha in committed["pages"].items():  # type: ignore[union-attr]
            require(current_pages.get(rel) == old_sha, f"frozen page changed or missing: {rel}")

    body_dig = digest(body)
    fixed_dig = digest(fixed)

    if not sealing:
        if committed is None:
            # Preserve evidence even if chmod or the first baseline link fails.
            (state_dir / ".started").mkdir(mode=0o700)
            fsync_dir(state_dir)
            baseline_bytes = (json.dumps(fixed, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
            baseline_sha = write_readonly_exclusive(baseline_path, baseline_bytes, mode=0o400)
            next_gen = 1
        else:
            baseline_sha = str(committed["baseline"]["sha256"])  # type: ignore[index]
            next_gen = _next_generation_number(state_dir, int(committed["generation"]))  # type: ignore[arg-type]

        gen_name = f"gen_{next_gen:04d}"
        gen_dir = _check_no_symlinks_under(state_dir / gen_name, state_dir)
        gen_dir.mkdir(mode=0o700, exist_ok=False)

        summary_path = gen_dir / "summary.json"
        digest_path = gen_dir / "digest.md"
        snapshot_path = gen_dir / "snapshot.json"

        summary_bytes = (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        digest_bytes = run.reader(body, args, lib).encode("utf-8")
        parent_identity = {
            "prev_cutoff": args.prev_cutoff,
            "parent_state_identity": fixed["parent_identity"],
            "parent_bundle_digest": fixed["parent_bundle_digest"],
        }
        snapshot_doc = {
            "parent_identity": parent_identity,
            "generation": next_gen,
            "body": body_dig,
            "fixed": fixed_dig,
            "choices": choices,
            "pages": current_pages,
        }
        snapshot_bytes = (json.dumps(snapshot_doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")

        summary_sha = atomic_write_bytes(summary_path, summary_bytes, mode=0o600)
        digest_sha = atomic_write_bytes(digest_path, digest_bytes, mode=0o600)
        snapshot_sha = atomic_write_bytes(snapshot_path, snapshot_bytes, mode=0o600)
        fsync_dir(gen_dir)

        current_doc = {
            "schema_version": 1,
            "run_id": args.run_id,
            "profile": args.profile,
            "release_id": c["release_id"],
            "manifest_sha256": manifest_sha,
            "contract_sha256": manifest["contract_sha256"],
            "generation": next_gen,
            "parent_identity": parent_identity,
            "baseline": {
                "path": "baseline.json",
                "sha256": baseline_sha,
                "digest": fixed_dig,
            },
            "choices": choices,
            "pages": current_pages,
            "body_digest": body_dig,
            "outputs": {
                "generation_dir": gen_name,
                "summary": {"path": f"{gen_name}/summary.json", "sha256": summary_sha},
                "digest": {"path": f"{gen_name}/digest.md", "sha256": digest_sha},
                "snapshot": {"path": f"{gen_name}/snapshot.json", "sha256": snapshot_sha},
            },
        }
        current_bytes = (json.dumps(current_doc, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
        # Only a marker in the pointed-to generation makes the commit uncertain.
        pending = gen_dir / ".committing"
        write_exclusive_bytes(pending, b"pending")
        fsync_dir(state_dir)
        atomic_write_bytes(current_path, current_bytes, mode=0o600)
        pending.unlink()
        fsync_dir(gen_dir)

        out_payload = dict(body["coverage_detail"])
        out_payload.update(
            committed=True,
            generation=next_gen,
            state_dir=str(state_dir),
            current_path=str(current_path),
            summary_path=str(summary_path),
            summary_sha256=summary_sha,
            digest_path=str(digest_path),
            digest_sha256=digest_sha,
            baseline_path=str(baseline_path),
            baseline_sha256=baseline_sha,
        )
        print(json.dumps(out_payload, ensure_ascii=False))
        return

    # Sealing: verify exact match with last committed preview pointer
    assert committed is not None
    require(body_dig == committed["body_digest"]
            and fixed_dig == committed["baseline"]["digest"]  # type: ignore[index]
            and choices == committed["choices"]
            and current_pages == committed["pages"],
            "inputs changed, preview again")
    brief = read(args.brief)

    receipt = dict(check(tools, body, brief), citations_verified=True, checker_version="xwire-3",
                   brief_sha256=sha(brief), body_sha256=body_dig)
    body["verification"] = dict(receipt, receipt_sha256=digest(receipt))
    pack.validate(body, profile=args.profile, environment=c["environment"])
    run.guard(parent_bundle, body)
    rechecked_m, _, rechecked_sha = _preflight_checked(args.manifest, verified=args.verified)
    require(rechecked_m == manifest and rechecked_sha == manifest_sha, "manifest changed")

    # Idempotent readback if this exact run_id was already sealed identically
    if os.path.lexists(cand_dir):
        require(cand_dir.is_dir() and not cand_dir.is_symlink(), "unsafe existing candidate dir")
        idem = _verify_existing_candidate(
            cand_dir,
            run_id=args.run_id,
            profile=args.profile,
            environment=c["environment"],
            release_id=c["release_id"],
            contract_sha256=manifest["contract_sha256"],
            expected_brief_bytes=brief,
            expected_body_digest=body_dig,
            pack=pack,
        )
        require(idem["receipt_sha256"] == body["verification"]["receipt_sha256"], "receipt changed")
        print(json.dumps(idem, ensure_ascii=False))
        return

    raw_bundle = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
    cand_dir.mkdir(mode=0o700, exist_ok=False)
    fsync_dir(candidates_root)

    brief_out = cand_dir / "brief.md"
    bundle_out = cand_dir / "bundle.json"
    idx_out = cand_dir / "candidate.json"

    write_readonly_exclusive(brief_out, brief, mode=0o400)
    bundle_sha = write_readonly_exclusive(bundle_out, raw_bundle, mode=0o400)

    candidate_index = _candidate_index(body, brief, raw_bundle)
    delivery_status = candidate_index["delivery_status"]
    idx_bytes = (json.dumps(candidate_index, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    # Publish candidate.json LAST so partial/crashed candidate dirs are never mistaken for complete.
    atomic_write_bytes(idx_out, idx_bytes, mode=0o600)

    print(json.dumps(dict(
        idempotent=False,
        candidate_dir=str(cand_dir),
        candidate_index_path=str(idx_out),
        path=str(bundle_out),
        bundle_path=str(bundle_out),
        brief_path=str(brief_out),
        file_sha256=bundle_sha,
        delivery_status=delivery_status,
        **receipt,
    ), ensure_ascii=False))


def main(argv: list[str] | None = None, *, verified=None) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "seal", "verify", "init-run", "stage-page"):
        p = subs.add_parser(action, allow_abbrev=False)
        p.add_argument("--manifest", type=Path, required=action != "verify")
        p.add_argument("--profile", required=action != "verify")
        if action in ("seal", "verify"):
            p.add_argument("--brief", type=Path, required=action == "seal")
        if action == "verify":
            p.add_argument("bundle", type=Path)
            p.add_argument("--date")
        elif action == "init-run":
            p.add_argument("--run-id", default="")
        elif action == "stage-page":
            p.add_argument("--run-id", required=True)
            p.add_argument("--relpath", required=True)
            p.add_argument("--source", type=Path, required=True)
        else:
            p.add_argument("--run-id", required=True)
            p.add_argument("--start", required=True)
            p.add_argument("--end", required=True)
            p.add_argument("--prev-cutoff", help="RFC3339, first, or unknown", default="unknown")
            p.add_argument("--parent-state", type=Path, default=None,
                           help="Confirmed Mac parent state.json fixture")
            p.add_argument("--parent-bundle", type=Path, default=None,
                           help="Verified parent bundle JSON matching parent state")
            p.add_argument("--parent-brief", type=Path, default=None,
                           help="Optional verified parent brief Markdown matching parent state")
            p.add_argument("--heavy-authors", default="")
    check_argv = sys.argv if argv is None else argv
    if any(a.split("=")[0] == "--export-bundle" for a in check_argv):
        parser.error("--export-bundle retired: migrate to preview + seal with a v2 manifest")
    args = parser.parse_args(argv)
    if args.action == "verify":
        if verified is not None and args.manifest is None:
            args.manifest = Path(verified[0]["manifest_box_target_path"])
        return verify(args, verified)

    manifest, tools, manifest_sha = _preflight_checked(args.manifest, verified=verified)
    args.verified = verified
    require(args.profile == manifest["profile"], "wrong identity")
    box_workdir = Path(manifest["collection_contract"]["workdir"])

    lock_fd: int | None = None
    if verified is None:
        import fcntl
        _ensure_private_dir(box_workdir, mode=0o700)
        control_dir = _check_no_symlinks_under(box_workdir / "control", box_workdir)
        _ensure_private_dir(control_dir, mode=0o700)
        lock_path = _check_no_symlinks_under(control_dir / "profile.lock", box_workdir)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(lock_fd)
            raise ValueError(f"profile lock busy: {lock_path}") from exc
    try:
        env_root = _check_no_symlinks_under(box_workdir / str(manifest["environment"]) / args.profile, box_workdir)
        _ensure_private_dir(env_root, mode=0o700)

        # Profile lock is held (by bootstrap or direct run) through the entire command.
        if args.action == "init-run":
            _cmd_init_run(args, env_root)
            return 0
        if args.action == "stage-page":
            _cmd_stage_page(args, env_root, tools["xwire_run"], manifest, manifest_sha)
            return 0
        require(bool(RUN_ID_RE.fullmatch(args.run_id)), "wrong identity")
        process(args, env_root, manifest, manifest_sha, tools)
        return 0
    finally:
        if lock_fd is not None:
            try:
                import fcntl
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        sys.exit(f"v2 failed: {exc}")

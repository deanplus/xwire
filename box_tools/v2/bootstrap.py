#!/usr/bin/env python3
"""Independent pure-stdlib trusted bootstrapper for Box v2 isolated execution.

Invoke ONLY after verifying this script's raw bytes SHA-256 against the pinned digest
in the fixed task instruction, and ALWAYS under `python3 -I -B`.

Responsibilities:
- Probe Box storage root capabilities (0700 private dir, owner uid, free space/inodes,
  0400 chmod enforcement, fsync, same-dir atomic replace + parent dir fsync).
- Acquire stable `control/profile.lock` (fail closed on contention/error; never delete
  or rotate the lock file).
- Online mode: double-read release index before and after reading staged release files,
  reject drift, install ONLY into a brand-new `releases/<release_id>/`, write 0400
  `trusted.sha256` and atomic `control/trusted.json`. When `releases/<release_id>/`
  already exists, verify existing files strictly without overwriting unknown drift.
- Offline mode: fail closed on blank Box; allow offline candidate execution ONLY when
  `control/trusted.json` + `releases/<release_id>/trusted.sha256` + entire release tree
  verify 100% with zero stray files, symlinks, or `.pyc` caches.
- Optionally execute `process_x_pages.py` strictly from verified in-memory source bytes.
"""
from __future__ import annotations

import argparse
import errno
import fcntl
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

BOOTSTRAP_PROTOCOL_VERSION = 1
ALLOWED_ENVIRONMENTS = ("shadow", "prod")


def _expected_auth_state(environment: str) -> str:
    return "shadow_only" if environment == "shadow" else "prod_direct"
HASH_RE = re.compile(r"\A[0-9a-f]{64}\Z")
PROFILE_RE = re.compile(r"\A[A-Za-z0-9_-]{1,48}\Z")
RELEASE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
MIN_FREE_BYTES = 32 * 1024 * 1024  # 32 MiB minimum safety margin
MIN_FREE_INODES = 100
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)


def require(ok: object, reason: str) -> None:
    if not ok:
        raise ValueError(reason)


def sha256_bytes(raw: bytes) -> str:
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


def _check_no_symlinks_abs(path: Path) -> None:
    """Reject symlinks on the target and every owned path segment from anchor upward/downward."""
    parts = path.parts
    require(bool(parts) and path.is_absolute(), f"absolute path required: {path}")
    cur = Path(parts[0])
    for part in parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            break
        require(not stat.S_ISLNK(st.st_mode), f"symlink rejected: {cur}")


def _check_no_symlinks_under(path: Path, root: Path) -> Path:
    _check_no_symlinks_abs(root)
    root_resolved = root.resolve()
    rel = path.relative_to(root)
    cur = root_resolved
    for part in rel.parts:
        require(part not in ("", ".", ".."), f"unsafe path segment: {part!r}")
        cur = cur / part
        if cur.exists() or cur.is_symlink():
            st = os.lstat(cur)
            require(not stat.S_ISLNK(st.st_mode), f"symlink rejected: {cur}")
    resolved = cur.resolve()
    require(resolved.is_relative_to(root_resolved), f"path escape: {path}")
    return resolved


def read_regular_nofollow(path: Path, *, root: Path | None = None, require_owner: bool = False) -> bytes:
    if root is not None:
        target = _check_no_symlinks_under(path, root)
    else:
        _check_no_symlinks_abs(path)
        target = path
    fd = os.open(str(target), os.O_RDONLY | O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode), f"not a regular file: {target}")
        if require_owner:
            require(st.st_uid == os.geteuid(), f"unexpected file owner uid={st.st_uid}: {target}")
        with os.fdopen(fd, "rb", closefd=False) as fh:
            return fh.read()
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    parent = path.parent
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
        require(stat.S_IMODE(st.st_mode) == mode, f"mode verification failed on {tmp_path}: {oct(st.st_mode)}")
        os.replace(tmp_name, path)
        fsync_dir(parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_readonly_exclusive(path: Path, data: bytes, *, mode: int = 0o400) -> str:
    """Write temp file -> fsync -> chmod 0400 -> verify mode & readback SHA-256 -> exclusive install."""
    parent = path.parent
    expected_sha = sha256_bytes(data)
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
                f"readonly mode failed: {oct(st.st_mode)}")
        readback = read_regular_nofollow(tmp_path, root=parent, require_owner=True)
        require(sha256_bytes(readback) == expected_sha, "readback digest mismatch")
        os.link(tmp_name, str(path))
        os.unlink(tmp_name)
        fsync_dir(parent)
        return expected_sha
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ensure_private_dir(path: Path, *, mode: int = 0o700) -> None:
    _check_no_symlinks_abs(path)
    if path.exists():
        st = os.lstat(path)
        require(stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode), f"not a directory: {path}")
        require(st.st_uid == os.geteuid(), f"directory owned by uid={st.st_uid}, expected {os.geteuid()}: {path}")
        require(stat.S_IMODE(st.st_mode) == mode, f"unsafe private directory permissions: {path}")
    else:
        path.mkdir(parents=True, mode=mode)
        os.chmod(path, mode)
        st = os.lstat(path)
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and stat.S_IMODE(st.st_mode) == mode,
                f"failed to create private 0700 dir {path}: mode={oct(st.st_mode)} uid={st.st_uid}")
        fsync_dir(path.parent)


def probe_storage_capabilities(box_workdir: Path, *, min_free_bytes: int = MIN_FREE_BYTES) -> dict[str, object]:
    """Verify Box storage root meets ext4-like POSIX durability, permission, and capacity invariants."""
    raw_str = str(box_workdir)
    require(box_workdir.is_absolute() and ".." not in box_workdir.parts and box_workdir != Path("/"),
            "unsafe workdir")
    require(raw_str != "/cursor/stores" and not raw_str.startswith("/cursor/stores/"),
            "unsupported fuse.agent-store workdir")
    ensure_private_dir(box_workdir, mode=0o700)
    control_dir = box_workdir / "control"
    ensure_private_dir(control_dir, mode=0o700)

    vfs = os.statvfs(str(control_dir))
    avail_bytes = int(vfs.f_bavail) * int(vfs.f_frsize or vfs.f_bsize)
    avail_inodes = int(vfs.f_favail)
    require(avail_bytes >= min_free_bytes, f"insufficient free space: {avail_bytes} < {min_free_bytes}")
    require(avail_inodes == 0 or avail_inodes >= MIN_FREE_INODES, f"insufficient free inodes: {avail_inodes}")
    # Note: fuse.agent-store reports blocks==0 and avail_bytes==0; caught by avail_bytes check above.
    require(int(vfs.f_blocks) > 0, "invalid filesystem statvfs (blocks=0)")

    probe_dir = control_dir / f".cap_probe_{os.getpid()}_{secrets.token_hex(6)}"
    probe_dir.mkdir(mode=0o700, exist_ok=False)
    try:
        # 1) Write + fsync + readback + same-dir atomic replace + parent dir fsync
        target = probe_dir / "replace.txt"
        payload1 = b"xwire-cap-probe-v1-" + secrets.token_bytes(32)
        payload2 = b"xwire-cap-probe-v2-" + secrets.token_bytes(32)
        atomic_write_bytes(target, payload1, mode=0o600)
        require(read_regular_nofollow(target, root=probe_dir, require_owner=True) == payload1,
                "probe readback 1 mismatch")
        atomic_write_bytes(target, payload2, mode=0o600)
        require(read_regular_nofollow(target, root=probe_dir, require_owner=True) == payload2,
                "probe readback 2 mismatch")

        # 2) Exclusive readonly 0400 file + permission verification
        ro_target = probe_dir / "readonly.txt"
        write_readonly_exclusive(ro_target, payload1, mode=0o400)
        st_ro = os.lstat(ro_target)
        require(stat.S_IMODE(st_ro.st_mode) == 0o400, f"0400 mode did not stick: {oct(st_ro.st_mode)}")
        if os.geteuid() != 0:
            write_blocked = False
            try:
                fd_w = os.open(str(ro_target), os.O_WRONLY | O_NOFOLLOW)
                os.close(fd_w)
            except PermissionError:
                write_blocked = True
            require(write_blocked, "0400 file unexpectedly writable by non-root")
        # Exclusive link onto existing target must fail with FileExistsError
        dup_blocked = False
        try:
            write_readonly_exclusive(ro_target, payload2, mode=0o400)
        except FileExistsError:
            dup_blocked = True
        require(dup_blocked, "exclusive install failed to reject existing target")
    finally:
        for child in list(probe_dir.iterdir()):
            try:
                os.chmod(child, 0o600)
            except OSError:
                pass
            try:
                child.unlink()
            except OSError:
                pass
        try:
            probe_dir.rmdir()
        except OSError:
            pass
    return {"ok": True, "avail_bytes": avail_bytes, "avail_inodes": avail_inodes}


class StableProfileLock:
    """Exclusive non-blocking flock on `<box_workdir>/control/profile.lock`.

    Never deletes, unlinks, renames, or rotates the lock file.
    """

    def __init__(self, box_workdir: Path):
        self.control_dir = box_workdir / "control"
        self.lock_path = self.control_dir / "profile.lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        ensure_private_dir(self.control_dir, mode=0o700)
        if self.lock_path.exists() or self.lock_path.is_symlink():
            st = os.lstat(self.lock_path)
            require(not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode), "unsafe profile.lock")
            require(st.st_uid == os.geteuid(), "profile.lock wrong owner")
        initialized = os.path.lexists(self.control_dir / "trusted.json") or (self.control_dir.parent / "releases").exists()
        flags = os.O_RDWR | O_NOFOLLOW | (0 if initialized else os.O_CREAT)
        fd = os.open(str(self.lock_path), flags, 0o600)
        try:
            st = os.fstat(fd)
            require(stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid(), "unsafe profile.lock fd")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EBUSY):
                    raise ValueError(f"profile lock busy ({errno.errorcode.get(exc.errno, exc.errno)})") from exc
                raise ValueError(f"profile lock failed ({exc})") from exc
            require(os.path.samestat(st, os.lstat(self.lock_path)), "profile.lock changed")
            fsync_dir(self.control_dir)
            # A second independent open must be excluded even within this process.
            other = os.open(str(self.lock_path), os.O_RDWR | O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    require(exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK), "ambiguous lock result")
                else:
                    raise ValueError("profile lock does not exclude another holder")
            finally:
                os.close(other)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self) -> "StableProfileLock":
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def _validate_release_index(
    idx: object,
    *,
    profile: str,
    environment: str,
    box_workdir: str,
    self_sha256: str,
) -> dict[str, object]:
    require(isinstance(idx, dict), "release index must be a JSON object")
    assert isinstance(idx, dict)
    require(idx.get("schema_version") == 1, "unsupported release index schema_version")
    require(idx.get("bootstrap_protocol_version") == BOOTSTRAP_PROTOCOL_VERSION,
            "bootstrap_protocol_version mismatch")
    require(isinstance(idx.get("bootstrap_sha256"), str) and idx["bootstrap_sha256"] == self_sha256,
            "release index bootstrap_sha256 mismatch")
    require(idx.get("profile") == profile, "release index profile mismatch")
    require(idx.get("environment") == environment and environment in ALLOWED_ENVIRONMENTS,
            "release index environment mismatch")
    require(idx.get("authorized_state") == _expected_auth_state(environment), "unauthorized release state")
    rel_id = idx.get("release_id")
    require(isinstance(rel_id, str) and bool(RELEASE_ID_RE.fullmatch(rel_id)), "invalid release_id")
    require(idx.get("box_workdir") == box_workdir, "release index box_workdir mismatch")
    expected_release_dir = f"{box_workdir}/releases/{rel_id}"
    require(idx.get("release_dir") == expected_release_dir, "release index release_dir mismatch")
    for hkey in ("manifest_sha256", "contract_sha256", "prompt_sha256", "roster_sha256"):
        val = idx.get(hkey)
        require(isinstance(val, str) and bool(HASH_RE.fullmatch(val)), f"invalid {hkey}")
    manifest_rel = idx.get("manifest_relpath")
    require(manifest_rel == f"manifest-{profile}.json", "invalid manifest_relpath")
    files = idx.get("files")
    require(isinstance(files, dict) and bool(files), "release index missing files map")
    return idx


def _expected_release_entries(manifest: dict[str, object], box_workdir: str, release_dir: str) -> dict[str, str]:
    """Return {relpath_under_release_dir: expected_sha256} for the complete release set."""
    c = manifest.get("collection_contract")
    require(isinstance(c, dict), "missing collection_contract")
    assert isinstance(c, dict)
    profile = manifest.get("profile")
    require(manifest.get("schema_version") == 2 and c.get("version") == 2, "unsupported manifest/contract version")
    require(c.get("profile") == profile and c.get("environment") in ALLOWED_ENVIRONMENTS
            and c.get("mode") == c.get("environment") and c.get("connector") == "free_x_mcp",
            "invalid contract identity")
    require(c.get("workdir") == box_workdir and c.get("release_dir") == release_dir, "contract path mismatch")
    require(manifest.get("environment") == c["environment"]
            and manifest.get("release_id") == c.get("release_id") == Path(release_dir).name
            and c.get("control_dir") == f"{box_workdir}/control"
            and c.get("lock_path") == f"{box_workdir}/control/profile.lock"
            and manifest["bootstrap"]["protocol_version"] == c.get("bootstrap_protocol_version")
            == BOOTSTRAP_PROTOCOL_VERSION, "release identity mismatch")
    require(manifest.get("contract_sha256") == digest(c), "contract_sha256 mismatch")
    manifest_target = manifest.get("manifest_box_target_path")
    require(manifest_target == f"{release_dir}/manifest-{profile}.json", "manifest_box_target_path mismatch")

    prompt_meta = manifest.get("prompt")
    roster_meta = manifest.get("roster")
    runtime_deps = manifest.get("runtime_deps")
    require(isinstance(prompt_meta, dict) and isinstance(roster_meta, dict) and isinstance(runtime_deps, list),
            "malformed manifest artifacts")

    rel_root = Path(release_dir)
    entries: dict[str, str] = {}
    dep_names: set[str] = set()
    for item in [dict(prompt_meta, name="prompt"), dict(roster_meta, name="roster"), *runtime_deps]:
        require(isinstance(item, dict), "malformed dep entry")
        name = item.get("name")
        target = item.get("box_target_path")
        expected_sha = item.get("sha256")
        require(isinstance(name, str) and name not in dep_names, f"duplicate dep {name!r}")
        require(item.get("required", True) is True, f"dep not required: {name!r}")
        require(isinstance(target, str) and isinstance(expected_sha, str) and bool(HASH_RE.fullmatch(expected_sha)),
                f"invalid dep target/hash: {name!r}")
        t_path = Path(target)
        require(t_path.is_absolute() and ".." not in t_path.parts and t_path.is_relative_to(rel_root),
                f"target escapes release_dir: {target!r}")
        rel = str(t_path.relative_to(rel_root))
        require(rel not in entries and not rel.startswith("."), f"target collision or hidden path: {rel!r}")
        entries[rel] = expected_sha
        dep_names.add(name)
    required_names = {"prompt", "roster", "process_x_pages", "check_links", "check_authors",
                      "xwire_bundle", "xwire_run", "legacy_pages"}
    require(required_names <= dep_names, f"missing required release deps: {sorted(required_names - dep_names)}")
    return entries


def _scan_dir_strict_no_extras(release_dir: Path, expected_relpaths: set[str]) -> dict[str, bytes]:
    """Walk release_dir via O_DIRECTORY|O_NOFOLLOW fds; reject symlinks, .pyc, __pycache__, and extra files."""
    dir_fd = os.open(str(release_dir), os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
    try:
        root_stat = os.fstat(dir_fd)
        require(root_stat.st_uid == os.geteuid(), "release_dir wrong owner")
        found: dict[str, bytes] = {}

        def _walk(cur_fd: int, prefix: str) -> None:
            for name in sorted(os.listdir(cur_fd)):
                require(name != "__pycache__" and not name.endswith((".pyc", ".pyo")),
                        f"bytecode cache forbidden in release_dir: {prefix}{name}")
                st = os.lstat(name, dir_fd=cur_fd)
                require(not stat.S_ISLNK(st.st_mode), f"symlink forbidden in release_dir: {prefix}{name}")
                require(st.st_uid == os.geteuid(), f"wrong owner in release_dir: {prefix}{name}")
                rel = f"{prefix}{name}"
                if stat.S_ISDIR(st.st_mode):
                    require(any(p.startswith(rel + "/") for p in expected_relpaths), "unexpected directory")
                    sub_fd = os.open(name, os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW, dir_fd=cur_fd)
                    try:
                        _walk(sub_fd, rel + "/")
                    finally:
                        os.close(sub_fd)
                elif stat.S_ISREG(st.st_mode):
                    require(rel in expected_relpaths, f"unexpected file in release_dir: {rel}")
                    f_fd = os.open(name, os.O_RDONLY | O_NOFOLLOW, dir_fd=cur_fd)
                    try:
                        f_st = os.fstat(f_fd)
                        require(stat.S_ISREG(f_st.st_mode) and f_st.st_uid == os.geteuid(),
                                f"unsafe file in release_dir: {rel}")
                        with os.fdopen(f_fd, "rb", closefd=False) as fh:
                            found[rel] = fh.read()
                    finally:
                        os.close(f_fd)
                else:
                    raise ValueError(f"unsupported file type in release_dir: {rel}")

        _walk(dir_fd, "")
        # Re-verify path was not swapped while walking
        path_stat = os.lstat(release_dir)
        require((path_stat.st_dev, path_stat.st_ino) == (root_stat.st_dev, root_stat.st_ino),
                "release_dir swapped during verification")
    finally:
        os.close(dir_fd)
    missing = expected_relpaths - set(found)
    require(not missing, f"missing files in release_dir: {sorted(missing)}")
    return found


def verify_installed_release(
    *,
    box_workdir: Path,
    profile: str,
    environment: str,
    release_id: str,
    expected_manifest_sha256: str,
) -> tuple[dict[str, object], dict[str, bytes]]:
    """Verify an already-installed `releases/<release_id>/` strictly from open fds."""
    release_dir = box_workdir / "releases" / release_id
    require(release_dir.exists() and not release_dir.is_symlink(), f"release_dir missing: {release_dir}")
    manifest_rel = f"manifest-{profile}.json"
    _check_no_symlinks_abs(release_dir)
    require(stat.S_IMODE(os.lstat(release_dir / "trusted.sha256").st_mode) == 0o400,
            "unsafe trusted.sha256 permissions")
    trusted_bytes = read_regular_nofollow(release_dir / "trusted.sha256", root=release_dir, require_owner=True)
    require(trusted_bytes.decode("utf-8").strip() == expected_manifest_sha256,
            "release trusted.sha256 mismatch")
    manifest_bytes = read_regular_nofollow(release_dir / manifest_rel, root=release_dir, require_owner=True)
    require(sha256_bytes(manifest_bytes) == expected_manifest_sha256, "manifest sha256 mismatch")
    manifest = loads(manifest_bytes)
    require(isinstance(manifest, dict), "manifest must be JSON object")
    assert isinstance(manifest, dict)
    expected_entries = _expected_release_entries(manifest, str(box_workdir), str(release_dir))
    expected_relpaths = set(expected_entries) | {manifest_rel, "trusted.sha256"}
    loaded = _scan_dir_strict_no_extras(release_dir, expected_relpaths)
    require(sha256_bytes(loaded[manifest_rel]) == expected_manifest_sha256, "manifest changed during scan")
    require(loaded["trusted.sha256"].decode("utf-8").strip() == expected_manifest_sha256,
            "trusted.sha256 changed during scan")
    for rel, exp_sha in expected_entries.items():
        require(sha256_bytes(loaded[rel]) == exp_sha, f"drift in installed release: {rel}")
    prompt_rel = str(Path(manifest["prompt"]["box_target_path"]).relative_to(release_dir))
    require(str(manifest["contract_sha256"]).encode("utf-8") in loaded[prompt_rel], "mixed prompt contract")
    return manifest, loaded


def bootstrap_online(
    *,
    box_workdir: Path,
    profile: str,
    environment: str,
    machine_id: str,
    index_source: Path,
    staging_dir: Path,
    self_sha256: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, bytes]]:
    idx_bytes_1 = read_regular_nofollow(index_source)
    idx1 = _validate_release_index(
        loads(idx_bytes_1),
        profile=profile,
        environment=environment,
        box_workdir=str(box_workdir),
        self_sha256=self_sha256,
    )
    require(idx1.get("machine_id") == machine_id, "release index machine mismatch")
    release_id = str(idx1["release_id"])
    expected_manifest_sha = str(idx1["manifest_sha256"])
    manifest_rel = str(idx1["manifest_relpath"])

    # Read staged manifest and all release files from staging_dir (rejecting symlinks & escapes)
    _check_no_symlinks_abs(staging_dir)
    require(staging_dir.is_dir() and not staging_dir.is_symlink(), f"invalid staging_dir: {staging_dir}")
    staged_manifest_bytes = read_regular_nofollow(staging_dir / manifest_rel, root=staging_dir)
    require(sha256_bytes(staged_manifest_bytes) == expected_manifest_sha, "staged manifest sha256 mismatch")
    manifest = loads(staged_manifest_bytes)
    require(isinstance(manifest, dict), "staged manifest not JSON object")
    assert isinstance(manifest, dict)
    release_dir = box_workdir / "releases" / release_id
    require(manifest.get("profile") == profile and manifest["bootstrap"]["sha256"] == self_sha256,
            "manifest task identity mismatch")
    expected_entries = _expected_release_entries(manifest, str(box_workdir), str(release_dir))
    require(manifest.get("contract_sha256") == idx1["contract_sha256"], "index/manifest contract mismatch")
    require(manifest["prompt"]["sha256"] == idx1["prompt_sha256"], "index/manifest prompt mismatch")
    require(manifest["roster"]["sha256"] == idx1["roster_sha256"], "index/manifest roster mismatch")

    index_files = idx1["files"]
    assert isinstance(index_files, dict)
    require(set(index_files) == set(expected_entries) | {manifest_rel}, "index file set mismatch")
    staged_bytes = _scan_dir_strict_no_extras(staging_dir, set(index_files))
    for rel, exp_sha in {**expected_entries, manifest_rel: expected_manifest_sha}.items():
        require(index_files[rel] == {"sha256": exp_sha, "box_target_path": str(release_dir / rel)},
                f"index file metadata mismatch: {rel}")
        require(sha256_bytes(staged_bytes[rel]) == exp_sha, f"staged file hash mismatch: {rel}")
    prompt_rel = str(Path(manifest["prompt"]["box_target_path"]).relative_to(release_dir))
    require(str(manifest["contract_sha256"]).encode("utf-8") in staged_bytes[prompt_rel],
            "staged prompt missing contract_sha256")

    # Second read of release index: reject any drift during fetch/staging
    idx_bytes_2 = read_regular_nofollow(index_source)
    require(idx_bytes_2 == idx_bytes_1, "release index drifted between reads")

    releases_root = box_workdir / "releases"
    ensure_private_dir(releases_root, mode=0o700)

    if release_dir.exists() or release_dir.is_symlink():
        # Existing release dir: NEVER overwrite unknown drift with newly downloaded files.
        verified_manifest, loaded = verify_installed_release(
            box_workdir=box_workdir,
            profile=profile,
            environment=environment,
            release_id=release_id,
            expected_manifest_sha256=expected_manifest_sha,
        )
        installed_new = False
    else:
        # Install cleanly into a brand-new temp dir under releases/, then publish exclusively.
        stage_install = releases_root / f".install_{release_id}_{secrets.token_hex(6)}"
        stage_install.mkdir(mode=0o700, exist_ok=False)
        try:
            for rel, raw in sorted(staged_bytes.items()):
                dst = _check_no_symlinks_under(stage_install / rel, stage_install)
                dst.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                atomic_write_bytes(dst, raw, mode=0o400)
            write_readonly_exclusive(
                stage_install / "trusted.sha256",
                (expected_manifest_sha + "\n").encode("utf-8"),
                mode=0o400,
            )
            fsync_dir(stage_install)
            try:
                os.rename(str(stage_install), str(release_dir))
            except OSError as exc:
                raise ValueError(f"failed to install new release {release_id}: {exc}") from exc
            fsync_dir(releases_root)
        except Exception:
            for root_d, dirs, files in os.walk(stage_install, topdown=False):
                for fn in files:
                    p = Path(root_d) / fn
                    try:
                        os.chmod(p, 0o600)
                        p.unlink()
                    except OSError:
                        pass
                for dn in dirs:
                    try:
                        (Path(root_d) / dn).rmdir()
                    except OSError:
                        pass
            try:
                stage_install.rmdir()
            except OSError:
                pass
            raise
        verified_manifest, loaded = verify_installed_release(
            box_workdir=box_workdir,
            profile=profile,
            environment=environment,
            release_id=release_id,
            expected_manifest_sha256=expected_manifest_sha,
        )
        installed_new = True

    trusted_record = {
        "schema_version": 1,
        "bootstrap_protocol_version": BOOTSTRAP_PROTOCOL_VERSION,
        "bootstrap_sha256": self_sha256,
        "machine_id": machine_id,
        "profile": profile,
        "environment": environment,
        "authorized_state": _expected_auth_state(environment),
        "box_workdir": str(box_workdir),
        "release_id": release_id,
        "release_dir": str(release_dir),
        "manifest_box_target_path": str(release_dir / manifest_rel),
        "manifest_sha256": expected_manifest_sha,
        "contract_sha256": str(verified_manifest["contract_sha256"]),
    }
    atomic_write_bytes(
        box_workdir / "control" / "trusted.json",
        (json.dumps(trusted_record, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8"),
        mode=0o600,
    )
    info = {
        "mode": "online",
        "offline_candidate_only": False,
        "installed_new": installed_new,
        "release_id": release_id,
        "manifest_path": str(release_dir / manifest_rel),
        "manifest_sha256": expected_manifest_sha,
        "contract_sha256": str(verified_manifest["contract_sha256"]),
        "trusted_record_path": str(box_workdir / "control" / "trusted.json"),
    }
    return info, verified_manifest, loaded


def bootstrap_offline(
    *,
    box_workdir: Path,
    profile: str,
    environment: str,
    machine_id: str,
    self_sha256: str,
) -> tuple[dict[str, object], dict[str, object], dict[str, bytes]]:
    trusted_path = box_workdir / "control" / "trusted.json"
    require(trusted_path.exists() and not trusted_path.is_symlink(),
            "offline blocked: blank Box has no trusted baseline")
    rec = loads(read_regular_nofollow(trusted_path, root=box_workdir, require_owner=True))
    require(isinstance(rec, dict), "corrupt control/trusted.json")
    assert isinstance(rec, dict)
    require(rec.get("schema_version") == 1
            and rec.get("bootstrap_protocol_version") == BOOTSTRAP_PROTOCOL_VERSION
            and rec.get("bootstrap_sha256") == self_sha256
            and rec.get("machine_id") == machine_id
            and rec.get("profile") == profile
            and rec.get("environment") == environment
            and rec.get("authorized_state") == _expected_auth_state(environment)
            and rec.get("box_workdir") == str(box_workdir),
            "offline trusted.json identity mismatch")
    release_id = rec.get("release_id")
    expected_manifest_sha = rec.get("manifest_sha256")
    require(isinstance(release_id, str) and bool(RELEASE_ID_RE.fullmatch(release_id)), "invalid trusted release_id")
    require(isinstance(expected_manifest_sha, str) and bool(HASH_RE.fullmatch(expected_manifest_sha)),
            "invalid trusted manifest_sha256")
    verified_manifest, loaded = verify_installed_release(
        box_workdir=box_workdir,
        profile=profile,
        environment=environment,
        release_id=release_id,
        expected_manifest_sha256=expected_manifest_sha,
    )
    require(rec.get("release_dir") == str(box_workdir / "releases" / release_id)
            and rec.get("manifest_box_target_path") == verified_manifest["manifest_box_target_path"]
            and verified_manifest["bootstrap"]["sha256"] == self_sha256, "offline release identity mismatch")
    require(verified_manifest.get("contract_sha256") == rec.get("contract_sha256"),
            "offline contract_sha256 mismatch")
    info = {
        "mode": "offline",
        "offline_candidate_only": True,
        "installed_new": False,
        "release_id": release_id,
        "manifest_path": str(box_workdir / "releases" / release_id / f"manifest-{profile}.json"),
        "manifest_sha256": expected_manifest_sha,
        "contract_sha256": str(verified_manifest["contract_sha256"]),
        "trusted_record_path": str(trusted_path),
    }
    return info, verified_manifest, loaded


def exec_verified_entry(
    manifest: dict[str, object],
    loaded: dict[str, bytes],
    process_args: list[str],
) -> int:
    """Execute verified process_x_pages.py strictly from already-verified in-memory bytes."""
    release_dir = Path(str(manifest["collection_contract"]["release_dir"]))
    dep_map = {d["name"]: d for d in manifest["runtime_deps"]}
    entry_target = Path(dep_map["process_x_pages"]["box_target_path"])
    entry_rel = str(entry_target.relative_to(release_dir))
    entry_bytes = loaded[entry_rel]
    mod = types.ModuleType("xwire_verified_entry")
    mod.__file__ = str(entry_target)
    exec(compile(entry_bytes, str(entry_target), "exec"), mod.__dict__)
    old_argv = sys.argv
    try:
        sys.argv = [str(entry_target), *process_args]
        rc = mod.main(verified=(manifest, loaded))
        return int(rc or 0)
    finally:
        sys.argv = old_argv


def main(argv: list[str] | None = None) -> int:
    require(bool(sys.flags.isolated) and bool(sys.flags.dont_write_bytecode),
            "bootstrap must run with python3 -I -B (isolated mode, no bytecode)")
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--machine-id", required=True)
    parser.add_argument("--profile", required=True)
    parser.add_argument("--environment", default="shadow")
    parser.add_argument("--box-workdir", type=Path, required=True)
    parser.add_argument("--index-source", type=Path)
    parser.add_argument("--staging-dir", type=Path)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--expected-bootstrap-sha256", required=True)
    parser.add_argument("--exec-process", nargs=argparse.REMAINDER,
                        help="Optional args forwarded directly to verified process_x_pages.py")
    args = parser.parse_args(argv)

    require(bool(PROFILE_RE.fullmatch(args.profile)), "invalid profile")
    require(args.environment in ALLOWED_ENVIRONMENTS, "unsupported environment")
    require(bool(HASH_RE.fullmatch(args.expected_bootstrap_sha256)), "invalid bootstrap pin")
    require(bool(args.machine_id.strip()), "invalid machine_id")
    require(args.box_workdir.is_absolute(), "box-workdir must be absolute")

    self_path = Path(__file__)
    if not self_path.is_absolute():
        self_path = (Path.cwd() / self_path)
    self_bytes = read_regular_nofollow(self_path)
    self_sha = sha256_bytes(self_bytes)
    require(self_sha == args.expected_bootstrap_sha256, "bootstrap self sha256 pin mismatch")

    require(args.offline ^ bool(args.index_source), "pass either --index-source + --staging-dir or --offline")
    if args.index_source:
        require(args.staging_dir is not None, "--staging-dir required with --index-source")

    box_workdir = args.box_workdir
    cap = probe_storage_capabilities(box_workdir)
    with StableProfileLock(box_workdir):
        if args.offline:
            info, manifest, loaded = bootstrap_offline(
                box_workdir=box_workdir,
                profile=args.profile,
                environment=args.environment,
                machine_id=args.machine_id,
                self_sha256=self_sha,
            )
        else:
            assert args.index_source is not None and args.staging_dir is not None
            info, manifest, loaded = bootstrap_online(
                box_workdir=box_workdir,
                profile=args.profile,
                environment=args.environment,
                machine_id=args.machine_id,
                index_source=args.index_source,
                staging_dir=args.staging_dir,
                self_sha256=self_sha,
            )

        if args.exec_process:
            proc_args = list(args.exec_process)
            if proc_args and proc_args[0] == "--":
                proc_args = proc_args[1:]
            return exec_verified_entry(manifest, loaded, proc_args)

    info["storage_probe"] = cap
    print(json.dumps(info, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        sys.exit(f"bootstrap failed: {exc}")

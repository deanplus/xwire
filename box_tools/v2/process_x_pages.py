#!/usr/bin/env python3
"""Box v2 preview/seal, plus standalone offline verification on either host."""
import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import sys
import types

HERE = Path(__file__).resolve().parent
if not (HERE / "xwire_bundle.py").exists():
    sys.path.append(str(HERE.parents[1] / "scripts"))
import xwire_bundle as pack
from xwire_bundle import require, loads, digest
import xwire_run as run


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _check_no_symlinks_under(path, root):
    root_resolved = root.resolve()
    rel = path.relative_to(root)
    cur = root_resolved
    for part in rel.parts:
        require(part not in ("", ".", ".."), f"unsafe path {path.name}")
        cur = cur / part
        require(not cur.is_symlink(), f"unsafe path {path.name}")
    resolved = cur.resolve()
    require(resolved.is_relative_to(root_resolved), f"unsafe path {path.name}")
    return resolved


def read(path, *, root=None):
    require(not path.is_symlink(), f"unsafe path {path.name}")
    if root is not None:
        resolved = _check_no_symlinks_under(path, root)
        require(resolved.is_file(), f"unsafe path {path.name}")
        return resolved.read_bytes()
    resolved = path.resolve()
    require(resolved.is_file(), f"unsafe path {path.name}")
    return resolved.read_bytes()


def _local_checker(name):
    direct = HERE / (name + ".py")
    if direct.exists() or direct.is_symlink():
        return read(direct, root=HERE)
    return read(HERE.parent / "tools" / (name + ".py"), root=HERE.parent)


def module(name, raw):
    # Never search sys.path or use stale bytecode for checkers from the manifest.
    obj = types.ModuleType(name)
    exec(compile(raw, name, "exec"), obj.__dict__)
    return obj


def preflight(path, *, bind_runtime=True):
    require(not path.is_symlink(), f"unsafe path {path.name}")
    path = path.resolve()
    raw = read(path)
    m = loads(raw)
    c = m["collection_contract"]
    root = path.parent
    require(m["schema_version"] == c["version"] == 2 and c["mode"] == "shadow"
            and m["profile"] == c["profile"] and c["connector"] == "free_x_mcp"
            and m["contract_sha256"] == digest(c) and Path(c["workdir"]).resolve() == root
            and path == Path(m["manifest_box_target_path"]).resolve()
            and sha(raw) == read(root / "trusted.sha256", root=root).decode().strip(), "untrusted B3 baseline")
    files = {}
    for dep in [dict(m["prompt"], name="prompt"), dict(m["roster"], name="roster"), *m["runtime_deps"]]:
        name = dep["name"]
        target = Path(dep["box_target_path"])
        require(target.is_relative_to(Path(c["workdir"])) and ".." not in target.parts and name not in files
                and dep.get("required", True) is True, "unsafe target")
        mapped = root / target.relative_to(Path(c["workdir"]))
        content = read(mapped, root=root)
        require(sha(content) == dep["sha256"], f"drift: {name}")
        if bind_runtime and name in ("process_x_pages", "xwire_bundle", "xwire_run"):
            require(mapped.resolve() == HERE / (name + ".py"), "mixed runtime")
        files[name] = content
    require(digest(c).encode() in files["prompt"], "mixed prompt")
    if not bind_runtime:
        # Offline manifests are evidence, never an authority to execute downloaded dependencies.
        for name in ("check_links", "check_authors"):
            require(files[name] == _local_checker(name), "untrusted checker version")
        return m, {}
    return m, {n: module(n, files[n]) for n in ("check_links", "check_authors", "legacy_pages")}


def check(tools, doc, brief):
    rows = doc["tweets"] + doc["evidence_tweets"]
    pairs = tools["check_links"].strict_links(brief.decode(), rows)
    return tools["check_authors"].strict_authors(pairs, rows)


def verify(args):
    if args.manifest:
        m, _ = preflight(args.manifest, bind_runtime=False)
        profile = m["profile"]
        require(args.profile is None or args.profile == profile, "profile mismatch")
    else:
        profile = args.profile
    tools = {n: module(n, _local_checker(n)) for n in ("check_links", "check_authors")}
    raw = read(args.bundle)
    doc = pack.validate(loads(raw), profile=profile, date=args.date)
    if args.manifest:
        require(m["contract_sha256"] == doc["audit"]["contract_sha256"], "wrong policy")
    result = dict(integrity=True, file_sha256=sha(raw), brief_hash_match=None, citations_verified=None)
    if args.brief:
        brief = read(args.brief)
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


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("preview", "seal", "verify"):
        p = subs.add_parser(action, allow_abbrev=False)
        p.add_argument("--manifest", type=Path, required=action != "verify")
        p.add_argument("--profile", required=action != "verify")
        if action != "preview":
            p.add_argument("--brief", type=Path, required=action == "seal")
        if action == "verify":
            p.add_argument("bundle", type=Path)
            p.add_argument("--date")
        else:
            p.add_argument("--run-id", required=True)
            p.add_argument("--start", required=True)
            p.add_argument("--end", required=True)
            p.add_argument("--prev-cutoff", help="RFC3339, first, or unknown", default="unknown")
            p.add_argument("--heavy-authors", default="")
    if any(a.split("=")[0] == "--export-bundle" for a in sys.argv):
        parser.error("--export-bundle retired: migrate to preview + seal with a v2 manifest")
    args = parser.parse_args()
    if args.action == "verify":
        return verify(args)
    manifest, tools = preflight(args.manifest)
    manifest_resolved = args.manifest.resolve()
    require(args.profile == manifest["profile"] and pack.match(pack.RUN_ID, args.run_id), "wrong identity")
    box_root = manifest_resolved.parent
    root = _check_no_symlinks_under(box_root / "shadow" / args.profile, box_root)
    _check_no_symlinks_under(root / "runs" / args.run_id, root)
    lock = _check_no_symlinks_under(root / ".lock", root)
    with lock.open("a") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        process(args, root, manifest, tools)


def process(args, root, manifest, tools):
    work = root / "runs" / args.run_id
    lib = tools["legacy_pages"]
    require(work.is_dir() and all(not f.is_symlink() for f in work.rglob("*")), "unsafe input")
    state = work / "preview.json"
    baseline = work / "baseline.json"
    sealing = args.action == "seal"
    require(not sealing or (state.exists() and baseline.exists()), "preview required")
    previous = loads(read(state)) if state.exists() else None
    require((previous is not None) == baseline.exists(), "interrupted baseline, use new run")
    exports = root / "exports"
    require(exports.resolve() == exports, "unsafe exports")
    exports.mkdir(exist_ok=True)
    output = exports / (args.run_id + ".json")
    require(not output.exists() and not output.is_symlink(), "run already sealed")
    last = run.history(exports, args.profile, read)
    body, fixed, choices = run.evaluate(args, work, manifest, lib, last, previous)
    require(not baseline.exists() or loads(read(baseline)) == fixed, "preview baseline changed")
    snapshot = dict(body=digest(body), fixed=digest(fixed), choices=choices)
    if not sealing:
        if not baseline.exists():
            lib.atomic_write_text(baseline, json.dumps(fixed))
            baseline.chmod(0o400)
        lib.atomic_write_text(work / "summary.json", json.dumps(body, ensure_ascii=False, indent=2))
        lib.atomic_write_text(work / "digest.md", run.reader(body, args, lib))
        lib.atomic_write_text(state, json.dumps(snapshot))
        print(json.dumps(body["coverage_detail"], ensure_ascii=False))
        return
    require(snapshot == previous, "inputs changed, preview again")
    brief = read(args.brief)
    receipt = dict(check(tools, body, brief), citations_verified=True, checker_version="xwire-2",
                   brief_sha256=sha(brief), body_sha256=digest(body))
    body["verification"] = dict(receipt, receipt_sha256=digest(receipt))
    pack.validate(body, profile=args.profile)
    run.guard(last, body)
    require(preflight(args.manifest)[0] == manifest, "manifest changed")
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
    lib.atomic_write_text(output, raw)
    print(json.dumps(dict(path=str(output), file_sha256=sha(raw.encode()), **receipt)))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
        sys.exit(f"v2 failed: {exc}")

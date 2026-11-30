#!/usr/bin/env python3
"""Check that supported bootc re-encapsulation preserves the complete active OS.

Chunkah normalizes mtimes and omits container-runtime SELinux/trusted xattrs.
Those are not OS labels: bootc computes labels from the preserved image policy
on import. Live ISO assembly separately applies that policy and tests Enforcing.
https://bootc.dev/bootc/bootc-compatible-images.7.html#selinux
"""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

REMOVED_LABELS = ("ostree.commit", "ostree.final-diffid")


def normalized(value):
    if value in (None, "", [], {}):
        return None
    if isinstance(value, dict):
        return {k: normalized(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [normalized(v) for v in value]
    return value


def validate_config(source, result):
    for key in ("Architecture", "Os", "Variant"):
        if normalized(source.get(key)) != normalized(result.get(key)):
            raise ValueError("Re-encapsulation changed platform field " + key)
    if source.get("Os") != "linux":
        raise ValueError("Expected a Linux image")
    expected = json.loads(json.dumps(source["Config"]))
    labels = expected.setdefault("Labels", {})
    if labels.get("containers.bootc") != "1":
        raise ValueError("Source is not marked as a bootc image")
    for label in REMOVED_LABELS:
        labels.pop(label, None)
    if normalized(expected) != normalized(result["Config"]):
        raise ValueError("Re-encapsulation changed image configuration beyond obsolete OSTree labels")
    for key, value in source.get("Annotations", {}).items():
        if result.get("Annotations", {}).get(key) != value:
            raise ValueError("Re-encapsulation lost image annotation " + key)


def inventory(root):
    """Hash bytes, paths, types, modes, owners and all non-runtime xattrs."""
    result = {}
    hashes = {}
    device = root.stat().st_dev

    def visit(path):
        relative = path.relative_to(root).as_posix()
        info = path.lstat()
        if info.st_dev != device:
            raise ValueError("Unexpected mounted filesystem in image tree: " + relative)
        record = dict(mode=info.st_mode, uid=info.st_uid, gid=info.st_gid)
        record["xattrs"] = {
            key: base64.b64encode(os.getxattr(path, key, follow_symlinks=False)).decode("ascii")
            for key in sorted(os.listxattr(path, follow_symlinks=False))
            if key != "security.selinux" and not key.startswith("trusted.")
        }
        if stat.S_ISREG(info.st_mode):
            inode = (info.st_dev, info.st_ino)
            if inode not in hashes:
                digest = hashlib.sha256()
                with path.open("rb") as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                hashes[inode] = digest.hexdigest()
            record.update(size=info.st_size, sha256=hashes[inode])
        elif stat.S_ISLNK(info.st_mode):
            record["target"] = os.readlink(path)
        elif not stat.S_ISDIR(info.st_mode):
            raise ValueError("Unsupported active filesystem entry: " + relative)
        result[relative] = record
        if stat.S_ISDIR(info.st_mode) and relative != "sysroot":
            for entry in sorted(path.iterdir()):
                visit(entry)

    # The container storage mountpoint's own metadata belongs to the runtime.
    for path in sorted(root.iterdir()):
        visit(path)
    return result


def validate_trees(source_root, result_root):
    sysroot = result_root / "sysroot"
    if not sysroot.is_dir() or sysroot.is_symlink() or any(sysroot.iterdir()):
        raise ValueError("Export must retain an empty /sysroot directory")
    source = inventory(source_root)
    result = inventory(result_root)
    differences = sorted(path for path in source.keys() | result.keys()
                         if source.get(path) != result.get(path))
    if differences:
        raise ValueError("Active OS content or metadata changed: " + repr(differences[:30]))
    digest = hashlib.sha256(json.dumps(source, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return dict(entries=len(source), activeTreeSha256=digest)


def main():
    source_root, result_root = (Path(p) for p in sys.argv[1:3])
    source, result = (json.loads(Path(p).read_text())[0] for p in sys.argv[3:5])
    validate_config(source, result)
    evidence = validate_trees(source_root, result_root)
    evidence.update(sourceImage=source["Id"], resultImage=result["Id"],
                    architecture=result["Architecture"],
                    removedSourcePaths="/sysroot/ descendants only",
                    selinux="Image policy preserved; bootc import computes labels; live ISO relabels before boot")
    print(json.dumps(evidence, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, IndexError) as exc:
        raise SystemExit(str(exc)) from exc

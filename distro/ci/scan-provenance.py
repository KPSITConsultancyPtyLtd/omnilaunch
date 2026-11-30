#!/usr/bin/env python3
"""Record actual RPM versions and map scanned Go objects to active hardlinks.

Run inside the scanned image without networking or writes. Object-store paths
are diagnostic evidence, never a reason to remove or exclude a finding.
"""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys


def rpm_query(argv):
    result = subprocess.run(["rpm", *argv], capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError("RPM query failed: " + result.stderr.strip())
    return result.stdout


def collect(report, root=Path("/"), query=rpm_query):
    root = root.resolve()
    package_rows = query(["-qa", "--qf", "%{NAME}\t%{EPOCHNUM}:%{VERSION}-%{RELEASE}\t%{ARCH}\t%{VENDOR}\n"])
    rpms = []
    for row in package_rows.splitlines():
        name, version, architecture, vendor = row.split("\t", 3)
        rpms.append(dict(name=name, version=version, architecture=architecture, vendor=vendor))
    if not rpms:
        raise ValueError("Scanned image has no installed RPM packages")

    targets = []
    by_inode = {}
    for result in report.get("Results", []):
        if result.get("Type") != "gobinary":
            continue
        relative = PurePosixPath(result["Target"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Unsafe scanner target: " + str(relative))
        path = root / relative
        if not path.resolve().is_relative_to(root):
            raise ValueError("Scanner target escapes the image: " + str(relative))
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Scanned Go target is not a regular file: " + str(relative))
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        target = dict(target=str(relative), sha256=digest.hexdigest(), size=info.st_size,
                      hardlinks=info.st_nlink, active_paths=[])
        targets.append(target)
        by_inode.setdefault((info.st_dev, info.st_ino), []).append(target)

    for directory, _, filenames in os.walk(root / "usr", followlinks=False):
        for filename in filenames:
            path = Path(directory) / filename
            info = path.lstat()
            matched = by_inode.get((info.st_dev, info.st_ino), [])
            if not stat.S_ISREG(info.st_mode) or not matched:
                continue
            active = "/" + path.relative_to(root).as_posix()
            try:
                owner = query(["-qf", active, "--qf", "%{NEVRA}\n"]).strip()
            except ValueError:
                owner = None  # Standalone executables such as Cosign are not RPM-owned.
            for target in matched:
                target["active_paths"].append(dict(path=active, rpm=owner))
    return dict(schemaVersion=1, rpms=sorted(rpms, key=lambda p: (p["name"], p["architecture"])),
                go_binaries=targets)


if __name__ == "__main__":
    try:
        report = json.loads(Path(sys.argv[1]).read_text())
        print(json.dumps(collect(report), indent=2))
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from exc

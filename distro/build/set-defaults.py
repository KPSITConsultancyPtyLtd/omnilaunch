#!/usr/bin/env python3
"""Sets system-wide default apps (users can still change them).

usage: set-defaults.py <file with type=app.desktop lines> [...]

Writes /etc/xdg/mimeapps.list and /etc/xdg/kde-mimeapps.list (KDE reads the second first), keeping any
other defaults already there. In a value, alternatives separated by | pick the first app installed.
Paths can be redirected for tests with OMNILAUNCH_DEFAULTS_ROOT."""
import os
import sys
import tempfile

ROOT = os.environ.get("OMNILAUNCH_DEFAULTS_ROOT", "/")
APP_DIRS = [os.path.join(ROOT, p) for p in (
    "usr/share/applications", "var/lib/flatpak/exports/share/applications")]
TARGETS = [os.path.join(ROOT, "etc/xdg/mimeapps.list"), os.path.join(ROOT, "etc/xdg/kde-mimeapps.list")]


def read_wanted(paths):
    wanted, unavailable = {}, {}
    for path in paths:
        with open(path) as f:
            for line in f:
                line = line.split("#", 1)[0].strip()
                if "=" in line:
                    mime, apps = (s.strip() for s in line.split("=", 1))
                    candidates = [a.strip() for a in apps.split("|")]
                    if any("/" in a or not a.endswith(".desktop") for a in candidates):
                        raise ValueError(f"Invalid desktop application for {mime}")
                    selected = choose(candidates)
                    if selected:
                        wanted[mime] = selected
                    else:
                        unavailable[mime] = candidates
    return wanted, unavailable


def choose(apps):
    for app in apps:
        if any(os.path.exists(os.path.join(d, app)) for d in APP_DIRS):
            return app
    return None


def merge(path, wanted, unavailable):
    lines = []
    if os.path.exists(path):
        with open(path) as f:
            lines = f.read().splitlines()
    out, section = [], None
    for line in lines:
        if line.startswith("["):
            section = line.strip()
        if section == "[Default Applications]" and "=" in line:
            mime, value = (s.strip() for s in line.split("=", 1))
            if mime in wanted:
                continue                                # replaced below
            # Clean up a previous OmniLaunch default whose app was never installed or was removed.
            # Keep unrelated system/admin choices, and never write to the user's own mimeapps.list.
            if mime in unavailable and value.rstrip(";") in unavailable[mime]:
                continue
        out.append(line)
    if "[Default Applications]" not in [l.strip() for l in out]:
        out.append("[Default Applications]")
    i = [l.strip() for l in out].index("[Default Applications]") + 1
    out[i:i] = [f"{m}={a}" for m, a in sorted(wanted.items())]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".mimeapps-", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    wanted, unavailable = read_wanted(argv)
    for target in TARGETS:
        merge(target, wanted, unavailable)
    print(f"{len(wanted)} file types have default apps")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

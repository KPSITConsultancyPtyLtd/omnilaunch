"""Asks before opening an app that was downloaded from the internet, the way each system does for its
own apps. macOS's Gatekeeper and Windows SmartScreen don't check Windows .exe files on a Mac, Android
apps, or Linux AppImages, so without this, double-clicking a downloaded one would run it silently.

Browsers mark downloads: macOS with the com.apple.quarantine attribute, Linux with user.xdg.origin.url,
Windows with a Zone.Identifier stream. Once the user says yes, that file isn't asked about again."""
from __future__ import annotations

import json
import hashlib
import os
import subprocess
import sys

from . import runners
from .detect import open_regular
from .storage import atomic_write, file_lock


def downloaded_from(path: str) -> str | None:
    """Where the file came from ("the internet", or its web address), or None if it isn't marked."""
    try:
        if runners.HOST_OS == "macos":
            r = subprocess.run(["/usr/bin/xattr", "-p", "com.apple.quarantine", path],
                               capture_output=True, text=True, timeout=10)
            return "the internet" if r.returncode == 0 else None
        if runners.HOST_OS == "windows":
            with open(path + ":Zone.Identifier", encoding="utf-8", errors="replace") as f:
                text = f.read()
            zone = next((line.split("=", 1)[1].strip() for line in text.splitlines()
                         if line.startswith("ZoneId=")), "")
            if zone in ("3", "4"):                  # Internet, Restricted
                url = next((line.split("=", 1)[1].strip() for line in text.splitlines()
                            if line.startswith("HostUrl=")), "")
                return url or "the internet"
            return None
        url = os.getxattr(path, "user.xdg.origin.url").decode("utf-8", errors="replace")
        return url or "the internet"
    except (OSError, AttributeError, subprocess.SubprocessError):
        return None


def _store() -> str:
    return os.path.join(runners.data_dir(), "trusted-downloads.json")


def _hash_regular(path: str, digest) -> None:
    try:
        stream = open_regular(path)
    except ValueError as error:
        raise OSError("The app contains a non-regular file.") from error
    with stream:
        before = os.fstat(stream.fileno())
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
        after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        raise OSError("The app changed while its identity was being checked.")


def _key(path: str) -> str:
    digest = hashlib.sha256()
    if os.path.isdir(path):
        # macOS .app bundles are directories. Hash their contents as well as their layout;
        # a folder's mtime alone says nothing about modifications to an executable inside it.
        root = os.path.realpath(path)
        count = 0
        for folder, dirs, files in os.walk(root, followlinks=False):
            dirs.sort()
            for name in sorted([*dirs, *files]):
                count += 1
                if count > 100_000:
                    raise OSError("The app bundle contains too many files to verify.")
                entry = os.path.join(folder, name)
                digest.update(os.path.relpath(entry, root).encode("utf-8", "surrogateescape") + b"\0")
                if os.path.islink(entry):
                    if os.path.commonpath((root, os.path.realpath(entry))) != root:
                        raise OSError("The app bundle links to files outside itself.")
                    digest.update(b"link\0" + os.readlink(entry).encode("utf-8", "surrogateescape") + b"\0")
                elif os.path.isfile(entry):
                    digest.update(b"file\0")
                    _hash_regular(entry, digest)
                elif os.path.isdir(entry):
                    digest.update(b"directory\0")
                else:
                    raise OSError("The app bundle contains a non-regular file.")
    else:
        _hash_regular(path, digest)
    return f"sha256:{digest.hexdigest()}|{os.path.realpath(path)}"


def _load() -> dict:
    try:
        with open(_store()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_trusted(path: str) -> bool:
    try:
        return _load().get(_key(path)) is True
    except OSError:
        return False


def trust(path: str, expected_key: str | None = None) -> None:
    key = _key(path)
    if expected_key is not None and key != expected_key:
        raise OSError("The app changed while waiting for permission. Open it again to review the new file.")
    runners.ensure_private_data_dir()
    with file_lock(_store() + ".lock"):
        data = _load()
        data[key] = True
        atomic_write(_store(), json.dumps(data))


def confirm_open(path: str, gui: bool) -> bool:
    """True if the app may be opened. Asks only for double-clicked downloads not approved before;
    running a file from a terminal is already a deliberate choice."""
    origin = downloaded_from(path)
    if not origin or not gui or is_trusted(path):
        return True
    from . import desktop
    name = os.path.basename(path)
    if desktop._no_dialogs():
        print(f"[omnilaunch] cannot confirm opening the downloaded app {name}; "
              "run it explicitly from a terminal to approve it.", file=sys.stderr)
        return False
    try:
        identity = _key(path)
    except OSError as e:
        print(f"[omnilaunch] {e}", file=sys.stderr)
        return False
    where = "the internet" if origin == "the internet" else origin
    ok = desktop.ask("Open an app from the internet?",
                     f"“{name}” was downloaded from {where}.\n\n"
                     "It will run with access to your files, like any app you install. "
                     "Open it only if you trust where it came from.",
                     yes="Open", no="Cancel")
    if ok:
        try:
            trust(path, identity)
        except OSError as e:
            print(f"[omnilaunch] {e}", file=sys.stderr)
            return False
    return ok

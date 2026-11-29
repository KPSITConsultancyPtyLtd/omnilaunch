"""List and remove the isolated per-app environments OmniLaunch creates."""

from __future__ import annotations

import json
import math
import os
import shutil
import time
from dataclasses import dataclass

from .runners import data_dir, environment_path
from .storage import atomic_write

META = "omnilaunch.json"


@dataclass
class Env:
    name: str        # e.g. "wine/notepad-1a2b3c4d"
    path: str
    app: str
    last_used: float
    size: int


def record_launch(prefix: str, app_path: str) -> None:
    name = os.path.relpath(prefix, os.path.join(data_dir(), "prefixes")).replace(os.sep, "/")
    prefix = environment_path(name)
    os.makedirs(prefix, exist_ok=True)
    try:
        atomic_write(os.path.join(prefix, META), json.dumps({"app": app_path, "last_used": time.time()}))
    except OSError:
        pass  # bookkeeping only; never block a launch


def list_envs(*, include_size: bool = True) -> list[Env]:
    root = os.path.join(data_dir(), "prefixes")
    out: list[Env] = []
    if not os.path.isdir(root):
        return out
    for runner in sorted(os.listdir(root)):
        rdir = os.path.join(root, runner)
        if not os.path.isdir(rdir):
            continue
        for name in sorted(os.listdir(rdir)):
            try:
                path = environment_path(f"{runner}/{name}", must_exist=True)
            except ValueError:
                continue
            meta = {}
            try:
                with open(os.path.join(path, META), encoding="utf-8") as f:
                    meta = json.loads(f.read(65536))
            except (OSError, ValueError):
                pass
            if not isinstance(meta, dict):
                meta = {}
            app = meta.get("app", "?")
            used = meta.get("last_used", 0)
            if not isinstance(used, (float, int)) or not math.isfinite(used):
                used = 0
            out.append(Env(f"{runner}/{name}", path, app if isinstance(app, str) else "?",
                           used, _du(path) if include_size else 0))
    return out


def remove_env(name: str) -> str:
    path = environment_path(name, must_exist=True)
    shutil.rmtree(path)
    # Apps installed in it can't run any more: take their launchers and Desktop shortcuts away too.
    from . import shortcuts
    shortcuts.remove_launchers_for_env(name.replace("\\", "/").strip("/"))
    return path


def _du(path: str) -> int:
    total = 0
    for dirpath, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(dirpath, f)).st_size
            except OSError:
                pass
    return total


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"

"""Extract verified runtime archives into empty staging folders, never over live files.

Paths, links, special files and expanded size are checked before any payload is written.
This also works on Python versions predating tarfile's extraction filters.
"""

from __future__ import annotations

import os
import hashlib
import posixpath
import shutil
import stat
import tarfile
import tempfile
import zipfile

from .storage import file_lock

MAX_MEMBERS = 100_000
MAX_EXPANDED_BYTES = 16 * 1024 * 1024 * 1024


class UnsafeArchive(ValueError):
    pass


def _name(name: str) -> str:
    if (not name or name.startswith("/") or "\\" in name or ":" in name
            or any(ord(c) < 32 for c in name) or ".." in name.split("/")):
        raise UnsafeArchive(f"Unsafe archive path: {name!r}")
    if os.name == "nt":
        for part in name.split("/"):
            stem = part.split(".", 1)[0].upper()
            if part not in ("", ".") and (part.rstrip(" .") != part or stem in ("CON", "PRN", "AUX", "NUL")
                                           or stem in {f"{prefix}{i}" for prefix in ("COM", "LPT") for i in range(1, 10)}):
                raise UnsafeArchive(f"Unsafe Windows archive path: {name!r}")
    return posixpath.normpath(name)


def _link_target(name: str, target: str, hard: bool = False) -> str:
    if (not target or target.startswith("/") or "\\" in target or ":" in target
            or any(ord(c) < 32 for c in target)):
        raise UnsafeArchive(f"Unsafe archive link: {name!r}")
    resolved = posixpath.normpath(target if hard else posixpath.join(posixpath.dirname(name), target))
    if resolved == ".." or resolved.startswith("../"):
        raise UnsafeArchive(f"Archive link escapes its folder: {name!r}")
    return resolved


def extract(archive: str, dest: str) -> None:
    """Extract tar or zip, preserving executable bits and safe internal links only."""
    if os.path.lexists(dest):
        if os.path.islink(dest) or not os.path.isdir(dest) or os.listdir(dest):
            raise UnsafeArchive("Runtime extraction requires an empty, real staging directory.")
    else:
        os.makedirs(dest, mode=0o700)
    # A tar containing a Python zipapp also passes zipfile.is_zipfile: ZIP permits
    # a prepended executable and tar's trailing padding leaves its footer visible.
    # Honor a valid outer tar before looking for a possibly embedded ZIP archive.
    try:
        source = tarfile.open(archive)
        is_zip = False
    except tarfile.ReadError:
        source = zipfile.ZipFile(archive)
        is_zip = True
    with source:
        records = []
        names = {}
        total = 0
        for item in source.infolist() if is_zip else source:
            if len(records) >= MAX_MEMBERS:
                raise UnsafeArchive("Archive contains too many entries.")
            name = _name(item.filename if is_zip else item.name)
            if name == ".":
                if (item.is_dir() if is_zip else item.isdir()):
                    continue
                raise UnsafeArchive("Archive root is not a directory.")
            mode = item.external_attr >> 16 if is_zip else item.mode
            if is_zip:
                kind = "directory" if item.is_dir() else "symlink" if stat.S_ISLNK(mode) else "file"
                if stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
                    raise UnsafeArchive("Archive contains a special file.")
                size = item.file_size
                target = source.read(item).decode("utf-8") if kind == "symlink" and size <= 4096 else ""
                if kind == "symlink" and size > 4096:
                    raise UnsafeArchive("Archive link is too long.")
            else:
                kind = ("directory" if item.isdir() else "file" if item.isfile() else
                        "symlink" if item.issym() else "hardlink" if item.islnk() else "special")
                if kind == "special":
                    raise UnsafeArchive("Archive contains a special file.")
                size, target = item.size, item.linkname
            if name in names:
                if names[name] == kind == "directory":
                    continue
                raise UnsafeArchive(f"Archive repeats a path: {name!r}")
            names[name] = kind
            total += size
            if size < 0 or total > MAX_EXPANDED_BYTES:
                raise UnsafeArchive("Archive exceeds the permitted expanded size.")
            if kind in ("symlink", "hardlink"):
                _link_target(name, target, kind == "hardlink")
            records.append((item, name, kind, mode, target))
        for _, name, kind, _, target in records:
            parent = posixpath.dirname(name)
            while parent:
                if names.get(parent, "directory") != "directory":
                    raise UnsafeArchive(f"Archive writes through a link or file: {name!r}")
                parent = posixpath.dirname(parent)
            if kind == "hardlink" and names.get(_link_target(name, target, True)) != "file":
                raise UnsafeArchive("Archive hard link does not point to a regular file.")
        # All data is written before links. No untrusted path can redirect a write.
        for item, name, kind, mode, _ in records:
            path = os.path.join(dest, *name.split("/"))
            if kind == "directory":
                os.makedirs(path, exist_ok=True)
            elif kind == "file":
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with source.open(item) if is_zip else source.extractfile(item) as data, open(path, "xb") as output:
                    shutil.copyfileobj(data, output, 1 << 20)
                os.chmod(path, 0o755 if mode & 0o111 else 0o644)
        for _, name, kind, _, target in records:
            if kind not in ("symlink", "hardlink"):
                continue
            path = os.path.join(dest, *name.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            resolved = os.path.realpath(os.path.join(dest, _link_target(name, target, kind == "hardlink")))
            if os.path.commonpath((os.path.realpath(dest), resolved)) != os.path.realpath(dest):
                raise UnsafeArchive("Archive link chain escapes its folder.")
            if kind == "hardlink":
                os.link(resolved, path)
            else:
                os.symlink(target, path)


def replace_tree(staged: str, destination: str) -> None:
    """Publish an already validated tree on the same filesystem, with rollback on failure."""
    parent = os.path.dirname(os.path.abspath(destination))
    identity = hashlib.sha256(os.path.abspath(destination).encode()).hexdigest()[:16]
    with file_lock(os.path.join(parent, ".omnilaunch-install-" + identity + ".lock")):
        if os.path.islink(staged) or not os.path.isdir(staged):
            raise UnsafeArchive("Staged runtime is not a real directory.")
        backup_root = None
        if os.path.lexists(destination):
            if os.path.islink(destination) or not os.path.isdir(destination):
                raise UnsafeArchive("Runtime destination is not a real directory.")
            # A unique backup cannot overwrite a user's existing '<app>.previous' directory.
            # If the process is killed, this directory preserves the previous runtime for recovery.
            backup_root = tempfile.mkdtemp(prefix=".omnilaunch-backup-", dir=parent)
            backup = os.path.join(backup_root, os.path.basename(destination))
            try:
                os.replace(destination, backup)
            except OSError:
                os.rmdir(backup_root)
                raise
        try:
            os.replace(staged, destination)
        except OSError:
            if backup_root:
                try:
                    os.replace(backup, destination)
                except OSError as recovery_error:
                    raise OSError(f"Installation failed; the previous runtime is preserved at {backup}") from recovery_error
                os.rmdir(backup_root)
            raise
        if backup_root:
            shutil.rmtree(backup_root, ignore_errors=True)


def validate_tree(root: str) -> None:
    """Check a selected archive subtree before promoting it away from its staging siblings."""
    real = os.path.realpath(root)
    if os.path.islink(root) or not os.path.isdir(root):
        raise UnsafeArchive("The runtime must be a real directory.")
    for directory, dirs, files in os.walk(root, followlinks=False):
        for name in [*dirs, *files]:
            path = os.path.join(directory, name)
            if os.path.islink(path) and os.path.commonpath((real, os.path.realpath(path))) != real:
                raise UnsafeArchive("A runtime link escapes its installation directory.")
            if not os.path.islink(path) and not (os.path.isdir(path) or os.path.isfile(path)):
                raise UnsafeArchive("The runtime contains a special file.")

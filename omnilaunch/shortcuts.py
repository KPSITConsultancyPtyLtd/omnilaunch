"""Make Windows programs installed through OmniLaunch show up like native apps.

After a Windows installer runs inside an environment, the Start Menu shortcuts it created are read,
and each program gets a launcher in the host's own app list: an app in ~/Applications/OmniLaunch Apps
on a Mac, or an entry in the app menu on Linux. Opening it runs the program in that same environment.
"""

from __future__ import annotations

import glob
import hashlib
import os
import re
import shlex
import stat
import struct
import subprocess
import sys

from . import runners
from .detect import open_regular
from .storage import atomic_write, file_lock

MAX_SHORTCUT_BYTES = 1024 * 1024
MAX_SHORTCUTS = 10000

SKIP = re.compile(r"uninstall|readme|read me|help|manual|website|license|release notes|changelog", re.I)
SHORTCUT_DIRS = [
    "ProgramData/Microsoft/Windows/Start Menu/Programs",
    "users/*/AppData/Roaming/Microsoft/Windows/Start Menu/Programs",
    "users/*/Start Menu/Programs",          # older Wine prefixes
    "users/*/Desktop",
    "users/Public/Desktop",
]


def drive_c(prefix: str) -> str | None:
    for candidate in (os.path.join(prefix, "drive_c"), os.path.join(prefix, "pfx", "drive_c")):
        if os.path.isdir(candidate) and os.path.realpath(candidate).startswith(os.path.realpath(prefix) + os.sep):
            return candidate
    return None


def find_shortcuts(prefix: str) -> dict:
    """All .lnk files in the environment's Start Menu and desktops: {path: modification time}."""
    root = drive_c(prefix)
    if not root:
        return {}
    found = {}
    visited = 0
    for pattern in SHORTCUT_DIRS:
        for folder in glob.glob(os.path.join(root, pattern)):
            if not os.path.realpath(folder).startswith(os.path.realpath(root) + os.sep):
                continue
            for directory, subdirs, files in os.walk(folder, followlinks=False):
                subdirs[:] = [n for n in subdirs if not os.path.islink(os.path.join(directory, n))]
                visited += 1 + len(subdirs) + len(files)
                if visited > 50000:
                    return found
                if len(os.path.relpath(directory, folder).split(os.sep)) >= 32:
                    subdirs[:] = []
                for name in files:
                    path = os.path.join(directory, name)
                    if name.lower().endswith(".lnk") and not os.path.islink(path):
                        try:
                            info = os.lstat(path)
                            if stat.S_ISREG(info.st_mode) and info.st_size <= MAX_SHORTCUT_BYTES:
                                found[path] = info.st_mtime_ns
                        except OSError:
                            pass
                    if len(found) >= MAX_SHORTCUTS:
                        return found
    return found


# ---------------------------------------------------------------- reading .lnk files (MS-SHLLINK)

def parse_lnk(data: bytes) -> dict:
    """Target path, arguments and working folder of a Windows shortcut."""
    if len(data) < 0x4C or len(data) > MAX_SHORTCUT_BYTES or struct.unpack_from("<I", data, 0)[0] != 0x4C:
        raise ValueError("not a Windows shortcut")
    flags = struct.unpack_from("<I", data, 0x14)[0]
    unicode = bool(flags & 0x80)
    pos = 0x4C
    if flags & 0x01:                                   # HasLinkTargetIDList
        pos += 2 + struct.unpack_from("<H", data, pos)[0]
        if pos > len(data):
            raise ValueError("truncated shortcut target list")
    target = ""
    if flags & 0x02:                                   # HasLinkInfo
        info_size, header_size, info_flags = struct.unpack_from("<III", data, pos)
        if not 0x1C <= header_size <= info_size or pos + info_size > len(data):
            raise ValueError("invalid shortcut link information")
        if info_flags & 0x01:                          # VolumeIDAndLocalBasePath
            base_off = struct.unpack_from("<I", data, pos + 16)[0]
            uoff = struct.unpack_from("<I", data, pos + 28)[0] if header_size >= 0x24 else 0
            offset = uoff or base_off
            if not header_size <= offset < info_size:
                raise ValueError("invalid shortcut target offset")
            target = (_read_wstr if uoff else _read_cstr)(data[pos:pos + info_size], offset)
        pos += info_size
    strings = {}
    for bit, key in ((0x04, "name"), (0x08, "relative"), (0x10, "workdir"), (0x20, "args"), (0x40, "icon")):
        if flags & bit:
            count = struct.unpack_from("<H", data, pos)[0]
            pos += 2
            size = count * 2 if unicode else count
            if pos + size > len(data):
                raise ValueError("truncated shortcut text")
            raw = data[pos:pos + size]
            strings[key] = raw.decode("utf-16-le" if unicode else "cp1252", errors="replace")
            pos += size
    if not target and strings.get("relative"):
        target = strings["relative"]
    return {"target": target, "args": strings.get("args", ""), "workdir": strings.get("workdir", "")}


def _read_cstr(data: bytes, pos: int) -> str:
    if not 0 <= pos < len(data):
        raise ValueError("invalid text offset")
    end = data.index(b"\0", pos)
    return data[pos:end].decode("cp1252", errors="replace")


def _read_wstr(data: bytes, pos: int) -> str:
    if not 0 <= pos < len(data):
        raise ValueError("invalid text offset")
    end = pos
    while end + 2 <= len(data) and data[end:end + 2] != b"\0\0":
        end += 2
    if end + 2 > len(data):
        raise ValueError("unterminated text in shortcut")
    return data[pos:end].decode("utf-16-le", errors="replace")


def to_prefix_path(prefix: str, windows_path: str) -> str | None:
    """C:\\Program Files\\App\\app.exe -> <prefix>/drive_c/Program Files/App/app.exe (matching case on disk)."""
    m = re.match(r"^([A-Za-z]):[\\/](.*)$", windows_path)
    if not m or m.group(1).lower() != "c":
        return None
    path = drive_c(prefix)
    if not path:
        return None
    root = os.path.realpath(path)
    for part in [p for p in re.split(r"[\\/]", m.group(2)) if p]:
        if part in (".", ".."):
            return None
        try:
            entries = os.listdir(path)
        except OSError:
            return None
        match = next((e for e in entries if e == part), None) or next(
            (e for e in entries if e.lower() == part.lower()), None)
        if match is None:
            return None
        path = os.path.join(path, match)
        if not os.path.realpath(path).startswith(root + os.sep):
            return None
    return path if os.path.isfile(path) else None


# ---------------------------------------------------------------- launchers in the host's app list

def _launcher_parts() -> list:
    exe = runners.which("omnilaunch")
    if exe:
        return [exe]
    script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "omnilaunch")
    return [sys.executable, script]


def launcher_dir() -> str:
    """Where launchers go: the Mac's main Applications folder (what Finder's sidebar, Launchpad and
    Spotlight show), or the Linux app menu."""
    if runners.HOST_OS == "macos":
        if os.access("/Applications", os.W_OK):
            return "/Applications/OmniLaunch Apps"
        return os.path.expanduser("~/Applications/OmniLaunch Apps")
    base = os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share"))
    return os.path.join(base, "applications")


def desktop_dir() -> str | None:
    if os.environ.get("XDG_DESKTOP_DIR"):
        path = os.path.expanduser(os.environ["XDG_DESKTOP_DIR"])
        return path if os.path.isdir(path) else None
    if runners.HOST_OS == "linux" and runners.which("xdg-user-dir"):
        try:
            out = subprocess.run(["xdg-user-dir", "DESKTOP"], capture_output=True, text=True, timeout=5).stdout.strip()
            if out and out != os.path.expanduser("~"):
                return out
        except (OSError, subprocess.SubprocessError):
            pass
    desktop = os.path.expanduser("~/Desktop")
    return desktop if os.path.isdir(desktop) else None


def desktop_shortcuts_enabled() -> bool:
    return os.environ.get("OMNILAUNCH_DESKTOP_SHORTCUTS", "1") != "0"


def _safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip() or "App"


def _put_on_desktop(launcher: str, name: str) -> str | None:
    """Add a Desktop shortcut pointing at the launcher. Returns its path, or None if not possible."""
    desk = desktop_dir()
    if not desk:
        return None
    try:
        if runners.HOST_OS == "macos":
            link = os.path.join(desk, os.path.basename(launcher))
            if os.path.islink(link):
                os.unlink(link)
            elif os.path.exists(link):
                return link   # something real with that name is already there: leave it alone
            os.symlink(launcher, link)   # Finder shows it like an alias; double-click opens the app
            return link
        dest = os.path.join(desk, os.path.basename(launcher))
        with open(launcher, encoding="utf-8") as src:
            atomic_write(dest, src.read(), mode=0o755)
        if runners.which("gio"):
            subprocess.run(["gio", "set", dest, "metadata::trusted", "true"], capture_output=True, check=False)
        return dest
    except OSError:
        return None


def _clean(text: str) -> str:
    """Shortcut text comes from Windows installers, so it isn't trusted: drop control characters
    (a line break in a name could add lines to a launcher file)."""
    return "".join(c for c in text if c >= " " and c != "\x7f")


def split_windows_arguments(command: str) -> list[str]:
    """Split a shortcut's argument string using the Microsoft C runtime quoting rules.

    This is argument data, never a shell program. POSIX shlex also keeps/removes the wrong quotes
    and backslashes for Windows paths. See Microsoft's parsing-c-command-line-arguments reference.
    """
    if "\0" in command or len(command) > 131072:
        raise ValueError("Invalid shortcut arguments")
    result, pos = [], 0
    while pos < len(command):
        while pos < len(command) and command[pos] in " \t":
            pos += 1
        if pos == len(command):
            break
        arg, quoted = [], False
        while pos < len(command) and (quoted or command[pos] not in " \t"):
            slashes = 0
            while pos < len(command) and command[pos] == "\\":
                slashes += 1
                pos += 1
            if pos < len(command) and command[pos] == '"':
                arg.append("\\" * (slashes // 2))
                if slashes % 2:
                    arg.append('"')
                elif quoted and pos + 1 < len(command) and command[pos + 1] == '"':
                    arg.append('"')
                    pos += 1
                else:
                    quoted = not quoted
                pos += 1
            else:
                arg.append("\\" * slashes)
                if pos < len(command) and (quoted or command[pos] not in " \t"):
                    arg.append(command[pos])
                    pos += 1
        result.append("".join(arg))
    return result


def create_launcher(name: str, env_name: str, target: str, args: str = "", desktop: bool = True) -> str:
    lock = hashlib.sha256(name.encode("utf-8")).hexdigest()
    with file_lock(os.path.join(runners.data_dir(), "locks", f"launcher-{lock}.lock")):
        return _create_launcher(name, env_name, target, args, desktop)


def _create_launcher(name: str, env_name: str, target: str, args: str, desktop: bool) -> str:
    runners.environment_path(env_name)
    env_name = env_name.replace("\\", "/")
    if target != _clean(target):
        raise ValueError("Control characters in a shortcut target are not supported")
    name = _clean(name).strip() or "App"
    # End launcher options before adding untrusted .lnk arguments. A shortcut may legitimately
    # pass --env, --runner or --yes to its program; none of those may alter our own launch plan.
    argv = [*_launcher_parts(), "run", "--gui", "--env", env_name, target, "--"]
    extra = split_windows_arguments(args)
    suffix = hashlib.sha256((env_name + "\0" + target).encode()).hexdigest()[:12]
    if runners.HOST_OS == "macos":
        from .desktop import MAC_PATH, _applescript_string
        app = os.path.join(launcher_dir(), _safe_name(name) + ".app")
        if os.path.lexists(app) and (launcher_env(app) != env_name or launcher_target(app) not in ("", target)):
            app = os.path.join(launcher_dir(), _safe_name(name) + "-" + suffix + ".app")
        os.makedirs(launcher_dir(), exist_ok=True)
        cmd = 'export PATH="' + MAC_PATH + '"; ' + " ".join(shlex.quote(a) for a in argv + extra)
        quiet = " >/dev/null 2>&1 &"
        # 'on open' makes the app usable with Finder's Open With: the chosen files are passed to the program.
        script = "\n".join([
            "on run",
            f"\tdo shell script {_applescript_string(cmd + quiet)}",
            "end run",
            "",
            "on open theFiles",
            "\tset fileArgs to \"\"",
            "\trepeat with f in theFiles",
            "\t\tset fileArgs to fileArgs & \" \" & quoted form of (POSIX path of f)",
            "\tend repeat",
            f"\tdo shell script {_applescript_string(cmd)} & fileArgs & {_applescript_string(quiet)}",
            "end open",
            "",
        ])
        from . import archives, icons
        import tempfile
        with tempfile.TemporaryDirectory(prefix=".omnilaunch-", dir=launcher_dir()) as temporary:
            staged = os.path.join(temporary, os.path.basename(app))
            subprocess.run(["/usr/bin/osacompile", "-o", staged, "-e", script], check=True, capture_output=True)
            ico = icons.extract_ico(target)
            if ico:
                icons.mac_set_app_icon(staged, ico)
            _make_open_with_target(staged, name, env_name, target)
            archives.replace_tree(staged, app)
        from .desktop import LSREGISTER
        subprocess.run([LSREGISTER, "-f", app], capture_output=True, check=False)
        path = app
    else:
        from . import icons
        from .desktop import _exec_quote
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "app"
        path = os.path.join(launcher_dir(), f"omnilaunch-{slug}.desktop")
        if os.path.lexists(path) and (launcher_env(path) != env_name or launcher_target(path) not in ("", target)):
            slug += "-" + suffix
            path = os.path.join(launcher_dir(), f"omnilaunch-{slug}.desktop")
        os.makedirs(launcher_dir(), exist_ok=True)
        ico = icons.extract_ico(target)
        icon = (icons.save_icon_file(ico, os.path.join(os.path.dirname(launcher_dir()), "icons", "omnilaunch"),
                                     slug) if ico else None) or "application-x-ms-dos-executable"
        atomic_write(path, "\n".join([
                "[Desktop Entry]", "Type=Application", f"Name={name}",
                "Comment=Windows app, opened with OmniLaunch",
                "Exec=" + " ".join(_exec_quote(a) for a in argv + extra) + " %F",
                "MimeType=application/octet-stream;application/zip;application/x-7z-compressed;"
                "application/x-rar;text/plain;",
                f"Icon={icon}", "Terminal=false", "Categories=Wine;", f"X-OmniLaunch-Env={env_name}",
                "X-OmniLaunch-Target=" + target.replace("\\", "\\\\"), "",
            ]), mode=0o644)
    if desktop and desktop_shortcuts_enabled():
        _put_on_desktop(path, name)
    return path


def _make_open_with_target(app: str, name: str, env_name: str = "", target: str = "") -> None:
    """Let Finder offer this app under Open With for any file, like a native app (macOS)."""
    import plistlib
    plist_path = os.path.join(app, "Contents", "Info.plist")
    try:
        with open(plist_path, "rb") as f:
            plist = plistlib.load(f)
    except (OSError, plistlib.InvalidFileException):
        return
    slug = re.sub(r"[^a-z0-9]+", "-", os.path.basename(app)[:-4].lower()).strip("-") or "app"
    plist.update({
        "CFBundleIdentifier": f"com.kpsit.omnilaunch.app.{slug}",
        "CFBundleName": name,
        "CFBundleDisplayName": name,
        "OmniLaunchEnv": env_name,          # lets `envs remove` find and remove this launcher
        "OmniLaunchTarget": target,
        "CFBundleDocumentTypes": [{
            "CFBundleTypeName": "Any file",
            "CFBundleTypeRole": "Editor",
            "LSHandlerRank": "Alternate",
            "LSItemContentTypes": ["public.data", "public.content", "public.archive"],
        }],
    })
    with open(plist_path, "wb") as f:
        plistlib.dump(plist, f)
    subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", app], capture_output=True, check=False)


def scan(prefix: str, env_name: str, before: dict | None = None, desktop: bool = True):
    """Create launchers for the programs in an environment's Start Menu (only new ones if `before`
    is given). Returns (added names, [(shortcut name, reason skipped)])."""
    added, skipped, seen = [], [], set()
    for path, mtime in sorted(find_shortcuts(prefix).items()):
        if before is not None and before.get(path) == mtime:
            continue
        name = os.path.splitext(os.path.basename(path))[0]
        if SKIP.search(name):
            skipped.append((name, "looks like an uninstaller/readme/web link"))
            continue
        try:
            with open_regular(path) as f:
                link = parse_lnk(f.read(MAX_SHORTCUT_BYTES + 1))
        except (OSError, ValueError, struct.error, IndexError) as e:
            skipped.append((name, f"couldn't read the shortcut ({e})"))
            continue
        target = to_prefix_path(prefix, link["target"])
        if not target:
            skipped.append((name, f"its target {link['target'] or '(empty)'} isn't on this environment's C: drive"))
            continue
        if not target.lower().endswith((".exe", ".bat", ".msi")):
            skipped.append((name, "it doesn't point at a program"))
            continue
        identity = (name.lower(), os.path.realpath(target))
        if identity in seen:
            continue
        try:
            create_launcher(name, env_name, target, link["args"], desktop=desktop)
        except (OSError, ValueError, subprocess.CalledProcessError) as e:
            skipped.append((name, f"couldn't create the launcher ({e})"))
            continue
        seen.add(identity)
        added.append(name)
    return added, skipped


def add_new_programs(prefix: str, env_name: str, before: dict) -> list:
    """Create launchers for shortcuts that appeared since `before`. Returns the program names added."""
    return scan(prefix, env_name, before)[0]


def list_launchers() -> list:
    """Launchers for installed programs (not OmniLaunch's own helpers such as Extract with 7-Zip)."""
    folder = launcher_dir()
    if not os.path.isdir(folder):
        return []
    if runners.HOST_OS == "macos":
        found = [os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".app")]
    else:
        found = [os.path.join(folder, n) for n in os.listdir(folder)
                 if n.startswith("omnilaunch-") and n.endswith(".desktop")]
    return sorted(p for p in found if not os.path.islink(p) and launcher_env(p))


def launcher_target(path: str) -> str:
    try:
        if path.endswith(".app"):
            import plistlib
            with open_regular(os.path.join(path, "Contents", "Info.plist")) as stream:
                return plistlib.loads(stream.read(MAX_SHORTCUT_BYTES)).get("OmniLaunchTarget", "")
        with open_regular(path) as stream:
            for line in stream.read(MAX_SHORTCUT_BYTES).decode("utf-8").splitlines():
                if line.startswith("X-OmniLaunch-Target="):
                    return line.split("=", 1)[1].replace("\\\\", "\\")
    except (OSError, ValueError, AttributeError):
        pass
    return ""


def launcher_env(path: str) -> str:
    """Which environment a launcher runs its program in ('' if unknown)."""
    try:
        if path.endswith(".app"):
            import plistlib
            with open_regular(os.path.join(path, "Contents", "Info.plist")) as f:
                return plistlib.loads(f.read(MAX_SHORTCUT_BYTES)).get("OmniLaunchEnv", "")
        with open_regular(path) as f:
            for line in f.read(MAX_SHORTCUT_BYTES).decode("utf-8").splitlines():
                if line.startswith("X-OmniLaunch-Env="):
                    return line.split("=", 1)[1].strip()
                if line.startswith("Exec=") and " --env " in line:
                    return line.split(" --env ", 1)[1].split()[0].strip('"')
    except (OSError, ValueError, AttributeError):
        pass
    return ""


def remove_launcher(path: str) -> None:
    """Remove a launcher, its Desktop shortcut and its saved icon."""
    import shutil
    name = os.path.basename(path)
    desk = desktop_dir()
    if desk:
        shortcut = os.path.join(desk, name)
        linked = os.path.islink(shortcut) and os.path.realpath(shortcut) == os.path.realpath(path)
        own_copy = (os.path.isfile(shortcut) and name.startswith("omnilaunch-")
                    and launcher_env(shortcut) == launcher_env(path))
        if linked or own_copy:
            os.unlink(shortcut)
    if os.path.isdir(path):
        from .desktop import LSREGISTER
        if runners.HOST_OS == "macos":
            subprocess.run([LSREGISTER, "-u", path], capture_output=True, check=False)
        shutil.rmtree(path)
    elif os.path.exists(path):
        os.unlink(path)
        slug = name[len("omnilaunch-"):-len(".desktop")] if name.startswith("omnilaunch-") else ""
        for ext in (".png", ".ico"):
            icon = os.path.join(os.path.dirname(launcher_dir()), "icons", "omnilaunch", slug + ext)
            if slug and os.path.exists(icon):
                os.unlink(icon)


def remove_launchers_for_env(env_name: str) -> list:
    """Remove every launcher that runs in this environment. Returns their names."""
    removed = []
    for path in list_launchers():
        if launcher_env(path) == env_name:
            remove_launcher(path)
            removed.append(os.path.splitext(os.path.basename(path))[0].replace("omnilaunch-", ""))
    return removed


def launcher_name(path: str) -> str:
    """The app's name as the user sees it."""
    if path.endswith(".desktop"):
        try:
            with open(path) as f:
                for line in f:
                    if line.startswith("Name="):
                        return line[5:].strip()
        except OSError:
            pass
    return os.path.splitext(os.path.basename(path))[0]

"""Turn a detected app into the command that runs it on this machine (Linux, macOS or Windows host)."""

from __future__ import annotations

import glob
import hashlib
import ntpath
import os
import platform as host_platform
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass, field

from .detect import AppInfo, Platform

RUNNERS = ("native", "wine", "proton", "darling", "container", "wsl", "vm", "android", "box64")

HOST_OS = {"darwin": "macos", "linux": "linux", "win32": "windows", "cygwin": "windows"}.get(
    sys.platform, "linux" if sys.platform.startswith("linux") else sys.platform)
HOST_ARCH = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "arm64", "arm64": "arm64",
             "i686": "x86", "i386": "x86", "armv7l": "arm", "riscv64": "riscv"}.get(
    host_platform.machine().lower(), host_platform.machine().lower())

# CPU architectures a Linux host can run without translation.
NATIVE_COMPAT = {"x86_64": {"x86_64", "x86"}, "arm64": {"arm64"}, "x86": {"x86"},
                 "arm": {"arm"}, "riscv": {"riscv"}}

# Translators that run a foreign-CPU Linux binary on a Linux host.
ARCH_TRANSLATORS = {"x86_64": ["box64", "FEXInterpreter", "qemu-x86_64"],
                    "x86": ["box86", "FEXInterpreter", "qemu-i386"],
                    "arm64": ["qemu-aarch64"],
                    "arm": ["qemu-arm"],
                    "riscv": ["qemu-riscv64"]}

# Docker/Podman platform names for running Linux apps in a container.
CONTAINER_PLATFORMS = {"x86_64": "linux/amd64", "x86": "linux/386", "arm64": "linux/arm64",
                       "arm": "linux/arm/v7", "riscv": "linux/riscv64"}
DEFAULT_LINUX_IMAGE = "debian:stable-slim"

# Where standalone Wine builds live on macOS (Homebrew's Wine casks were disabled in 2026).
MAC_WINE_GLOBS = [
    "/Applications/Wine*.app/Contents/Resources/wine/bin/wine",
    "/Applications/Wine*.app/Contents/Resources/start/bin/wine",
    "~/Applications/Wine*.app/Contents/Resources/wine/bin/wine",
    "/opt/local/bin/wine",      # MacPorts
    "/opt/homebrew/bin/wine",   # older Homebrew installs that are still present
    "/usr/local/bin/wine",
]

ARCHIVE_HINTS = {
    "DMG": "Disk image. Open it (double-click, or `hdiutil attach file.dmg` on a Mac; `7z x file.dmg` "
           "on Linux), then run the .app inside.",
    "PKG": "Installer package. On a Mac, double-click it to install; on Linux, installers rarely work.",
}


def data_dir() -> str:
    if os.environ.get("OMNILAUNCH_HOME"):
        return os.path.abspath(os.path.expanduser(os.environ["OMNILAUNCH_HOME"]))
    if HOST_OS == "macos":
        return os.path.expanduser("~/Library/Application Support/OmniLaunch")
    if HOST_OS == "windows":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")
        return os.path.join(base, "OmniLaunch")
    return os.path.abspath(os.path.join(os.environ.get("XDG_DATA_HOME", os.path.expanduser("~/.local/share")),
                                       "omnilaunch"))


def environment_path(name: str, *, must_exist: bool = False) -> str:
    """Resolve a runner/app name without accepting traversal or redirected environment folders.

    Wine deliberately creates links *inside* a prefix (for example its Z: drive). Those are not
    environment roots and remain supported. A root pointing at another app or host directory is not.
    """
    parts = name.replace("\\", "/").split("/")
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                *(f"LPT{i}" for i in range(1, 10))}
    if (len(parts) != 2 or parts[0] not in ("wine", "proton", "box64", "darling")
            or parts[1] in ("", ".", "..") or parts[1] != parts[1].rstrip(" .")
            or parts[1].split(".", 1)[0].upper() in reserved
            or any(ord(c) < 32 or c in ':\x7f' for c in name)):
        raise ValueError(f"Invalid environment name: {name!r}. Use runner/app from 'omnilaunch envs list'.")
    root = os.path.join(data_dir(), "prefixes")
    path = root
    for part in ("", *parts):
        path = os.path.join(path, part) if part else path
        if os.path.islink(path):
            raise ValueError(f"Environment folders must not be symbolic links: {name!r}")
    if os.path.dirname(os.path.dirname(os.path.realpath(path))) != os.path.realpath(root):
        raise ValueError(f"Environment is outside OmniLaunch's prefixes: {name!r}")
    if must_exist and not os.path.isdir(path):
        raise ValueError(f"No environment named {name!r}. See: omnilaunch envs list")
    return path


def ensure_private_data_dir() -> str:
    """OmniLaunch's folder holds every app environment and its data (documents, saved logins), so only
    this user may open it. Creates it private, and tightens an existing one."""
    path = data_dir()
    os.makedirs(path, mode=0o700, exist_ok=True)
    if HOST_OS != "windows":                     # Windows user folders are private already
        try:
            if os.stat(path).st_mode & 0o077:
                os.chmod(path, 0o700)
        except OSError as exc:
            raise OSError(f"Cannot secure OmniLaunch's data directory {path}: {exc}") from exc
    return path


class UnsupportedApp(Exception):
    """Raised with a human-friendly explanation and a fix, when we can't run something."""

    def __init__(self, message: str, hint: str = "", needs: str = ""):
        super().__init__(message)
        self.hint = hint
        self.needs = needs   # name of a provision component that would fix this, if any


@dataclass
class LaunchPlan:
    runner: str
    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    cwd: str | None = None
    prefix: str | None = None   # isolated environment directory, created before launch
    pre: list = field(default_factory=list)   # (argv, required) commands to run before launching


def which(*names: str) -> str | None:
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def find_wine() -> str | None:
    w = which("wine", "wine64")
    if w or HOST_OS != "macos":
        return w
    for pattern in MAC_WINE_GLOBS:
        hits = sorted(glob.glob(os.path.expanduser(pattern)))
        if hits and os.access(hits[0], os.X_OK):
            return hits[0]
    return None


def find_umu() -> str | None:
    """umu-launcher's umu-run: from the system, or the copy `omnilaunch setup proton` downloaded."""
    if HOST_OS != "linux":
        return None
    found = which("umu-run")
    if found:
        return found
    for path in sorted(glob.glob(os.path.join(data_dir(), "umu", "**", "umu-run"), recursive=True)):
        if os.access(path, os.X_OK):
            return path
    return None


def find_container_engine() -> str | None:
    return which("docker", "podman")


def _container_privileges(engine: str) -> list[str]:
    """App containers need neither Linux capabilities nor privilege escalation."""
    args = ["--cap-drop=ALL", "--security-opt=no-new-privileges"]
    if hasattr(os, "getuid") and HOST_OS != "windows":
        uid, gid = os.getuid(), os.getgid()
        args += ["--user", f"{uid}:{gid}"]
        if os.path.basename(engine).startswith("podman"):
            # Without keep-id a nonzero container UID maps to a subordinate host UID, which cannot
            # write the caller's Wine prefix. Explicit IDs also work with Podman's macOS VM.
            args.append(f"--userns=keep-id:uid={uid},gid={gid}")
    return args


def find_wsl() -> str | None:
    return which("wsl") if HOST_OS == "windows" else None


def wsl_distros() -> list[str]:
    """Installed WSL distributions (empty if WSL is missing or has no Linux installed)."""
    wsl = find_wsl()
    if not wsl:
        return []
    try:
        raw = subprocess.run([wsl, "--list", "--quiet"], capture_output=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    text = raw.decode("utf-16-le", errors="ignore") if b"\x00" in raw else raw.decode(errors="ignore")
    return [line.strip().strip("\x00") for line in text.splitlines() if line.strip().strip("\x00")]


def to_wsl_path(path: str) -> str:
    """C:\\Users\\me\\app -> /mnt/c/Users/me/app ; \\\\wsl.localhost\\Ubuntu\\home\\me -> /home/me"""
    p = path.replace("/", "\\")
    low = p.lower()
    for unc in ("\\\\wsl.localhost\\", "\\\\wsl$\\"):
        if low.startswith(unc):
            rest = p[len(unc):].split("\\", 1)          # drop the distro name
            return "/" + (rest[1].replace("\\", "/") if len(rest) > 1 else "")
    drive, tail = ntpath.splitdrive(p)
    if len(drive) == 2 and drive[1] == ":":
        return f"/mnt/{drive[0].lower()}" + tail.replace("\\", "/")
    return path.replace("\\", "/")


XQUARTZ_APP = "/Applications/Utilities/XQuartz.app"
LINUX_GUI_IMAGE = "omnilaunch/linux-gui"


def xquartz_installed() -> bool:
    return HOST_OS == "macos" and os.path.isdir(XQUARTZ_APP)


def xquartz_allows_network() -> bool:
    """XQuartz must accept connections from network clients for the Linux VM's windows to appear."""
    try:
        out = subprocess.run(["/usr/bin/defaults", "read", "org.xquartz.X11", "nolisten_tcp"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out in ("0", "false")


def xquartz_requires_auth() -> bool:
    """XQuartz's 'Authenticate connections' (on unless someone turned it off). With network clients
    allowed, turning it off would let anyone who can reach this Mac draw on and read its X windows."""
    try:
        out = subprocess.run(["/usr/bin/defaults", "read", "org.xquartz.X11", "no_auth"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return out not in ("1", "true")


def ensure_xquartz_network() -> bool:
    """let XQuartz show windows from the Linux VM (network clients allowed, authentication required)"""
    if xquartz_allows_network() and xquartz_requires_auth():
        return True
    subprocess.run(["/usr/bin/defaults", "write", "org.xquartz.X11", "nolisten_tcp", "-bool", "false"],
                   capture_output=True, check=False)
    subprocess.run(["/usr/bin/defaults", "write", "org.xquartz.X11", "no_auth", "-bool", "false"],
                   capture_output=True, check=False)
    # The setting applies when XQuartz starts, so restart it if it's running (the next step opens it).
    subprocess.run(["/usr/bin/osascript", "-e", 'if application "XQuartz" is running then quit application "XQuartz"'],
                   capture_output=True, check=False)
    import time
    time.sleep(2)
    return True


XAUTH_IN_CONTAINER = "/tmp/.omnilaunch-xauth"


def x11_cookie_path() -> str:
    return os.path.join(data_dir(), "x11", "xauthority")


def write_x11_cookie(display: str | None = None) -> bool:
    """Copy the X server's access cookie, usable from any address, into a file only for containers.
    Containers then prove they may draw windows instead of the server letting every local client in.
    Returns False if there's no cookie to copy (the caller then falls back to a narrower xhost rule)."""
    path = x11_cookie_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    os.chmod(folder, 0o700)                      # other users of this computer can't reach the cookie
    xauth = "/opt/X11/bin/xauth" if os.path.exists("/opt/X11/bin/xauth") else which("xauth")
    cookies = []
    if xauth:
        try:
            argv = [xauth, "nlist"] + ([display] if display else [])
            out = subprocess.run(argv, capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        magic = "MIT-MAGIC-COOKIE-1".encode().hex()
        # nlist lines start with a 4-digit address family; ffff means "any address".
        cookies = ["ffff" + line[4:] for line in out.splitlines() if magic in line.lower()]
    with open(path, "w"):                        # always exists, because containers mount it
        pass
    os.chmod(path, 0o644)                        # readable inside the container; its folder is private
    if not cookies:
        return False
    try:
        r = subprocess.run([xauth, "-f", path, "nmerge", "-"], input="\n".join(cookies) + "\n",
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and os.path.getsize(path) > 0


def _mac_container_x11(engine: str) -> tuple[list, list]:
    """Container arguments and pre-launch steps for showing windows through XQuartz."""
    host = "host.containers.internal" if os.path.basename(engine).startswith("podman") else "host.docker.internal"

    def grant_access() -> bool:
        """give the app a private copy of XQuartz's access cookie"""
        if write_x11_cookie():
            return True
        # No cookie (unusual): allow only connections from this Mac itself.
        xhost = "/opt/X11/bin/xhost" if os.path.exists("/opt/X11/bin/xhost") else "xhost"
        for rule in ("+localhost", "+127.0.0.1"):
            subprocess.run([xhost, rule], capture_output=True, check=False)
        return True

    pre = [(ensure_xquartz_network, False), (["/usr/bin/open", "-a", "XQuartz"], False), (grant_access, False)]
    args = ["-e", f"DISPLAY={host}:0", "-e", f"XAUTHORITY={XAUTH_IN_CONTAINER}",
            "-v", f"{x11_cookie_path()}:{XAUTH_IN_CONTAINER}:ro"]
    return args, pre


def _linux_container_x11() -> tuple[list, list]:
    """Container arguments and pre-launch steps for showing windows on this Linux desktop."""
    display = os.environ.get("DISPLAY", ":0")
    pre = []
    if which("xhost"):
        # Only this user (rootless Podman runs containers as them) and root (Docker), rather than
        # every local program and user.
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        rules = ([f"+SI:localuser:{user}"] if user and user != "root" else []) + ["+SI:localuser:root"]
        pre = [(["xhost", rule], False) for rule in rules]
    return ["-e", f"DISPLAY={display}", "-v", "/tmp/.X11-unix:/tmp/.X11-unix:ro"], pre


def linux_gui_image_ready() -> bool:
    engine = find_container_engine()
    if not engine:
        return False
    try:
        return subprocess.run([engine, "image", "inspect", LINUX_GUI_IMAGE], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def rosetta_installed() -> bool:
    if HOST_OS != "macos" or HOST_ARCH != "arm64":
        return False
    if os.path.exists("/Library/Apple/usr/share/rosetta/rosetta"):
        return True
    try:
        return subprocess.run(["/usr/bin/pgrep", "-q", "oahd"], check=False).returncode == 0
    except OSError:
        return False


def app_id(info: AppInfo) -> str:
    """Stable per-app id, so each app gets its own isolated environment."""
    base = os.path.splitext(os.path.basename(info.path.rstrip("/\\")))[0] or "app"
    base = "".join(c if c.isalnum() or c in "-_." else "_" for c in base)
    base = base.encode("utf-8")[:120].decode("utf-8", "ignore")
    digest = hashlib.sha1(info.path.encode()).hexdigest()[:8]
    return f"{base}-{digest}"


def host_path_for_windows(arg: str) -> str:
    """Files passed to a Windows program (e.g. 'open this .zip with 7-Zip') must be Windows paths.
    Wine shows this computer's whole filesystem as drive Z:, so /Users/me/a.zip -> Z:\\Users\\me\\a.zip.
    Anything that isn't an existing absolute path (options like /S) is passed through unchanged."""
    if HOST_OS == "windows" or not arg.startswith("/") or not os.path.exists(arg):
        return arg
    return "Z:" + arg.replace("/", "\\")


def _dll_overrides() -> str:
    """Wine's menu-entry maker stays off (OmniLaunch makes launchers itself); overrides the user set
    are kept, not replaced."""
    own = os.environ.get("WINEDLLOVERRIDES", "").strip(";")
    return "winemenubuilder.exe=d" + (";" + own if own else "")


def enclosing_env(path: str) -> str | None:
    """If an app lives inside one of OmniLaunch's environments (a program an installer put there),
    the name of that environment, e.g. "wine/7z2606-x64-8dc73050". Running the program there
    keeps its settings and avoids creating a second, duplicate Windows environment."""
    root = os.path.realpath(os.path.join(data_dir(), "prefixes"))
    real = os.path.realpath(path)
    if not real.startswith(root + os.sep):
        return None
    parts = os.path.relpath(real, root).split(os.sep)
    if len(parts) >= 3 and parts[0] in ("wine", "proton", "box64"):
        return parts[0] + "/" + parts[1]
    return None


def default_runner(info: AppInfo) -> str:
    if info.platform == Platform.ANDROID:
        return "android"
    if HOST_OS == "windows":
        if info.platform == Platform.WINDOWS:
            return "native"
        if info.platform == Platform.MACOS:
            return "native"   # explained as unsupported by _windows_native
        return "wsl" if find_wsl() or not find_container_engine() else "container"
    if info.platform == Platform.WINDOWS:
        if os.environ.get("OMNILAUNCH_WINDOWS_RUNNER") in RUNNERS:
            return os.environ["OMNILAUNCH_WINDOWS_RUNNER"]
        if HOST_OS == "linux" and (find_umu() or os.environ.get("OMNILAUNCH_PROTON")):
            # Proton (Valve's Wine for games, run in Steam's runtime) for games; plain Wine for apps and
            # installers, which start faster and don't need Proton's ~1 GB first download.
            from .detect import looks_like_game
            if not find_wine() or looks_like_game(info.executable):
                return "proton"
        if rosetta_era_over():
            return "box64"   # Wine on a Mac needs Rosetta, which macOS 28+ no longer offers for apps
        if find_wine():
            return "wine"
        from . import vms
        if vms.get("windows"):
            return "vm"
        # Nothing installed yet: on x86 Linux offer Proton (best for games), elsewhere Wine.
        return "proton" if HOST_OS == "linux" and HOST_ARCH == "x86_64" else "wine"
    if info.platform == Platform.SCRIPT:
        return "native"
    if HOST_OS == "macos":
        return "native" if info.platform == Platform.MACOS else "container"
    return "darling" if info.platform == Platform.MACOS else "native"


def plan(info: AppInfo, args: list[str] | None = None, runner: str | None = None,
         verbose: bool = False, env_name: str | None = None) -> LaunchPlan:
    """Build a launch plan. `runner` forces a specific layer; `env_name` reuses an existing environment
    (e.g. "wine/setup-1a2b3c4d") so programs installed there run with their settings and files."""
    args = list(args or [])
    if runner and runner not in RUNNERS:
        raise UnsupportedApp(f"Unknown runner '{runner}'.", f"Choose one of: {', '.join(RUNNERS)}")
    if not env_name and info.platform == Platform.WINDOWS:
        env_name = enclosing_env(info.path)
    if env_name:
        try:
            environment_path(env_name, must_exist=True)
        except ValueError as exc:
            raise UnsupportedApp(str(exc)) from exc
        env_name = env_name.replace("\\", "/")
        if runner and runner != env_name.split("/", 1)[0]:
            raise UnsupportedApp("The selected runner does not match this environment.",
                                 "Use a separate environment for each compatibility layer.")
        runner = runner or env_name.split("/", 1)[0]
    if info.platform == Platform.ARCHIVE and info.kind in ("DMG", "PKG"):
        return _mac_package(info)
    if info.platform == Platform.ARCHIVE:
        raise UnsupportedApp(
            f"{os.path.basename(info.path)} is an archive ({info.kind}), not an app.",
            ARCHIVE_HINTS.get(info.kind, "Extract it first, then run the app inside."))
    if info.platform == Platform.UNKNOWN and not runner:
        raise UnsupportedApp(f"Don't know how to run {info.path} ({info.kind}).",
                             "Use --runner to force one if you know what it is.")

    target = runner or default_runner(info)
    if target == "native":
        if info.platform == Platform.SCRIPT:
            lp = _script(info, args)
        elif HOST_OS == "macos":
            lp = _mac_native(info, args)
        elif HOST_OS == "windows":
            lp = _windows_native(info, args)
        else:
            lp = _linux_native(info, args)
    elif target in ("wine", "proton"):
        lp = _windows(info, args, target, verbose, env_name)
    elif target == "container":
        lp = _container(info, args)
    elif target == "wsl":
        lp = _wsl(info, args)
    elif target == "vm":
        lp = _vm(info, args)
    elif target == "box64":
        lp = _box64(info, args, verbose, env_name)
    elif target == "android":
        if info.platform != Platform.ANDROID:
            raise UnsupportedApp("The Android runner only runs Android apps (.apk).")
        from . import android
        lp = android.plan(info, args)
    else:
        lp = _darling(info, args)
    if lp.cwd is None:
        lp.cwd = os.path.dirname(info.executable)
    return lp


def _require_exec(info: AppInfo) -> None:
    if not os.access(info.executable, os.X_OK):
        raise UnsupportedApp(f"{os.path.basename(info.executable)} isn't marked as executable.",
                             f"Run: chmod +x {shlex.quote(info.executable)}")


def _script(info: AppInfo, args: list[str]) -> LaunchPlan:
    if os.access(info.executable, os.X_OK):
        return LaunchPlan("native", [info.executable, *args])
    # Not executable: call the interpreter from the shebang directly.
    try:
        interp = shlex.split(info.interpreter) if info.interpreter else []
    except ValueError as exc:
        raise UnsupportedApp(f"Invalid script interpreter: {exc}") from exc
    if not interp:
        raise UnsupportedApp("Script has an empty #! line.")
    return LaunchPlan("native (via interpreter)", [*interp, info.executable, *args])


# ---------------------------------------------------------------- Linux host

def _linux_native(info: AppInfo, args: list[str]) -> LaunchPlan:
    if info.platform == Platform.WINDOWS:
        raise UnsupportedApp("Windows apps need Wine, Proton or a Windows virtual machine on Linux.")
    if info.platform == Platform.MACOS:
        raise UnsupportedApp("Mac apps can't run natively on Linux.", "Use --runner darling.")
    if info.arch == "unknown" or info.arch in NATIVE_COMPAT.get(HOST_ARCH, {HOST_ARCH}):
        _require_exec(info)
        return LaunchPlan("native", [info.executable, *args])
    tr = which(*ARCH_TRANSLATORS.get(info.arch, []))
    if not tr:
        raise UnsupportedApp(
            f"{os.path.basename(info.path)} is built for {info.arch}, but this machine is {HOST_ARCH}.",
            "Install box64/FEX-Emu (x86 apps on ARM) or qemu-user to translate it, or use --runner container.")
    return LaunchPlan(f"native via {os.path.basename(tr)}", [tr, info.executable, *args],
                      notes=[f"CPU translation {info.arch} -> {HOST_ARCH}; expect slower performance."])


def _darling(info: AppInfo, args: list[str]) -> LaunchPlan:
    if HOST_OS == "macos":
        raise UnsupportedApp("Darling is for Linux. On a Mac, Mac apps run natively.", "Use --runner native.")
    if HOST_OS != "linux":
        raise UnsupportedApp("Darling only runs on Linux.")
    darling = which("darling")
    if not darling:
        raise UnsupportedApp(
            "This is a macOS app. On Linux, Mac apps can only run via Darling, which isn't installed.",
            "See https://www.darlinghq.org. Note: Darling mainly supports command-line Mac tools; "
            "most graphical Mac apps (Cocoa/Metal) won't run yet.", needs="darling")
    if info.archs and "x86_64" not in info.archs:
        raise UnsupportedApp(
            f"{os.path.basename(info.path)} is built only for {', '.join(info.archs)} (Apple Silicon).",
            "Darling can only run Intel (x86_64) Mac apps. Look for an Intel or Universal build.")
    if HOST_ARCH != "x86_64":
        raise UnsupportedApp("Darling only works on x86_64 Linux machines.")
    root = environment_path("darling/default")
    notes = ["Darling is experimental: GUI apps are unlikely to work."]
    if info.path.endswith(".app"):
        notes.append("Graphical .app bundle detected: launching anyway, but expect failure.")
    guest = "/Volumes/SystemRoot" + info.executable   # Darling sees the host filesystem here
    return LaunchPlan("darling", [darling, "shell", guest, *args], {"DPREFIX": root}, notes, prefix=root)


# ---------------------------------------------------------------- macOS host

def _mac_native(info: AppInfo, args: list[str]) -> LaunchPlan:
    if info.platform != Platform.MACOS:
        raise UnsupportedApp(f"This is a {info.platform.value} app; it can't run natively on a Mac.",
                             "Use --runner container (Linux apps) or --runner wine (Windows apps).")
    archs = set(info.archs) or ({info.arch} - {"unknown"})
    notes = []
    if archs and HOST_ARCH not in archs:
        if HOST_ARCH == "arm64" and "x86_64" in archs:
            if not rosetta_installed():
                raise UnsupportedApp("This is an Intel Mac app and Rosetta 2 isn't installed.",
                                     "Run: omnilaunch setup rosetta", needs="rosetta")
            notes.append("Intel app: running through Rosetta 2.")
        else:
            raise UnsupportedApp(f"This Mac app is built for {', '.join(sorted(archs))}, "
                                 f"but this Mac is {HOST_ARCH}.", "Look for a Universal build.")

    if info.path.endswith(".app"):
        # Let macOS launch bundles itself: handles the Dock, Gatekeeper prompts and sandboxing.
        argv = ["/usr/bin/open", info.path] + (["--args", *args] if args else [])
        notes.append("If macOS says the app is damaged or from an unidentified developer, "
                     "right-click it in Finder and choose Open once.")
        return LaunchPlan("native (open)", argv, notes=notes, cwd=os.path.dirname(info.path))
    _require_exec(info)
    return LaunchPlan("native", [info.executable, *args], notes=notes)


def _container(info: AppInfo, args: list[str]) -> LaunchPlan:
    if info.platform not in (Platform.LINUX, Platform.SCRIPT, Platform.UNKNOWN):
        raise UnsupportedApp("Containers run Linux apps only.")
    engine = find_container_engine()
    if not engine:
        hint = {"macos": "Install OrbStack, Docker Desktop or Podman (e.g. `brew install --cask orbstack`), "
                         "then start it.",
                "windows": "Install WSL instead (run `wsl --install` in an admin terminal), "
                           "or Docker Desktop / Podman Desktop."}.get(HOST_OS, "Install docker or podman.")
        raise UnsupportedApp("Linux apps need a container engine on this machine, and none was found.", hint,
                             needs="" if HOST_OS == "windows" else "container")
    if HOST_OS != "windows":   # Windows filesystems have no executable flag
        _require_exec(info)
    folder = os.path.dirname(info.executable)
    # Windows paths (C:\\...) can't be used inside a Linux container, so mount the folder at /work there.
    guest_folder = "/work" if HOST_OS == "windows" else folder
    guest_exe = "/work/" + os.path.basename(info.executable) if HOST_OS == "windows" else info.executable
    image = os.environ.get("OMNILAUNCH_LINUX_IMAGE", DEFAULT_LINUX_IMAGE)
    argv = [engine, "run", "--rm", "-i"]
    argv += _container_privileges(engine)
    if sys.stdin.isatty() and sys.stdout.isatty():
        argv.append("-t")
    arch = info.arch if info.arch in CONTAINER_PLATFORMS else HOST_ARCH
    argv += ["--platform", CONTAINER_PLATFORMS.get(arch, "linux/amd64"),
             "-v", f"{folder}:{guest_folder}", "-w", guest_folder, "-e", f"HOME={guest_folder}"]
    if info.kind == "AppImage":
        argv += ["-e", "APPIMAGE_EXTRACT_AND_RUN=1"]
    pre = []
    if info.gui:
        gui_argv, image, pre = _container_display(engine)
        argv += gui_argv
    notes = [f"Running in a {image} container ({os.path.basename(engine)}); shared app folder: {folder}."]
    if info.gui:
        notes.append("Graphical app: its windows are shown on this computer's screen.")
    if HOST_OS != "linux" and info.arch not in ("unknown", HOST_ARCH) and info.arch in CONTAINER_PLATFORMS:
        notes.append(f"{info.arch} Linux app on an {HOST_ARCH} machine: emulated, so slower.")
    argv += [image, guest_exe, *args]
    return LaunchPlan(f"container ({os.path.basename(engine)})", argv, notes=notes, pre=pre)


def _container_display(engine: str):
    """Extra container arguments, image and pre-launch steps so a Linux GUI app can show windows."""
    image = LINUX_GUI_IMAGE if linux_gui_image_ready() else os.environ.get(
        "OMNILAUNCH_LINUX_IMAGE", DEFAULT_LINUX_IMAGE)
    if HOST_OS == "macos":
        if not xquartz_installed():
            raise UnsupportedApp("This Linux app has windows, and showing them on a Mac needs XQuartz.",
                                 "Run: omnilaunch setup linux-gui", needs="linux-gui")
        if image != LINUX_GUI_IMAGE:
            raise UnsupportedApp("Graphical Linux apps need OmniLaunch's Linux GUI image, which isn't built yet.",
                                 "Run: omnilaunch setup linux-gui", needs="linux-gui")
        args, pre = _mac_container_x11(engine)
        return args, image, pre
    if HOST_OS == "linux":
        args, pre = _linux_container_x11()
        return args, image, pre
    raise UnsupportedApp("Graphical Linux apps on Windows run through WSL, not a container.", "Use --runner wsl.")


def _vm(info: AppInfo, args: list[str]) -> LaunchPlan:
    if info.platform not in (Platform.WINDOWS, Platform.UNKNOWN):
        raise UnsupportedApp("Virtual machines are only set up for Windows apps so far.")
    if HOST_OS == "windows":
        raise UnsupportedApp("This is Windows already: Windows apps run natively.", "Use --runner native.")
    if "DLL" in info.kind:
        raise UnsupportedApp(f"{os.path.basename(info.path)} is a Windows library (DLL), not an app.")
    from . import vms
    return vms.plan_windows_app(info, args)


# ---------------------------------------------------------------- Mac disk images and installers

def _mac_package(info: AppInfo) -> LaunchPlan:
    name = os.path.basename(info.path)
    if HOST_OS != "macos":
        where = "Windows" if HOST_OS == "windows" else "Linux"
        raise UnsupportedApp(
            f"{name} is a Mac app installer, and Mac apps can't be installed on {where}.",
            "Look for the " + where + " version of this app on the developer's website. (Nothing can run Mac "
            "apps on " + where + ", and Apple's licence only allows macOS on Apple hardware.)")
    if info.kind == "PKG":
        return LaunchPlan("install (macOS Installer)", ["/usr/bin/open", "-W", info.path],
                          notes=["Opening Apple's Installer for this package."])
    lp = LaunchPlan("install (disk image)", ["/usr/bin/true"],
                    notes=["Copies the app from the disk image into Applications, then opens it."])

    def install_from_dmg() -> bool:
        """mount the disk image, copy its app into ~/Applications, then unmount it"""
        import tempfile
        mount = tempfile.mkdtemp(prefix="omnilaunch-dmg-")
        attached = False
        try:
            # Some disk images show a licence; answering Y accepts it, as double-clicking would ask you to.
            r = subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen",
                                "-mountpoint", mount, info.path], input=b"Y\n", capture_output=True)
            if r.returncode != 0:
                # stdout can contain licence text; report only a bounded native error,
                # with terminal controls and line breaks removed.
                detail = (r.stderr or b"")[-1024:].decode("utf-8", "replace")
                detail = " ".join("".join(c if c.isprintable() else " " for c in detail).split())
                message = f"Could not mount {name!r} (hdiutil exit {r.returncode})"
                raise UnsupportedApp(message + (": " + detail if detail else "."),
                                     "Open the disk image in Finder to see macOS's explanation.")
            attached = True
            items = sorted(os.listdir(mount))
            apps = [i for i in items if i.endswith(".app") and os.path.isdir(os.path.join(mount, i))
                    and not os.path.islink(os.path.join(mount, i))]
            pkgs = [i for i in items if i.endswith((".pkg", ".mpkg"))
                    and not os.path.islink(os.path.join(mount, i))]
            if apps:
                from .archives import replace_tree
                from .storage import file_lock
                dest_dir = "/Applications" if os.access("/Applications", os.W_OK) else os.path.expanduser("~/Applications")
                os.makedirs(dest_dir, exist_ok=True)
                dest = os.path.join(dest_dir, apps[0])
                lock = hashlib.sha256(dest.encode()).hexdigest()
                with file_lock(os.path.join(data_dir(), "locks", f"install-{lock}.lock")), \
                        tempfile.TemporaryDirectory(prefix=".omnilaunch-", dir=dest_dir) as temporary:
                    staged = os.path.join(temporary, apps[0])
                    subprocess.run(["/usr/bin/ditto", os.path.join(mount, apps[0]), staged], check=True)
                    if not os.path.isfile(os.path.join(staged, "Contents", "Info.plist")):
                        raise UnsupportedApp(f"Cannot install {apps[0]!r} from {name!r}: "
                                             "the copied app is missing Contents/Info.plist.")
                    replace_tree(staged, dest)
                lp.argv = ["/usr/bin/open", dest]
                lp.notes.append(f"Installed {apps[0]} into {dest_dir}.")
                return True
            if pkgs:
                with tempfile.TemporaryDirectory(prefix="omnilaunch-pkg-") as temporary:
                    copy = os.path.join(temporary, pkgs[0])
                    subprocess.run(["/usr/bin/ditto", os.path.join(mount, pkgs[0]), copy], check=True)
                    result = subprocess.run(["/usr/bin/open", "-W", copy], check=False)
                    if result.returncode != 0:
                        raise UnsupportedApp(f"macOS Installer could not open {pkgs[0]!r} "
                                             f"from {name!r} (exit {result.returncode}).")
                    return True
            raise UnsupportedApp(f"{name!r} does not contain an app or installer at its top level.",
                                 "Open the disk image in Finder to inspect its contents.")
        finally:
            if attached:
                subprocess.run(["/usr/bin/hdiutil", "detach", mount, "-quiet"], check=False)
            try:
                os.rmdir(mount)  # never recursively delete a mount if detaching failed
            except OSError:
                pass

    lp.pre = [(install_from_dmg, True)]
    return lp


# ---------------------------------------------------------------- Windows host

def _windows_native(info: AppInfo, args: list[str]) -> LaunchPlan:
    if info.platform == Platform.MACOS:
        raise UnsupportedApp(
            "Mac apps can't run on Windows: no compatibility layer for them exists.",
            "Look for the Windows version of this app. (Apple's licence only allows macOS on Apple hardware, "
            "so a macOS virtual machine isn't an option on a PC.)")
    if info.platform in (Platform.LINUX, Platform.SCRIPT):
        raise UnsupportedApp("Linux apps can't run natively on Windows.", "Use --runner wsl.")
    notes = []
    if info.arch == "arm64" and HOST_ARCH != "arm64":
        raise UnsupportedApp("This Windows app is built for ARM PCs only, and this PC is x86_64.",
                             "Look for the x64 version.")
    if HOST_ARCH == "arm64" and info.arch in ("x86", "x86_64"):
        notes.append("x86 app on a Windows ARM PC: Windows emulates it automatically, so it may be slower.")
    ext = os.path.splitext(info.executable.lower())[1]
    if ext == ".msi":
        argv = ["msiexec", "/i", info.executable, *args]
    elif ext in (".bat", ".cmd"):
        argv = ["cmd", "/c", info.executable, *args]
    elif ext == ".lnk":
        argv = ["cmd", "/c", "start", "", info.executable, *args]
    else:
        argv = [info.executable, *args]
    return LaunchPlan("native", argv, notes=notes)


def _wsl(info: AppInfo, args: list[str]) -> LaunchPlan:
    if HOST_OS != "windows":
        raise UnsupportedApp("WSL is only available on Windows.")
    if info.platform not in (Platform.LINUX, Platform.SCRIPT, Platform.UNKNOWN):
        raise UnsupportedApp("WSL runs Linux apps only.")
    wsl = find_wsl()
    if not wsl or not wsl_distros():
        raise UnsupportedApp("Linux apps on Windows need WSL with a Linux distribution, which isn't set up.",
                             "Run: omnilaunch setup wsl (or `wsl --install`), then restart.", needs="wsl")
    guest_exe = to_wsl_path(info.executable)
    guest_dir = to_wsl_path(os.path.dirname(info.executable))
    notes = ["Running in WSL. On Windows 11, graphical Linux apps open in their own windows (WSLg)."]
    if HOST_ARCH == "arm64" and info.arch in ("x86_64", "x86"):
        notes.append("x86 Linux app on a Windows ARM PC: WSL needs qemu-user/binfmt set up inside Linux.")
    if info.kind == "AppImage":
        notes.append("AppImage: extracting instead of mounting (WSL usually has no FUSE).")
        return LaunchPlan("wsl", [wsl, "--cd", guest_dir, "--exec", "env", "APPIMAGE_EXTRACT_AND_RUN=1",
                                  guest_exe, *args], notes=notes)
    if info.platform == Platform.SCRIPT and info.interpreter:
        # Files on C: may lack the executable bit inside WSL, so call the interpreter explicitly.
        return LaunchPlan("wsl", [wsl, "--cd", guest_dir, "--exec", *shlex.split(info.interpreter),
                                  guest_exe, *args], notes=notes)
    return LaunchPlan("wsl", [wsl, "--cd", guest_dir, "--exec", guest_exe, *args], notes=notes)


# ---------------------------------------------------------------- Windows apps on Linux/macOS

def _windows(info: AppInfo, args: list[str], runner: str, verbose: bool,
             env_name: str | None = None) -> LaunchPlan:
    if info.platform not in (Platform.WINDOWS, Platform.UNKNOWN):
        raise UnsupportedApp(f"Wine and Proton run Windows apps, but this is a {info.platform.value} app.")
    if HOST_OS == "windows":
        raise UnsupportedApp("This is Windows already: Windows apps run natively.", "Use --runner native.")
    if "DLL" in info.kind:
        raise UnsupportedApp(f"{os.path.basename(info.path)} is a Windows library (DLL), not an app.",
                             "Run the .exe that uses it instead.")
    try:
        root = environment_path(env_name or f"{runner}/{app_id(info)}")
    except ValueError as exc:
        raise UnsupportedApp(str(exc)) from exc
    notes = [f"Isolated Windows environment: {root}"]
    if not os.path.isdir(os.path.join(root, "drive_c")) and not os.path.isdir(os.path.join(root, "pfx")):
        notes.append("First launch: setting up the Windows environment can take a minute.")
    if HOST_OS == "linux" and HOST_ARCH not in ("x86_64", "x86") and info.arch in ("x86_64", "x86"):
        if which("box64") or which("FEXInterpreter"):
            notes.append("Intel Windows app on ARM: Wine and the app are translated (Box64), so expect it to be slower.")
        else:
            notes.append("x86 Windows app on an ARM host: needs an Intel Wine translated by FEX or box64 "
                         "(built into OmniLaunch OS).")
    ext = os.path.splitext(info.executable.lower())[1]

    special = {".msi": ["msiexec", "/i"], ".bat": ["cmd", "/c"], ".cmd": ["cmd", "/c"], ".lnk": ["start", "/unix"]}
    if runner == "proton":
        if HOST_OS != "linux":
            raise UnsupportedApp("Proton only runs on Linux.", "Use --runner wine.")
        proton = os.environ.get("OMNILAUNCH_PROTON")
        umu = find_umu()
        env = {} if verbose else {"WINEDEBUG": "-all"}
        if umu:
            # umu-launcher runs Proton inside Valve's Steam Linux Runtime, exactly as Steam would,
            # downloading Proton itself the first time. This is what makes most games just work.
            env.update({"WINEPREFIX": root, "GAMEID": os.environ.get("OMNILAUNCH_GAMEID", "0"),
                        "WINEDLLOVERRIDES": _dll_overrides()})
            if proton and os.path.exists(proton):
                env["PROTONPATH"] = os.path.dirname(os.path.abspath(proton))
            notes.append("Running through Proton (umu-launcher). The first launch downloads Proton and "
                         "the Steam runtime, which takes a few minutes.")
            return LaunchPlan("proton (umu)", [umu, *special.get(ext, []), info.executable,
                                               *[host_path_for_windows(a) for a in args]],
                              env, notes, prefix=root)
        if not proton or not os.path.exists(proton):
            raise UnsupportedApp("Proton (the best way to run Windows games on Linux) isn't installed.",
                                 "Run: omnilaunch setup proton", needs="proton")
        env.update({"STEAM_COMPAT_DATA_PATH": root,
                    "STEAM_COMPAT_CLIENT_INSTALL_PATH": os.path.expanduser("~/.steam/steam")})
        return LaunchPlan("proton", [proton, "run", *special.get(ext, []), info.executable, *args],
                          env, notes, prefix=root)

    wine = find_wine()
    if not wine:
        from . import vms
        hint = _wine_hint() + (" Or use --runner vm." if vms.get("windows") else "")
        raise UnsupportedApp("This is a Windows app and Wine isn't installed.", hint, needs="wine")
    if HOST_OS == "macos" and HOST_ARCH == "arm64" and not rosetta_installed():
        notes.append("Wine on Apple Silicon needs Rosetta 2: softwareupdate --install-rosetta --agree-to-license")
    # Wine's own menu-entry maker is off: OmniLaunch adds installed programs to the app menu itself.
    env = {"WINEPREFIX": root, "WINEDLLOVERRIDES": _dll_overrides()}
    if not verbose:
        env["WINEDEBUG"] = "-all"
    # Tell Wine exactly where its server is: it normally works that out from its own location, which it
    # can't see when translated (FEX on ARM) or started through a link, and then fails with
    # "could not exec wineserver".
    server = find_wineserver(wine)
    if server:
        env["WINESERVER"] = os.path.realpath(server)

    argv = [wine, *special.get(ext, []), info.executable, *[host_path_for_windows(a) for a in args]]
    label = f"wine ({ext.lstrip('.')})" if ext in special else "wine"
    translator = _x86_translator_for(wine)
    if translator:
        # Intel Wine on an ARM computer: run it through Box64, which handles Wine's preloader.
        argv = [translator, *argv]
        env.update({"BOX64_NOBANNER": "1", "BOX64_LOG": "1" if verbose else "0"})
        label += " via Box64"
    return LaunchPlan(label, argv, env, notes, prefix=root)


def _is_x86_64_elf(path: str) -> bool:
    try:
        with open(os.path.realpath(path), "rb") as f:
            head = f.read(20)
    except OSError:
        return False
    return head[:4] == b"\x7fELF" and int.from_bytes(head[18:20], "little") == 62


def _x86_translator_for(wine: str) -> str | None:
    """Box64, when this is an ARM Linux computer whose Wine is an Intel build and Box64 is installed
    (as on OmniLaunch OS). OMNILAUNCH_X86_TRANSLATOR=fex leaves it to FEX instead."""
    if HOST_OS != "linux" or HOST_ARCH != "arm64" or os.environ.get("OMNILAUNCH_X86_TRANSLATOR") == "fex":
        return None
    box64 = which("box64")
    return box64 if box64 and _is_x86_64_elf(wine) else None


WARM_SECONDS = 900   # keep each environment's Wine server up 15 minutes after its last program exits


def find_wineserver(wine: str) -> str | None:
    """Wine's server program, which distributions keep in different places."""
    here = os.path.dirname(os.path.realpath(wine))
    for path in (os.path.join(os.path.dirname(wine), "wineserver"), os.path.join(here, "wineserver"),
                 os.path.join(here, "wineserver64"), "/usr/lib/wine/wineserver64", "/usr/lib/wine/wineserver",
                 "/usr/lib/x86_64-linux-gnu/wine/wineserver"):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return which("wineserver")


def run_collect(argv, **kw) -> subprocess.CompletedProcess:
    """subprocess.run with its output collected through temporary files rather than pipes.
    Wine leaves helper processes (services.exe, winedevice.exe) running for as long as its server does,
    and they inherit the output pipes, so reading a pipe to the end would wait until the server quits:
    up to WARM_SECONDS once it's kept warm. Files don't wait."""
    import tempfile
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        r = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, **kw)
        out.seek(0), err.seek(0)
        r.stdout = out.read().decode("utf-8", "replace")
        r.stderr = err.read().decode("utf-8", "replace")
    return r


def wineserver_command(launch_argv: list) -> list | None:
    """How to run Wine's server for a launch command: the server next to that launch's Wine, through Box64
    when Wine itself runs through Box64 (otherwise an ARM computer would hand it to a different
    translator). Accepts a plan's argv, or just a Wine path."""
    argv = [launch_argv] if isinstance(launch_argv, str) else list(launch_argv)
    if not argv:
        return None
    if os.path.basename(argv[0]) == "box64" and len(argv) > 1:
        server = find_wineserver(argv[1])
        return [argv[0], server] if server else None
    server = find_wineserver(argv[0])
    return [server] if server else None


def warm_wineserver(launch_argv, prefix: str) -> bool:
    """Keep this environment's Wine server running for a while, so the next launch skips its start-up.
    Call it after a program (and anything it started) has finished: normally the server quits a few
    seconds after the last Windows program closes. launch_argv: the plan's argv (or a Wine path)."""
    server = wineserver_command(launch_argv)
    if not server or not os.path.isdir(os.path.join(prefix, "drive_c")):
        return False
    try:
        subprocess.Popen([*server, f"-p{WARM_SECONDS}"], env={**os.environ, "WINEPREFIX": prefix},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
    except OSError:
        return False
    return True


def _wine_hint() -> str:
    if HOST_OS == "macos":
        return ("Download 'Wine Stable' from https://github.com/Gcenx/macOS_Wine_builds/releases and drag it "
                "to Applications (or use MacPorts). Homebrew's Wine casks were disabled in September 2026.")
    for mgr, cmd in (("apt", "sudo apt install"), ("dnf", "sudo dnf install"),
                     ("pacman", "sudo pacman -S"), ("zypper", "sudo zypper install")):
        if which(mgr):
            return f"Install it with: {cmd} wine"
    return "Install 'wine' with your system package manager."


# ---------------------------------------------------------------- Windows apps without Rosetta (Box64)

BOX64_IMAGE = "omnilaunch/wine-box64"
ROSETTA_LIMITED_FROM = 28   # Apple: from macOS 28, Rosetta only serves certain older games


def mac_major() -> int:
    """macOS major version (e.g. 27), or 0 if not a Mac / unknown."""
    if HOST_OS != "macos":
        return 0
    try:
        out = subprocess.run(["/usr/bin/sw_vers", "-productVersion"], capture_output=True, text=True,
                             timeout=10).stdout.strip()
        return int(out.split(".")[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        try:
            return int(host_platform.mac_ver()[0].split(".")[0])
        except ValueError:
            return 0


def rosetta_era_over() -> bool:
    """True on Apple Silicon Macs where Wine can no longer rely on Rosetta (macOS 28+)."""
    return HOST_OS == "macos" and HOST_ARCH == "arm64" and mac_major() >= ROSETTA_LIMITED_FROM


def box64_image_ready() -> bool:
    engine = find_container_engine()
    if not engine:
        return False
    try:
        return subprocess.run([engine, "image", "inspect", BOX64_IMAGE], capture_output=True,
                              timeout=20).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _box64(info: AppInfo, args: list, verbose: bool, env_name: str | None) -> LaunchPlan:
    """Run an Intel Windows app on an ARM computer without Rosetta: an ARM64 Linux container
    (the hidden VM Docker/Podman/OrbStack already run) where Box64 translates Intel code and Wine
    provides Windows. The app's environment lives on this computer, like every other one."""
    if info.platform not in (Platform.WINDOWS, Platform.UNKNOWN):
        raise UnsupportedApp(f"Box64 + Wine runs Windows apps, but this is a {info.platform.value} app.")
    if HOST_OS == "windows":
        raise UnsupportedApp("This is Windows already: Windows apps run natively.", "Use --runner native.")
    if "DLL" in info.kind:
        raise UnsupportedApp(f"{os.path.basename(info.path)} is a Windows library (DLL), not an app.",
                             "Run the .exe that uses it instead.")
    engine = find_container_engine()
    if not engine or not box64_image_ready():
        raise UnsupportedApp("Running Windows apps without Rosetta needs OmniLaunch's Box64 + Wine "
                             "environment, which isn't set up yet.", "Run: omnilaunch setup box64", needs="box64")
    try:
        root = environment_path(env_name or f"box64/{app_id(info)}")
    except ValueError as exc:
        raise UnsupportedApp(str(exc)) from exc
    home = os.path.expanduser("~")
    mounts = [home]
    for path in (os.path.dirname(info.executable), root):
        if not (path == home or path.startswith(home + os.sep)) and path not in mounts:
            mounts.append(path)
    argv = [engine, "run", "--rm", "-i", "--platform", "linux/arm64"]
    if sys.stdin.isatty() and sys.stdout.isatty():
        argv.append("-t")
    argv += _container_privileges(engine)
    for m in mounts:
        argv += ["-v", f"{m}:{m}"]
    argv += ["-e", f"HOME={home}", "-e", f"WINEPREFIX={root}", "-e", "WINEDLLOVERRIDES=winemenubuilder.exe=d",
             "-e", "WINEDEBUG=" + ("" if verbose else "-all"), "-e", "BOX64_LOG=" + ("1" if verbose else "0"),
             "-w", os.path.dirname(info.executable)]
    pre: list = []
    if HOST_OS == "macos":
        if not xquartz_installed():
            raise UnsupportedApp("Windows apps need XQuartz to show their windows when running without Rosetta.",
                                 "Run: omnilaunch setup box64", needs="box64")
        x11_args, pre = _mac_container_x11(engine)
        argv += x11_args
    elif os.environ.get("DISPLAY"):
        x11_args, pre = _linux_container_x11()
        argv += x11_args
    ext = os.path.splitext(info.executable.lower())[1]
    special = {".msi": ["msiexec", "/i"], ".bat": ["cmd", "/c"], ".cmd": ["cmd", "/c"], ".lnk": ["start", "/unix"]}
    # Wait for every Windows process in the environment (installers often hand off to a child and exit).
    script = 'box64 /opt/wine/bin/wine "$@"; s=$?; box64 /opt/wine/bin/wineserver -w; exit $s'
    argv += [BOX64_IMAGE, "sh", "-c", script, "omnilaunch", *special.get(ext, []), info.executable,
             *[host_path_for_windows(a) for a in args]]
    notes = [f"Isolated Windows environment: {root}",
             "Running through Box64 + Wine in a Linux VM (no Rosetta needed)."]
    if not os.path.isdir(os.path.join(root, "drive_c")):
        notes.append("First launch: setting up the Windows environment takes a few minutes.")
    label = f"box64 ({ext.lstrip('.')})" if ext in special else "box64"
    return LaunchPlan(label, argv, {}, notes, prefix=root, pre=pre)

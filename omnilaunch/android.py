"""Run Android apps (.apk): install them into an Android environment and launch them.

Linux with Waydroid installed: Waydroid (Android in a container, apps get their own windows).
Everywhere else: Google's official Android Emulator. OmniLaunch installs it itself (no Android
Studio, no Java) by downloading the packages Google's SDK manager would, and creates a virtual
device called "omnilaunch".
"""

from __future__ import annotations

import os
import re
import configparser
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
import urllib.parse

from . import runners
from .storage import atomic_write, file_lock

REPO = "https://dl.google.com/android/repository/"
REPO_INDEX = REPO + "repository2-3.xml"
SYSIMG_INDEX = REPO + "sys-img/google_apis/sys-img2-3.xml"
PREFERRED_API = 34
AVD_NAME = "omnilaunch"
EMULATOR_PORT = 5580
EMULATOR_SERIAL = f"emulator-{EMULATOR_PORT}"


def sdk_root() -> str:
    return os.path.join(runners.data_dir(), "android", "sdk")


def avd_home() -> str:
    return os.path.join(runners.data_dir(), "android", "avd")


def _exe(name: str) -> str:
    return name + (".exe" if runners.HOST_OS == "windows" else "")


def emulator_path() -> str:
    return os.path.join(sdk_root(), "emulator", _exe("emulator"))


def adb_path() -> str:
    return os.path.join(sdk_root(), "platform-tools", _exe("adb"))


def emulator_ready() -> bool:
    return (os.path.exists(emulator_path()) and os.path.exists(adb_path())
            and os.path.exists(os.path.join(avd_home(), AVD_NAME + ".ini")))


def waydroid() -> str | None:
    return runners.which("waydroid") if runners.HOST_OS == "linux" else None


def waydroid_ready() -> bool:
    config = configparser.ConfigParser()
    try:
        if not config.read("/var/lib/waydroid/waydroid.cfg"):
            return False
        images = config.get("waydroid", "images_path", fallback="/var/lib/waydroid/images")
        return all(os.path.isfile(os.path.join(images, name)) for name in ("system.img", "vendor.img"))
    except (OSError, configparser.Error):
        return False


def env() -> dict:
    return {"ANDROID_SDK_ROOT": sdk_root(), "ANDROID_HOME": sdk_root(), "ANDROID_AVD_HOME": avd_home()}


def guest_abi() -> str:
    return "arm64-v8a" if runners.HOST_ARCH == "arm64" else "x86_64"


# ---------------------------------------------------------------- picking downloads from Google's index

def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _find(el, name):
    return next((c for c in el if _local(c.tag) == name), None)


def _iter(el, name):
    return (c for c in el.iter() if _local(c.tag) == name)


def _stable(pkg) -> bool:
    ref = _find(pkg, "channelRef")
    return ref is None or ref.get("ref") in ("channel-0", None)


def host_os_name() -> str:
    return {"macos": "macosx", "windows": "windows"}.get(runners.HOST_OS, "linux")


def host_arch_name() -> str:
    return "aarch64" if runners.HOST_ARCH == "arm64" else "x64"


def _archive_url(value: str, images: bool = False) -> str:
    """The SDK index can refer only to downloads in Google's HTTPS repository."""
    if not isinstance(value, str) or not value or any(ord(c) < 33 for c in value):
        raise ValueError("Google's index contains an invalid archive URL.")
    base = REPO + ("sys-img/google_apis/" if images else "")
    url = urllib.parse.urljoin(base, value)
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "dl.google.com"
            or not parsed.path.startswith("/android/repository/") or ".." in parsed.path.split("/")):
        raise ValueError("Google's index contains an archive outside its HTTPS repository.")
    return url


def pick_emulator_url(index_xml: bytes) -> str:
    root = ET.fromstring(index_xml)
    for pkg in _iter(root, "remotePackage"):
        if pkg.get("path") != "emulator" or not _stable(pkg):
            continue
        for archive in _iter(pkg, "archive"):
            os_el, arch_el = _find(archive, "host-os"), _find(archive, "host-arch")
            if os_el is None or os_el.text != host_os_name():
                continue
            if arch_el is not None and arch_el.text != host_arch_name():
                continue
            url_el = next(_iter(archive, "url"), None)
            url = url_el.text if url_el is not None else None
            return _archive_url(url)
    raise ValueError("No Android Emulator download for this computer was found in Google's index.")


def pick_system_image(index_xml: bytes, abi: str) -> tuple[int, str]:
    """(api level, url) of the Google APIs system image to use: API 34 if offered, else the newest."""
    root = ET.fromstring(index_xml)
    found = {}
    for pkg in _iter(root, "remotePackage"):
        parts = (pkg.get("path") or "").split(";")
        if len(parts) != 4 or parts[0] != "system-images" or parts[2] != "google_apis" or parts[3] != abi or not _stable(pkg):
            continue
        try:
            api = int(parts[1].replace("android-", ""))
        except ValueError:
            continue
        if api < 1:
            continue
        url_el = next(_iter(pkg, "url"), None)
        url = url_el.text if url_el is not None else None
        found[api] = _archive_url(url, images=True)
    if not found:
        raise ValueError(f"No Android system image for {abi} was found in Google's index.")
    near = [a for a in found if a <= PREFERRED_API + 2]
    api = PREFERRED_API if PREFERRED_API in found else max(near or found)
    return api, found[api]


def archive_sha1(index_xml: bytes, url: str) -> str | None:
    """The SHA-1 checksum Google's index lists for the archive at url, or None if it lists none."""
    try:
        _archive_url(url)
    except ValueError:
        return None
    root = ET.fromstring(index_xml)
    images = _local(root.tag) == "sdk-sys-img"
    for archive in _iter(root, "archive"):
        url_el = next(_iter(archive, "url"), None)
        if url_el is None:
            continue
        if url != _archive_url(url_el.text or "", images=images):
            continue
        for checksum in _iter(archive, "checksum"):
            value = (checksum.text or "").strip().lower()
            if checksum.get("type", "sha1") == "sha1" and re.fullmatch(r"[0-9a-f]{40}", value):
                return value
    return None


def pick_platform_tools_url(index_xml: bytes) -> str:
    """Platform tools for this computer from Google's index (so the download has a checksum)."""
    root = ET.fromstring(index_xml)
    for pkg in _iter(root, "remotePackage"):
        if pkg.get("path") != "platform-tools" or not _stable(pkg):
            continue
        for archive in _iter(pkg, "archive"):
            os_el = _find(archive, "host-os")
            if os_el is not None and os_el.text != host_os_name():
                continue
            url_el = next(_iter(archive, "url"), None)
            url = url_el.text if url_el is not None else None
            return _archive_url(url)
    raise ValueError("No platform tools archive for this computer was found in Google's index.")


def platform_tools_url() -> str:
    name = {"macos": "darwin", "windows": "windows"}.get(runners.HOST_OS, "linux")
    return REPO + "platform-tools-latest-" + name + ".zip"


def write_avd(api: int, abi: str) -> None:
    """Create the 'omnilaunch' virtual device by hand (what avdmanager would do, minus Java)."""
    if not isinstance(api, int) or api < 1 or abi not in ("x86_64", "arm64-v8a"):
        raise ValueError("Invalid Android system image.")
    avd_dir = os.path.join(avd_home(), AVD_NAME + ".avd")
    os.makedirs(avd_dir, exist_ok=True)
    os.makedirs(os.path.join(sdk_root(), "platforms"), exist_ok=True)   # emulator checks the SDK looks valid
    cpu = "arm64" if abi.startswith("arm64") else "x86_64"
    config = {
        "AvdId": AVD_NAME, "avd.ini.displayname": "OmniLaunch", "avd.ini.encoding": "UTF-8",
        "abi.type": abi, "hw.cpu.arch": cpu, "hw.cpu.ncore": "4",
        "image.sysdir.1": f"system-images/android-{api}/google_apis/{abi}/",
        "tag.id": "google_apis", "tag.display": "Google APIs", "PlayStore.enabled": "false",
        "hw.ramSize": "4096", "vm.heapSize": "512", "disk.dataPartition.size": "8G",
        "hw.keyboard": "yes", "hw.gpu.enabled": "yes", "hw.gpu.mode": "auto",
        "hw.lcd.width": "1080", "hw.lcd.height": "2340", "hw.lcd.density": "420",
        "showDeviceFrame": "no", "fastboot.forceColdBoot": "no",
    }
    atomic_write(os.path.join(avd_dir, "config.ini"), "".join(f"{k}={v}\n" for k, v in config.items()))
    atomic_write(os.path.join(avd_home(), AVD_NAME + ".ini"),
                 f"avd.ini.encoding=UTF-8\npath={avd_dir}\npath.rel=avd/{AVD_NAME}.avd\ntarget=android-{api}\n")


# ---------------------------------------------------------------- launching

def _adb(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run([adb_path(), *args], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **env()})


def emulator_running() -> bool:
    try:
        result = _adb("-s", EMULATOR_SERIAL, "emu", "avd", "name", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.splitlines()[:1] == [AVD_NAME]


def start_emulator_and_wait(timeout: float = 300) -> bool:
    """Boot the virtual phone (if it isn't already running) and wait until Android is ready."""
    with file_lock(os.path.join(runners.data_dir(), "locks", "android-emulator.lock"), timeout=timeout):
        if not emulator_running():
            # Never reuse a different virtual phone (or a USB-connected personal device).
            devices = _adb("devices", timeout=15)
            if any(line.split()[:1] == [EMULATOR_SERIAL] for line in devices.stdout.splitlines()):
                return False
            process = subprocess.Popen(
                [emulator_path(), "-avd", AVD_NAME, "-port", str(EMULATOR_PORT),
                 "-no-boot-anim", "-no-snapshot-save"], env={**os.environ, **env()},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=(os.name != "nt"))
        else:
            process = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process is not None and process.poll() is not None:
                return False
            try:
                if emulator_running() and _adb("-s", EMULATOR_SERIAL, "shell", "getprop",
                                               "sys.boot_completed", timeout=15).stdout.strip() == "1":
                    return True
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(3)
        return False


def start_waydroid_and_wait(timeout: float = 120) -> bool:
    """Start the Waydroid session if needed and wait until it's running."""
    wd = waydroid()
    if not wd or not waydroid_ready():
        return False

    def running() -> bool:
        try:
            status = subprocess.run([wd, "status"], capture_output=True, text=True, timeout=15)
            return status.returncode == 0 and bool(re.search(r"^Session:\s+RUNNING\s*$", status.stdout, re.M))
        except (OSError, subprocess.SubprocessError):
            return False

    if not running():
        from .desktop import run_as_admin
        systemctl = runners.which("systemctl")
        if systemctl:
            active = subprocess.run([systemctl, "is-active", "--quiet", "waydroid-container.service"], timeout=15)
            if active.returncode:
                result = subprocess.run(run_as_admin([systemctl, "start", "waydroid-container.service"]), timeout=90)
                if result.returncode:
                    return False
        subprocess.Popen([wd, "session", "start"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if running():
            return True
        time.sleep(2)
    return False


def plan(info, args: list) -> "runners.LaunchPlan":
    if info.kind != "APK":
        raise runners.UnsupportedApp(
            f"{os.path.basename(info.path)} is a split Android bundle ({info.kind}), which can't be installed directly.",
            "Download the single .apk version of the app instead.")
    if not info.package or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+", info.package):
        raise runners.UnsupportedApp("Couldn't read the app's package name from this APK; it may be damaged.")
    notes = []
    wd = waydroid()
    if wd:
        if not waydroid_ready():
            raise runners.UnsupportedApp("Waydroid's Android system image has not been initialized.",
                                         "Run: omnilaunch setup android", needs="android")
        lp = runners.LaunchPlan("android (waydroid)", [wd, "app", "launch", info.package], notes=notes)
        start_waydroid_and_wait.__doc__ = "start Waydroid and wait for Android"
        lp.pre = [(start_waydroid_and_wait, True), ([wd, "app", "install", info.path], True)]
        return lp
    if not emulator_ready():
        raise runners.UnsupportedApp("Android apps need OmniLaunch's Android environment, which isn't set up yet.",
                                     "Run: omnilaunch setup android", needs="android")
    abi = guest_abi()
    if info.archs and runners.HOST_ARCH not in info.archs and not (
            abi == "x86_64" and "arm64" in info.archs and runners.HOST_ARCH == "x86_64"):
        notes.append(f"This app includes native code for {', '.join(info.archs)} only; it may not start.")
    if abi == "x86_64" and info.archs and "x86_64" not in info.archs and "x86" not in info.archs:
        notes.append("ARM-only app on an Intel/AMD PC: Android translates it, which works for most apps "
                     "but not all games.")
    notes.append("Opens in the Android window; the first start takes a minute while Android boots.")
    adb = adb_path()
    lp = runners.LaunchPlan(
        "android (emulator)",
        [adb, "-s", EMULATOR_SERIAL, "shell", "monkey", "-p", info.package, "-c", "android.intent.category.LAUNCHER", "1"],
        env=env(), notes=notes)
    start_emulator_and_wait.__doc__ = "start the Android emulator and wait for it to boot"
    lp.pre = [(start_emulator_and_wait, True), ([adb, "-s", EMULATOR_SERIAL, "install", "-r", info.path], True)]
    return lp

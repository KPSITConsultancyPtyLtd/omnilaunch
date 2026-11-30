"""Tests for the 'feels native' features: Android apps, Proton games, installers, double-click and dialogs."""

import os
import plistlib
import struct
import sys
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from omnilaunch import android, cli, desktop, provision, runners, shortcuts  # noqa: E402
from omnilaunch.detect import Platform, detect  # noqa: E402
from test_detect import TmpCase, _write, fake_pe  # noqa: E402
from test_setup_vm import quiet  # noqa: E402


# ---------------------------------------------------------------- helpers to build realistic files

def axml(strings, package_idx):
    enc = [struct.pack("<H", len(x)) + x.encode("utf-16-le") + b"\0\0" for x in strings]
    offs, o = [], 0
    for e in enc:
        offs.append(o)
        o += len(e)
    body = b"".join(enc)
    body += b"\0" * ((4 - len(body) % 4) % 4)
    hs, ss = 28, 28 + 4 * len(strings)
    pool = struct.pack("<HHIIIIII", 1, hs, ss + len(body), len(strings), 0, 0, ss, 0) + \
        struct.pack(f"<{len(strings)}I", *offs) + body
    attr = struct.pack("<IIIHBBI", 0xFFFFFFFF, strings.index("package"), package_idx, 8, 0, 3, package_idx)
    ext = struct.pack("<IIHHHHHH", 0xFFFFFFFF, strings.index("manifest"), 20, 20, 1, 0, 0, 0)
    elem_body = struct.pack("<II", 1, 0xFFFFFFFF) + ext + attr
    elem = struct.pack("<HHI", 0x0102, 16, 8 + len(elem_body)) + elem_body
    return struct.pack("<HHI", 3, 8, 8 + len(pool) + len(elem)) + pool + elem


def make_apk(path, package="com.example.hello", abis=("arm64-v8a",)):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("AndroidManifest.xml", axml(["versionCode", "package", "manifest", package], 3))
        z.writestr("classes.dex", b"dex\n035\0")
        for abi in abis:
            z.writestr(f"lib/{abi}/libnative.so", b"\x7fELF")
    return path


def make_lnk(target, args=""):
    """A minimal but valid Windows shortcut (MS-SHLLINK) with a local target path and arguments."""
    flags = 0x02 | 0x80 | (0x20 if args else 0)        # HasLinkInfo | IsUnicode | HasArguments
    header = struct.pack("<I", 0x4C) + bytes(16) + struct.pack("<I", flags) + bytes(0x4C - 24)
    volume = struct.pack("<IIII", 0x11, 3, 0, 0x10) + b"\0"
    base = target.encode("cp1252") + b"\0"
    info_header = 0x1C
    vol_off = info_header
    base_off = vol_off + len(volume)
    suffix_off = base_off + len(base)
    total = suffix_off + 1
    info = struct.pack("<IIIIIII", total, info_header, 1, vol_off, base_off, 0, suffix_off) + volume + base + b"\0"
    data = header + info
    if args:
        data += struct.pack("<H", len(args)) + args.encode("utf-16-le")
    return data


# ---------------------------------------------------------------- Android

class AndroidTests(TmpCase):
    def test_apk_detected_with_package_and_abis(self):
        info = detect(make_apk(os.path.join(self.d, "hello.apk"), abis=("arm64-v8a", "x86_64")))
        self.assertEqual((info.platform, info.kind, info.package), (Platform.ANDROID, "APK", "com.example.hello"))
        self.assertEqual(info.archs, ("arm64", "x86_64"))

    def test_plain_zip_is_not_android(self):
        p = os.path.join(self.d, "x.zip")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("readme.txt", "hi")
        self.assertEqual(detect(p).platform, Platform.ARCHIVE)

    def test_split_bundle_explained(self):
        p = os.path.join(self.d, "game.xapk")
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("manifest.json", "{}")
        with self.assertRaises(runners.UnsupportedApp) as cm:
            runners.plan(detect(p))
        self.assertIn("single .apk", cm.exception.hint)

    def test_needs_android_setup(self):
        self.with_tools()
        with self.assertRaises(runners.UnsupportedApp) as cm:
            runners.plan(detect(make_apk(os.path.join(self.d, "a.apk"))))
        self.assertEqual(cm.exception.needs, "android")

    def test_emulator_plan_installs_then_launches(self):
        self.host("windows", "x86_64")
        apk = make_apk(os.path.join(self.d, "a.apk"))
        with mock.patch.object(android, "emulator_ready", return_value=True):
            lp = runners.plan(detect(apk))
        self.assertEqual(lp.runner, "android (emulator)")
        self.assertEqual(lp.pre[0][0], android.start_emulator_and_wait)
        self.assertEqual(lp.pre[1][0][1:], ["-s", android.EMULATOR_SERIAL, "install", "-r", apk])
        self.assertEqual(lp.argv[1:7], ["-s", android.EMULATOR_SERIAL, "shell", "monkey", "-p", "com.example.hello"])
        self.assertIn("ANDROID_AVD_HOME", lp.env)
        self.assertTrue(any("ARM-only" in n for n in lp.notes))

    def test_waydroid_preferred_on_linux(self):
        self.with_tools("waydroid")
        with mock.patch.object(android, "waydroid_ready", return_value=True):
            lp = runners.plan(detect(make_apk(os.path.join(self.d, "a.apk"))))
            self.assertNotIn("android", provision.components())
        self.assertEqual(lp.argv[1:], ["app", "launch", "com.example.hello"])
        self.assertEqual(lp.pre[1][0][1:3], ["app", "install"])

    def test_pick_emulator_and_system_image_from_google_index(self):
        self.host("macos", "arm64")
        repo = b"""<sdk:sdk-repository xmlns:sdk="http://schemas.android.com/sdk/android/repo/repository2/03">
          <channel id="channel-0">stable</channel><channel id="channel-3">canary</channel>
          <remotePackage path="emulator"><channelRef ref="channel-3"/><archives><archive>
            <complete><url>emulator-canary.zip</url></complete><host-os>macosx</host-os><host-arch>aarch64</host-arch>
          </archive></archives></remotePackage>
          <remotePackage path="emulator"><channelRef ref="channel-0"/><archives>
            <archive><complete><url>emulator-darwin_x64-1.zip</url></complete><host-os>macosx</host-os><host-arch>x64</host-arch></archive>
            <archive><complete><url>emulator-darwin_aarch64-1.zip</url></complete><host-os>macosx</host-os><host-arch>aarch64</host-arch></archive>
          </archives></remotePackage></sdk:sdk-repository>"""
        self.assertEqual(android.pick_emulator_url(repo), android.REPO + "emulator-darwin_aarch64-1.zip")
        images = b"""<sys-img:sdk-sys-img xmlns:sys-img="http://schemas.android.com/sdk/android/repo/sys-img2/03">
          <remotePackage path="system-images;android-33;google_apis;arm64-v8a"><channelRef ref="channel-0"/>
            <archives><archive><complete><url>arm64-33.zip</url></complete></archive></archives></remotePackage>
          <remotePackage path="system-images;android-34;google_apis;arm64-v8a"><channelRef ref="channel-0"/>
            <archives><archive><complete><url>arm64-34.zip</url></complete></archive></archives></remotePackage>
          <remotePackage path="system-images;android-34;google_apis;x86_64"><channelRef ref="channel-0"/>
            <archives><archive><complete><url>x86-34.zip</url></complete></archive></archives></remotePackage>
        </sys-img:sdk-sys-img>"""
        api, url = android.pick_system_image(images, "arm64-v8a")
        self.assertEqual((api, url), (34, android.REPO + "sys-img/google_apis/arm64-34.zip"))

    def test_avd_written(self):
        android.write_avd(34, "x86_64")
        with open(os.path.join(android.avd_home(), "omnilaunch.avd", "config.ini")) as f:
            config = f.read()
        self.assertIn("image.sysdir.1=system-images/android-34/google_apis/x86_64/", config)
        self.assertTrue(os.path.exists(os.path.join(android.avd_home(), "omnilaunch.ini")))


# ---------------------------------------------------------------- Proton for games on Linux

class ProtonTests(TmpCase):
    def test_apps_and_installers_use_wine_even_with_proton_installed(self):
        self.with_tools("umu-run", "wine")
        for name in ("putty.exe", "7z2301-x64.exe"):
            lp = runners.plan(detect(_write(self.d, name, fake_pe())))
            self.assertEqual(lp.runner, "wine", name)

    def test_games_use_proton(self):
        self.with_tools("umu-run", "wine")
        game = os.path.join(self.d, "unity-game")
        os.makedirs(os.path.join(game, "Hollow_Data"))                 # a Unity game's assets folder
        self.assertEqual(runners.plan(detect(_write(game, "Hollow.exe", fake_pe()))).runner, "proton (umu)")
        steam = os.path.join(self.d, "steam-game")
        os.makedirs(steam)
        pe = fake_pe() + b"\0KERNEL32.dll\0steam_api64.dll\0"         # imports Steam's library
        self.assertEqual(runners.plan(detect(_write(steam, "Game.exe", pe))).runner, "proton (umu)")

    def test_direct3d_alone_is_not_a_game(self):
        self.with_tools("umu-run", "wine")
        pe = fake_pe() + b"\0d3d11.dll\0dxgi.dll\0"                   # like VS Code or Discord
        self.assertEqual(runners.plan(detect(_write(self.d, "Code.exe", pe))).runner, "wine")

    def test_umu_used_for_exe_on_linux(self):
        self.with_tools("umu-run", "wine")
        open(os.path.join(self.d, "steam_appid.txt"), "w").close()      # next to Steam game files
        lp = runners.plan(detect(_write(self.d, "Game Launcher.exe", fake_pe())), ["-windowed"])
        self.assertEqual(lp.runner, "proton (umu)")
        self.assertEqual(lp.argv, ["/usr/bin/umu-run", os.path.join(self.d, "Game Launcher.exe"), "-windowed"])
        self.assertEqual(lp.env["GAMEID"], "0")
        self.assertIn(os.path.join("prefixes", "proton"), lp.env["WINEPREFIX"])

    def test_umu_found_in_omnilaunch_folder(self):
        self.with_tools()
        exe = os.path.join(runners.data_dir(), "umu", "umu-launcher", "umu-run")
        os.makedirs(os.path.dirname(exe))
        _write(os.path.dirname(exe), "umu-run", b"#!/bin/sh\n")
        self.assertEqual(runners.find_umu(), exe)

    def test_setup_proton_uses_distro_package(self):
        self.with_tools("pacman")
        inst, _ = quiet(provision.install, "proton", dry_run=True)
        self.assertIn("sudo pacman -S --needed --noconfirm umu-launcher", inst.steps)


# ---------------------------------------------------------------- installers feel native

class ShortcutTests(TmpCase):
    def prefix(self):
        root = os.path.join(runners.data_dir(), "prefixes", "wine", "setup-1")
        app_dir = os.path.join(root, "drive_c", "Program Files", "Foo App")
        os.makedirs(app_dir)
        _write(app_dir, "foo.exe", fake_pe())
        os.makedirs(os.path.join(root, "drive_c", "ProgramData", "Microsoft", "Windows", "Start Menu", "Programs",
                                 "Foo"))
        return root

    def test_parse_lnk(self):
        link = shortcuts.parse_lnk(make_lnk("C:\\Program Files\\Foo App\\foo.exe", "--fast"))
        self.assertEqual(link["target"], "C:\\Program Files\\Foo App\\foo.exe")
        self.assertEqual(link["args"], "--fast")

    def test_prefix_path_is_case_insensitive(self):
        root = self.prefix()
        self.assertEqual(shortcuts.to_prefix_path(root, "c:\\PROGRAM FILES\\foo app\\FOO.EXE"),
                         os.path.join(root, "drive_c", "Program Files", "Foo App", "foo.exe"))
        self.assertIsNone(shortcuts.to_prefix_path(root, "D:\\x.exe"))

    def test_new_programs_get_app_menu_entries(self):
        root = self.prefix()
        before = shortcuts.find_shortcuts(root)
        menu = os.path.join(root, "drive_c", "ProgramData", "Microsoft", "Windows", "Start Menu", "Programs", "Foo")
        _write(menu, "Foo App.lnk", make_lnk("C:\\Program Files\\Foo App\\foo.exe"))
        _write(menu, "Uninstall Foo.lnk", make_lnk("C:\\Program Files\\Foo App\\foo.exe"))
        added = shortcuts.add_new_programs(root, "wine/setup-1", before)
        self.assertEqual(added, ["Foo App"])
        entry = os.path.join(os.environ["XDG_DATA_HOME"], "applications", "omnilaunch-foo-app.desktop")
        with open(entry) as f:
            text = f.read()
        self.assertIn("Name=Foo App", text)
        self.assertIn("run --gui --env wine/setup-1", text)
        desk = os.path.join(self.d, "Desktop", "omnilaunch-foo-app.desktop")
        self.assertTrue(os.path.exists(desk))
        if os.name != "nt":
            self.assertTrue(os.access(desk, os.X_OK))

    def test_apps_scan_repairs_existing_install_and_explains_skips(self):
        root = self.prefix()
        menu = os.path.join(root, "drive_c", "ProgramData", "Microsoft", "Windows", "Start Menu", "Programs", "Foo")
        _write(menu, "Foo App.lnk", make_lnk("C:\\Program Files\\Foo App\\foo.exe"))
        _write(menu, "Gone.lnk", make_lnk("C:\\Program Files\\Gone\\gone.exe"))
        envs_meta = os.path.join(root, "omnilaunch.json")
        with open(envs_meta, "w") as f:
            f.write('{"app": "/x/setup.exe", "last_used": 1}')
        code, out = quiet(cli.main, ["apps", "scan", "--no-desktop"])
        self.assertEqual(code, 0)
        self.assertIn("+ Foo App", out)
        self.assertIn("skipped Gone", out)
        self.assertFalse(os.listdir(os.path.join(self.d, "Desktop")))
        code, out = quiet(cli.main, ["apps", "list"])
        self.assertIn("omnilaunch-foo-app.desktop", out)

    def test_desktop_shortcuts_can_be_turned_off(self):
        root = self.prefix()
        exe = os.path.join(root, "drive_c", "Program Files", "Foo App", "foo.exe")
        with mock.patch.dict(os.environ, {"OMNILAUNCH_DESKTOP_SHORTCUTS": "0"}):
            shortcuts.create_launcher("Foo", "wine/setup-1", exe)
        self.assertFalse(os.listdir(os.path.join(self.d, "Desktop")))

    @unittest.skipIf(os.name == "nt", "symlinks need special rights on Windows")
    def test_mac_launcher_goes_to_main_applications_and_desktop(self):
        self.host("macos", "arm64")
        apps = os.path.join(self.d, "Applications", "OmniLaunch Apps")

        scripts = []

        def fake_run(argv, **kw):
            if argv[0].endswith("osacompile"):
                out = argv[argv.index("-o") + 1]
                os.makedirs(os.path.join(out, "Contents"))
                with open(os.path.join(out, "Contents", "Info.plist"), "wb") as f:
                    plistlib.dump({"CFBundleName": "applet"}, f)
                scripts.append(argv[argv.index("-e") + 1])
            return mock.Mock(returncode=0)

        with mock.patch.object(shortcuts, "launcher_dir", return_value=apps), \
                mock.patch.object(shortcuts.subprocess, "run", side_effect=fake_run):
            app = shortcuts.create_launcher("7-Zip File Manager", "wine/7z-1", "/x/7zFM.exe")
        self.assertEqual(app, os.path.join(apps, "7-Zip File Manager.app"))
        self.assertIn("on open theFiles", scripts[0])                 # works with Finder's Open With
        with open(os.path.join(app, "Contents", "Info.plist"), "rb") as f:
            plist = plistlib.load(f)
        self.assertIn("public.data", plist["CFBundleDocumentTypes"][0]["LSItemContentTypes"])
        self.assertEqual(plist["CFBundleIdentifier"], "com.kpsit.omnilaunch.app.7-zip-file-manager")
        link = os.path.join(self.d, "Desktop", "7-Zip File Manager.app")
        self.assertEqual(os.readlink(link), app)

    def test_run_with_env_reuses_environment(self):
        root = self.prefix()
        self.with_tools("wine")
        exe = os.path.join(root, "drive_c", "Program Files", "Foo App", "foo.exe")
        lp = runners.plan(detect(exe), env_name="wine/setup-1")
        self.assertEqual(lp.env["WINEPREFIX"], root)
        with self.assertRaises(runners.UnsupportedApp):
            runners.plan(detect(exe), env_name="wine/nope")

    @unittest.skipIf(os.name == "nt", "POSIX paths")
    def test_files_passed_to_windows_programs_become_windows_paths(self):
        root = self.prefix()
        self.with_tools("wine")
        archive = _write(self.d, "photos.zip", b"PK\x03\x04")
        exe = os.path.join(root, "drive_c", "Program Files", "Foo App", "foo.exe")
        lp = runners.plan(detect(exe), [archive, "/S"])
        self.assertEqual(lp.argv[-2:], ["Z:" + archive.replace("/", "\\"), "/S"])

    def test_program_inside_an_environment_reuses_it(self):
        """Opening an installed program directly must not create a second Windows environment."""
        root = self.prefix()
        self.with_tools("wine")
        exe = os.path.join(root, "drive_c", "Program Files", "Foo App", "foo.exe")
        lp = runners.plan(detect(exe))
        self.assertEqual(lp.env["WINEPREFIX"], root)
        self.assertEqual(runners.enclosing_env(exe), "wine/setup-1")
        self.assertIsNone(runners.enclosing_env(_write(self.d, "other.exe", fake_pe())))

    def test_installer_run_adds_programs_afterwards(self):
        root = self.prefix()
        self.with_tools("wine")
        installer = _write(self.d, "setup.exe", fake_pe())
        menu = os.path.join(root, "drive_c", "ProgramData", "Microsoft", "Windows", "Start Menu", "Programs", "Foo")

        def fake_install(argv, **kw):   # the "installer" creates a Start Menu shortcut
            _write(menu, "Foo App.lnk", make_lnk("C:\\Program Files\\Foo App\\foo.exe"))
            return 0

        with mock.patch.object(cli.subprocess, "call", side_effect=fake_install):
            code, out = quiet(cli.main, ["run", "--env", "wine/setup-1", installer])
        self.assertEqual(code, 0)
        self.assertIn("Installed Foo App", out)

    def test_dmg_on_windows_explained(self):
        self.host("windows", "x86_64")
        with self.assertRaises(runners.UnsupportedApp) as cm:
            runners.plan(detect(_write(self.d, "App.dmg", b"koly")))
        self.assertIn("can't be installed on Windows", str(cm.exception))

    def test_dmg_on_mac_installs_then_opens(self):
        self.host("macos", "arm64")
        lp = runners.plan(detect(_write(self.d, "App.dmg", b"koly")))
        self.assertEqual(lp.runner, "install (disk image)")
        step, required = lp.pre[0]
        self.assertTrue(callable(step) and required)
        self.assertIn("mount the disk image", step.__doc__)

    def test_pkg_on_mac_opens_installer(self):
        self.host("macos", "arm64")
        lp = runners.plan(detect(_write(self.d, "App.pkg", b"xar!")))
        self.assertEqual(lp.argv[:2], ["/usr/bin/open", "-W"])


# ---------------------------------------------------------------- dialogs instead of a terminal

class GuiModeTests(TmpCase):
    def test_gui_offer_asks_in_dialog_and_installs(self):
        self.with_tools("apt-get")
        with mock.patch.object(desktop, "ask", return_value=True) as ask, \
                mock.patch.object(desktop, "notify"), \
                mock.patch.object(provision, "install") as install, \
                mock.patch.object(runners, "find_wine", return_value="/usr/bin/wine"):
            self.assertTrue(provision.offer("wine", assume_yes=False, gui=True))
        self.assertIn("about 400 MB", ask.call_args[0][1])
        self.assertTrue(install.call_args[1]["gui"])

    def test_gui_offer_declined(self):
        with mock.patch.object(desktop, "ask", return_value=False), \
                mock.patch.object(provision, "install") as install:
            self.assertFalse(provision.offer("wine", assume_yes=False, gui=True))
        install.assert_not_called()

    def test_gui_installer_uses_password_prompt_not_sudo(self):
        self.host("macos", "arm64")
        inst = provision.Installer(gui=True, log=lambda m: None)
        with mock.patch.object(provision.subprocess, "run") as run:
            inst.run(["sudo", "softwareupdate", "--install-rosetta"])
        argv = run.call_args[0][0]
        self.assertEqual(argv[0], "/usr/bin/osascript")
        self.assertIn("with administrator privileges", " ".join(argv))

    def test_gui_errors_shown_as_alert(self):
        with mock.patch.object(desktop, "alert") as alert:
            code, _ = quiet(cli.main, ["run", "--gui", os.path.join(self.d, "missing.exe")])
        self.assertEqual(code, 2)
        alert.assert_called_once()


if __name__ == "__main__":
    unittest.main()


class WineServerTests(TmpCase):
    def test_wine_is_told_where_its_server_is(self):
        """Translated (FEX) or linked Wine can't find wineserver by itself."""
        for server_name in ("wineserver", "wineserver64"):
            with self.subTest(server=server_name):
                bindir = os.path.join(self.d, server_name)
                os.makedirs(bindir)
                wine = _write(bindir, "wine", b"#!/bin/sh\n")
                server = _write(bindir, server_name, b"#!/bin/sh\n")
                tools = {"wine": wine, "wineserver": server}
                with mock.patch.object(runners, "which", side_effect=lambda *names: next(
                        (tools[name] for name in names if name in tools), None)):
                    lp = runners.plan(detect(_write(self.d, "putty.exe", fake_pe())))
                self.assertEqual(lp.runner, "wine")
                self.assertEqual(lp.argv[0], wine)
                self.assertEqual(lp.env["WINESERVER"], os.path.realpath(server))


class ArmWineTests(TmpCase):
    def _intel_wine(self):
        wine = os.path.join(self.d, "bin", "wine")
        os.makedirs(os.path.dirname(wine), exist_ok=True)
        with open(wine, "wb") as f:
            f.write(b"\x7fELF" + b"\0" * 14 + (62).to_bytes(2, "little") + b"\0" * 40)   # x86-64 program
        os.chmod(wine, 0o755)
        return wine

    def test_intel_wine_on_arm_runs_through_box64(self):
        self.host("linux", "arm64")
        wine = self._intel_wine()
        tools = {"wine": wine, "box64": "/usr/bin/box64"}
        with mock.patch.object(runners, "which", side_effect=lambda *n: next((tools[x] for x in n if x in tools), None)):
            lp = runners.plan(detect(_write(self.d, "putty.exe", fake_pe())))
        self.assertEqual(lp.argv[:2], ["/usr/bin/box64", wine])
        self.assertEqual(lp.runner, "wine via Box64")

    def test_fex_can_be_chosen_instead(self):
        self.host("linux", "arm64")
        wine = self._intel_wine()
        tools = {"wine": wine, "box64": "/usr/bin/box64"}
        with mock.patch.object(runners, "which", side_effect=lambda *n: next((tools[x] for x in n if x in tools), None)), \
                mock.patch.dict(os.environ, {"OMNILAUNCH_X86_TRANSLATOR": "fex"}):
            lp = runners.plan(detect(_write(self.d, "putty.exe", fake_pe())))
        self.assertEqual(lp.argv[0], wine)

    def test_pc_wine_is_never_wrapped(self):
        self.host("linux", "x86_64")
        self.with_tools("wine", "box64")
        lp = runners.plan(detect(_write(self.d, "putty.exe", fake_pe())))
        self.assertNotIn("box64", lp.argv[0])


class WineServerCommandTests(TmpCase):
    def test_server_runs_through_box64_when_wine_does(self):
        wine_dir = os.path.join(self.d, "wine", "bin")
        os.makedirs(wine_dir)
        for tool in ("wine", "wineserver"):
            _write(wine_dir, tool, b"\x7fELF")
        wine = os.path.join(wine_dir, "wine")
        self.assertEqual(runners.wineserver_command(["/usr/bin/box64", wine, "app.exe"]),
                         ["/usr/bin/box64", os.path.join(wine_dir, "wineserver")])
        self.assertEqual(runners.wineserver_command([wine, "app.exe"]), [os.path.join(wine_dir, "wineserver")])
        self.assertEqual(runners.wineserver_command(wine), [os.path.join(wine_dir, "wineserver")])

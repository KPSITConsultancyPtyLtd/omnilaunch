"""Behavioral regressions for launch boundaries, generated shortcuts and state recovery."""

import contextlib
import io
import json
import os
import plistlib
import shlex
import struct
import subprocess
import unittest
from unittest import mock

from omnilaunch import actions, cli, desktop, detect, envs, icons, runners, shortcuts
from test_detect import TmpCase, _write, fake_pe
from test_native_feel import make_lnk


class EnvironmentBoundaryTests(TmpCase):
    def test_malformed_environment_names_are_refused(self):
        for name in ("../elsewhere", "/wine/app", "wine/../app", "wine/..", "wine//app",
                     "wine/app/child", "wine/app\nExec=bad", "wine/C:escape", "wine/app.", "bad/app", "wine/NUL"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                runners.environment_path(name)

    @unittest.skipIf(os.name == "nt", "Windows symlinks require developer mode")
    def test_environment_link_cannot_redirect_launch_or_delete(self):
        outside = os.path.join(self.d, "other-app")
        os.makedirs(outside)
        sentinel = _write(outside, "keep", b"keep")
        prefix = os.path.join(runners.data_dir(), "prefixes", "wine")
        os.makedirs(prefix)
        os.symlink(outside, os.path.join(prefix, "redirected"))
        self.with_tools("wine")
        app = detect.detect(_write(self.d, "app.exe", fake_pe()))
        with self.assertRaises(runners.UnsupportedApp):
            runners.plan(app, env_name="wine/redirected")
        with self.assertRaises(ValueError):
            envs.remove_env("wine/redirected")
        self.assertEqual(envs.list_envs(), [])
        self.assertTrue(os.path.exists(sentinel))

    def test_runner_cannot_reuse_a_different_layers_state(self):
        os.makedirs(runners.environment_path("wine/app"))
        app = detect.detect(_write(self.d, "app.exe", fake_pe()))
        with self.assertRaises(runners.UnsupportedApp):
            runners.plan(app, runner="proton", env_name="wine/app")

    def test_malformed_metadata_cannot_break_environment_listing(self):
        prefix = runners.environment_path("wine/app")
        os.makedirs(prefix)
        for metadata in ([], {"last_used": "yesterday"}, {"last_used": float("nan"), "app": []}):
            _write(prefix, envs.META, json.dumps(metadata).encode())
            item = envs.list_envs()[0]
            self.assertEqual(item.last_used, 0)
            self.assertIsInstance(item.app, str)

    @unittest.skipIf(os.name == "nt", "Windows symlinks require developer mode")
    def test_metadata_write_replaces_link_without_overwriting_target(self):
        prefix = runners.environment_path("wine/app")
        os.makedirs(prefix)
        other = _write(self.d, "private", b"keep")
        os.symlink(other, os.path.join(prefix, envs.META))
        envs.record_launch(prefix, "/example.exe")
        with open(other, "rb") as stream:
            self.assertEqual(stream.read(), b"keep")
        self.assertFalse(os.path.islink(os.path.join(prefix, envs.META)))

    def test_action_lookup_does_not_walk_every_apps_data(self):
        os.makedirs(runners.environment_path("wine/app"))
        with mock.patch.object(envs, "_du", side_effect=AssertionError("unnecessary directory walk")):
            self.assertIsNone(actions.find_program(actions.get("extract")))


class LaunchBoundaryTests(TmpCase):
    @unittest.skipUnless(hasattr(os, "getuid"), "POSIX user mapping")
    def test_rootless_podman_uses_callers_identity_without_extra_privileges(self):
        options = runners._container_privileges("/usr/bin/podman")
        self.assertIn("--cap-drop=ALL", options)
        self.assertIn("--security-opt=no-new-privileges", options)
        self.assertIn(f"--userns=keep-id:uid={os.getuid()},gid={os.getgid()}", options)

    def test_dry_run_does_not_create_a_data_directory(self):
        self.with_tools("wine")
        exe = _write(self.d, "app.exe", fake_pe())
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["run", exe, "--dry-run"]), 0)
        self.assertFalse(os.path.exists(runners.data_dir()))

    def test_box64_plan_does_not_create_an_environment(self):
        self.host("linux", "arm64")
        self.with_tools("podman")
        exe = _write(self.d, "app.exe", fake_pe())
        with mock.patch.object(runners, "box64_image_ready", return_value=True):
            plan = runners.plan(detect.detect(exe), runner="box64")
        self.assertFalse(os.path.exists(plan.prefix))

    def test_privacy_setup_failure_stops_launch(self):
        exe = _write(self.d, "app.exe", fake_pe())
        with mock.patch.object(runners, "ensure_private_data_dir", side_effect=OSError("denied")), \
                mock.patch.object(cli, "_run") as launch, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["run", exe]), 4)
        launch.assert_not_called()

    def test_malformed_shebang_has_a_clear_error(self):
        path = _write(self.d, "script", b'#!/bin/sh "bad\n', mode=0o644)
        with mock.patch.object(runners.os, "access", return_value=False), self.assertRaises(runners.UnsupportedApp):
            runners.plan(detect.detect(path))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX named pipes")
    def test_detect_rejects_a_named_pipe_without_blocking(self):
        path = os.path.join(self.d, "pipe")
        os.mkfifo(path)
        with self.assertRaises(ValueError):
            detect.detect(path)

    def test_bundle_executable_cannot_point_outside_bundle(self):
        bundle = os.path.join(self.d, "bad.app")
        os.makedirs(os.path.join(bundle, "Contents", "MacOS"))
        _write(self.d, "outside", fake_pe())
        with open(os.path.join(bundle, "Contents", "Info.plist"), "wb") as stream:
            plistlib.dump({"CFBundleExecutable": "../../../outside"}, stream)
        self.assertIsNone(detect._macos_bundle_executable(bundle))

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX named pipes")
    def test_bundle_metadata_pipe_is_not_opened_as_a_plist(self):
        bundle = os.path.join(self.d, "bad.app")
        os.makedirs(os.path.join(bundle, "Contents"))
        os.mkfifo(os.path.join(bundle, "Contents", "Info.plist"))
        self.assertIsNone(detect._macos_bundle_executable(bundle))


class ShortcutBoundaryTests(TmpCase):
    def test_windows_arguments_round_trip(self):
        for args in (["--flag", r"C:\Program Files\App", ""], ["C:\\path\\", 'a"b', "tabs\there"],
                     ["--env", "wine/other", "--runner", "native", "--yes"], ["percent%f", "$(id)", "&"]):
            with self.subTest(args=args):
                self.assertEqual(shortcuts.split_windows_arguments(subprocess.list2cmdline(args)), args)

    def test_shortcut_cannot_override_launcher_options(self):
        exe = _write(self.d, "app.exe", fake_pe())
        path = shortcuts.create_launcher("App", "wine/app", exe, "--runner native --env wine/other --yes")
        with open(path, encoding="utf-8") as stream:
            command = next(line[5:] for line in stream if line.startswith("Exec="))
        self.assertIn(" -- --runner native --env wine/other --yes", command)
        argv = shlex.split(command)
        argv = argv[argv.index("run"):]
        with mock.patch.object(cli, "_run", return_value=0) as run:
            cli.main(argv)
        ns = run.call_args.args[0]
        self.assertEqual(ns.env, "wine/app")
        self.assertIsNone(ns.runner)
        self.assertFalse(ns.yes)
        self.assertEqual(ns.args[:5], ["--runner", "native", "--env", "wine/other", "--yes"])

    def test_same_named_apps_in_different_environments_are_preserved(self):
        exe = _write(self.d, "app.exe", fake_pe())
        one = shortcuts.create_launcher("App", "wine/one", exe)
        two = shortcuts.create_launcher("App", "wine/two", exe)
        self.assertNotEqual(one, two)
        self.assertEqual(shortcuts.launcher_env(one), "wine/one")
        self.assertEqual(shortcuts.launcher_env(two), "wine/two")
        self.assertEqual(shortcuts.create_launcher("App", "wine/two", exe), two)

    def test_same_name_different_programs_in_one_environment_are_preserved(self):
        one = shortcuts.create_launcher("Settings", "wine/app", "/first/settings.exe")
        two = shortcuts.create_launcher("Settings", "wine/app", "/second/settings.exe")
        self.assertNotEqual(one, two)
        self.assertEqual(shortcuts.launcher_target(one), "/first/settings.exe")
        self.assertEqual(shortcuts.launcher_target(two), "/second/settings.exe")

    def test_truncated_shortcut_data_is_rejected(self):
        data = make_lnk(r"C:\App\app.exe", "--example")
        with self.assertRaises((ValueError, struct.error)):
            shortcuts.parse_lnk(data[:-3])

    @unittest.skipIf(os.name == "nt", "Windows symlinks require developer mode")
    def test_shortcut_target_and_scan_cannot_escape_prefix(self):
        prefix = runners.environment_path("wine/app")
        drive = os.path.join(prefix, "drive_c")
        os.makedirs(drive)
        outside = os.path.join(self.d, "outside")
        os.makedirs(outside)
        _write(outside, "app.exe", fake_pe())
        os.symlink(outside, os.path.join(drive, "linked"))
        self.assertIsNone(shortcuts.to_prefix_path(prefix, r"C:\linked\app.exe"))
        menu = os.path.join(drive, "ProgramData", "Microsoft", "Windows", "Start Menu", "Programs")
        os.makedirs(menu)
        os.symlink(menu, os.path.join(menu, "loop"))
        _write(menu, "real.lnk", make_lnk(r"C:\App\app.exe"))
        self.assertEqual(len(shortcuts.find_shortcuts(prefix)), 1)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX named pipes")
    def test_shortcut_scan_does_not_read_a_pipe(self):
        prefix = runners.environment_path("wine/app")
        menu = os.path.join(prefix, "drive_c", "users", "user", "Desktop")
        os.makedirs(menu)
        os.mkfifo(os.path.join(menu, "bad.lnk"))
        self.assertEqual(shortcuts.find_shortcuts(prefix), {})

    def test_existing_mac_launcher_survives_failed_compilation(self):
        self.host("macos", "arm64")
        folder = os.path.join(self.d, "apps")
        app = os.path.join(folder, "Existing.app")
        os.makedirs(os.path.join(app, "Contents"))
        with open(os.path.join(app, "Contents", "Info.plist"), "wb") as stream:
            plistlib.dump({"OmniLaunchEnv": "wine/app"}, stream)
        with mock.patch.object(shortcuts, "launcher_dir", return_value=folder), \
                mock.patch.object(shortcuts.subprocess, "run", side_effect=subprocess.CalledProcessError(1, "compile")):
            with self.assertRaises(subprocess.CalledProcessError):
                shortcuts.create_launcher("Existing", "wine/app", "/example.exe")
        self.assertTrue(os.path.isdir(app))
        self.assertEqual(shortcuts.launcher_env(app), "wine/app")

    def test_desktop_quote_has_both_escaping_layers(self):
        self.assertEqual(desktop._exec_quote('a"b'), '"a\\\\"b"')
        self.assertEqual(desktop._exec_quote("C:\\Program Files"), '"C:\\\\\\\\Program Files"')
        self.assertNotIn("\n", desktop._exec_quote("line\nExec=malicious"))

    def test_oversized_icon_resource_is_rejected_before_copy(self):
        data = struct.pack("<II", 0, icons.MAX_ICON_BYTES + 1)
        with mock.patch.object(icons, "_entries", return_value=[(1, 0, False)]), \
                mock.patch.object(icons, "_rva_to_offset", return_value=0), self.assertRaises(ValueError):
            icons._leaf(data, 0, 0, [])


if __name__ == "__main__":
    unittest.main()

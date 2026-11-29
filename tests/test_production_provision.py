"""Adversarial provisioning and device-selection regressions, without network services."""

import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.request
import zipfile
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from omnilaunch import android, archives, provision, runners, storage, trust, vms


class TemporaryCase(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.d = self.folder.name
        home = mock.patch.dict(os.environ, {"OMNILAUNCH_HOME": os.path.join(self.d, "state")})
        home.start()
        self.addCleanup(home.stop)

    def write(self, name, data=b"data"):
        path = os.path.join(self.d, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as stream:
            stream.write(data)
        return path


class DownloadTests(TemporaryCase):
    def test_only_https_without_credentials_or_header_controls(self):
        for url in ("file:///etc/passwd", "http://example.com/x", "https://u:p@example.com/x",
                    "https://example.com/x\r\nAuthorization: other", "https://example.com:bad/x"):
            with self.subTest(url=url), self.assertRaises(provision.SetupError):
                provision._fetch(url)

    def test_redirect_drops_authorization_on_a_different_origin(self):
        req = urllib.request.Request("https://api.github.com/x", headers={"Authorization": "Bearer secret"})
        redirected = provision._HTTPSRedirect().redirect_request(
            req, None, 302, "Found", {}, "https://example.com/x")
        self.assertFalse(redirected.has_header("Authorization"))
        with self.assertRaises(provision.SetupError):
            provision._HTTPSRedirect().redirect_request(req, None, 302, "Found", {}, "http://api.github.com/x")

    def test_partial_transfer_never_replaces_a_working_download(self):
        path = self.write("runtime.tar", b"previous")

        def partial(url, destination):
            with open(destination, "wb") as stream:
                stream.write(b"partial")
            raise OSError("connection reset")

        with mock.patch.object(provision, "_fetch_once", side_effect=partial), self.assertRaises(provision.SetupError):
            provision._fetch("https://example.com/runtime.tar", path, attempts=1)
        with open(path, "rb") as stream:
            self.assertEqual(stream.read(), b"previous")
        self.assertEqual(os.listdir(self.d), ["runtime.tar"])

    def test_release_filename_cannot_escape_download_folder(self):
        for name in ("../evil.tar", "C:\\evil.tar", "/tmp/evil.tar", "..\\evil.tar"):
            release = [{"assets": [{"name": name, "browser_download_url": "https://example.com/a",
                                    "digest": "sha256:" + "a" * 64}]}]
            with self.subTest(name=name), mock.patch.object(provision, "_fetch") as download:
                with self.assertRaises(provision.SetupError):
                    provision.download_release_asset(release, [r"tar$"], self.d)
                download.assert_not_called()

    def test_missing_checksum_is_rejected_by_default(self):
        release = [{"assets": [{"name": "app.tar", "browser_download_url": "https://example.com/app.tar"}]}]
        with mock.patch.object(provision, "_fetch") as download, self.assertRaises(provision.SetupError):
            provision.download_release_asset(release, [r"tar$"], self.d)
        download.assert_not_called()

    def test_wrong_checksum_preserves_previous_asset(self):
        path = self.write("app.tar", b"working")
        release = [{"assets": [{"name": "app.tar", "browser_download_url": "https://example.com/a",
                                "digest": "sha256:" + "a" * 64}]}]

        def download(url, destination):
            with open(destination, "wb") as stream:
                stream.write(b"tampered")

        with mock.patch.object(provision, "_fetch", side_effect=download), self.assertRaises(provision.SetupError):
            provision.download_release_asset(release, [r"tar$"], self.d)
        with open(path, "rb") as stream:
            self.assertEqual(stream.read(), b"working")

    def test_prereleases_are_not_automatically_installed(self):
        releases = [{"prerelease": True, "assets": [{"name": "app-beta.tar", "browser_download_url": "beta"}]},
                    {"assets": [{"name": "app.tar", "browser_download_url": "stable"}]}]
        self.assertEqual(provision.pick_release_asset(releases, [r"tar$"]), ("app.tar", "stable"))

    def test_urllib_stream_rejects_oversized_metadata(self):
        response = mock.MagicMock()
        response.__enter__.return_value = response
        response.geturl.return_value = "https://example.com/a"
        response.read.return_value = b"0123456789"
        with mock.patch.object(provision.shutil, "which", return_value=None), \
                mock.patch.object(provision, "MAX_METADATA_BYTES", 5), \
                mock.patch.object(provision.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = response
            with self.assertRaises(provision.SetupError):
                provision._fetch_once("https://example.com/a")


class ArchiveTests(TemporaryCase):
    def tar(self, entries):
        path = os.path.join(self.d, "runtime.tar")
        with tarfile.open(path, "w") as archive:
            for name, kind, contents in entries:
                item = tarfile.TarInfo(name)
                item.type = kind
                item.mode = 0o6755
                if kind == tarfile.REGTYPE:
                    item.size = len(contents)
                    archive.addfile(item, io.BytesIO(contents))
                else:
                    item.linkname = contents
                    archive.addfile(item)
        return path

    def test_rejects_tar_traversal_and_devices(self):
        for name, kind in (("../outside", tarfile.REGTYPE), ("/outside", tarfile.REGTYPE),
                           ("pipe", tarfile.FIFOTYPE), ("device", tarfile.CHRTYPE)):
            archive = self.tar([(name, kind, b"x" if kind == tarfile.REGTYPE else "")])
            with self.subTest(name=name), self.assertRaises(archives.UnsafeArchive):
                archives.extract(archive, os.path.join(self.d, "unpack"))

    def test_symlink_cannot_redirect_a_later_write(self):
        archive = self.tar([("link", tarfile.SYMTYPE, "other"), ("link/payload", tarfile.REGTYPE, b"x")])
        with self.assertRaises(archives.UnsafeArchive):
            archives.extract(archive, os.path.join(self.d, "unpack"))

    def test_external_links_and_hardlinks_are_rejected(self):
        for kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
            archive = self.tar([("lib", kind, "../outside")])
            with self.subTest(kind=kind), self.assertRaises(archives.UnsafeArchive):
                archives.extract(archive, os.path.join(self.d, "unpack"))

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows developer mode")
    def test_internal_links_and_executables_work_without_setuid(self):
        archive = self.tar([("bin/tool", tarfile.REGTYPE, b"hello"),
                            ("tool", tarfile.SYMTYPE, "bin/tool"),
                            ("another", tarfile.LNKTYPE, "bin/tool")])
        dest = os.path.join(self.d, "unpack")
        archives.extract(archive, dest)
        for name in ("tool", "another"):
            with open(os.path.join(dest, name), "rb") as stream:
                self.assertEqual(stream.read(), b"hello")
        self.assertEqual(os.stat(os.path.join(dest, "tool")).st_mode & 0o7777, 0o755)

    def test_zip_traversal_is_rejected_before_any_file_is_written(self):
        archive = os.path.join(self.d, "runtime.zip")
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("safe", b"hello")
            output.writestr("../outside", b"no")
        dest = os.path.join(self.d, "unpack")
        with self.assertRaises(archives.UnsafeArchive):
            archives.extract(archive, dest)
        self.assertEqual(os.listdir(dest), [])

    def test_archive_size_limits_are_enforced_before_extracting(self):
        archive = self.tar([("large", tarfile.REGTYPE, b"0123456789")])
        with mock.patch.object(archives, "MAX_EXPANDED_BYTES", 5), self.assertRaises(archives.UnsafeArchive):
            archives.extract(archive, os.path.join(self.d, "unpack"))

    def test_existing_directories_are_not_unpacked_over(self):
        archive = self.tar([("tool", tarfile.REGTYPE, b"x")])
        dest = os.path.join(self.d, "existing")
        self.write("existing/precious", b"saved")
        with self.assertRaises(archives.UnsafeArchive):
            archives.extract(archive, dest)
        self.assertEqual(os.listdir(dest), ["precious"])

    def test_tar_containing_a_zipapp_extracts_the_outer_runtime(self):
        # Official umu 1.4.4 packages umu/umu-run (a zipapp) and an internal alias.
        # zipfile recognizes the embedded ZIP footer even inside the tar wrapper.
        payload = io.BytesIO()
        payload.write(b"#!/usr/bin/env python3\n")
        with zipfile.ZipFile(payload, "w") as zipped:
            zipped.writestr("__main__.py", "print('umu fixture')\n")
        content = payload.getvalue()
        entries = [("umu/umu-run", tarfile.REGTYPE, content)]
        if os.name != "nt":  # Creating symlinks requires Windows developer mode.
            entries.append(("umu/umu_run.py", tarfile.SYMTYPE, "umu-run"))
        archive = self.tar(entries)
        self.assertTrue(tarfile.is_tarfile(archive))
        self.assertTrue(zipfile.is_zipfile(archive))
        dest = os.path.join(self.d, "unpack")
        archives.extract(archive, dest)
        with open(os.path.join(dest, "umu", "umu-run"), "rb") as stream:
            self.assertEqual(stream.read(), content)
        self.assertFalse(os.path.exists(os.path.join(dest, "__main__.py")))
        if os.name != "nt":
            self.assertTrue(os.access(os.path.join(dest, "umu", "umu-run"), os.X_OK))
            self.assertEqual(os.readlink(os.path.join(dest, "umu", "umu_run.py")), "umu-run")

    def test_publish_failure_rolls_back_previous_runtime(self):
        self.write("runtime/old", b"working")
        self.write("staged/new", b"replacement")
        original_replace = os.replace

        def fail_publish(src, dst):
            if src == os.path.join(self.d, "staged"):
                raise OSError("simulated rename failure")
            return original_replace(src, dst)

        with mock.patch.object(archives.os, "replace", side_effect=fail_publish), self.assertRaises(OSError):
            archives.replace_tree(os.path.join(self.d, "staged"), os.path.join(self.d, "runtime"))
        self.assertTrue(os.path.isfile(os.path.join(self.d, "runtime", "old")))

    def test_publishing_does_not_remove_an_unrelated_previous_folder(self):
        self.write("runtime/old", b"working")
        self.write("runtime.previous/keep", b"user backup")
        self.write("staged/new", b"replacement")
        archives.replace_tree(os.path.join(self.d, "staged"), os.path.join(self.d, "runtime"))
        self.assertTrue(os.path.isfile(os.path.join(self.d, "runtime.previous", "keep")))
        self.assertTrue(os.path.isfile(os.path.join(self.d, "runtime", "new")))

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows developer mode")
    def test_subtree_promotion_rejects_links_into_staging_siblings(self):
        self.write("staged/other", b"outside bundle")
        os.makedirs(os.path.join(self.d, "staged", "App.app"))
        os.symlink("../other", os.path.join(self.d, "staged", "App.app", "tool"))
        with self.assertRaises(archives.UnsafeArchive):
            archives.validate_tree(os.path.join(self.d, "staged", "App.app"))


class TrustTests(TemporaryCase):
    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX named pipes")
    def test_trust_check_refuses_a_named_pipe_without_waiting_for_a_writer(self):
        path = os.path.join(self.d, "replaced.exe")
        os.mkfifo(path)
        # Isolate a potential blocking regression so the suite fails within a deadline.
        result = subprocess.run(
            [sys.executable, "-c", "from omnilaunch import trust\nimport sys\n"
             "try:\n    trust.trust(sys.argv[1])\n"
             "except OSError:\n    sys.exit(0)\n"
             "raise AssertionError('non-regular app was approved')\n", path],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bundle_content_changes_invalidate_approval(self):
        self.write("Example.app/Contents/MacOS/tool", b"good")
        bundle = os.path.join(self.d, "Example.app")
        trust.trust(bundle)
        self.assertTrue(trust.is_trusted(bundle))
        self.write("Example.app/Contents/MacOS/tool", b"evil")
        self.assertFalse(trust.is_trusted(bundle))

    def test_same_size_and_restored_mtime_cannot_reuse_trust(self):
        path = self.write("app.exe", b"good")
        trust.trust(path)
        before = os.stat(path)
        self.write("app.exe", b"evil")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(trust.is_trusted(path))

    def test_change_during_confirmation_is_not_approved(self):
        path = self.write("app.exe", b"good")

        def replace_while_asking(*a, **kw):
            self.write("app.exe", b"evil")
            return True

        with mock.patch.object(trust, "downloaded_from", return_value="the internet"), \
                mock.patch("omnilaunch.desktop._no_dialogs", return_value=False), \
                mock.patch("omnilaunch.desktop.ask", side_effect=replace_while_asking):
            self.assertFalse(trust.confirm_open(path, gui=True))
        self.assertFalse(trust.is_trusted(path))

    def test_no_dialog_is_not_implicit_approval(self):
        path = self.write("app.exe")
        with mock.patch.object(trust, "downloaded_from", return_value="the internet"), \
                mock.patch("omnilaunch.desktop._no_dialogs", return_value=True):
            self.assertFalse(trust.confirm_open(path, gui=True))


class AndroidDeviceTests(TemporaryCase):
    def test_another_emulator_cannot_be_mistaken_for_omnilaunch(self):
        with mock.patch.object(android, "_adb", return_value=SimpleNamespace(returncode=0, stdout="Pixel_9\nOK\n")):
            self.assertFalse(android.emulator_running())

    def test_busy_port_never_installs_into_another_emulator(self):
        with mock.patch.object(android, "emulator_running", return_value=False), \
                mock.patch.object(android, "_adb", return_value=SimpleNamespace(stdout=f"{android.EMULATOR_SERIAL}\tdevice\n")), \
                mock.patch.object(android.subprocess, "Popen") as launch:
            self.assertFalse(android.start_emulator_and_wait(timeout=1))
        launch.assert_not_called()

    def test_package_shell_metacharacters_are_rejected(self):
        for package in ("com.app;id", "com.app$(id)", "com.app\nreboot", "-p com.app"):
            info = SimpleNamespace(kind="APK", package=package, path="app.apk")
            with self.subTest(package=package), self.assertRaises(runners.UnsupportedApp):
                android.plan(info, [])

    def test_waydroid_requires_an_initialized_system_image(self):
        info = SimpleNamespace(kind="APK", package="com.example.app", path="app.apk")
        with mock.patch.object(android, "waydroid", return_value="/usr/bin/waydroid"), \
                mock.patch.object(android, "waydroid_ready", return_value=False):
            with self.assertRaises(runners.UnsupportedApp) as error:
                android.plan(info, [])
        self.assertEqual(error.exception.needs, "android")

    def test_android_downloads_cannot_leave_the_google_repository(self):
        for url in ("http://dl.google.com/android/repository/x", "https://evil.example/x", "../../outside.zip"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                android._archive_url(url)

    def test_invalid_checksum_is_rejected(self):
        xml = b'<root><archive><complete><url>app.zip</url><checksum>' + b"z" * 40 + b'</checksum></complete></archive></root>'
        self.assertIsNone(android.archive_sha1(xml, android.REPO + "app.zip"))


class StateAndVMTests(TemporaryCase):
    def test_failed_atomic_write_keeps_the_existing_file(self):
        path = self.write("state.json", b"original")
        with mock.patch.object(storage.os, "replace", side_effect=OSError("failure")), self.assertRaises(OSError):
            storage.atomic_write(path, "replacement")
        with open(path, "rb") as stream:
            self.assertEqual(stream.read(), b"original")
        self.assertEqual(os.listdir(self.d), ["state.json"])

    def test_invalid_vm_configuration_is_ignored(self):
        os.makedirs(runners.data_dir())
        for contents in ([], {"windows": {"os": "windows", "tool": "parallels", "name": "--help"}}):
            storage.atomic_write(vms._config_path(), json.dumps(contents))
            self.assertEqual(vms.load(), {})

    def test_vm_name_cannot_be_an_option(self):
        for name in ("", "--help", "VM\nname"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                vms.configure("windows", "parallels", name)

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows developer mode")
    def test_copy_size_refuses_symlinked_content(self):
        self.write("app/app.exe")
        secret = self.write("private/key")
        os.symlink(secret, os.path.join(self.d, "app", "linked"))
        self.assertGreater(vms._folder_size(os.path.join(self.d, "app"), 1000), 1000)


if __name__ == "__main__":
    unittest.main()

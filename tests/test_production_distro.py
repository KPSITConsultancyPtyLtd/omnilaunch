"""Exercise first-start recovery, installed defaults, graphics fallback and real module signatures."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BUILD = ROOT / "distro" / "build"


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux system service scripts")
class AppSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.state.mkdir()
        self.apps = self.root / "apps.list"
        self.apps.write_text("# ---- Everyday\norg.test.Office\n# ---- Creative [optional]\norg.test.Paint\n")
        self.profile = self.root / "profile"
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "flatpak").write_text('''#!/usr/bin/bash
set -eu
if [[ $1 == remote-add ]]; then exit "${FAIL_REMOTE:-0}"; fi
if [[ $1 == install ]]; then
    printf '%s\\n' "$6" >> "$TEST_ROOT/calls"
    if [[ ${WAIT_INSTALL:-0} == 1 ]]; then
        touch "$TEST_ROOT/started"
        while [[ ! -f $TEST_ROOT/release ]]; do sleep .05; done
    fi
    [[ ${FAIL_APP:-} != "$6" ]]
fi
''')
        (self.bin / "flatpak").chmod(0o755)
        script = (BUILD / "omnilaunch-os-apps").read_text()
        script = script.replace("/var/lib/omnilaunch-os", str(self.state))
        script = script.replace("/usr/share/omnilaunch-os/apps.list", str(self.apps))
        script = script.replace("/etc/omnilaunch-os/apps-profile", str(self.profile))
        # Tests must not discover an installed system's defaults helper.
        script = script.replace("/usr/libexec/omnilaunch-os-set-defaults", str(self.root / "no-helper"))
        self.script = self.root / "setup.sh"
        self.script.write_text(script)
        self.env = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"], TEST_ROOT=str(self.root))

    def run_setup(self, **env):
        return subprocess.run(["bash", str(self.script)], env=dict(self.env, **env), text=True,
                              capture_output=True, timeout=15)

    def calls(self):
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_default_is_essential_and_full_is_opt_in(self):
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["org.test.Office"])
        self.profile.write_text("full\n")
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["org.test.Office", "org.test.Paint"])
        self.assertEqual((self.state / "apps-status").read_text(), "done\n")

    def test_none_profile_does_not_contact_flathub(self):
        self.profile.write_text("none\n")
        result = self.run_setup(FAIL_REMOTE="9")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.state / "apps-status").read_text(), "disabled\n")

    def test_remote_failure_does_not_report_success(self):
        result = self.run_setup(FAIL_REMOTE="9")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])
        self.assertIn("failed: Flathub", (self.state / "apps-status").read_text())

    def test_missing_list_does_not_report_success(self):
        self.apps.unlink()
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("app list is unavailable", (self.state / "apps-status").read_text())

    def test_failed_apps_retry_without_reinstalling_successes(self):
        self.profile.write_text("full\n")
        result = self.run_setup(FAIL_APP="org.test.Paint")
        self.assertEqual(result.returncode, 1)
        self.assertEqual((self.state / "apps-installed").read_text(), "org.test.Office\n")
        self.assertIn("will retry", (self.state / "apps-status").read_text())
        result = self.run_setup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.calls(), ["org.test.Office", "org.test.Paint", "org.test.Paint"])

    def test_two_installers_cannot_overlap(self):
        first = subprocess.Popen(["bash", str(self.script)], env=dict(self.env, WAIT_INSTALL="1"),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while not (self.root / "started").exists() and time.monotonic() < deadline:
                time.sleep(.02)
            self.assertTrue((self.root / "started").exists())
            result = self.run_setup()
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.calls(), ["org.test.Office"])
            self.assertIn("installing", (self.state / "apps-status").read_text())
            (self.root / "release").touch()
            _, error = first.communicate(timeout=5)
            self.assertEqual(first.returncode, 0, error)
        finally:
            if first.poll() is None:
                first.kill()
                first.communicate()

    def test_state_symlinks_cannot_overwrite_another_file(self):
        victim = self.root / "victim"
        victim.write_text("keep me")
        (self.state / "apps-installed").symlink_to(victim)
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(victim.read_text(), "keep me")

    def test_bad_app_id_is_not_passed_as_an_option(self):
        self.apps.write_text("--allow-downgrade\n")
        result = self.run_setup()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.calls(), [])


class InstalledDefaultsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.apps = self.root / "usr/share/applications"
        self.flatpak = self.root / "var/lib/flatpak/exports/share/applications"
        self.apps.mkdir(parents=True)
        self.flatpak.mkdir(parents=True)
        spec = importlib.util.spec_from_file_location("defaults", BUILD / "set-defaults.py")
        self.module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, OMNILAUNCH_DEFAULTS_ROOT=str(self.root)):
            spec.loader.exec_module(self.module)
        self.config = self.root / "etc/xdg/mimeapps.list"
        self.config.parent.mkdir(parents=True)
        self.source = self.root / "defaults.list"
        self.source.write_text("application/pdf=org.test.PDF.desktop\nimage/png=org.test.Paint.desktop\n")

    def test_missing_apps_do_not_replace_existing_defaults(self):
        self.config.write_text("[Default Applications]\napplication/pdf=existing.desktop\n")
        self.module.main([str(self.source)])
        value = self.config.read_text()
        self.assertIn("application/pdf=existing.desktop", value)
        self.assertNotIn("image/png=", value)

    def test_flatpak_exports_become_defaults_only_after_installation(self):
        (self.flatpak / "org.test.PDF.desktop").touch()
        self.module.main([str(self.source)])
        self.assertIn("application/pdf=org.test.PDF.desktop", self.config.read_text())
        self.assertNotIn("image/png=", self.config.read_text())

    def test_removed_managed_app_does_not_leave_a_broken_default(self):
        self.config.write_text("[Default Applications]\nimage/png=org.test.Paint.desktop;\ntext/plain=keep.desktop\n")
        self.module.main([str(self.source)])
        self.assertNotIn("image/png=", self.config.read_text())
        self.assertIn("text/plain=keep.desktop", self.config.read_text())

    def test_failed_replace_preserves_current_file(self):
        self.config.write_text("[Default Applications]\ntext/plain=keep.desktop\n")
        before = self.config.read_bytes()
        with mock.patch.object(self.module.os, "replace", side_effect=OSError("disk error")):
            with self.assertRaises(OSError):
                self.module.main([str(self.source)])
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(list(self.config.parent.glob(".mimeapps-*")), [])


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux graphics service")
class GraphicsFallbackTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.devices = self.root / "devices"
        self.devices.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "modprobe").write_text('''#!/usr/bin/bash
set -eu
printf '%s\\n' "$*" >> "$TEST_ROOT/calls"
if [[ $1 == nvidia_drm && ${NVIDIA_WORKS:-0} == 1 ]] || [[ $1 == nouveau && ${NOUVEAU_WORKS:-1} == 1 ]]; then
    for device in "$TEST_ROOT"/devices/*; do
        [[ $(cat "$device/vendor") == 0x10de && $(cat "$device/class") == 0x03* ]] || continue
        [[ -L $device/driver ]] || ln -s "$TEST_ROOT/driver" "$device/driver"
    done
    exit 0
fi
exit 1
''')
        (self.bin / "modprobe").chmod(0o755)
        (self.root / "driver").mkdir()
        self.script = self.root / "graphics.sh"
        self.script.write_text((BUILD / "omnilaunch-os-graphics").read_text().replace("/sys/bus/pci/devices", str(self.devices)))

    def add_device(self, vendor="0x10de", gpu_class="0x030000", bound=False):
        device = self.devices / str(len(list(self.devices.iterdir())))
        device.mkdir()
        (device / "vendor").write_text(vendor + "\n")
        (device / "class").write_text(gpu_class + "\n")
        if bound:
            (device / "driver").symlink_to(self.root / "driver")
        return device

    def run_graphics(self, **env):
        result = subprocess.run(["bash", str(self.script)], capture_output=True, text=True,
                                env=dict(os.environ, TEST_ROOT=str(self.root), PATH=str(self.bin) + os.pathsep + os.environ["PATH"], **env))
        calls = self.root / "calls"
        return result, calls.read_text().splitlines() if calls.exists() else []

    def test_amd_and_nvidia_audio_do_not_start_display_drivers(self):
        self.add_device(vendor="0x1002")
        self.add_device(gpu_class="0x040300")
        result, calls = self.run_graphics()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, [])

    def test_nvidia_success_preserves_accelerated_driver(self):
        self.add_device()
        result, calls = self.run_graphics(NVIDIA_WORKS="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["nvidia_drm"])

    def test_nvidia_failure_tries_nouveau(self):
        device = self.add_device()
        result, calls = self.run_graphics()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, ["nvidia_drm", "nouveau modeset=1"])
        self.assertTrue((device / "driver").is_symlink())

    def test_unbound_legacy_card_falls_back_alongside_a_bound_gpu(self):
        self.add_device(bound=True)
        self.add_device()
        result, calls = self.run_graphics()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nouveau modeset=1", calls)

    def test_failed_fallback_is_reported(self):
        self.add_device()
        result, calls = self.run_graphics(NOUVEAU_WORKS="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("nouveau modeset=1", calls)


@unittest.skipUnless(shutil.which("openssl"), "OpenSSL signature verification")
class ModuleSignatureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        for name in ("expected", "wrong"):
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                            "-subj", "/CN=" + name, "-keyout", str(cls.root / (name + ".key")),
                            "-out", str(cls.root / (name + ".pem"))], check=True, capture_output=True)
            subprocess.run(["openssl", "x509", "-in", str(cls.root / (name + ".pem")), "-outform", "DER",
                            "-out", str(cls.root / (name + ".der"))], check=True, capture_output=True)
        cls.payload = b"example unsigned kernel module contents" * 40
        (cls.root / "module").write_bytes(cls.payload)
        subprocess.run(["openssl", "cms", "-sign", "-binary", "-noattr", "-in", str(cls.root / "module"),
                        "-signer", str(cls.root / "expected.pem"), "-inkey", str(cls.root / "expected.key"),
                        "-outform", "DER", "-out", str(cls.root / "signature")], check=True, capture_output=True)
        signature = (cls.root / "signature").read_bytes()
        cls.signed = cls.payload + signature + b"\0\0\2\0\0\0\0\0" + len(signature).to_bytes(4, "big") + b"~Module signature appended~\n"

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def verify(self, data, certificate="expected", suffix=".ko"):
        module = self.root / ("test" + suffix)
        module.write_bytes(data)
        return subprocess.run([sys.executable, str(BUILD / "verify-module-signature.py"),
                               str(self.root / (certificate + ".der")), str(module)], text=True, capture_output=True)

    def test_valid_signature_matches_release_certificate(self):
        result = self.verify(self.signed)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_altered_signed_bytes_are_rejected(self):
        self.assertNotEqual(self.verify(b"X" + self.signed[1:]).returncode, 0)

    def test_other_signing_certificate_is_rejected(self):
        self.assertNotEqual(self.verify(self.signed, "wrong").returncode, 0)

    def test_unsigned_module_is_rejected(self):
        self.assertNotEqual(self.verify(self.payload).returncode, 0)

    def test_compressed_modules_are_verified(self):
        import gzip
        import lzma
        for suffix, compressed in ((".ko.gz", gzip.compress(self.signed)), (".ko.xz", lzma.compress(self.signed))):
            result = self.verify(compressed, suffix=suffix)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()

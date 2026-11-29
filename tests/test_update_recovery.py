"""Recovery holds survive reboot and failed updates, including an already queued timer."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("flock"), "Linux update service")
class UpdateRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state = self.root / "state"
        self.lock = self.root / "lock"
        self.bin = self.root / "bin"
        for directory in (self.state, self.lock, self.bin):
            directory.mkdir()
        self.hold = self.state / "updates-paused"
        self.image = "ghcr.io/kpsitconsultancyptyltd/omnilaunch-os@sha256:" + "1" * 64
        self.env = dict(os.environ, TEST_ROOT=str(self.root), VERIFIED_IMAGE=self.image,
                        PATH=str(self.bin) + os.pathsep + os.environ["PATH"])
        verifier = self.bin / "verify-image"
        verifier.write_text('''#!/usr/bin/bash
printf '%s\\n' verify >> "$TEST_ROOT/calls"
[[ ${VERIFY_FAIL:-0} == 0 ]] || exit 5
printf '%s\\n' "$VERIFIED_IMAGE"
''')
        bootc = self.bin / "bootc"
        bootc.write_text('''#!/usr/bin/bash
printf 'bootc %s\\n' "$*" >> "$TEST_ROOT/calls"
case $1 in
 status) printf '%s\\n' '{"spec":{"image":{"image":"old-deployment"}}}' ;;
 switch) exit "${STAGE_FAIL:-0}" ;;
 rollback) exit "${ROLLBACK_FAIL:-0}" ;;
 *) exit 9 ;;
esac
''')
        # A visible notification before the real lock gives the concurrency test a deterministic barrier.
        flock = self.bin / "flock"
        flock.write_text('#!/usr/bin/bash\ntouch "$TEST_ROOT/waiting"\nexec ' + shutil.which("flock") + ' "$@"\n')
        for script in (verifier, bootc, flock):
            script.chmod(0o755)
        source = (ROOT / "distro/build/omnilaunch-os-verify-updates").read_text()
        source = (source.replace("/run/lock", str(self.lock)).replace("/var/lib/omnilaunch-os", str(self.state))
                  .replace("/usr/libexec/omnilaunch-os-verify-image", str(verifier))
                  .replace("/usr/bin/bootc", str(bootc)))
        self.helper = self.root / "updates.sh"
        self.helper.write_text(source)

    def run_helper(self, mode, **env):
        return subprocess.run(["bash", str(self.helper), mode], env=dict(self.env, **env),
                              capture_output=True, text=True, timeout=10)

    def calls(self):
        path = self.root / "calls"
        return path.read_text().splitlines() if path.exists() else []

    def test_rollback_pauses_automatic_updates_without_network_verification(self):
        result = self.run_helper("--rollback")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.hold.is_file())
        self.assertEqual(self.calls(), ["bootc rollback"])
        result = self.run_helper("--automatic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("paused", result.stdout)
        self.assertEqual(self.calls(), ["bootc rollback"])

    def test_failed_rollback_keeps_recovery_hold(self):
        result = self.run_helper("--rollback", ROLLBACK_FAIL="7")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.hold.is_file())
        self.assertIn("remain paused", result.stderr)

    def test_failed_verification_does_not_clear_pause_or_stage(self):
        self.hold.write_text("recovering")
        result = self.run_helper("--update", VERIFY_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.hold.exists())
        self.assertEqual(self.calls(), ["verify"])
        self.assertFalse((self.state / "updates-verified").exists())

    def test_failed_staging_does_not_clear_pause(self):
        self.hold.write_text("recovering")
        result = self.run_helper("--update", STAGE_FAIL="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.hold.exists())
        self.assertFalse((self.state / "updates-verified").exists())

    def test_successful_explicit_update_resumes_after_recording_verified_digest(self):
        self.hold.write_text("recovering")
        result = self.run_helper("--update")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.hold.exists())
        self.assertEqual((self.state / "updates-verified").read_text().strip(), self.image)
        self.assertIn("bootc switch --retain " + self.image, self.calls())

    def test_automatic_updates_still_work_without_recovery_hold(self):
        result = self.run_helper("--automatic")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.state / "updates-verified").read_text().strip(), self.image)
        self.assertIn("bootc switch --retain " + self.image, self.calls())

    def test_queued_timer_checks_hold_after_acquiring_lock(self):
        import fcntl
        with (self.lock / "omnilaunch-os-update.lock").open("a") as descriptor:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            process = subprocess.Popen(["bash", str(self.helper), "--automatic"], env=self.env,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                deadline = time.monotonic() + 5
                while not (self.root / "waiting").exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertTrue((self.root / "waiting").exists())
                self.assertIsNone(process.poll())
                # A rollback owns the lock and persists this hold before releasing it.
                self.hold.write_text("rollback requested")
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                output, error = process.communicate(timeout=5)
                self.assertEqual(process.returncode, 0, error)
                self.assertIn("paused", output)
                self.assertEqual(self.calls(), [])
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()


if __name__ == "__main__":
    unittest.main()

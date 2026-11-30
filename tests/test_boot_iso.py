"""Exercise the real boot harness with private firmware and QEMU fixtures."""
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SHELL_TOOLS = ("bash", "realpath", "cp", "grep", "tail")


@unittest.skipUnless(os.name != "nt" and all(shutil.which(name) for name in SHELL_TOOLS),
                     "The Linux boot harness requires Unix shell tools")
class BootIsoTests(unittest.TestCase):
    def run_boot(self, mode, *, stale_marker=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            code, variables = root / "code.fd", root / "vars.fd"
            code.write_bytes(b"private firmware fixture")
            variables.write_bytes(b"private variables fixture")
            source = (ROOT / "distro/ci/boot-iso.sh").read_text()
            # Redirect only fixed firmware resources; execute the complete harness.
            for original, replacement in (("/usr/share/OVMF/OVMF_CODE_4M.fd", code),
                                          ("/usr/share/OVMF/OVMF_VARS_4M.fd", variables)):
                self.assertEqual(source.count(original), 1)
                source = source.replace(original, shlex.quote(str(replacement)))
            script = root / "boot-iso.sh"
            script.write_text(source)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            qemu = fake_bin / "qemu-system-x86_64"
            qemu.write_text("#!" + sys.executable + "\n" + r'''
import os
from pathlib import Path
import sys

mode = os.environ["BOOT_FIXTURE_MODE"]
if mode == "launch_failure":
    print("fixture: QEMU could not start", file=sys.stderr)
    raise SystemExit(42)
serial = sys.argv[sys.argv.index("-serial") + 1]
assert serial.startswith("file:")
log = Path(serial[5:])
if mode == "guest_pass":
    log.write_text("new guest checks completed\nOMNILAUNCH_LIVE_BOOT_OK\n")
else:
    log.write_text("new guest stopped before acceptance\n")
''')
            qemu.chmod(0o755)
            iso = root / "fixture.iso"
            iso.write_bytes(b"private ISO fixture")
            logs = root / "logs"
            logs.mkdir()
            if stale_marker:
                (logs / "boot.log").write_text("old guest\nOMNILAUNCH_LIVE_BOOT_OK\n")
            env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                       BOOT_FIXTURE_MODE=mode)
            result = subprocess.run(["bash", str(script), str(iso), "x86_64", str(logs)],
                                    env=env, capture_output=True, text=True, timeout=20)
            return result, (logs / "boot.log").read_text()

    def test_failed_new_launch_cannot_reuse_previous_guest_success(self):
        result, serial = self.run_boot("launch_failure", stale_marker=True)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("PASS:", result.stdout)
        self.assertNotIn("OMNILAUNCH_LIVE_BOOT_OK", serial)
        self.assertIn("fixture: QEMU could not start", result.stderr)

    def test_new_guest_marker_passes_after_old_output_is_discarded(self):
        result, serial = self.run_boot("guest_pass", stale_marker=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("PASS:", result.stdout)
        self.assertIn("new guest checks completed", serial)
        self.assertNotIn("old guest", serial)

    def test_qemu_exit_without_guest_acceptance_does_not_pass(self):
        result, serial = self.run_boot("guest_no_marker")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertNotIn("PASS:", result.stdout)
        self.assertIn("new guest stopped before acceptance", serial)


if __name__ == "__main__":
    unittest.main()

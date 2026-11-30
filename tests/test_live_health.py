"""Run the complete live-health script with private guest resources and commands."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]
SHELL_TOOLS = ("bash", "grep", "timeout", "head", "sed")


@unittest.skipUnless(os.name != "nt" and all(shutil.which(name) for name in SHELL_TOOLS),
                     "The live guest health script requires Unix shell tools and timeout")
class LiveHealthTests(unittest.TestCase):
    def run_health(self, *, launcher_status=0, selinux="Enforcing", display_status=0,
                   bounded_diagnostics=False):
        with tempfile.TemporaryDirectory(prefix="omnilaunch live health ") as temporary:
            root = Path(temporary)
            source = (ROOT / "distro/live/health.sh").read_text()
            resources = {
                "/etc/os-release": 'NAME="OmniLaunch OS"\n',
                "/usr/share/omnilaunch-os-installs": "fixture installer\n",
                "/usr/libexec/omnilaunch-os-verify-image": "fixture verifier\n",
                "/usr/share/omnilaunch-os/trust.json": "{}\n",
                "/sys/fs/selinux/enforce": "1\n",
                "/sys/fs/selinux/deny_unknown": "0\n",
                "/sys/fs/selinux/reject_unknown": "0\n",
                "/sys/fs/selinux/policyvers": "33\n",
            }
            for original, contents in resources.items():
                resource = root / original.lstrip("/")
                resource.parent.mkdir(parents=True, exist_ok=True)
                resource.write_text(contents)
                resource.chmod(0o755 if original.endswith("verify-image") else 0o644)
                self.assertEqual(source.count(original), 1)
                source = source.replace(original, shlex.quote(str(resource)))
            script = root / "health.sh"
            script.write_text(source)
            commands = root / "commands"
            commands.mkdir()
            fake = "#!" + sys.executable + "\n" + r'''
import json
import os
from pathlib import Path
import sys
import time

name = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["HEALTH_CALLS"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps([name, *args]) + "\n")
if name == "omnilaunch":
    print("OmniLaunch fixture")
    raise SystemExit(int(os.environ["HEALTH_LAUNCHER_STATUS"]))
if name == "getenforce":
    print(os.environ["HEALTH_SELINUX"])
    raise SystemExit(0)
if name == "systemctl" and args == ["is-active", "--quiet", "display-manager.service"]:
    raise SystemExit(int(os.environ["HEALTH_DISPLAY_STATUS"]))
if os.environ["HEALTH_BOUNDED"] == "1":
    if name == "rpm" and args[0] == "-q":
        print("X" * 65536 + "SHOULD_BE_TRUNCATED")
    if name == "journalctl" and "--unit=bootloader-update.service" in args:
        time.sleep(60)
print("diagnostic fixture", name, *args)
# A service journal can quote the reserved token. It must not make a failed
# mandatory health check look successful to the host's serial-log matcher.
if name == "journalctl":
    print("old journal text OMNILAUNCH_LIVE_BOOT_OK quoted here")
    raise SystemExit(19)
if name == "systemctl":
    raise SystemExit(3)
if name == "matchpathcon" and "-V" in args:
    raise SystemExit(1)
'''
            for name in ("omnilaunch", "getenforce", "systemctl", "uname", "sestatus",
                         "rpm", "ls", "matchpathcon", "journalctl"):
                command = commands / name
                command.write_text(fake)
                command.chmod(0o755)
            calls = root / "calls.jsonl"
            env = dict(os.environ, PATH=str(commands) + os.pathsep + os.environ.get("PATH", ""),
                       HEALTH_CALLS=str(calls), HEALTH_LAUNCHER_STATUS=str(launcher_status),
                       HEALTH_SELINUX=selinux, HEALTH_DISPLAY_STATUS=str(display_status),
                       HEALTH_BOUNDED="1" if bounded_diagnostics else "0")
            start = time.monotonic()
            result = subprocess.run(["bash", str(script)], env=env, capture_output=True,
                                    text=True, timeout=15)
            elapsed = time.monotonic() - start
            recorded = [json.loads(line) for line in calls.read_text().splitlines()]
            return result, recorded, elapsed

    def assert_diagnostics(self, result, calls):
        for label in ("selinux-state", "selinux-packages", "selinux-kernel-policy",
                      "file-owners", "file-contexts", "file-expected-contexts",
                      "file-label-comparison", "service-status", "bootloader-journal",
                      "gssproxy-journal", "hwdb-journal", "failed-units", "boot-errors"):
            self.assertIn("OMNILAUNCH_LIVE_DIAGNOSTIC " + label, result.stdout)
        for unit in ("bootloader-update.service", "gssproxy.service", "systemd-hwdb-update.service"):
            self.assertTrue(any(call[0] == "journalctl" and "--unit=" + unit in call
                                and "--boot" in call and "--lines=40" in call for call in calls))
        paths = ["/usr/lib/kbd/keymaps/xkb/" + name + ".map.gz" for name in
                 ("at-mac", "de-mac", "ba-unicode", "hr-unicode", "rs-latinunicode")]
        paths.extend(("/usr/lib/locale/locale-archive", "/etc/localtime",
                      "/usr/share/zoneinfo/UTC", "/usr/share/zoneinfo/Etc/UTC"))
        for path in paths:
            self.assertTrue(any(call[0] == "ls" and "-liZ" in call and path in call for call in calls))
            self.assertTrue(any(call[0] == "matchpathcon" and "-V" in call and path in call for call in calls))
        self.assertTrue(any(call[:2] == ["rpm", "-q"] and "kbd-misc" in call for call in calls))
        self.assertTrue(any(call[0] == "systemctl" and "--failed" in call for call in calls))
        self.assertTrue(any(call[0] == "journalctl" and "--priority=err" in call
                            and "--boot" in call and "--lines=60" in call for call in calls))
        self.assertIn("[diagnostic health marker redacted]", result.stdout)

    def test_success_marker_follows_diagnostics_despite_diagnostic_command_failures(self):
        result, calls, _ = self.run_health()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_diagnostics(result, calls)
        self.assertEqual(result.stdout.count("OMNILAUNCH_LIVE_BOOT_OK"), 1)
        self.assertLess(result.stdout.index("OMNILAUNCH_LIVE_DIAGNOSTIC_STATUS boot-errors 19"),
                        result.stdout.index("OMNILAUNCH_LIVE_BOOT_OK"))
        self.assertIn(["systemctl", "is-active", "--quiet", "display-manager.service"], calls)

    def test_launcher_failure_preserves_exit_status_and_still_collects_diagnostics(self):
        result, calls, _ = self.run_health(launcher_status=42)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assert_diagnostics(result, calls)
        self.assertNotIn("OMNILAUNCH_LIVE_BOOT_OK", result.stdout + result.stderr)
        self.assertIn("OMNILAUNCH_LIVE_HEALTH_STATUS 42", result.stdout)

    def test_selinux_and_display_requirements_cannot_be_masked_by_diagnostics(self):
        for settings, expected in (({"selinux": "Permissive"}, 1), ({"display_status": 23}, 23)):
            with self.subTest(settings=settings):
                result, calls, _ = self.run_health(**settings)
                self.assertEqual(result.returncode, expected, result.stderr)
                self.assert_diagnostics(result, calls)
                self.assertNotIn("OMNILAUNCH_LIVE_BOOT_OK", result.stdout + result.stderr)

    def test_blocked_and_excessive_diagnostics_are_bounded_without_masking_failure(self):
        result, calls, elapsed = self.run_health(launcher_status=42, bounded_diagnostics=True)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assert_diagnostics(result, calls)
        self.assertLess(elapsed, 12)
        self.assertLess(len(result.stdout), 30000)
        self.assertNotIn("SHOULD_BE_TRUNCATED", result.stdout)
        self.assertNotIn("OMNILAUNCH_LIVE_BOOT_OK", result.stdout + result.stderr)
        self.assertIn("OMNILAUNCH_LIVE_DIAGNOSTIC_STATUS bootloader-journal 124", result.stdout)


if __name__ == "__main__":
    unittest.main()

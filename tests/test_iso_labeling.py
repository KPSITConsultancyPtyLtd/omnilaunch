"""Exercise the complete ISO labeling gate with private external-tool fixtures."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(os.name != "nt" and all(shutil.which(name) for name in
                                           ("bash", "mktemp", "cat", "rm")),
                     "ISO assembly requires Unix shell tools")
class IsoLabelingTests(unittest.TestCase):
    def run_assembly(self, mode):
        with tempfile.TemporaryDirectory() as directory:
            temporary = Path(directory)
            rootfs = temporary / "live root with spaces"
            policy = rootfs / "etc/selinux/targeted/contexts/files/file_contexts"
            policy.parent.mkdir(parents=True)
            policy.write_text("/.* system_u:object_r:default_t:s0\n")
            scratch = temporary / "scratch"
            scratch.mkdir()
            commands = temporary / "commands.jsonl"
            bin_dir = temporary / "bin"
            bin_dir.mkdir()
            fixture = "#!" + sys.executable + "\n" + r'''
import json
import os
from pathlib import Path
import sys

name = Path(sys.argv[0]).name
mode = os.environ["ISO_LABEL_FIXTURE_MODE"]
with open(os.environ["ISO_LABEL_FIXTURE_COMMANDS"], "a") as output:
    output.write(json.dumps([name, *sys.argv[1:]]) + "\n")
if name == "setfiles":
    if "-n" in sys.argv:
        if mode == "residual_label":
            print("Would relabel a hardlink alias from <no context> to system_u:object_r:lib_t:s0")
        elif mode == "verification_error":
            print("fixture: could not read a file context", file=sys.stderr)
            raise SystemExit(23)
    elif mode == "relabel_error":
        print("fixture: could not set a file context", file=sys.stderr)
        raise SystemExit(24)
elif name == "getfattr":
    print("system_u:object_r:bin_t:s0")
elif name == "build_iso.sh":
    print("fixture: ISO construction started")
'''
            for name in ("dnf", "setfiles", "getfattr", "build_iso.sh"):
                target = bin_dir / name
                target.write_text(fixture)
                target.chmod(0o755)
            source = (ROOT / "distro/ci/assemble-iso.sh").read_text()
            # Redirect fixed build-container resources only; execute the whole gate.
            source = source.replace("/rootfs", shlex.quote(str(rootfs)))
            source = source.replace("/tmp/live-health.context",
                                    shlex.quote(str(temporary / "health.context")))
            source = source.replace("/src/build_iso.sh",
                                    shlex.quote(str(bin_dir / "build_iso.sh")))
            script = temporary / "assemble-iso.sh"
            script.write_text(source)
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", ""),
                       TMPDIR=str(scratch), ISO_LABEL_FIXTURE_MODE=mode,
                       ISO_LABEL_FIXTURE_COMMANDS=str(commands))
            result = subprocess.run(["bash", str(script)], env=env, text=True,
                                    capture_output=True, timeout=10)
            calls = [json.loads(line) for line in commands.read_text().splitlines()]
            self.assertEqual(list(scratch.iterdir()), [], "Temporary verification output leaked")
            return result, calls

    def test_no_remaining_label_changes_allows_iso_construction(self):
        result, calls = self.run_assembly("correct_labels")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls[-1][0], "build_iso.sh")
        self.assertIn("fixture: ISO construction started", result.stdout)
        self.assertEqual(sum(call[0] == "setfiles" for call in calls), 2)

    def test_successful_relabel_with_an_unlabeled_alias_blocks_iso_construction(self):
        result, calls = self.run_assembly("residual_label")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("build_iso.sh", [call[0] for call in calls])
        self.assertIn("Would relabel a hardlink alias", result.stderr)
        self.assertIn("still has incorrect SELinux labels", result.stderr)

    def test_label_verification_error_blocks_iso_and_preserves_diagnostic(self):
        result, calls = self.run_assembly("verification_error")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("build_iso.sh", [call[0] for call in calls])
        self.assertIn("could not read a file context", result.stderr)
        self.assertIn("SELinux label verification failed", result.stderr)

    def test_initial_relabel_failure_cannot_reach_iso_construction(self):
        result, calls = self.run_assembly("relabel_error")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("build_iso.sh", [call[0] for call in calls])
        self.assertIn("could not set a file context", result.stderr)


if __name__ == "__main__":
    unittest.main()

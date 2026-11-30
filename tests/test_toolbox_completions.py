"""Build completion scripts from the reviewed RPM executable inside containers."""

import importlib.util
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "toolbox_prepare_go_rpm", ROOT / "distro/build/prepare-go-rpm.py")
prepare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)


@unittest.skipUnless(sys.platform == "linux" and shutil.which("patch"),
                     "Fedora source replay uses GNU patch")
class ToolboxCompletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.project = self.directory / "BUILD/toolbox/src"
        self.project.mkdir(parents=True)
        # Source checkouts may be read-only; only this private replay is amended.
        for name in ("meson.build", "meson_generate_completions.py"):
            shutil.copyfile(ROOT / "tests/fixtures/toolbox-build" / name, self.project / name)
        self.project.joinpath("go.mod").write_bytes(b"module github.com/containers/toolbox\n")
        self.sources = self.directory / "SOURCES"
        self.sources.mkdir()
        config = json.loads((ROOT / "distro/build/go-remediation.json").read_text())["packages"]["toolbox"]
        self.backports = config["application_patches"]
        for item in self.backports:
            shutil.copyfile(ROOT / "distro/build" / item["file"], self.sources / item["file"])
        self.record = self.sources / "record.json"
        self.record.write_text(json.dumps({
            "schema": 1, "main_module": config["module"], "version": "0.3",
            "source_review": config["source_review"], "vendor_overlay_sha256": None,
            "application_patches": self.backports,
        }))
        # Exercise the same included-source replay used by the rebuilt SRPM.
        prepare.apply_recorded_source(self.directory / "BUILD", config["module"], self.record, None)
        self.helper = self.project / "meson_generate_completions.py"

    def test_all_completion_targets_use_the_installed_meson_executable(self):
        prepare.verify_backport_files(self.project, self.backports[0], "after")
        targets = (self.project / "meson.build").read_text()
        for shell in ("bash", "zsh", "fish"):
            block = next(block for block in targets.split("custom_target(")
                         if f"'{shell}-completion'" in block)
            self.assertRegex(block, r"meson_generate_completions_program,\s+toolbox_go,\s+dynamic_linker,")
            self.assertIn("depends: [toolbox_go]", block)
        self.assertEqual(set(self.backports[0]["before"]),
                         {"meson.build", "meson_generate_completions.py"})

    def test_each_shell_uses_the_exact_binary_and_scoped_toolbox_path(self):
        binary = self.directory / "build with spaces/toolbox"
        loader = self.directory / "local system loader"
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell), \
                    mock.patch.dict(os.environ, {"TOOLBOX_PATH": "/unrelated/host/toolbox",
                                                 "TOOLBOX_TEST_MARKER": "preserved"}), \
                    mock.patch.object(sys, "argv", [str(self.helper), str(binary), str(loader), shell]), \
                    mock.patch("subprocess.run") as child, \
                    self.assertRaises(SystemExit) as exited:
                runpy.run_path(str(self.helper), run_name="__main__")
            self.assertEqual(exited.exception.code, 0)
            arguments, options = child.call_args
            self.assertEqual(arguments[0], [str(loader), str(binary), "completion", shell])
            self.assertIs(options["check"], True)
            self.assertEqual(options["env"]["TOOLBOX_PATH"], str(binary))
            self.assertEqual(options["env"]["TOOLBOX_TEST_MARKER"], "preserved")

    def test_completion_execution_failure_stops_the_build(self):
        failure = subprocess.CalledProcessError(7, ["toolbox", "completion", "bash"])
        with mock.patch.object(sys, "argv", [str(self.helper), "/build/toolbox", "/lib/loader", "bash"]), \
                mock.patch("subprocess.run", side_effect=failure), \
                self.assertRaises(subprocess.CalledProcessError) as raised:
            runpy.run_path(str(self.helper), run_name="__main__")
        self.assertIs(raised.exception, failure)

    @unittest.skipUnless(shutil.which("cc") and shutil.which("readelf"),
                         "ELF interpreter regression requires the native C toolchain")
    def test_missing_packaged_interpreter_uses_the_selected_local_loader(self):
        source = self.directory / "completion.c"
        source.write_bytes(b'''#include <stdio.h>
#include <stdlib.h>
#include <string.h>
int main(int argc, char **argv) {
    const char *path = getenv("TOOLBOX_PATH");
    if (argc != 3 || strcmp(argv[1], "completion") || !path || strcmp(path, argv[0])) return 7;
    printf("completion: %s\\n", argv[2]);
    return 0;
}
''')
        ordinary = self.directory / "ordinary"
        binary = self.directory / "toolbox"
        subprocess.run(["cc", "-fPIE", "-pie", str(source), "-o", str(ordinary)],
                       check=True, capture_output=True)
        environment = os.environ.copy()
        environment["LC_ALL"] = "C"
        info = subprocess.run(["readelf", "-l", str(ordinary)], check=True, capture_output=True,
                              text=True, env=environment).stdout
        loader = re.search(r"Requesting program interpreter: ([^\]]+)\]", info).group(1)
        missing = self.directory / "absent-host-loader"
        subprocess.run(["cc", "-fPIE", "-pie", str(source), "-o", str(binary),
                        f"-Wl,--dynamic-linker,{missing}", f"-Wl,-rpath,{missing.parent}/host-lib"],
                       check=True, capture_output=True)
        self.assertTrue(binary.is_file())
        with self.assertRaises(FileNotFoundError):
            subprocess.run([str(binary), "completion", "bash"], check=True, capture_output=True)
        for shell in ("bash", "zsh", "fish"):
            with self.subTest(shell=shell):
                result = subprocess.run([sys.executable, str(self.helper), str(binary), loader, shell],
                                        check=True, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.stdout, f"completion: {shell}\n")


if __name__ == "__main__":
    unittest.main()

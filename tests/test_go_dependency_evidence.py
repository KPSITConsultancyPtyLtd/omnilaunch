"""Prove dependency evidence uses actual executable settings and preserves source bytes."""
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("go_dependency_evidence", ROOT / "distro/build/record-go-dependencies.py")
evidence = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(evidence)
MODULE = "example.org/probe"


def build_info(**settings):
    values = {"GOOS": "linux", "GOARCH": "arm64", "CGO_ENABLED": "1", "-tags": "reviewed,feature"}
    values.update(settings)
    return {"Path": MODULE, "Main": {"Path": MODULE}, "GoVersion": "go1.26.11",
            "Settings": [{"Key": key, "Value": value} for key, value in values.items()]}


class GoDependencyEvidenceTests(unittest.TestCase):
    def test_omitted_empty_cgo_values_clear_ambient_build_flags(self):
        info = build_info()
        info["Settings"] += [{"Key": name} for name in evidence.CGO_ENV]
        with mock.patch.dict(os.environ, {name: "ambient-build-flag" for name in evidence.CGO_ENV}):
            env, _ = evidence.settings_for_graph(info, MODULE)
        self.assertEqual({name: env[name] for name in evidence.CGO_ENV},
                         {name: "" for name in evidence.CGO_ENV})

    def test_malformed_or_duplicate_settings_cannot_masquerade_as_empty_values(self):
        for setting in ({"Key": "CGO_CFLAGS", "Value": None},
                        {"Key": "CGO_CFLAGS", "Value": 0},
                        {"Key": "CGO_CFLAGS", "Value": []},
                        {"Key": "CGO_CFLAGS", "Value": "bad\0flag"},
                        {"Key": "GOOS", "Value": "linux"},
                        {"Key": 123}, {"Key": ""}, {"Value": ""}, None):
            with self.subTest(setting=setting):
                info = build_info()
                info["Settings"].append(setting)
                with self.assertRaisesRegex(ValueError, "Ambiguous"):
                    evidence.settings_for_graph(info, MODULE)
        for name in ("GOOS", "GOARCH", "CGO_ENABLED"):
            with self.subTest(required=name):
                info = build_info()
                next(item for item in info["Settings"] if item["Key"] == name).pop("Value")
                with self.assertRaisesRegex(ValueError, "actual " + name):
                    evidence.settings_for_graph(info, MODULE)

    def test_actual_platform_cgo_and_tags_override_ambient_defaults(self):
        info = build_info(GOARM64="v8.0", CGO_CFLAGS="-O2 -g")
        with mock.patch.dict(os.environ, {"GOAMD64": "v4", "GOEXPERIMENT": "invalid",
                                          "GOFLAGS": "-mod=mod -tags=wrong", "GOPROXY": "https://wrong.invalid"}):
            env, flags = evidence.settings_for_graph(info, MODULE)
        self.assertEqual((env["GOOS"], env["GOARCH"], env["CGO_ENABLED"]), ("linux", "arm64", "1"))
        self.assertEqual(env["GOARM64"], "v8.0")
        self.assertEqual(env["CGO_CFLAGS"], "-O2 -g")
        self.assertEqual(flags, ["-tags=reviewed,feature"])
        self.assertNotIn("GOAMD64", env)
        self.assertNotIn("GOEXPERIMENT", env)
        self.assertEqual((env["GOFLAGS"], env["GOPROXY"], env["GOWORK"], env["GOTOOLCHAIN"]),
                         ("-mod=vendor", "off", "off", "local"))

    def test_missing_actual_settings_or_different_main_module_are_rejected(self):
        info = build_info()
        info["Settings"] = [setting for setting in info["Settings"] if setting["Key"] != "CGO_ENABLED"]
        with self.assertRaisesRegex(ValueError, "actual CGO_ENABLED"):
            evidence.settings_for_graph(info, MODULE)
        info = build_info()
        info["Path"] = "example.org/unrelated/cmd/tool"
        with self.assertRaisesRegex(ValueError, "expected prepared main module"):
            evidence.settings_for_graph(info, MODULE)

    def test_client_packages_are_distinguished_from_forbidden_server_trees(self):
        client = ["runtime", "github.com/docker/docker/api/types", "github.com/docker/docker/client", MODULE]
        evidence.check_packages(client, MODULE)
        for package in ("github.com/docker/docker/daemon", "github.com/docker/docker/daemon/graphdriver",
                        "github.com/docker/docker/plugin", "github.com/docker/docker/plugin/v2",
                        "golang.org/x/crypto/openpgp", "golang.org/x/crypto/openpgp/packet",
                        "github.com/docker/distribution/registry/client",
                        "github.com/docker/distribution/registry/proxy"):
            with self.subTest(package=package), self.assertRaisesRegex(ValueError, "vulnerable package paths"):
                evidence.check_packages([*client, package], MODULE)

    def test_module_mutation_cannot_produce_success_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "vendor").mkdir()
            (root / "go.mod").write_text("module " + MODULE + "\n")
            binary = root / "tool"
            binary.write_bytes(b"binary fixture")
            output = root / "evidence"

            def run(command, **kwargs):
                if command[1] == "version":
                    return subprocess.CompletedProcess(command, 0, json.dumps(build_info()), "")
                if command[1] == "env":
                    return subprocess.CompletedProcess(command, 0, "go1.26.11\n", "")
                self.assertIn("-mod=vendor", command)
                (root / "go.mod").write_text("changed module\n")
                return subprocess.CompletedProcess(command, 0, "runtime\n" + MODULE + "\n", "")

            with mock.patch.object(evidence.subprocess, "run", side_effect=run), \
                    self.assertRaisesRegex(ValueError, "modified module or vendor inputs"):
                evidence.record(binary, root, MODULE, output)
            self.assertFalse((output / "go-dependency-evidence.json").exists())

    def test_different_compiler_cannot_approximate_the_binary_graph(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "tool"
            binary.write_bytes(b"fixture")
            responses = [subprocess.CompletedProcess([], 0, json.dumps(build_info()), ""),
                         subprocess.CompletedProcess([], 0, "go1.27.4\n", "")]
            with mock.patch.object(evidence.subprocess, "run", side_effect=responses) as run, \
                    self.assertRaisesRegex(ValueError, "exact Go compiler"):
                evidence.record(binary, root, MODULE, root / "evidence")
            self.assertEqual(run.call_count, 2)

    def test_real_cgo_binary_preserves_empty_flags_in_its_recorded_graph(self):
        go, compiler = shutil.which("go"), shutil.which("cc")
        if not go or not compiler or os.name == "nt":
            self.skipTest("The native CGO fixture requires Go and a Unix C compiler")
        probe = subprocess.run([go, "version"], capture_output=True, text=True, timeout=30)
        match = re.search(r"go(\d+)\.(\d+)\.(\d+)", probe.stdout)
        if not match or tuple(map(int, match.groups())) < (1, 26, 0):
            self.skipTest("The actual build-info JSON fixture requires Go 1.26 or later")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "go.mod").write_text("module " + MODULE + "\n\ngo 1.26.0\n")
            (root / "vendor").mkdir()
            (root / "main.go").write_text(
                'package main\n/* static int answer(void) { return 7; } */\nimport "C"\n'
                'func main() { if C.answer() != 7 { panic("unexpected C result") } }\n')
            binary = root / "tool"
            env = dict(os.environ, GOTOOLCHAIN="local", GOENV="off", GOWORK="off",
                       CGO_ENABLED="1", GOFLAGS="-mod=vendor", CC=compiler)
            env.update({name: "" for name in evidence.CGO_ENV})
            subprocess.run([go, "build", "-o", str(binary), "."], cwd=root, env=env,
                           check=True, capture_output=True, timeout=180)
            subprocess.run([str(binary)], check=True, capture_output=True, timeout=30)
            before = evidence.source_inputs(root)
            result = evidence.record(binary, root, MODULE, root / "evidence", go)
            actual = json.loads((root / "evidence/go-build-info.json").read_text())
            for name in evidence.CGO_ENV:
                setting = next(item for item in actual["Settings"] if item["Key"] == name)
                self.assertNotIn("Value", setting)
            self.assertTrue(result["module_and_vendor_unchanged"])
            self.assertEqual(evidence.source_inputs(root), before)
            self.assertIn("runtime/cgo", (root / "evidence/go-dependencies.txt").read_text().splitlines())

    def test_real_binary_selects_its_recorded_tagged_dependency(self):
        go = shutil.which("go")
        if not go:
            self.skipTest("Go is required for the compiled dependency fixture")
        probe = subprocess.run([go, "version"], capture_output=True, text=True, timeout=30)
        match = re.search(r"go(\d+)\.(\d+)\.(\d+)", probe.stdout)
        if not match or tuple(map(int, match.groups())) < (1, 26, 0):
            self.skipTest("The actual build-info JSON fixture requires Go 1.26 or later")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "go.mod").write_text("module " + MODULE + "\n\ngo 1.26.0\n")
            (root / "vendor").mkdir()
            (root / "chosen").mkdir()
            (root / "chosen/value.go").write_text('package chosen\nconst Value = "selected"\n')
            (root / "main.go").write_text('package main\nfunc main() { println(value) }\n')
            (root / "default.go").write_text('//go:build !evidence_fixture\n\npackage main\nconst value = "default"\n')
            (root / "selected.go").write_text(
                '//go:build evidence_fixture\n\npackage main\nimport "' + MODULE + '/chosen"\nconst value = chosen.Value\n')
            binary = root / ("tool.exe" if os.name == "nt" else "tool")
            env = dict(os.environ, GOTOOLCHAIN="local", GOWORK="off", CGO_ENABLED="0", GOFLAGS="-mod=vendor")
            subprocess.run([go, "build", "-tags=evidence_fixture", "-o", str(binary), "."],
                           cwd=root, env=env, check=True, capture_output=True, timeout=180)
            before = evidence.source_inputs(root)
            result = evidence.record(binary, root, MODULE, root / "evidence", go)
            self.assertTrue(result["module_and_vendor_unchanged"])
            self.assertEqual(evidence.source_inputs(root), before)
            self.assertIn(MODULE + "/chosen", (root / "evidence/go-dependencies.txt").read_text().splitlines())
            self.assertIn("-tags=evidence_fixture", result["command"])


if __name__ == "__main__":
    unittest.main()

"""Regressions for reproducible, package-preserving Go security rebuilds."""

import hashlib
import difflib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import re
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "prepare_go_rpm", REPO / "distro/build/prepare-go-rpm.py")
prepare = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)

MODULE = "example.org/project/v2"
DEPENDENCY = "golang.org/x/crypto"
ORIGINAL_SPEC = """Name: example
Version: 2.0.0
Release: %autorelease
License: BSD-3-Clause
Source0: original-source.tar.gz
Patch0: fedora-fix.patch

%description
Example package.

%prep
%autosetup -p1
printf 'original-prep-completed\\n'

%generate_buildrequires
%go_vendor_license_buildrequires

%build
%gobuild -o example ./cmd/example

%install
%go_vendor_license_install

%check
%go_vendor_license_check
%gotest ./...

%files
%license LICENSE
"""


class GoPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.build = self.root / "BUILD"
        self.project = self.build / "example-2.0.0-build" / "example-2.0.0"
        self.project.mkdir(parents=True)
        (self.project / "go.mod").write_text("module " + MODULE + "\n\ngo 1.26.0\n")
        (self.project / "go.sum").write_text("original checksums\n")
        (self.project / "vendor").mkdir()
        (self.project / "vendor/original").write_text("original dependency\n")
        self.sources = self.root / "SOURCES"
        self.sources.mkdir()

    def args(self, dependencies=None):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "schema": 1,
            "toolchain": "1.26.11",
            "dependencies": {DEPENDENCY: {"version": "v0.55.0", "advisory": "https://example.org/advisory"}},
            "packages": {"example": {"module": MODULE,
                                     "dependencies": [DEPENDENCY] if dependencies is None else dependencies,
                                     "source_review": {"version": "2.0.0", "release": "3.fc44",
                                                       "spec_sha256": hashlib.sha256(ORIGINAL_SPEC.encode()).hexdigest()}}},
        }))
        spec = self.root / "example.spec"
        spec.write_text(ORIGINAL_SPEC)
        return SimpleNamespace(manifest=manifest, package="example", spec=spec,
                               sources=self.sources, build_dir=self.build,
                               release="3.fc44", version="2.0.0",
                               record=self.root / "records/example.json")

    def graph(self, version="v0.33.0"):
        return {MODULE: {"Path": MODULE, "Main": True},
                DEPENDENCY: {"Path": DEPENDENCY, "Version": version, "Sum": "h1:original"}}

    def archive(self, members):
        destination = self.root / "overlay.tar.gz"
        with tarfile.open(destination, "w:gz") as output:
            for name, content, kind in members:
                member = tarfile.TarInfo(name)
                member.type = kind
                if kind == tarfile.REGTYPE:
                    member.size = len(content)
                    output.addfile(member, io.BytesIO(content))
                else:
                    member.linkname = content
                    output.addfile(member)
        return destination

    def backport(self):
        before, after = "package example\n// original\n", "package example\n// reviewed backport\n"
        name = "security.go"
        (self.project / name).write_bytes(before.encode())
        patch = self.root / "go-example.patch"
        payload = "".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                              fromfile="a/" + name, tofile="b/" + name))
        patch.write_bytes(payload.encode())
        return {"file": patch.name, "sha256": hashlib.sha256(payload.encode()).hexdigest(),
                "source": "https://example.org/reviewed-commit",
                "before": {name: hashlib.sha256(before.encode()).hexdigest()},
                "after": {name: hashlib.sha256(after.encode()).hexdigest()}}, before, after

    def test_spec_preserves_fedora_patches_dynamic_requirements_and_checks(self):
        patched = prepare.patch_spec(ORIGINAL_SPEC, "example", "3.fc44", "1.26.11", MODULE,
                                     "omnilaunch-example-vendor.tar.gz")
        self.assertIn("Release: 3.fc44.omnilaunch.1\n", patched)
        self.assertIn("BuildRequires: python3\n", patched)
        self.assertIn("BuildRequires: golang >= 1.26.11\n", patched)
        self.assertLess(patched.index("%autosetup -p1"), patched.index(" apply-overlay "))
        self.assertLess(patched.index("original-prep-completed"), patched.index(" apply-overlay "))
        self.assertLess(patched.index(" apply-overlay "), patched.index("%generate_buildrequires"))
        self.assertEqual(patched[patched.index("%generate_buildrequires"):],
                         ORIGINAL_SPEC[ORIGINAL_SPEC.index("%generate_buildrequires"):])

    def test_reserved_sources_follow_original_implicit_source_numbers(self):
        original = ORIGINAL_SPEC.replace(
            "Source0: original-source.tar.gz",
            "Source: original-source.tar.gz\nSource: extra-source.txt\n"
            "Source5: explicitly-numbered.txt\nSource: following-implicit.txt")
        patched = prepare.patch_spec(original, "example", "3.fc44", "1.26.11", MODULE,
                                     "omnilaunch-example-vendor.tar.gz")
        original_sources = re.findall(r"^Source\d*\s*:.*$", original, re.M)
        patched_sources = re.findall(r"^Source\d*\s*:.*$", patched, re.M)
        self.assertEqual(patched_sources[:len(original_sources)], original_sources)
        self.assertLess(patched.index("Source: following-implicit.txt"), patched.index("Source992:"))
        self.assertLess(patched.index("Source990:"), patched.index("%description"))
        self.assertIn("Release: 3.fc44.omnilaunch.1\n", patched)
        self.assertIn("%autosetup -p1\n", patched)

    @unittest.skipUnless(shutil.which("rpmspec"), "Native RPM spec parser is unavailable")
    def test_native_rpm_parser_preserves_implicit_source_expansions(self):
        original = """Name: example
Version: 2.0.0
Release: 3.fc44
Summary: Native source numbering probe
License: BSD-3-Clause
Source: original-source.tar.gz
Source: extra-source.txt
Source5: explicitly-numbered.txt
Source: following-implicit.txt

%description
Native source numbering probe.

%prep
%setup -q -n example
printf '%s\\n' '%{SOURCE0}' '%{SOURCE1}' '%{SOURCE5}' '%{SOURCE6}'

%build
printf 'build marker\\n'

%install
mkdir -p %{buildroot}/usr/share/example
echo probe > %{buildroot}/usr/share/example/probe

%check
printf 'check marker\\n'

%files
/usr/share/example/probe
"""
        spec = self.root / "native-source-order.spec"
        spec.write_text(prepare.patch_spec(original, "example", "3.fc44", "1.26.11",
                                           MODULE, "overlay.tar.gz"))
        parsed = subprocess.run(
            [shutil.which("rpmspec"), "--parse", "--define", f"_sourcedir {self.sources}", str(spec)],
            capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(parsed.returncode, 0, parsed.stderr[:2000])
        # Some RPM versions report expansion errors while still returning zero.
        self.assertNotRegex(parsed.stderr, r"(?im)^error:")
        for name in ("original-source.tar.gz", "extra-source.txt", "explicitly-numbered.txt",
                     "following-implicit.txt"):
            self.assertIn(f"'{self.sources / name}'", parsed.stdout)
        self.assertIn("printf 'check marker\\n'", parsed.stdout)

    def test_missing_main_preamble_boundary_cannot_relocate_source_headers(self):
        original = ORIGINAL_SPEC.replace("%description\n", "")
        with self.assertRaisesRegex(prepare.PreparationError, "main RPM preamble"):
            prepare.patch_spec(original, "example", "3.fc44", "1.26.11", MODULE, None)

    def test_main_description_macro_and_explicit_package_name_are_preserved(self):
        for declaration in ("%description %{common_description}", "%description -n example"):
            with self.subTest(declaration=declaration):
                original = ORIGINAL_SPEC.replace("%description", declaration)
                patched = prepare.patch_spec(original, "example", "3.fc44", "1.26.11", MODULE, None)
                self.assertLess(patched.index("Source992:"), patched.index(declaration))
                self.assertIn(declaration + "\n", patched)

    def test_stdlib_rebuild_preserves_vendor_and_has_no_overlay(self):
        args = self.args(dependencies=[])
        before = (self.project / "vendor/original").read_bytes()
        with mock.patch.object(prepare, "run_go", return_value="go version go1.26.11 linux/amd64") as go, \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()):
            record = prepare.prepare(args)
        go.assert_called_once_with(["version"], self.project)
        self.assertEqual((self.project / "vendor/original").read_bytes(), before)
        self.assertIsNone(record["vendor_overlay_sha256"])
        self.assertNotIn(" apply-overlay ", args.spec.read_text())
        self.assertIn("Source992:", args.spec.read_text())
        self.assertEqual(record["main_module"], MODULE)
        self.assertTrue(record["resolved_modules"][MODULE]["Main"])

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("patch"), "Fedora backports use GNU patch")
    def test_source_backport_is_packaged_and_replayed_after_original_prep(self):
        args = self.args(dependencies=[])
        backport, before, after = self.backport()
        manifest = json.loads(args.manifest.read_text())
        manifest["packages"]["example"]["application_patches"] = [backport]
        args.manifest.write_text(json.dumps(manifest))
        with mock.patch.object(prepare, "run_go", return_value="go version go1.26.11 linux/amd64"), \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()):
            record = prepare.prepare(args)
        self.assertEqual((self.project / "security.go").read_text(), after)
        self.assertEqual(record["application_patches"], [backport])
        self.assertIn("Source993: go-example.patch", args.spec.read_text())
        self.assertIn("BuildRequires: patch", args.spec.read_text())
        self.assertNotIn("Patch990:", args.spec.read_text())
        self.assertLess(args.spec.read_text().index("%autosetup -p1"),
                        args.spec.read_text().index(" apply-source "))
        # rpmbuild -ba runs original prep again; the included sources must replay it.
        (self.project / "security.go").write_text(before)
        prepare.apply_recorded_source(self.build, MODULE,
                                      self.sources / "omnilaunch-example-remediation.json", None)
        self.assertEqual((self.project / "security.go").read_text(), after)

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("patch"), "Fedora backports use GNU patch")
    def test_source_tag_precedes_application_backport_on_srpm_replay(self):
        backport, before, after = self.backport()
        shutil.copyfile(self.root / backport["file"], self.sources / backport["file"])
        record = self.sources / "record.json"
        record.write_text(json.dumps({"schema": 1, "main_module": MODULE, "version": "2.0.0",
                                      "source_review": {"version": "2.0.0"}, "vendor_overlay_sha256": None,
                                      "main_source_tag": {"tag": "v2.0.0"}, "application_patches": [backport]}))

        def tag(root, version):
            self.assertEqual((root / "security.go").read_text(), before)
            return {"tag": "v" + version}

        with mock.patch.object(prepare, "tag_prepared_source", side_effect=tag) as tagged:
            prepare.apply_recorded_source(self.build, MODULE, record, None)
        tagged.assert_called_once_with(self.project, "2.0.0")
        self.assertEqual((self.project / "security.go").read_text(), after)

    def test_unverified_backport_is_rejected_before_source_tag(self):
        backport, before, _ = self.backport()
        shutil.copyfile(self.root / backport["file"], self.sources / backport["file"])
        (self.sources / backport["file"]).write_bytes(b"changed payload")
        record = self.sources / "record.json"
        record.write_text(json.dumps({"schema": 1, "main_module": MODULE, "version": "2.0.0",
                                      "source_review": {"version": "2.0.0"}, "vendor_overlay_sha256": None,
                                      "main_source_tag": {"tag": "v2.0.0"}, "application_patches": [backport]}))
        with mock.patch.object(prepare, "tag_prepared_source") as tagged, \
                self.assertRaisesRegex(prepare.PreparationError, "checksum mismatch"):
            prepare.apply_recorded_source(self.build, MODULE, record, None)
        tagged.assert_not_called()
        self.assertEqual((self.project / "security.go").read_text(), before)

    def test_dependency_update_is_verified_vendored_and_reproducible_from_srpm(self):
        args = self.args()

        def go(arguments, root):
            if arguments == ["version"]:
                return "go version go1.26.11 linux/amd64"
            if arguments[:3] == ["mod", "vendor", "-o"]:
                shutil.copytree(root / "vendor", arguments[3])
            if arguments == ["mod", "vendor"]:
                (root / "vendor/original").unlink()
                (root / "vendor/patched").write_text("patched dependency\n")
                (root / "go.sum").write_text("verified checksums\n")
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=go) as command, \
                mock.patch.object(prepare, "module_graph", side_effect=[self.graph(), self.graph("v0.55.0")]):
            record = prepare.prepare(args)
        self.assertEqual([c.args[0] for c in command.call_args_list], [
            ["version"], ["mod", "vendor", "-o", mock.ANY], ["mod", "edit", "-require=" + DEPENDENCY + "@v0.55.0"], ["mod", "tidy"],
            ["mod", "verify"], ["mod", "vendor"]])
        overlay = self.sources / "omnilaunch-example-vendor.tar.gz"
        self.assertEqual(hashlib.sha256(overlay.read_bytes()).hexdigest(), record["vendor_overlay_sha256"])
        self.assertTrue((self.sources / "omnilaunch-prepare-go-rpm.py").is_file())
        self.assertEqual(record["original_vendor_audit"]["files"], 1)
        self.assertEqual(json.loads(args.record.read_text()), record)
        (self.project / "vendor/patched").unlink()
        (self.project / "vendor/original").write_text("original dependency\n")
        (self.project / "go.sum").write_text("original checksums\n")
        prepare.apply_overlay(self.build, MODULE, overlay)
        self.assertFalse((self.project / "vendor/original").exists())
        self.assertEqual((self.project / "vendor/patched").read_text(), "patched dependency\n")
        self.assertEqual((self.project / "go.sum").read_text(), "verified checksums\n")

    @unittest.skipUnless(sys.platform == "linux" and shutil.which("patch"), "Fedora backports use GNU patch")
    def test_vendor_backport_is_preserved_in_overlay_and_verified_on_srpm_replay(self):
        args = self.args(dependencies=[])
        name = DEPENDENCY + "/security.go"
        before = "package crypto\n// original parser\n"
        after = "package crypto\n// reviewed maintained parser\n"
        source = self.project / "vendor" / name
        source.parent.mkdir(parents=True)
        source.write_text(before)
        patch = self.root / "go-vendor-example.patch"
        patch.write_text("".join(difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                                     fromfile="a/" + name, tofile="b/" + name)))
        backport = {"file": patch.name, "sha256": prepare.file_digest(patch),
                    "module": DEPENDENCY, "version": "v0.33.0",
                    "before": {name: hashlib.sha256(before.encode()).hexdigest()},
                    "after": {name: hashlib.sha256(after.encode()).hexdigest()}}
        manifest = json.loads(args.manifest.read_text())
        manifest["packages"]["example"]["vendor_patches"] = [backport]
        args.manifest.write_text(json.dumps(manifest))

        def go(arguments, root):
            if arguments == ["version"]:
                return "go version go1.26.11 linux/amd64"
            if arguments[:3] == ["mod", "vendor", "-o"]:
                shutil.copytree(root / "vendor", arguments[3])
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=go), \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()):
            record = prepare.prepare(args)
        self.assertEqual(source.read_text(), after)
        self.assertEqual(record["vendor_patches"], [backport])
        self.assertIn("Source993: " + patch.name, args.spec.read_text())
        overlay = self.sources / "omnilaunch-example-vendor.tar.gz"
        record_path = self.sources / "omnilaunch-example-remediation.json"
        source.write_text(before)
        prepare.apply_recorded_source(self.build, MODULE, record_path, overlay)
        self.assertEqual(source.read_text(), after)
        # The explanatory patch is part of the SRPM audit trail as well as the
        # already patched overlay; replay must reject a changed source payload.
        (self.sources / patch.name).write_text("changed source payload\n")
        source.write_text(before)
        with self.assertRaisesRegex(prepare.PreparationError, "checksum mismatch"):
            prepare.apply_recorded_source(self.build, MODULE, record_path, overlay)
        self.assertEqual(source.read_text(), before)

    def test_vendor_backport_cannot_silently_target_a_different_module_version(self):
        args = self.args(dependencies=[])
        backport, _, _ = self.backport()
        backport.update(module=DEPENDENCY, version="v0.55.0")
        manifest = json.loads(args.manifest.read_text())
        manifest["packages"]["example"]["vendor_patches"] = [backport]
        args.manifest.write_text(json.dumps(manifest))

        def go(arguments, root):
            if arguments == ["version"]:
                return "go version go1.26.11 linux/amd64"
            if arguments[:3] == ["mod", "vendor", "-o"]:
                shutil.copytree(root / "vendor", arguments[3])
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=go), \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()), \
                self.assertRaisesRegex(prepare.PreparationError, "resolved dependency version"):
            prepare.prepare(args)
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)
        self.assertFalse((self.sources / "omnilaunch-example-vendor.tar.gz").exists())

    def test_old_toolchain_does_not_modify_spec_or_source(self):
        args = self.args()
        with mock.patch.object(prepare, "run_go", return_value="go version go1.26.9 linux/amd64"), \
                mock.patch.object(prepare, "module_graph") as graph, \
                self.assertRaisesRegex(prepare.PreparationError, "requires Go 1.26.11"):
            prepare.prepare(args)
        graph.assert_not_called()
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)
        self.assertEqual(list(self.sources.iterdir()), [])

    def test_fedora_compiler_experiment_is_accepted_and_preserved_in_provenance(self):
        args = self.args(dependencies=[])
        compiler = "go version go1.26.11-X:nodwarf5 linux/arm64"
        with mock.patch.object(prepare, "run_go", return_value=compiler), \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()):
            record = prepare.prepare(args)
        self.assertEqual(record["go_toolchain"], compiler)

    def test_prerelease_and_unreviewed_compiler_suffixes_do_not_modify_sources(self):
        args = self.args(dependencies=[])
        for version in ("1.26.11rc1", "1.26.11-rc1", "1.26.11-X:other",
                        "1.26.11-X:nodwarf5-extra", "1.26.11 trailing-text"):
            with self.subTest(version=version), \
                    mock.patch.object(prepare, "run_go", return_value="go version go" + version + " linux/amd64"), \
                    mock.patch.object(prepare, "module_graph") as graph, \
                    self.assertRaisesRegex(prepare.PreparationError, "requires Go 1.26.11"):
                prepare.prepare(args)
            graph.assert_not_called()
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)
        self.assertEqual(list(self.sources.iterdir()), [])

    def test_unreviewed_new_minor_does_not_bypass_security_patch_floor(self):
        args = self.args()
        for version in ("1.27.0", "1.27.3", "1.27.4", "1.28.0"):
            with self.subTest(version=version), \
                    mock.patch.object(prepare, "run_go", return_value="go version go" + version + " linux/amd64"), \
                    self.assertRaisesRegex(prepare.PreparationError, "reviewed 1.26 branch"):
                prepare.prepare(args)
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)
        patched = prepare.patch_spec(ORIGINAL_SPEC, "example", "3.fc44", "1.26.11", MODULE, None)
        self.assertIn("BuildRequires: golang < 1.27\n", patched)

    def test_checksum_failure_cannot_publish_a_patched_spec_or_overlay(self):
        args = self.args()

        def go(arguments, root):
            if arguments == ["version"]:
                return "go version go1.26.11 linux/amd64"
            if arguments[:3] == ["mod", "vendor", "-o"]:
                shutil.copytree(root / "vendor", arguments[3])
            if arguments == ["mod", "verify"]:
                raise prepare.PreparationError("checksum mismatch")
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=go), \
                mock.patch.object(prepare, "module_graph", side_effect=[self.graph(), self.graph("v0.55.0")]), \
                self.assertRaisesRegex(prepare.PreparationError, "checksum mismatch"):
            prepare.prepare(args)
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)
        self.assertEqual(list(self.sources.iterdir()), [])

    def test_existing_vendor_patch_is_rejected_before_security_update(self):
        args = self.args()

        def go(arguments, root):
            if arguments == ["version"]:
                return "go version go1.26.11 linux/amd64"
            if arguments[:3] == ["mod", "vendor", "-o"]:
                baseline = Path(arguments[3])
                baseline.mkdir()
                (baseline / "original").write_text("upstream without the Fedora patch\n")
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=go) as command, \
                mock.patch.object(prepare, "module_graph", return_value=self.graph()), \
                self.assertRaisesRegex(prepare.PreparationError, "explicit reviewed rebase"):
            prepare.prepare(args)
        self.assertFalse(any(call.args[0][:2] == ["mod", "edit"] for call in command.call_args_list))
        self.assertEqual((self.project / "vendor/original").read_text(), "original dependency\n")
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)

    def test_reviewed_upstream_vendor_omission_is_preserved_with_exact_checksum(self):
        omitted = "dependency/Dockerfile"
        recipe = b"FROM example.invalid/build-only\n"
        omissions = {omitted: hashlib.sha256(recipe).hexdigest()}

        def regenerate(arguments, root):
            baseline = Path(arguments[3])
            shutil.copytree(root / "vendor", baseline)
            (baseline / "dependency").mkdir()
            (baseline / omitted).write_bytes(recipe)
            return ""

        with mock.patch.object(prepare, "run_go", side_effect=regenerate):
            audit = prepare.audit_vendor(self.project, omissions)
        self.assertEqual(audit["preserved_omissions"], omissions)
        (self.project / "vendor/dependency").mkdir()
        (self.project / "vendor" / omitted).write_bytes(recipe)
        prepare.preserve_vendor_omissions(self.project, omissions)
        self.assertFalse((self.project / "vendor" / omitted).exists())
        (self.project / "vendor" / omitted).write_bytes(b"changed upstream recipe\n")
        with self.assertRaisesRegex(prepare.PreparationError, "reviewed rebase"):
            prepare.preserve_vendor_omissions(self.project, omissions)

    def test_unreviewed_spec_or_application_fix_requires_new_review(self):
        args = self.args(dependencies=[])
        args.spec.write_text(ORIGINAL_SPEC.replace("%autosetup -p1", "%autosetup -p1\nsed -i 's/security/check/' vendor/a.go"))
        with self.assertRaisesRegex(prepare.PreparationError, "new source and patch review"):
            prepare.prepare(args)
        args.spec.write_text(ORIGINAL_SPEC)
        manifest = json.loads(args.manifest.read_text())
        manifest["packages"]["example"]["source_review"]["application_files"] = {
            "security.go": hashlib.sha256(b"fixed source").hexdigest()}
        args.manifest.write_text(json.dumps(manifest))
        (self.project / "security.go").write_bytes(b"older vulnerable source")
        with self.assertRaisesRegex(prepare.PreparationError, "reviewed fix"):
            prepare.prepare(args)

    def test_higher_dependencies_are_not_downgraded(self):
        self.assertEqual(prepare.dependency_changes(self.graph("v0.56.0"), {DEPENDENCY: "v0.55.0"}), [])
        self.assertEqual(prepare.dependency_changes(self.graph("v0.55.0"), {DEPENDENCY: "v0.55.0"}), [])
        self.assertEqual(prepare.dependency_changes(self.graph("v0.55.0-rc.1"), {DEPENDENCY: "v0.55.0"}),
                         [DEPENDENCY + "@v0.55.0"])

    def test_missing_replaced_or_main_dependency_requires_review(self):
        cases = [{}, {DEPENDENCY: {"Path": DEPENDENCY, "Version": "v0.1.0", "Main": True}},
                 {DEPENDENCY: {"Path": DEPENDENCY, "Version": "v0.1.0", "Replace": {"Dir": "../local"}}}]
        for graph in cases:
            with self.subTest(graph=graph), self.assertRaises(prepare.PreparationError):
                prepare.dependency_changes(graph, {DEPENDENCY: "v0.55.0"})

    def test_main_module_cannot_be_substituted_by_an_imported_module(self):
        args = self.args()
        graph = self.graph()
        graph[MODULE].pop("Main")
        graph["example.org/other"] = {"Path": "example.org/other", "Main": True}
        with mock.patch.object(prepare, "run_go", return_value="go version go1.26.11 linux/amd64"), \
                mock.patch.object(prepare, "module_graph", return_value=graph), \
                self.assertRaisesRegex(prepare.PreparationError, "main module"):
            prepare.prepare(args)
        self.assertEqual(args.spec.read_text(), ORIGINAL_SPEC)

    def test_duplicate_prepared_module_is_rejected(self):
        duplicate = self.build / "another"
        duplicate.mkdir()
        (duplicate / "go.mod").write_text("module " + MODULE + "\n")
        with self.assertRaisesRegex(prepare.PreparationError, "found 2"):
            prepare.find_module(self.build, MODULE)

    @unittest.skipIf(os.name == "nt", "symlink creation requires Windows developer mode")
    def test_prepared_module_search_does_not_follow_links_or_vendor(self):
        (self.project / "vendor/dependency").mkdir()
        (self.project / "vendor/dependency/go.mod").write_text("module " + MODULE + "\n")
        (self.build / "alias").symlink_to(self.project, target_is_directory=True)
        self.assertEqual(prepare.find_module(self.build, MODULE), self.project)

    def test_vendor_overlay_is_deterministic(self):
        one, two = self.sources / "one.tar.gz", self.sources / "two.tar.gz"
        prepare.write_overlay(self.project, one)
        os.utime(self.project / "vendor/original", (1000, 1000))
        prepare.write_overlay(self.project, two)
        self.assertEqual(one.read_bytes(), two.read_bytes())

    def test_source_record_detects_overlay_tampering_before_replacement(self):
        overlay = self.sources / "overlay.tar.gz"
        prepare.write_overlay(self.project, overlay)
        record = self.sources / "record.json"
        record.write_text(json.dumps({"schema": 1, "main_module": MODULE, "version": "2.0.0",
                                      "source_review": {"version": "2.0.0"},
                                      "vendor_overlay_sha256": hashlib.sha256(overlay.read_bytes()).hexdigest()}))
        overlay.write_bytes(overlay.read_bytes() + b"unexpected trailing bytes")
        with self.assertRaisesRegex(prepare.PreparationError, "checksum"):
            prepare.apply_recorded_source(self.build, MODULE, record, overlay)
        self.assertTrue((self.project / "vendor/original").is_file())

    def test_verified_source_tag_preserves_dirty_revision_and_imported_version(self):
        go, git = shutil.which("go"), shutil.which("git")
        if not go or not git:
            self.skipTest("Go and Git are required for the actual compiled metadata fixture")
        probe = subprocess.run([go, "version"], capture_output=True, text=True, timeout=30)
        match = re.search(r"\bgo(\d+)\.(\d+)\.(\d+)\b", probe.stdout)
        if probe.returncode or not match or tuple(map(int, match.groups())) < (1, 24, 0):
            self.skipTest("Go 1.24 or later is required for VCS-derived main module versions")
        (self.project / "go.mod").write_text(
            "module " + MODULE + "\n\ngo 1.24.0\n"
            "require example.org/dependency v1.2.3\nreplace example.org/dependency => ./dependency\n")
        dependency = self.project / "dependency"
        dependency.mkdir()
        (dependency / "go.mod").write_text("module example.org/dependency\n\ngo 1.24.0\n")
        (dependency / "value.go").write_text("package dependency\nconst Value = 1\n")
        (self.project / "main.go").write_text(
            'package main\nimport "example.org/dependency"\nfunc main() { println(dependency.Value) }\n')
        environment = dict(os.environ, GOTOOLCHAIN="local", GOMAXPROCS="2", GOFLAGS="-mod=mod")

        def command(*arguments):
            return subprocess.check_output(arguments, cwd=self.project, env=environment,
                                           text=True, stderr=subprocess.STDOUT, timeout=180).strip()

        command(git, "init", "-q")
        command(git, "add", "go.mod", "main.go", "dependency")
        command(git, "-c", "user.name=Source test", "-c", "user.email=test@example.invalid",
                "-c", "commit.gpgSign=false", "commit", "-qm", "Verified source fixture")
        revision = command(git, "rev-parse", "HEAD")
        timestamp = command(git, "show", "-s", "--format=%cI", "HEAD")
        metadata = prepare.tag_prepared_source(self.project, "2.0.0")
        with (self.project / "main.go").open("a") as stream:
            stream.write("// Reviewed security rebuild.\n")
        binary = self.root / "metadata-fixture.exe"
        command(go, "build", "-o", str(binary), ".")
        info = command(go, "version", "-m", str(binary))
        self.assertIn("\tmod\t" + MODULE + "\tv2.0.0+dirty", info)
        self.assertIn("\tdep\texample.org/dependency\tv1.2.3", info)
        self.assertIn("vcs.revision=" + revision, info)
        self.assertIn("vcs.modified=true", info)
        self.assertEqual(metadata["packaging_revision"], revision)
        self.assertEqual(metadata["packaging_commit_time"], timestamp)
        self.assertEqual(command(git, "rev-parse", "HEAD"), revision)

    def test_source_tag_cannot_mutate_a_parent_checkout(self):
        result = SimpleNamespace(returncode=0, stdout=str(self.root), stderr="")
        with mock.patch.object(prepare.subprocess, "run", return_value=result) as run, \
                self.assertRaisesRegex(prepare.PreparationError, "outside the prepared source"):
            prepare.tag_prepared_source(self.project, "2.0.0")
        run.assert_called_once()

    def test_malicious_archive_preserves_existing_vendor_and_module(self):
        malicious = [("../escape", b"x", tarfile.REGTYPE),
                     ("vendor/link", "../../outside", tarfile.SYMTYPE),
                     ("vendor/pipe", "", tarfile.FIFOTYPE),
                     ("other.go", b"x", tarfile.REGTYPE),
                     ("/vendor/escape", b"x", tarfile.REGTYPE)]
        original_mod = (self.project / "go.mod").read_bytes()
        for bad_member in malicious:
            archive = self.archive([("go.mod", ("module " + MODULE + "\n").encode(), tarfile.REGTYPE),
                                    ("vendor", "", tarfile.DIRTYPE), bad_member])
            with self.subTest(member=bad_member[0]), self.assertRaises(prepare.PreparationError):
                prepare.apply_overlay(self.build, MODULE, archive)
            self.assertEqual((self.project / "go.mod").read_bytes(), original_mod)
            self.assertEqual((self.project / "vendor/original").read_text(), "original dependency\n")
            self.assertFalse((self.build / "escape").exists())

    def test_wrong_overlay_module_is_rejected_before_replacing_vendor(self):
        archive = self.archive([("go.mod", b"module attacker.invalid/other\n", tarfile.REGTYPE),
                                ("vendor", "", tarfile.DIRTYPE)])
        with self.assertRaisesRegex(prepare.PreparationError, "expected module"):
            prepare.apply_overlay(self.build, MODULE, archive)
        self.assertTrue((self.project / "vendor/original").is_file())

    def test_spec_with_reserved_sources_or_ambiguous_release_is_rejected(self):
        for original in (ORIGINAL_SPEC + "\nSource990: existing.tar.gz\n",
                         ORIGINAL_SPEC + "\nRelease: 4.fc44\n"):
            with self.subTest(original=original), self.assertRaises(prepare.PreparationError):
                prepare.patch_spec(original, "example", "3.fc44", "1.26.11", MODULE, "overlay.tar.gz")

    def test_go_verification_cannot_be_disabled_by_environment(self):
        result = SimpleNamespace(returncode=0, stdout="ok", stderr="")
        with mock.patch.dict(os.environ, {"GOSUMDB": "off", "GOPRIVATE": "*", "GOTOOLCHAIN": "auto"}), \
                mock.patch.object(prepare.subprocess, "run", return_value=result) as run:
            prepare.run_go(["mod", "verify"], self.project)
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["GOSUMDB"], "sum.golang.org")
        self.assertEqual(environment["GOPRIVATE"], "")
        self.assertEqual(environment["GOTOOLCHAIN"], "local")


if __name__ == "__main__":
    unittest.main()

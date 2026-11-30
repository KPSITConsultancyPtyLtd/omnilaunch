"""Regressions for authenticated source updates and effective Python security checks."""

from abc import ABC, abstractmethod
import ast
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest import mock


REPO = Path(__file__).resolve().parents[1]


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, REPO / "distro/build" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


prepare = load("prepare_python_rpm", "prepare-python-rpm.py")
checks = load("check_python_security", "check-python-security.py")
ORIGINAL = """Name: python-anyio
Version: 4.13.0
Release: 2%{?dist}
Source: original.tar.gz
Patch: original.patch
License: MIT
%description
Original package.
%package -n python3-anyio
Summary: Python3
%description -n python3-anyio
Original subpackage.
%prep
%autosetup -n anyio-%{version} -p1
tomcli original-policy
%generate_buildrequires
%pyproject_buildrequires --extras trio --dependency-groups test
%build
%pyproject_wheel
%install
%pyproject_install
%check
%pytest -Wdefault -m "not network" --verbose
%files
%license LICENSE
"""


class PythonPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.sources = self.root / "SOURCES"
        self.sources.mkdir()
        self.spec = self.root / "python-anyio.spec"
        self.spec.write_bytes(ORIGINAL.encode())
        (self.sources / "original.tar.gz").write_bytes(b"authenticated source")
        (self.sources / "original.patch").write_bytes(b"authenticated Fedora patch\n")
        self.upstream = self.archive("anyio", "4.14.2")
        self.config = {"release": "0.fc44.omnilaunch.1", "upstream": self.upstream,
                       "prepared_files": {}, "retained_patches": ["original.patch"],
                       "test_policy": "All original tests remain fatal",
                       "source_review": {
                           "version": "4.13.0", "release": "2.fc44",
                           "spec_sha256": hashlib.sha256(ORIGINAL.encode()).hexdigest(),
                           "sources": {name: {"sha256": prepare.digest(self.sources / name)}
                                       for name in ("original.tar.gz", "original.patch")}}}
        self.manifest = self.root / "manifest.json"
        self.write_manifest()
        self.args = SimpleNamespace(manifest=self.manifest, package="python-anyio", spec=self.spec,
                                    sources=self.sources, version="4.13.0", release="2.fc44",
                                    record=self.root / "evidence/record.json")

    def write_manifest(self):
        self.manifest.write_bytes(json.dumps({"schema": 1, "packages": {"python-anyio": self.config}}).encode())

    def archive(self, name, version, extra=None):
        root = name + "-" + version
        path = self.sources / (root + ".tar.gz")
        with tarfile.open(path, "w:gz") as archive:
            content = f"Name: {name}\nVersion: {version}\n".encode()
            member = tarfile.TarInfo(root + "/PKG-INFO")
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
            for member in extra or []:
                archive.addfile(member)
        return {"filename": path.name, "root": root, "distribution": name, "version": version,
                "url": "https://files.pythonhosted.org/packages/fixture/" + path.name,
                "size": path.stat().st_size, "sha256": prepare.digest(path)}

    def test_preserves_original_policy_and_replay_verifies_exact_sources(self):
        record = prepare.prepare(self.args)
        text = self.spec.read_text()
        self.assertIn("Version:        4.14.2", text)
        self.assertIn("Release:        0.fc44.omnilaunch.1", text)
        self.assertIn("Patch: original.patch", text)
        self.assertIn("tomcli original-policy", text)
        self.assertIn("%pyproject_buildrequires --extras trio --dependency-groups test", text)
        self.assertIn('%pytest -Wdefault -m "not network" --verbose', text)
        self.assertEqual(text.count("Source990:"), 1)
        self.assertLess(text.index("verify-sources"), text.index("%autosetup"))
        self.assertLess(text.index("verify-prepared"), text.index("tomcli original-policy"))
        self.assertLess(text.index("--minimum-version 4.14.2"), text.index("%files"))
        prepare.verify_sources(record, self.sources)
        (self.sources / "original.patch").write_bytes(b"tampered after SRPM preparation")
        with self.assertRaisesRegex(prepare.PreparationError, "checksum"):
            prepare.verify_sources(record, self.sources)

    def test_unreviewed_spec_is_rejected_before_download_or_mutation(self):
        changed = ORIGINAL + "# different upstream policy\n"
        self.spec.write_bytes(changed.encode())
        with mock.patch.object(prepare, "download") as download:
            with self.assertRaisesRegex(prepare.PreparationError, "checksum"):
                prepare.prepare(self.args)
        download.assert_not_called()
        self.assertEqual(self.spec.read_bytes(), changed.encode())

    def test_changed_fedora_patch_is_rejected_before_any_source_executes(self):
        (self.sources / "original.patch").write_bytes(b"unreviewed patch")
        with mock.patch.object(prepare.subprocess, "run") as run:
            with self.assertRaisesRegex(prepare.PreparationError, "checksum"):
                prepare.prepare(self.args)
        run.assert_not_called()
        self.assertEqual(self.spec.read_bytes(), ORIGINAL.encode())

    def test_wrong_new_source_hash_leaves_the_original_spec_intact(self):
        self.config["upstream"]["sha256"] = "0" * 64
        self.write_manifest()
        with self.assertRaisesRegex(prepare.PreparationError, "checksum"):
            prepare.prepare(self.args)
        self.assertEqual(self.spec.read_bytes(), ORIGINAL.encode())
        self.assertFalse(self.args.record.exists())

    def test_version_argument_cannot_reuse_review_for_another_fedora_build(self):
        self.args.version = "4.13.1"
        with self.assertRaisesRegex(prepare.PreparationError, "new review"):
            prepare.prepare(self.args)

    def test_archive_cannot_claim_different_distribution_version(self):
        source = dict(self.upstream, version="4.14.3")
        with self.assertRaisesRegex(prepare.PreparationError, "metadata mismatch"):
            prepare.verify_archive(self.sources / source["filename"], source)

    def test_link_traversal_special_files_and_aliases_are_rejected(self):
        cases = [("anyio-4.14.2/../../outside", tarfile.DIRTYPE),
                 ("anyio-4.14.2/link", tarfile.SYMTYPE),
                 ("anyio-4.14.2/hardlink", tarfile.LNKTYPE),
                 ("anyio-4.14.2/pipe", tarfile.FIFOTYPE),
                 ("anyio-4.14.2/./PKG-INFO", tarfile.REGTYPE)]
        for name, kind in cases:
            with self.subTest(name=name):
                member = tarfile.TarInfo(name)
                member.type = kind
                member.linkname = "../../outside"
                source = self.archive("anyio", "4.14.2", [member])
                with self.assertRaisesRegex(prepare.PreparationError, "Unsafe"):
                    prepare.verify_archive(self.sources / source["filename"], source)
        self.assertFalse((self.root / "outside").exists())

    def test_download_policy_rejects_downgrade_and_credentials(self):
        for url in ("http://files.pythonhosted.org/source.tar.gz",
                    "https://user:password@files.pythonhosted.org/source.tar.gz",
                    "https://unreviewed.example/source.tar.gz"):
            with self.subTest(url=url), mock.patch.object(prepare.subprocess, "run") as run:
                with self.assertRaisesRegex(prepare.PreparationError, "source URL"):
                    prepare.download(dict(self.upstream, url=url), self.sources)
                run.assert_not_called()

    def test_pinned_test_tool_preserves_pytest_arguments_and_fedora_environment(self):
        tool = self.root / "tools/pytest-9.0.3/src/pytest"
        tool.mkdir(parents=True)
        (tool / "__init__.py").write_bytes(b"__version__ = '9.0.3'\n")
        record = {"test_tool": {"root": "pytest-9.0.3", "files": {}}}
        with mock.patch.dict(os.environ, {"PYTHONPATH": "/rpm/buildroot/site-packages"}), \
                mock.patch.object(prepare.os, "execve") as execute:
            prepare.run_pytest(record, self.root / "tools", ["-m", "not network", "--verbose"])
        _, arguments, environment = execute.call_args.args
        self.assertEqual(arguments[1:], ["-m", "pytest", "-m", "not network", "--verbose"])
        self.assertTrue(environment["PYTHONPATH"].endswith(os.pathsep + "/rpm/buildroot/site-packages"))
        self.assertTrue(environment["PYTHONPATH"].startswith(str(tool.parent.resolve())))

    def test_real_pillow_review_retires_only_proven_included_fixes(self):
        manifest = json.loads((REPO / "distro/build/python-remediation.json").read_text())
        pillow = manifest["packages"]["python-pillow"]
        self.assertEqual(len(pillow["retired_patches"]), 4)
        for patch in pillow["retired_patches"]:
            self.assertEqual(patch["merge_base"], patch["fix"])
            self.assertEqual(patch["behind_by"], 0)
            self.assertEqual(patch["version_tag"], pillow["upstream"]["version"])
        text = ORIGINAL.replace("Patch: original.patch", "Patch0: pillow_mingw.patch\n" + "\n".join(
            f"Patch{i}: {patch['file']}" for i, patch in enumerate(pillow["retired_patches"], 1)))
        text = text.replace('%pytest -Wdefault -m "not network" --verbose',
                            '%ifnarch s390x\n%pytest -v -k "not test_qt_image_qapplication" || :\n%else\n'
                            '%pytest -v -k "not test_qt_image_qapplication" || :\n%endif')
        updated = prepare.patch_spec(text, "python-pillow", pillow)
        self.assertNotIn("|| :", updated)
        self.assertIn("Patch0:         python-pillow-mingw.patch", updated)
        self.assertIn("License:        MIT-CMU", updated)
        self.assertEqual(updated.count('%pytest -v -k "not test_qt_image_qapplication"'), 2)
        self.assertIn("%global __pytest", updated)

    @unittest.skipUnless(shutil.which("git"), "Replaying the reviewed Fedora patch requires Git")
    def test_real_pillow_build_options_initialize_for_native_and_mingw(self):
        manifest = json.loads((REPO / "distro/build/python-remediation.json").read_text())
        review = manifest["packages"]["python-pillow"]["rebased_patches"][0]
        source = REPO / "tests/fixtures/pillow-build/setup.py"
        self.assertEqual(prepare.digest(source), review["files"]["setup.py"]["before"])
        patched = self.root / "setup.py"
        patched.write_bytes(source.read_bytes())
        patch = REPO / "distro/build" / review["file"]
        self.assertEqual(prepare.digest(patch), review["sha256"])
        # Exercise every setup.py hunk; the full source replay also checks the C header.
        setup_patch = patch.read_bytes().split(b"--- a/src/libImaging/ImPlatform.h\n")[0]
        # Keep reviewed LF bytes regardless of the host's Git newline settings;
        # binary stdin also avoids native/Cygwin Windows path translation.
        applied = subprocess.run([shutil.which("git"), "-c", "core.autocrlf=false",
                                  "-c", "core.eol=lf", "apply", "--no-index",
                                  "--whitespace=nowarn", "-"], input=setup_patch,
                                 cwd=self.root, check=False, capture_output=True)
        self.assertEqual(applied.returncode, 0,
                         "Git could not apply the reviewed Pillow patch:\n"
                         + applied.stdout.decode("utf-8", errors="replace")[-4000:]
                         + applied.stderr.decode("utf-8", errors="replace")[-4000:])
        self.assertEqual(prepare.digest(patched), review["files"]["setup.py"]["after"])

        tree = ast.parse(patched.read_text())
        first_function = next(index for index, node in enumerate(tree.body)
                              if isinstance(node, ast.FunctionDef) and node.name == "get_version")
        # Run upstream configuration and the real build_ext class without invoking
        # packaging or compiling an extension during the portable unit suite.
        prefix = [node for node in tree.body[:first_function]
                  if not (isinstance(node, ast.ImportFrom) and node.module
                          and node.module.startswith("setuptools"))]
        build_class = next(node for node in tree.body
                           if isinstance(node, ast.ClassDef) and node.name == "pil_build_ext")
        code = compile(ast.Module(body=prefix + [build_class], type_ignores=[]), str(patched), "exec")

        class BuildExtBase:
            user_options = []

            def initialize_options(self):
                self.parallel = None
                self.debug = False

        for compiler in ("gcc", "i686-w64-mingw32-gcc", "x86_64-w64-mingw32-gcc"):
            for parallel in (None, "4"):
                with self.subTest(compiler=compiler, parallel=parallel):
                    helpers = ModuleType("pybind11.setup_helpers")
                    helpers.ParallelCompile = mock.Mock()
                    arguments = ["setup.py"]
                    if parallel:
                        arguments.append("--pillow-configuration=parallel=" + parallel)
                    namespace = {"build_ext": BuildExtBase}
                    with mock.patch.dict(os.environ, {"CC": compiler}), \
                            mock.patch.object(sys, "argv", arguments), \
                            mock.patch.dict(sys.modules, {"pybind11": ModuleType("pybind11"),
                                                          "pybind11.setup_helpers": helpers}):
                        exec(code, namespace)
                        command = namespace["pil_build_ext"]()
                        command.initialize_options()
                    self.assertEqual(command.parallel, int(parallel) if parallel else None)
                    self.assertEqual(namespace["PLATFORM_MINGW"], "mingw32" in compiler)
                    if "mingw32" in compiler:
                        helpers.ParallelCompile.assert_not_called()
                    else:
                        helpers.ParallelCompile.assert_called_once_with(
                            "MAX_CONCURRENCY", int(parallel or "0"))
                        helpers.ParallelCompile.return_value.install.assert_called_once_with()


class PythonSecurityChecks(unittest.TestCase):
    def certifi_bundle(self, content):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        module = root / "certifi/__init__.py"
        module.parent.mkdir()
        module.write_bytes(b"pass\n")
        bundle = root / "system-ca.pem"
        bundle.write_bytes(content)
        fake = SimpleNamespace(__file__=str(module), where=lambda: str(bundle),
                               contents=lambda: bundle.read_text(encoding="utf-8"))
        return bundle, fake

    def test_pillow_probe_uses_concrete_decoder_and_detects_stale_frame_storage(self):
        class AbstractImageFile(ABC):
            def __init__(self, stream):
                self._im = None
                self._open()

            @abstractmethod
            def _open(self):
                pass

            def load_prepare(self):
                if self._im is None:
                    self._im = SimpleNamespace(mode=self._mode, size=self._size)

            def seek(self, frame):
                self._im = None

        checks.check_pillow_frame_storage(SimpleNamespace(ImageFile=AbstractImageFile))
        # The old vulnerable behavior retained the previous frame's native buffer.
        with mock.patch.object(AbstractImageFile, "seek", lambda self, frame: None):
            with self.assertRaisesRegex(checks.SecurityCheckError, "incompatible native image storage"):
                checks.check_pillow_frame_storage(SimpleNamespace(ImageFile=AbstractImageFile))

    def test_versions_reject_prereleases_and_accept_newer_vendor_updates(self):
        self.assertGreater(checks.stable_version("4.14.3"), checks.stable_version("4.14.2"))
        self.assertEqual(checks.stable_version("2026.01.04"), checks.stable_version("2026.1.4"))
        for version in ("4.14.2rc1", "4.14.2+local", "4.14.2\n", "unknown"):
            with self.subTest(version=version), self.assertRaises(checks.SecurityCheckError):
                checks.stable_version(version)

    def test_buildroot_check_rejects_host_module_and_host_version_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            buildroot = root / "BUILDROOT"
            buildroot.mkdir()
            module_path = root / "host.py"
            module_path.write_bytes(b"pass\n")
            with self.assertRaisesRegex(checks.SecurityCheckError, "outside"):
                checks.check_origin(SimpleNamespace(__file__=str(module_path)), buildroot)
            installed = buildroot / "pkg.py"
            installed.write_bytes(b"pass\n")
            distribution = SimpleNamespace(locate_file=lambda _: root)
            with self.assertRaisesRegex(checks.SecurityCheckError, "metadata"):
                checks.check_origin(SimpleNamespace(__file__=str(installed)), buildroot, distribution)

    def test_empty_ca_bundle_cannot_pass_the_revocation_check(self):
        with self.assertRaisesRegex(checks.SecurityCheckError, "empty or malformed"):
            checks.bundle_fingerprints(ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
        oversized = mock.Mock(spec=ssl.SSLContext)
        oversized.get_ca_certs.return_value = [b"certificate"] * 10_001
        with self.assertRaisesRegex(checks.SecurityCheckError, "empty or malformed"):
            checks.bundle_fingerprints(oversized)
        oversized.get_ca_certs.assert_called_once_with(binary_form=True)

    def test_certifi_accepts_utf8_comments_and_preserves_exact_contents(self):
        # Public ISRG Root X1 copied from the pinned Certifi2026.10.19 source.
        certificate = (REPO / "tests/fixtures/isrg-root-x1.pem").read_text()
        self.assertEqual(hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest(),
                         "96bcec06264976f37460779acf28c5a7cfe8a3c0aae11a8ffcee05c0bddf08c6")
        for label in ("CERTIFICATE", "TRUSTED CERTIFICATE"):
            pem = certificate.replace("BEGIN CERTIFICATE", "BEGIN " + label).replace(
                "END CERTIFICATE", "END " + label)
            for newline in ("\n", "\r\n"):
                with self.subTest(label=label, newline=newline):
                    content = ("# Trusted CA — Łódź\n" + pem).replace("\n", newline).encode("utf-8")
                    bundle, fake = self.certifi_bundle(content)
                    with mock.patch.dict("sys.modules", {"certifi": fake}), \
                            mock.patch.object(checks, "SYSTEM_BUNDLE", bundle):
                        result = checks.check_certifi()
                        self.assertEqual(result["certificates"], 1)
                        self.assertTrue(result["revoked_emsign_roots_absent"])
                        with mock.patch.object(fake, "contents", return_value="# Different comment\n" + pem):
                            with self.assertRaisesRegex(checks.SecurityCheckError, "contents differ"):
                                checks.check_certifi()

    def test_mixed_trusted_pem_cannot_hide_revoked_ca_from_openssl_fingerprints(self):
        valid = (REPO / "tests/fixtures/isrg-root-x1.pem").read_text()
        revoked = (REPO / "tests/fixtures/revoked-emsign-g3.pem").read_text()
        trusted = revoked.replace("BEGIN CERTIFICATE", "BEGIN TRUSTED CERTIFICATE").replace(
            "END CERTIFICATE", "END TRUSTED CERTIFICATE")
        bundle, fake = self.certifi_bundle((valid + "\n# Revoked CA — Łódź\n" + trusted).encode("utf-8"))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations(cafile=str(bundle))
        loaded = {hashlib.sha256(der).hexdigest() for der in context.get_ca_certs(binary_form=True)}
        self.assertEqual(len(loaded), 2)
        self.assertIn(hashlib.sha256(ssl.PEM_cert_to_DER_cert(revoked)).hexdigest(), loaded)
        with mock.patch.dict("sys.modules", {"certifi": fake}), mock.patch.object(checks, "SYSTEM_BUNDLE", bundle):
            with self.assertRaisesRegex(checks.SecurityCheckError, "Revoked roots"):
                checks.check_certifi()

    def test_unicode_inside_certificate_data_cannot_be_skipped(self):
        valid = (REPO / "tests/fixtures/isrg-root-x1.pem").read_text()
        revoked = (REPO / "tests/fixtures/revoked-emsign-g3.pem").read_text()
        position = revoked.index("\n") + 17
        for character in ("\u00a0", "\u200b"):
            with self.subTest(character=character):
                corrupted = revoked[:position] + character + revoked[position:]
                bundle, fake = self.certifi_bundle((valid + "\n" + corrupted).encode("utf-8"))
                with mock.patch.dict("sys.modules", {"certifi": fake}), \
                        mock.patch.object(checks, "SYSTEM_BUNDLE", bundle):
                    with self.assertRaisesRegex(checks.SecurityCheckError, "empty or malformed"):
                        checks.check_certifi()

    def test_certifi_rejects_malformed_utf8_before_reading_package_contents(self):
        bundle, fake = self.certifi_bundle(b"# Invalid UTF-8: \xff\n")
        with mock.patch.dict("sys.modules", {"certifi": fake}), \
                mock.patch.object(checks, "SYSTEM_BUNDLE", bundle), \
                mock.patch.object(fake, "contents") as contents:
            with self.assertRaisesRegex(checks.SecurityCheckError, "not valid UTF-8"):
                checks.check_certifi()
        contents.assert_not_called()

    def test_certifi_bundle_limit_counts_utf8_bytes_before_decoding(self):
        content = ("# " + "Ł" * 513).encode("utf-8")
        self.assertLess(len(content.decode("utf-8")), 1024)
        bundle, fake = self.certifi_bundle(content)
        with mock.patch.dict("sys.modules", {"certifi": fake}), \
                mock.patch.object(checks, "SYSTEM_BUNDLE", bundle), \
                mock.patch.object(checks, "MAX_BUNDLE_BYTES", 1024), \
                mock.patch.object(fake, "contents") as contents:
            with self.assertRaisesRegex(checks.SecurityCheckError, "permitted size"):
                checks.check_certifi()
        contents.assert_not_called()

    def test_known_compromised_ca_is_rejected_in_effective_bundle(self):
        certificate = (REPO / "tests/fixtures/revoked-emsign-g3.pem").read_text()
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate)).hexdigest()
        self.assertIn(fingerprint, checks.REVOKED_ROOTS)
        bundle, fake = self.certifi_bundle(("# Revoked CA — Łódź\n" + certificate).encode("utf-8"))
        with mock.patch.dict("sys.modules", {"certifi": fake}), mock.patch.object(checks, "SYSTEM_BUNDLE", bundle):
            with self.assertRaisesRegex(checks.SecurityCheckError, "Revoked roots"):
                checks.check_certifi()


if __name__ == "__main__":
    unittest.main()

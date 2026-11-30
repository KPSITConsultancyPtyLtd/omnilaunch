"""Behavioral guards for source authentication, build failures and RPM upgrade selection."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
MODULE_SPEC = importlib.util.spec_from_file_location("go_rpm_build", ROOT / "distro/build/rebuild-go-packages.py")
build = importlib.util.module_from_spec(MODULE_SPEC)
MODULE_SPEC.loader.exec_module(build)


class GoRpmSourceTests(unittest.TestCase):
    def test_vulnerable_newer_minor_compiler_is_not_accepted_by_numeric_floor(self):
        build.validate_compiler("go1.26.11")
        build.validate_compiler("go1.26.12")
        for version in ("go1.26.10", "go1.27.3", "go1.27.4", "go1.28.0", "go1.26rc2"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                build.validate_compiler(version)

    def test_authenticated_fedora_experiment_suffix_preserves_the_compiler_floor(self):
        build.validate_compiler("go1.26.11-X:nodwarf5")
        build.validate_compiler("go1.26.12-X:nodwarf5")
        for version in ("go1.26.10-X:nodwarf5", "go1.27.3-X:nodwarf5", "go1.27.4-X:nodwarf5",
                        "go1.26.11rc1-X:nodwarf5", "go1.26rc2-X:nodwarf5", "go1.26.11-X:unknown",
                        "go1.26.11-X:nodwarf5,unknown", "go1.26.11-X:nodwarf5 trailing",
                        "go1.26.11-X:nodwarf5\n"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                build.validate_compiler(version)


@unittest.skipUnless(sys.platform.startswith("linux") and getattr(os, "geteuid", lambda: 0)() != 0,
                     "kernel resource-limit probe requires an ordinary Linux test user")
class GoRpmBuildEnvironmentTests(unittest.TestCase):
    def probe(self, soft, hard, *, uid=None):
        code = ("import resource\n"
                f"resource.setrlimit(resource.RLIMIT_NOFILE, ({soft}, {hard}))\n"
                + build.BUILD_USER_PROBE)
        return subprocess.run([sys.executable, "-c", code,
                               str(os.geteuid() if uid is None else uid), str(os.getegid())],
                              capture_output=True, text=True, timeout=10)

    def test_unprivileged_builder_can_raise_runuser_soft_limit_with_sufficient_hard_limit(self):
        result = self.probe(1024, 4096)
        self.assertEqual(result.returncode, 0, result.stderr)
        evidence = json.loads(result.stdout)
        self.assertEqual(evidence["uid"], os.geteuid())
        self.assertEqual(evidence["gid"], os.getegid())
        self.assertEqual(evidence["nofile_before"], [1024, 4096])
        self.assertEqual(evidence["nofile_verified"], [4096, 4096])
        self.assertEqual(evidence["test_tmpdir"], "/tmp")
        self.assertTrue(evidence["test_filesystem"])
        self.assertEqual(evidence["whiteout_flags_verified"], [4, 5])

    def test_inherited_hard_1024_fails_before_a_package_build(self):
        result = self.probe(1024, 1024)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("hard RLIMIT_NOFILE >= 4096", result.stderr)
        self.assertIn("soft=1024, hard=1024", result.stderr)

    def test_wrong_builder_identity_is_rejected(self):
        result = self.probe(1024, 1024, uid=os.geteuid() + 1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unprivileged builder", result.stderr)


class GoRpmSourceIntegrityTests(unittest.TestCase):

    def test_source_pins_require_exact_fedora_signed_locations(self):
        manifest = build.read_sources(ROOT / "distro/build/go-srpm-sources.json")
        for change in (
            lambda data: data["packages"][0].update(url=data["packages"][0]["url"].replace("https:", "http:")),
            lambda data: data["packages"][0].update(url=data["packages"][0]["url"].replace("kojipkgs.fedoraproject.org", "example.com")),
            lambda data: data["packages"][0].update(sha256=""),
            lambda data: data["packages"][0].update(size=0),
            lambda data: data["packages"][0].update(size=2**40),
            lambda data: data["packages"].pop(),
            lambda data: data.update(fedora_key_fingerprint="0" * 40),
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                data = copy.deepcopy(manifest)
                change(data)
                path = Path(temporary) / "manifest.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    build.read_sources(path)

    def test_only_valid_signed_rpms_pass_signature_output_check(self):
        self.assertTrue(build.signature_ok("Header V4 RSA/SHA256 Signature, key ID 6d9f90a6: OK\nPayload SHA256 digest: OK"))
        for output in ("Header SHA256 digest: OK\nPayload SHA256 digest: OK", "Signature, key ID 6d9f90a6: NOKEY",
                       "Signature: BAD\nPayload digest: OK", "Signature: OK\nHeader digest: NOT OK"):
            with self.subTest(output=output):
                self.assertFalse(build.signature_ok(output))

    def test_python_source_pins_require_reviewed_upstream_version_and_release(self):
        manifest = build.read_sources(ROOT / "distro/build/python-srpm-sources.json", ecosystem="python")
        self.assertEqual({source["name"] for source in manifest["packages"]}, set(build.PYTHON_BUILDS))
        for change in (
            lambda data: data["packages"][0]["build"].update(version="99.0"),
            lambda data: data["packages"][0]["build"].update(release="2.fc44"),
            lambda data: data["packages"][0]["build"].update(primary="unrelated-package"),
            lambda data: data["packages"][0].update(url=data["packages"][0]["url"].replace("/data/signed/6d9f90a6", "")),
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                data = copy.deepcopy(manifest)
                change(data)
                path = Path(temporary) / "manifest.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(ValueError):
                    build.read_sources(path, ecosystem="python")

    def test_source_metadata_must_match_authenticated_pin(self):
        expected = build.read_sources(ROOT / "distro/build/go-srpm-sources.json")["packages"][0]
        actual = {**expected, "source": "1"}
        build.verify_source_metadata(actual, expected)
        for change in ({"epoch": "100"}, {"version": "99"}, {"source": "(none)"}, {"name": "different"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                build.verify_source_metadata({**actual, **change}, expected)

    def test_failed_source_signature_never_reaches_rpm_metadata(self):
        package = build.read_sources(ROOT / "distro/build/go-srpm-sources.json")["packages"][0]
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "source.rpm"
            with source.open("wb") as stream:
                stream.truncate(package["size"])
            with patch.object(build, "run", side_effect=[subprocess.CompletedProcess([], 0),
                                                   subprocess.CalledProcessError(1, ["rpmkeys"])]), \
                    patch.object(build, "digest", return_value=package["sha256"]), \
                    patch.object(build, "rpm_metadata") as metadata:
                with self.assertRaises(subprocess.CalledProcessError):
                    build.download_source(package, source, Path("isolated-keyring"))
                metadata.assert_not_called()


class GoRpmBuildTests(unittest.TestCase):
    def test_dynamic_buildrequires_are_installed_and_original_check_build_retries(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "SRPMS").mkdir()
            spec = root / "package.spec"
            attempts = []

            def attempt(argv, **kwargs):
                attempts.append(argv)
                if len(attempts) == 1:
                    (root / "SRPMS/package.buildreqs.nosrc.rpm").touch()
                    return subprocess.CompletedProcess(argv, 11)
                return subprocess.CompletedProcess(argv, 0)

            with patch.object(build, "run", side_effect=attempt), patch.object(build, "build_dependencies") as deps:
                build.rpm_build(spec, root, root, retain_sources=True)
            self.assertEqual(len(attempts), 2)
            self.assertTrue(all("-ba" in command and "--noclean" in command and "--nocheck" not in command
                                for command in attempts))
            deps.assert_called_once_with(root / "SRPMS/package.buildreqs.nosrc.rpm", root, source_rpm=True)

    def test_retained_engine_sources_remain_available_after_successful_packaging(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "SRPMS").mkdir()
            source = root / "BUILD/engine/go.mod"
            source.parent.mkdir(parents=True)
            source.write_text("module example.org/engine\n")
            check_marker = root / "upstream-check-passed"

            def package(argv, **kwargs):
                self.assertIn("-ba", argv)
                self.assertNotIn("--nocheck", argv)
                self.assertTrue(kwargs["user"])
                check_marker.touch()
                # Model RPM 6's observed implicit rmbuild after successful checks.
                if "--noclean" not in argv:
                    shutil.rmtree(root / "BUILD")
                return subprocess.CompletedProcess(argv, 0)

            with patch.object(build, "run", side_effect=package):
                build.rpm_build(root / "engine.spec", root, root, retain_sources=True)
            self.assertTrue(check_marker.exists())
            self.assertEqual(source.read_text(), "module example.org/engine\n")

    def test_packages_without_dependency_evidence_keep_rpm_cleanup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "SRPMS").mkdir()
            with patch.object(build, "run", return_value=subprocess.CompletedProcess([], 0)) as execute:
                build.rpm_build(root / "other.spec", root, root)
            self.assertNotIn("--noclean", execute.call_args.args[0])

    def test_upstream_check_failure_is_not_retried_or_suppressed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "SRPMS").mkdir()
            with patch.object(build, "run", return_value=subprocess.CompletedProcess([], 1)) as run, \
                    patch.object(build, "build_dependencies") as deps, self.assertRaisesRegex(RuntimeError, "build/check failed"):
                build.rpm_build(root / "package.spec", root, root, retain_sources=True)
            self.assertEqual(run.call_count, 1)
            deps.assert_not_called()


class GoRpmSmokeTests(unittest.TestCase):
    def test_toolbox_uses_the_native_loader_for_the_installed_elf(self):
        for architecture, loader in (("x86_64", "/lib64/ld-linux-x86-64.so.2"),
                                     ("aarch64", "/lib/ld-linux-aarch64.so.1")):
            with self.subTest(architecture=architecture), \
                    patch.object(build.platform, "machine", return_value=architecture), \
                    patch.object(build, "run") as execute:
                build.smoke_package("toolbox", ["--version"])
                execute.assert_called_once_with([loader, "/usr/bin/toolbox", "--version"])

    def test_loader_failure_stops_the_install_smoke(self):
        error = subprocess.CalledProcessError(17, ["loader", "/usr/bin/toolbox", "--version"])
        with patch.object(build.platform, "machine", return_value="x86_64"), \
                patch.object(build, "run", side_effect=error), \
                self.assertRaises(subprocess.CalledProcessError) as raised:
            build.smoke_package("toolbox", ["--version"])
        self.assertIs(raised.exception, error)

    def test_unknown_toolbox_architecture_cannot_guess_a_loader(self):
        with patch.object(build.platform, "machine", return_value="unreviewed"), \
                patch.object(build, "run") as execute, \
                self.assertRaisesRegex(ValueError, "Unreviewed Toolbox"):
            build.smoke_package("toolbox", ["--version"])
        execute.assert_not_called()

    def test_other_installed_packages_keep_their_original_smoke(self):
        with patch.object(build, "run") as execute:
            build.smoke_package("podman", ["--version"])
        execute.assert_called_once_with(["podman", "--version"])


class GoRpmInstallTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "rpms").mkdir()
        sources = (build.read_sources(ROOT / "distro/build/go-srpm-sources.json")["packages"]
                   + build.read_sources(ROOT / "distro/build/python-srpm-sources.json", ecosystem="python")["packages"])
        self.provenance = {"schema": 1, "fedora": 44, "packages": []}
        self.metadata = {}
        for source in sources:
            expected = build.expected_build(source)
            release = expected["release"]
            filename = f'{expected["primary"]}-{expected["version"]}-{release}.x86_64.rpm'
            path = self.root / "rpms" / filename
            path.write_bytes(b"independently checked package payload " + source["name"].encode())
            metadata = {"name": expected["primary"], "epoch": source["epoch"], "version": expected["version"]}
            metadata.update(release=release, arch="x86_64", source="(none)",
                            sourcerpm=f'{source["name"]}-{expected["version"]}-{release}.src.rpm')
            self.metadata[filename] = metadata
            self.provenance["packages"].append({"source": source, "rpms": [
                {**metadata, "filename": filename, "sha256": build.digest(path)}]})

    def select(self, version_result):
        with patch.object(build, "rpm_metadata", side_effect=lambda path: self.metadata[path.name]), \
                patch.object(build, "run", return_value=version_result):
            # Return positive when candidate should replace the installed package, mirroring
            # the package manager callback boundary; real RPM ordering is exercised in Fedora.
            return build.select_rpms(self.root, self.provenance, self.comparison)

    def test_newer_official_rpm_is_not_downgraded(self):
        self.comparison = lambda candidate, current: -1
        result = self.select(subprocess.CompletedProcess([], 0, stdout="0\t99.0\t1.fc44\n"))
        self.assertEqual(result, [])

    def test_reviewed_rebuild_upgrades_older_installed_package(self):
        self.comparison = lambda candidate, current: 1
        result = self.select(subprocess.CompletedProcess([], 0, stdout="0\t0.1\t1.fc44\n"))
        self.assertEqual({binary["name"] for _, binary in result},
                         build.GO_PACKAGES | {item["primary"] for item in build.PYTHON_BUILDS.values()})

    def test_python_upgrade_comparison_uses_new_version_and_yields_to_official_release(self):
        comparisons = []

        def compare(candidate, installed):
            comparisons.append((candidate, installed))
            # An official release 1 of the identical upstream version supersedes
            # our release 0; the actual ordering callback is RPM's labelCompare.
            if candidate[1] == "13.0.0":
                self.assertEqual(candidate, ("0", "13.0.0", "0.fc44.omnilaunch.1"))
                self.assertEqual(installed, ("0", "13.0.0", "1.fc44"))
            return -1

        self.comparison = compare
        self.assertEqual(self.select(subprocess.CompletedProcess([], 0, stdout="0\t13.0.0\t1.fc44\n")), [])
        self.assertTrue(any(candidate[1] == "13.0.0" for candidate, _ in comparisons))

    def test_packages_not_installed_are_not_added(self):
        self.comparison = lambda candidate, current: 1
        self.assertEqual(self.select(subprocess.CompletedProcess([], 1, stdout="not installed")), [])

    def test_modified_rpm_is_rejected_before_transaction_selection(self):
        self.comparison = lambda candidate, current: 1
        first = self.provenance["packages"][0]["rpms"][0]
        (self.root / "rpms" / first["filename"]).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            self.select(subprocess.CompletedProcess([], 0, stdout="0\t0.1\t1.fc44\n"))

    def test_changed_source_identity_or_missing_primary_is_rejected(self):
        self.comparison = lambda candidate, current: 1
        self.provenance["packages"][0]["rpms"][0]["sourcerpm"] = "different.src.rpm"
        with self.assertRaisesRegex(ValueError, "reviewed Fedora source"):
            self.select(subprocess.CompletedProcess([], 0, stdout="0\t0.1\t1.fc44\n"))
        self.provenance["packages"][0]["rpms"] = []
        with self.assertRaisesRegex(ValueError, "primary package"):
            self.select(subprocess.CompletedProcess([], 0, stdout="0\t0.1\t1.fc44\n"))


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires a POSIX shell")
class GoRpmPipelineTests(unittest.TestCase):
    def pipeline(self, mode):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        work = root / "work"
        (work / "tmp").mkdir(parents=True)
        script = root / "build-rpms.sh"
        # A real character device satisfies the host precondition without claiming that this
        # test exercises FUSE. Only Podman orchestration/failure handling is mocked here.
        script.write_text((ROOT / "distro/ci/build-rpms.sh").read_text().replace("/dev/fuse", "/dev/null"))
        fake_bin = root / "bin"
        fake_bin.mkdir()
        sudo = fake_bin / "sudo"
        sudo.write_text("""#!/usr/bin/env python3
import json, os
from pathlib import Path
import shutil, sys
args = sys.argv[1:]
if args and args[0].startswith('TMPDIR='):
    args.pop(0)
with open(os.environ['RPM_PIPELINE_LOG'], 'a') as stream:
    stream.write(json.dumps(args) + '\\n')
if args[:2] == ['podman', 'build']:
    temporary = Path(args[args.index('--volume') + 1].split(':', 1)[0])
    (temporary / 'temporary-build-file').write_text('private test data')
    if os.environ['RPM_PIPELINE_MODE'] == 'build_failure':
        print('upstream package check failed')
        sys.exit(7)
    Path(args[args.index('--iidfile') + 1]).write_text('sha256:' + 'a' * 64)
    sys.exit(0)
if args[:2] == ['podman', 'create']:
    print('mock-build-container')
elif args[:2] == ['podman', 'cp']:
    target = Path(args[-1])
    for name in ['sources', 'logs', 'rpms', 'cosign']:
        (target / name).mkdir(parents=True)
    packages = []
    for name in ['gocryptfs', 'ipp-usb', 'toolbox', 'skopeo', 'buildah', 'podman',
                 'python-anyio', 'python-pillow', 'python-certifi']:
        filename = name + '-rebuilt.src.rpm'
        (target / 'sources' / filename).write_text('source artifact')
        packages.append({'source': {'name': name}, 'rebuilt_source': {'filename': filename}})
    for name in ['cosign', 'provenance.json', 'cosign-source.zip', 'LICENSE', 'GO-LICENSE']:
        (target / 'cosign' / name).write_text('cosign artifact')
    if os.environ['RPM_PIPELINE_MODE'] != 'missing_provenance':
        (target / 'provenance.json').write_text(json.dumps({'schema': 1, 'fedora': 44, 'packages': packages}))
elif args[:2] in (['podman', 'rm'], ['podman', 'rmi']) or args[0] == 'chown':
    pass
elif args[0] == 'cat':
    print(Path(args[1]).read_text())
elif args[0] == 'mv':
    shutil.move(args[-2], args[-1])
elif args[0] == 'rm':
    shutil.rmtree(args[-1])
else:
    raise SystemExit('unexpected mocked command: ' + repr(args))
""")
        sudo.chmod(0o755)
        log = root / "commands.jsonl"
        env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ.get("PATH", ""),
                   RPM_PIPELINE_LOG=str(log), RPM_PIPELINE_MODE=mode)
        result = subprocess.run(["bash", str(script), str(work)], env=env, capture_output=True, text=True)
        commands = [json.loads(line) for line in log.read_text().splitlines()]
        return result, commands, work

    def test_tested_artifacts_are_exported_from_scoped_build(self):
        result, commands, work = self.pipeline("success")
        self.assertEqual(result.returncode, 0, result.stderr)
        command = next(command for command in commands if command[:2] == ["podman", "build"])
        self.assertIn("--cap-add=SYS_ADMIN", command)
        self.assertIn("--device=/dev/null", command)
        self.assertIn("--ulimit=nofile=65536:65536", command)
        mount = command[command.index("--volume") + 1]
        directory, destination, options = mount.split(":")
        self.assertEqual(destination, "/tmp")
        self.assertEqual(options, "rw,rprivate,Z")
        self.assertEqual(Path(directory).parent, (work / "tmp").resolve())
        self.assertFalse(Path(directory).exists(), "private test files must be removed after export")
        self.assertEqual(command[command.index("--target") + 1], "go-security")
        self.assertNotIn("--privileged", command)
        self.assertFalse(any("secret" in argument for argument in command))
        create = next(command for command in commands if command[:2] == ["podman", "create"])
        self.assertIn("sha256:" + "a" * 64, create)
        removal = next(command for command in commands if command[:2] == ["podman", "rmi"])
        self.assertIn("--no-prune", removal)
        self.assertEqual(removal[-1], command[command.index("-t") + 1])
        self.assertTrue((work / "go-security/out/provenance.json").is_file())
        self.assertEqual({path.name for path in (work / "tmp").iterdir()}, {"rpm-build-evidence"})
        self.assertTrue((work / "tmp/rpm-build-evidence/build.log").is_file())

    def test_upstream_build_failure_cannot_export_an_rpm_context(self):
        result, commands, work = self.pipeline("build_failure")
        self.assertEqual(result.returncode, 7)
        self.assertFalse(any(command[:2] == ["podman", "create"] for command in commands))
        self.assertFalse((work / "go-security").exists())
        self.assertEqual({path.name for path in (work / "tmp").iterdir()}, {"rpm-build-evidence"})
        self.assertTrue((work / "tmp/rpm-build-evidence/build.log").is_file())
        self.assertIn("upstream package check failed", (work / "tmp/rpm-build-evidence/build.log").read_text())

    def test_incomplete_artifact_export_is_rejected(self):
        result, commands, work = self.pipeline("missing_provenance")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(command[0] == "mv" for command in commands))
        self.assertFalse((work / "go-security").exists())
        self.assertEqual({path.name for path in (work / "tmp").iterdir()}, {"rpm-build-evidence"})


if __name__ == "__main__":
    unittest.main()

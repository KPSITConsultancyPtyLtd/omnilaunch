"""Release trust, immutable references, and cross-architecture promotion regressions."""
import hashlib
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]


def module_from_script(name, relative):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / relative))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


verify = module_from_script("release_verify", "distro/build/omnilaunch-os-verify-image")
metadata = module_from_script("release_metadata", "distro/ci/release-metadata.py")
scan = module_from_script("release_scan", "distro/ci/check-scan.py")
provenance = module_from_script("scan_provenance", "distro/ci/scan-provenance.py")
rechunk = module_from_script("check_rechunk", "distro/ci/check-rechunk.py")


class ImageVerificationTests(unittest.TestCase):
    def setUp(self):
        self.config = verify.load_config(ROOT / "distro/signing/trust.json")
        self.repository = self.config["repository"]
        self.manifest = json.dumps({
            "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {"digest": "sha256:" + "a" * 64}, "layers": [],
        }).encode()
        self.digest = "sha256:" + hashlib.sha256(self.manifest).hexdigest()
        self.frozen = self.repository + "@" + self.digest
        self.calls = []

    def command(self, argv):
        self.calls.append(argv)
        if argv[0] == "/usr/bin/cosign":
            return b'[{"verified":true}]'
        if "--raw" in argv:
            return self.manifest
        if "--config" in argv:
            return b'{"architecture":"amd64","os":"linux"}'
        self.fail("Unexpected command: " + repr(argv))

    def test_tag_is_resolved_once_then_only_immutable_digest_is_used(self):
        self.assertEqual(verify.verify_image(config=self.config, arch="x86_64", command=self.command), self.frozen)
        self.assertEqual(self.calls[0], ["/usr/bin/skopeo", "inspect", "--raw",
                                        "docker://" + self.repository + ":latest-x86_64"])
        self.assertEqual(self.calls[1], ["/usr/bin/cosign", "verify", "--annotations",
            "org.omnilaunch.release=production", "--certificate-identity",
            self.config["certificateIdentity"], "--certificate-oidc-issuer",
            self.config["certificateOidcIssuer"], self.frozen])
        self.assertEqual(self.calls[2][-1], "docker://" + self.frozen)
        self.assertEqual(len(self.calls), 3)

    def test_candidate_approval_is_explicit_and_never_the_default(self):
        verify.verify_image(config=self.config, arch="x86_64", command=self.command, candidate=True)
        self.assertIn("org.omnilaunch.release=candidate", self.calls[1])
        self.assertNotIn("org.omnilaunch.release=production", self.calls[1])
        self.calls.clear()
        verify.verify_image(config=self.config, arch="x86_64", command=self.command)
        self.assertIn("org.omnilaunch.release=production", self.calls[1])
        self.assertNotIn("org.omnilaunch.release=candidate", self.calls[1])

    def test_installer_digest_is_checked_against_exact_returned_bytes(self):
        self.assertEqual(verify.verify_image(self.frozen, self.config, "x86_64", self.command), self.frozen)
        self.calls.clear()
        with self.assertRaisesRegex(verify.VerificationError, "wrong digest"):
            verify.verify_image(self.repository + "@sha256:" + "0" * 64, self.config, "x86_64", self.command)
        self.assertEqual(len(self.calls), 1)

    def test_untrusted_repository_and_invalid_references_never_contact_network(self):
        for ref in ("evil.example/omnilaunch:latest", self.repository + ":latest\n--key evil",
                    self.repository + "@sha256:" + "F" * 64, self.repository + "-lookalike:latest",
                    self.repository + ":latest;touch /tmp/example"):
            with self.subTest(ref=ref), self.assertRaises(verify.VerificationError):
                verify.verify_image(ref, self.config, "x86_64", self.command)
        self.assertEqual(self.calls, [])

    def test_bad_signature_fails_before_any_platform_fetch(self):
        def bad_signature(argv):
            if argv[0] == "/usr/bin/cosign":
                raise verify.VerificationError("wrong workflow identity")
            return self.command(argv)
        with self.assertRaisesRegex(verify.VerificationError, "wrong workflow"):
            verify.verify_image(config=self.config, arch="x86_64", command=bad_signature)
        self.assertEqual(len(self.calls), 1)

    def test_index_is_not_accepted_as_platform_manifest(self):
        self.manifest = b'{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}'
        with self.assertRaisesRegex(verify.VerificationError, "architecture-specific"):
            verify.verify_image(config=self.config, arch="x86_64", command=self.command)
        self.assertEqual(len(self.calls), 1)

    def test_valid_signature_does_not_override_wrong_platform(self):
        with self.assertRaisesRegex(verify.VerificationError, "architecture"):
            verify.verify_image(config=self.config, arch="aarch64", command=self.command)
        self.assertEqual(self.calls[0][-1], "docker://" + self.repository + ":latest-aarch64")

    def test_only_supported_architectures_are_resolved(self):
        with self.assertRaises(verify.VerificationError):
            verify.verify_image(config=self.config, arch="riscv64", command=self.command)
        self.assertEqual(self.calls, [])

    def test_timeout_fails_closed(self):
        command = mock.Mock(side_effect=subprocess.TimeoutExpired("cosign", 180))
        with self.assertRaises(subprocess.TimeoutExpired):
            verify.verify_image(config=self.config, arch="x86_64", command=command)

    def test_ambient_signature_configuration_cannot_override_policy(self):
        result = subprocess.CompletedProcess([], 0, stdout=b"verified", stderr=b"")
        with mock.patch.dict(os.environ, {"COSIGN_REPOSITORY": "evil.example", "SIGSTORE_ROOT_FILE": "/evil",
                                         "TUF_ROOT": "/untrusted", "PATH": "/tmp/user-controlled"}), \
                mock.patch.object(verify.subprocess, "run", return_value=result) as run:
            self.assertEqual(verify.run(["/usr/bin/cosign", "version"]), b"verified")
        env = run.call_args.kwargs["env"]
        self.assertFalse(any(k.startswith(("COSIGN_", "SIGSTORE_")) for k in env))
        self.assertNotIn("TUF_ROOT", env)
        self.assertEqual(env["PATH"], "/usr/sbin:/usr/bin:/sbin:/bin")
        self.assertEqual(run.call_args.kwargs["timeout"], 180)


class ReleaseMetadataTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.repository = "ghcr.io/kpsitconsultancyptyltd/omnilaunch-os"
        self.revision = "a" * 40
        for arch, digest in (("x86_64", "1" * 64), ("aarch64", "2" * 64)):
            (self.path / (arch + ".json")).write_text(json.dumps({
                "schemaVersion": 1, "architecture": arch, "repository": self.repository,
                "digest": "sha256:" + digest, "revision": self.revision, "run": "123-1"}))

    def validate(self):
        return metadata.validate(self.path, self.revision, self.repository, "123-1")

    def test_complete_run_has_two_distinct_immutable_sources(self):
        self.assertEqual(self.validate(), [self.repository + "@sha256:" + digit * 64 for digit in ("1", "2")])

    def test_failed_matrix_cannot_promote_a_partial_release(self):
        (self.path / "aarch64.json").unlink()
        with self.assertRaises(FileNotFoundError):
            self.validate()

    def test_stale_foreign_or_invalid_metadata_is_rejected(self):
        p = self.path / "aarch64.json"
        original = json.loads(p.read_text())
        for key, value in (("run", "older-1"), ("revision", "b" * 40), ("architecture", "x86_64"),
                           ("repository", "evil.example/os"), ("digest", "latest"), ("schemaVersion", 2)):
            p.write_text(json.dumps(dict(original, **{key: value})))
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.validate()

    def test_same_digest_for_both_architectures_is_rejected(self):
        p = self.path / "aarch64.json"
        item = json.loads(p.read_text())
        item["digest"] = "sha256:" + "1" * 64
        p.write_text(json.dumps(item))
        with self.assertRaisesRegex(ValueError, "share"):
            self.validate()


class ScanCoverageTests(unittest.TestCase):
    def setUp(self):
        self.sbom = {"components": [{"name": "podman", "purl": "pkg:rpm/fedora/podman@5.8.9-1.fc44"}]}
        self.inventory = {"rpms": [{"name": "podman", "version": "5:5.8.9-1.fc44"}]}
        self.report = {"Results": [{"Type": "gobinary", "Target": "sysroot/ostree/repo/objects/example",
            "Vulnerabilities": [{"PkgName": "stdlib", "InstalledVersion": "v1.26.9",
                                 "VulnerabilityID": "CVE-example"}]}]}

    def test_empty_rpm_inventory_is_not_a_clean_image(self):
        for sbom, inventory in (({"components": []}, self.inventory), (self.sbom, {"rpms": []})):
            with self.subTest(sbom=sbom), self.assertRaisesRegex(ValueError, "no RPM inventory"):
                scan.validate(sbom, self.report, self.report, inventory)

    def test_fedora_inventory_is_separate_from_mandatory_vulnerability_scanning(self):
        script = (ROOT / "distro/ci/scan-image.sh").read_text()
        passes = script.split('sudo "$work/trivy" rootfs')[1:]
        self.assertEqual(len(passes), 3)
        # Trivy 0.76.2 drops unsupported Fedora OS results only when vuln is on.
        self.assertIn("--format cyclonedx", passes[0])
        self.assertNotIn("--scanners", passes[0])
        self.assertIn("--format json", passes[1])
        for scan_pass in passes:
            self.assertIn("--skip-db-update", scan_pass)
            self.assertIn("--detection-priority comprehensive", scan_pass)
        for vulnerability_pass in passes[1:]:
            self.assertIn("--scanners vuln", vulnerability_pass)
        self.assertIn("--ignore-unfixed --severity HIGH,CRITICAL --exit-code 1", passes[2])
        self.assertIn('python3 "$scripts/check-scan.py"', passes[1])

    def test_rpm_ownership_cannot_suppress_existing_go_findings(self):
        with self.assertRaisesRegex(ValueError, "lost Go findings"):
            scan.validate(self.sbom, self.report, {"Results": []}, self.inventory)

    def test_findings_survive_canonical_path_changes(self):
        mounted = json.loads(json.dumps(self.report))
        mounted["Results"][0]["Target"] = "usr/bin/podman"
        self.inventory["go_binaries"] = [{"target": self.report["Results"][0]["Target"],
                                         "active_paths": [{"path": "/usr/bin/podman"}]}]
        self.assertEqual(scan.validate(self.sbom, self.report, mounted, self.inventory), 1)

    def test_another_binary_cannot_mask_a_lost_finding(self):
        mounted = json.loads(json.dumps(self.report))
        mounted["Results"][0]["Target"] = "usr/bin/different-program"
        with self.assertRaisesRegex(ValueError, "lost Go findings"):
            scan.validate(self.sbom, self.report, mounted, self.inventory)

    def test_provenance_maps_real_hardlinks_to_installed_rpms(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / self.report["Results"][0]["Target"]
            target.parent.mkdir(parents=True)
            target.write_bytes(b"actual binary bytes")
            active = root / "usr/bin/podman"
            active.parent.mkdir(parents=True)
            os.link(target, active)

            def query(args):
                if args[0] == "-qa":
                    return "podman\t5:5.8.9-1.fc44\tx86_64\tFedora Project\n"
                self.assertEqual(args[:2], ["-qf", "/usr/bin/podman"])
                return "podman-5:5.8.9-1.fc44.x86_64\n"

            result = provenance.collect(self.report, root, query)
            binary = result["go_binaries"][0]
            self.assertEqual(binary["hardlinks"], 2)
            self.assertEqual(binary["sha256"], hashlib.sha256(b"actual binary bytes").hexdigest())
            self.assertEqual(binary["active_paths"], [{"path": "/usr/bin/podman",
                "rpm": "podman-5:5.8.9-1.fc44.x86_64"}])
            self.assertEqual(result["rpms"][0]["vendor"], "Fedora Project")

    def test_provenance_rejects_paths_outside_the_image(self):
        report = {"Results": [{"Type": "gobinary", "Target": "../host-file"}]}
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(ValueError, "Unsafe"):
            provenance.collect(report, Path(directory), lambda args: "pkg\t0:1-1\tx86_64\tFedora\n")


@unittest.skipUnless(hasattr(os, "listxattr"), "Linux filesystem metadata")
class RechunkEquivalenceTests(unittest.TestCase):
    def setUp(self):
        self.source_config = {"Os": "linux", "Architecture": "arm64", "Config": {
            "Cmd": ["/usr/bin/bash"], "Env": ["PATH=/usr/bin"], "Labels": {
                "containers.bootc": "1", "org.opencontainers.image.revision": "a" * 40,
                "ostree.commit": "old-commit", "ostree.final-diffid": "old-diff"}},
            "Annotations": {"org.example.source": "preserved"}}
        self.result_config = json.loads(json.dumps(self.source_config))
        for label in rechunk.REMOVED_LABELS:
            self.result_config["Config"]["Labels"].pop(label)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "source"
        self.result = Path(self.temp.name) / "result"
        for relative, content in (("usr/bin/tool", b"active executable"),
                                  ("etc/selinux/targeted/policy/policy.33", b"OS policy"),
                                  ("usr/share/omnilaunch-os/go-provenance.json", b'{"sources":"pinned"}')):
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        (self.source / "usr/bin/tool").chmod(0o755)
        (self.source / "sysroot").mkdir()
        shutil.copytree(self.source, self.result)
        (self.source / "sysroot/old-object").write_bytes(b"obsolete original object")

    def test_only_obsolete_labels_and_sysroot_contents_are_removed(self):
        rechunk.validate_config(self.source_config, self.result_config)
        evidence = rechunk.validate_trees(self.source, self.result)
        self.assertGreater(evidence["entries"], 5)
        self.assertEqual(len(evidence["activeTreeSha256"]), 64)
        self.assertTrue((self.source / "sysroot/old-object").is_file())

    def test_platform_and_complete_config_cannot_be_lost(self):
        self.result_config["Architecture"] = "amd64"
        with self.assertRaisesRegex(ValueError, "platform"):
            rechunk.validate_config(self.source_config, self.result_config)
        self.result_config["Architecture"] = "arm64"
        self.source_config["Config"]["Healthcheck"] = {"Test": ["CMD", "health"]}
        with self.assertRaisesRegex(ValueError, "configuration"):
            rechunk.validate_config(self.source_config, self.result_config)

    def test_selinux_policy_and_runtime_provenance_are_preserved(self):
        for relative in ("etc/selinux/targeted/policy/policy.33",
                         "usr/share/omnilaunch-os/go-provenance.json"):
            path = self.result / relative
            original = path.read_bytes()
            path.write_bytes(b"changed")
            with self.subTest(relative=relative), self.assertRaisesRegex(ValueError, "Active OS"):
                rechunk.validate_trees(self.source, self.result)
            path.write_bytes(original)

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions")
    def test_permission_changes_are_rejected(self):
        (self.result / "usr/bin/tool").chmod(0o4755)
        with self.assertRaisesRegex(ValueError, "Active OS"):
            rechunk.validate_trees(self.source, self.result)

    @unittest.skipUnless(hasattr(os, "setxattr"), "extended attributes")
    def test_extended_attribute_changes_are_rejected(self):
        os.setxattr(self.source / "usr/bin/tool", "user.audit", b"original")
        os.setxattr(self.result / "usr/bin/tool", "user.audit", b"changed")
        with self.assertRaisesRegex(ValueError, "Active OS"):
            rechunk.validate_trees(self.source, self.result)

    def test_export_cannot_keep_old_objects_or_prune_neighbor_paths(self):
        (self.result / "sysroot/old-object").write_bytes(b"obsolete")
        with self.assertRaisesRegex(ValueError, "empty /sysroot"):
            rechunk.validate_trees(self.source, self.result)
        (self.result / "sysroot/old-object").unlink()
        (self.source / "sysroot-other").write_bytes(b"active data")
        with self.assertRaisesRegex(ValueError, "Active OS"):
            rechunk.validate_trees(self.source, self.result)


@unittest.skipIf(os.name == "nt", "bash availability")
class VendorAdvisoryGateTests(unittest.TestCase):
    def check_status(self, code):
        with tempfile.TemporaryDirectory() as folder:
            dnf = Path(folder) / "dnf"
            dnf.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\"\nexit " + str(code) + "\n")
            dnf.chmod(0o755)
            return subprocess.run(["bash", str(ROOT / "distro/ci/check-security-updates.sh")],
                env=dict(os.environ, PATH=folder + os.pathsep + os.environ.get("PATH", "")),
                capture_output=True, text=True)

    def test_current_vendor_security_metadata_passes(self):
        result = self.check_status(0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--refresh", result.stdout)
        self.assertIn("skip_if_unavailable=False", result.stdout)
        self.assertIn("check-upgrade --security", result.stdout)

    def test_available_security_patches_block_release(self):
        result = self.check_status(100)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("security updates are available", result.stderr)

    def test_network_or_repository_failure_does_not_mean_no_vulnerabilities(self):
        result = self.check_status(1)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("lookup failed", result.stderr)


@unittest.skipUnless(os.name == "posix" and shutil.which("bash"), "requires a POSIX shell")
class ImageInterpreterGateTests(unittest.TestCase):
    def run_gate(self, status=0, image_id="a" * 64, uid="1001", gid="1001"):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        log = directory / "commands.jsonl"
        log.touch()
        report = directory / "reports/image-unit-tests.log"
        identity = directory / "id"
        identity.write_text("#!/bin/sh\ncase \"$1\" in\n-u) printf '%s\\n' \"$TEST_UID\" ;;\n-g) printf '%s\\n' \"$TEST_GID\" ;;\n*) exit 1 ;;\nesac\n")
        identity.chmod(0o755)
        sudo = directory / "sudo"
        sudo.write_text("""#!/usr/bin/env python3
import json, os, pathlib, sys
args = sys.argv[1:]
with pathlib.Path(os.environ['COMMAND_LOG']).open('a') as stream:
    stream.write(json.dumps(args) + '\\n')
if args[:4] == ['podman', 'image', 'inspect', '--format']:
    print(os.environ['IMAGE_ID'])
elif args[:2] == ['podman', 'run']:
    print('actual interpreter test output')
    raise SystemExit(int(os.environ['IMAGE_TEST_STATUS']))
else:
    raise SystemExit('Unexpected test command: ' + repr(args))
""")
        sudo.chmod(0o755)
        result = subprocess.run(["bash", str(ROOT / "distro/ci/test-image-python.sh"),
                                 "localhost/omnilaunch-os:latest", str(report)],
            env=dict(os.environ, PATH=str(directory) + os.pathsep + os.environ.get("PATH", ""),
                     COMMAND_LOG=str(log), IMAGE_ID=image_id, IMAGE_TEST_STATUS=str(status),
                     TEST_UID=uid, TEST_GID=gid),
            capture_output=True, text=True)
        commands = [json.loads(line) for line in log.read_text().splitlines()]
        return result, commands, report

    def test_final_image_and_complete_suite_run_without_host_write_access_or_privilege(self):
        result, commands, report = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(commands[0], ["podman", "image", "inspect", "--format", "{{.Id}}",
                                       "localhost/omnilaunch-os:latest"])
        self.assertEqual(len(commands), 2)
        run = commands[1]
        for option in ("--rm", "--pull=never", "--read-only", "--ulimit=nofile=65536:65536"):
            self.assertIn(option, run)
        for option, value in (("--network", "none"), ("--user", "1001:1001"),
                              ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
                              ("--tmpfs", "/tmp:rw,exec,nosuid,nodev,mode=1777"),
                              ("--workdir", "/src"), ("--entrypoint", "/usr/bin/bash")):
            self.assertEqual(run[run.index(option) + 1], value)
        environments = [run[i + 1] for i, arg in enumerate(run) if arg == "--env"]
        self.assertEqual(environments, ["HOME=/tmp/omnilaunch-tests", "TMPDIR=/tmp", "PYTHONDONTWRITEBYTECODE=1"])
        self.assertEqual(run.count("-v"), 1)
        self.assertEqual(run[run.index("-v") + 1], str(ROOT) + ":/src:ro")
        self.assertEqual(run[run.index("-v") + 2], "a" * 64)
        self.assertNotIn("--privileged", run)
        self.assertNotIn("--secret", run)
        self.assertIn("/usr/bin/python3 --version", run[-1])
        self.assertIn("exec /usr/bin/python3 -B -m unittest discover -s tests -v", run[-1])
        self.assertIn("actual interpreter test output", report.read_text())

    def test_runner_identity_is_preserved_and_root_is_rejected(self):
        result, commands, _ = self.run_gate(uid="1234", gid="4321")
        self.assertEqual(result.returncode, 0, result.stderr)
        run = commands[1]
        self.assertEqual(run[run.index("--user") + 1], "1234:4321")
        result, commands, _ = self.run_gate(uid="0", gid="0")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(commands, [])
        self.assertIn("unprivileged checkout owner", result.stderr)

    def test_container_failure_remains_failed_and_keeps_diagnostics(self):
        result, _, report = self.run_gate(status=23, image_id="sha256:" + "b" * 64)
        self.assertEqual(result.returncode, 23)
        self.assertIn("actual interpreter test output", report.read_text())

    def test_invalid_image_resolution_never_starts_tests(self):
        result, commands, _ = self.run_gate(image_id="localhost/mutable:latest")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(commands), 1)
        self.assertIn("immutable local image ID", result.stderr)


class ReleaseContractTests(unittest.TestCase):
    def test_official_identity_is_exact_main_workflow_not_a_pattern(self):
        config = verify.load_config(ROOT / "distro/signing/trust.json")
        self.assertEqual(config["certificateIdentity"],
            "https://github.com/KPSITConsultancyPtyLtd/omnilaunch/.github/workflows/distro.yml@refs/heads/main")
        self.assertEqual(config["certificateOidcIssuer"], "https://token.actions.githubusercontent.com")

    @unittest.skipIf(os.name == "nt", "bash availability")
    def test_mutable_installer_reference_fails_before_build_operations(self):
        result = subprocess.run(["bash", str(ROOT / "distro/live/build.sh")], capture_output=True, text=True,
            env=dict(os.environ, IMAGE_REF="ghcr.io/kpsitconsultancyptyltd/omnilaunch-os:latest"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("IMAGE_REF must be", result.stderr)

    @unittest.skipIf(os.name == "nt", "bash availability")
    def test_validation_mode_cannot_silently_accept_an_install_target(self):
        for extra, message in (({"VALIDATION_ONLY": "2"}, "must be 0 or 1"),
                               ({"VALIDATION_ONLY": "1", "IMAGE_REF": "ghcr.io/example/os:latest"},
                                "cannot have an installation target")):
            with self.subTest(extra=extra):
                result = subprocess.run(["bash", str(ROOT / "distro/live/build.sh")],
                    capture_output=True, text=True, env=dict(os.environ, **extra))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_review_workflow_cannot_publish_or_access_release_secrets(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        review = workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0]
        release = workflow.split("\n  build:\n", 1)[1]
        self.assertIn("      contents: read", review)
        self.assertNotIn("packages: write", review)
        self.assertNotIn("id-token: write", review)
        self.assertNotIn("secrets.MOK_", review)
        self.assertNotIn("podman push", review)
        self.assertNotIn("cosign sign", review)
        self.assertNotIn("${{ env.ISO }}", review)
        self.assertIn("--build-arg VALIDATION_ONLY=1", review)
        self.assertNotIn("--build-arg VALIDATION_ONLY=1", release)
        self.assertIn("bash distro/ci/boot-iso.sh", review)
        containerfile = (ROOT / "distro/Containerfile.live").read_text()
        self.assertIn("ARG VALIDATION_ONLY=0", containerfile)
        live = (ROOT / "distro/live/build.sh").read_text()
        validation = live.split('if [[ $VALIDATION_ONLY == 1 ]]; then', 1)[1].split("else\n", 1)[0]
        self.assertIn("Installation is disabled.", validation)
        self.assertIn("exit 1", validation)
        self.assertNotIn("ostreecontainer --url", validation)

    def test_production_promotion_depends_on_unit_tests_and_image_gates(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        release = workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0]
        publish = workflow.split("\n  publish:\n", 1)[1]
        self.assertLess(release.index("python3 -m unittest discover -s tests -q"),
                        release.index("Publish an immutable candidate"))
        self.assertIn("    needs: build", publish)

    def test_final_interpreter_tests_block_both_jobs_before_compatibility_and_signing(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        jobs = (workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0],
                workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0])
        for job in jobs:
            self.assertIn("arch: x86_64", job)
            self.assertIn("arch: aarch64", job)
            self.assertLess(job.index("bash /check.sh"), job.index("bash distro/ci/test-image-python.sh"))
            self.assertLess(job.index("bash distro/ci/test-image-python.sh"),
                            job.index("bash /src/distro/build/compat-test.sh"))
            step = job.split("- name: Run the full unit suite with the image's Python", 1)[1].split("- name:", 1)[0]
            self.assertIn("timeout-minutes: 10", step)
            self.assertIn('localhost/omnilaunch-os:latest "$RUNNER_TEMP/security/image-unit-tests.log"', step)
            self.assertNotIn("continue-on-error", step)
            self.assertNotIn("if:", step)
            self.assertNotIn("secrets.", step)
        self.assertLess(jobs[1].index("bash distro/ci/test-image-python.sh"),
                        jobs[1].index("Publish an immutable candidate"))

    def test_all_release_signing_uses_the_tested_rebuilt_verifier(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        review = workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0]
        release = workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0]
        publish = workflow.split("\n  publish:\n", 1)[1]
        self.assertNotIn("install-cosign.sh", workflow)
        self.assertNotIn("signature-verifier-x86_64", review)
        self.assertIn('rebuild-cosign.py install --output "$WORK/go-security/out/cosign"', release)
        self.assertLess(release.index("rebuild-cosign.py install"), release.index("cosign sign --yes"))
        handoff = release.split("- name: Hand off the tested signature verifier for promotion", 1)[1]
        self.assertIn("github.ref == 'refs/heads/main'", handoff)
        self.assertIn("github.event_name != 'pull_request'", handoff)
        self.assertIn("matrix.arch == 'x86_64'", handoff)
        self.assertIn("name: signature-verifier-x86_64", handoff)
        self.assertIn("if-no-files-found: error", handoff)
        self.assertLess(release.index("bash distro/ci/boot-iso.sh"),
                        release.index("Hand off the tested signature verifier"))
        download = publish.split("- name: Download the tested signature verifier from this workflow run", 1)[1].split("- name:", 1)[0]
        self.assertIn("name: signature-verifier-x86_64", download)
        # No cross-run or cross-repository artifact selection is permitted here.
        self.assertNotIn("run-id:", download)
        self.assertNotIn("repository:", download)
        self.assertIn('rebuild-cosign.py install --output "$RUNNER_TEMP/signature-verifier"', publish)
        self.assertLess(publish.index("rebuild-cosign.py install"), publish.index("cosign verify"))

    def test_only_pr_boot_diagnostics_continue_after_failed_security_gate(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        review = workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0]
        release = workflow.split("\n  build:\n", 1)[1]
        self.assertNotIn("continue-on-error", workflow)
        self.assertIn("!cancelled() && steps.compatibility.outcome == 'success'", review)
        self.assertIn("steps.engines.outcome == 'success' || (github.event_name == 'pull_request' && steps.engines.outcome == 'failure')", review)
        self.assertIn("steps.security.outcome == 'success' || (github.event_name == 'pull_request' && steps.security.outcome == 'failure')", review)
        self.assertIn("!cancelled() && steps.validation_live.outcome == 'success'", review)
        self.assertIn("!cancelled() && steps.validation_iso.outcome == 'success'", review)
        self.assertNotIn("steps.security.outcome", release)
        self.assertNotIn("steps.engines.outcome", release)
        self.assertNotIn("!cancelled()", release)

    def test_engine_integration_is_isolated_and_blocks_both_architecture_releases(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        jobs = (workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0],
                workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0])
        for job in jobs:
            self.assertIn("arch: x86_64", job)
            self.assertIn("arch: aarch64", job)
            self.assertLess(job.index("bash /src/distro/build/compat-test.sh"),
                            job.index("/check-container-engines.sh"))
            self.assertLess(job.index("/check-container-engines.sh"),
                            job.index("bash distro/ci/scan-image.sh"))
            engine_step = job.split("- name: Exercise the rebuilt container engines together", 1)[1].split("- name:", 1)[0]
            self.assertIn("timeout-minutes: 20", engine_step)
            self.assertIn("set -euo pipefail", engine_step)
            self.assertIn("--rm --privileged", engine_step)
            self.assertIn("--memory=2g --pids-limit=1024", engine_step)
            self.assertIn("container-engines.log", engine_step)
            self.assertNotIn("secrets.", engine_step)
            self.assertNotIn("github-token", engine_step)
            self.assertEqual(engine_step.count("-v "), 1)
            self.assertIn("check-container-engines.sh:ro", engine_step)
        engine = (ROOT / "distro/ci/check-container-engines.sh").read_text()
        self.assertIn("--cgroups=disabled", engine)
        self.assertIn('driver = "vfs"', engine)
        self.assertIn("quay.io/fedora/fedora@sha256:", engine)
        self.assertIn('cmp "$work/fixture" "$work/derived.actual"', engine)
        self.assertIn('"containers-storage:$derived_tag"', engine)
        self.assertIn("OMNILAUNCH_CONTAINER_ENGINES_OK", engine)
        self.assertNotIn("setenforce", engine)

    def test_rebuilt_outputs_and_reencapsulated_image_pass_every_gate(self):
        workflow = (ROOT / ".github/workflows/distro.yml").read_text()
        jobs = (workflow.split("  validate:\n", 1)[1].split("\n  build:\n", 1)[0],
                workflow.split("\n  build:\n", 1)[1].split("\n  publish:\n", 1)[0])
        for job in jobs:
            self.assertLess(job.index("bash distro/ci/build-rpms.sh"), job.index("--build-context"))
            self.assertIn('--build-context "go-security=$WORK/go-security"', job)
            self.assertLess(job.index("bash distro/ci/rechunk-image.sh"), job.index("bash /check.sh"))
            self.assertLess(job.index("bash distro/ci/rechunk-image.sh"), job.index("bash distro/ci/scan-image.sh"))
            self.assertIn("go-security/out/sources", job)
            self.assertIn("go-security/out/provenance.json", job)

    def test_squashfs_captures_labeled_files_with_preserved_owners(self):
        assemble = (ROOT / "distro/ci/assemble-iso.sh").read_text()
        make = (ROOT / "distro/ci/make-iso.sh").read_text()
        self.assertLess(assemble.index('setfiles -A -m -F -r /rootfs'), assemble.index('exec /src/build_iso.sh'))
        self.assertIn('getfattr --only-values -n security.selinux', assemble)
        self.assertIn('-noappend -xattrs -comp zstd -Xcompression-level 19 -e sysroot ostree', make)
        self.assertIn('podman create localhost/omnilaunch-os-live:latest', make)
        self.assertIn('podman unmount', make)

    def test_boot_gate_does_not_disable_selinux_or_skip_missing_kvm(self):
        iso = (ROOT / "distro/live/iso.yaml").read_text()
        boot = (ROOT / "distro/ci/boot-iso.sh").read_text()
        self.assertNotIn("enforcing=0", iso)
        self.assertNotIn("blacklist=nouveau", iso)
        self.assertIn('"tcg,thread=multi"', boot)
        self.assertIn('OMNILAUNCH_LIVE_BOOT_OK', boot)
        self.assertIn('-drive "if=pflash', boot)
        self.assertNotIn('-kernel boot/', boot)
        health = (ROOT / "distro/live/health.sh").read_text()
        self.assertIn('$(getenforce) == Enforcing', health)
        self.assertIn('is-active --quiet display-manager.service', health)


if __name__ == "__main__":
    unittest.main()

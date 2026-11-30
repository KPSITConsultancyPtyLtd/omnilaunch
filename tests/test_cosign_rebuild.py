"""Source/compiler authenticity and installation boundaries for the verifier rebuild."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("cosign_rebuild", ROOT / "distro/build/rebuild-cosign.py")
cosign = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cosign)


class CosignRebuildTests(unittest.TestCase):
    def test_source_requires_both_module_checksums_and_reviewed_commit(self):
        source = {"Path": cosign.MODULE, "Version": cosign.VERSION,
                  "Sum": cosign.SOURCE_SUM, "GoModSum": cosign.MOD_SUM,
                  "Origin": {"VCS": "git", "URL": "https://github.com/sigstore/cosign",
                             "Hash": cosign.COMMIT}}
        cosign.validate_module(source)
        for change in ({"Version": "v99.0.0"}, {"Sum": "h1:tampered"},
                       {"GoModSum": "h1:tampered"}, {"Origin": {"Hash": "0" * 40}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cosign.validate_module({**source, **change})

    def test_unpatched_compiler_or_wrong_architecture_is_rejected(self):
        version = {"gitVersion": cosign.VERSION, "gitCommit": cosign.COMMIT,
                   "goVersion": cosign.GO_VERSION, "platform": "linux/amd64"}
        cosign.validate_version(version, "amd64")
        for change in ({"goVersion": "go1.27.3"}, {"platform": "linux/arm64"},
                       {"gitCommit": "0" * 40}, {"gitVersion": "unknown"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cosign.validate_version({**version, **change}, "amd64")

    def test_sdk_checksum_is_required_before_any_extraction(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "go.tar.gz"
            archive.write_bytes(b"untrusted SDK")
            with self.assertRaisesRegex(ValueError, "published checksum"):
                cosign.extract_sdk(archive, root, "amd64")
            self.assertFalse((root / "go").exists())

    def test_sdk_links_or_traversal_are_rejected_before_writing_members(self):
        for name, kind in (("go/../../outside", tarfile.REGTYPE),
                           ("go/bin/go", tarfile.SYMTYPE),
                           ("go/bin/go", tarfile.CHRTYPE)):
            with self.subTest(name=name, kind=kind), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                archive = root / "sdk.tar.gz"
                with tarfile.open(archive, "w:gz") as stream:
                    regular = tarfile.TarInfo("go/harmless")
                    regular.size = 2
                    stream.addfile(regular, io.BytesIO(b"ok"))
                    bad = tarfile.TarInfo(name)
                    bad.type = kind
                    bad.linkname = "/outside"
                    stream.addfile(bad, io.BytesIO(b""))
                pin = (hashlib.sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size)
                with mock.patch.dict(cosign.SDKS, {"amd64": pin}), \
                        self.assertRaisesRegex(ValueError, "unsafe archive"):
                    cosign.extract_sdk(archive, root, "amd64")
                self.assertFalse((root / "go").exists())

    def test_tampered_binary_cannot_execute_or_replace_the_verifier(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "cosign"
            binary.write_bytes(b"verified binary")
            record = {"schema": 1, "module": cosign.MODULE, "version": cosign.VERSION,
                      "commit": cosign.COMMIT, "module_sum": cosign.SOURCE_SUM,
                      "go_mod_sum": cosign.MOD_SUM, "go_version": cosign.GO_VERSION,
                      "architecture": "amd64", "binary_sha256": cosign.digest(binary)}
            (root / "provenance.json").write_text(json.dumps(record))
            with mock.patch.object(cosign.platform, "machine", return_value="x86_64"):
                self.assertEqual(cosign.verified_output(root), record)
                binary.write_bytes(b"modified binary")
                with mock.patch.object(cosign, "run") as run, \
                        self.assertRaisesRegex(ValueError, "checksum mismatch"):
                    cosign.install(root)
                run.assert_not_called()

    def test_downloaded_artifact_is_verified_and_staged_with_executable_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            binary = root / "cosign"
            binary.write_bytes(b"verified artifact bytes")
            binary.chmod(0o644)
            record = {"schema": 1, "module": cosign.MODULE, "version": cosign.VERSION,
                      "commit": cosign.COMMIT, "module_sum": cosign.SOURCE_SUM,
                      "go_mod_sum": cosign.MOD_SUM, "go_version": cosign.GO_VERSION,
                      "architecture": "amd64", "binary_sha256": cosign.digest(binary)}
            (root / "provenance.json").write_text(json.dumps(record))
            version = {"gitVersion": cosign.VERSION, "gitCommit": cosign.COMMIT,
                       "goVersion": cosign.GO_VERSION, "platform": "linux/amd64"}
            validated = []

            def run(arguments, **kwargs):
                if arguments[0] != "install":
                    staged = Path(arguments[0])
                    self.assertNotEqual(staged, binary)
                    self.assertEqual(cosign.digest(staged), record["binary_sha256"])
                    if os.name != "nt":
                        self.assertEqual(staged.stat().st_mode & 0o777, 0o755)
                        self.assertEqual(binary.stat().st_mode & 0o777, 0o644)
                    validated.append(staged)
                    return mock.Mock(stdout=json.dumps(version))
                if str(arguments[-1]) == "/usr/bin/cosign":
                    self.assertEqual(validated, [arguments[-2]])
                    self.assertEqual(cosign.digest(arguments[-2]), record["binary_sha256"])

            with mock.patch.object(cosign.platform, "machine", return_value="x86_64"), \
                    mock.patch.object(cosign, "run", side_effect=run):
                cosign.install(root)
            self.assertEqual(len(validated), 1)
            self.assertFalse(validated[0].exists())


if __name__ == "__main__":
    unittest.main()

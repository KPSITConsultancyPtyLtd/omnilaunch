#!/usr/bin/python3
"""Rebuild the reviewed Cosign release with its patched Go compiler.

The upstream v3.1.6 Linux binaries were built with Go 1.27.3. Keep the exact
upstream source and dependencies, but compile with Go 1.27.4 to fix
https://pkg.go.dev/vuln/GO-2026-6859. This helper runs without root in the
disposable security build stage. The installed OS gets no compiler or cache.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile


MODULE = "github.com/sigstore/cosign/v3"
VERSION = "v3.1.6"
COMMIT = "252f10a80ba871152a12e5ee324ad1e02c85d079"
SOURCE_TIME = "2026-11-25T21:32:12Z"
SOURCE_SUM = "h1:8RiFff6JGIysokSck6pZo7uuuiYoYPZq31CRCVBOUDc="
MOD_SUM = "h1:GQ2p2NnG28Smla9U0UyF4NYbP73PjrWCcpR7HYsUFSw="
GO_VERSION = "go1.27.4"
# Published checksums: https://go.dev/dl/?mode=json
SDKS = {
    "amd64": ("7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840", 70680823),
    "arm64": ("3392582988a273a87ab5043ee1b2c9c17a2c3c00580bf9326c47a2e0aaaeac92", 67129258),
}
UPSTREAM_TESTS = ("./pkg/cosign", "./pkg/cosign/bundle", "./cmd/cosign/cli/verify")


def digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            value.update(block)
    return value.hexdigest()


def run(arguments, *, cwd=None, env=None, capture=False):
    return subprocess.run([str(value) for value in arguments], cwd=cwd, env=env,
                          check=True, text=True, timeout=2400,
                          stdout=subprocess.PIPE if capture else None)


def validate_module(metadata: dict) -> None:
    expected = {"Path": MODULE, "Version": VERSION, "Sum": SOURCE_SUM, "GoModSum": MOD_SUM}
    if any(metadata.get(key) != value for key, value in expected.items()):
        raise ValueError("Cosign source does not match its reviewed module checksums")
    origin = metadata.get("Origin", {})
    if (origin.get("VCS"), origin.get("URL"), origin.get("Hash")) != (
            "git", "https://github.com/sigstore/cosign", COMMIT):
        raise ValueError("Cosign source does not match the reviewed upstream commit")


def extract_sdk(archive: Path, destination: Path, arch: str) -> None:
    sha, size = SDKS[arch]
    if archive.is_symlink() or archive.stat().st_size != size or digest(archive) != sha:
        raise ValueError("Go SDK differs from its published checksum or size")
    with tarfile.open(archive, "r:gz") as source:
        members = source.getmembers()
        if len(members) > 100_000 or sum(item.size for item in members) > 1024**3:
            raise ValueError("Go SDK exceeds the extraction limit")
        seen = set()
        for member in members:
            path = PurePosixPath(member.name)
            if (not path.parts or path.parts[0] != "go" or path.is_absolute()
                    or ".." in path.parts or "\\" in member.name or ":" in member.name
                    or member.name in seen or not (member.isfile() or member.isdir())):
                raise ValueError("Go SDK has an unsafe archive member")
            seen.add(member.name)
        for member in members:
            target = destination.joinpath(*PurePosixPath(member.name).parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as input_file, target.open("xb") as output:
                    shutil.copyfileobj(input_file, output)
                target.chmod(0o755 if member.mode & 0o111 else 0o644)


def validate_version(version: dict, arch: str) -> None:
    expected = {"gitVersion": VERSION, "gitCommit": COMMIT,
                "goVersion": GO_VERSION, "platform": "linux/" + arch}
    if any(version.get(key) != value for key, value in expected.items()):
        raise ValueError("Rebuilt Cosign has incorrect source, compiler or architecture metadata")


def build(output: Path, sdk_archive: Path | None = None) -> None:
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    if sys.platform != "linux" or arch not in SDKS:
        raise ValueError("The Cosign build requires native Linux x86_64 or aarch64")
    output.mkdir(parents=True, exist_ok=True)
    if output.is_symlink() or any(output.iterdir()):
        raise ValueError("Cosign output must be an empty real directory")
    with tempfile.TemporaryDirectory(prefix="omnilaunch-cosign-") as temporary:
        work = Path(temporary)
        sdk = sdk_archive or work / "go.tar.gz"
        sdk_url = f"https://go.dev/dl/{GO_VERSION}.linux-{arch}.tar.gz"
        if sdk_archive is None:
            run(["curl", "--disable", "--fail", "--show-error", "--silent", "--location",
                 "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                 "--connect-timeout", "30", "--max-time", "900", "--max-filesize", SDKS[arch][1],
                 "--output", sdk, sdk_url])
        extract_sdk(sdk, work, arch)
        go = work / "go/bin/go"
        env = dict(os.environ)
        env.update(GOENV="off", GOTOOLCHAIN="local", GOWORK="off", CGO_ENABLED="0",
                   GOPROXY="https://proxy.golang.org", GOSUMDB="sum.golang.org",
                   GOPRIVATE="", GONOSUMDB="", GONOPROXY="", GOINSECURE="",
                   PATH=str(work / "go/bin") + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
                   GOOS="linux", GOARCH=arch, GOAMD64="v1", GOARM64="v8.0", GOEXPERIMENT="",
                   GOFLAGS="-modcacherw", GOPATH=str(work / "gopath"),
                   GOMODCACHE=str(work / "modules"), GOCACHE=str(work / "cache"),
                   GOBIN=str(work / "bin"), GOROOT=str(work / "go"),
                   GOMAXPROCS=str(min(os.cpu_count() or 1, 4)))
        if run([go, "env", "GOVERSION"], env=env, capture=True).stdout.strip() != GO_VERSION:
            raise ValueError("The verified SDK reports an unexpected Go version")
        metadata = json.loads(run([go, "mod", "download", "-json", MODULE + "@" + VERSION],
                                  cwd=work, env=env, capture=True).stdout)
        validate_module(metadata)
        source = Path(metadata["Dir"])
        module_cache = (work / "modules").resolve()
        if not source.resolve().is_relative_to(module_cache):
            raise ValueError("Go returned a source directory outside its private cache")
        run([go, "mod", "download"], cwd=source, env=env)
        run([go, "mod", "verify"], cwd=source, env=env)
        # Exercise upstream signature/bundle verification using the patched compiler.
        run([go, "test", "-trimpath", "-mod=readonly", "-p", "2", *UPSTREAM_TESTS], cwd=source, env=env)
        # In this tiny audit module Cosign is a dependency, so `mod verify`
        # checks its extracted source tree too, including changes from tests.
        audit = work / "source-audit"
        audit.mkdir()
        (audit / "go.mod").write_text(
            f"module omnilaunch.invalid/cosign-source-audit\n\ngo 1.27.0\n\nrequire {MODULE} {VERSION}\n")
        run([go, "mod", "verify"], cwd=audit, env=env)
        flags = ("-buildid= "
                 f"-X sigs.k8s.io/release-utils/version.gitVersion={VERSION} "
                 f"-X sigs.k8s.io/release-utils/version.gitCommit={COMMIT} "
                 "-X sigs.k8s.io/release-utils/version.gitTreeState=clean "
                 f"-X sigs.k8s.io/release-utils/version.buildDate={SOURCE_TIME}")
        # Installing the exact module version preserves its genuine main-module
        # version in Go build info, as well as every imported dependency version.
        run([go, "install", "-trimpath", "-p", "2", "-ldflags", flags,
             MODULE + "/cmd/cosign@" + VERSION], cwd=work, env=env)
        binary = work / "bin/cosign"
        version = json.loads(run([binary, "version", "--json"], capture=True).stdout)
        validate_version(version, arch)
        build_info = run([go, "version", "-m", binary], env=env, capture=True).stdout
        if f"\tmod\t{MODULE}\t{VERSION}\t{SOURCE_SUM}" not in build_info:
            raise ValueError("Cosign binary lost its checksum-verified main-module version")
        run([go, "mod", "verify"], cwd=audit, env=env)
        shutil.copy2(binary, output / "cosign")
        shutil.copy2(metadata["Zip"], output / "cosign-source.zip")
        for name in ("LICENSE", "go.mod", "go.sum"):
            shutil.copy2(source / name, output / name)
        shutil.copy2(work / "go/LICENSE", output / "GO-LICENSE")
        (output / "build-info.txt").write_text(build_info)
        record = {"schema": 1, "module": MODULE, "version": VERSION, "commit": COMMIT,
                  "module_sum": SOURCE_SUM, "go_mod_sum": MOD_SUM, "go_version": GO_VERSION,
                  "architecture": arch, "sdk_url": sdk_url, "sdk_sha256": SDKS[arch][0],
                  "source_url": f"https://github.com/sigstore/cosign/tree/{COMMIT}",
                  "source_zip_sha256": digest(output / "cosign-source.zip"),
                  "binary_sha256": digest(output / "cosign"), "upstream_tests": list(UPSTREAM_TESTS),
                  "fixed_advisory": "https://pkg.go.dev/vuln/GO-2026-6859",
                  "binary_version": version}
        (output / "provenance.json").write_text(json.dumps(record, indent=2) + "\n")
        print(f"Built {MODULE}@{VERSION} with {GO_VERSION}; SHA-256 {record['binary_sha256']}")


def verified_output(output: Path) -> dict:
    record = json.loads((output / "provenance.json").read_text())
    expected = {"schema": 1, "module": MODULE, "version": VERSION, "commit": COMMIT,
                "module_sum": SOURCE_SUM, "go_mod_sum": MOD_SUM, "go_version": GO_VERSION}
    if any(record.get(key) != value for key, value in expected.items()):
        raise ValueError("Cosign build provenance does not match the reviewed source/compiler")
    binary = output / "cosign"
    if binary.is_symlink() or not binary.is_file() or digest(binary) != record.get("binary_sha256"):
        raise ValueError("Rebuilt Cosign binary checksum mismatch")
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(platform.machine())
    if record.get("architecture") != arch or arch not in SDKS:
        raise ValueError("Cosign build architecture does not match the image")
    return record


def install(output: Path) -> None:
    record = verified_output(output)
    # Artifact downloads do not preserve executable modes. Stage a checked copy
    # without modifying the read-only build context, and validate before replacing
    # an installed verifier. Recheck the copy before its first execution.
    with tempfile.TemporaryDirectory(prefix="omnilaunch-cosign-install-") as temporary:
        executable = Path(temporary) / "cosign"
        shutil.copyfile(output / "cosign", executable)
        if digest(executable) != record["binary_sha256"]:
            raise ValueError("Cosign changed while staging its verified build output")
        executable.chmod(0o755)
        version = json.loads(run([executable, "version", "--json"], capture=True).stdout)
        validate_version(version, record["architecture"])
        run(["install", "-m", "0755", executable, "/usr/bin/cosign"])
    run(["install", "-D", "-m", "0644", output / "LICENSE", "/usr/share/licenses/cosign/LICENSE"])
    run(["install", "-D", "-m", "0644", output / "GO-LICENSE", "/usr/share/licenses/cosign/GO-LICENSE"])
    run(["install", "-D", "-m", "0644", output / "provenance.json",
         "/usr/share/omnilaunch-os/cosign-security-rebuild.json"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("build", "install"), default="build", nargs="?")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sdk-archive", type=Path, help="Already downloaded SDK; the same checksum is mandatory")
    args = parser.parse_args(argv)
    if args.mode == "install":
        install(args.output)
    else:
        build(args.output, args.sdk_archive)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Cosign security rebuild failed: {error}") from error

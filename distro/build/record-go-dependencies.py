#!/usr/bin/python3
"""Record the package graph selected by a rebuilt container tool's actual Go settings."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


FEATURE_ENV = ("GOAMD64", "GOARM64", "GOARM", "GO386", "GOMIPS", "GOMIPS64",
               "GOPPC64", "GORISCV64", "GOWASM", "GOEXPERIMENT", "GOFIPS140")
CGO_ENV = ("CGO_CFLAGS", "CGO_CPPFLAGS", "CGO_CXXFLAGS", "CGO_LDFLAGS")
ABSENT_PACKAGE_TREES = (
    "github.com/docker/docker/daemon", "github.com/docker/docker/plugin",
    "golang.org/x/crypto/openpgp",
    "github.com/docker/distribution/registry/client", "github.com/docker/distribution/registry/proxy",
)


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def settings_for_graph(info: dict, module: str) -> tuple[dict, list[str]]:
    main_path = info.get("Path", "")
    if (info.get("Main", {}).get("Path") != module or not isinstance(main_path, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._~/-]*", main_path)
            or ".." in main_path.split("/")
            or not (main_path == module or main_path.startswith(module + "/"))):
        raise ValueError("The executable does not identify the expected prepared main module")
    settings = {}
    for item in info.get("Settings", []):
        if not isinstance(item, dict):
            raise ValueError("Ambiguous Go executable build settings")
        # runtime/debug.BuildSetting.Value uses json:",omitempty". A missing
        # Value encodes an actual empty string, notably for native CGO flags.
        # Preserve it to override ambient flags; explicit nonstrings stay invalid.
        key, value = item.get("Key"), item.get("Value", "")
        if not isinstance(key, str) or not key or not isinstance(value, str) or key in settings or "\0" in value:
            raise ValueError("Ambiguous Go executable build settings")
        settings[key] = value
    for name in ("GOOS", "GOARCH", "CGO_ENABLED"):
        if not settings.get(name):
            raise ValueError(f"The executable is missing its actual {name} setting")
    if settings["CGO_ENABLED"] not in ("0", "1"):
        raise ValueError("Invalid executable CGO setting")
    env = dict(os.environ)
    for name in (*FEATURE_ENV, *CGO_ENV):
        env.pop(name, None)
    env.update(GOTOOLCHAIN="local", GOENV="off", GOWORK="off", GOFLAGS="-mod=vendor",
               GOPROXY="off", GOSUMDB="off", GOPRIVATE="", GONOPROXY="", GONOSUMDB="", GOINSECURE="")
    for name in ("GOOS", "GOARCH", "CGO_ENABLED", *FEATURE_ENV, *CGO_ENV):
        if name in settings:
            env[name] = settings[name]
    flags = []
    if "-tags" in settings:
        flags.append("-tags=" + settings["-tags"])
    if "-compiler" in settings:
        if settings["-compiler"] != "gc":
            raise ValueError("Only the reviewed Go gc compiler is supported")
        flags.append("-compiler=gc")
    for name in ("-race", "-msan", "-asan"):
        if name in settings:
            if settings[name] not in ("true", "false"):
                raise ValueError("Invalid executable instrumentation setting")
            flags.append(name + "=" + settings[name])
    return env, flags


def source_inputs(root: Path) -> dict:
    paths = [root / "go.mod"]
    if (root / "go.sum").exists():
        paths.append(root / "go.sum")
    vendor = root / "vendor"
    if vendor.is_symlink() or not vendor.is_dir():
        raise ValueError("The prepared source must contain its real, verified vendor tree")
    paths.extend(sorted(vendor.rglob("*")))
    files = {}
    for path in paths:
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Unexpected source input type: {path}")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = digest(path)
    return files


def check_packages(packages: list[str], main_path: str) -> None:
    if not packages or main_path not in packages or len(packages) != len(set(packages)):
        raise ValueError("Go did not return a complete, unambiguous package dependency list")
    forbidden = [name for name in packages if any(
        name == prefix or name.startswith(prefix + "/") for prefix in ABSENT_PACKAGE_TREES)]
    if forbidden:
        raise ValueError("Container tool includes reviewed vulnerable package paths requiring remediation: " + ", ".join(forbidden))


def record(binary: Path, root: Path, module: str, output: Path, go: str = "go") -> dict:
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("The actual rebuilt executable must be a regular file")
    output.mkdir(parents=True, exist_ok=True)
    (output / "go-dependency-evidence.json").unlink(missing_ok=True)
    baseline_env = dict(os.environ, GOTOOLCHAIN="local", GOENV="off", GOWORK="off")
    metadata = subprocess.run([go, "version", "-m", "-json", str(binary)], check=True,
                              capture_output=True, text=True, env=baseline_env, timeout=60)
    (output / "go-build-info.json").write_text(metadata.stdout)
    info = json.loads(metadata.stdout)
    env, flags = settings_for_graph(info, module)
    compiler = subprocess.run([go, "env", "GOVERSION"], check=True, capture_output=True,
                              text=True, env=env, timeout=60).stdout.strip()
    if compiler != info.get("GoVersion"):
        raise ValueError("Dependency evidence must use the executable's exact Go compiler version")
    before = source_inputs(root)
    (output / "go-input-hashes.json").write_text(json.dumps(before, sort_keys=True, indent=2) + "\n")
    command = [go, "list", "-deps", "-mod=vendor", *flags, info["Path"]]
    # A prior graph from the same repeatedly prepared path must not supply stale
    # package-index entries. Keep this read-only inspection's cache independent.
    with tempfile.TemporaryDirectory(prefix=".go-list-cache-", dir=output) as cache:
        env["GOCACHE"] = cache
        result = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=300)
    (output / "go-dependencies.txt").write_text(result.stdout)
    (output / "go-list.stderr").write_text(result.stderr)
    after = source_inputs(root)
    if before != after:
        changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
        raise ValueError("Dependency inspection modified module or vendor inputs: " + ", ".join(changed[:20]))
    result.check_returncode()
    packages = result.stdout.splitlines()
    check_packages(packages, info["Path"])
    evidence = {
        "schema": 1, "binary": binary.name, "binary_sha256": digest(binary),
        "binary_source": "Supplied executable; this alone does not establish Fedora RPM packaging.",
        "main_module": module, "main_package": info["Path"], "go_version": compiler,
        "go_settings": info["Settings"], "command": command,
        "package_count": len(packages), "dependencies_sha256": digest(output / "go-dependencies.txt"),
        "input_files": len(before), "input_hashes_sha256": digest(output / "go-input-hashes.json"),
        "dependency_cache": "Fresh temporary Go cache; no earlier package index reused.",
        "module_and_vendor_unchanged": True, "absent_package_trees": list(ABSENT_PACKAGE_TREES),
        "scope": "Actual executable settings and prepared source dependency selection; "
                 "not a vulnerability suppression, VEX statement or replacement for the complete image scan.",
    }
    (output / "go-dependency-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    return evidence


def extract_executable(rpm: Path, program: str, destination: Path) -> Path:
    if program not in ("podman", "buildah", "skopeo"):
        raise ValueError("Only the reviewed container tool executable may be extracted")
    stderr_path = destination / "rpm2cpio.stderr"
    with stderr_path.open("w") as errors:
        process = subprocess.Popen(["rpm2cpio", str(rpm)], stdout=subprocess.PIPE, stderr=errors)
        try:
            result = subprocess.run(["cpio", "--extract", "--quiet", "--make-directories",
                                     "--no-absolute-filenames", "--no-preserve-owner", "./usr/bin/" + program],
                                    stdin=process.stdout, cwd=destination, capture_output=True,
                                    text=True, timeout=120)
        except BaseException:
            process.kill()
            process.wait(timeout=30)
            raise
        finally:
            process.stdout.close()
        try:
            code = process.wait(timeout=120)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=30)
            raise
    if code or result.returncode:
        raise ValueError("Cannot extract the built RPM executable: " + stderr_path.read_text() + result.stderr)
    binary = destination / "usr/bin" / program
    if binary.is_symlink() or not binary.is_file():
        raise ValueError("The built RPM lacks its expected regular executable")
    return binary


def find_module(build_dir: Path, module: str) -> Path:
    spec = importlib.util.spec_from_file_location("omnilaunch_prepared_source", Path(__file__).with_name("prepare-go-rpm.py"))
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper.find_module(build_dir, module)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--binary", type=Path)
    source.add_argument("--rpm", type=Path)
    parser.add_argument("--program", required=True, choices=("podman", "buildah", "skopeo"))
    parser.add_argument("--build-dir", required=True, type=Path)
    parser.add_argument("--module", required=True)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--go", default="go")
    args = parser.parse_args()
    root = find_module(args.build_dir, args.module)
    args.output.mkdir(parents=True, exist_ok=True)
    if args.rpm:
        with tempfile.TemporaryDirectory(prefix="rpm-executable-", dir=args.output) as temporary:
            binary = extract_executable(args.rpm, args.program, Path(temporary))
            evidence = record(binary, root, args.module, args.output, args.go)
        evidence["rpm"] = {"filename": args.rpm.name, "sha256": digest(args.rpm)}
        evidence["binary_source"] = "Executable extracted from the recorded RPM after its build and checks."
        (args.output / "go-dependency-evidence.json").write_text(json.dumps(evidence, indent=2) + "\n")
    else:
        record(args.binary, root, args.module, args.output, args.go)
    print(f"Recorded exact {args.program} executable settings and package dependencies; reviewed Docker/OpenPGP paths are absent")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise SystemExit(f"Go dependency evidence failed: {error}") from error

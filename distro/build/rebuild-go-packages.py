#!/usr/bin/python3
"""Rebuild verified Fedora SRPMs and install their RPM outputs without changing upgrade order."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse


GO_PACKAGES = {"gocryptfs", "ipp-usb", "toolbox", "skopeo", "buildah", "podman"}
ENGINE_PACKAGES = {"skopeo", "buildah", "podman"}
PYTHON_BUILDS = {
    "python-anyio": {"primary": "python3-anyio", "version": "4.14.2", "release": "0.fc44.omnilaunch.1"},
    "python-pillow": {"primary": "python3-pillow", "version": "13.0.0", "release": "0.fc44.omnilaunch.1"},
    "python-certifi": {"primary": "python3-certifi", "version": "2026.10.19", "release": "0.fc44.omnilaunch.1"},
}
PACKAGES = GO_PACKAGES | PYTHON_BUILDS.keys()
KEY_FINGERPRINT = "36F612DCF27F7D1A48A835E4DBFCF71C6D9F90A6"
BUILD_USER = "omnilaunch-rpm"
RELEASE_SUFFIX = ".omnilaunch.1"
RPM_FORMAT = "%{NAME}\t%{EPOCHNUM}\t%{VERSION}\t%{RELEASE}\t%{ARCH}\t%{SOURCEPACKAGE}\t%{SOURCERPM}\n"
BUILD_USER_PROBE = """import ctypes, json, os, resource, stat, sys, tempfile
from pathlib import Path
uid, gid = os.geteuid(), os.getegid()
if uid == 0 or (uid, gid) != (int(sys.argv[1]), int(sys.argv[2])):
    raise SystemExit(f"RPM build must run as the unprivileged builder; observed uid={uid}, gid={gid}")
soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
if hard != resource.RLIM_INFINITY and hard < 4096:
    raise SystemExit(f"RPM builder requires hard RLIMIT_NOFILE >= 4096; observed soft={soft}, hard={hard}")
if soft != resource.RLIM_INFINITY and soft < 4096:
    resource.setrlimit(resource.RLIMIT_NOFILE, (4096, hard))
verified = resource.getrlimit(resource.RLIMIT_NOFILE)
mounts = []
for line in Path("/proc/self/mountinfo").read_text().splitlines():
    left, right = line.split(" - ", 1)
    fields = left.split()
    if fields[4] in ("/", "/tmp"):
        mounts.append((len(fields[4]), int(fields[0]), right.split()[0]))
filesystem = max(mounts)[2]
libc = ctypes.CDLL(None, use_errno=True)
rename = libc.renameat2
rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
with tempfile.TemporaryDirectory(prefix="rpm-whiteout-", dir="/tmp") as directory:
    root = Path(directory)
    for flags in (4, 5):
        source, destination = root / f"before-{flags}", root / f"after-{flags}"
        source.write_bytes(b"whiteout check")
        if rename(-100, os.fsencode(source), -100, os.fsencode(destination), flags):
            raise SystemExit(f"RPM test /tmp ({filesystem}) cannot rename whiteouts: {os.strerror(ctypes.get_errno())}")
        whiteout = source.lstat()
        if not stat.S_ISCHR(whiteout.st_mode) or whiteout.st_rdev != 0 or destination.read_bytes() != b"whiteout check":
            raise SystemExit("RPM test filesystem failed to preserve rename-whiteout semantics")
print(json.dumps({"uid": uid, "gid": gid, "nofile_before": [soft, hard], "nofile_verified": list(verified),
                  "test_tmpdir": "/tmp", "test_filesystem": filesystem, "whiteout_flags_verified": [4, 5]}))
"""


def run(argv, *, capture=False, check=True, log=None, user=False):
    args = [str(arg) for arg in argv]
    if user:
        args = ["runuser", "-u", BUILD_USER, "--", *args]
    if log is None:
        return subprocess.run(args, check=check, text=True,
                              stdout=subprocess.PIPE if capture else None)
    with Path(log).open("w") as output:
        process = subprocess.Popen(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            output.write(line)
        code = process.wait()
    if check and code:
        raise subprocess.CalledProcessError(code, args)
    return subprocess.CompletedProcess(args, code)


def digest(path):
    checksum = hashlib.sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def read_sources(path, *, ecosystem="go"):
    data = json.loads(Path(path).read_text())
    if (data.get("schema") != 1 or data.get("fedora") != 44 or data.get("fedora_key_fingerprint") != KEY_FINGERPRINT):
        raise ValueError("Unrecognized Fedora source manifest or signing key")
    if ecosystem == "go" and data.get("go_minimum") == "1.26.11":
        expected_packages = GO_PACKAGES
    elif ecosystem == "python" and data.get("ecosystem") == "python":
        expected_packages = PYTHON_BUILDS.keys()
    else:
        raise ValueError("Unrecognized package ecosystem or reviewed toolchain")
    packages = data.get("packages", [])
    if len(packages) != len(expected_packages) or {p.get("name") for p in packages} != expected_packages:
        raise ValueError("The complete reviewed Fedora package set is required")
    for package in packages:
        for key in ("name", "version", "release", "epoch"):
            if not isinstance(package.get(key), str) or not re.fullmatch(r"[A-Za-z0-9.+_~-]+", package[key]):
                raise ValueError(f"Invalid package {key}")
        if not package["epoch"].isdigit() or not package["release"].endswith(".fc44"):
            raise ValueError("Unexpected Fedora package epoch or release")
        if not re.fullmatch(r"[0-9a-f]{64}", package.get("sha256", "")):
            raise ValueError("Every source RPM requires a pinned SHA-256")
        if type(package.get("size")) is not int or not 0 < package["size"] <= 512 * 1024 * 1024:
            raise ValueError("Every source RPM requires a bounded exact byte size")
        expected = (f'https://kojipkgs.fedoraproject.org/packages/{package["name"]}/'
                    f'{package["version"]}/{package["release"]}/data/signed/6d9f90a6/src/'
                    f'{package["name"]}-{package["version"]}-{package["release"]}.src.rpm')
        if package.get("url") != expected:
            raise ValueError("Source RPM must use the exact reviewed Fedora-signed Koji path")
        if ecosystem == "python":
            if package.get("build") != PYTHON_BUILDS[package["name"]]:
                raise ValueError("Python RPM output must match its reviewed version and upgrade ordering")
        elif "build" in package:
            raise ValueError("Go maintenance rebuilds must preserve the original source version")
    return data


def expected_build(package):
    if package["name"] in PYTHON_BUILDS:
        if package.get("build") != PYTHON_BUILDS[package["name"]]:
            raise ValueError("Python RPM no longer matches its reviewed output identity")
        return package["build"]
    if package["name"] not in GO_PACKAGES or "build" in package:
        raise ValueError("Unrecognized maintenance rebuild output")
    return {"primary": package["name"], "version": package["version"],
            "release": package["release"] + RELEASE_SUFFIX}


def rpm_metadata(path):
    fields = run(["rpm", "-qp", "--qf", RPM_FORMAT, path], capture=True).stdout.strip().split("\t")
    if len(fields) != 7:
        raise ValueError(f"Unexpected RPM metadata: {path}")
    return dict(zip(("name", "epoch", "version", "release", "arch", "source", "sourcerpm"), fields))


def verify_source_metadata(actual, expected):
    for key in ("name", "epoch", "version", "release"):
        if actual.get(key) != expected[key]:
            raise ValueError(f"Source RPM {key} does not match its pin")
    if actual.get("source") != "1":
        raise ValueError("Expected a source RPM, not a binary package")


def signature_ok(output):
    return bool(re.search(r"signature[^\n]*:\s*OK\b", output, re.IGNORECASE)) and not re.search(
        r"\b(?:NOKEY|NOT OK|BAD|UNTRUSTED)\b", output, re.IGNORECASE)


def validate_compiler(go_version):
    # Fedora 44's signed golang-bin 1.26.11-2.fc44 reports this exact experiment
    # suffix in both GOVERSION and executable build metadata. Keep it intact in
    # provenance while validating the stable compiler release beneath it.
    match = re.fullmatch(r"go(\d+)\.(\d+)\.(\d+)(?:-X:nodwarf5)?", go_version)
    if not match or tuple(map(int, match.groups()[:2])) != (1, 26) or int(match[3]) < 11:
        raise ValueError("A reviewed Fedora Go 1.26 compiler at least 1.26.11 is required; "
                         f"review any new minor branch or experiment suffix (observed {go_version!r})")


def prepare_keyring(directory):
    key = Path("/etc/pki/rpm-gpg/RPM-GPG-KEY-fedora-44-primary")
    gnupg = directory / "gnupg"
    gnupg.mkdir(mode=0o700)
    output = run(["gpg", "--batch", "--homedir", gnupg, "--with-colons", "--show-keys", key], capture=True).stdout
    fingerprints = []
    waiting = False
    for line in output.splitlines():
        fields = line.split(":")
        if fields[0] == "pub":
            waiting = True
        elif fields[0] == "fpr" and waiting:
            fingerprints.append(fields[9])
            waiting = False
    if fingerprints != [KEY_FINGERPRINT]:
        raise ValueError("The packaged Fedora key does not match Fedora 44's published fingerprint")
    keyring = directory / "rpmdb"
    keyring.mkdir()
    run(["rpmkeys", "--dbpath", keyring, "--import", key])
    return keyring


def download_source(package, destination, keyring):
    run(["curl", "--disable", "--fail", "--location", "--proto", "=https", "--proto-redir", "=https",
         "--retry", "4", "--connect-timeout", "30", "--max-time", "900",
         "--max-filesize", package["size"],
         "--output", destination, package["url"]])
    if destination.stat().st_size != package["size"] or digest(destination) != package["sha256"]:
        raise ValueError(f'Source RPM size or digest mismatch: {package["name"]}')
    output = run(["rpmkeys", "--dbpath", keyring, "--checksig", "--verbose", destination], capture=True).stdout
    if not signature_ok(output):
        raise ValueError(f'Source RPM lacks a valid Fedora signature: {package["name"]}')
    verify_source_metadata(rpm_metadata(destination), package)


def build_dependencies(spec, topdir, *, source_rpm=False):
    args = ["dnf", "-y", "--repo=fedora", "--repo=updates", "--setopt=install_weak_deps=False", "builddep"]
    if source_rpm:
        args += ["--srpm", spec]
    else:
        args += ["--define", f"_topdir {topdir}", "--spec", spec]
    run(args)


def rpm_build(spec, topdir, logs, *, retain_sources=False):
    # RPM documents exit 11 for newly generated BuildRequires. All other failures stop the build.
    # RPM 6 otherwise removes the prepared tree immediately after packaging.
    # Keep the exact native engine sources until dependency evidence is recorded;
    # the caller removes this package's temporary topdir after exporting evidence.
    cleanup_options = ["--noclean"] if retain_sources else []
    for attempt in range(1, 6):
        for previous in (topdir / "SRPMS").glob("*.buildreqs.nosrc.rpm"):
            previous.unlink()
        result = run(["rpmbuild", "-ba", *cleanup_options, "--define", f"_topdir {topdir}", spec], user=True,
                     check=False, log=logs / f"build-{attempt}.log")
        if result.returncode == 0:
            return
        if result.returncode != 11:
            raise RuntimeError(f"RPM build/check failed with exit {result.returncode}: {spec.name}")
        requirements = list((topdir / "SRPMS").glob("*.buildreqs.nosrc.rpm"))
        if len(requirements) != 1:
            raise RuntimeError("RPM reported missing dynamic requirements without a unique requirements RPM")
        build_dependencies(requirements[0], topdir, source_rpm=True)
    raise RuntimeError("Dynamic BuildRequires did not converge after five attempts")


def build(source_dir, output):
    import pwd

    manifest = read_sources(source_dir / "go-srpm-sources.json")
    python_manifest = read_sources(source_dir / "python-srpm-sources.json", ecosystem="python")
    if run(["rpm", "--eval", "%{fedora}"], capture=True).stdout.strip() != "44":
        raise ValueError("These reviewed rebuilds require a Fedora 44 build root")
    go_version = run(["go", "env", "GOVERSION"], capture=True).stdout.strip()
    validate_compiler(go_version)
    os.environ.update(GOTOOLCHAIN="local", GOPROXY="https://proxy.golang.org", GOSUMDB="sum.golang.org",
                      GOMAXPROCS=str(min(os.cpu_count() or 1, 4)))
    if output.exists() and any(output.iterdir()):
        raise ValueError("RPM output directory must be empty")
    for name in ("rpms", "sources", "logs"):
        (output / name).mkdir(parents=True, exist_ok=True)
    builder = pwd.getpwnam(BUILD_USER)
    # runuser resets the soft limit before PAM; the inherited hard limit must
    # still allow gocryptfs's original tests to request at least 4096 descriptors.
    environment = json.loads(run(["python3", "-c", BUILD_USER_PROBE, builder.pw_uid, builder.pw_gid],
                                 user=True, capture=True).stdout)
    print("Unprivileged RPM build environment: " + json.dumps(environment), flush=True)
    (output / "logs" / "build-environment.json").write_text(json.dumps(environment, indent=2) + "\n")
    records = []
    with tempfile.TemporaryDirectory(prefix="omnilaunch-srpm-", dir="/var/tmp") as temporary:
        temporary = Path(temporary)
        temporary.chmod(0o755)
        keyring = prepare_keyring(temporary)
        for package in manifest["packages"] + python_manifest["packages"]:
            name = package["name"]
            print(f"==> Rebuilding Fedora package {name} with reviewed security changes", flush=True)
            original = output / "sources" / Path(urllib.parse.urlsplit(package["url"]).path).name
            download_source(package, original, keyring)
            topdir = temporary / name
            topdir.mkdir()
            os.chown(topdir, builder.pw_uid, builder.pw_gid)
            for subdir in ("BUILD", "BUILDROOT", "RPMS", "SOURCES", "SPECS", "SRPMS"):
                directory = topdir / subdir
                directory.mkdir()
                os.chown(directory, builder.pw_uid, builder.pw_gid)
            logs = output / "logs" / name
            logs.mkdir()
            run(["rpm", "-i", "--define", f"_topdir {topdir}", original], user=True)
            specs = list((topdir / "SPECS").glob("*.spec"))
            if len(specs) != 1 or specs[0].name != f"{name}.spec":
                raise ValueError(f"Expected the original {name}.spec in the source RPM")
            spec = specs[0]
            record = topdir / "remediation.json"
            arguments = ["--package", name, "--spec", spec, "--sources", topdir / "SOURCES",
                         "--release", package["release"], "--version", package["version"], "--record", record]
            if name in GO_PACKAGES:
                build_dependencies(spec, topdir)
                run(["rpmbuild", "-bp", "--define", f"_topdir {topdir}", spec], user=True, log=logs / "prep.log")
                helper = "prepare-go-rpm.py"
                arguments += ["--build-dir", topdir / "BUILD"]
            else:
                # Replace the reviewed upstream Python source before the original %prep runs.
                helper = "prepare-python-rpm.py"
            run(["python3", source_dir / helper, *arguments], user=True, log=logs / "remediation.log")
            build_dependencies(spec, topdir)
            rpm_build(spec, topdir, logs, retain_sources=name in ENGINE_PACKAGES)
            expected = expected_build(package)
            outputs = []
            for binary in sorted((topdir / "RPMS").rglob("*.rpm")):
                metadata = rpm_metadata(binary)
                if metadata["name"].endswith(("-debuginfo", "-debugsource")):
                    continue
                if (metadata["epoch"], metadata["version"], metadata["release"]) != (
                        package["epoch"], expected["version"], expected["release"]):
                    raise ValueError(f"Rebuilt package does not match its reviewed RPM identity: {binary}")
                target = output / "rpms" / binary.name
                shutil.copy2(binary, target)
                outputs.append({**metadata, "filename": binary.name, "sha256": digest(target)})
            if not any(item["name"] == expected["primary"] for item in outputs):
                raise ValueError(f"The rebuild did not produce its primary package: {expected['primary']}")
            dependency_evidence = None
            if name in ENGINE_PACKAGES:
                primary = [item for item in outputs if item["name"] == name]
                if len(primary) != 1:
                    raise ValueError("The native container tool RPM must be unambiguous")
                evidence_dir = topdir / "dependency-evidence"
                remediation = json.loads(record.read_text())
                run(["python3", source_dir / "record-go-dependencies.py", "--rpm",
                     output / "rpms" / primary[0]["filename"], "--program", name,
                     "--build-dir", topdir / "BUILD", "--module", remediation["main_module"],
                     "--output", evidence_dir], user=True, log=logs / "dependency-evidence.log")
                for evidence_file in evidence_dir.iterdir():
                    if evidence_file.is_symlink() or not evidence_file.is_file():
                        raise ValueError("Unexpected dependency evidence output")
                    shutil.copy2(evidence_file, logs / evidence_file.name)
                dependency_evidence = json.loads((evidence_dir / "go-dependency-evidence.json").read_text())
            rebuilt_sources = list((topdir / "SRPMS").glob("*.src.rpm"))
            if len(rebuilt_sources) != 1:
                raise ValueError("The complete patched source RPM is required")
            source_rpm = rebuilt_sources[0]
            shutil.copy2(source_rpm, output / "sources" / source_rpm.name)
            shutil.copy2(record, output / "sources" / f"{name}-remediation.json")
            shutil.copy2(spec, output / "sources" / spec.name)
            records.append({"source": package, "remediation": json.loads(record.read_text()), "rpms": outputs,
                            "rebuilt_source": {"filename": source_rpm.name, "sha256": digest(source_rpm)},
                            "dependency_evidence": dependency_evidence})
            shutil.rmtree(topdir)
    (output / "provenance.json").write_text(json.dumps(
        {"schema": 1, "fedora": 44, "go_version": go_version, "build_environment": environment,
         "packages": records}, indent=2) + "\n")


def select_rpms(output, provenance, compare):
    if provenance.get("schema") != 1 or provenance.get("fedora") != 44:
        raise ValueError("Unexpected security rebuild provenance")
    if len(provenance["packages"]) != len(PACKAGES) or {p["source"]["name"] for p in provenance["packages"]} != PACKAGES:
        raise ValueError("Security rebuild provenance is incomplete")
    selected = []
    filenames = set()
    for package in provenance["packages"]:
        source = package["source"]
        expected = expected_build(source)
        if not any(binary["name"] == expected["primary"] for binary in package["rpms"]):
            raise ValueError("Security rebuild lacks its primary package")
        for binary in package["rpms"]:
            filename = binary["filename"]
            if Path(filename).name != filename or not filename.endswith(".rpm"):
                raise ValueError("Unsafe rebuilt package filename")
            if filename in filenames:
                raise ValueError("Duplicate rebuilt package output")
            filenames.add(filename)
            expected_source = f'{source["name"]}-{expected["version"]}-{expected["release"]}.src.rpm'
            if (binary["epoch"], binary["version"], binary["release"], binary["sourcerpm"]) != (
                    source["epoch"], expected["version"], expected["release"], expected_source):
                raise ValueError("Rebuilt RPM no longer matches its reviewed Fedora source")
            path = output / "rpms" / filename
            if path.is_symlink() or digest(path) != binary["sha256"]:
                raise ValueError(f"Rebuilt RPM checksum mismatch: {filename}")
            actual = rpm_metadata(path)
            if any(actual[key] != binary[key] for key in actual):
                raise ValueError(f"Rebuilt RPM metadata mismatch: {filename}")
            installed = run(["rpm", "-q", "--qf", "%{EPOCHNUM}\t%{VERSION}\t%{RELEASE}\n", binary["name"]],
                            capture=True, check=False)
            if installed.returncode == 1:
                continue  # Do not install optional tests, remote clients or debug subpackages.
            installed.check_returncode()
            values = [tuple(line.split("\t")) for line in installed.stdout.strip().splitlines()]
            if not values or any(len(value) != 3 for value in values):
                raise ValueError("Invalid installed RPM version metadata")
            candidate = tuple(binary[key] for key in ("epoch", "version", "release"))
            if all(compare(candidate, value) > 0 for value in values):
                selected.append((path, binary))
    return selected


def smoke_package(name, arguments):
    if name == "toolbox":
        # Fedora's Toolbx ELF uses /run/host in PT_INTERP and RUNPATH. Its
        # tmpfiles rule creates that alias after boot, while image builds do
        # not run systemd. Exercise the installed ELF through the native
        # loader without changing its runtime interpreter or /run contents.
        loaders = {"x86_64": "/lib64/ld-linux-x86-64.so.2",
                   "aarch64": "/lib/ld-linux-aarch64.so.1"}
        architecture = platform.machine()
        if architecture not in loaders:
            raise ValueError(f"Unreviewed Toolbox smoke-test architecture: {architecture}")
        run([loaders[architecture], "/usr/bin/toolbox", *arguments])
    else:
        run([name, *arguments])


def install(output):
    import rpm  # Fedora's comparison semantics, including epochs and numeric Release segments.

    if run(["rpm", "--eval", "%{fedora}"], capture=True).stdout.strip() != "44":
        raise ValueError("These reviewed rebuilds can only be installed in Fedora 44")
    provenance = json.loads((output / "provenance.json").read_text())
    selected = select_rpms(output, provenance, rpm.labelCompare)
    if selected:
        # Local RPMs were produced by the verified source stage and hashed above. Repository
        # signature checks remain enabled; no unsigned remote packages or forced downgrades.
        run(["dnf", "-y", "upgrade", *[path for path, _ in selected]])
        for _, binary in selected:
            actual = run(["rpm", "-q", "--qf", "%{EPOCHNUM}\t%{VERSION}\t%{RELEASE}\n", binary["name"]],
                         capture=True).stdout.strip().splitlines()
            expected = "\t".join(binary[key] for key in ("epoch", "version", "release"))
            if actual != [expected]:
                raise ValueError(f'The rebuilt package was not installed as requested: {binary["name"]}')
    smokes = {"gocryptfs": ["-version"], "ipp-usb": ["version"], "toolbox": ["--version"],
              "skopeo": ["--version"], "buildah": ["--version"], "podman": ["--version"]}
    installed = {}
    for name, args in smokes.items():
        installed[name] = run(["rpm", "-q", "--qf", "%{NEVRA}\n", name], capture=True).stdout.strip()
        smoke_package(name, args)
    for source, expected in PYTHON_BUILDS.items():
        name = expected["primary"]
        installed[name] = run(["rpm", "-q", "--qf", "%{NEVRA}\n", name], capture=True).stdout.strip()
        run(["python3", Path(__file__).with_name("check-python-security.py"), "--package", source,
             "--minimum-version", expected["version"]])
    destination = Path("/usr/share/omnilaunch-os")
    destination.mkdir(parents=True, exist_ok=True)
    provenance["installed_packages"] = installed
    provenance["upgraded_packages"] = [binary["name"] for _, binary in selected]
    (destination / "go-security-rebuilds.json").write_text(json.dumps(provenance, indent=2) + "\n")
    run(["dnf", "clean", "all"])


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("build", "install"))
    parser.add_argument("--source-dir", type=Path, default=Path(__file__).parent)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        parser.error("Only the disposable build stage or image installation stage may run this command")
    if args.mode == "build":
        build(args.source_dir, args.output)
    else:
        install(args.output)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        raise SystemExit(f"Security RPM rebuild failed: {error}") from error

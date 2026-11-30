#!/usr/bin/python3
"""Prepare narrowly patched Fedora Go SRPMs, preserving their packaging and checks.

The caller verifies the original source RPM and runs its original %prep first.
This helper resolves only reviewed dependency floors, verifies Go module checksums,
and carries the resulting vendor overlay into the rebuilt SRPM. The standalone
apply-overlay command is also included as an SRPM source so subsequent rebuilds
need neither OmniLaunch nor a network connection to apply the recorded patch.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


class PreparationError(ValueError):
    pass


MODULE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._~/-]*$")
SECTION = re.compile(r"^%(?:generate_buildrequires|build|install|check|clean|files|changelog|package|description|pre|post|preun|postun|pretrans|posttrans|trigger\w*)\b", re.M)


def version_key(value: str) -> tuple:
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:-([^+]+))?(?:\+[^\s]+)?", value)
    if not match:
        raise PreparationError(f"Unrecognized Go version: {value!r}")
    major, minor, patch, prerelease = match.groups()
    # A release follows any prerelease or pseudo-version with the same base.
    parts = tuple((0, int(x)) if x.isdigit() else (1, x)
                  for x in (prerelease or "").split("."))
    return int(major), int(minor), int(patch), prerelease is None, parts


def module_name(path: Path) -> str | None:
    if not path.is_file() or path.is_symlink():
        return None
    with path.open(encoding="utf-8") as stream:
        text = stream.read(1024 * 1024 + 1)
    if len(text) > 1024 * 1024:
        raise PreparationError("go.mod exceeds the permitted size")
    match = re.search(r'^module\s+"?([^"\s]+)"?\s*(?://[^\n]*)?$', text, re.M)
    return match.group(1) if match else None


def find_module(build_dir: Path, expected: str) -> Path:
    if not MODULE.fullmatch(expected) or ".." in expected.split("/"):
        raise PreparationError("Invalid expected module path")
    if build_dir.is_symlink() or not build_dir.is_dir():
        raise PreparationError("Build root must be a real directory")
    found = []
    count = 0
    for directory, dirs, files in os.walk(build_dir, followlinks=False):
        dirs[:] = [name for name in dirs if name not in ("vendor", ".git", ".hg")
                   and not (Path(directory) / name).is_symlink()]
        count += len(dirs) + len(files)
        if count > 300_000:
            raise PreparationError("Build tree exceeds the permitted entry count")
        candidate = Path(directory) / "go.mod"
        if "go.mod" in files and module_name(candidate) == expected:
            found.append(candidate.parent)
    if len(found) != 1:
        raise PreparationError(f"Expected one prepared module {expected}, found {len(found)}")
    return found[0]


def run_go(arguments: list[str], cwd: Path) -> str:
    env = dict(os.environ)
    env.update(GOTOOLCHAIN="local", GOPROXY="https://proxy.golang.org", GOSUMDB="sum.golang.org",
               GOPRIVATE="", GONOSUMDB="", GONOPROXY="", GOINSECURE="", GOFLAGS="-mod=mod")
    result = subprocess.run(["go", *arguments], cwd=cwd, env=env, capture_output=True,
                            text=True, timeout=1200)
    if result.returncode:
        raise PreparationError(f"go {' '.join(arguments)} failed:\n{result.stderr[-12000:]}")
    return result.stdout


def module_graph(root: Path) -> dict:
    text = run_go(["list", "-m", "-json", "all"], root)
    decoder = json.JSONDecoder()
    modules = {}
    while text.strip():
        text = text.lstrip()
        item, end = decoder.raw_decode(text)
        text = text[end:]
        name = item.get("Path")
        if not isinstance(name, str) or name in modules:
            raise PreparationError("Go returned ambiguous module metadata")
        modules[name] = {key: item[key] for key in ("Path", "Version", "Main", "Sum", "GoModSum", "Replace")
                         if key in item}
    return modules


def dependency_changes(graph: dict, targets: dict) -> list[str]:
    changes = []
    for name, target in sorted(targets.items()):
        if name not in graph:
            raise PreparationError(f"Reviewed dependency is missing from the source graph: {name}")
        item = graph[name]
        if item.get("Main") or item.get("Replace"):
            raise PreparationError(f"Cannot silently rewrite main/replaced dependency: {name}")
        if version_key(item.get("Version", "")) < version_key(target):
            changes.append(f"{name}@{target}")
    return changes


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def vendor_files(directory: Path) -> dict:
    if directory.is_symlink() or not directory.is_dir():
        raise PreparationError("Vendor tree must be a real directory")
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise PreparationError(f"Vendor tree contains a link or special file: {path}")
        if path.is_file():
            result[path.relative_to(directory).as_posix()] = file_digest(path)
    return result


def audit_vendor(root: Path, omissions: dict | None = None) -> dict:
    """Never erase Fedora or upstream vendor patches while refreshing modules."""
    omissions = omissions or {}
    original = vendor_files(root / "vendor")
    with tempfile.TemporaryDirectory(prefix=".omnilaunch-vendor-audit-", dir=root.parent) as temporary:
        baseline = Path(temporary) / "vendor"
        run_go(["mod", "vendor", "-o", str(baseline)], root)
        regenerated = vendor_files(baseline)
    for name, digest in omissions.items():
        path = PurePosixPath(name)
        if (path.is_absolute() or ".." in path.parts or "\\" in name
                or name in original or regenerated.get(name) != digest):
            raise PreparationError(f"The reviewed vendor omission changed and requires review: {name}")
    differences = sorted(name for name in original.keys() | regenerated.keys()
                         if original.get(name) != regenerated.get(name) and name not in omissions)
    if differences:
        raise PreparationError("Existing vendor modifications require an explicit reviewed rebase; "
                               "refusing to overwrite: " + ", ".join(differences[:30]))
    return {"method": "Exact file SHA-256 comparison against checksum-verified original module regeneration",
            "files": len(original),
            "preserved_omissions": omissions,
            "original_tree_sha256": hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest()}


def preserve_vendor_omissions(root: Path, omissions: dict) -> None:
    for name, digest in omissions.items():
        path = root / "vendor" / name
        if path.is_symlink() or file_digest(path) != digest:
            raise PreparationError(f"Updated vendor omission needs an explicit reviewed rebase: {name}")
        path.unlink()


def verify_source_review(config: dict, args, root: Path, spec_text: str) -> dict:
    review = config.get("source_review", {})
    if ((review.get("version"), review.get("release")) != (args.version, args.release)
            or review.get("spec_sha256") != hashlib.sha256(spec_text.encode()).hexdigest()):
        raise PreparationError("The exact Fedora spec/version/release needs a new source and patch review")
    for name, digest in review.get("patches", {}).items():
        if Path(name).name != name or file_digest(args.sources / name) != digest:
            raise PreparationError(f"Fedora patch does not match its reviewed contents: {name}")
    verify_application_files(root, review)
    return review


def verify_application_files(root: Path, review: dict) -> None:
    for name, digest in review.get("application_files", {}).items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name:
            raise PreparationError("Invalid reviewed application source path")
        source = root.joinpath(*path.parts)
        if source.is_symlink() or file_digest(source) != digest:
            raise PreparationError(f"Application security source does not match the reviewed fix: {name}")


def verify_backport_files(root: Path, backport: dict, side: str) -> None:
    for name, digest in backport[side].items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name or name.startswith("vendor/"):
            raise PreparationError("Invalid reviewed application backport path")
        source = root.joinpath(*path.parts)
        if source.is_symlink() or file_digest(source) != digest:
            raise PreparationError(f"Application backport {side} hash does not match reviewed source: {name}")


def verify_backport_payloads(sources: Path, backports: list[dict]) -> None:
    for backport in backports:
        name = backport["file"]
        if Path(name).name != name or not name.endswith(".patch"):
            raise PreparationError("Invalid application backport filename")
        patch = sources / name
        if patch.is_symlink() or file_digest(patch) != backport["sha256"]:
            raise PreparationError(f"Application backport checksum mismatch: {name}")


def verify_backports(root: Path, sources: Path, backports: list[dict]) -> None:
    verify_backport_payloads(sources, backports)
    for backport in backports:
        verify_backport_files(root, backport, "before")


def apply_backports(root: Path, sources: Path, backports: list[dict]) -> None:
    verify_backports(root, sources, backports)
    for backport in backports:
        result = subprocess.run(["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-i",
                                 str((sources / backport["file"]).resolve())], cwd=root,
                                capture_output=True, text=True, timeout=60)
        if result.returncode:
            raise PreparationError("Reviewed application backport failed: " + result.stdout[-4000:]
                                   + result.stderr[-4000:])
        verify_backport_files(root, backport, "after")


def tag_prepared_source(root: Path, version: str) -> dict:
    """Attribute the verified source version without hiding packaging modifications."""
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise PreparationError("A reviewed stable source version is required for the local build tag")

    def git(*arguments, check=True):
        return subprocess.run(["git", "-C", str(root), *arguments], capture_output=True,
                              text=True, check=check, timeout=30)

    top = Path(git("rev-parse", "--show-toplevel").stdout.strip())
    if top.resolve() != root.resolve():
        raise PreparationError("Refusing to tag a repository outside the prepared source root")
    revision = git("rev-parse", "HEAD").stdout.strip()
    timestamp = git("show", "-s", "--format=%cI", "HEAD").stdout.strip()
    tag = "v" + version
    existing = git("rev-parse", "--verify", "--quiet", "refs/tags/" + tag + "^{}", check=False)
    if existing.returncode == 0:
        if existing.stdout.strip() != revision:
            raise PreparationError("An existing source-version tag refers to different source")
    elif existing.returncode == 1:
        git("tag", tag, "HEAD")
    else:
        raise PreparationError("Cannot inspect the local source-version tag")
    if git("rev-parse", "HEAD").stdout.strip() != revision:
        raise PreparationError("Source-version attribution unexpectedly changed the packaging revision")
    return {"tag": tag, "packaging_revision": revision, "packaging_commit_time": timestamp,
            "history": "Fedora autosetup synthetic packaging history; not the upstream commit. "
                       "The tag identifies the verified signed-SRPM source version. "
                       "Go retains the packaging revision/time, +dirty and imported module versions."}


def apply_recorded_source(build_dir: Path, module: str, record_path: Path,
                          archive_path: Path | None) -> None:
    record = json.loads(record_path.read_text())
    review = record.get("source_review", {})
    if (record.get("schema") != 1 or record.get("main_module") != module
            or review.get("version") != record.get("version")):
        raise PreparationError("The source remediation record does not match the prepared module")
    root = find_module(build_dir, module)
    verify_application_files(root, review)
    overlay_digest = record.get("vendor_overlay_sha256")
    if (archive_path is None) != (overlay_digest is None):
        raise PreparationError("The recorded vendor overlay is missing or unexpected")
    if archive_path is not None and file_digest(archive_path) != overlay_digest:
        raise PreparationError("Vendor overlay checksum does not match its source record")
    backports = record.get("application_patches", [])
    verify_backports(root, record_path.parent, backports)
    vendor_backports = record.get("vendor_patches", [])
    verify_backport_payloads(record_path.parent, vendor_backports)
    if vendor_backports and archive_path is None:
        raise PreparationError("Recorded vendor backports require their verified overlay")
    if record.get("main_source_tag"):
        if record["main_source_tag"].get("tag") != "v" + record["version"]:
            raise PreparationError("The local source-version tag does not match the reviewed source")
        tag_prepared_source(root, record["version"])
    apply_backports(root, record_path.parent, backports)
    if archive_path is not None:
        apply_overlay(build_dir, module, archive_path)
        for backport in vendor_backports:
            verify_backport_files(root / "vendor", backport, "after")


def write_overlay(root: Path, destination: Path) -> None:
    if not (root / "vendor").is_dir() or (root / "vendor").is_symlink():
        raise PreparationError("Go did not produce a regular vendor directory")
    paths = [root / "go.mod"]
    if (root / "go.sum").exists():
        paths.append(root / "go.sum")
    paths.extend(sorted((root / "vendor").rglob("*")))
    paths.append(root / "vendor")
    with destination.open("wb") as raw, gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode="w", format=tarfile.PAX_FORMAT) as archive:
            for path in sorted(paths):
                if path.is_symlink() or not (path.is_file() or path.is_dir()):
                    raise PreparationError(f"Vendor tree contains a link or special file: {path}")
                member = archive.gettarinfo(str(path), arcname=path.relative_to(root).as_posix())
                member.uid = member.gid = member.mtime = 0
                member.uname = member.gname = ""
                member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
                if member.isfile():
                    with path.open("rb") as stream:
                        archive.addfile(member, stream)
                else:
                    archive.addfile(member)


def apply_overlay(build_dir: Path, expected: str, archive_path: Path) -> None:
    root = find_module(build_dir, expected)
    with tempfile.TemporaryDirectory(prefix=".omnilaunch-vendor-", dir=root) as temporary:
        staged = Path(temporary)
        with tarfile.open(archive_path) as archive:
            members = archive.getmembers()
            if len(members) > 300_000 or sum(m.size for m in members) > 4 * 1024**3:
                raise PreparationError("Vendor overlay exceeds the permitted size")
            names = set()
            for member in members:
                name = member.name
                path = PurePosixPath(name)
                if (path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name
                        or any(ord(c) < 32 for c in name) or name in names
                        or (name not in ("go.mod", "go.sum", "vendor") and not name.startswith("vendor/"))
                        or not (member.isfile() or member.isdir())):
                    raise PreparationError(f"Invalid vendor overlay member: {name!r}")
                names.add(name)
            for member in members:
                target = staged.joinpath(*PurePosixPath(member.name).parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as source, target.open("xb") as output:
                        shutil.copyfileobj(source, output)
                    target.chmod(0o755 if member.mode & 0o111 else 0o644)
        if module_name(staged / "go.mod") != expected or not (staged / "vendor").is_dir():
            raise PreparationError("Overlay does not contain the expected module and vendor tree")
        vendor = root / "vendor"
        if vendor.is_symlink():
            raise PreparationError("Prepared vendor directory must not be a symbolic link")
        if vendor.exists():
            shutil.rmtree(vendor)
        os.replace(staged / "vendor", vendor)
        for name in ("go.mod", "go.sum"):
            if (staged / name).exists():
                os.replace(staged / name, root / name)


def patch_spec(text: str, package: str, release: str, toolchain: str, module: str,
               overlay: str | None, tag_main: bool = False,
               backports: list[dict] | None = None) -> str:
    backports = backports or []
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~^]*", release) or ".omnilaunch." in release:
        raise PreparationError("Invalid or already rebuilt RPM release")
    if re.search(r"^Source99\d\s*:", text, re.M) or len(backports) > 7:
        raise PreparationError("The original spec already uses reserved remediation sources")
    matches = list(re.finditer(r"^Release\s*:.*$", text, re.M))
    if len(matches) != 1:
        raise PreparationError("Expected one RPM Release declaration")
    marker = matches[0]
    toolchain_version = version_key(toolchain)
    next_branch = f"{toolchain_version[0]}.{toolchain_version[1] + 1}"
    text = text[:marker.start()] + f"Release: {release}.omnilaunch.1" + text[marker.end():]
    preamble_end = SECTION.search(text)
    if not preamble_end or preamble_end.group() != "%description":
        raise PreparationError("Cannot determine the end of the original main RPM preamble")
    headers = [f"BuildRequires: golang >= {toolchain}",
               f"BuildRequires: golang < {next_branch}",
               f"Source992: omnilaunch-{package}-remediation.json"]
    if overlay or tag_main or backports:
        headers.extend(["BuildRequires: python3", "Source991: omnilaunch-prepare-go-rpm.py"])
    if overlay:
        headers.append(f"Source990: {overlay}")
    if tag_main:
        headers.append("BuildRequires: git-core")
    if backports:
        headers.append("BuildRequires: patch")
        headers.extend(f"Source{993 + index}: {backport['file']}" for index, backport in enumerate(backports))
    # RPM advances implicit Source numbering past the highest explicit number.
    # Append our reserved numbers after all original preamble sources, so a
    # Source: below Release keeps its original SOURCE0/SOURCE1 identity.
    text = text[:preamble_end.start()] + "\n".join(headers) + "\n\n" + text[preamble_end.start():]
    if overlay or tag_main or backports:
        prep = re.search(r"^%prep\s*$", text, re.M)
        if not prep:
            raise PreparationError("Original RPM has no prep section")
        following = SECTION.search(text, prep.end())
        if not following:
            raise PreparationError("Cannot determine the end of the original prep section")
        command = "apply-overlay" if overlay else "apply-source"
        archive = ' --archive "%{SOURCE990}"' if overlay else ""
        addition = ("\n# Apply the reviewed source remediation after the original Fedora patches.\n"
                    f'%{{__python3}} %{{SOURCE991}} {command} --build-dir "%{{_builddir}}" '
                    f'--module "{module}" --record "%{{SOURCE992}}"{archive}\n\n')
        text = text[:following.start()] + addition + text[following.start():]
    return text


def prepare(args) -> dict:
    manifest = json.loads(args.manifest.read_text())
    if manifest.get("schema") != 1 or args.package not in manifest.get("packages", {}):
        raise PreparationError("Unknown package remediation manifest")
    config = manifest["packages"][args.package]
    toolchain = manifest["toolchain"]
    root = find_module(args.build_dir, config["module"])
    spec_text = args.spec.read_text()
    source_review = verify_source_review(config, args, root, spec_text)
    compiler = run_go(["version"], root).strip()
    # Fedora44's authenticated Go RPM records its reviewed nodwarf5 experiment
    # in the version token. Retain that exact suffix in provenance, while
    # rejecting prereleases, unknown experiments and incidental version text.
    match = re.fullmatch(r"go version go(\d+\.\d+\.\d+)(?:-X:nodwarf5)? [a-z0-9]+/[a-z0-9]+", compiler)
    required = version_key(toolchain)
    if (not match or version_key(match.group(1))[:2] != required[:2]
            or version_key(match.group(1)) < required):
        raise PreparationError(f"Rebuild requires Go {toolchain} or later on the reviewed "
                               f"{required[0]}.{required[1]} branch, found {compiler}")
    backports = config.get("application_patches", [])
    vendor_backports = config.get("vendor_patches", [])
    verify_backports(root, args.manifest.parent, backports)
    # Go may update checksum metadata even while inspecting an old module graph.
    # Attribute the verified original source before any such working-tree change.
    tag_main = bool(config.get("tag_main_source"))
    main_source_tag = tag_prepared_source(root, args.version) if tag_main else None
    targets = {name: manifest["dependencies"][name]["version"] for name in config["dependencies"]}
    original = module_graph(root)
    main = [m for m in original.values() if m.get("Main")]
    if len(main) != 1 or main[0]["Path"] != config["module"]:
        raise PreparationError("The prepared source does not match its reviewed main module")
    changes = dependency_changes(original, targets)
    needs_vendor = bool(changes or vendor_backports)
    overlay_name = f"omnilaunch-{args.package}-vendor.tar.gz" if needs_vendor else None
    patched = patch_spec(spec_text, args.package, args.release, toolchain, config["module"],
                         overlay_name, tag_main, backports + vendor_backports)
    vendor_audit = None
    if needs_vendor:
        omissions = config.get("vendor_omissions", {})
        vendor_audit = audit_vendor(root, omissions)
    for backport in backports + vendor_backports:
        name = backport["file"]
        if (Path(name).name != name or not name.endswith(".patch")
                or file_digest(args.manifest.parent / name) != backport["sha256"]):
            raise PreparationError("Unverified source backport payload")
        destination = args.sources / backport["file"]
        if destination.exists() and file_digest(destination) != backport["sha256"]:
            raise PreparationError("Refusing to replace an existing Fedora source with a different backport")
        if destination.resolve() != (args.manifest.parent / backport["file"]).resolve():
            shutil.copyfile(args.manifest.parent / backport["file"], destination)
    apply_backports(root, args.sources, backports)
    if changes:
        # These are security floors, not mutually incompatible exact selections.
        # Go's minimal-version selection may choose a higher version required by
        # another reviewed dependency; the full resolved graph is recorded below.
        run_go(["mod", "edit", *["-require=" + change for change in changes]], root)
        run_go(["mod", "tidy"], root)
        updated = module_graph(root)
        if dependency_changes(updated, targets):
            raise PreparationError("Resolved dependencies did not satisfy reviewed security floors")
    else:
        updated = original
    if needs_vendor:
        run_go(["mod", "verify"], root)
        run_go(["mod", "vendor"], root)
        preserve_vendor_omissions(root, omissions)
        for backport in vendor_backports:
            dependency = updated.get(backport["module"], {})
            if dependency.get("Version") != backport["version"] or dependency.get("Replace"):
                raise PreparationError("Vendor backport requires review for the resolved dependency version")
        apply_backports(root / "vendor", args.sources, vendor_backports)
        write_overlay(root, args.sources / overlay_name)
    if overlay_name or tag_main or backports:
        shutil.copyfile(Path(__file__), args.sources / "omnilaunch-prepare-go-rpm.py")
    record = {
        "schema": 1, "package": args.package, "version": args.version,
        "original_release": args.release, "release": args.release + ".omnilaunch.1",
        "go_toolchain": compiler, "main_module": config["module"],
        "main_source_tag": main_source_tag,
        "application_patches": backports,
        "vendor_patches": vendor_backports,
        "source_review": source_review, "original_vendor_audit": vendor_audit,
        "original_spec_sha256": hashlib.sha256(spec_text.encode()).hexdigest(),
        "requested_updates": changes, "original_modules": original, "resolved_modules": updated,
        "advisories": {name: manifest["dependencies"][name] for name in targets},
        "vendor_overlay_sha256": file_digest(args.sources / overlay_name) if overlay_name else None,
        "upstream_checks": "Original spec sections and license checks preserved; see build logs for executed checks."
    }
    encoded = json.dumps(record, indent=2, sort_keys=True) + "\n"
    (args.sources / f"omnilaunch-{args.package}-remediation.json").write_text(encoded)
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.record.write_text(encoded)
    args.spec.write_text(patched)
    return record


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(description=__doc__)
    if argv and argv[0] in ("apply-overlay", "apply-source"):
        parser.add_argument("--build-dir", required=True, type=Path)
        parser.add_argument("--module", required=True)
        parser.add_argument("--record", required=True, type=Path)
        parser.add_argument("--archive", required=argv[0] == "apply-overlay", type=Path)
        args = parser.parse_args(argv[1:])
        apply_recorded_source(args.build_dir, args.module, args.record, args.archive)
    else:
        parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("go-remediation.json"))
        parser.add_argument("--package", required=True)
        for name in ("spec", "sources", "build-dir", "record"):
            parser.add_argument("--" + name, required=True, type=Path)
        parser.add_argument("--release", required=True)
        parser.add_argument("--version", required=True)
        args = parser.parse_args(argv)
        record = prepare(args)
        print(f"Prepared {record['package']}-{record['version']}-{record['release']} with {record['go_toolchain']}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Refusing unverified Go RPM preparation: {error}")

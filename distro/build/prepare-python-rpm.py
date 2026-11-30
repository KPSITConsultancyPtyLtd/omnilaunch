#!/usr/bin/python3
"""Rebuild reviewed Python fixes with the authenticated Fedora spec and policy.

The orchestrator authenticates the original source RPM before invoking this helper.
Every changed spec, source and retained/rebased patch is then matched to a review.
The new source RPM includes this helper, the check program and exact upstream
sources, so its preparation and tests can be repeated without network access.
"""
from __future__ import annotations

import argparse
import email.parser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from urllib.parse import urlsplit


class PreparationError(ValueError):
    pass


SECTION = re.compile(r"^%(?:generate_buildrequires|build|install|check|clean|files|changelog|package|description|pre|post|preun|postun|pretrans|posttrans|trigger\w*)\b", re.M)
SHA256 = re.compile(r"^[0-9a-f]{64}$")
VERSION = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")


def filename(value: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value)
            or value in (".", "..")):
        raise PreparationError("Invalid reviewed source filename")
    return value


def digest(path: Path) -> str:
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise PreparationError(f"Source must be a regular file: {path}")
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def verify_file(path: Path, expected: dict) -> None:
    if not SHA256.fullmatch(expected.get("sha256", "")):
        raise PreparationError("Invalid reviewed source digest")
    if path.is_symlink() or not path.is_file():
        raise PreparationError(f"Missing regular source file: {path}")
    if expected.get("size") is not None and path.stat().st_size != expected["size"]:
        raise PreparationError(f"Source size mismatch: {path.name}")
    if digest(path) != expected["sha256"]:
        raise PreparationError(f"Source checksum mismatch: {path.name}")


def atomic_write(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise PreparationError(f"Refusing to replace a nonregular output: {path}")
    with tempfile.NamedTemporaryFile(prefix=".omnilaunch-python-", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            temporary.unlink()
            raise
    try:
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def download(source: dict, directory: Path) -> Path:
    name = filename(source["filename"])
    url = source["url"]
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname != "files.pythonhosted.org"
            or parsed.username or parsed.password or parsed.port is not None
            or parsed.query or parsed.fragment or parsed.path.rsplit("/", 1)[-1] != name
            or not isinstance(source.get("size"), int) or not 0 < source["size"] <= 128 * 1024 * 1024):
        raise PreparationError("Unreviewed upstream source URL or size")
    destination = directory / name
    if destination.exists() or destination.is_symlink():
        verify_file(destination, source)
        return destination
    with tempfile.TemporaryDirectory(prefix=".omnilaunch-download-", dir=directory) as temporary:
        staged = Path(temporary) / name
        subprocess.run(["curl", "--disable", "--fail", "--show-error", "--silent", "--location",
                        "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                        "--connect-timeout", "30", "--max-time", "300", "--max-filesize", str(source["size"]),
                        "--output", str(staged), url], check=True, timeout=960)
        verify_file(staged, source)
        os.chmod(staged, 0o644)
        os.replace(staged, destination)
    return destination


def checked_members(archive: tarfile.TarFile, root: str) -> list:
    filename(root)
    members, seen, total = [], set(), 0
    for member in archive:
        path = PurePosixPath(member.name)
        if (path.is_absolute() or ".." in path.parts or "\\" in member.name
                or not path.parts or path.parts[0] != root or path.as_posix() in seen
                or not (member.isdir() or member.isfile()) or member.size < 0
                or member.mode & 0o7000):
            raise PreparationError(f"Unsafe upstream source archive entry: {member.name}")
        seen.add(path.as_posix())
        total += member.size
        if len(seen) > 50_000 or total > 512 * 1024 * 1024:
            raise PreparationError("Upstream source archive exceeds reviewed limits")
        members.append(member)
    return members


def verify_archive(path: Path, source: dict) -> None:
    verify_file(path, source)
    with tarfile.open(path, "r:gz") as archive:
        checked_members(archive, source["root"])
        for name, expected in source.get("files", {}).items():
            member = archive.getmember(source["root"] + "/" + name)
            if not member.isfile() or member.size > 8 * 1024 * 1024:
                raise PreparationError("Invalid reviewed source member")
            if hashlib.sha256(archive.extractfile(member).read()).hexdigest() != expected:
                raise PreparationError(f"Reviewed upstream source changed: {name}")
        info = archive.getmember(source["root"] + "/PKG-INFO")
        if not info.isfile() or info.size > 1024 * 1024:
            raise PreparationError("Invalid upstream package metadata")
        metadata = email.parser.BytesParser().parsebytes(archive.extractfile(info).read())
        if (metadata.get_all("Name") != [source["distribution"]]
                or metadata.get_all("Version") != [source["version"]]):
            raise PreparationError("Upstream distribution/version metadata mismatch")


def replace_once(text: str, pattern: str, replacement: str, label: str) -> str:
    result, count = re.subn(pattern, lambda _: replacement, text, flags=re.M)
    if count != 1:
        raise PreparationError(f"Expected one reviewed {label}, found {count}")
    return result


def insert_section_end(text: str, section: str, content: str) -> str:
    starts = list(re.finditer(r"^%" + section + r"\s*$", text, re.M))
    if len(starts) != 1:
        raise PreparationError(f"Expected one %{section} section")
    end = SECTION.search(text, starts[0].end())
    position = end.start() if end else len(text)
    return text[:position].rstrip() + "\n\n" + content.rstrip() + "\n\n" + text[position:]


def patch_spec(text: str, package: str, config: dict) -> str:
    upstream = config["upstream"]
    version = upstream["version"]
    if not VERSION.fullmatch(version) or config["release"] != "0.fc44.omnilaunch.1":
        raise PreparationError("Unreviewed output package version/release")
    if re.search(r"^(?:Source|Patch)99\d\s*:", text, re.M):
        raise PreparationError("Reserved remediation source numbers are already in use")
    text = replace_once(text, r"^Version:\s*[^\n]+$", "Version:        " + version, "version")
    text = replace_once(text, r"^Release:\s*[^\n]+$", "Release:        " + config["release"], "release")
    text = replace_once(text, r"^Source0?:\s*[^\n]+$", "Source0:        " + upstream["url"], "upstream source")
    text = replace_once(text, r"^%autosetup[^\n]*$", "%autosetup -p1 -n " + upstream["root"], "source preparation")
    for retired in config.get("retired_patches", []):
        text = replace_once(text, r"^Patch\d*:\s*" + re.escape(retired["file"]) + r"\s*$",
                            "# Included in upstream " + version + ": " + retired["file"], "retired patch")
    for patch in config.get("rebased_patches", []):
        text = replace_once(text, r"^(Patch\d*):\s*" + re.escape(patch["original"]) + r"\s*$",
                            "Patch0:         " + filename(patch["file"]), "rebased Fedora patch")
    if package == "python-pillow":
        text = replace_once(text, r"^License:\s*MIT\s*$", "License:        MIT-CMU", "upstream SPDX license")
        if text.count('%pytest -v -k "not test_qt_image_qapplication" || :') != 2:
            raise PreparationError("Pillow test commands changed and require review")
        text = text.replace('%pytest -v -k "not test_qt_image_qapplication" || :',
                            '%pytest -v -k "not test_qt_image_qapplication"')
    headers = ["# Exact sources and portable checks are retained in the rebuilt SRPM.",
               "Source990:      check-python-security.py", "Source991:      prepare-python-rpm.py",
               "Source992:      omnilaunch-python-" + package + ".json", "BuildRequires:  python3"]
    if package == "python-pillow":
        # FPX/MIC decoders are shipped with olefile; exercise those paths in %check.
        headers.append("BuildRequires:  python3-olefile")
    tool = config.get("test_tool")
    if tool:
        headers += ["Source993:      " + tool["url"],
                    "# F44's pytest8 is retained for RPM-owned dependency/plugin support.",
                    "# The reviewed pytest9 source supplies the newer test runner only.",
                    "BuildRequires:  python3-pytest", "BuildRequires:  python3dist(pluggy) >= 1.5",
                    "BuildRequires:  python3dist(packaging) >= 22",
                    '%global __pytest %{__python3} %{SOURCE991} run-pytest --record %{SOURCE992} --tool-root "$PWD/.omnilaunch-test-tools" --']
    description = re.search(r"^%description\b[^\n]*", text, re.M)
    if description is None:
        raise PreparationError("Missing main package description")
    text = text[:description.start()] + "\n".join(headers) + "\n\n" + text[description.start():]
    verify = '%{__python3} %{SOURCE991} verify-sources --record %{SOURCE992} --sources %{_sourcedir}'
    text = replace_once(text, r"^%prep\s*$", "%prep\n" + verify, "prep section")
    after = '%{__python3} %{SOURCE991} verify-prepared --record %{SOURCE992} --root "$PWD"'
    if tool:
        after += '\n%{__python3} %{SOURCE991} prepare-test-tool --record %{SOURCE992} --sources %{_sourcedir} --destination "$PWD/.omnilaunch-test-tools"'
    text = replace_once(text, r"^%autosetup[^\n]*$", "%autosetup -p1 -n " + upstream["root"] + "\n" + after,
                        "patched source preparation")
    if package == "python-anyio":
        text = insert_section_end(text, "prep", "# pytest>=9 is supplied by the pinned build-only source above.\n"
                                  "tomcli set pyproject.toml lists delitem dependency-groups.test '^pytest(\\s|[<>=!~;]|$).*'")
    check = ('# Exercise the actual wheel installed in this RPM buildroot.\n'
             'PYTHONPATH="%{buildroot}%{python3_sitearch}:%{buildroot}%{python3_sitelib}" \\\n'
             '    %{__python3} %{SOURCE990} --package ' + package + ' --minimum-version ' + version +
             ' --buildroot "%{buildroot}"')
    return insert_section_end(text, "check", check)


def verify_sources(record: dict, directory: Path) -> None:
    for name, expected in record["sources"].items():
        verify_file(directory / filename(name), expected)
    verify_archive(directory / record["upstream"]["filename"], record["upstream"])
    if record.get("test_tool"):
        verify_archive(directory / record["test_tool"]["filename"], record["test_tool"])


def verify_prepared(record: dict, root: Path) -> None:
    for name, expected in record.get("prepared_files", {}).items():
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts or "\\" in name:
            raise PreparationError("Unsafe reviewed prepared-source path")
        verify_file(root.joinpath(*path.parts), {"sha256": expected})


def prepare_test_tool(record: dict, sources: Path, destination: Path) -> None:
    tool = record["test_tool"]
    source = sources / filename(tool["filename"])
    verify_archive(source, tool)
    if destination.exists() or destination.is_symlink():
        raise PreparationError("Test-tool destination must be a new private directory")
    destination.mkdir(mode=0o700)
    with tarfile.open(source, "r:gz") as archive:
        # Explicit extraction supports Python3.9 and never creates archive links.
        for member in checked_members(archive, tool["root"]):
            output = destination.joinpath(*PurePosixPath(member.name).parts)
            if member.isdir():
                output.mkdir(parents=True, exist_ok=True)
            else:
                output.parent.mkdir(parents=True, exist_ok=True)
                with output.open("xb") as stream:
                    shutil.copyfileobj(archive.extractfile(member), stream)
                os.chmod(output, 0o644)


def run_pytest(record: dict, root: Path, arguments: list[str]) -> None:
    tool = record["test_tool"]
    extracted = root / filename(tool["root"])
    verify_prepared({"prepared_files": tool.get("files", {})}, extracted)
    source = extracted / "src"
    if source.is_symlink() or not (source / "pytest/__init__.py").is_file():
        raise PreparationError("The pinned test runner was not prepared")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(source.resolve()) + os.pathsep + env.get("PYTHONPATH", "")
    # Preserve Fedora's %pytest environment and every original test argument.
    os.execve(sys.executable, [sys.executable, "-m", "pytest", *arguments], env)


def prepare(args) -> dict:
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    if manifest.get("schema") != 1 or args.package not in manifest.get("packages", {}):
        raise PreparationError("Unsupported Python remediation manifest/package")
    config = manifest["packages"][args.package]
    review = config["source_review"]
    if (args.version, args.release) != (review["version"], review["release"]):
        raise PreparationError("Original Fedora source version/release needs a new review")
    verify_file(args.spec, {"sha256": review["spec_sha256"]})
    if args.sources.is_symlink() or not args.sources.is_dir():
        raise PreparationError("SOURCES must be a real directory")
    for name, expected in review["sources"].items():
        verify_file(args.sources / filename(name), expected)
    original = args.spec.read_text(encoding="utf-8")
    revised = patch_spec(original, args.package, config)
    for source in [config["upstream"], *([config["test_tool"]] if config.get("test_tool") else [])]:
        verify_archive(download(source, args.sources), source)
    sources = {}
    retained = config.get("retained_patches", [])
    for name in retained:
        sources[name] = review["sources"][name]
    for patch in config.get("rebased_patches", []):
        path = args.manifest.parent / filename(patch["file"])
        verify_file(path, patch)
        atomic_write(args.sources / path.name, path.read_bytes())
        sources[path.name] = {"sha256": patch["sha256"]}
    for source in [config["upstream"], *([config["test_tool"]] if config.get("test_tool") else [])]:
        sources[source["filename"]] = {key: source[key] for key in ("sha256", "size")}
    for name in ("prepare-python-rpm.py", "check-python-security.py"):
        path = Path(__file__).with_name(name)
        digest(path)  # Require a regular checked-in helper before copying it.
        atomic_write(args.sources / name, path.read_bytes())
        sources[name] = {"sha256": digest(args.sources / name)}
    record = {"schema": 1, "package": args.package, "version": config["upstream"]["version"],
              "release": config["release"], "source_review": review,
              "upstream": config["upstream"], "sources": sources,
              "retained_patches": retained, "rebased_patches": config.get("rebased_patches", []),
              "retired_patches": config.get("retired_patches", []),
              "prepared_files": config["prepared_files"], "test_tool": config.get("test_tool"),
              "test_policy": config["test_policy"],
              "spec_sha256": hashlib.sha256(revised.encode()).hexdigest()}
    payload = (json.dumps(record, indent=2, sort_keys=True) + "\n").encode()
    atomic_write(args.sources / ("omnilaunch-python-" + args.package + ".json"), payload)
    verify_sources(record, args.sources)
    atomic_write(args.spec, revised.encode())
    atomic_write(args.record, payload)
    return record


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = ("verify-sources", "verify-prepared", "prepare-test-tool", "run-pytest")
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in commands:
        command = argv.pop(0)
        parser.add_argument("--record", type=Path, required=True)
        if command in ("verify-sources", "prepare-test-tool"):
            parser.add_argument("--sources", type=Path, required=True)
        if command == "verify-prepared":
            parser.add_argument("--root", type=Path, required=True)
        if command == "prepare-test-tool":
            parser.add_argument("--destination", type=Path, required=True)
        if command == "run-pytest":
            parser.add_argument("--tool-root", type=Path, required=True)
            parser.add_argument("arguments", nargs=argparse.REMAINDER)
        args = parser.parse_args(argv)
        record = json.loads(args.record.read_text(encoding="utf-8"))
        if record.get("schema") != 1:
            raise PreparationError("Unsupported recorded Python source preparation")
        if command == "verify-sources":
            verify_sources(record, args.sources)
        elif command == "verify-prepared":
            verify_prepared(record, args.root)
        elif command == "prepare-test-tool":
            prepare_test_tool(record, args.sources, args.destination)
        else:
            run_pytest(record, args.tool_root, args.arguments[1:] if args.arguments[:1] == ["--"] else args.arguments)
    else:
        parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("python-remediation.json"))
        parser.add_argument("--package", required=True)
        parser.add_argument("--spec", type=Path, required=True)
        parser.add_argument("--sources", type=Path, required=True)
        parser.add_argument("--version", required=True)
        parser.add_argument("--release", required=True)
        parser.add_argument("--record", type=Path, required=True)
        args = parser.parse_args(argv)
        record = prepare(args)
        print(json.dumps({"package": record["package"], "version": record["version"],
                          "release": record["release"], "record": str(args.record)}))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PreparationError, OSError, subprocess.SubprocessError, tarfile.TarError, KeyError) as error:
        print(f"Python RPM preparation failed: {error}", file=sys.stderr)
        raise SystemExit(1)

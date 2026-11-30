#!/usr/bin/python3
"""Check installed Python fixes and Fedora trust policy, without external services."""
from __future__ import annotations

import argparse
import hashlib
import importlib
from importlib import metadata
import io
import json
import os
from pathlib import Path
import re
import ssl
import sys
from unittest import mock


PACKAGES = {"python-anyio": ("anyio", "anyio"),
            "python-pillow": ("Pillow", "PIL"),
            "python-certifi": ("certifi", "certifi")}
SYSTEM_BUNDLE = Path("/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem")
MAX_BUNDLE_BYTES = 8 * 1024 * 1024
# DER SHA-256 fingerprints, independently calculated from the authenticated
# original Fedora Certifi source bundle. NSS3.131.1 removes these three roots:
# https://firefox-source-docs.mozilla.org/security/nss/releases/nss_3_131_1.html
# Unaffected emSign G1 is deliberately retained, following Certifi2026.10.19.
REVOKED_ROOTS = {
    "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b": "emSign ECC Root CA - G3",
    "125609aa301da0a249b97a8239cb6a34216f44dcac9f3954b14292f2e8c8608f": "emSign Root CA - C1",
    "bc4d809b15189d78db3e1d8cf4f9726a795da1643ca5f1358e1ddb0edc0d7eb3": "emSign ECC Root CA - C3",
}


class SecurityCheckError(ValueError):
    pass


def stable_version(value: str) -> tuple:
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){1,3}", value):
        raise SecurityCheckError(f"Expected a reviewed stable package version: {value!r}")
    parts = tuple(int(part) for part in value.split("."))
    return parts + (0,) * (4 - len(parts))


def check_origin(module, buildroot: Path | None, distribution=None) -> str:
    origin = Path(module.__file__).resolve(strict=True)
    if buildroot is not None:
        base = buildroot.resolve(strict=True)
        if base == Path(base.anchor) or base not in origin.parents:
            raise SecurityCheckError(f"The check imported a package outside its RPM buildroot: {origin}")
        if distribution is not None:
            metadata_root = Path(distribution.locate_file("")).resolve(strict=True)
            if base not in metadata_root.parents:
                raise SecurityCheckError("Package version metadata is outside its RPM buildroot")
    return str(origin)


def check_anyio() -> dict:
    import anyio
    from anyio import to_process
    from anyio.streams.tls import TLSStream

    class CapturedHostname(Exception):
        pass

    captured = []

    def capture(*args, **kwargs):
        captured.append(kwargs.get("server_hostname"))
        raise CapturedHostname

    async def hostname_check():
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        try:
            # No bytes leave this process: stop at the real SSL boundary.
            with mock.patch.object(ssl.SSLContext, "wrap_bio", side_effect=capture):
                await TLSStream.wrap(object(), hostname="faß.de", ssl_context=context)
        except CapturedHostname:
            pass
        else:
            raise SecurityCheckError("TLS hostname check did not reach the SSL boundary")

    anyio.run(hostname_check)
    if captured not in ([b"xn--fa-hia.de"], ["xn--fa-hia.de"]):
        raise SecurityCheckError("AnyIO TLS did not preserve IDNA2008 hostname identity")

    async def process_check():
        # A write larger than a pipe buffer exposed CVE-2026-64847. Redirect
        # inherited stderr locally to keep logs quiet; a vulnerable worker's
        # separate, undrained stderr PIPE still blocks and fails the timeout.
        with anyio.fail_after(30):
            result = await to_process.run_sync(os.write, 2, b"x" * (256 * 1024), cancellable=True)
        if result != 256 * 1024:
            raise SecurityCheckError("AnyIO process worker did not complete its stderr write")

    previous = os.dup(2)
    try:
        with open(os.devnull, "wb") as sink:
            os.dup2(sink.fileno(), 2)
            anyio.run(process_check)
    finally:
        os.dup2(previous, 2)
        os.close(previous)
    return {"tls_idna2008": True, "process_stderr_progress": True}


def check_pillow_frame_storage(image_file) -> None:
    # Follow the upstream CVE-2026-96639 regression: a frame transition changes
    # mode and size, so seek() must clear the old native storage before reload.
    # ImageFile is abstract in Pillow13; use a concrete decoder as callers do.
    class FrameProbe(image_file.ImageFile):
        def _open(self):
            self._mode = "1"
            self._size = (1, 1)
            self._frame = 0

        def seek(self, frame):
            self._mode = "L"
            self._size = (2, 2)
            self._frame = frame
            super().seek(frame)

        def tell(self):
            return self._frame

    probe = FrameProbe(io.BytesIO())
    probe.load_prepare()
    if probe._im is None:
        raise SecurityCheckError("Pillow did not allocate initial native image storage")
    probe.seek(1)
    if probe._im is not None:
        raise SecurityCheckError("Pillow reused incompatible native image storage after a frame transition")
    probe.load_prepare()
    if probe._im is None or probe._im.mode != "L" or probe._im.size != (2, 2):
        raise SecurityCheckError("Pillow did not allocate compatible storage for the new frame")


def check_pillow() -> dict:
    from PIL import Image, ImageFile, features

    # Verify the native library and common desktop image paths, including ICO
    # extraction, with the installed extension rather than source-only imports.
    missing = [name for name in ("jpg", "zlib", "libtiff", "webp") if not features.check(name)]
    if missing:
        raise SecurityCheckError("Pillow native image features are missing: " + ", ".join(missing))
    image = Image.new("RGB", (32, 32), (30, 80, 140))
    for format_name in ("PNG", "JPEG", "TIFF", "WEBP", "ICO"):
        buffer = io.BytesIO()
        image.save(buffer, format=format_name)
        buffer.seek(0)
        with Image.open(buffer) as reopened:
            reopened.load()
            if reopened.size != image.size:
                raise SecurityCheckError(f"Pillow {format_name} dimensions changed")
    check_pillow_frame_storage(ImageFile)
    return {"native_formats": ["PNG", "JPEG", "TIFF", "WEBP", "ICO"],
            "mode_storage_reallocation": True}


def bundle_fingerprints(context: ssl.SSLContext) -> set[str]:
    # OpenSSL also accepts TRUSTED CERTIFICATE blocks. Inspect the actual loaded
    # CA set instead of maintaining a second, narrower PEM parser.
    certificates = context.get_ca_certs(binary_form=True)
    if not certificates or len(certificates) > 10_000:
        raise SecurityCheckError("System CA bundle is empty or malformed")
    return {hashlib.sha256(certificate).hexdigest() for certificate in certificates}


def check_certifi() -> dict:
    import certifi

    if certifi.where() != str(SYSTEM_BUNDLE):
        raise SecurityCheckError("Certifi no longer uses Fedora's system CA trust bundle")
    if list(Path(certifi.__file__).parent.glob("*.pem")):
        raise SecurityCheckError("Certifi unexpectedly contains a private CA bundle")
    with SYSTEM_BUNDLE.open("rb") as stream:
        encoded = stream.read(MAX_BUNDLE_BYTES + 1)
    if len(encoded) > MAX_BUNDLE_BYTES:
        raise SecurityCheckError("System CA bundle exceeds the permitted size")
    try:
        # Fedora's certifi.contents() reads strict UTF-8 with universal newlines.
        # CA labels/comments can be Unicode; bound bytes before decoding them.
        with io.TextIOWrapper(io.BytesIO(encoded), encoding="utf-8") as stream:
            content = stream.read()
    except UnicodeDecodeError as error:
        raise SecurityCheckError("System CA bundle is not valid UTF-8") from error
    if certifi.contents() != content:
        raise SecurityCheckError("Certifi contents differ from the effective Fedora CA bundle")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cafile=str(SYSTEM_BUNDLE))
    except ssl.SSLError as error:
        raise SecurityCheckError("System CA bundle is empty or malformed") from error
    fingerprints = bundle_fingerprints(context)
    revoked = sorted(REVOKED_ROOTS[item] for item in fingerprints & REVOKED_ROOTS.keys())
    if revoked:
        raise SecurityCheckError("Revoked roots remain in effective trust: " + ", ".join(revoked))
    return {"system_bundle": str(SYSTEM_BUNDLE), "certificates": len(fingerprints),
            "revoked_emsign_roots_absent": True}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", choices=PACKAGES, required=True)
    parser.add_argument("--minimum-version", required=True)
    parser.add_argument("--buildroot", type=Path)
    args = parser.parse_args(argv)
    distribution, module_name = PACKAGES[args.package]
    installed = metadata.distribution(distribution)
    actual = installed.version
    if stable_version(actual) < stable_version(args.minimum_version):
        raise SecurityCheckError(f"{distribution}{actual} is older than the reviewed fix {args.minimum_version}")
    module = importlib.import_module(module_name)
    origin = check_origin(module, args.buildroot, installed)
    checks = {"python-anyio": check_anyio, "python-pillow": check_pillow,
              "python-certifi": check_certifi}[args.package]()
    print(json.dumps({"package": args.package, "version": actual, "module": origin, "checks": checks}, sort_keys=True))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (SecurityCheckError, OSError, TimeoutError) as error:
        print(f"Python security check failed: {error}", file=sys.stderr)
        raise SystemExit(1)

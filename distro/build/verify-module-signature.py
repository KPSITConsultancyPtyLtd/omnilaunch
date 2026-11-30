#!/usr/bin/env python3
"""Verify Linux module PKCS#7 signatures against the supplied certificate.

modinfo reports signature metadata but cannot establish its validity. This build check verifies the
actual signed bytes and requires the release's certificate, without trusting embedded certificates.
The running kernel remains responsible for Secure Boot enforcement and enrolled-key acceptance.
"""
import gzip
import lzma
from pathlib import Path
import subprocess
import sys
import tempfile

MAGIC = b"~Module signature appended~\n"


def verify(certificate, module):
    path = Path(module)
    if path.suffix == ".xz":
        data = lzma.decompress(path.read_bytes())
    elif path.suffix == ".gz":
        data = gzip.decompress(path.read_bytes())
    elif path.suffix == ".zst":
        data = subprocess.check_output(["zstd", "--decompress", "--stdout", "--", str(path)])
    else:
        data = path.read_bytes()
    if not data.endswith(MAGIC) or len(data) < len(MAGIC) + 12:
        raise ValueError(f"{path.name}: module is unsigned")
    footer_start = len(data) - len(MAGIC) - 12
    footer = data[footer_start:footer_start + 12]
    length = int.from_bytes(footer[-4:], "big")
    # PKEY_ID_PKCS7=2; legacy signer/key-ID fields are not used in the PKCS#7 format.
    if footer[:8] != b"\0\0\2\0\0\0\0\0" or not 0 < length < footer_start:
        raise ValueError(f"{path.name}: invalid module signature trailer")
    with tempfile.TemporaryDirectory(prefix="omnilaunch-module-") as folder:
        root = Path(folder)
        (root / "module").write_bytes(data[:footer_start - length])
        (root / "signature.der").write_bytes(data[footer_start - length:footer_start])
        subprocess.run(["openssl", "x509", "-inform", "DER", "-in", str(certificate),
                        "-out", str(root / "certificate.pem")], check=True, capture_output=True)
        subprocess.run(["openssl", "cms", "-verify", "-binary", "-inform", "DER",
                        "-in", str(root / "signature.der"), "-content", str(root / "module"),
                        "-certfile", str(root / "certificate.pem"), "-nointern", "-noverify",
                        "-out", str(root / "verified")], check=True, capture_output=True)


def main(argv):
    if len(argv) < 2:
        print("usage: verify-module-signature.py certificate.der module.ko[.xz|.gz|.zst] ...", file=sys.stderr)
        return 2
    try:
        for module in argv[1:]:
            verify(argv[0], module)
            print(f"Verified module signature: {Path(module).name}")
    except (OSError, ValueError, subprocess.CalledProcessError, lzma.LZMAError) as error:
        print(f"Module signature verification failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

#!/usr/bin/env bash
# Bootstrap the verifier from reviewed, immutable upstream release bytes.
# Hashes: https://github.com/sigstore/cosign/releases/tag/v3.1.6 (GitHub release asset digests).
# Update the version and BOTH hashes together after reviewing upstream security notes.
set -euo pipefail
version=v3.1.6
case $(uname -m) in
    x86_64) arch=amd64; sha=318a99ade4156a0c4113aa983b46c0a0830fa7896a096c63121ee47b610a94c6 ;;
    aarch64) arch=arm64; sha=bbb2ebc765f483cf9fac42da8763dddc2b55b350ee12ea0c44a520a6d6d52334 ;;
    *) echo 'Cosign is packaged for x86_64 and aarch64 only' >&2; exit 1 ;;
esac
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl --fail --show-error --silent --location --proto '=https' --proto-redir '=https' \
    --retry 3 --connect-timeout 30 --max-time 600 \
    "https://github.com/sigstore/cosign/releases/download/$version/cosign-linux-$arch" -o "$work/cosign"
printf '%s  %s\n' "$sha" "$work/cosign" | sha256sum --check --status
install -m 0755 "$work/cosign" /usr/bin/cosign
/usr/bin/cosign version

#!/usr/bin/env bash
# Install the source-verified, compiler-patched verifier produced by the security build.
# Upstream v3.1.6 release binaries use an affected Go compiler; do not bootstrap from them.
set -euo pipefail
output=${1:?usage: install-cosign.sh <verified Cosign build output directory>}
scripts=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
exec python3 "$scripts/rebuild-cosign.py" install --output "$output"

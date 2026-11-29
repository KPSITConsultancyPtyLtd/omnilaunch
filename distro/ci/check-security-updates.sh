#!/usr/bin/env bash
# Fedora is not covered by Trivy's OS advisory database. Query the enabled
# repositories' native security advisories inside the exact image being released.
# DNF5 documents 0=no updates, 100=updates available; every other result is an error.
set -uo pipefail
if dnf --refresh --setopt=skip_if_unavailable=False check-upgrade --security; then
    echo 'PASS: no pending vendor security updates for installed packages'
else
    status=$?
    if [[ $status == 100 ]]; then
        echo 'FAIL: vendor security updates are available; rebuild the image with these patches' >&2
    else
        echo "FAIL: security advisory lookup failed (dnf exit $status)" >&2
    fi
    exit 1
fi

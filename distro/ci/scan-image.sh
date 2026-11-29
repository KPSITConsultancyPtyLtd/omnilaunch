#!/usr/bin/env bash
# Scan the actual local OCI image through Podman's Docker-compatible API.
# Bootstrap hashes are release asset digests for https://github.com/aquasecurity/trivy/releases/tag/v0.76.2.
set -euo pipefail
image=${1:?local image name}
output=$(realpath -m "${2:?report directory}")
mkdir -p "$output"
scripts=$(dirname "$(realpath "$0")")
cat > "$output/coverage.txt" <<'COVERAGE'
Fedora RPM security patches: DNF5 security advisories from enabled repositories.
Trivy: full package inventory and supported language/binary vulnerability detection.
Trivy does not provide Fedora RPM CVE matching. A clean report is not a universal
security guarantee; RPM Fusion/custom runtimes depend on their upstream advisories.
References:
https://trivy.dev/docs/latest/guide/coverage/os/
https://dnf5.readthedocs.io/en/stable/commands/check-upgrade.8.html
COVERAGE
exec 7>"$output/fedora-security-updates.txt"
if ! sudo podman run --rm -v "$scripts/check-security-updates.sh:/check-security-updates.sh:ro" \
    "$image" bash /check-security-updates.sh >&7 2>&1; then
    cat "$output/fedora-security-updates.txt" >&2
    exit 1
fi
case $(uname -m) in
    x86_64) asset=Linux-64bit; sha=bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf ;;
    aarch64) asset=Linux-ARM64; sha=ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3 ;;
    *) echo 'Unsupported scanner architecture' >&2; exit 2 ;;
esac
work=$(mktemp -d)
service_pid=''
cleanup() {
    if [[ -n $service_pid ]]; then
        sudo kill "$service_pid" 2>/dev/null || true
        wait "$service_pid" 2>/dev/null || true
    fi
    sudo rm -rf "$work"
}
trap cleanup EXIT
curl --fail --show-error --silent --location --proto '=https' --proto-redir '=https' \
    --retry 3 --connect-timeout 30 --max-time 600 \
    "https://github.com/aquasecurity/trivy/releases/download/v0.76.2/trivy_0.76.2_${asset}.tar.gz" -o "$work/trivy.tar.gz"
printf '%s  %s\n' "$sha" "$work/trivy.tar.gz" | sha256sum --check --status
tar -xzf "$work/trivy.tar.gz" -C "$work" trivy
exec 8>"$output/podman-api.log"
sudo podman system service --time=0 "unix://$work/podman.sock" >&8 2>&1 &
service_pid=$!
for _ in {1..30}; do [[ -S $work/podman.sock ]] && break; sleep 1; done
[[ -S $work/podman.sock ]] || { echo 'Podman API did not start' >&2; exit 1; }
# Two reports share Trivy's cache. The language/binary gate excludes findings without an upstream fix,
# while the full report retains them so they remain visible during release review.
sudo "$work/trivy" image --image-src docker --docker-host "unix://$work/podman.sock" \
    --timeout 20m --scanners vuln --format cyclonedx --output "$output/sbom.cdx.json" "$image"
sudo "$work/trivy" image --image-src docker --docker-host "unix://$work/podman.sock" \
    --timeout 20m --scanners vuln --format json --output "$output/vulnerabilities.json" "$image"
sudo "$work/trivy" image --image-src docker --docker-host "unix://$work/podman.sock" \
    --timeout 20m --scanners vuln --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 "$image"

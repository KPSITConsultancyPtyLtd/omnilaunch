#!/usr/bin/env bash
# Scan the actual image's mounted root, resolving bootc's OSTree hardlinks.
# Bootstrap hashes are release asset digests for https://github.com/aquasecurity/trivy/releases/tag/v0.76.2.
set -euo pipefail
image=${1:?local image name}
output=$(realpath -m "${2:?report directory}")
mkdir -p "$output"
scripts=$(dirname "$(realpath "$0")")
cat > "$output/coverage.txt" <<'COVERAGE'
Fedora RPM security patches: DNF5 security advisories from enabled repositories.
Trivy: full package inventory and supported language/binary vulnerability detection.
The mounted-root scan uses comprehensive detection, including RPM-owned Go binaries.
CycloneDX is an inventory-only pass; complete vulnerabilities are recorded separately.
The raw OCI report is retained and checked for findings lost during normalization.
Trivy does not provide Fedora RPM CVE matching. A clean report is not a universal
security guarantee; RPM Fusion/custom runtimes depend on their upstream advisories.
References:
https://trivy.dev/docs/latest/guide/coverage/os/
https://dnf5.readthedocs.io/en/stable/commands/check-upgrade.8.html
https://trivy.dev/docs/latest/guide/scanner/vulnerability/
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
container=''
cleanup() {
    if [[ -n $container ]]; then
        sudo podman unmount "$container" >/dev/null 2>&1 || true
        sudo podman rm -f "$container" >/dev/null 2>&1 || true
    fi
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
# Trivy's tar walker skips hardlink entries. bootc archives store bytes under
# sysroot/ostree/repo/objects and expose RPMDB and executables using hardlinks,
# which makes image-only scans miss RPM inventory/ownership. Preserve that raw
# report for comparison, then inspect the real merged filesystem instead.
sudo podman image inspect "$image" | tee "$output/image-inspect.json" >/dev/null
sudo "$work/trivy" image --image-src docker --docker-host "unix://$work/podman.sock" \
    --cache-dir "$work/cache" --timeout 20m --scanners vuln \
    --format json --output "$output/image-raw-vulnerabilities.json" "$image"
sudo cat "$work/cache/db/metadata.json" | tee "$output/vulnerability-db-metadata.json" >/dev/null
sudo podman run --rm --read-only --network none \
    -v "$scripts/scan-provenance.py:/scan-provenance.py:ro" \
    -v "$output/image-raw-vulnerabilities.json:/report.json:ro" \
    "$image" python3 /scan-provenance.py /report.json | tee "$output/package-provenance.json" >/dev/null
container=$(sudo podman create --read-only --network none "$image" /bin/true)
rootfs=$(sudo podman mount "$container")
# Comprehensive mode intentionally retains upstream findings for RPM-owned
# binaries: Fedora RPM CVE matching is unsupported, and ownership alone is not
# evidence that a bundled Go dependency or toolchain has been patched.
# Fedora has no Trivy OS vulnerability driver. In 0.76.2 enabling that scanner
# also discards its RPM inventory result; CycloneDX's default inventory-only
# scanner preserves the real packages. Both vulnerability passes below remain
# mandatory and comprehensive, with the same frozen advisory database.
sudo "$work/trivy" rootfs --cache-dir "$work/cache" --skip-db-update \
    --timeout 20m --detection-priority comprehensive \
    --format cyclonedx --output "$output/sbom.cdx.json" "$rootfs"
sudo "$work/trivy" rootfs --cache-dir "$work/cache" --skip-db-update \
    --timeout 20m --scanners vuln --detection-priority comprehensive \
    --format json --output "$output/vulnerabilities.json" "$rootfs"
python3 "$scripts/check-scan.py" "$output"
# Only the blocking summary excludes findings without an upstream fix. Both
# complete reports above retain them for release review.
sudo "$work/trivy" rootfs --cache-dir "$work/cache" --skip-db-update \
    --timeout 20m --scanners vuln --detection-priority comprehensive \
    --ignore-unfixed --severity HIGH,CRITICAL --exit-code 1 "$rootfs"

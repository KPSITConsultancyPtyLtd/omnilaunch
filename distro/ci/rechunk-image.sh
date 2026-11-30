#!/usr/bin/env bash
# Export the merged root as plain bootc OCI, using the upstream-supported
# conversion: https://github.com/coreos/chunkah#compatibility-with-bootable-bootc-images
set -euo pipefail
source_image=${1:?local OS image}
build_work=${2:?build workspace}
reports=$(realpath -m "${3:?report directory}")
mkdir -p "$reports"
scripts=$(dirname "$(realpath "$0")")
# v0.7.1 multiarch index, verified against the exact release workflow identity.
builder=quay.io/coreos/chunkah@sha256:71e593421c5de7dcc7c8c5c50e98d3bac572055a76f399f61a491d123c20a523
identity=https://github.com/coreos/chunkah/.github/workflows/ci.yml@refs/tags/v0.7.1
source_id=$(sudo podman image inspect --format '{{.Id}}' "$source_image")
work=$(mktemp -d "$build_work/tmp/rechunk.XXXXXX")
source_container=''
output_container=''
candidate="localhost/omnilaunch-rechunked:${GITHUB_RUN_ID:-$$}-${GITHUB_RUN_ATTEMPT:-1}"
cleanup() {
    for container in "$output_container" "$source_container"; do
        if [[ -n $container ]]; then
            sudo podman unmount "$container" >/dev/null 2>&1 || true
            sudo podman rm -f "$container" >/dev/null 2>&1 || true
        fi
    done
    sudo podman untag "$candidate" "$candidate" >/dev/null 2>&1 || true
    sudo rm -rf "$work"
}
trap cleanup EXIT
sudo podman image inspect "$source_id" | tee "$reports/source-image.json" >/dev/null
# Cosign is already checksum-pinned in the source image. No signing credentials
# are used here: this verifies the third-party builder before it can read the OS.
sudo podman run --rm --entrypoint /usr/bin/cosign "$source_id" verify \
    --certificate-identity "$identity" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    "$builder" | tee "$reports/builder-signature.json" >/dev/null
sudo podman pull "$builder"
source_container=$(sudo podman create --read-only --network none "$source_id" /bin/true)
source_root=$(sudo podman mount "$source_container")
# The input root is read-only. --prune affects only the new export and never
# unlinks objects from the source image. Keep all active paths and image config.
sudo podman run --rm --read-only --network none --security-opt label=disable \
    --entrypoint /usr/bin/chunkah \
    --tmpfs /tmp:rw,nodev,nosuid,mode=1777 \
    -v "$source_root:/chunkah:ro" \
    -v "$reports/source-image.json:/source-config.json:ro" \
    -v "$work:/output" \
    "$builder" build --rootfs /chunkah --config /source-config.json \
    --prune /sysroot/ --label ostree.commit- --label ostree.final-diffid- \
    --max-layers 128 --output oci:/output/image 2>&1 | tee "$reports/export.log"
sudo skopeo copy "oci:$work/image" "containers-storage:$candidate"
sudo podman image inspect "$candidate" | tee "$reports/result-image.json" >/dev/null
output_container=$(sudo podman create --read-only --network none "$candidate" /bin/true)
output_root=$(sudo podman mount "$output_container")
sudo python3 "$scripts/check-rechunk.py" "$source_root" "$output_root" \
    "$reports/source-image.json" "$reports/result-image.json" | tee "$reports/equivalence.json"
sudo podman run --rm --entrypoint /usr/bin/bootc "$candidate" container lint
# Only the proven export takes the local release name. All subsequent image,
# application, vulnerability, live-media and boot checks use this exact image.
sudo podman tag "$candidate" "$source_image"

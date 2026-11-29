#!/usr/bin/env bash
# Shared production/validation ISO assembly; no publication occurs here.
set -euo pipefail
work=${1:?work directory}
arch=${2:?architecture}
: "${RUNNER_TEMP:?runner temporary directory}"
: "${TITANOBOA_COMMIT:?pinned builder source commit}"
: "${ISO_BUILDER:?pinned builder container}"
[[ $TITANOBOA_COMMIT =~ ^[0-9a-f]{40}$ ]] || { echo 'Titanoboa must be pinned to a commit' >&2; exit 1; }
[[ $ISO_BUILDER =~ @sha256:[0-9a-f]{64}$ ]] || { echo 'The ISO builder must be pinned to a digest' >&2; exit 1; }
[[ $arch == x86_64 || $arch == aarch64 ]] || exit 2
git init -q "$RUNNER_TEMP/titanoboa"
git -C "$RUNNER_TEMP/titanoboa" fetch -q --depth 1 https://github.com/ublue-os/titanoboa "$TITANOBOA_COMMIT"
git -C "$RUNNER_TEMP/titanoboa" checkout -q FETCH_HEAD
test "$(git -C "$RUNNER_TEMP/titanoboa" rev-parse HEAD)" = "$TITANOBOA_COMMIT"
sed -i 's/ -all-root//' "$RUNNER_TEMP/titanoboa/build_iso.sh"
if grep -q -- '-all-root' "$RUNNER_TEMP/titanoboa/build_iso.sh"; then exit 1; fi
sudo podman run --rm -i --cap-add sys_admin --security-opt label=disable \
    -v "$RUNNER_TEMP/titanoboa/build_iso.sh:/src/build_iso.sh:ro" \
    --mount type=image,source=localhost/omnilaunch-os-live:latest,dst=/rootfs \
    -v "$work/iso:/output" "$ISO_BUILDER" /src/build_iso.sh
name="OmniLaunch-OS-$arch.iso"
sudo mv "$work/iso/OmniLaunch-OS.iso" "$work/iso/$name"
sudo chown -R "$(id -u):$(id -g)" "$work/iso"
(cd "$work/iso" && sha256sum "$name" > "$name.sha256")
echo "ISO=$work/iso/$name" >> "${GITHUB_ENV:?GitHub environment file}"

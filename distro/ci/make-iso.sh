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
# Correct the pinned builder's option ordering: mksquashfs treats everything
# after -e as an excluded filename. Keep owners, labels, and Zstd compression.
python3 - "$RUNNER_TEMP/titanoboa/build_iso.sh" <<'PYCODE'
from pathlib import Path
import sys
path = Path(sys.argv[1])
text = path.read_text()
old = "mksquashfs /rootfs /work/iso-root/LiveOS/squashfs.img -all-root -noappend -e sysroot -e ostree -comp zstd -Xcompression-level 19"
new = "mksquashfs /rootfs /work/iso-root/LiveOS/squashfs.img -noappend -xattrs -comp zstd -Xcompression-level 19 -e sysroot ostree"
if text.count(old) != 1:
    raise SystemExit("Pinned Titanoboa SquashFS command changed; review before building")
path.write_text(text.replace(old, new))
PYCODE
container=$(sudo podman create localhost/omnilaunch-os-live:latest /bin/true)
cleanup() {
    sudo podman unmount "$container" >/dev/null 2>&1 || true
    sudo podman rm -f "$container" >/dev/null 2>&1 || true
}
trap cleanup EXIT
rootfs=$(sudo podman mount "$container")
scripts=$(dirname "$(realpath "$0")")
sudo podman run --rm -i --cap-add sys_admin --security-opt label=disable \
    -v "$RUNNER_TEMP/titanoboa/build_iso.sh:/src/build_iso.sh:ro" \
    -v "$scripts/assemble-iso.sh:/src/assemble-iso.sh:ro" \
    -v "$rootfs:/rootfs:rw" \
    -v "$work/iso:/output" "$ISO_BUILDER" /src/assemble-iso.sh
name="OmniLaunch-OS-$arch.iso"
sudo mv "$work/iso/OmniLaunch-OS.iso" "$work/iso/$name"
sudo chown -R "$(id -u):$(id -g)" "$work/iso"
(cd "$work/iso" && sha256sum "$name" > "$name.sha256")
echo "ISO=$work/iso/$name" >> "${GITHUB_ENV:?GitHub environment file}"

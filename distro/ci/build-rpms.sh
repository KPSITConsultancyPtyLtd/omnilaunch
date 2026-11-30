#!/usr/bin/bash
# Run original Fedora package tests that require FUSE in a disposable build target.
# No signing secrets enter this invocation. The ordinary OS build consumes its read-only outputs.
set -euo pipefail
work=$(realpath "${1:?usage: build-rpms.sh <work directory containing tmp/>}")
source_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
[[ -d $work/tmp && -w $work/tmp ]] || { echo "A writable $work/tmp directory is required" >&2; exit 1; }
[[ ! -e $work/go-security ]] || { echo "Refusing to reuse an existing RPM build context: $work/go-security" >&2; exit 1; }

context=$(mktemp -d "$work/tmp/go-security.XXXXXX")
test_tmp=
container=
image_tag="localhost/omnilaunch-go-security:${context##*/}"
image_id=
cleanup() {
    if [[ -n $container ]]; then sudo podman rm -f "$container" >/dev/null || true; fi
    if [[ -n $image_id ]]; then sudo podman rmi --no-prune "$image_tag" >/dev/null || true; fi
    [[ -z $test_tmp ]] || sudo rm -rf --one-file-system -- "$test_tmp"
    [[ -z $context ]] || sudo rm -rf -- "$context"
}
trap cleanup EXIT

# Original filesystem tests need rename whiteouts, unsupported by overlayfs.
# Expose only this fresh directory; private propagation keeps test FUSE mounts
# inside the build, and Z relabels only this disposable path on SELinux hosts.
test_tmp=$(mktemp -d "$work/tmp/rpm-tests.XXXXXX")
chmod 1777 "$test_tmp"

[[ -c /dev/fuse ]] || sudo modprobe fuse
[[ -c /dev/fuse ]] || { echo "Fedora's gocryptfs tests require /dev/fuse" >&2; exit 1; }
# Keep mandatory options in this array so nounset is also safe on older Bash.
security_options=(--device=/dev/fuse --cap-add=SYS_ADMIN)
if [[ -r /sys/module/apparmor/parameters/enabled ]] &&
        [[ $(cat /sys/module/apparmor/parameters/enabled) == Y ]]; then
    # Ubuntu's default container profile denies the mounts tested by fusermount.
    security_options+=(--security-opt=apparmor=unconfined)
fi

# Keep the complete compiler/check output on the host even when a failed RUN cannot
# produce an image to export. pipefail preserves the build's original failure status.
evidence="$work/tmp/rpm-build-evidence"
mkdir -p "$evidence"
sudo TMPDIR="$work/tmp" podman build --pull=newer --target go-security \
    --ulimit=nofile=65536:65536 \
    --volume "$test_tmp:/tmp:rw,rprivate,Z" \
    "${security_options[@]}" \
    --iidfile "$context/image-id" -t "$image_tag" -f "$source_dir/distro/Containerfile" "$source_dir" \
    2>&1 | tee "$evidence/build.log"
image_id=$(sudo cat "$context/image-id")
[[ $image_id =~ ^(sha256:)?[a-f0-9]{64}$ ]] || { echo "The RPM build did not return an immutable image ID" >&2; exit 1; }
container=$(sudo podman create --pull=never "$image_id" /bin/true)
sudo podman cp "$container:/out" "$context/out"
sudo podman rm "$container" >/dev/null
container=
# Release only this build's temporary tag; preserve shared parent/source-stage caches.
sudo podman rmi --no-prune "$image_tag" >/dev/null
image_id=
sudo chown -R --no-dereference "$(id -u):$(id -g)" "$context"
python3 - "$context/out" <<'PY'
import json
from pathlib import Path
import sys
root = Path(sys.argv[1])
data = json.loads((root / "provenance.json").read_text())
expected = {"gocryptfs", "ipp-usb", "toolbox", "skopeo", "buildah", "podman",
            "python-anyio", "python-pillow", "python-certifi"}
if data.get("schema") != 1 or data.get("fedora") != 44 or len(data.get("packages", [])) != len(expected):
    raise SystemExit("Incomplete Fedora RPM rebuild provenance")
if {entry["source"]["name"] for entry in data["packages"]} != expected:
    raise SystemExit("The RPM build did not cover the reviewed package set")
for entry in data["packages"]:
    source = root / "sources" / entry["rebuilt_source"]["filename"]
    if not source.is_file() or source.is_symlink():
        raise SystemExit("Rebuilt source RPM is missing")
if not (root / "logs").is_dir() or not (root / "rpms").is_dir():
    raise SystemExit("Rebuilt RPMs and their original test logs are required")
for filename in ("cosign", "provenance.json", "cosign-source.zip", "LICENSE", "GO-LICENSE"):
    if not (root / "cosign" / filename).is_file():
        raise SystemExit("Cosign rebuild and its corresponding sources are required")
print("Fedora package rebuilds, original checks and source artifacts exported")
PY
sudo mv -- "$context" "$work/go-security"
context=

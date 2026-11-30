#!/usr/bin/env bash
# Exercise the complete repository suite with the final image's own interpreter.
# Test state lives only in this disposable, unprivileged container's private /tmp.
set -euo pipefail
source_image=${1:?local OS image}
report=${2:?test log path}
source_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)
test_uid=$(id -u)
test_gid=$(id -g)
[[ $test_uid =~ ^[1-9][0-9]*$ && $test_gid =~ ^[0-9]+$ ]] || { echo 'Run the image tests as the unprivileged checkout owner' >&2; exit 1; }
image_id=$(sudo podman image inspect --format '{{.Id}}' "$source_image")
[[ $image_id =~ ^(sha256:)?[0-9a-f]{64}$ ]] || { echo 'Expected an immutable local image ID' >&2; exit 1; }
mkdir -p "$(dirname "$report")"
printf 'Testing final image %s\n' "$image_id" > "$report"
sudo podman run --rm --pull=never --read-only --network none \
    --user "$test_uid:$test_gid" --cap-drop ALL --security-opt no-new-privileges \
    --ulimit=nofile=65536:65536 \
    --tmpfs /tmp:rw,exec,nosuid,nodev,mode=1777 \
    --env HOME=/tmp/omnilaunch-tests --env TMPDIR=/tmp --env PYTHONDONTWRITEBYTECODE=1 \
    --workdir /src --entrypoint /usr/bin/bash \
    -v "$source_dir:/src:ro" "$image_id" -eu -c '
        umask 077
        mkdir -p "$HOME"
        /usr/bin/python3 --version
        exec /usr/bin/python3 -B -m unittest discover -s tests -v
    ' 2>&1 | tee -a "$report"

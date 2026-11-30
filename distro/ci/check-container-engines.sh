#!/usr/bin/env bash
# Run inside a disposable privileged test container, without host stores or secrets.
# This exercises the rebuilt engines together; it does not change host SELinux.
set -euo pipefail
umask 077

[[ $(id -u) == 0 ]] || { echo "Container-engine integration requires container root" >&2; exit 1; }
case $(uname -m) in
    x86_64) architecture=amd64 ;;
    aarch64) architecture=arm64 ;;
    *) echo "Unsupported container-engine test architecture" >&2; exit 1 ;;
esac
base=quay.io/fedora/fedora@sha256:297110caddf523473d9b74d44bbbeb8fcd23975054078b8dbbd5eeb72a24403c
base_tag=localhost/omnilaunch-engine-check:base
derived_tag=localhost/omnilaunch-engine-check:derived
work=$(mktemp -d /var/tmp/omnilaunch-engines.XXXXXX)
mkdir -p "$work/root" "$work/run" "$work/tmp"
export CONTAINERS_STORAGE_CONF="$work/storage.conf"
export REGISTRY_AUTH_FILE="$work/auth.json"
export XDG_RUNTIME_DIR="$work/run"
export TMPDIR="$work/tmp"
printf '{"auths":{}}\n' > "$REGISTRY_AUTH_FILE"
cat > "$CONTAINERS_STORAGE_CONF" <<EOF
[storage]
driver = "vfs"
graphroot = "$work/root"
runroot = "$work/run"
EOF
podman=(podman --root "$work/root" --runroot "$work/run" --storage-driver vfs
        --cgroup-manager cgroupfs --events-backend file)
buildah=(buildah --root "$work/root" --runroot "$work/run" --storage-driver vfs)

cleanup() {
    local status=$?
    trap - EXIT
    set +e
    timeout --kill-after=5s 20s "${podman[@]}" rm --force --all >/dev/null 2>&1
    timeout --kill-after=5s 20s "${buildah[@]}" rm --all >/dev/null 2>&1
    rm -rf -- "$work"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
deadline() { timeout --foreground --kill-after=15s 300s "$@"; }

rpm -q podman buildah skopeo
deadline "${podman[@]}" --version
deadline "${buildah[@]}" --version
deadline skopeo --version

# Resolve only this immutable manifest; the archive imports through Podman's API.
deadline skopeo --override-os linux --override-arch "$architecture" copy \
    --retry-times 3 --src-no-creds "docker://$base" "oci-archive:$work/base.oci:$base_tag"
deadline "${podman[@]}" load --quiet --input "$work/base.oci"
run_options=(--rm --pull=never --network=none --cgroups=disabled --pids-limit=-1
             --security-opt label=disable)
printf 'OMNILAUNCH_CONTAINER_BASE_OK\n' > "$work/base.expected"
deadline "${podman[@]}" run "${run_options[@]}" --entrypoint /bin/sh "$base_tag" \
    -ec 'printf "OMNILAUNCH_CONTAINER_BASE_OK\n"' > "$work/base.actual"
cmp "$work/base.expected" "$work/base.actual"
cat "$work/base.actual"

# Buildah and Podman must read/write the same private containers/storage graph.
working=$(deadline "${buildah[@]}" from --pull=never --security-opt label=disable "$base_tag")
printf 'OMNILAUNCH_CONTAINER_DERIVED_OK\n' > "$work/fixture"
deadline "${buildah[@]}" copy "$working" "$work/fixture" /opt/omnilaunch-engine-probe
deadline "${buildah[@]}" config --entrypoint '[]' \
    --cmd '["/usr/bin/cat", "/opt/omnilaunch-engine-probe"]' \
    --label org.omnilaunch.engine-test=1 "$working"
deadline "${buildah[@]}" commit --format oci --rm "$working" "$derived_tag"
deadline "${podman[@]}" run "${run_options[@]}" "$derived_tag" > "$work/derived.actual"
cmp "$work/fixture" "$work/derived.actual"
cat "$work/derived.actual"

# Skopeo must inspect the image Buildah committed, including its exact config.
deadline skopeo inspect --config "containers-storage:$derived_tag" > "$work/config.json"
python3 - "$work/config.json" "$architecture" <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as stream:
    image = json.load(stream)
assert image["os"] == "linux", image
assert image["architecture"] == sys.argv[2], image
assert image["config"]["Labels"]["org.omnilaunch.engine-test"] == "1", image
assert image["config"]["Cmd"] == ["/usr/bin/cat", "/opt/omnilaunch-engine-probe"], image
assert not image["config"].get("Entrypoint"), image
print(json.dumps(image, sort_keys=True))
PY
printf 'OMNILAUNCH_CONTAINER_ENGINES_OK\n'

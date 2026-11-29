#!/usr/bin/env bash
# Validate the release orchestration before starting expensive image builds.
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
curl --fail --show-error --silent --location --proto '=https' --proto-redir '=https' \
    --retry 3 --connect-timeout 30 --max-time 180 \
    https://github.com/rhysd/actionlint/releases/download/v1.7.12/actionlint_1.7.12_linux_amd64.tar.gz \
    -o "$work/actionlint.tar.gz"
printf '%s  %s\n' 8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8 \
    "$work/actionlint.tar.gz" | sha256sum --check --status
tar -xzf "$work/actionlint.tar.gz" -C "$work" actionlint
"$work/actionlint" -color
while IFS= read -r -d '' file; do bash -n "$file"; done < <(find distro -type f -name '*.sh' -print0)
for file in distro/build/omnilaunch-os distro/build/omnilaunch-os-apps \
            distro/build/omnilaunch-os-welcome distro/build/omnilaunch-os-verify-updates; do
    bash -n "$file"
done
python3 -m compileall -q omnilaunch distro
python3 -m py_compile distro/build/omnilaunch-os-verify-image

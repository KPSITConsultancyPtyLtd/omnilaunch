#!/usr/bin/bash
# Build Fedora's existing packages in a disposable build stage, retaining RPM metadata and tests.
set -euo pipefail
umask 022  # Only public sources/artifacts; the unprivileged builder must be able to read them.
SRC=$(realpath "${1:?usage: rebuild-go-packages.sh <source> <output>}")
OUT=${2:?usage: rebuild-go-packages.sh <source> <output>}
[[ $EUID -eq 0 ]] || { echo "The disposable RPM build stage must start as root" >&2; exit 1; }

# The build root never enables testing or third-party repositories. The actual package builds
# run as an unprivileged user; only DNF's build-dependency transactions run as root.
dnf -y --repo=fedora --repo=updates --setopt=install_weak_deps=False install \
    python3 python3-rpm rpm-build rpmdevtools redhat-rpm-config dnf5-plugins \
    golang go-rpm-macros go-vendor-tools gcc git-core gnupg2 shadow-utils \
    curl tar gzip bzip2 xz cpio
useradd --system --no-log-init --create-home --home-dir /var/lib/omnilaunch-rpm \
    --shell /usr/bin/bash omnilaunch-rpm
export GOTOOLCHAIN=local GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org
python3 "$SRC/distro/build/rebuild-go-packages.py" build \
    --source-dir "$SRC/distro/build" --output "$OUT"

# Cosign needs its own newer, pinned SDK. Its helper does not replace Fedora's compiler.
install -d -o omnilaunch-rpm -g omnilaunch-rpm "$OUT/cosign"
runuser -u omnilaunch-rpm -- python3 "$SRC/distro/build/rebuild-cosign.py" --output "$OUT/cosign"

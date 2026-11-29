#!/usr/bin/env bash
# Run in the pinned Fedora builder against a disposable writable live-container
# root. OCI layers do not reliably retain all SELinux labels; label this final
# tree immediately before SquashFS captures its xattrs, without changing the OS image.
set -euo pipefail
dnf install -y policycoreutils attr
policy=/rootfs/etc/selinux/targeted/contexts/files/file_contexts
[[ -s $policy ]] || { echo 'The live image has no SELinux file-context policy' >&2; exit 1; }
setfiles -m -F -r /rootfs "$policy" /rootfs
# Fail here if the builder lacks permission to label files. Never silently boot
# a permissive image to work around missing filesystem metadata.
getfattr --only-values -n security.selinux /rootfs/usr/libexec/omnilaunch-live-health > /tmp/live-health.context
[[ -s /tmp/live-health.context ]] || { echo 'SELinux labels were not applied' >&2; exit 1; }
exec /src/build_iso.sh

#!/usr/bin/env bash
# Run in the pinned Fedora builder against a disposable writable live-container
# root. OCI layers do not reliably retain all SELinux labels; label this final
# tree immediately before SquashFS captures its xattrs, without changing the OS image.
set -euo pipefail
dnf install -y policycoreutils attr
policy=/rootfs/etc/selinux/targeted/contexts/files/file_contexts
[[ -s $policy ]] || { echo 'The live image has no SELinux file-context policy' >&2; exit 1; }
# OverlayFS metadata copy-up can split hard links. Visit every pathname rather
# than skipping aliases on the assumption that labeling one inode labels them all.
setfiles -A -m -F -r /rootfs "$policy" /rootfs
# Fail here if the builder lacks permission to label files. Never silently boot
# a permissive image to work around missing filesystem metadata.
getfattr --only-values -n security.selinux /rootfs/usr/libexec/omnilaunch-live-health > /tmp/live-health.context
[[ -s /tmp/live-health.context ]] || { echo 'SELinux labels were not applied' >&2; exit 1; }

# A successful relabel alone does not prove every alias received its context.
# Check the resulting tree against the same target policy without changing it.
# With -A, the verifier cannot repeat the inode-cache omission above; -n -v
# prints any remaining change even though setfiles otherwise exits successfully.
verification=$(mktemp)
trap 'rm -f "$verification"' EXIT
if ! setfiles -A -m -n -v -F -r /rootfs "$policy" /rootfs > "$verification"; then
    cat "$verification" >&2
    echo 'SELinux label verification failed' >&2
    exit 1
fi
if [[ -s $verification ]]; then
    cat "$verification" >&2
    echo 'The live filesystem still has incorrect SELinux labels' >&2
    exit 1
fi
rm -f "$verification"
trap - EXIT
exec /src/build_iso.sh

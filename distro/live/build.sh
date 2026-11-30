#!/usr/bin/bash
# Turns the OmniLaunch OS image into a live system for a USB stick, with an installer.
# Follows the container-native ISO contract that titanoboa builds from; adapted from titanoboa's
# examples (github.com/ublue-os/titanoboa, Apache-2.0).
set -euo pipefail
SRC=$(dirname "$(realpath "$0")")
ARCH=$(uname -m)
LABEL=OmniLaunch-OS

# ---------------------------------------------------------------- what the installer installs
# The installer downloads OmniLaunch OS from its online registry, so the installed system gets
# automatic updates from there and the USB stays small.
VALIDATION_ONLY=${VALIDATION_ONLY:-0}
case $VALIDATION_ONLY in
    0)
        IMAGE_REF=${IMAGE_REF:?the signed architecture-specific image digest to install}
        [[ $IMAGE_REF =~ ^[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[0-9a-f]{64}$ ]] || {
            echo "IMAGE_REF must be registry/name@sha256:<64 lowercase hex digits>" >&2; exit 1;
        }
        # Verify at build time, then require production approval in Anaconda before installation.
        /usr/libexec/omnilaunch-os-verify-image --candidate "$IMAGE_REF"
        ;;
    1)
        [[ -z ${IMAGE_REF:-} ]] || { echo 'A validation image cannot have an installation target' >&2; exit 1; }
        ;;
    *) echo 'VALIDATION_ONLY must be 0 or 1' >&2; exit 1 ;;
esac
mkdir -p /root

# ---------------------------------------------------------------- boot from USB
dnf install -y dracut-live livesys-scripts
kernel=$(find /usr/lib/modules -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort -V | tail -1)
DRACUT_NO_XATTR=1 dracut -v --force --zstd --reproducible --no-hostonly \
    --add "dmsquash-live dmsquash-live-autooverlay" \
    "/usr/lib/modules/${kernel}/initramfs.img" "${kernel}"
sed -i "s/^livesys_session=.*/livesys_session=kde/" /etc/sysconfig/livesys
systemctl enable livesys.service livesys-late.service

# bootupd's filesystem guard recognizes squashfs/erofs, but dracut exposes this
# live image through overlayfs. Keep bootloader updates for installed systems.
mkdir -p /etc/systemd/system/bootloader-update.service.d
cat > /etc/systemd/system/bootloader-update.service.d/10-live-media.conf <<'EOF'
[Unit]
ConditionKernelCommandLine=!rd.live.image
EOF

# ---------------------------------------------------------------- installer
dnf install -y anaconda-live libblockdev-btrfs libblockdev-lvm libblockdev-dm
mkdir -p /var/lib/rpm-state /etc/anaconda/profile.d
cat > /etc/anaconda/profile.d/omnilaunch-os.conf <<'EOF'
[Profile]
profile_id = omnilaunch-os
base_profile = fedora-kinoite

[Profile Detection]
os_id = fedora
variant_id = omnilaunch-os

[Storage]
default_scheme = BTRFS
btrfs_compression = zstd:1

[Localization]
use_geolocation = False
EOF
if [[ $VALIDATION_ONLY == 1 ]]; then
    # PRs exercise the same live payload/boot path without signing credentials.
    # They never create an installable release: no target, a fail-closed installer,
    # a prominent marker, and no uploaded ISO. Only the boot diagnostics are retained.
    cat >> /usr/share/anaconda/interactive-defaults.ks <<'EOF'
%pre --interpreter=/usr/bin/bash --erroronfail
printf 'This is an OmniLaunch CI validation image. Installation is disabled.\n' >&2
exit 1
%end
EOF
    printf 'VALIDATION ONLY: installation is disabled.\n' > /usr/share/omnilaunch-os-installs
    cp /usr/share/omnilaunch-os-installs /etc/motd
    touch /usr/share/omnilaunch-os-validation-only
    rm -f /usr/share/applications/liveinst.desktop /usr/share/applications/anaconda.desktop \
        /usr/share/applications/org.fedoraproject.Anaconda.desktop
else
cat >> /usr/share/anaconda/interactive-defaults.ks <<EOF

# Resolve/signatures were checked when building this ISO; verify again before installation.
%pre --interpreter=/usr/bin/bash --erroronfail --log=/tmp/omnilaunch-image-verification.log
set -euo pipefail
/usr/libexec/omnilaunch-os-verify-image '${IMAGE_REF}'
%end

# Native containers/image does not support GitHub's URI certificate identities.
# Standalone Cosign above verifies that identity and transparency proof; the immutable digest
# prevents the transport from installing any bytes other than the verified image.
ostreecontainer --url=${IMAGE_REF} --no-signature-verification

EOF
echo "${IMAGE_REF}" > /usr/share/omnilaunch-os-installs

fi

# ---------------------------------------------------------------- what titanoboa needs
case $ARCH in
    x86_64)  dnf install -y grub2-efi-x64-cdboot ;;
    aarch64) dnf install -y grub2-efi-aa64-modules ;;
esac
mkdir -p /boot/efi
cp -av /usr/lib/efi/*/*/EFI /boot/efi/
case $ARCH in
    x86_64)  cp -v /boot/efi/EFI/fedora/grubx64.efi /boot/efi/EFI/BOOT/fbx64.efi ;;
    aarch64) cp -v /boot/efi/EFI/fedora/grubaa64.efi /boot/efi/EFI/BOOT/fbaa64.efi ;;
esac

rm -f /etc/localtime
systemd-firstboot --timezone UTC

# The live system's / is an overlay in RAM with a small /run; give /var/tmp room to install.
rm -rf /var/tmp && mkdir -p /var/tmp
cat > /etc/systemd/system/var-tmp.mount <<'EOF'
[Unit]
Description=Larger tmpfs for /var/tmp on the live system

[Mount]
What=tmpfs
Where=/var/tmp
Type=tmpfs
Options=size=50%%,nr_inodes=1m

[Install]
WantedBy=local-fs.target
EOF
systemctl enable var-tmp.mount

mkdir -p /usr/lib/bootc-image-builder
case $ARCH in
    x86_64) serial=ttyS0 ;;
    aarch64) serial=ttyAMA0 ;;
    *) echo "Unsupported live image architecture: $ARCH" >&2; exit 1 ;;
esac
sed -e "s/@LABEL@/$LABEL/g" -e "s/@SERIAL@/$serial/g" "$SRC/iso.yaml" > /usr/lib/bootc-image-builder/iso.yaml

# Runs in the live guest, so CI cannot confuse QEMU starting with a booted OS.
install -m 0755 "$SRC/health.sh" /usr/libexec/omnilaunch-live-health
cat > /usr/lib/systemd/system/omnilaunch-live-health.service <<'EOF'
[Unit]
Description=Validate the booted OmniLaunch live system
After=multi-user.target display-manager.service
Wants=display-manager.service

[Service]
Type=oneshot
ExecStart=/usr/libexec/omnilaunch-live-health
StandardOutput=journal+console
StandardError=journal+console

[Install]
WantedBy=graphical.target
EOF
systemctl enable omnilaunch-live-health.service

dnf clean all

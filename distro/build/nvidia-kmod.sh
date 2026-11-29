#!/usr/bin/bash
# Builds NVIDIA's open kernel driver (RTX 20-series / GTX 16-series and newer, including RTX 50
# "Blackwell", which only works with the open driver) for the image's kernel, from RPM Fusion.
# Runs in a throwaway build stage; only the finished driver package is copied into the image, in /out.
#
# Secure Boot: if a signing key is supplied (build secrets mok_key and mok_cert, made with
# distro/make-secure-boot-key.sh), the driver is signed with it and the certificate is shipped so it
# can be enrolled. Without one, Secure Boot systems use the available Nouveau fallback.
set -euo pipefail
mkdir -p /out
if [[ $(uname -m) != x86_64 ]]; then echo "NVIDIA desktop drivers: x86_64 only, skipping"; exit 0; fi
KVER=$(cat /usr/lib/modules/.omnilaunch-kernel)
work=
unpacked=
cleanup() {
    rm -f /etc/pki/akmods/private/private_key.priv
    [[ -z $work ]] || rm -rf -- "$work"
    [[ -z $unpacked ]] || rm -rf -- "$unpacked"
}
trap cleanup EXIT

bash "$(dirname "$(realpath "$0")")/rpmfusion.sh"
echo "%_with_kmod_nvidia_open 1" > /etc/rpm/macros.nvidia-kmod
dnf -y install "kernel-devel-${KVER}" akmods elfutils-libelf-devel cpio openssl python3 zstd
# akmod-nvidia's install script tries to build the driver as root, which akmods refuses (and dnf treats
# as fatal). Install it without scripts; the driver is built properly below.
dnf -y install --setopt=tsflags=noscripts akmod-nvidia

if [[ -s /run/secrets/mok_key || -s /run/secrets/mok_cert ]]; then
    [[ -s /run/secrets/mok_key && -s /run/secrets/mok_cert ]] || {
        echo "Secure Boot requires both mok_key and mok_cert" >&2; exit 1;
    }
    openssl pkey -in /run/secrets/mok_key -check -noout
    openssl x509 -inform DER -in /run/secrets/mok_cert -checkend 2592000 -noout
    key_public=$(openssl pkey -in /run/secrets/mok_key -pubout | openssl dgst -sha256)
    cert_public=$(openssl x509 -inform DER -in /run/secrets/mok_cert -pubkey -noout | openssl dgst -sha256)
    [[ $key_public == "$cert_public" ]] || { echo "Secure Boot key does not match its certificate" >&2; exit 1; }
    echo "Signing the driver for Secure Boot"
    install -D -m 0640 -o root -g akmods /run/secrets/mok_key /etc/pki/akmods/private/private_key.priv
    install -D -m 0644 /run/secrets/mok_cert /etc/pki/akmods/certs/public_key.der
    cp /etc/pki/akmods/certs/public_key.der /out/secure-boot.der
else
    echo "No module signing key supplied: Secure Boot systems will use the Nouveau fallback"
    rm -rf /etc/pki/akmods/private /etc/pki/akmods/certs     # don't sign with a throwaway key
fi

# akmods refuses to build as root, so build with its own builder as the unprivileged akmods user.
srpm=$(readlink -f /usr/src/akmods/nvidia-kmod.latest)
[[ -f $srpm ]] || { echo "No NVIDIA driver source package: $(ls /usr/src/akmods)" >&2; exit 1; }
work=$(mktemp -d) && chown akmods:akmods "$work" && chmod 755 "$work"
if ! runuser -u akmods -- env HOME="$work" TMPDIR="$work" \
        akmodsbuild --kernels "$KVER" --outputdir "$work" "$srpm"; then
    find "$work" -name '*.log' -exec tail -80 {} +
    exit 1
fi
mapfile -d '' -t rpms < <(find "$work" -name "kmod-nvidia-${KVER}-*.rpm" -print0)
[[ ${#rpms[@]} -gt 0 ]] || { echo "akmodsbuild made no driver package for $KVER" >&2; ls -R "$work"; exit 1; }
cp -- "${rpms[@]}" /out/
# Prove it's the open driver: its licence is "Dual MIT/GPL"; the closed one says "NVIDIA".
unpacked=$(mktemp -d)
for rpm in /out/kmod-nvidia-*.rpm; do rpm2cpio "$rpm" | (cd "$unpacked" && cpio -idm --quiet); done
ko=$(find "$unpacked" -name 'nvidia.ko*' | head -1)
[[ -n $ko ]] || { echo "No nvidia.ko in the driver package:" >&2; find "$unpacked" -name '*.ko*' >&2; exit 1; }
modinfo -F license "$ko" | tee /out/license
grep -q "MIT" /out/license
if [[ -s /out/secure-boot.der ]]; then
    mapfile -d '' -t modules < <(find "$unpacked" -type f -name '*.ko*' -print0)
    python3 "$(dirname "$(realpath "$0")")/verify-module-signature.py" /out/secure-boot.der "${modules[@]}"
fi
ls -l /out

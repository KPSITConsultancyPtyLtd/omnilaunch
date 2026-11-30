#!/usr/bin/env bash
# Exercise the actual ISO's UEFI bootloader, kernel, initramfs and graphical live guest.
# Usage: boot-iso.sh ISO x86_64|aarch64 LOG_DIRECTORY
set -euo pipefail
iso=$(realpath "${1:?ISO path}")
arch=${2:?architecture}
logs=${3:?log directory}
mkdir -p "$logs"
logs=$(realpath "$logs")
log=$logs/boot.log
# A repeated invocation must not accept a previous guest's success marker.
: > "$log"
accel=(-accel "tcg,thread=multi")
limit=2400
if [[ -r /dev/kvm && -w /dev/kvm ]]; then accel=(-accel kvm -cpu host); limit=900; fi
case $arch in
    x86_64)
        qemu="qemu-system-x86_64"
        code=/usr/share/OVMF/OVMF_CODE_4M.fd
        vars=/usr/share/OVMF/OVMF_VARS_4M.fd
        machine=(-machine q35 -device virtio-vga)
        ;;
    aarch64)
        qemu="qemu-system-aarch64"
        code=/usr/share/AAVMF/AAVMF_CODE.fd
        vars=/usr/share/AAVMF/AAVMF_VARS.fd
        machine=(-machine virt -device virtio-gpu-pci)
        [[ ${accel[1]} != kvm ]] && accel+=(-cpu max)
        ;;
    *) echo "Unsupported boot-test architecture: $arch" >&2; exit 2 ;;
esac
[[ -r $code && -r $vars ]] || { echo 'Missing UEFI firmware files' >&2; exit 1; }
cp "$vars" "$logs/uefi-vars.fd"
# No -kernel/-initrd shortcuts: this must exercise the ISO's real firmware boot path.
"$qemu" "${machine[@]}" "${accel[@]}" -m 6144 -smp 4 -no-reboot \
    -display none -serial "file:$log" -monitor none \
    -drive "if=pflash,format=raw,readonly=on,file=$code" \
    -drive "if=pflash,format=raw,file=$logs/uefi-vars.fd" \
    -device virtio-scsi-pci \
    -drive "file=$iso,if=none,id=cd,format=raw,media=cdrom,readonly=on" -device scsi-cd,drive=cd \
    -boot order=d > "$logs/qemu.log" 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
end=$((SECONDS + limit))
while ((SECONDS < end)); do
    if [[ -f $log ]] && grep -q 'OMNILAUNCH_LIVE_BOOT_OK' "$log"; then
        echo 'PASS: UEFI ISO booted; guest validated branding, verifier, enforcing SELinux and display manager'
        exit 0
    fi
    if [[ -f $log ]] && grep -qE 'Kernel panic|dracut-emergency|Entering emergency mode' "$log"; then break; fi
    kill -0 "$pid" 2>/dev/null || break
    sleep 5
done
tail -n 80 "$log" "$logs/qemu.log" >&2 || true
echo 'The actual ISO did not pass its live-guest checks before the deadline' >&2
exit 1

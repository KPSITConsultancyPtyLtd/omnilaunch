#!/usr/bin/bash
# Non-destructive acceptance checks inside the running live guest.
set -euo pipefail

diagnostic() {
    local label=$1
    shift
    printf '\nOMNILAUNCH_LIVE_DIAGNOSTIC %s\n' "$label"
    # Bound each query to four seconds (one-second kill grace) and 16 KiB.
    # A journal entry must never impersonate the reserved success marker
    # consumed by the host boot test.
    timeout --kill-after=1s 4s "$@" 2>&1 | head -c 16384 |
        sed 's/OMNILAUNCH_LIVE_BOOT_OK/[diagnostic health marker redacted]/g'
    local command_status=${PIPESTATUS[0]}
    printf '\nOMNILAUNCH_LIVE_DIAGNOSTIC_STATUS %s %s\n' "$label" "$command_status"
}

finish() {
    local health_status=$1
    trap - EXIT
    set +e
    local context_paths=(/usr/lib/kbd/keymaps/xkb/at-mac.map.gz
                         /usr/lib/kbd/keymaps/xkb/de-mac.map.gz
                         /usr/lib/kbd/keymaps/xkb/ba-unicode.map.gz
                         /usr/lib/kbd/keymaps/xkb/hr-unicode.map.gz
                         /usr/lib/kbd/keymaps/xkb/rs-latinunicode.map.gz
                         /usr/lib/locale/locale-archive /etc/localtime
                         /usr/share/zoneinfo/UTC /usr/share/zoneinfo/Etc/UTC)
    diagnostic kernel uname -r
    diagnostic selinux-state sestatus
    diagnostic selinux-packages rpm -q kernel-core selinux-policy selinux-policy-targeted policycoreutils kbd kbd-misc kbd-legacy
    diagnostic selinux-kernel-policy grep -H . /sys/fs/selinux/enforce /sys/fs/selinux/deny_unknown /sys/fs/selinux/reject_unknown /sys/fs/selinux/policyvers
    diagnostic file-owners rpm -qf -- "${context_paths[@]}"
    diagnostic file-contexts ls -liZ -- "${context_paths[@]}"
    diagnostic file-expected-contexts matchpathcon -- "${context_paths[@]}"
    diagnostic file-label-comparison matchpathcon -V -- "${context_paths[@]}"
    diagnostic service-status systemctl --no-pager --full status bootloader-update.service gssproxy.service systemd-hwdb-update.service
    diagnostic bootloader-journal journalctl --boot --no-pager --output=short-monotonic --unit=bootloader-update.service --lines=40
    diagnostic gssproxy-journal journalctl --boot --no-pager --output=short-monotonic --unit=gssproxy.service --lines=40
    diagnostic hwdb-journal journalctl --boot --no-pager --output=short-monotonic --unit=systemd-hwdb-update.service --lines=40
    diagnostic failed-units systemctl --failed --no-pager --plain --no-legend
    diagnostic boot-errors journalctl --boot --no-pager --output=short-monotonic --priority=err --lines=60
    printf '\nOMNILAUNCH_LIVE_HEALTH_STATUS %s\n' "$health_status"
    if [[ $health_status == 0 ]]; then
        printf '\nOMNILAUNCH_LIVE_BOOT_OK\n'
    fi
    exit "$health_status"
}
trap 'finish "$?"' EXIT

grep -q '^NAME="OmniLaunch OS"' /etc/os-release
[[ -s /usr/share/omnilaunch-os-installs ]]
[[ -x /usr/libexec/omnilaunch-os-verify-image ]]
[[ -r /usr/share/omnilaunch-os/trust.json ]]
omnilaunch --version
[[ $(getenforce) == Enforcing ]]
systemctl is-active --quiet display-manager.service

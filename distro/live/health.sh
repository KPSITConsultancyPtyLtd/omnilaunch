#!/usr/bin/bash
# Non-destructive acceptance checks inside the running live guest.
set -euo pipefail
grep -q '^NAME="OmniLaunch OS"' /etc/os-release
[[ -s /usr/share/omnilaunch-os-installs ]]
[[ -x /usr/libexec/omnilaunch-os-verify-image ]]
[[ -r /usr/share/omnilaunch-os/trust.json ]]
omnilaunch --version
[[ $(getenforce) == Enforcing ]]
systemctl is-active --quiet display-manager.service
printf '\nOMNILAUNCH_LIVE_BOOT_OK\n'

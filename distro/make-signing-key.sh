#!/usr/bin/env bash
# Optional key pair for a separately configured private deployment. The official
# release uses GitHub OIDC / Cosign keyless signing and does not need this key.
# Private material is created outside the repository and is never printed.
set -euo pipefail
command -v cosign >/dev/null || { echo 'Install cosign before generating a private deployment key' >&2; exit 1; }
private_dir=${1:-${XDG_CONFIG_HOME:-$HOME/.config}/omnilaunch-signing}
umask 077
mkdir -p "$private_dir"
private_dir=$(cd "$private_dir" && pwd)
for file in "$private_dir/omnilaunch-cosign.key" "$private_dir/omnilaunch-cosign.pub"; do
    [[ ! -e $file && ! -L $file ]] || { echo "Refusing to overwrite $file" >&2; exit 1; }
done
cosign generate-key-pair --output-key-prefix "$private_dir/omnilaunch-cosign"
chmod 0600 "$private_dir/omnilaunch-cosign.key"
printf 'Private key saved to %s; store it securely. It has not been printed or committed.\n' "$private_dir/omnilaunch-cosign.key"
printf 'Public key: %s\n' "$private_dir/omnilaunch-cosign.pub"
echo 'The official release trust policy is unchanged; private deployment signing requires its own policy.'

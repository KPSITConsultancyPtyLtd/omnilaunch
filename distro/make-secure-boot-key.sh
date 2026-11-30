#!/usr/bin/env bash
# Makes the key that signs OmniLaunch OS's NVIDIA driver, so it loads with Secure Boot on.
# Run once (macOS or Linux, needs openssl), then add the two files as repository secrets:
#   GitHub → the omnilaunch repo → Settings → Secrets and variables → Actions → New repository secret
#     MOK_KEY   (the private key, base64)
#     MOK_CERT  (the certificate, base64)
# usage: make-secure-boot-key.sh [private output directory]
# Keep the output directory somewhere safe and private, outside the source checkout.
# After the next build, on the installed system run:  omnilaunch-os enroll-key
set -euo pipefail
umask 077
destination=${1:-omnilaunch-secure-boot}
# Refuse an existing directory: an accidental repeat must never rotate the enrolled key.
mkdir -m 0700 -- "$destination"
cd -- "$destination"
openssl req -new -x509 -newkey rsa:3072 -nodes -days 3650 -sha256 \
    -subj "/CN=OmniLaunch OS driver signing/" \
    -keyout omnilaunch-mok.priv -outform DER -out omnilaunch-mok.der
base64 < omnilaunch-mok.priv | tr -d '\n' > MOK_KEY.base64
base64 < omnilaunch-mok.der | tr -d '\n' > MOK_CERT.base64
echo "Created signing material in $(pwd). No existing key was overwritten."
echo "In that directory, set repository secrets with:"
echo "  gh secret set MOK_KEY --repo KPSITConsultancyPtyLtd/omnilaunch < MOK_KEY.base64"
echo "  gh secret set MOK_CERT --repo KPSITConsultancyPtyLtd/omnilaunch < MOK_CERT.base64"
echo "Keep the private key and base64 file securely; never commit them."

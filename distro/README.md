# OmniLaunch OS

OmniLaunch OS integrates a Fedora Kinoite/KDE desktop, bootc updates and application compatibility
tools. It targets x86_64 PCs and aarch64 virtual machines. Compatibility, acceleration and performance
must be validated on the intended hardware.

| Applications | x86_64 | aarch64 |
|---|---|---|
| Native Linux and Flatpak | Native execution | Native ARM execution |
| Windows applications | Wine | Intel Wine through Box64/FEX, with translation overhead |
| Windows games | Steam/Proton, Gamescope and MangoHud | Wine where the application and graphics stack support it |
| Android APKs | Waydroid; supported app architectures | Waydroid; supported app architectures |
| macOS desktop applications | Unsupported | Unsupported |

Some DRM, anti-cheat, drivers and Windows kernel facilities are unsupported. OmniLaunch cannot guarantee
that every application will run. See [production acceptance](../docs/production-readiness.md).

## Install a verified release

Use a successful **main-branch** run of [the distro workflow](https://github.com/KPSITConsultancyPtyLtd/omnilaunch/actions/workflows/distro.yml).
The `OmniLaunch-OS-x86_64` and `OmniLaunch-OS-aarch64` artifacts are retained for 14 days. Each contains
an ISO, a SHA-256 checksum file and a Sigstore verification bundle. Review images have installation
disabled and are not published as release artifacts.

Before writing an ISO to removable media, use a trusted [Cosign installation](https://docs.sigstore.dev/cosign/system_config/installation/)
to verify its checksum signature, then check the ISO bytes:

```sh
cosign verify-blob \
  --certificate-identity 'https://github.com/KPSITConsultancyPtyLtd/omnilaunch/.github/workflows/distro.yml@refs/heads/main' \
  --certificate-oidc-issuer 'https://token.actions.githubusercontent.com' \
  --bundle OmniLaunch-OS-x86_64.iso.sha256.sigstore.json \
  OmniLaunch-OS-x86_64.iso.sha256
sha256sum --check OmniLaunch-OS-x86_64.iso.sha256
```

Use the aarch64 filenames for ARM. On macOS, `shasum -a 256 -c` checks the checksum file. Stop if either
verification fails. [Sigstore's verification guide](https://docs.sigstore.dev/cosign/verifying/verify/)
describes certificate identity and issuer checks.

- **Intel/AMD PC:** write the verified x86_64 ISO to a sufficiently large USB drive with
  [Fedora Media Writer](https://fedoraproject.org/workstation/download), boot its UEFI entry, try the live
  desktop, then select **Install to Hard Drive**.
- **Apple Silicon VM:** use aarch64 with [UTM](https://mac.getutm.app/), **Virtualize → Linux**, and at
  least 4 GB RAM/30 GB disk. Applications may need more resources.
- **Apple Silicon hardware:** this generic ISO is not a native Mac installer. The separate
  [Fedora Asahi Remix](https://asahilinux.org/) layering path is experimental:

  ```sh
  git clone https://github.com/KPSITConsultancyPtyLtd/omnilaunch
  cd omnilaunch
  ./distro/install-on-fedora.sh
  ```

Installation requires network access to GHCR and Sigstore verification services. Publication checks
anonymous image access. The installer re-verifies its exact image digest before installation; moving
a registry tag cannot substitute another image.

## First start and applications

The `essential` default installs everyday Flathub applications for email, office, PDFs, media, text,
archives, passwords and device sharing. Firefox comes with the base desktop. Creative applications and
optional game launchers are selected by the `full` profile.

```sh
omnilaunch-os apps                         # progress and Discover
omnilaunch-os apps-profile full            # also select creative/gaming applications
omnilaunch-os apps-profile essential       # select the everyday set
omnilaunch-os apps-profile none            # stop automatic first-run app installation
omnilaunch-os install org.gimp.GIMP         # install one application
```

Changing profiles never removes applications. Remove unwanted applications in Discover; the installation
ledger remembers that choice. `none` does not disable security updates for applications already installed.
Downloads retry after failure, completed installs are preserved, and overlapping invocations leave the
already-running installer in control.
Check `/var/lib/omnilaunch-os/apps-status` or `journalctl -u omnilaunch-os-apps.service` for progress.

Default applications are selected only when their desktop files exist, including Flatpak exports.
Unrelated MIME associations are retained. Change them in **Default Apps** or **Default Apps for File Types**.

Waydroid starts when an Android app needs it. Initial image setup downloads Android and participates in
the launcher's consent flow; the container is not started on every boot.

## Hardware and Secure Boot

Each image builds its NVIDIA module for the included Fedora kernel. Mesa remains available for AMD/Intel,
and Nouveau provides fallback. Before the display manager starts, `omnilaunch-os-graphics.service` tries
NVIDIA and explicitly tries Nouveau for NVIDIA display devices that remain unbound. This does not guarantee
acceleration on every GPU.

A custom NVIDIA module needs a trusted signing certificate to load with Secure Boot enabled:

1. Generate keys on a trusted machine with `./distro/make-secure-boot-key.sh`.
2. Follow its instructions to upload `MOK_KEY.base64` and `MOK_CERT.base64` as repository secrets
   `MOK_KEY` and `MOK_CERT`. Keep the private output directory out of git.
3. Build the release. Incomplete, mismatched or expired keys are rejected; the resulting module's actual
   cryptographic signature is checked against the certificate.
4. Run `omnilaunch-os enroll-key` on the installed machine and complete MOK enrollment at reboot.

Without a configured key, the build identifies the NVIDIA module as unsigned. Secure Boot can block it;
Nouveau fallback is attempted while Secure Boot remains enabled. Validate the driver and acceleration on
the actual machine before deploying graphics workloads.

```sh
omnilaunch-os status
mokutil --sb-state
journalctl -b -u omnilaunch-os-graphics.service
```

Firmware, codecs, printers, scanners and controller packages come from Fedora/RPM Fusion. Package
inclusion does not establish support for every device. See the [hardware acceptance matrix](../docs/performance.md).

## Updates and rollback

The daily updater resolves its architecture-specific channel once, verifies the production signature
and platform, then stages that immutable digest through bootc while retaining the rollback deployment.
Restart to use the new deployment. Flatpak apps receive separate daily updates.

```sh
omnilaunch-os status
omnilaunch-os update
omnilaunch-os rollback
journalctl -u omnilaunch-os-update.service
```

Use `omnilaunch-os update` to follow new releases: plain `bootc upgrade` on a digest-pinned deployment
does not follow the OmniLaunch channel. Requesting `omnilaunch-os rollback` also pauses automatic OS
updates so the daily timer cannot reinstall the release being recovered from. The pause persists across
reboots and remains in place if rollback or a subsequent update fails. `omnilaunch-os status` shows the
pause; a successful `omnilaunch-os update` explicitly resumes the channel. Flatpak updates continue.
This hold is enforced by releases carrying the new updater. Historical rollback targets that predate it
do not honor the pause marker. Boot such a recovery target with networking disconnected, then run
`sudo systemctl disable --now omnilaunch-os-update.timer` before reconnecting. Verify the selected rollback
target's updater behavior during acceptance testing; new source changes cannot retrofit an old deployment.
Rollback changes the OS deployment, not application data or
database migrations. Maintain backups for important workloads.

## Release trust and build gates

[`signing/trust.json`](signing/trust.json) commits the exact repository, GitHub workflow identity and
OIDC issuer. Signing uses short-lived GitHub identity credentials and Sigstore; this pipeline does not
need a long-lived Cosign private key. Verification requires the expected digest, CPU architecture and
**production** annotation. Review-branch signatures and unpromoted candidate signatures are insufficient.

Standalone Cosign performs verification because native containers/image Fulcio currently does not accept
the GitHub URI certificate identity. After verification, the installer imports the **verified immutable
digest** using `ostreecontainer --no-signature-verification`. That transport flag follows the mandatory
`%pre --erroronfail` Cosign check; never remove that check or replace the digest with a tag. See
[containers/image](https://github.com/containers/image/blob/main/signature/fulcio_cert.go) and
[bootc documentation](https://bootc-dev.github.io/bootc/).

Release stages:

1. Build both architectures from one source revision; validate packages, kernel/modules and real
   Windows/Linux/Android application scenarios.
2. Require current Fedora security advisories to be applied. Produce SBOMs and vulnerability reports;
   fixable high/critical findings in Trivy-supported components fail the build. Trivy does not provide
   Fedora RPM vulnerability coverage, so the vendor advisory gate is separate.
3. Publish immutable candidate digests and sign them with a candidate annotation.
4. Build each ISO from that exact digest and boot the actual ISO through UEFI. Guest health requires
   the display manager, OmniLaunch and **SELinux enforcing**.
5. Require both architecture jobs to pass, sign the production release and move update channels.
   An older build cannot replace a newer main revision.

Review jobs use read-only permissions and no module-signing secrets. They boot a local validation ISO
whose installer is disabled, and retain logs rather than publishing an installer. KVM is used when
available; CPU emulation otherwise runs the boot gate rather than silently skipping it.

Actions, Cosign, Trivy, Titanoboa and the ISO-builder image use pinned commits/versions/digests. Fedora
updates remain intentional inputs to weekly security rebuilds. Hardware certification is separate from
CI: see [production acceptance](../docs/production-readiness.md).

## Security boundaries

Wine prefixes do not sandbox applications. X11 clients share access to the desktop session. The Box64
container runner shares the user's home for Windows file integration. Reduced container capabilities do
not remove those permissions; only run trusted applications.

Helper downloads require publisher checksums and validated archive extraction. Fedora/RPM Fusion
packages are signature-checked. The firewall limits unsolicited inbound connections while allowing the
configured desktop-sharing services. Never include signing keys or credentials in bug reports or logs.

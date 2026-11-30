# Production acceptance and release policy

This guide defines the release evidence for OmniLaunch OS. A passing unit test suite is not hardware
certification, and a booted live desktop does not prove every third-party application works.

## Supported Python interpreters

OmniLaunch requires Python 3.11 or newer with current security updates. Use the
[current stable release](https://www.python.org/downloads/) for new installations. Python 3.9
[reached end of life on 2025-10-31](https://peps.python.org/pep-0596/), and Python 3.10
[on 2026-10-01](https://peps.python.org/pep-0619/). Python 3.11's upstream security support is
scheduled through October 2027; review the [official support table](https://devguide.python.org/versions/)
when updating the minimum version.

Host CI runs unit tests and package/CLI smoke checks on Python 3.11, 3.13 and 3.15 across Linux,
macOS and Windows. Real-world integration checks run on both 3.13 and 3.15. The Fedora image's
Python 3.14 separately runs the complete repository unit suite on both native architectures.

## Automated gates

| Gate | Evidence and scope |
|---|---|
| Cross-platform tests | Python regressions on Linux, macOS and Windows; package installation and CLI smoke tests |
| Runtime security | Checksums, HTTPS redirects, archive path/link/device/size limits, content approvals, atomic state, environment and shortcut boundaries |
| Image validation | Required packages, kernel/module consistency, release verification helpers and launcher behavior |
| Production Python | Complete repository unit discovery using the final Fedora image's interpreter on x86_64 and aarch64; failures block release |
| Compatibility | Real Linux and Windows commands, installer/shortcut scenarios, Android APK routing and first-use readiness |
| Container engines | Skopeo pulls a pinned base; Podman runs it; Buildah commits a fixture and configuration that Podman runs and Skopeo verifies in a private store |
| Vulnerabilities | Fedora vendor security-advisory gate plus CycloneDX/Trivy reports; fixable high/critical findings in supported components fail the build |
| Live ISO boot | Actual ISO through UEFI on each architecture; active display manager, OmniLaunch and SELinux enforcing |
| Authenticity | Exact GitHub workflow identity/issuer, immutable platform digest and production annotation after both architectures pass |
| Promotion | Both images from one revision/run, anonymous registry access, and protection against a stale build replacing newer main |

Pull requests run image, compatibility, security and live-boot checks with publication disabled. Their
live images deliberately refuse installation. If a pull request passes application compatibility but fails
the container-engine or security check, the job keeps its failed result and still attempts the live-boot
checks to collect independent diagnostics.
That continuation does not authorize installation or publication. Main-branch jobs also sign candidates, check release
installer configuration, sign ISO checksums and promote verified images. Logs, SBOMs, security reports and
boot diagnostics are Actions artifacts. A cancelled, failed, skipped or expired run is not a passed gate.

The production-interpreter suite runs without network access or secrets in a disposable nonroot
container, with read-only source/root filesystems and private temporary storage. Its log records the
image ID, Python version and individual results, including explicit skips for unavailable compiler
fixtures, and is retained with the security reports. Compiler fixtures run in host test jobs; the
native package stage independently builds and tests the packaged programs.

Installation and update verification fail closed on an invalid identity, annotation, digest, platform,
network response or verifier execution. Failed candidates may exist in the registry, but candidate
signatures do not authorize installed updates.

Trivy does not support Fedora RPM vulnerability detection. The separate DNF security-advisory check
covers available vendor fixes; it is not a claim that every installed component is free of vulnerabilities.

The security artifact contains the raw OCI report, a mounted-filesystem report, a CycloneDX SBOM,
installed RPM inventory, image metadata and the vulnerability database timestamp. The mounted scan
includes RPM-owned Go binaries: package ownership alone does not establish that a bundled dependency
was fixed. It also records each Go binary's SHA-256 and active paths, resolving OSTree hardlinks by inode.
Validation rejects an empty RPM inventory or a Go finding lost between the raw and mounted reports.
All scans use the same downloaded vulnerability database; complete reports retain lower-severity and
unfixed findings even though the blocking gate selects fixable high/critical findings. See
[Trivy coverage](https://trivy.dev/docs/latest/guide/coverage/os/) and
[vulnerability detection](https://trivy.dev/docs/latest/guide/scanner/vulnerability/).

## Before deploying to users

Run the [hardware and workload acceptance matrix](performance.md) on representative target machines.
Record ISO/image digests, CPU/GPU, firmware, Secure Boot state, application versions, steps and logs.
Cover clean installation to a disposable disk, update/rollback, network/audio, graphics acceleration,
display hotplug, suspend/resume and the applications users actually need.

The VM gate checks the live system. It does **not** automate a complete destructive Anaconda installation,
firmware-key enrollment, physical GPU validation or every application workload. These remain explicit
release acceptance checks. Deploy only after the relevant checks pass for the release's support scope.

## Operational behavior

- OS updates stage a verified digest, retain rollback and wait for the user to restart.
- Requesting rollback pauses automatic OS updates across reboots. A queued timer honors the same hold
  under the update lock. The hold remains after rollback, verification or staging failures; a successful
  explicit `omnilaunch-os update` resumes the channel. Flatpak updates continue independently. This hold
  requires an updater version that implements it. Boot historical rollback images without networking and
  run `sudo systemctl disable --now omnilaunch-os-update.timer` before reconnecting; acceptance testing
  must establish that the selected rollback target preserves recovery instead of automatically updating.
- Essential applications are the first-start default. Full/none are explicit choices. Concurrent invocations
  leave the running installer in control, failed downloads retry, and removed applications are not silently reinstalled.
- Waydroid initializes with consent and starts on demand. Android Emulator operations target OmniLaunch's
  own AVD rather than unrelated emulators or connected phones.
- Runtime replacement validates staging before promotion. Normal failures restore the previous version.
  Power loss or forced termination during replacement may leave a preserved backup needing recovery;
  inspect its contents before removing it.
- Environment roots cannot redirect to another host directory. Wine's links inside a prefix remain
  supported, so Windows programs retain the file access described in the security documentation.

## Maintenance and repository controls

Use scheduled rebuilds for Fedora security updates and review vulnerability reports. Investigate upstream
blockers; do not remove scanning or add blanket ignores just to make a build green.

The targeted Go and Python RPM rebuilds start from signed Fedora 44 source packages and retain their
reviewed packaging and integration. Go dependency updates use verified module checksums. Python
updates use exact checksum-pinned upstream source releases, preserving Fedora's native-library and
system-certificate policies. Pillow's package tests must succeed; the original spec's ignored pytest
failures are made fatal. The required newer pytest source is a verified build-only input included in the
source RPM; it is not installed in the OS.

The `.omnilaunch.1` release suffix identifies the Go maintenance rebuilds. Python upstream-version
updates use release `0.fc44.omnilaunch.1`, so an official Fedora release of the same version can replace
them normally. Continue maintaining the upstream overrides until Fedora provides packages at least as
new as those reviewed versions and they pass the same scan. Review each new source pin and dependency
override; preparation rejects unexpected specification, source or vendor changes. Retain the patched
source RPMs, actual package test logs and dependency provenance with the corresponding release.
These modified binary RPMs are OmniLaunch builds; the original Fedora signature authenticates their
source package, not the rebuilt binaries. Build provenance records their digests, and the final tested
OS image is authenticated by the release signature. A different Fedora release or Go compiler branch
requires a new review of the source set, signing key, patches and build behavior.
Packages with empty upstream `%check` sections still require the final command and OS integration
checks; an empty section is not evidence of upstream test coverage. Remove targeted overrides only
after the replacement Fedora binaries pass the same complete vulnerability scan.

Module-level advisory matches need the corresponding package evidence. For each rebuilt Podman,
Buildah and Skopeo executable, the package build records its RPM and binary digests, Go build metadata
and complete imported package list. It reproduces that list from the prepared vendor tree using the
binary's compiler, target architecture, CGO setting and build tags, with network resolution disabled.
The build rejects imports of Docker daemon/plugin packages and the legacy distribution registry
client/proxy packages associated with the reviewed advisories. It also rejects the deprecated
`golang.org/x/crypto/openpgp` implementation. This evidence accompanies the original scanner reports;
it does not remove findings or create scanner exclusions. Any dependency change that introduces one
of those package trees requires a new security review and fix before the build can proceed.

The OpenPGP changes follow the maintained implementations adopted by
[containers/image](https://github.com/podman-container-tools/container-libs/commit/28e221c06d2812cab734c44b1adf675809c2a10f)
and [ocicrypt](https://github.com/containers/ocicrypt/commit/6a2a20bcf291d891da0e987e53d1ac7c133268a6).
The Go verification fallback now rejects legacy V3 signature packets, matching upstream behavior;
do not restore the unsafe parser to accept those signatures.

Cosign source, Go SDK and dependency inputs are independently pinned and checked. The image's
`/usr/share/omnilaunch-os/cosign-security-rebuild.json` and `go-security-rebuilds.json` record the
installed rebuilds; the latter retains its original filename and covers both Go and Python packages.
The final OCI conversion compares the full active filesystem and image configuration
against its input, while retaining an empty `/sysroot`. It follows
[Chunkah's supported bootc conversion](https://github.com/coreos/chunkah#compatibility-with-bootable-bootc-images).
Container-runtime SELinux labels are regenerated from the image policy by bootc, as described in
[bootc's image requirements](https://bootc.dev/bootc/bootc-compatible-images.7.html#selinux).

Repository rules should require passing tests, image validation and human review before merge. These are
administrative settings, not properties a source patch can enforce. Review changes to `trust.json`, the
installer precheck, update verification and promotion conditions especially carefully.

Release signing and NVIDIA module signing serve different purposes: Sigstore authenticates the release
pipeline; MOK enrollment supplies the kernel with a trusted NVIDIA module-signing certificate. Keep private keys out of git,
ISO artifacts, issue reports and shell logs. OS rollback does not reverse application data migrations;
back up important workloads before upgrading.

## Performance evidence

Use `tools/benchmark-launch.py` as described in [performance.md](performance.md). Compare the same
terminating workload with explicit argument arrays and record first-call/warmed samples and environment.
Startup overhead is distinct from sustained graphics, CPU translation or game FPS. Do not generalize a
trivial native command's result into a claim that arbitrary applications run at native speed.

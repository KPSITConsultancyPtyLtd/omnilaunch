# Production acceptance and release policy

This guide defines the release evidence for OmniLaunch OS. A passing unit test suite is not hardware
certification, and a booted live desktop does not prove every third-party application works.

## Automated gates

| Gate | Evidence and scope |
|---|---|
| Cross-platform tests | Python regressions on Linux, macOS and Windows; package installation and CLI smoke tests |
| Runtime security | Checksums, HTTPS redirects, archive path/link/device/size limits, content approvals, atomic state, environment and shortcut boundaries |
| Image validation | Required packages, kernel/module consistency, release verification helpers and launcher behavior |
| Compatibility | Real Linux and Windows commands, installer/shortcut scenarios, Android APK routing and first-use readiness |
| Vulnerabilities | Fedora vendor security-advisory gate plus CycloneDX/Trivy reports; fixable high/critical findings in supported components fail the build |
| Live ISO boot | Actual ISO through UEFI on each architecture; active display manager, OmniLaunch and SELinux enforcing |
| Authenticity | Exact GitHub workflow identity/issuer, immutable platform digest and production annotation after both architectures pass |
| Promotion | Both images from one revision/run, anonymous registry access, and protection against a stale build replacing newer main |

Pull requests run image, compatibility, security and live-boot checks with publication disabled. Their
live images deliberately refuse installation. Main-branch jobs also sign candidates, check release
installer configuration, sign ISO checksums and promote verified images. Logs, SBOMs, security reports and
boot diagnostics are Actions artifacts. A cancelled, failed, skipped or expired run is not a passed gate.

Installation and update verification fail closed on an invalid identity, annotation, digest, platform,
network response or verifier execution. Failed candidates may exist in the registry, but candidate
signatures do not authorize installed updates.

Trivy does not support Fedora RPM vulnerability detection. The separate DNF security-advisory check
covers available vendor fixes; it is not a claim that every installed component is free of vulnerabilities.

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
- Essential applications are the first-start default. Full/none are explicit choices. Concurrent installers
  serialize, failed downloads retry, and removed applications are not silently reinstalled.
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

Repository rules should require passing tests, image validation and human review before merge. These are
administrative settings, not properties a source patch can enforce. Review changes to `trust.json`, the
installer precheck, update verification and promotion conditions especially carefully.

Release signing and NVIDIA module signing serve different purposes: Sigstore authenticates the release
pipeline; MOK enrollment controls whether firmware trusts the NVIDIA module. Keep private keys out of git,
ISO artifacts, issue reports and shell logs. OS rollback does not reverse application data migrations;
back up important workloads before upgrading.

## Performance evidence

Use `tools/benchmark-launch.py` as described in [performance.md](performance.md). Compare the same
terminating workload with explicit argument arrays and record first-call/warmed samples and environment.
Startup overhead is distinct from sustained graphics, CPU translation or game FPS. Do not generalize a
trivial native command's result into a claim that arbitrary applications run at native speed.

# Performance measurement and hardware acceptance

OmniLaunch's launcher, compatibility runtimes, and graphics drivers contribute different kinds of overhead. Measure each against the same workload and record the environment. A successful launcher microbenchmark does not establish Windows game performance, Android responsiveness, GPU acceleration, or universal application compatibility.

## Reproducible launcher benchmark

`tools/benchmark-launch.py` runs a direct baseline and the same workload through OmniLaunch. Commands are explicit JSON argument arrays; the harness does not invoke a shell. Use programs you trust and workloads that terminate with a meaningful exit code. Keep input data, output settings, runtime version, working directory, power profile, and background workload identical.

From the repository root on Linux:

```bash
python3 tools/benchmark-launch.py \
  --baseline '["/usr/bin/true"]' \
  --launcher '["python3","-m","omnilaunch","run","--runner","native","/usr/bin/true"]' \
  --warmups 3 --rounds 20 --timeout 30 \
  --output /tmp/omnilaunch-launch-benchmark.json
```

For isolated launcher state, set `OMNILAUNCH_HOME` to a new temporary directory before running the command. The harness inherits the environment without dumping it into the report. A fresh directory also includes first-use setup in the first measured launch; distinguish that from steady-state work.

The JSON report contains:

- Both exact argument arrays and the operating system, CPU architecture, Python version, and working directory.
- The first measured baseline and launcher call, before warmups. These are **first calls**, not claims of a cold operating system, empty disk cache, or cold hardware.
- Each measured duration, the median, nearest-rank p95, minimum, and maximum after warmup.
- Paired launcher-minus-baseline differences and the percentage difference between the two medians. Order alternates each round to reduce a consistent ordering bias.

Timing starts before process creation and stops after successful exit; stdout and stderr are captured. It therefore includes Python startup and the workload's total running time. Very short baselines such as `true` make percentage differences large even when the absolute difference is small. Compare milliseconds as well as percentages. For tighter estimates, increase rounds, repeat the entire experiment, and report variability. Do not derive game FPS or a broad “near-native performance” claim from this test.

Nonzero exits, missing executables, and timeouts fail the benchmark; a failed command is never included as a successful sample. On POSIX systems a timeout terminates the launched process group. On Windows it terminates the immediate process, so use self-contained workloads that do not leave background helpers. The harness does not test window readiness: an application that exits after spawning a background process needs its own readiness or job-completion measurement.

For Wine or Proton, use the same installed runtime and prefix for both sides of the comparison, and run a deterministic workload such as compression plus byte-for-byte extraction verification. For a container or VM, distinguish runtime startup from an already-running guest. Record whether caches and guests were reused. Compare application output, not only the exit code.

## Hardware acceptance evidence

Run these checks on the exact image digest intended for release. Retain logs and measurements with the digest, source commit, firmware version, CPU/GPU models, memory, display mode, kernel, runtime versions, and the commands or app settings used. A release record should label every case **passed**, **failed**, or **not run**; missing evidence is not a pass.

| Area | Procedure | Required evidence |
| --- | --- | --- |
| Installation and boot | Boot the ISO through UEFI; install to a test disk; reboot from the installed disk; verify the installed image digest matches the tested candidate. Repeat on each supported architecture. | ISO checksum and signature-verification result, firmware settings, installer log, `bootc status --json`, boot journal. |
| Secure Boot | Boot with Secure Boot enabled. For the NVIDIA build, enroll the shipped module certificate and reboot. Separately test an unenrolled certificate so fallback behavior is observed. | `mokutil --sb-state`, certificate fingerprint and `mokutil --test-key` result, driver/module details, kernel journal, successful desktop session. |
| GPU selection | Test supported NVIDIA, a legacy NVIDIA GPU, integrated Intel/AMD, and a mixed-GPU system where available. Check that the intended driver binds and renders. An unsigned or unenrolled NVIDIA module must not require disabling Secure Boot merely to reach the desktop. | `lspci -nnk`, `journalctl -b -u omnilaunch-os-graphics.service`, graphics renderer information from `glxinfo -B` or `vulkaninfo --summary`, observed display output. |
| Suspend/resume | With and without an external monitor, suspend and resume repeatedly; repeat during a representative graphics workload. Test sound, network recovery, display hotplug, and preserved application state. | Kernel/system journals before and after each cycle, cycle count, device models, observed faults, workload completion after resume. |
| Native applications | Open and complete a representative browser, office, media, and file-operation workload. Test first launch and subsequent launches. | App/version/input data, output verification, launch latency distribution, CPU and memory measurements. |
| Windows applications | Test an installer, desktop application, file-association action, and a supported game on each advertised architecture. Compare the same Wine/Proton workload directly and through OmniLaunch. | Runtime/prefix configuration, installation and execution logs, verified outputs, launch latency, game frame-time capture where relevant. |
| Android | Initialize on demand, launch an APK, reboot, and launch again. Test permission denial and unavailable-network recovery. | Waydroid configuration and logs, package/version, startup times, confirmation that an unused Android container stays off at boot. |
| Gaming and graphics overhead | Compare equivalent settings, resolution, driver, runtime, and scene; collect frame times across multiple runs. Report median and tail latency with the test method. | Raw frame-time data, settings, hardware temperatures/power profile, repeated-run summary, rendering correctness. |
| First-run apps | Test `essential`, `full`, and `none`; disconnect networking mid-install and resume; remove an installed app and restart setup. | Profile, service logs, status/ledger, installed-app list, proof that user removals remain removed and incomplete work retries. |
| Updates and recovery | Stage a signed update, reboot, verify the new digest, then exercise rollback. Run the automatic updater after rollback and confirm it remains paused; explicitly resume with `omnilaunch-os update`. Try an unsigned or incorrectly signed candidate in a disposable test environment. | Verification result, pre/post image digests and deployment records, update/rollback and pause/resume logs, proof that rejected images are not staged and do not clear the recovery hold. |

Choose acceptance thresholds before testing. For example, a project may set a maximum acceptable launcher latency and a maximum repeated-run frame-time regression for specific supported applications. Such thresholds are product decisions and must be attached to measured workloads and hardware; this repository does not infer them from a single machine's results.

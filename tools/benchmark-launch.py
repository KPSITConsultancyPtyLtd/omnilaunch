#!/usr/bin/env python3
"""Compare trusted, terminating workloads as argv arrays; never invoke a command shell."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import platform
import signal
import statistics
import subprocess
import sys
import tempfile
import threading
import time


class MeasurementError(RuntimeError):
    pass


def argv_array(value):
    try:
        command = json.loads(value)
    except json.JSONDecodeError as error:
        raise argparse.ArgumentTypeError(f"expected a JSON array of arguments: {error.msg}") from error
    if (not isinstance(command, list) or not command or not isinstance(command[0], str)
            or not command[0] or any(not isinstance(arg, str) or "\0" in arg for arg in command)):
        raise argparse.ArgumentTypeError("command must be a nonempty JSON array of strings without NUL bytes")
    return command


def positive_float(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def measure(command, timeout):
    # Files keep a noisy test program from consuming unbounded memory. Only failure diagnostics are read.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as error:
        started = time.perf_counter_ns()
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=error,
                                       shell=False, start_new_session=(os.name == "posix"))
        except OSError as failure:
            raise MeasurementError(f"cannot execute {command[0]!r}: {failure}") from failure
        timed_out = threading.Event()

        def expire():
            if process.poll() is None:
                timed_out.set()
                try:
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass

        # wait(timeout=...) uses a polling sleep loop on POSIX, which distorts short measurements.
        # A watchdog lets wait() block until actual process exit instead.
        watchdog = threading.Timer(timeout, expire)
        watchdog.daemon = True
        watchdog.start()
        try:
            code = process.wait()
            elapsed_ms = (time.perf_counter_ns() - started) / 1_000_000
        except BaseException:
            expire()
            process.wait()
            raise
        finally:
            watchdog.cancel()
            watchdog.join()
        if timed_out.is_set():
            raise MeasurementError(f"command exceeded {timeout:g}s: {command!r}")
        if code != 0:
            error.seek(0, os.SEEK_END)
            error.seek(max(0, error.tell() - 4096))
            detail = error.read().decode("utf-8", "replace").strip()
            raise MeasurementError(f"command returned {code}: {command!r}" + (f"\n{detail}" if detail else ""))
        return elapsed_ms


def summary(samples):
    ordered = sorted(samples)
    return {
        "median_ms": statistics.median(ordered),
        "p95_ms": ordered[math.ceil(.95 * len(ordered)) - 1],
        "minimum_ms": ordered[0],
        "maximum_ms": ordered[-1],
        "samples_ms": samples,
    }


def benchmark(baseline, launcher, rounds, warmups, timeout):
    commands = {"baseline": baseline, "launcher": launcher}
    first = {name: measure(command, timeout) for name, command in commands.items()}
    for _ in range(warmups):
        for command in commands.values():
            measure(command, timeout)
    samples = {name: [] for name in commands}
    for index in range(rounds):
        # Alternate ordering to reduce a consistent first/second measurement bias.
        order = ("baseline", "launcher") if index % 2 == 0 else ("launcher", "baseline")
        for name in order:
            samples[name].append(measure(commands[name], timeout))
    baseline_stats, launcher_stats = (summary(samples[name]) for name in commands)
    differences = [launch - direct for direct, launch in zip(samples["baseline"], samples["launcher"])]
    return {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "environment": {
            "system": platform.system(), "release": platform.release(), "machine": platform.machine(),
            "python": platform.python_version(), "python_executable": sys.executable,
            "working_directory": os.getcwd(), "omnilaunch_home_overridden": "OMNILAUNCH_HOME" in os.environ,
        },
        "commands": commands,
        "settings": {"rounds": rounds, "warmups": warmups, "timeout_seconds": timeout,
                     "clock": "perf_counter_ns", "percentile_method": "nearest_rank",
                     "measurement": "process start through successful exit; captured output"},
        "first_call_ms": first,
        "baseline": baseline_stats,
        "launcher": launcher_stats,
        "overhead": {
            "paired_difference": summary(differences),
            "median_difference_ms": launcher_stats["median_ms"] - baseline_stats["median_ms"],
            "median_ratio_percent": (launcher_stats["median_ms"] / baseline_stats["median_ms"] - 1) * 100,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''Example, from the repository root on Linux:
  python3 tools/benchmark-launch.py \\
    --baseline '["/usr/bin/true"]' \\
    --launcher '["python3","-m","omnilaunch","run","--runner","native","/usr/bin/true"]'

Use trusted programs that terminate, and give both commands the same workload.
First-call measurements do not flush caches or prove cold-boot performance.
This measures end-to-end command latency; it does not measure GPU/FPS performance.''')
    parser.add_argument("--baseline", type=argv_array, required=True, help="direct workload argv as a JSON array")
    parser.add_argument("--launcher", type=argv_array, required=True, help="same workload through OmniLaunch, as a JSON array")
    parser.add_argument("--rounds", type=int, default=20, help="measured pairs, after warmup (default: 20)")
    parser.add_argument("--warmups", type=int, default=3, help="warmup pairs (default: 3)")
    parser.add_argument("--timeout", type=positive_float, default=30.0, help="seconds allowed per command (default: 30)")
    parser.add_argument("--output", type=Path, help="write JSON to this file instead of standard output")
    args = parser.parse_args(argv)
    if args.rounds < 1 or args.warmups < 0:
        parser.error("rounds must be at least 1 and warmups must be nonnegative")
    try:
        result = benchmark(args.baseline, args.launcher, args.rounds, args.warmups, args.timeout)
        rendered = json.dumps(result, indent=2, allow_nan=False) + "\n"
        if args.output:
            args.output.write_text(rendered, encoding="utf-8")
        else:
            sys.stdout.write(rendered)
    except (MeasurementError, OSError) as error:
        print(f"Benchmark failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

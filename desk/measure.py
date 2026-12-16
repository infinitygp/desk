"""Watch the host around one command. No reservation, guest activity or retry."""

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import libvirt

from . import calm, runs, virt
from .config import URI, DeskError

INTERVAL = 0.5


@dataclass(frozen=True)
class Reading:
    busy: int
    total: int
    own: float
    domain_id: int | None
    pressure: float
    others: list[str]


def read(run: runs.Run | None) -> Reading:
    domains = {d.name(): d for d in virt.conn().listAllDomains(libvirt.VIR_CONNECT_LIST_DOMAINS_ACTIVE)}
    domain_id = None
    own = 0.0
    if run:
        dom = domains.pop(run.domain, None)
        if dom is None or run.match_domain(dom) is None or dom.ID() < 0:
            raise DeskError(f"measurement run {run.id} is not active (check desk ls)")
        domain_id = dom.ID()
        own = calm.cpu_seconds(dom)
    # guest and guest_nice are already included in user and nice.
    with Path("/proc/stat").open() as f:
        fields = f.readline().split()
    ticks = list(map(int, fields[1:9]))
    if len(ticks) != 8 or fields[0] != "cpu" or min(ticks) < 0:
        raise DeskError("invalid CPU counters in /proc/stat")
    total = sum(ticks)
    try:
        pressure = runs.memory_pressure()
    except (OSError, KeyError, ValueError) as e:
        raise DeskError(f"cannot read memory pressure from /proc/pressure/memory: {e}") from e
    return Reading(total - ticks[3] - ticks[4], total, own, domain_id, pressure, sorted(domains))


def check_counters(before: Reading, after: Reading) -> None:
    if before.domain_id != after.domain_id or after.own < before.own:
        raise DeskError("measurement VM restarted or its CPU counter went backwards")
    if after.total < before.total or after.busy < before.busy:
        raise DeskError("host CPU counter went backwards; check /proc/stat")


def sample(before: Reading, after: Reading, cpu: float, memory: float) -> dict:
    check_counters(before, after)
    total = after.total - before.total
    busy = after.busy - before.busy
    # libvirt and /proc are read in succession, with tick granularity.
    own = round((after.own - before.own) * os.sysconf("SC_CLK_TCK"), 6)
    if total == 0 or own > busy + 2:
        raise DeskError("inconsistent host and VM CPU counters; check /proc/stat and libvirt")
    external = 100 * max(0.0, busy - own) / total
    reasons = []
    if external > cpu:
        reasons.append("cpu")
    if after.pressure > memory or after.pressure >= runs.THRASH_PERCENT:
        reasons.append("memory")
    if after.others:
        reasons.append("other_vms")
    return dict(
        cpu_percent=external,
        memory_full_avg60=after.pressure,
        other_vms=after.others,
        reasons=reasons,
    )


def watch(
    run_id: str | None,
    cpu: float,
    memory: float,
    ready: threading.Event,
    stop: threading.Event,
    report: dict,
    start: float,
) -> None:
    try:
        if urlsplit(URI).netloc or "+" in urlsplit(URI).scheme:
            raise DeskError("measure needs local libvirt on the host of /proc/stat")
        run = runs.resolve(run_id, activity=False) if run_id else None
        if run:
            report["created"] = run.created
        previous = read(run)
        origin = start
        penultimate = previous
        previous_time = start
        while True:
            last = stop.wait(INTERVAL)
            if last and "started" not in report:
                return
            current = read(run)
            now = time.monotonic()
            # A command can finish just after a tick. Use the preceding interval too
            # rather than turn a few milliseconds of rounding into a CPU spike.
            if last and report["during"] and now - previous_time < 0.1:
                check_counters(previous, current)
                point = sample(penultimate, current, cpu, memory)
            else:
                point = sample(previous, current, cpu, memory)
            point["seconds"] = now - origin
            if ready.is_set():
                report["during"].append(point)
            else:
                report["before"].append(point)
                if not point["reasons"]:
                    origin = now
                    ready.set()
            if last:
                return
            penultimate, previous = previous, current
            previous_time = now
    except Exception as e:  # noqa: BLE001 - a sampler failure must reach the caller, never signal success
        report["error"] = f"cannot establish host conditions: {e}"
    finally:
        ready.set()
        virt.close()


def execute(command: list[str], run_id: str | None, timeout: int, report: dict) -> None:
    env = dict(os.environ, DESK_RUN=run_id) if run_id else None
    start = time.monotonic()
    report["started"] = time.time()
    proc = subprocess.Popen(command, env=env, start_new_session=True)
    try:
        code = proc.wait(timeout=timeout)
        report["exit_code"] = code
        if code < 0:
            report["error"] = f"measurement command killed by signal {-code}"
    except subprocess.TimeoutExpired:
        report["error"] = f"measurement command exceeded {timeout}s"
    finally:
        report["duration_seconds"] = time.monotonic() - start
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=5)


def validate(cpu: float, memory: float, wait: int, timeout: int) -> None:
    if not (0 <= cpu <= 100 and 0 <= memory <= runs.THRASH_PERCENT):
        raise DeskError(f"--max-cpu must be 0..100 and --max-memory-psi 0..{runs.THRASH_PERCENT:g}")
    if not (1 <= wait <= threading.TIMEOUT_MAX and 1 <= timeout <= threading.TIMEOUT_MAX):
        raise DeskError("--wait and --timeout must be positive seconds within the host's timer range")


def measure(
    run_id: str | None,
    command: list[str],
    cpu: float,
    memory: float,
    wait: int,
    timeout: int,
) -> dict:
    report: dict = dict(
        run=run_id,
        before=[],
        during=[],
        status="unavailable",
        limits=dict(
            max_cpu_percent=cpu,
            max_memory_full_avg60=memory,
            memory_cutoff=runs.THRASH_PERCENT,
            other_vms=0,
            wait_seconds=wait,
            timeout_seconds=timeout,
        ),
    )
    # A libvirt call can itself stall. Neither the start deadline nor waiting for the
    # command to exit may depend on the sampler coming back.
    ready, stop = threading.Event(), threading.Event()
    start = time.monotonic()
    watcher = threading.Thread(
        target=watch,
        daemon=True,
        args=(run_id, cpu, memory, ready, stop, report, start),
    )
    watcher.start()
    try:
        signalled = ready.wait(wait - (time.monotonic() - start))
        report["wait_seconds"] = time.monotonic() - start
        if not signalled or report["wait_seconds"] > wait:
            reasons = report["before"][-1]["reasons"] if report["before"] else []
            report["error"] = f"host not ready within {wait}s: {', '.join(reasons) or 'no timely reading'}"
        elif "error" not in report and command:
            execute(command, run_id, timeout, report)
    except OSError as e:
        report["error"] = f"cannot run measurement command: {e}"
    finally:
        stop.set()
        watcher.join(timeout=2 if "started" in report else 0.1)
    if watcher.is_alive():
        return {**report, "error": "host sampler did not finish; check libvirt"}
    if "error" not in report:
        disturbed = any(p["reasons"] for p in report["during"])
        report["status"] = "disturbed" if disturbed else "measured" if command else "ready"
    return report

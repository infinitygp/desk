"""What a run left behind: guest problems since it started, file changes, a timeline report."""

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, tzinfo
from pathlib import Path

from . import browser, guest, summary
from .config import HOME, DeskError, load_image

REPORTS = HOME / "reports"
REPORT_RETENTION_DAYS = 14
# virt-diff starts a libguestfs appliance and reads both disks: ~30 s, minutes for a large run.
DIFF_TIMEOUT = 600

# Paths every desktop session touches; hidden from `desk diff` unless --all.
NOISE = (
    "/var/log/", "/var/cache/", "/var/tmp/", "/tmp/", "/run/", "/var/lib/systemd/",
    "/var/lib/dnf/", "/var/lib/rpm/", "/usr/lib/sysimage/rpm/", "/var/lib/PackageKit/",
    "/var/lib/NetworkManager/", "/var/lib/sss/", "/var/lib/gdm/", "/var/lib/chrony/",
    "/var/lib/upower/", "/var/lib/fwupd/", "/var/lib/AccountsService/", "/var/lib/pacman/",
    "/var/lib/flatpak/repo/", "/var/spool/",
    "/root/.cache/", "/etc/.updated", "/var/.updated", "/etc/adjtime", "/etc/ld.so.cache",
    "/var/lib/flatpak/", "/var/lib/colord/", "/var/lib/lastlog/", "/var/lib/plymouth/", "/var/lib/abrt/",
    "/var/lib/rasdaemon/", "/var/lib/sddm/", "/usr/lib/sysimage/libdnf5/", "/boot/grub2/grubenv",
    "/boot/grub/grubenv", "/etc/cups/subscriptions.conf", "/etc/systemd/system.control/",
    # OpenWrt: desk's own log and package list (images/distros/openwrt-*), apk's database
    "/desk/", "/lib/apk/db/",
    # Windows
    "/Windows/Prefetch/", "/Windows/System32/winevt/Logs/", "/Windows/Logs/", "/Windows/SoftwareDistribution/",
    "/Windows/ServiceProfiles/", "/Windows/System32/sru/", "/Windows/System32/Tasks/Microsoft/Windows/",
    "/ProgramData/Microsoft/Windows Defender/", "/ProgramData/Microsoft/EdgeUpdate/", "/ProgramData/USOPrivate/",
    "/ProgramData/USOShared/", "/ProgramData/Microsoft/Windows/WER/", "/$Extend/",
)
# Registry hive transaction logs change constantly; the hives themselves stay listed.
NOISE_RE = re.compile(r"^/Windows/System32/config/.*\.LOG\d*$|^/Users/[^/]+/(NTUSER\.DAT\.LOG\d*|ntuser\.dat\.LOG\d*)$|"
                      r"^/Users/[^/]+/AppData/Local/(Microsoft/(OneDrive|Windows/PowerShell|Windows/WebCache|Edge)|"
                      r"Packages/[^/]+/(AC|LocalCache|TempState))/")
NOISE_HOME = re.compile(r"^/home/[^/]+/\.(cache|local/state|local/share/(gnome-shell|recently-used\.xbel|tracker3|"
                        r"gvfs-metadata|keyrings|evolution|ibus-typing-booster)|mozilla|"
                        r"config/(pulse|dconf|ibus|evolution|user-dirs\.[a-z]+))(/|$)")
ENTRY = re.compile(r"^([+=-]) (\S) (\d{4})\s+(\d+) (/.*)$")

# Fed to `bash -s`, so every command gets </dev/null: tools that read a piped stdin
# (ausearch does) would otherwise swallow the rest of the script.
GUEST_SCRIPT = r"""
S="$1"
section() { echo "=== $1"; }
section failed;    systemctl --failed --no-legend --plain </dev/null 2>&1
# Units that failed at any time since the start, also before a reboot (the journal is persistent),
# system and user units alike: systemd's "unit failed" message.
section unitfailures
journalctl --since "@$S" --no-pager -o short-iso MESSAGE_ID=d9b373ed55a64feb8242e02dbe79a49c </dev/null 2>/dev/null \
    | grep -v '^-- ' | tail -n 200
# chronyd complains about the clock jump `desk up` makes when it restores a saved state.
section journal;   journalctl --since "@$S" -p warning --no-pager -o short-iso </dev/null 2>&1 \
    | grep -v -E 'chronyd\[[0-9]+\]: (Forward time jump|Backward time jump|Can.t synchronise)' | tail -n 400
section avc
if command -v ausearch >/dev/null; then
    ausearch --input-logs -m AVC,USER_AVC,SELINUX_ERR -ts $(date -d "@$S" '+%x %T') </dev/null 2>/dev/null \
        | grep -v '^<no matches>' | tail -n 300
fi
section coredumps; coredumpctl list --since "@$S" --no-pager --no-legend </dev/null 2>/dev/null
section packages
if command -v rpm >/dev/null; then
    rpm -qa --qf '%{INSTALLTIME} %{NAME}-%{VERSION}-%{RELEASE}.%{ARCH}\n' </dev/null \
        | awk -v s="$S" '$1 >= s {print "installed " $2}' | sort
elif [ -f /var/log/pacman.log ]; then
    # [2026-10-05T03:12:44+0200] [ALPM] installed foo (1.0-1), in local time like this date.
    since=$(date -d "@$S" '+%FT%T')
    awk -v s="$since" '$2 == "[ALPM]" && substr($1, 2, 19) >= s && $3 ~ /^(installed|removed|upgraded|downgraded|reinstalled)$/ {
        $1 = $2 = ""; print substr($0, 3) }' /var/log/pacman.log </dev/null
fi
if command -v dnf >/dev/null; then
    # Removals leave no trace in rpm -qa; the transaction history has them.
    # dnf5 prints transaction times in UTC.
    dnf history list </dev/null 2>/dev/null | awk -v s="$(date -u -d "@$S" '+%F %T')" \
        'NR > 1 && match($0, /[0-9-]{10} [0-9:]{8}/) && substr($0, RSTART, RLENGTH) >= s'
fi
""" + "section browser\n" + browser.JOURNAL


# OpenWrt (BusyBox ash): procd's services, the system log (kept in a file across reboots by the
# image, else logd's buffer since the boot) and the packages compared with the list provisioning
# saved; turned into the Linux sections by openwrt_sections().
OPENWRT_LOG = "/desk/syslog"
OPENWRT_PACKAGES = "/desk/packages"
OPENWRT_SCRIPT = rf"""
section() {{ echo "=== $1"; }}
section services; ubus call service list </dev/null 2>/dev/null
section log
if [ -s {OPENWRT_LOG} ]; then cat {OPENWRT_LOG}; else logread </dev/null; fi
section packages
if [ -s {OPENWRT_PACKAGES} ]; then
    apk list -I </dev/null 2>/dev/null | cut -d' ' -f1 | sort > /tmp/desk-packages
    grep -vxF -f {OPENWRT_PACKAGES} /tmp/desk-packages | sed 's/^/installed /'
    grep -vxF -f /tmp/desk-packages {OPENWRT_PACKAGES} | sed 's/^/removed /'
fi
"""


# Windows: the same sections from the event log. Passed as one PowerShell command line.
WINDOWS_SCRIPT = r"""
$S = [DateTimeOffset]::FromUnixTimeSeconds(@S@).LocalDateTime
# Up to now as well: the image's log holds entries from Windows Setup stamped hours ahead (the
# hardware clock read in Setup's default time zone), which would otherwise show in every report.
$E = Get-Date
function Ev($filter) { $filter.EndTime = $E; Get-WinEvent -FilterHashtable $filter -ErrorAction SilentlyContinue }
function Line($e) {
    '{0:s} {1} [{2}] {3}' -f $e.TimeCreated, $e.ProviderName, $e.Id, (($e.Message -split "`n")[0]).Trim()
}
# A reboot kills sshd (shutdown /f) and the service manager then fails to restart it: noise when
# it happens in the last minute before a boot, a finding at any other time.
$boots = @(Ev @{LogName='System'; ProviderName='Microsoft-Windows-Kernel-General'; Id=12; StartTime=$S} |
           % { $_.TimeCreated })
function ShutdownNoise($e) {
    $e.ProviderName -eq 'Service Control Manager' -and $e.Id -in 7000, 7031, 7034 -and
    $e.Message -match 'OpenSSH SSH Server' -and
    @($boots | ? { $_ -gt $e.TimeCreated -and ($_ - $e.TimeCreated).TotalSeconds -lt 60 }).Count -gt 0
}
# DCOM 10016: Windows' own components asking each other without the permission, which Microsoft
# calls expected (Security Center's brokers after every restore); it was nearly every report's
# only warning, which taught readers to skip them.
function Noise($e) { ($e.ProviderName -eq 'Microsoft-Windows-DistributedCOM' -and $e.Id -eq 10016) -or (ShutdownNoise $e) }
'=== failed'
$scm = 7000, 7001, 7009, 7011, 7022, 7023, 7024, 7031, 7034
Ev @{LogName='System'; ProviderName='Service Control Manager'; Id=$scm; StartTime=$S} |
    ? { -not (ShutdownNoise $_) } | % { Line $_ }
# The in-session agent's ends (images/distros/windows/agent/agent-loop.ps1), in the guest's local time.
Get-Content C:\desk\agent.log -ErrorAction SilentlyContinue | ? { $_ -match '^(\S+) ' -and [datetime]$Matches[1] -ge $S }
'=== journal'
Ev @{LogName='System','Application'; Level=1,2,3; StartTime=$S} | ? { -not (Noise $_) } |
    Select-Object -First 400 | % { Line $_ }
'=== coredumps'
Ev @{LogName='Application'; Id=1000,1002; StartTime=$S} | % { Line $_ }
'=== packages'
Ev @{LogName='Application'; ProviderName='MsiInstaller'; Id=1033,1034,11707,11724; StartTime=$S} | % { Line $_ }
"""


@dataclass
class FileChanges:
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    hidden: int = 0


def _noise(path: str) -> bool:
    # Directories are listed without a trailing slash; match them against prefixes too.
    return (path.startswith(NOISE) or (path + "/").startswith(NOISE) or bool(NOISE_HOME.match(path))
            or bool(NOISE_RE.match(path)))


def parse_virt_diff(text: str, all_paths: bool = False) -> FileChanges:
    """virt-diff prints `-`/`+` entry pairs for changed metadata, `=` for changed content,
    and lone `+`/`-` for added/removed files, followed by optional diff hunks."""
    minus, plus, equal, kinds = set(), set(), set(), {}
    for line in text.splitlines():
        m = ENTRY.match(line)
        if not m:
            continue
        sign, kind, _mode, _size, path = m.groups()
        kinds[path] = kind
        {"-": minus, "+": plus, "=": equal}[sign].add(path)
    out = FileChanges()
    changed = (minus & plus) | equal
    for bucket, paths in (("added", plus - minus), ("removed", minus - plus), ("changed", changed)):
        for path in sorted(paths):
            # A directory whose only change is its listing says nothing beyond its entries.
            if bucket == "changed" and kinds.get(path) == "d":
                continue
            if not all_paths and _noise(path):
                out.hidden += 1
                continue
            getattr(out, bucket).append(path + ("/" if kinds.get(path) == "d" else ""))
    return out


def _backing_of(disk: Path) -> Path:
    r = subprocess.run(["qemu-img", "info", "-U", "--output=json", str(disk)], capture_output=True, check=True,
                       timeout=60)
    backing = json.loads(r.stdout).get("full-backing-filename")
    if not backing:
        raise DeskError(f"{disk} has no backing image to compare with")
    return Path(backing)


def file_changes(run, all_paths: bool = False, raw_out: Path | None = None) -> FileChanges:
    """Files the run changed compared with the image it started from (via virt-diff, ~30 s)."""
    disk = run.dir / "disk.qcow2"
    copy = run.dir / ".diff.qcow2"
    dom = run.live_domain()
    if dom is not None:
        # QEMU holds a write lock on the overlay. Flush the guest, pause it for the instant a
        # reflink copy takes, and compare the copy.
        spec = load_image(run.image)
        guest.ssh_run(run.ssh_port, spec.root_user, spec.cmd(spec.sync), capture=True, timeout=60)
        dom.suspend()
        try:
            subprocess.run(["cp", "--reflink=always", str(disk), str(copy)], check=True, timeout=120)
        finally:
            dom.resume()
        disk = copy
    try:
        r = subprocess.run(["virt-diff", "-a", str(_backing_of(disk)), "-A", str(disk)],
                           capture_output=True, text=True, timeout=DIFF_TIMEOUT)
    finally:
        copy.unlink(missing_ok=True)
    if r.returncode != 0:
        raise DeskError(f"virt-diff failed: {r.stderr.strip()[-400:]}")
    if raw_out is not None:
        raw_out.write_text(r.stdout)
    return parse_virt_diff(r.stdout, all_paths)


def format_changes(ch: FileChanges, limit: int = 200) -> str:
    lines = []
    for sign, label, paths in (("+", "added", ch.added), ("~", "changed", ch.changed), ("-", "removed", ch.removed)):
        lines.extend(f"{sign} {p}" for p in paths[:limit])
        if len(paths) > limit:
            lines.append(f"  ... {len(paths) - limit} more {label}")
    lines.append(f"{len(ch.added)} added, {len(ch.changed)} changed, {len(ch.removed)} removed"
                 + (f"; {ch.hidden} routine paths hidden (--all to show)" if ch.hidden else ""))
    return "\n".join(lines)


def guest_problems(run, out_dir: Path | None = None) -> dict[str, str]:
    from .clock import guest_since, zone

    spec = load_image(run.image)
    since = guest_since(run)
    if spec.family == "macos":
        from . import macos_logs

        return macos_logs.sections(run, spec, since, out_dir)
    if spec.family == "windows":
        r = guest.ssh_run(run.ssh_port, spec.root_user, spec.cmd(WINDOWS_SCRIPT.replace("@S@", str(int(since)))),
                          capture=True, timeout=180)
    elif spec.family == "openwrt":
        r = guest.ssh_run(run.ssh_port, spec.root_user, "sh -s", input=OPENWRT_SCRIPT.encode(), capture=True,
                          timeout=120)
    else:
        r = guest.ssh_run(run.ssh_port, spec.root_user, f"bash -s -- {int(since)}",
                          input=GUEST_SCRIPT.encode(), capture=True, timeout=120)
    guest.connected(r, "collecting the guest's logs")
    sections, current = {}, None
    for line in r.stdout.decode(errors="replace").splitlines():
        if line.startswith("=== "):
            current = line[4:].strip()
            sections[current] = []
        elif current:
            sections[current].append(line)
    if not sections:
        # The script prints a heading for every section, found something or not.
        raise DeskError(f"collecting the guest's logs gave nothing (exit {r.returncode}): "
                        + (r.stderr.decode(errors="replace").strip()[-300:] or "no output"))
    out = {k: "\n".join(v).strip() for k, v in sections.items()}
    expected = {"failed", "journal", "coredumps", "packages"}
    if spec.family == "openwrt":
        expected = {"services", "log", "packages"}
        out = openwrt_sections(out, since, zone(run))
    elif spec.family == "linux":
        expected.update(("unitfailures", "avc", "browser"))
    if out_dir and (missing := expected.difference(sections)):
        out["error"] = "missing guest log sections: " + ", ".join(sorted(missing))
    return out


# Sat Oct 10 00:54:12 2026 daemon.warn odhcpd[2081]: text (logd, in the guest's local time)
SYSLOG = re.compile(r"^\w{3} (\w{3}) +(\d+) (\d\d:\d\d:\d\d) (\d{4}) ([a-z0-9]+)\.([a-z]+) (.*)$")
SEVERE = {"emerg", "alert", "crit", "err", "warn"}
# What every boot of the image in this VM logs (CPU features QEMU does not offer, no Wi-Fi, the
# LAN as a DHCP client) and procd at every `reboot`; a reboot during the run would otherwise fill
# the report with it.
OPENWRT_NOISE = re.compile(
    r"kernel: \[ *[\d.]+\] (Speculative Return Stack Overflow|intel_powerclamp: CPU does not support MWAIT|"
    r"amd_pstate: |Please enable it if your BIOS has the CPPC option|button_hotplug: loading out-of-tree module|"
    r"urandom-seed: Seeding with)|dnsmasq\[\d+\]: no servers found in /tmp/resolv\.conf\.d/|"
    r"netifd: Wireless module not found|netifd: You have delegated IPv6-prefixes but haven't assigned them|"
    r"procd: Got unexpected signal 1$")


def openwrt_sections(raw: dict[str, str], since: float, tz: tzinfo) -> dict[str, str]:
    """OpenWrt's sections in the Linux ones' terms: services procd keeps that are not running
    (failed), crash loops (unitfailures, before reboots too), warnings and errors of the log
    since `since` (journal, ISO times; logd writes the guest's local time, `tz`), segfaults
    (coredumps) and package changes."""
    failed = []
    try:
        services = json.loads(raw.get("services") or "{}")
    except ValueError:
        services = {}
    for name, info in sorted(services.items()):
        for inst, state in sorted((info.get("instances") or {}).items()):
            # One-shot services (urandom_seed) end with 0.
            if not state.get("running") and state.get("exit_code", 1) != 0:
                failed.append(f"{name}/{inst}: not running" + (f" (exit {state['exit_code']})" if "exit_code" in state
                                                                 else ""))
    journal, loops, crashes = [], [], []
    for line in (raw.get("log") or "").splitlines():
        m = SYSLOG.match(line)
        if not m:
            continue
        month, day, clock, year, facility, level, text = m.groups()
        when = datetime.strptime(f"{year} {month} {day} {clock}", "%Y %b %d %H:%M:%S").replace(tzinfo=tz)
        if when.timestamp() < since:
            continue
        stamped = f"{when.isoformat()} {facility}.{level} {text}"
        if level in SEVERE and not OPENWRT_NOISE.search(text):
            journal.append(stamped)
        if "in a crash loop" in text:
            loops.append(stamped)
        if "segfault at" in text:
            crashes.append(stamped)
    return {"failed": "\n".join(failed), "unitfailures": "\n".join(loops), "journal": "\n".join(journal[-400:]),
            "coredumps": "\n".join(crashes), "packages": raw.get("packages", "")}


# 2026-10-08T21:30:00+02:00 desk-fedora systemd[1]: foo.service: Failed with result 'exit-code'.
UNIT_FAILED = re.compile(r"^(\S+) \S+ systemd\[(\d+)\]: (\S+): Failed with result '([^']*)'")


def unit_failures(text: str) -> list[str]:
    """`TIME UNIT (result)` for each time a unit failed, user units marked as such."""
    out = []
    for line in text.splitlines():
        m = UNIT_FAILED.match(line)
        if m:
            stamp, pid, unit, result = m.groups()
            out.append(f"{stamp[11:19]} {unit}{' (user)' if pid != '1' else ''}: {result}")
    return out


# dnf5 prints its transaction times in UTC; the report's times are the guest's local ones.
DNF_TIME = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?!\d)")


def local_dnf_times(text: str, tz: tzinfo) -> str:
    def local(m: re.Match) -> str:
        utc = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
        return utc.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S")

    return "\n".join(DNF_TIME.sub(local, line) if not line.startswith("installed ") else line
                     for line in text.splitlines())


def _count(text: str, pattern: str | None = None) -> int:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return len([ln for ln in lines if re.search(pattern, ln)]) if pattern else len(lines)


def one_line(text: str, limit: int = 120) -> str:
    """A command or step as the report lists it: a script of many lines keeps its first words."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _step_labels(guest_times: list[float], events: list[dict]) -> list[str]:
    """The scenario step that was running (or had last run) at each guest time. Step events carry
    host times; the guest's clock differs by the offsets desk clock set along the way."""
    offset, starts = 0.0, []
    for ev in events:
        if "offset" in ev:
            offset = ev["offset"]
        elif ev.get("clock") == "reset":
            offset = 0.0
        if "step" in ev and "ok" in ev:
            starts.append((ev["t"] - ev.get("seconds", 0) + offset, one_line(f"step {ev['step']}: {ev['action']}", 60)))
    labels = []
    for when in guest_times:
        # Step durations are logged to a tenth of a second.
        current = [label for start, label in starts if start <= when + 0.1]
        labels.append(current[-1] if current else "before the first step")
    return labels


def _log(directory: Path) -> list[dict]:
    f = directory / "log.jsonl"
    if not f.exists():
        return []
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()]


def startup(run) -> dict:
    """Keep the browser machine's start in the report that outlives both machines."""
    return summary.startup(run, _log(run.dir))


def _scenario_log(directory: Path) -> list[dict]:
    """Join browser starts to their attempts, never by position in the timeline."""
    events = _log(directory)
    links: dict[str | None, list[dict]] = {}
    for ev in events:
        if "browser_run" in ev or "browser_startup" in ev:
            links.setdefault(ev.get("attempt"), []).append(ev)
    for header in events:
        if "scenario" not in header:
            continue
        attempt = header.get("attempt")
        records = links.get(attempt, []) if attempt else []
        legacy = None in links and "browser_image" not in header
        if not records and not header.get("browser_image") and not legacy:
            header["browser_key"] = ()  # no second machine
            continue
        # A missing or ambiguous identity cannot carry a prefix, even to another such attempt.
        header["browser_key"] = None
        if len(records) != 1:
            continue
        link = records[0]
        start = link.get("browser_startup")
        if not isinstance(start, dict):
            continue
        bid, created, image = start.get("id"), start.get("created"), start.get("image")
        if (
            isinstance(bid, str)
            and bid
            and bid == link.get("browser_run")
            and type(created) in (float, int)
            and created > 0
            and isinstance(image, str)
            and image
            and image == header.get("browser_image", image)
        ):
            header["browser_key"] = (bid, created, image)
            header["browser_start"] = start
    return events


@contextmanager
def resume_browser(run, path: Path, image: str):
    """Keep the original browser from being taken down while the retry uses it."""
    from . import runs

    with ExitStack() as stack:
        try:
            events = _scenario_log(run.dir)
            latest = next((ev for ev in reversed(events) if "scenario" in ev), {})
            key = latest.get("browser_key")
            if not key or latest["scenario"] != str(path.resolve()):
                raise DeskError(
                    f"run {run.id} has no verified browser for this scenario"
                )
            bid, _, original = key
            if original != image:
                raise DeskError(f"browser image changed from {original} to {image}")

            def checked():
                candidate = runs.resolve(bid, activity=False)
                if (candidate.id, candidate.created, candidate.image) != key:
                    raise DeskError(f"browser run {bid} has been replaced")
                return candidate

            stack.enter_context(_teardown(checked()))
            # The name may have changed hands just before we took the lock.
            checked().dom()
            browser_run = runs.resolve(bid)
        except (DeskError, OSError, ValueError) as e:
            raise DeskError(
                f"--from: {e}; start a new pair with desk scenario run FILE --keep"
            ) from e
        yield browser_run, latest["browser_start"]


def _scenario_results(events: list[dict]) -> tuple[dict, dict[int, dict]]:
    """Replay starts in order. Even an interrupted retry replaces the entire requested tail."""
    current: dict = {}
    first = 1
    last: dict[int, dict] = {}
    for ev in events:
        if "scenario" in ev:
            first = ev.get("first", 1)
            # A prefix hash covers setup and every step through i. Old logs can show
            # their own steps, but cannot prove a match across two starts.
            if (
                first > 1
                and current.get("scenario") == ev["scenario"]
                and ev["browser_key"] is not None
                and current["browser_key"] == ev["browser_key"]
                and current.get("version")
                and ev.get("version")
            ):
                before, after = current.get("prefixes", []), ev.get("prefixes", [])
                last = {
                    i: step
                    for i, step in last.items()
                    if i < first
                    and i <= min(len(before), len(after))
                    and before[i - 1] == after[i - 1]
                }
            else:
                last = {}
            current = ev
        elif current and "step" in ev and ("ok" in ev or "skipped" in ev):
            i = ev["step"]
            if (
                ev.get("attempt") == current.get("attempt")
                and first <= i <= current["steps"]
            ):
                last[i] = ev
    return current, last


def _typing_summary(last: dict[int, dict]) -> list[str]:
    counts, indirect, pending = summary.typing(last)
    if not sum(counts.values()):
        return []
    read, unknown = counts["readback"], counts["unknown"]
    lines = [
        f"- passed type steps: {read} confirmed by field readback, {len(indirect)} indirectly confirmed, "
        f"{len(pending)} unconfirmed"
        + (f", {unknown} without verification data" if unknown else "")
    ]
    for source, check in indirect.items():
        lines.append(
            f"  - type step {source}: indirectly confirmed by expect step {check}"
        )
    if pending:
        lines.append(f"  - unconfirmed type steps: {_step_ranges(pending)}")
    return lines


def _step_ranges(numbers: list[int]) -> str:
    ranges: list[str] = []
    start = end = 0
    for i in numbers:
        if not ranges or i != end + 1:
            start = i
            ranges.append(str(i))
        else:
            ranges[-1] = f"{start}-{i}"
        end = i
    return ", ".join(ranges)


def _verdict(outcome: str | None) -> str:
    return {
        "passed": "passed",
        "not_checked": "NOT CHECKED",
        "failed": "FAILED",
        "incomplete": "INCOMPLETE",
        "interrupted": "INCOMPLETE",
    }.get(outcome, "FAILED (unclassified)")


def _setup_failure(ev: dict) -> str:
    stage = f" ({ev['setup_stage']})" if "setup_stage" in ev else ""
    return f"setup{stage} NOT CHECKED: {ev.get('detail') or 'no reason recorded'}"


def collect(run, diff: bool = False, *, deferred: summary.Report | None = None) -> Path:
    """Write REPORTS/<run>/report.md with the timeline, guest problems and optional file changes."""
    metrics = deferred or summary.Report()
    out = REPORTS / run.id
    try:
        out.mkdir(parents=True)
    except FileExistsError:
        out = REPORTS / f"{run.id}-{int(time.time())}"
        try:
            out.mkdir()
        except FileExistsError:
            out = REPORTS / f"{run.id}-{time.time_ns()}"
            out.mkdir()
    copy_errors: dict[Path, str] = {}
    for name in ("shots", "step-output"):
        if (run.dir / name).is_dir():
            try:
                shutil.copytree(run.dir / name, out / name)
            except shutil.Error as e:
                # copytree has tried the other files too. Do not link a partial copy.
                for _, dest, error in e.args[0]:
                    copy_errors[Path(dest)] = error
    for name in ("console.log", "log.jsonl"):
        if (run.dir / name).exists():
            shutil.copy(run.dir / name, out / name)

    problems: dict[str, str] = {}
    family = load_image(run.image).family
    live = run.live_domain() is not None
    if live:
        try:
            problems = guest_problems(run, out)
        except (DeskError, subprocess.TimeoutExpired) as e:
            problems = {"error": str(e)}
            print(f"[desk] warning: the report has no guest logs: {e}", file=sys.stderr)
        if family == "linux" and problems.get("packages"):
            from .clock import zone

            problems["packages"] = local_dnf_times(problems["packages"], zone(run))
        for key in ("journal", "avc", "packages"):
            if problems.get(key):
                (out / f"{key}.txt").write_text(problems[key] + "\n")
    changes = None
    if diff:
        try:
            changes = file_changes(run, raw_out=out / "virt-diff.txt")
            (out / "files.txt").write_text(format_changes(changes, limit=10**6) + "\n")
        except (DeskError, OSError, subprocess.SubprocessError) as e:
            # Without reflinks, virt-diff or in time: the rest of the report stands.
            problems["diff error"] = str(e)

    ended = time.time()
    md = [f"# desk report: run {run.id}", "",
          f"- image: `{run.image}`",
          f"- started: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(run.created))}, "
          f"reported: {time.strftime('%H:%M:%S', time.localtime(ended))} "
          f"({(ended - run.created) / 60:.0f} min)"]
    if run.ready:
        md.append(f"- booted cold: the image was provisioned in the run until "
                  f"{time.strftime('%H:%M:%S', time.localtime(run.ready))}; guest logs and package changes "
                  "count from then" + (", the list of changed files includes it" if changes is not None else ""))
    elif run.domain == f"desk-{run.id}":
        md.append("- booted cold; the start did not get as far as a guest that was ready")
    else:
        # The other way a run starts: the same scenario may behave differently after each.
        md.append("- restored from the image's warm state")
    md.append("")
    if copy_errors:
        md += ["Some evidence could not be copied ([copy errors](copy-errors.txt)).", ""]
    # Use the same cutoff as the saved log, even if the run went on during collection.
    events = _scenario_log(out)
    # Scenario steps; `desk clock --step` logged its step size as "step" before it had a name of its own.
    stepped = [ev for ev in events if "step" in ev and "ok" in ev]
    scenario, last = _scenario_results(events)
    metrics.snapshot(run, events, last)
    if scenario:
        total = scenario["steps"]
        missing = [i for i in range(1, total + 1) if i not in last]
        failed = [ev for ev in last.values() if ev.get("ok") is False]
        skipped = sum("skipped" in ev for ev in last.values())
        passed = sum(ev.get("ok") is True for ev in last.values())
        md += ["## Scenario", "", f"- file: `{scenario['scenario']}`"]
        if start := metrics.data["browser"]:
            md.append(
                f"- browser run: `{start['id']}` ({start['image']}, created {start['created']})"
            )
        if "version" in scenario:
            md.append(f"- version: `{scenario['version']}`")
        # The start that copied the artifacts; `--from N` goes on without a build of its own.
        built = next((ev["build"] for ev in events
                      if "build" in ev and ev.get("scenario") == scenario["scenario"]), None)
        if built:
            md.append(f"- build: {built}")
        result = _verdict(metrics.data["result"])
        md.append(
            f"- result: {result}, {passed} of {total} steps passed"
            + (f", {skipped} skipped on {run.image} (only)" if skipped else "")
        )
        latest = metrics.data["attempts"][-1]
        if latest["stop"] == "not_checked":
            setup = next(
                ev
                for ev in events
                if ev.get("attempt") == latest["id"]
                and ev.get("setup") == "not_checked"
            )
            md.append(f"- {_setup_failure(setup)}")
        elif latest["stop"] == "interrupted":
            md.append("- scenario interrupted")
        md.extend(_typing_summary(last))
        if missing:
            md.append(f"- steps not checked for this version: {_step_ranges(missing)}")
        for ev in failed:
            first, _, rest = ev["detail"].partition("\n")
            what = "not checked" if ev.get("outcome") == "not_checked" else "failed"
            md.append(f"- {what} at step {ev['step']} ({one_line(ev['action'])}): {first}"
                      + (f"\n\n```\n{rest}\n```\n" if rest else ""))
        md.append("")
    md.append("## Found automatically")
    md.append("")
    if run.usbvfiod:
        from . import usbvfiod

        md.append(usbvfiod.report(run, out))
    if not live:
        metrics.missing["guest_logs"] += 1
        md.append("- the VM was not running, so no guest logs were collected")
    elif "error" in problems:
        metrics.missing["guest_logs"] += 1
        # Not "0 failed units": nothing was looked at.
        md.append(f"- NOT CHECKED: the guest's logs could not be collected ({problems['error']})")
    elif family == "macos":
        from . import macos_logs

        if any(
            f"{key} error" in problems for key in ("journal", "packages", "coredumps")
        ):
            metrics.missing["guest_logs"] += 1
        md.extend(macos_logs.summary(problems))
    else:
        failed = problems.get("failed", "")
        openwrt = family == "openwrt"
        md.append(f"- {'services not running (procd)' if openwrt else 'failed units'}: {_count(failed)}"
                  + (f"\n\n```\n{failed}\n```\n" if failed else ""))
        history = (problems.get("unitfailures", "").splitlines() if openwrt
                   else unit_failures(problems.get("unitfailures", "")))
        if history:
            what = "service crash loops" if openwrt else "unit failures"
            md.append(f"- {what} during the run, before reboots too: {len(history)}\n\n```\n"
                      + "\n".join(history[-30:]) + "\n```\n")
        if family == "linux":
            denials = _count(problems.get("avc", ""), r"type=(AVC|USER_AVC|SELINUX_ERR)")
            md.append(f"- SELinux denials since start: {denials}" + (" (see avc.txt)" if problems.get("avc") else ""))
        cores = problems.get("coredumps", "")
        md.append(f"- crashes ({'segfaults in the log' if openwrt else 'coredumps'}): {_count(cores)}"
                  + (f"\n\n```\n{cores}\n```\n" if cores else ""))
        md.append(f"- warnings and errors in the system log: {_count(problems.get('journal', ''), r'^[0-9]{4}-')}"
                  + (" (see journal.txt)" if problems.get("journal") else ""))
        entries = browser.stamped(problems.get("browser", ""))
        if entries:
            web = [line for _, line in entries]
            errs = browser.errors(web)
            console = f"{len(errs)} errors, {len(web)} messages"
            unknown = browser.unlevelled(web)
            if unknown:
                console += f"; {browser.unlevelled_note(len(unknown))}"
            if stepped:
                # Which scenario step each message came in, so what setup (installing, logging in,
                # loading other pages) logged is told apart from what the steps under test did.
                labels = _step_labels([t for t, _ in entries], events)
                web = [f"{line[:8]} [{label}] {line[9:]}" for (_, line), label in zip(entries, labels)]
                errs = [w for w, (_, line) in zip(web, entries) if browser.ERROR.match(line[9:])]
                setup = sum(1 for e in errs if "[before the first step]" in e)
                if setup:
                    console += f"; {setup} of the errors before the first step"
            (out / "browser-console.txt").write_text("\n".join(web) + "\n")
            md.append(
                f"- browser console: {console} (see browser-console.txt)"
                + ("\n\n```\n" + "\n".join(errs[:20]) + "\n```\n" if errs else "")
            )
        pkgs = problems.get("packages", "")
        md.append("- package changes:" + (f"\n\n```\n{pkgs}\n```\n" if pkgs else " none"))
    if "diff error" in problems:
        metrics.missing["diff"] += 1
        md.append(f"- changed files not listed: {problems['diff error']}")
    if changes is not None:
        md += ["", "## Files changed since the image", "", "```", format_changes(changes, limit=100), "```",
               "", "Full list in files.txt, raw virt-diff output in virt-diff.txt."]

    from .observe import report as observed
    from .clock import zone

    try:
        tz = zone(run)
    except Exception:  # noqa: BLE001 - an image whose definition is gone still gets its report
        tz = None
    md += [""] + observed.section(
        run, out, events, tz, metrics=metrics, copy_errors=copy_errors
    )
    if copy_errors:
        metrics.missing["copy"] += len(copy_errors)
        errors = "\n".join(
            f"{p.relative_to(out)}: {why}" for p, why in copy_errors.items()
        )
        (out / "copy-errors.txt").write_text(errors + "\n")
    md += ["## Timeline", ""]
    if not events:
        md.append("(no desk commands were recorded)")
    for ev in events:
        offset = ev["t"] - run.created
        stamp = f"+{int(offset // 60):02d}:{int(offset % 60):02d}"
        if "argv" in ev:
            md.append(f"- {stamp} `{one_line('desk ' + ' '.join(ev['argv']))}`")
        elif "rc" in ev:
            if ev["rc"] != 0 and md and md[-1].startswith("- "):
                md[-1] += f" → exit {ev['rc']}"
        elif "scenario" in ev:
            version = ev.get("version", "unknown")[:12]
            md.append(
                f"- {stamp} scenario `{ev['scenario']}` (version {version}, "
                f"from step {ev.get('first', 1)} of {ev['steps']})"
            )
            if "build" in ev:
                md.append(f"  - build: {ev['build']}")
        elif ev.get("setup") == "not_checked":
            md.append(f"- {stamp} {_setup_failure(ev)}")
        elif "step" in ev and "ok" in ev:
            mark = "ok" if ev["ok"] else _verdict(ev.get("outcome"))
            if ev.get("kind") == "shot" and not ev["ok"]:
                # The diagnostic shot after a failure is a separate capture.
                metrics.missing["screenshot"] += 1
            detail = ev["detail"].split("\n", 1)[0]
            md.append(f"- {stamp} step {ev['step']} {mark}: {one_line(ev['action'])} ({ev['seconds']} s)"
                      + (f" → {detail}" if detail else ""))
            if "output_error" in ev:
                metrics.missing["output"] += 1
                md[-1] += f" — missing output: {ev['output_error']}"
            elif "output_file" in ev:
                path = ev["output_file"]
                if out / path not in copy_errors and (out / path).is_file():
                    md[-1] += f" [output]({path})"
                else:
                    metrics.missing["output"] += 1
                    why = copy_errors.get(out / path, "not found in the report")
                    md[-1] += f" — missing output: `{path}` {why}"
        elif "step" in ev and "skipped" in ev:
            md.append(f"- {stamp} step {ev['step']} skipped: {one_line(ev['action'])} → {ev['skipped']}")
        elif "clock" in ev:
            step = ev.get("clock_step") or (ev.get("step") if "ok" not in ev else None)
            md.append(f"- {stamp} clock {ev['clock']}" + (f" in steps of {step}" if step else ""))
        elif "snapshot" in ev:
            md.append(f"- {stamp} snapshot {ev['snapshot']}d: {ev['name']}")
        elif "gc" in ev:
            md.append(f"- {stamp} {ev['gc']}")
        elif "observe" in ev:
            md.append(f"- {stamp} {observed.timeline(ev)}")
        elif ev.get("record") == "start":
            metrics.pending["video"] = 1
            md.append(f"- {stamp} recording started ({ev.get('fps')} fps)")
        elif ev.get("record") == "stop":
            metrics.pending.pop("video", None)
            if ev.get("video"):
                metrics.videos.append(ev["video"])
                md.append(f"- {stamp} recording stopped: [{ev['video']}]({ev['video']}) ({ev['seconds']} s)")
            else:
                metrics.missing["video"] += 1
                md.append(f"- {stamp} missing recording: {ev.get('video_error', 'no video saved')}")
        elif "shot" in ev or "shot_error" in ev:
            name = Path(ev["shot"]).name if "shot" in ev else ""
            shot = out / "shots" / name
            if name and shot not in copy_errors and shot.is_file():
                md.append(f"\n  ![{name}](shots/{name})\n")
            else:
                metrics.missing["screenshot"] += 1
                where = f" for step {ev['shot_step']}" if "shot_step" in ev else ""
                why = ev.get("shot_error", f"`shots/{name}` " + copy_errors.get(shot, "not found in the report"))
                md.append(f"- {stamp} missing screenshot{where}: {why}")
    (out / "report.md").write_text("\n".join(md) + "\n")
    if deferred is None:
        metrics.write(out)
    return out


def reported(run) -> bool:
    """A report of this run exists and holds what it did: written after its last timeline entry
    (a run kept after its scenario's report went on), not of an earlier run of the same name, nor
    the directory of one that could not be written."""
    from . import observe

    out = REPORTS / run.id
    try:
        at = (out / "report.md").stat().st_mtime
    except OSError:
        return False
    if observe.needs_recovery(run):
        return False
    try:
        log = (Path(run.dir) / "log.jsonl").stat()
    except OSError:
        return at >= run.created
    # A command may have appended while the report was waiting for guest logs.
    try:
        copied = (REPORTS / run.id / "log.jsonl").stat().st_size
    except OSError:
        return False
    return copied == log.st_size and at >= max(run.created, log.st_mtime)


@contextmanager
def _teardown(run):
    """One command at a time takes a run down: a second `desk down` of it (the first one's caller
    gave up waiting for a video), or gc and its owner at once, would encode and report it twice."""
    try:
        fd = os.open(run.dir / ".teardown", os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        raise DeskError(f"run {run.id} is gone already") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    except BlockingIOError:
        raise DeskError(f"run {run.id} is being taken down by another desk command") from None
    finally:
        os.close(fd)


def recovery_hint(run, errors: list[str] | None = None) -> str:
    detail = f": {'; '.join(errors)}" if errors else ""
    return (
        f"run {run.id}: incomplete observation{detail}; recover files from {run.dir}/observe and disk.qcow2, "
        f"then delete the run with desk down {run.id} --recovered"
    )


def _mark_recovery(run) -> None:
    try:
        (run.dir / ".observation-recovery").touch(exist_ok=False)
    except FileExistsError:
        pass
    except OSError as e:
        print(
            f"[desk] warning: cannot mark run {run.id} for recovery: {e}",
            file=sys.stderr,
        )


def hold_damaged(run, errors: list[str]) -> None:
    """Keep a stopped run through repairs to its session files, until acknowledgement."""
    from . import runs

    print(f"[desk] warning: {recovery_hint(run, errors)}", file=sys.stderr)
    if (run.dir / ".observation-recovery").exists():
        return
    try:
        with _teardown(run):
            if runs.load(run.id).created != run.created:
                return
            _mark_recovery(run)
    except (DeskError, OSError, TypeError, ValueError):
        return  # gone, unreadable or another command is taking it down


def interrupted(run) -> None:
    """Ctrl-C during the copy in an explicit `observe stop`, outside finish()."""
    from . import runs

    with _teardown(run), runs.state_lock():
        _mark_recovery(run)
        runs.down(run, keep=True)
    print(f"[desk] {recovery_hint(run)}", file=sys.stderr)


def recovered(run) -> None:
    """Delete only the named, stopped run the caller has recovered."""
    from . import observe, runs

    with _teardown(run), run.exclusive() as free:
        if not free or runs.load(run.id).created != run.created:
            raise DeskError(f"run {run.id} changed or is in use; check desk ls")
        if not observe.needs_recovery(run):
            raise DeskError("--recovered requires a stopped run with an incomplete observation (desk ls)")
        with runs.state_lock():
            run.require_stopped()
            runs.down(run)
            if run.dir.exists():
                raise DeskError(f"could not remove {run.dir}; check its permissions")


def finish(run, keep: bool = False, diff: bool = False, report: bool = True,
           running: bool = False, stopped: bool = False, unless=None, gc: str = "") -> tuple[Path | None, list[Path]]:
    """Stop recording, write the report, keep the videos with it and destroy the run (unless
    `running`: a scenario run kept for testing by hand). `stopped`: report on a run whose VM is
    gone too, from what its directory holds. `unless`: asked just before the run is destroyed;
    true leaves it as it is (gc, when its owner came back meanwhile). Observation failure raises
    DeskError only after teardown; the stopped run's disk/files are retained for recovery."""
    from . import observe, record, runs

    with _teardown(run):
        if unless and unless():
            return None, []
        damaged: list[str] = []
        if (
            not running
            and run.live_domain() is None
            and observe.needs_recovery(run, damaged)
        ):
            if damaged:
                _mark_recovery(run)
            if gc:
                if damaged:
                    print(
                        f"[desk] warning: {recovery_hint(run, damaged)}",
                        file=sys.stderr,
                    )
                return None, []
            raise DeskError(recovery_hint(run, damaged))
        if gc:
            # Only the winner appends, and its own line cannot make an earlier report stale.
            stopped = not reported(run)
            try:
                run.log_event(gc=f"desk gc takes the run down ({gc})")
            except OSError:
                pass  # a full disk is when this must go on
        observation_errors = []
        unreported = False
        out, videos = None, []
        metrics = summary.Report()
        try:
            if not running:
                # Collection can fail even while persisting its own failure (e.g. ENOSPC).
                try:
                    observation_errors = observe.collect_all(run, "the run goes down")
                except KeyboardInterrupt:
                    observation_errors = ["observation collection interrupted"]
                    raise
                except Exception as e:  # noqa: BLE001 - teardown must still stop the VM
                    observation_errors = [f"observation sessions not collected: {type(e).__name__}: {e}"]
                for warning in observation_errors:
                    print(f"[desk] warning: {warning}", file=sys.stderr)
            try:
                record.stop(run)
            except Exception as e:  # noqa: BLE001
                print(f"[desk] warning: no video ({type(e).__name__}: {e})", file=sys.stderr)
            if report and (stopped or run.live_domain() is not None):
                try:
                    out = collect(run, diff=diff, deferred=metrics)
                    if metrics.missing["copy"]:
                        unreported = True
                        print(f"[desk] warning: incomplete report; the run's files stay in {run.dir}", file=sys.stderr)
                except Exception as e:  # noqa: BLE001
                    unreported = True
                    print(f"[desk] warning: no report ({type(e).__name__}: {e}); the run's files stay in {run.dir}",
                          file=sys.stderr)
            try:
                videos = record.save_videos(run, out or REPORTS / run.id)
            except OSError as e:
                unreported = True
                metrics.missing["video_copy"] += 1
                print(f"[desk] warning: videos not kept ({e})", file=sys.stderr)
            if out and metrics.data:
                if observation_errors:
                    metrics.missing["observation_collection"] += len(observation_errors)
                try:
                    metrics.write(out)
                except OSError as e:
                    unreported = True
                    print(
                        f"[desk] warning: no summary ({e}); the run's files stay in {run.dir}",
                        file=sys.stderr,
                    )
        except BaseException:
            unreported = True
            raise
        finally:
            if not running:
                # The same quota can prevent writing copy-errors.txt and the recovery marker.
                observation_errors.extend(metrics.observation_copy_errors)
                for warning in metrics.observation_copy_errors:
                    print(f"[desk] warning: {warning}", file=sys.stderr)
                # Stop owned resources, but never delete the only recoverable guest evidence.
                with runs.state_lock():
                    if not (unless and unless()):
                        if observation_errors:
                            _mark_recovery(run)
                        runs.down(run, keep=keep or unreported or bool(observation_errors))
                        if observation_errors and (gc or unreported):
                            print(f"[desk] {recovery_hint(run)}", file=sys.stderr)
        if observation_errors:
            raise DeskError(f"observation collection failed: {'; '.join(observation_errors)}; {recovery_hint(run)}")
    return out, videos


def prune_reports(verbose: bool = True, protected: set[str] | None = None) -> None:
    if not REPORTS.exists():
        return
    cutoff = time.time() - REPORT_RETENTION_DAYS * 86400
    old = []
    for d in REPORTS.iterdir():
        name, _, suffix = d.name.rpartition("-")
        if protected and (d.name in protected or suffix.isdigit() and name in protected):
            continue
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                old.append(d)
        except FileNotFoundError:
            continue  # removed meanwhile by another desk's gc
    for d in old:
        shutil.rmtree(d, ignore_errors=True)
    if old and verbose:
        print(f"[desk] gc: removed {len(old)} reports older than {REPORT_RETENTION_DAYS} days")

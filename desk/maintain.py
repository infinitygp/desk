"""Unattended upkeep of the golden images (`desk maintain`, run weekly by a systemd user timer).

An image family (a base image and its variants) gets a new install when its base is
`rebuild_days` old, when its install definition changed or when its licence is about to run out,
and new warm states when their definition changed. New builds are tested with the selftest
next to the current ones and become current only if every member of the family passes;
otherwise the current builds stay and the failure is recorded for `desk image list` and
`desk up` to show.
"""

import fcntl
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from collections import deque
from collections.abc import Generator, Iterable
from contextlib import ExitStack, closing
from dataclasses import dataclass, replace
from pathlib import Path

from . import addons, images, runs
from .config import (BASE, HOME, LAUNCHER, URI, WARM, Busy, DeskError, ImageSpec, derived_from, list_images,
                     load_image)
from .virt import conn, spare_usb_keyboards

MAINTAIN = HOME / "maintain"
STATUS = MAINTAIN / "status.json"
# A licence closer to its end than this gets the image reinstalled (the timer runs weekly).
RENEW_DAYS = 14
# `desk up` starts warning this long before the licence ends.
WARN_DAYS = 21
# The weekly timer would otherwise find a build made at 03:10 a few minutes short of its age.
SLACK_DAYS = 1
KEEP_REPORTS = 20
RETRY_INTERVAL = 15 * 60
RETRY_WINDOW = 60 * 60
MAX_RETRIES = 3


def _log(msg: str) -> None:
    print(f"[desk] {msg}", flush=True)


def load_status() -> dict:
    try:
        return json.loads(STATUS.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def record(image: str, key: str, *, started: float | None = None, **data) -> None:
    """Remember the latest selftest or maintenance outcome of an image."""
    MAINTAIN.mkdir(parents=True, exist_ok=True)
    with open(MAINTAIN / ".lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        status = load_status()
        previous = status.get(image, {}).get(key)
        if key == "maintain" and previous:
            if data["ok"] is None and previous["ok"] is False:
                return  # keep showing the earlier failure
            if started is not None and previous["t"] > started and previous.get("report") != data["report"]:
                return  # another maintenance finished during the wait
        status.setdefault(image, {})[key] = {"t": time.time(), **data}
        tmp = STATUS.with_name(f".status.{os.getpid()}")
        tmp.write_text(json.dumps(status, indent=2, ensure_ascii=False))
        os.replace(tmp, STATUS)


def _licence_members(spec: ImageSpec) -> Iterable[ImageSpec]:
    # A selftest may be trying a particular build before it becomes current.
    yield spec
    for name in families({}).get(spec.base_name, []):
        if name != spec.name:
            yield load_image(name)


def _expiry(meta: dict) -> float | None:
    value = meta.get("expires")
    if value is not None and (
        type(value) not in (int, float) or not math.isfinite(value)
    ):
        raise ValueError("invalid licence end")
    return value


def licence_end(
    spec: ImageSpec, base: Path | None, members: Iterable[ImageSpec] | None = None
) -> float | None:
    """Earliest reading for this install, even when only a variant has one."""
    if base is None:
        return None
    if spec.derived_from:
        return _expiry(json.loads((base / "meta.json").read_text()))
    owner = load_image(spec.base) if spec.base else spec
    if not owner.expiry:
        return None
    readings = []
    for member in members if members is not None else _licence_members(spec):
        try:
            if not (member.warm_dir / "memory.save").is_file():
                continue
            meta = runs.warm_meta(member)
            if not isinstance(meta, dict):
                raise ValueError("invalid warm metadata")
            if meta.get("base") == str(base) and (end := _expiry(meta)) is not None:
                readings.append(end)
        except (OSError, ValueError, OverflowError) as e:
            # A broken variant is reported on its own row, not every sibling's.
            if member.name == spec.name or members is not None:
                raise DeskError(
                    f"cannot read the licence of {member.name}; check {member.warm_dir}/meta.json"
                ) from e
    return min(readings, default=None)


def days_left(spec: ImageSpec) -> float | None:
    base = spec.base_dir.resolve() if spec.base_dir.exists() else None
    expires = licence_end(spec, base)
    return None if expires is None else (expires - time.time()) / 86400


def check_usable(spec: ImageSpec) -> list[str]:
    """Warnings for `desk up`; raises when the image can no longer be used."""
    warnings = []
    left = days_left(spec)
    # desk maintain never reinstalls a derived image: its licence is the one of the image it was saved from.
    again = (f"desk maintain does not renew a derived image; renew {spec.derived_from} with desk maintain --only "
             f"{spec.derived_from} and save a new {spec.name} from a run of it with desk image save"
             if spec.derived_from else None)
    if left is not None and left <= 0:
        raise DeskError(f"the licence of {spec.name} ran out {-left:.0f} days ago; the guest shuts itself down hourly. "
                        + (f"{again[0].upper()}{again[1:]}" if again else
                           f"Reinstall it: desk maintain --only {spec.name} (or desk image build --force)"))
    if left is not None and left < WARN_DAYS:
        warnings.append(f"the licence of {spec.name} runs out in {left:.0f} days "
                        f"({again or 'desk maintain reinstalls it'})")
    last = load_status().get(spec.name, {}).get("maintain")
    # A warm state made after the failure (e.g. a manual rebuild) supersedes it.
    if last and last["ok"] is False and last["t"] > runs.warm_meta(spec).get("created", 0):
        when = time.strftime("%Y-%m-%d", time.localtime(last["t"]))
        warnings.append(f"the last maintenance of {spec.name} failed on {when}: {last['note']} "
                        f"(desk image list; report {last.get('report', '-')})")
    return warnings


def base_reasons(spec: ImageSpec, members: Iterable[ImageSpec]) -> list[str]:
    cur = images.current(BASE / spec.name)
    if cur is None:
        return ["not built"]
    meta_file = cur / "meta.json"
    meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
    created = meta.get("created", (cur / "disk.qcow2").stat().st_mtime)
    return list(
        install_changes(
            spec,
            meta,
            images.install_fingerprint(spec),
            created,
            licence_end(spec, cur, members),
        ).values()
    )


def install_changes(
    spec: ImageSpec, meta: dict, fingerprint: str, created: float, expires: float | None
) -> dict[str, str]:
    reasons = {}
    if meta.get("fingerprint") != fingerprint:
        reasons["install_changed"] = "install definition changed"
    age = (time.time() - created) / 86400
    if spec.rebuild_days and age >= spec.rebuild_days - SLACK_DAYS:
        reasons["base_age"] = f"base is {age:.0f} days old"
    if expires is not None and (left := (expires - time.time()) / 86400) < RENEW_DAYS:
        reasons["licence_due"] = f"licence runs out in {left:.0f} days"
    return reasons


def warm_reasons(spec: ImageSpec) -> list[str]:
    if spec.family == "macos":
        return []  # its runs always boot cold
    cur = images.current(WARM / spec.name)
    if cur is None or not (cur / "memory.save").exists():
        return ["no warm state"]
    meta = runs.warm_meta(spec)
    reasons = list(
        warm_changes(
            spec, cur, spec.base_dir.resolve(), meta, images.warm_fingerprint(spec)
        ).values()
    )
    # Warm-ups leave the install's USB keyboard out now; runs restored from a state saved with it
    # type through that.
    if (
        spec.base_xml.exists()
        and spare_usb_keyboards(ET.fromstring(spec.base_xml.read_text()))
        and spare_usb_keyboards(
            ET.fromstring(conn().saveImageGetXMLDesc(str(cur / "memory.save"), 0))
        )
    ):
        reasons.append("saved with the install's USB keyboard, which loses keys")
    return reasons


def warm_changes(
    spec: ImageSpec, cur: Path, base: Path | None, meta: dict, fingerprint: str
) -> dict[str, str]:
    reasons = {}
    if not base or meta.get("base") != str(base):
        reasons["base_changed"] = "base build changed"
    if "timezone" not in meta:
        reasons["unknown_settings"] = (
            "made before desk recorded its guest's time zone and layout"
        )
    elif (meta["timezone"], meta.get("layout")) != (spec.timezone, spec.layout):
        reasons["settings_changed"] = (
            f"guests get {spec.timezone} and the {spec.layout} layout now"
        )
    elif meta.get("fingerprint") != fingerprint:
        reasons["warm_changed"] = "image definition changed"
    if not (cur / images.PROVISIONED).exists():
        reasons["missing_provisioned"] = "no provisioned disk for cold runs"
    return reasons


def families(broken: dict[str, str] | None = None) -> dict[str, list[str]]:
    """Base images with their variants. An image whose definition cannot be read goes into
    `broken` with the reason instead of stopping the others (without `broken`: it raises)."""
    specs = {}
    for n in list_images():
        try:
            specs[n] = load_image(n)
        except DeskError as e:
            if broken is None:
                raise
            broken[n] = str(e)
    # A derived image is a disk that was saved: renewing it would replace the saved content.
    return {n: [n] + [v for v, s in specs.items() if s.base == n]
            for n, s in specs.items() if not s.base and not s.derived_from}


def selected(base: str, members: list[str], only: str | None) -> list[str]:
    """Look after warm states, installed macOS images (which always boot cold) and the
    member `--only` names. [] leaves the family alone."""
    chosen = [m for m in members if m == only or images.current(WARM / m) is not None]
    if images.current(BASE / base) is None:
        return chosen if only in members else []
    if base not in chosen and load_image(base).family == "macos":
        chosen.insert(0, base)
    return chosen


@dataclass
class _Delay:
    members: list[str]
    reason: str


def _family(base: str, members: list[str], out: Path, dry_run: bool, *, unattended: bool = False,
            skipped: dict[str, Busy], passed: set[str]) -> Generator[str | _Delay, None, None]:
    """Yield report lines or pause at a memory check. Resuming continues at that check,
    never replaying an install, warm-up or successful selftest."""
    from .selftest import run_selftest

    def decide() -> tuple[list[str], dict[str, list[str]], list[str]]:
        reasons = base_reasons(specs[base], (specs[m] for m in members))
        warm = {m: warm_reasons(specs[m]) for m in members}
        lines = [f"- {base}: new install ({', '.join(reasons)})"] if reasons else []
        lines += [f"- {m}: new warm state ({', '.join(warm[m])})" for m in members if warm[m] and not reasons]
        if not reasons and not any(warm.values()):
            lines.append(f"- {', '.join(members)}: up to date, selftest only")
        return reasons, warm, lines

    # The base's definition and lock too when only a variant of it is looked after.
    specs = {m: load_image(m) for m in dict.fromkeys([base, *members])}
    if dry_run:
        yield from decide()[2]
        return

    def lock_family(stack: ExitStack) -> None:
        for m in specs:
            if unattended:
                if not stack.enter_context(runs.image_lock_if_free(m)):
                    raise Busy(f"another command is looking after {m}")
            else:
                stack.enter_context(runs.image_lock(m))
            stack.enter_context(addons.building(specs[m]))

    def snapshot() -> tuple:
        return (images.current(BASE / base), images.install_fingerprint(specs[base]),
                [(images.current(WARM / m), images.warm_fingerprint(specs[m])) for m in members])

    def recheck() -> None:
        family = families({}).get(base, [])
        if (selected(base, family, None) != members or snapshot() != before
                or any(load_image(m) != spec for m, spec in specs.items())):
            raise Busy("image selection, definition or current build changed; retry cancelled")

    def pause(remaining: list[str], reason: str) -> Generator[_Delay, None, None]:
        # Only staged builds need protection from gc while waiting. Otherwise a manual
        # maintenance can take over; do not resume its work or overwrite its result.
        if not staged:
            stack.close()
        yield _Delay(remaining, reason)
        if not staged:
            lock_family(stack)
        recheck()
        status = load_status()
        for name in remaining:
            last = status.get(name, {}).get("maintain")
            if last and last["t"] > started and last.get("report") != str(out / "report.md"):
                raise Busy("another maintenance finished; retry cancelled")

    def admit(spec: ImageSpec, remaining: list[str]) -> Generator[_Delay, None, None]:
        while True:
            try:
                runs.check_memory(spec)
                return
            except runs.MemoryPressure as e:
                if not unattended:
                    raise runs.MemoryPressure(e.reason, hint="retry maintenance later") from e
                yield from pause(remaining, e.reason)

    staged = False
    started = time.time()
    with ExitStack() as stack:
        lock_family(stack)
        if any(load_image(m) != spec or spec.base_name != base for m, spec in specs.items()):
            raise Busy("image definition changed; start maintenance again")
        if unattended:
            before = snapshot()
            if selected(base, families({}).get(base, []), None) != members:
                raise Busy("image selection changed; maintenance cancelled")
        yield from admit(specs[base], members)
        reasons, plan, lines = decide()
        yield from lines
        new_base = images.build(specs[base], promote_it=False) if reasons else None
        staged = bool(new_base)
        tested: dict[str, ImageSpec] = {}
        busy = None
        for i, m in enumerate(members):
            spec = replace(specs[m], base_version=new_base) if new_base else specs[m]
            if (new_base or plan[m]) and spec.family != "macos":
                yield from admit(spec, members[i:])
                try:
                    staged = True
                    spec = replace(spec, warm_version=images.warm(spec, promote_it=False))
                except BaseException:
                    _keep_screens(m, out / m)
                    raise
            while True:
                try:
                    ok = run_selftest(m, reboot=True, spec=spec, shots_dir=out / m, unattended=unattended)
                    break
                except Busy as e:
                    if unattended and isinstance(e, runs.MemoryPressure):
                        yield from pause(members[i:], e.reason)
                        continue
                    if spec.warm_version or new_base:
                        raise
                    # Nothing new of this member to promote: the others' new builds go on without it.
                    busy = e
                    skipped[m] = e
                    yield f"- {m}: selftest skipped ({e})"
                    break
            if m in skipped:
                continue
            if not ok:
                which = " on the new build" if spec.warm_version or new_base else ""
                raise SelftestFailed(f"selftest of {m} failed{which}")
            tested[m] = spec
            if not spec.warm_version and not new_base:
                passed.add(m)
            build = spec.base_dir if spec.family == "macos" else spec.warm_dir
            yield f"- {m}: selftest passed ({build.resolve().name})"
        if busy and not tested:
            raise busy  # nothing was checked: the family is skipped
        if new_base:
            images.promote(BASE / base, replace(specs[base], base_version=new_base).base_dir)
        for m, spec in tested.items():
            if spec.warm_version:
                images.promote(WARM / m, spec.warm_dir)
        if new_base or any(s.warm_version for s in tested.values()):
            yield "  new builds are current"


class SelftestFailed(DeskError):
    """The one failure of `desk maintain` that is a check's (exit 1); the others are desk's (2)."""


def _keep_screens(image: str, dest: Path) -> None:
    """The failed warm-up's screenshots and console, before `prune_versions` deletes them."""
    attempts = images.versions(WARM, image)
    if attempts and attempts[-1] != images.current(WARM / image):
        dest.mkdir(parents=True, exist_ok=True)
        for f in [*attempts[-1].glob("*.png"), *attempts[-1].glob("console.log")]:
            shutil.copy(f, dest / f"warm-{f.name}")


def maintain(only: str | None = None, dry_run: bool = False) -> bool:
    # systemd stops the unit with SIGTERM; as SystemExit it unwinds through the cleanups that
    # destroy a half-made build or warm-up domain.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    unattended = (not only and not dry_run and os.environ.get("TRIGGER_UNIT") == "desk-maintain.timer"
                  and os.environ.get("SYSTEMD_EXEC_PID") == str(os.getpid()))
    stamp = images.new_version()
    out = MAINTAIN / stamp
    if not dry_run:
        try:
            out.mkdir(parents=True)
        except FileExistsError:
            out = MAINTAIN / f"{stamp}-{os.getpid()}"
            out.mkdir()
    report = [f"# desk maintain {time.strftime('%Y-%m-%d %H:%M')}", ""]
    all_ok, checks_ok = True, True
    pressure: runs.MemoryPressure | None = None
    broken: dict[str, str] = {}
    fams = families(broken)
    if only in broken:
        raise DeskError(broken[only])
    if only and derived_from(only):
        raise DeskError(f"{only} is derived from {derived_from(only)}: desk maintain never renews a disk that was "
                        f"saved from a run (desk maintain --only {derived_from(only)} renews the image it came from)")
    if only and not any(only in members for members in fams.values()):
        raise DeskError(f"unknown image {only!r}")
    for name, why in ({} if only else broken).items():
        # One definition that cannot be read must not keep the other images from being renewed.
        all_ok = False
        report += [f"- {name}: {why}", "  FAILED", ""]
        _log(f"- {name}: {why}")

    def look_after(base: str, members: list[str]) -> Generator[float, None, None]:
        nonlocal all_ok, checks_ok, pressure
        t0 = time.monotonic()
        started = time.time() if unattended else None
        skipped: dict[str, Busy] = {}
        passed: set[str] = set()
        retries = 0
        deadline = 0.0

        def say(line: str) -> None:
            report.append(line)
            _log(line.strip())

        def remember(m: str, ok: bool | None, note: str) -> None:
            if not dry_run:
                record(m, "maintain", started=started, ok=ok, note=note, report=str(out / "report.md"))

        ok: bool | None
        try:
            with closing(_family(base, members, out, dry_run, unattended=unattended,
                                 skipped=skipped, passed=passed)) as work:
                for item in work:
                    if isinstance(item, str):
                        say(item)
                        continue
                    now = time.monotonic()
                    if not retries:
                        deadline = now + RETRY_WINDOW
                    due = now + RETRY_INTERVAL
                    if retries >= MAX_RETRIES or due > deadline:
                        raise Busy(f"{item.reason}; memory retry limit reached")
                    retries += 1
                    when = time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(time.time() + RETRY_INTERVAL))
                    note = f"{item.reason}; retry {retries}/{MAX_RETRIES} no earlier than {when}"
                    say(f"- {', '.join(item.members)}: SKIPPED ({note})")
                    for m in item.members:
                        remember(m, None, note)
                    (out / "report.md").write_text("\n".join(report) + "\n")
                    yield due
                    if time.monotonic() > deadline:
                        raise Busy(f"{item.reason}; memory retry window closed")
                    say(f"- {', '.join(item.members)}: retry {retries}/{MAX_RETRIES}")
            ok, note = True, "ok"
            if only:
                pressure = next((e for e in skipped.values() if isinstance(e, runs.MemoryPressure)), None)
        except DeskError as e:
            if only and isinstance(e, runs.MemoryPressure):
                pressure = e
            ok, note = None if isinstance(e, Busy) else False, str(e)
            say(f"- {base}: {e}")
            checks_ok &= not isinstance(e, SelftestFailed)
        except Exception as e:  # noqa: BLE001 - one broken family must not stop the others
            if dry_run:
                traceback.print_exc()
            else:
                (out / f"{base}.traceback").write_text(traceback.format_exc())
            ok, note = False, str(e)
            say(f"- {base}: {type(e).__name__}: {e} (see {base}.traceback)")
        all_ok &= bool(ok) and not skipped
        result = "FAILED" if ok is False else "SKIPPED" if ok is None or skipped else "done"
        report.extend([f"  {result} in {(time.monotonic() - t0) / 60:.0f} min", ""])
        for m in members:
            if m in skipped:
                remember(m, None, str(skipped[m]))
            elif m in passed:
                remember(m, True, "ok")
            else:
                remember(m, ok, note)

    # First try every family. The retry interval is fixed, so new requests are always due last.
    pending: deque[tuple[float, Generator[float, None, None]]] = deque()
    for base, family in fams.items():
        if only and only not in family:
            continue
        members = selected(base, family, only)
        if not members:
            line = f"- {base}: not in use on this host, left alone (desk maintain --only {base} builds it)"
            report += [line, ""]
            _log(line)
            continue
        pending.append((0.0, look_after(base, members)))
    with ExitStack() as jobs:
        for _, job in pending:
            jobs.callback(job.close)
        while pending:
            due, job = pending.popleft()
            wait = due - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            resume = next(job, None)
            if resume is not None:
                pending.append((resume, job))
    if dry_run:
        return _outcome(all_ok, checks_ok)
    with runs.state_lock():
        report += [f"gc: removed {p}" for p in runs.prune_versions(verbose=False)]
    (out / "report.md").write_text("\n".join(report) + "\n")
    _log(f"report: {out / 'report.md'}")
    for old in sorted(p for p in MAINTAIN.iterdir() if p.is_dir())[:-KEEP_REPORTS]:
        shutil.rmtree(old, ignore_errors=True)
    if pressure:
        raise pressure
    return _outcome(all_ok, checks_ok)


def _outcome(all_ok: bool, checks_ok: bool) -> bool:
    """False (exit 1) when a selftest failed; an error when only desk's own work did."""
    if checks_ok and not all_ok:
        raise DeskError("not every image could be looked after; the lines above say why")
    return all_ok


SERVICE = """[Unit]
Description=desk: rebuild and selftest the golden images

[Service]
Type=oneshot
ExecStart="{desk}" maintain
{environment}Nice=10
# Builds time out on their own (3 h each); this catches anything else that hangs, so the next
# week's run is not blocked by this one.
TimeoutStartSec=12h
"""

TIMER = """[Unit]
Description=desk: weekly maintenance of the golden images

[Timer]
# The night from Sunday to Monday; a run missed while the host was off happens at the next boot.
OnCalendar=Mon *-*-* 03:00:00
Persistent=true

[Install]
WantedBy=timers.target
"""


def install_timer() -> None:
    units = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    # As resolved here, from the environment or the host's config file: the unit has neither
    # this shell's variables nor, necessarily, its XDG directories.
    settings = {"DESK_HOME": str(HOME), "DESK_URI": URI, **{k: os.environ[k] for k in ("DESK_TTL",) if k in os.environ}}
    env = "".join(f'Environment="{k}={v}"\n' for k, v in settings.items())
    (units / "desk-maintain.service").write_text(SERVICE.format(desk=LAUNCHER, environment=env))
    (units / "desk-maintain.timer").write_text(TIMER)
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "--user", "enable", "--now", "desk-maintain.timer"], check=True)
    subprocess.run(["systemctl", "--user", "list-timers", "desk-maintain.timer", "--no-pager"], check=False,
                   stdout=sys.stdout)
    linger = subprocess.run(["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value"],
                            capture_output=True, text=True).stdout.strip()
    if linger != "yes":
        print("warning: lingering is off, so the timer only runs while you are logged in "
              "(sudo loginctl enable-linger $USER)")

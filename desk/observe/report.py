"""The report's Observation section and observe.json: every session of the run with its state,
its files (copied next to the report, as the run directory goes with `desk down`), what was
checked of them, and its marks lined up with the run's timeline, screenshots and videos."""

import json
import os
import shutil
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from .base import sha256
from .session import Session, Store


def _stamp(created: float, t: float | None) -> str:
    if not t:
        return "-"
    offset = t - created
    return f"+{int(offset // 60):02d}:{int(offset % 60):02d}"


def _mib(n) -> str:
    return f"{(n or 0) / 2**20:.1f} MiB"


def _procmon_log(s: Session, folder: Path) -> None:
    """A CSV alone cannot stand in for the native log, even on the first GC."""
    logs = [a for a in s.artifacts if a["name"].lower().endswith(".pml")]
    if s.complete and (len(logs) != 1 or not logs[0].get("path")):
        raise OSError("expected one transferred ProcMon PML in artifacts")
    names = set()
    for a in s.artifacts:
        if not a.get("path"):
            continue
        name = a["name"]
        path = folder / name
        if (
            name in names
            or Path(a["path"]) != path
            or folder.is_symlink()
            or path.is_symlink()
        ):
            raise OSError(f"{name}: expected a unique file at {path}, got {a['path']}")
        names.add(name)
    if s.complete:
        for path in folder.iterdir():
            if path.suffix.lower() in (".pml", ".csv") and path.name not in names:
                raise OSError(f"{path} is missing from artifacts")


def _check_file(a: dict, path: Path) -> None:
    """Check the bytes kept, not just agreement between two possibly stale paths."""
    if a.get("transferred") is not True or (
        a["name"].lower().endswith(".pml") and a.get("verified") is not True
    ):
        raise OSError(f"{a['name']}: transfer not verified")
    if path.is_symlink() or not path.is_file():
        raise OSError(f"{path} is not a regular file")
    size = path.stat().st_size
    if not size or any(a.get(key, size) != size for key in ("bytes", "guest_bytes")):
        raise OSError(f"{path}: size does not match the recorded transfer")
    digest = sha256(path)
    if digest != a.get("guest_sha256") or digest != a.get("sha256"):
        raise OSError(f"{path}: SHA-256 does not match the recorded transfer")


def check_receipts(run, sessions: list[Session], errors: list[str]) -> None:
    store = Store(run)
    for s in sessions:
        if s.provider != "procmon" or s.state != "stopped" or not s.complete:
            continue
        try:
            _procmon_log(s, store.files(s.id))
            for a in s.artifacts:
                if a.get("path"):
                    _check_file(a, Path(a["path"]))
        except OSError as e:
            errors.append(
                f"cannot verify observation {store.dir}/sessions/{s.id}.json: {e}"
            )


def _matches(src: Path, dest: Path) -> bool:
    if dest.is_symlink() or not dest.is_file():
        return False
    return src.samefile(dest) or (
        src.stat().st_size == dest.stat().st_size and sha256(src) == sha256(dest)
    )


def uncopied(run, sessions: list[Session], reports: Path) -> bool:
    """A stopped run may have lost even the failure marker. Before the first report
    let GC make one; after an attempt require an intact copy outside the run."""
    files = [
        (Path(a["path"]), Path("observe") / s.id / a["name"])
        for s in sessions
        for a in s.artifacts
        if a.get("path")
    ]
    if not files:
        return False
    try:
        entries = list(reports.iterdir())
    except FileNotFoundError:
        return False
    latest = None
    failed = False
    last_write = -1
    for out in entries:
        name, _, suffix = out.name.rpartition("-")
        if out.name != run.id and not (name == run.id and suffix.isdigit()):
            continue
        # A numeric suffix may also be another run's name. A previous report of
        # this run must not mask a later failure at teardown.
        index = out / "observe.json"
        try:
            written = index.stat().st_mtime_ns
            data = json.loads(index.read_text())
            if data["run"] != run.id or data["created"] != run.created:
                continue
            missing = any(
                a.get("path") and not a.get("report_path")
                for s in data["sessions"]
                for a in s["artifacts"]
            )
        except (FileNotFoundError, ValueError, KeyError, TypeError, AttributeError):
            # The copy may have failed before even the index could be written.
            if (
                out.name != run.id
                and not (out / "observe").is_dir()
                and (out / "report.md").is_file()
            ):
                continue
            info = out.stat()
            if info.st_ctime < run.created:
                continue
            written = info.st_ctime_ns
            missing = True
        if written > last_write or (written == last_write and missing):
            latest, last_write = out, written
            failed = missing
    if latest is None:
        return False
    return failed or not all(_matches(src, latest / rel) for src, rel in files)


def _keep(src: Path, dest: Path) -> None:
    """A hard link where the report is on the same file system (traces are large), else a copy."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dest)
    except FileExistsError:
        if not _matches(src, dest):
            raise OSError(f"{dest} differs from {src}") from None
    except OSError:
        tmp = dest.with_name(f".{dest.name}.part")
        try:
            shutil.copy2(src, tmp)
            if not _matches(src, tmp):
                raise OSError(f"copy differs from {src}")
            tmp.replace(dest)
        finally:
            tmp.unlink(missing_ok=True)


def videos(events: list[dict]) -> list[dict]:
    """Recordings as host time windows: a start, and the stop that names its video."""
    out, started = [], None
    for ev in events:
        if ev.get("record") == "start":
            started = ev["t"]
        elif ev.get("record") == "stop" and started is not None:
            if ev.get("video"):
                out.append({"video": ev["video"], "start": started, "end": started + (ev.get("seconds") or 0)})
            started = None
    return out


def where(t: float, events: list[dict]) -> dict:
    """What else shows the moment `t` (host time): the video and the second in it, the screenshots
    taken last before and first after it."""
    out = {}
    for v in videos(events):
        if v["start"] <= t <= v["end"] + 1:
            out["video"] = v["video"]
            out["video_at"] = round(t - v["start"], 1)
    shots = [ev for ev in events if "shot" in ev]
    before = [ev for ev in shots if ev["t"] <= t]
    after = [ev for ev in shots if ev["t"] > t]
    if before:
        out["shot_before"] = Path(before[-1]["shot"]).name
    if after:
        out["shot_after"] = Path(after[0]["shot"]).name
    return out


def _report_files(run, s: Session, out: Path, metrics, copy_errors) -> None:
    """Only the in-memory report session changes; keep the original receipt for recovery."""
    problems = []
    procmon = s.provider == "procmon"
    if procmon:
        try:
            _procmon_log(s, Store(run).files(s.id))
        except OSError as e:
            problems.append(str(e))
    invalid = bool(problems)
    for a in s.artifacts:
        a["report_path"] = None
        if invalid or not a.get("path"):
            a["verified"] = False
            continue
        rel = Path("observe") / s.id / a["name"]
        try:
            _keep(Path(a["path"]), out / rel)
            if procmon and (s.complete or a.get("verified")):
                _check_file(a, out / rel)
            a["report_path"] = str(rel)
        except OSError as e:
            if copy_errors is None and not procmon:
                raise
            if copy_errors is not None:
                copy_errors[out / rel] = str(e)
            problems.append(f"missing from report: {rel}: {e}")
            a.update(verified=False, detail=str(e))
    if problems:
        if metrics:
            metrics.observation_copy_errors.extend(problems)
            if invalid:
                metrics.missing["observation_metadata"] += 1
        s.complete = False
        s.error = "; ".join(filter(None, [s.error, *problems]))


def section(
    run, out: Path, events: list[dict], tz=None, *, metrics=None, copy_errors=None
) -> list[str]:
    from . import PROVIDERS

    errors: list[str] = []
    sessions = Store(run).all(errors)
    if metrics and errors:
        metrics.missing["observation_metadata"] += len(errors)
    if not sessions and not errors:
        return []
    md = ["## Observation", ""]
    if errors:
        md.extend(f"- NOT CHECKED: {error}" for error in errors)
        md.append("")
    if not sessions:
        return md
    data = {"schema": 1, "run": run.id, "image": run.image, "created": run.created, "sessions": []}
    for s in sessions:
        if metrics:
            if s.complete is None:
                metrics.pending["observation"] += 1
            elif not s.complete:
                metrics.missing["observation"] += 1
        p = PROVIDERS.get(s.provider)
        _report_files(run, s, out, metrics, copy_errors)
        record = asdict(s)
        state = s.state + (", complete" if s.complete else ", NOT complete" if s.complete is False else "")
        md.append(f"### {s.name()}: {s.provider} ({p.title if p else 'unknown provider'})")
        md.append("")
        md.append(f"- state: {state}" + (f": {s.error}" if s.error else ""))
        md.append(f"- from {_stamp(run.created, s.started or s.created)} to {_stamp(run.created, s.stopped)}"
                  + (f", limits {s.limits['duration']:.0f} s" if s.limits.get("duration") else "")
                  + (f" / {_mib(s.limits['max_bytes'])}" if s.limits.get("max_bytes") else "")
                  + (f", started by {s.owner}" if s.owner else ""))
        changed = {k: v for k, v in s.options.items() if p is None or v != p.OPTIONS[k].default}
        if changed:
            md.append("- options: " + ", ".join(f"{k} = {v!r}" for k, v in changed.items()))
        if s.clock:
            c = s.clock[0]
            md.append(f"- guest clock {c['guest'] - c['host']:+.3f} s from the host's (±{c['uncertainty']:.3f} s, "
                      f"{c.get('via')}); guest times below are moved onto the host's")
        if s.target:
            procs = list(s.processes.values())
            md.append(f"- processes followed ({s.target.get('image') or 'pid ' + str(s.target.get('pid'))} and "
                      f"descendants): " + (", ".join(f"{x['name']} pid {x['pid']}" for x in procs[:20]) or
                                          "none seen while desk looked (start, marks, stop)"))
        for e in s.events:
            if e["event"] in ("ended", "interrupted", "snapshot restored", "restored", "stop failed", "cleanup failed"):
                md.append(f"- {_stamp(run.created, e['t'])} {e['event']}: {e.get('detail', '')}")
        marks = []
        for m in s.markers:
            seen = where(m["host"], events)
            marks.append({**m, **seen})
            also = []
            if seen.get("video"):
                also.append(f"[{seen['video']}]({seen['video']}) at {int(seen['video_at'] // 60):02d}:"
                            f"{seen['video_at'] % 60:04.1f}")
            if seen.get("shot_before"):
                also.append(f"after shots/{seen['shot_before']}")
            took = (m.get("host_window") or [0, 0])[1] - (m.get("host_window") or [0, 0])[0]
            if took > 2:
                # The guest wrote the marker at its guest time; around it desk waited this long.
                also.append(f"desk's mark took {took:.0f} s")
            guest = datetime.fromtimestamp(m["guest"], tz).strftime("%H:%M:%S.%f")[:-3]
            md.append(f"- {_stamp(run.created, m['host'])} mark {m['seq']} {m['text']!r}: guest {guest}"
                      + (f"; {', '.join(also)}" if also else "")
                      + ("" if m.get("event") else "; no ETW marker event"))
        record["markers"] = marks
        for a in s.artifacts:
            rel = a["report_path"]
            if (
                metrics
                and a.get("required", True)
                and not (rel and a.get("verified") and a.get("transferred"))
            ):
                metrics.missing["artifact"] += 1
            state_ = "verified" if a.get("verified") else "NOT verified" if a.get("transferred") else "NOT copied"
            name = f"[{a['name']}]({rel})" if rel else a["name"]
            md.append(f"- {name}: {state_}, {_mib(a.get('bytes') or a.get('guest_bytes'))}"
                      + (f", sha256 {a['sha256'][:16]}…" if a.get("sha256") else "")
                      + (f": {a['detail']}" if a.get("detail") else ""))
        if p:
            for line in p.summary(s):
                md.append(f"- {line}")
        for n in s.notes:
            md.append(f"- note: {n}")
        md.append("")
        data["sessions"].append(record)
    (out / "observe.json").write_text(json.dumps(data, indent=1, ensure_ascii=False))
    md.append("Every session, its clock samples and checks: observe.json.")
    md.append("")
    return md


def timeline(ev: dict) -> str | None:
    """A timeline entry for an observation event, None for others."""
    what = ev.get("observe")
    if not what:
        return None
    if what == "mark":
        return f"mark {ev.get('seq')}: {ev.get('text')}"
    if what == "start":
        return f"observation {ev['session']} started ({ev.get('provider')})"
    if what == "stop":
        if ev.get("provider") == "procmon" and ev.get("complete"):
            return f"observation {ev['session']} stopped (procmon): see Observation for file checks"
        return (f"observation {ev['session']} stopped ({ev.get('provider')}): "
                + ("complete" if ev.get("complete") else "NOT complete"))
    if what == "restore":
        return f"snapshot {ev.get('name')}: {ev.get('detail')}"
    return f"observation {ev.get('session')} {what}" + (f": {ev['detail']}" if ev.get("detail") else "")

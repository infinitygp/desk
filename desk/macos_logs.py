"""A macOS run's evidence over SSH: the unified log, crash reports and package receipts."""

import base64
import io
import json
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import guest
from .config import DeskError

HELPER = Path(__file__).with_name("guest_macos_logs.py")


def _read(run, spec, what: str, argv: list[str], limit: int, stdin: bytes = b"") -> bytes:
    command = guest.command(spec, argv, limit=limit)
    try:
        r = guest.ssh_run(
            run.ssh_port,
            spec.root_user,
            command,
            input=stdin,
            capture=True,
            timeout=limit + 30,
        )
    except subprocess.TimeoutExpired as e:
        raise DeskError(f"{what}: SSH timed out after {limit + 30} s") from e
    guest.connected(r, what)
    if r.returncode in (137, 143):
        raise DeskError(f"{what}: timed out in the guest after {limit} s")
    if r.returncode:
        why = " ".join(r.stderr.decode(errors="replace").split())[-300:]
        raise DeskError(f"{what} failed (exit {r.returncode}): {why}")
    return r.stdout


def _helper(run, spec, what: str, limit: int, *args: str) -> bytes:
    command = ["/usr/bin/python3", "-I", "-", *args]
    data = _read(run, spec, what, command, limit, HELPER.read_bytes())
    if not data.endswith(b"=== end\n"):
        raise DeskError(f"{what} did not return a complete result")
    return data.removesuffix(b"=== end\n")


def _crashes(data: bytes, since: float, out: Path | None) -> dict[str, str]:
    crashes, errors = [], []
    for index, line in enumerate(io.BytesIO(data), 1):
        name = f"diagnostic report {index}"
        try:
            report = json.loads(line)
            if "error" in report:
                errors.append(report["error"])
                continue
            name = report["name"]
            if not isinstance(name, str) or not name.endswith(".ips") or Path(name).name != name:
                raise ValueError("invalid diagnostic report name")
            content = base64.b64decode(report["data"], validate=True)
            if out is not None:
                if (out / name).exists():
                    name = f"{index}-{name}"
                with (out / name).open("xb") as file:
                    file.write(content)
            header, _, body = content.partition(b"\n")
            # DiagnosticReports also holds analytics in .ips files. 309 is a process crash.
            if json.loads(header)["bug_type"] != "309":
                continue
            crash = json.loads(body)
            when = crash["captureTime"]
            if datetime.strptime(when, "%Y-%m-%d %H:%M:%S.%f %z").timestamp() >= since:
                crashes.append(f"{when} {crash['procName']} {crash['exception']['type']} ({name})")
        except (ValueError, KeyError, TypeError) as e:
            errors.append(f"{name}: {e}")
    result = {"coredumps": "\n".join(sorted(crashes))}
    if errors:
        result["coredumps error"] = "; ".join(errors)
    return result


def _packages(run, spec, since: float) -> str:
    data = _read(run, spec, "pkgutil", ["/usr/sbin/pkgutil", "--regexp", "--pkg-info", ".*"], 30)
    installs = []
    for block in data.decode().strip().split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if int(fields["install-time"]) >= int(since):
            installs.append(f"{fields['package-id']} {fields.get('version', '')}".strip())
    return "\n".join(sorted(installs))


def sections(run, spec, since: float, out: Path | None) -> dict[str, str]:
    problems: dict[str, str] = {}
    # Give ReportCrash at least three seconds, including the time spent on the other checks.
    deadline = time.monotonic() + 3
    try:
        log = _helper(run, spec, "log show", 90, "journal", str(since))
        problems["journal"] = log.decode().rstrip("\n")
    except guest.NoConnection:
        raise
    except (DeskError, ValueError) as e:
        problems["journal error"] = str(e)
    try:
        problems["packages"] = _packages(run, spec, since)
    except (DeskError, ValueError, KeyError) as e:
        problems["packages error"] = str(e)
    try:
        grace = max(0, deadline - time.monotonic())
        data = _helper(
            run,
            spec,
            "DiagnosticReports",
            30,
            "reports",
            str(since),
            spec.user,
            str(grace),
        )
        problems.update(_crashes(data, since, out))
    except DeskError as e:
        problems["coredumps error"] = str(e)
    return problems


def summary(problems: dict[str, str]) -> list[str]:
    lines = []
    for key, title in (
        ("coredumps", "crashes (.ips)"),
        ("journal", "errors and faults in the unified log"),
        ("packages", "package installs"),
    ):
        text = problems.get(key, "")
        if key + " error" in problems:
            lines.append(f"- NOT CHECKED: {title} ({problems[key + ' error']})")
            if not text:
                continue
            title = "confirmed " + title
        line = f"- {title}: {len(text.splitlines())}"
        if text:
            line += " (see journal.txt)" if key == "journal" else f"\n\n```\n{text}\n```\n"
        lines.append(line)
    return lines

"""A small, cumulative snapshot of a run. Project fields explicitly: the timeline has user data."""

import hashlib
import json
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path


def _start_fields(start: dict) -> dict:
    return {
        "id": start["id"],
        "created": start["created"],
        "image": start["image"],
        "source": start.get("source"),
        "kind": start.get("kind"),
        "reason": start.get("reason"),
        "wait_seconds": start.get("wait_seconds"),
        "prepare_seconds": start.get("prepare_seconds"),
    }


def startup(run, events: list[dict]) -> dict:
    start = next((e["startup"] for e in events if "startup" in e), None)
    return _start_fields(start or dict(id=run.id, created=run.created, image=run.image))


def typing(last: dict[int, dict]) -> tuple[dict[str, int], dict[int, int], list[int]]:
    """Resolve links only among the retained results of the same attempt."""
    typed = {
        i: ev for i, ev in last.items() if ev.get("kind") == "type" and ev.get("ok")
    }
    indirect = {
        ev["confirms_type"]: i
        for i, ev in last.items()
        if ev.get("typing") == "indirect"
        and ev.get("ok")
        and ev["confirms_type"] in typed
        and typed[ev["confirms_type"]].get("attempt") == ev.get("attempt")
    }
    read = sum(ev.get("typing") == "readback" for ev in typed.values())
    pending = [
        i
        for i, ev in typed.items()
        if ev.get("typing") == "unconfirmed" and i not in indirect
    ]
    unknown = len(typed) - read - len(indirect) - len(pending)
    return (
        dict(
            readback=read,
            indirect=len(indirect),
            unconfirmed=len(pending),
            unknown=unknown,
        ),
        indirect,
        pending,
    )


def _outcome(ev: dict) -> str:
    if "skipped" in ev:
        return "skipped"
    return ev.get("outcome", "passed" if ev.get("ok") else "unclassified")


def _result(steps: dict[int, dict], expected: int, stop: str | None) -> str:
    if stop:
        return stop
    outcomes = {_outcome(ev) for ev in steps.values()}
    for failure in ("not_checked", "failed", "unclassified"):
        if failure in outcomes:
            return failure
    return "incomplete" if len(steps) < expected else "passed"


def _attempt(header: dict, events: list[dict], last: dict[int, dict]) -> dict:
    first = header.get("first", 1)
    setup = next((ev for ev in events if "setup" in ev), None)
    stop = None
    # Even a scenario with no steps must finish setup. Older logs have no such event.
    if header.get("setup_expected") and setup is None:
        stop = "incomplete"
    if setup and setup["setup"] != "ready":
        stop = setup["setup"]
    if any(
        ev.get("interrupted") or ev.get("outcome") == "interrupted" for ev in events
    ):
        stop = "interrupted"
    steps = {
        ev["step"]: ev
        for ev in events
        if "step" in ev
        and ("ok" in ev or "skipped" in ev or ev.get("outcome") == "interrupted")
    }
    times = [ev["seconds"] for ev in steps.values() if "seconds" in ev]
    return {
        "id": header.get("attempt"),
        "browser": _start_fields(header["browser_start"])
        if "browser_start" in header
        else None,
        "version": header.get("version"),
        "started": header["t"],
        "first": first,
        "total": header["steps"],
        "resume": "first" in header,
        "build_skipped": "build" in header,
        "build_seconds": header.get("build_seconds"),
        "setup_seconds": setup["setup_seconds"] if setup else None,
        "setup_stage": setup.get("setup_stage") if setup else None,
        "stop": stop,
        "result": _result(steps, header["steps"] - first + 1, stop),
        "typing": typing(steps)[0],
        "steps_seconds": round(sum(times), 1) if times else None,
        "steps": [
            {
                "step": i,
                "kind": ev.get("kind"),
                "outcome": _outcome(ev),
                "seconds": ev.get("seconds"),
                "retained": last.get(i) is ev,
                "guest_unavailable": ev.get("guest_unavailable", False),
                "reason": ev.get("reason"),
            }
            for i, ev in steps.items()
        ],
    }


def _attempts(events: list[dict], last: dict[int, dict]) -> list[dict]:
    # Late results still cost time, even when a newer start excludes them from the verdict.
    groups: list[tuple[dict, list[dict]]] = []
    by_id: dict[str | None, list[dict]] = {}
    for ev in events:
        key = ev.get("attempt")
        if "scenario" in ev:
            by_id[key] = []
            groups.append((ev, by_id[key]))
        elif key in by_id:
            by_id[key].append(ev)
    return [_attempt(header, group, last) for header, group in groups]


@dataclass
class Report:
    """One collection, published after the last copy, before destroying the VM."""

    started: float = field(default_factory=time.monotonic)
    missing: Counter[str] = field(default_factory=Counter)
    pending: Counter[str] = field(default_factory=Counter)
    videos: list[str] = field(default_factory=list)
    observation_copy_errors: list[str] = field(default_factory=list)
    data: dict = field(default_factory=dict)

    def snapshot(self, run, events: list[dict], last: dict[int, dict]) -> None:
        attempts = _attempts(events, last)
        owner = getattr(run, "owner", None)
        self.data = {
            "schema": 1,
            "run": startup(run, events),
            "owner_sha256": hashlib.sha256(owner.encode()).hexdigest()
            if isinstance(owner, str) and owner
            else None,
            "browser": attempts[-1]["browser"] if attempts else None,
            "attempts": attempts,
            "guest_steps_seconds": None,
            "result": None,
            "typing": None,
            "missing_steps": None,
        }
        if attempts:
            latest = attempts[-1]
            self.data.update(
                result=_result(last, latest["total"], latest["stop"]),
                typing=typing(last)[0],
                missing_steps=latest["total"] - len(last),
            )

    def write(self, out: Path) -> None:
        for name in self.videos:
            if not (out / name).is_file():
                self.missing["video"] += 1
        self.data["evidence"] = {
            "reported": time.time(),
            "seconds": round(time.monotonic() - self.started, 3),
            "complete": not (self.pending or self.missing),
            "missing": self.missing,
            "pending": self.pending,
        }
        tmp = out / ".summary.json"
        tmp.write_text(json.dumps(self.data, allow_nan=False) + "\n")
        tmp.replace(out / "summary.json")

"""Repeatable end-to-end tests: a TOML file in the project's repository builds the product on the
host, starts a run and drives it step by step with the same real input as the desk commands.
The result is an exit code and the usual report, with the steps in its timeline."""

import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from collections.abc import Callable, Iterable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC
from functools import partial
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import libvirt

from . import a11y, browser, clock, disks, display, evidence, guest, hubs, monitors, record, runs, usb, usbvfiod, winagent
from .config import DeskError, NotDone, blocks, derived_from, load_image, parse_name
from .steps import Steps

# What a step takes besides its action (ACTIONS, declared with the functions that do them).
OPTIONS = {"role", "exact", "timeout", "output", "rc", "name", "soft", "env", "step", "until", "anywhere", "browser",
           "button", "window", "state", "visible", "text", "double", "to", "save", "at", "hubs", "only", "confirms_type"}
# What every step takes besides its action: a name, soft, and only (the images it is for).
COMMON = {"name", "soft", "only"}
# {NAME} in a step: the stdout a host step before it kept with save = "NAME".
SAVED = re.compile(r"\{([A-Z][A-Z0-9_]*)\}")


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _text(v) -> bool:
    return isinstance(v, str) and bool(v)


def _pixels(v, n: int) -> bool:
    return isinstance(v, list) and len(v) == n and all(isinstance(x, int) and not isinstance(x, bool) and x >= 0
                                                       for x in v)


def _valid(parse, value) -> bool:
    try:
        parse(value)
    except DeskError:
        return False
    return True


def _texts(v) -> bool:
    return _text(v) or (isinstance(v, list) and bool(v) and all(_text(x) for x in v))


def _display_options(v) -> dict:
    if isinstance(v, dict) and "connected" in v:
        if (
            set(v) != {"connected", "monitor"}
            or type(v["connected"]) is not bool
            or type(v["monitor"]) is not int
        ):
            raise DeskError(
                "display connection takes {monitor = N, connected = true or false}"
            )
        return dict(v)
    if (
        not isinstance(v, dict)
        or set(v) - {"resolution", "scale", "monitor"}
        or not set(v) & {"resolution", "scale"}
    ):
        raise DeskError(
            'display takes {resolution = "1280x800", scale = 150, monitor = 1}; give a resolution or scale'
        )
    args = dict(v)
    if "resolution" in args:
        mode = args["resolution"]
        if not isinstance(mode, str) or not re.fullmatch(r"[1-9]\d*x[1-9]\d*", mode):
            raise DeskError("display resolution takes WIDTHxHEIGHT")
        args["resolution"] = tuple(map(int, mode.split("x")))
    for key in ("scale", "monitor"):
        if key in args and (type(args[key]) is not int or args[key] < 1):
            raise DeskError(f"display {key} takes a positive integer")
    return args


# What each option takes, as (check, description).
VALUES = {
    "at": (lambda v: _text(v) and _valid(hubs.parse_path, v), "a port path like 5.1.4"),
    "hubs": (lambda v: isinstance(v, list) and bool(v) and all(_text(x) for x in v)
             and _valid(hubs.parse_hubs, v), f"a list of hubs, {hubs.HUB_FORMAT}"),
    "to": (_text, "a folder (ending in /) or file on the host, relative to where [build] runs"),
    "text": (lambda v: isinstance(v, str), "a text (\"\" empties the field)"),
    "role": (_text, "a text"), "output": (_text, "a text"), "name": (_text, "a text"), "step": (_text, "a text"),
    "window": (_text, "a text"),
    "state": (lambda v: (_text(v) and v in a11y.STATES) or (isinstance(v, list) and bool(v) and set(v) <= a11y.STATES
                                                            and all(_text(x) for x in v)),
              "one of " + ", ".join(sorted(a11y.STATES)) + " or a list of them"),
    "button": (lambda v: v in ("left", "right", "middle"), "left, right or middle"),
    "browser": (lambda v: isinstance(v, str) and v in browser.NAMES, " or ".join(sorted(browser.NAMES))),
    "timeout": (lambda v: _number(v) and v > 0, "seconds"),
    "confirms_type": (
        lambda v: type(v) is int and v > 0,
        "the number of an earlier type step",
    ),
    "rc": (lambda v: isinstance(v, int) and not isinstance(v, bool), "an exit code"),
    **{o: (lambda v: isinstance(v, bool), "true or false")
       for o in ("exact", "soft", "until", "anywhere", "double", "visible")},
    "env": (lambda v: isinstance(v, dict) and all(isinstance(x, (str, int, float)) for x in v.values()),
            "a table like {NAME = \"value\"}"),
    "save": (lambda v: isinstance(v, str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", v) is not None,
             "a NAME in capitals, used as {NAME} by later steps"),
    "only": (lambda v: isinstance(v, list) and bool(v) and all(_text(x) for x in v),
             "a list of images or their blocks, e.g. [\"kde\"], [\"fedora\"] or [\"arch\", \"fedora-44-gnome\"]"),
}


@dataclass(frozen=True)
class Action:
    """A step's action, declared with @_action on the function that does it: what its value must be
    (check, and takes, the words desk scenario check says it with), the options it reads besides
    COMMON (any other would be ignored without a word), and does(run, spec, steps, step, capture),
    which gives the step's detail (None: it has none)."""
    check: Callable[[Any], bool]
    takes: str
    reads: frozenset[str]
    does: Callable[..., str | None]


DECLARED: dict[str, Action] = {}


def _action(name: str, check: Callable[[Any], bool], takes: str, reads: Iterable[str] = ()):
    def declare(does):
        assert name not in DECLARED, f"action {name} is declared twice"
        DECLARED[name] = Action(check, takes, frozenset(reads), does)
        return does
    return declare


# What an [[observe]] table takes: a session started before the first step (start = "before") or
# by an observe_start step (start = "step"), stopped by an observe_stop step or when the run ends.
OBSERVE_KEYS = {"provider", "label", "start", "duration", "max_mb", "process", "options"}
# Where build artifacts land in the guest.
GUEST_IN = {"linux": "/tmp/desk", "openwrt": "/tmp/desk", "macos": "/tmp/desk", "windows": "C:/Users/tester/desk"}


class StepFailed(Exception):
    pass


def split_windows(command: str) -> list[str]:
    """Split a command line the way Windows programs do (CommandLineToArgvW): spaces separate
    unless quoted, and backslashes are literal except before a quote, so paths stay intact."""
    args, cur, quoted, have, i = [], [], False, False, 0
    while i < len(command):
        c = command[i]
        if c == "\\":
            n = 0
            while i < len(command) and command[i] == "\\":
                n += 1
                i += 1
            if i < len(command) and command[i] == '"':
                cur.append("\\" * (n // 2))
                if n % 2:
                    cur.append('"')
                    i += 1
            else:
                cur.append("\\" * n)
            have = True
            continue
        if c == '"':
            quoted, have = not quoted, True
        elif c in " \t" and not quoted:
            if have:
                args.append("".join(cur))
                cur, have = [], False
        else:
            cur.append(c)
            have = True
        i += 1
    if have:
        args.append("".join(cur))
    return args


def _build_table(image: str) -> str:
    # A dot in a version would start another TOML key.
    key = image if re.fullmatch(r"[a-zA-Z0-9_-]+", image) else json.dumps(image, ensure_ascii=False)
    return f"[build.image.{key}]"


def load(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise DeskError(f"{path}: {e.strerror}") from None
    except tomllib.TOMLDecodeError as e:
        raise DeskError(f"{path}: not valid TOML: {e}") from None
    unknown = set(data) - {"image", "images", "record", "build", "disks", "usb", "step", "observe", "browser",
                           "usbvfiod", "displays"}
    if unknown:
        raise DeskError(f"{path}: unknown keys {sorted(unknown)}")
    if not _text(data.get("image")):
        raise DeskError(f"{path}: no image")
    others = data.get("images", [])
    if not (isinstance(others, list) and all(_text(x) for x in others)) or len(set(others)) != len(others) \
            or data["image"] in others:
        raise DeskError(f"{path}: images is a list of the other images the scenario is for (desk scenario run "
                        f"--all), each once and without image itself, {data['image']!r}")
    displays = data.get("displays", 1)
    if type(displays) is not int or displays < 1:
        raise DeskError(f"{path}: displays must be a positive integer")
    if "browser" in data and not _text(data["browser"]):
        raise DeskError(f"{path}: browser is the image of the machine whose browser opens the guest's pages")
    if not isinstance(data.get("record", False), bool):
        raise DeskError(f"{path}: record is true or false")
    if not isinstance(data.get("usbvfiod", False), bool):
        raise DeskError(f"{path}: usbvfiod is true or false (the run gets the USB controller of usbvfiod)")
    if not isinstance(data.get("disks", []), list) or not all(isinstance(d, str) for d in data.get("disks", [])):
        raise DeskError(f"{path}: disks is a list like [\"8G:data\"]")
    for d in data.get("disks", []):
        _checked(path, "disks", disks.parse, d)
    devices = data.get("usb", [])
    if not isinstance(devices, list) or not all(isinstance(d, str) and usb.is_query(d) for d in devices):
        raise DeskError(f"{path}: usb is a list like [\"0fd9:0084\"] ({usb.QUERY})")
    build = data.get("build", {})
    _check_build(path, build, "[build]")
    variants = build.get("image", {})
    if not isinstance(variants, dict) or not all(isinstance(v, dict) for v in variants.values()):
        raise DeskError(f"{path}: [build.image.NAME] tables give the build of another image")
    for name, variant in variants.items():
        _check_build(path, variant, _build_table(name))
    if variants and set(others) - set(variants):
        raise DeskError(f"{path}: [build] is for {data['image']} and {', '.join(sorted(variants))}; add a "
                        + ", ".join(_build_table(x) for x in sorted(set(others) - set(variants)))
                        + " table for the images it lists")
    if not isinstance(data.get("step", []), list) or not all(isinstance(s, dict) for s in data.get("step", [])):
        raise DeskError(f"{path}: steps are [[step]] tables")
    held = 0  # the step whose press is not released yet
    saved: set[str] = set()  # names host steps before this one keep
    for i, step in enumerate(data.get("step", []), 1):
        unknown = sorted(set(SAVED.findall(json.dumps(step))) - saved)
        if unknown:
            raise DeskError(f"{path}: step {i}: no step before it saves {', '.join(unknown)} "
                            "(a host step with save = \"NAME\")")
        if "save" in step:
            saved.add(step["save"])
        actions = set(step) & ACTIONS
        if len(actions) != 1 or set(step) - ACTIONS - OPTIONS:
            raise DeskError(f"{path}: step {i} needs exactly one of {sorted(ACTIONS)}, "
                            f"plus any of {sorted(OPTIONS)} (got {sorted(step)})")
        action = actions.pop()
        if "until" in step and action not in ("exec", "root", "gui", "host"):
            raise DeskError(f"{path}: step {i}: until goes with exec, root, gui or host")
        by_name = {"role", "exact", "timeout", "window"} & set(step)
        if action in ("click", "move", "drag", "press", "release") and by_name and not (
                isinstance(step[action], str) or (isinstance(step[action], list) and isinstance(step[action][0], str))):
            raise DeskError(f"{path}: step {i}: {action} at pixels takes no {', '.join(sorted(by_name))}, "
                            "which find an element by name")
        if action == "press" and held:
            raise DeskError(f"{path}: step {i}: press while the button of step {held} is still held; release first")
        if action == "release" and not held:
            raise DeskError(f"{path}: step {i}: release without a press before it")
        if action in ("press", "release"):
            held = i if action == "press" else 0
        if action == "win":
            from . import winsettings

            try:
                winsettings.parse(split_windows(step["win"]))
            except DeskError as e:
                raise DeskError(f"{path}: step {i}: {e}") from None
        if action == "open" and any(not 0 < int(p) < 65536 for p in GUEST_PORT.findall(step["open"])):
            raise DeskError(f"{path}: step {i}: {{guest:PORT}} takes a port 1-65535")
        if action == "pull" and "to" not in step:
            raise DeskError(f"{path}: step {i}: pull names the file in the guest; to = \"dir/\" is where it goes")
        if action == "usb_add" and "hubs" in step and "at" not in step:
            raise DeskError(f"{path}: step {i}: hubs go with at, the port path they lead to")
        if action == "set_text" and "text" not in step:
            raise DeskError(f"{path}: step {i}: set_text names the field; text = \"...\" is what it gets")
        if action == "gui" and not {"rc", "output"} & set(step) and {"timeout", "until"} & set(step):
            raise DeskError(f"{path}: step {i}: a gui step waits for the program only with rc or output, "
                            "and timeout and until go with them")
        reads = DECLARED[action].reads
        unread = set(step) - {action} - COMMON - reads
        if unread:
            takes = sorted(reads | COMMON)
            raise DeskError(f"{path}: step {i}: {action} does not use {', '.join(sorted(unread))} "
                            f"(it takes {', '.join(takes)})")
        for key, value in step.items():
            check, takes = (DECLARED[key].check, DECLARED[key].takes) if key in DECLARED else VALUES[key]
            if key != "confirms_type" and isinstance(value, str) and SAVED.search(value):
                continue  # known only when the step runs, where what reads it checks it
            if not check(value):
                raise DeskError(f"{path}: step {i}: {key} takes {takes} (got {value!r})")
        if "confirms_type" in step:
            source = step["confirms_type"]
            if source >= i or "type" not in data["step"][source - 1]:
                raise DeskError(
                    f"{path}: step {i}: confirms_type must name an earlier type step (got {source})"
                )
        if action == "usb_add" and "at" in step and not SAVED.search(json.dumps([step["at"], step.get("hubs", [])])):
            _checked_hubs(path, i, step)
        if (("at" in step and action == "usb_add") or (action == "usb_rm" and hubs.AT.fullmatch(str(step[action])))) \
                and not data.get("usbvfiod"):
            raise DeskError(f"{path}: step {i}: port paths are the USB controller of usbvfiod's, which needs "
                            "usbvfiod = true at the top of the scenario")
        if action == "display":
            _checked(path, f"step {i}", _display_options, step[action])
        if action == "disk_add":
            _checked(path, f"step {i}", disks.parse, step[action])
        if action == "clock" and step[action] != "reset":
            _checked(path, f"step {i}", clock.parse, step[action], 0.0, UTC)  # whether it reads, in any zone
        if "step" in step:
            _checked(path, f"step {i}", clock.duration, step["step"])
    _check_only(path, data)
    if displays > 1 or any("display" in st for st in data.get("step", [])):
        for name in [data["image"], *others]:
            check_displays(data, load_image(name))
    observations(path, data)
    return data


def image_blocks(name: str) -> set[str]:
    """What `only` matches an image by: its name and the blocks it is made of (distro, desktop,
    addons; a distro with versions by its block's name too, fedora for fedora-44), those of the
    image it was saved from for a derived one. Read from the names alone, so an image this host has
    not defined is matched as on a host that has."""
    found: set[str] = set()
    while name and name not in found:
        found.add(name)
        # A saved copy's name is arbitrary: windows-11-25h2-prep need not be based on windows-11.
        source = derived_from(name)
        parts = None if source else parse_name(name)
        if parts:
            found |= {parts[0], blocks("distros")[parts[0]].name, *([parts[1]] if parts[1] else []), *parts[2]}
        name = source
    return found


def is_for(step: dict, image: str) -> bool:
    return "only" not in step or bool(set(step["only"]) & image_blocks(image))


def _some_step_for(data: dict, image: str, first: int = 1) -> None:
    """Before a run starts: steps first.. that `only` all leave out on `image` (one given with --image
    that the file does not list) would pass having checked nothing."""
    steps = data.get("step", [])[first - 1:]
    if steps and not any(is_for(st, image) for st in steps):
        raise DeskError(f"every step{f' from {first} on' if first > 1 else ''} has an only that leaves out "
                        f"{image}: nothing would be checked there")


def _check_only(path: Path, data: dict) -> None:
    """A name in `only` that none of the file's images has would skip its step on every one of them,
    and an image that every step skips would pass having checked nothing."""
    images = [data["image"], *data.get("images", [])]
    known = set().union(*map(image_blocks, images))
    for i, step in enumerate(data.get("step", []), 1):
        wrong = [x for x in step.get("only", []) if x not in known]
        if wrong:
            raise DeskError(f"{path}: step {i}: only names {', '.join(wrong)}, which none of the scenario's images "
                            f"({', '.join(images)}) is or is made of")
    for image in images:
        try:
            _some_step_for(data, image)
        except DeskError as e:
            raise DeskError(f"{path}: {e}") from None


def _checked_hubs(path: Path, i: int, step: dict) -> None:
    """What a usb_add step with `at` can be refused for without a guest: a hub option off the way or
    a port beyond a hub (the plan on an empty tree)."""
    try:
        hubs.plan(hubs.parse_path(step["at"]), hubs.parse_hubs(step.get("hubs")), [])
    except DeskError as e:
        raise DeskError(f"{path}: step {i}: {e}") from None


def _check_build(path: Path, build, where: str) -> None:
    keys = {"run", "artifacts", "dir"} | ({"image"} if where == "[build]" else set())
    if not isinstance(build, dict) or set(build) - keys:
        raise DeskError(f"{path}: {where} takes {', '.join(sorted(keys))}")
    if "run" in build and not _text(build["run"]):
        raise DeskError(f"{path}: {where} run is a command line")
    if "dir" in build and not (_text(build["dir"]) and (path.parent / build["dir"]).is_dir()):
        raise DeskError(f"{path}: {where} dir is a directory, relative to the scenario file (got {build['dir']!r})")
    if not isinstance(build.get("artifacts", []), list) or not all(_text(a) for a in build.get("artifacts", [])):
        raise DeskError(f"{path}: {where} artifacts is a list of file patterns")


def for_image(data: dict, image: str) -> dict:
    """The scenario with the build of `image`: [build] for the file's own image, or its
    [build.image.NAME] table over it (a package for each distribution). A file that has such tables
    has none for an image it does not name, rather than the artifacts of another."""
    build = dict(data.get("build", {}))
    variants = build.pop("image", {})
    if variants and image != data["image"]:
        if image not in variants:
            raise DeskError(f"[build] is for {data['image']} and {', '.join(sorted(variants))}, not {image}: "
                            f"add a {_build_table(image)} table")
        build.update(variants[image])
    return {**data, "build": build}


def observations(path: Path, data: dict) -> dict[str, dict]:
    """The [[observe]] tables by label, checked as far as can be without a guest: the provider,
    its options, limits, and steps naming labels there are."""
    from . import observe

    tables = data.get("observe", [])
    if not isinstance(tables, list) or not all(isinstance(t, dict) for t in tables):
        raise DeskError(f"{path}: observations are [[observe]] tables")
    out: dict[str, dict] = {}
    for i, t in enumerate(tables, 1):
        where = f"{path}: [[observe]] {i}"
        unknown = set(t) - OBSERVE_KEYS
        if unknown:
            raise DeskError(f"{where}: unknown keys {sorted(unknown)} (it takes {', '.join(sorted(OBSERVE_KEYS))})")
        if t.get("provider") not in observe.PROVIDERS:
            raise DeskError(f"{where}: provider is one of {', '.join(observe.PROVIDERS)} (got {t.get('provider')!r})")
        label = t.get("label", t["provider"])
        if not (_text(label) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}", label)):
            raise DeskError(f"{where}: label is letters, digits, - _ . (got {label!r})")
        if label in out:
            raise DeskError(f"{where}: label {label!r} twice (give each a label of its own)")
        if t.get("start", "before") not in ("before", "step"):
            raise DeskError(f"{where}: start is \"before\" (the first step) or \"step\" (an observe_start step)")
        for key in ("duration", "max_mb"):
            if key in t and not (_number(t[key]) and t[key] > 0):
                raise DeskError(f"{where}: {key} takes a number above 0 (got {t[key]!r})")
        if "process" in t and not _text(t["process"]):
            raise DeskError(f"{where}: process is an image name, e.g. \"app.exe\"")
        if not isinstance(t.get("options", {}), dict):
            raise DeskError(f"{where}: options is a table like {{csv = true}}")
        _checked(path, f"[[observe]] {i}", observe.provider(t["provider"]).options, t.get("options", {}))
        out[label] = t
    started = set()
    for i, step in enumerate(data.get("step", []), 1):
        for key in ("observe_start", "observe_stop", "mark"):
            value = step.get(key)
            if key != "mark" and isinstance(value, str) and value not in out:
                raise DeskError(f"{path}: step {i}: {key} names no [[observe]] label (there are: "
                                f"{', '.join(out) or 'none'})")
            if key == "mark" and key in step and not out:
                raise DeskError(f"{path}: step {i}: mark needs an [[observe]] session to mark")
        if "observe_start" in step:
            started.add(step["observe_start"])
    for label, t in out.items():
        if t.get("start") == "step" and label not in started:
            raise DeskError(f"{path}: [[observe]] {label!r} starts at a step, and no observe_start step names it")
    return out


def check_displays(data: dict, spec) -> None:
    if data.get("displays", 1) > 1 and spec.family != "windows":
        raise DeskError(f"displays > 1 requires Windows; {spec.name} is not a Windows image")
    for i, step in enumerate(data.get("step", []), 1):
        if "display" in step and is_for(step, spec.name):
            target = browser_machine(data) or spec
            try:
                monitors.check(target, 1 if data.get("browser") else data.get("displays", 1), **_display_options(step["display"]))
            except DeskError as e:
                raise DeskError(f"step {i}: {e}") from None


def check_observations(data: dict, spec) -> None:
    """What only the image tells: whether its guests are of a family the providers observe, and
    win steps are for Windows."""
    from . import observe

    if spec.family != "windows" and any("win" in st for st in data.get("step", [])):
        i = next(i for i, st in enumerate(data["step"], 1) if "win" in st)
        raise DeskError(f"step {i}: win changes Windows settings, and {spec.name} is a {spec.family} guest")

    for t in data.get("observe", []):
        p = observe.provider(t["provider"])
        if spec.family not in p.families:
            raise DeskError(f"[[observe]] {t['provider']}: observes {', '.join(p.families)} guests, and {spec.name} "
                            f"is a {spec.family} one")


def _observe_start(run, label: str, table: dict):
    from . import observe

    try:
        return observe.start(run, table["provider"], label=label, options=table.get("options"),
                             duration=table.get("duration"), max_mb=table.get("max_mb"),
                             target={"image": table["process"]} if table.get("process") else None,
                             owner=run.label)
    except observe.ObserveError:
        raise
    except Exception as e:
        raise observe.ObserveError(f"starting observation {label}: {e}") from e


@_action("observe_start", _text, "the label of an [[observe]] table")
@_action("observe_stop", lambda v: v is True or _text(v), "true (every open session) or an [[observe]] label")
@_action("mark", _text, "a text")
def _observe_step(run, spec, steps: Steps, step: dict, capture=None) -> str:
    """observe_start, observe_stop and mark. Whatever goes wrong is desk's (exit 2): a capture
    that could not be made says nothing about the product."""
    from . import observe

    action, _ = describe(step)
    value = step[action]
    try:
        if action == "observe_start":
            s = _observe_start(run, value, steps.observations[value])
            return f"session {s.id} ({s.provider})"
        if action == "mark":
            m = observe.mark(run, value)
            return f"mark {m['seq']} in {', '.join(m['sessions'])}"
        refs = ([s.id for s in observe.listing(run) if s.state in observe.COLLECTABLE] if value is True else [value])
        done, wrong = [], []
        for ref, result in zip(refs, observe.stop_many(run, refs, reason="scenario step") if refs else []):
            if isinstance(result, BaseException):
                wrong.append(f"observation {ref} not stopped: {result}")
                continue
            s, problems = result
            if problems:
                wrong.append(f"observation {s.name()} is not complete: " + "; ".join(problems))
            done.append(f"{s.name()}: " + ", ".join(a["name"] for a in s.artifacts
                                                    if a.get("verified") and a["kind"] != "text"))
        if wrong:
            raise observe.ObserveError("; ".join(wrong))
        return "; ".join(done) or "no session open"
    except observe.ObserveError:
        raise
    except Exception as e:
        raise observe.ObserveError(str(e) or type(e).__name__) from e


def _checked(path: Path, where: str, parse, *args) -> None:
    try:
        parse(*args)
    except DeskError as e:
        raise DeskError(f"{path}: {where}: {e}") from None


def fixed_waits(data: dict) -> list[str]:
    """Steps that wait a fixed time: too short on a busy host, wasted time on an idle one."""
    found = []
    for i, step in enumerate(data.get("step", []), 1):
        if "wait" in step and step["wait"] is not True:
            found.append(f"step {i}: wait = {step['wait']} waits a fixed time; expect what should appear "
                         "(or wait = true for a still screen)")
        for key in ("exec", "root"):
            command = step.get(key)
            if isinstance(command, str) and re.search(r"\bsleep\s+[\d.]", command) and not step.get("until"):
                found.append(f"step {i}: sleep in {key}; until = true (with rc or output) repeats the "
                             "check until it holds")
    return found


def describe(step: dict) -> tuple[str, str]:
    action = next(k for k in step if k in ACTIONS)
    value = step[action]
    if action == "display":
        return action, ", ".join(f"{k}={v}" for k, v in value.items())
    return action, value if isinstance(value, str) else " ".join(map(str, value)) if isinstance(value, list) else ""


def step_label(step: dict) -> str:
    """The step as the output, the timeline and the report name it; a host step with a name keeps
    its command too, since what ran on the host must show."""
    action, arg = describe(step)
    if action == "type":
        # Even scenario check prints this label, before we know whether the field is protected.
        return step.get("name", "type")
    command = f"{action} {arg}".strip()
    if "name" not in step:
        return command
    return f"{step['name']} ({command})" if action == "host" else step["name"]


def _base(path: Path, data: dict) -> Path:
    """Where [build] runs and its artifacts are: `dir`, relative to the scenario file (a project in
    a repository of several), else the top of the scenario's git repository."""
    if "dir" in data.get("build", {}):
        return (path.parent / data["build"]["dir"]).resolve()
    r = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return Path(r.stdout.strip()) if r.returncode == 0 else path.parent


def _build(
    data: dict, repo: Path, skip: bool = False, *, timings: dict | None = None
) -> tuple[list[Path], str]:
    """The artifacts, built first unless `skip` (desk scenario run --no-build); and what the
    report says of the build when it was skipped."""
    build = data.get("build", {})
    if build.get("run") and not skip:
        print(f"build: {build['run']}", flush=True)
        started = time.monotonic()
        if subprocess.run(build["run"], shell=True, cwd=repo).returncode != 0:
            raise DeskError(f"build failed: {build['run']}")
        if timings is not None:
            timings["build_seconds"] = round(time.monotonic() - started, 3)
    files = []
    for pattern in build.get("artifacts", []):
        hits = [Path(p) for p in glob.glob(str(repo / pattern))]
        if not hits:
            raise DeskError(f"no build artifact matches {pattern}"
                            + (" (--no-build: build it, or run without --no-build)" if skip else ""))
        # Builds leave older versions around; the one just built is the newest.
        files.append(max(hits, key=lambda p: p.stat().st_mtime))
    if not (skip and build.get("run")):
        return files, ""
    said = "skipped (--no-build); artifacts: " + (", ".join(
        f"{f.relative_to(repo) if f.is_relative_to(repo) else f} "
        f"({time.strftime('%Y-%m-%d %H:%M', time.localtime(f.stat().st_mtime))})" for f in files) or "none")
    print(f"build: {said}", flush=True)
    return files, said


def _copy_artifacts(run, spec, files: list[Path]) -> None:
    if not files:
        return
    dest = GUEST_IN[spec.family]
    mkdir = (
        f"mkdir -p {dest}"
        if spec.family != "windows"
        else f"New-Item -ItemType Directory -Force {dest} | Out-Null"
    )
    f = files[0]
    try:
        r = guest.ssh_check(run.ssh_port, run.user, spec.cmd(mkdir), f"copying {f.name} to {dest}", timeout=60)
        if r.returncode:
            raise NotDone(
                f"copying {f.name}: could not create {dest} (exit {r.returncode}): {tail(r.stderr.decode(errors='replace'))}"
            )
        for f in files:
            rc = guest.scp(
                run.ssh_port, str(f), f"{run.user}@127.0.0.1:{dest}/{f.name}"
            )
            if rc:
                raise NotDone(
                    f"copying {f.name} to {dest} failed (scp exit {rc})"
                )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise NotDone(f"copying {f.name} to {dest} failed: {e}") from e


def tail(text: str, lines: int = 15, chars: int = 1500) -> str:
    """The end of a command's output, where the cause of a failure usually is."""
    return "\n".join(text.strip().splitlines()[-lines:])[-chars:]


STEP_STREAM_LIMIT = 1 << 20


def _save_output(run, index: int, result) -> str | None:
    if not (result.stdout or result.stderr):
        return None
    folder = run.dir / "step-output"
    folder.mkdir(exist_ok=True)
    # A resumed step gets a new file: older timeline entries still point to their own output.
    with tempfile.NamedTemporaryFile(
        dir=folder, prefix=f"{index}-", suffix=".log", delete=False
    ) as f:
        for label, data in ((b"stdout", result.stdout), (b"stderr", result.stderr)):
            if data:
                f.write(label + b":\n")
                if len(data) > STEP_STREAM_LIMIT:
                    f.write(
                        f"[truncated {len(data) - STEP_STREAM_LIMIT} leading bytes]\n".encode()
                    )
                f.write(data[-STEP_STREAM_LIMIT:])
                if not data.endswith(b"\n"):
                    f.write(b"\n")
    return str(Path(f.name).relative_to(run.dir))


def _shell(run, spec, step: dict, as_root: bool, capture=None) -> str:
    command = step["root" if as_root else "exec"]
    user = spec.root_user if as_root else run.user

    def once(attempt: float) -> tuple[subprocess.CompletedProcess, bool]:
        # Stopped in the guest when its time is up, as `desk exec` does: one that hangs would
        # otherwise go on running there under the steps that follow.
        return guest.ssh_run(
            run.ssh_port,
            user,
            guest.command(spec, [command], limit=attempt),
            capture=True,
            timeout=attempt + 30,
            track_start=spec.family,
        ), False

    return _checked_command(
        step,
        once,
        partial(
            guest.lost, port=run.ssh_port, user=user, what=f"step {command[:60]!r}"
        ),
        capture,
    )


@_action("host", lambda v: isinstance(v, list) and bool(v) and all(_text(x) for x in v),
         "a program and its arguments, [\"program\", \"arg\"] (no shell)",
         {"timeout", "rc", "output", "env", "until", "save"})
def _host(run, spec, steps: Steps, step: dict, capture=None) -> str:
    """A program on the host, as desk's user and without a shell, checked like an exec step; its
    environment names the run, so a host tool (a device emulator, a power switch) can aim at it."""
    argv = step["host"]
    env = {**os.environ, "DESK_RUN": run.id, "DESK_RUN_DIR": str(run.dir), "DESK_SSH_PORT": str(run.ssh_port),
           **{k: str(v) for k, v in step.get("env", {}).items()}}
    last = {}

    def once(attempt: float) -> tuple[subprocess.CompletedProcess, bool]:
        stopped = False
        try:
            r = subprocess.run(argv, capture_output=True, timeout=attempt, env=env, cwd=steps.base)
        except subprocess.TimeoutExpired as e:
            r, stopped = subprocess.CompletedProcess(argv, 124, e.stdout or b"", e.stderr or b""), True
        except OSError as e:
            raise NotDone(f"host step: cannot run {argv[0]}: {e.strerror}") from None
        last["r"] = r
        return r, stopped

    shown = _checked_command(step, once, None, capture)
    out = last["r"].stdout.decode(errors="replace").strip()
    if "save" in step:
        steps.saved[step["save"]] = out[:4096]
    return f"exit {last['r'].returncode}" + (f": {shown}" if shown else "")


def _substituted(step: dict, saved: dict[str, str]) -> dict:
    """The step with each {NAME} replaced by what a host step saved under NAME."""
    def one(v):
        if isinstance(v, str):
            def value(m):
                if m[1] not in saved:
                    raise NotDone(
                        f"{{{m[1]}}} has no value: the host step that saves it did not run here"
                    )
                return saved[m[1]]
            return SAVED.sub(value, v)
        return [one(x) for x in v] if isinstance(v, list) else v
    return {k: one(v) for k, v in step.items()}


def _gui_waited(run, spec, step: dict, argv: list[str], env: dict[str, str], capture=None) -> str:
    """A program in the desktop session, waited for and checked like an exec step (exec --gui --wait):
    what it sees there (the display, UI Automation, the session's environment) SSH does not."""
    spec.need_desktop("a program in the session (gui)")

    def once(attempt: float) -> tuple[subprocess.CompletedProcess, bool]:
        if run.agent_port:
            # The agent stops the program when its time is up.
            reply = winagent.request(run, timeout=attempt + 30, cmd="run", file=argv[0], args=argv[1:] or None,
                                     env=env or None, wait=True, timeout_s=attempt)
            out, err = ((reply.get(k) or "").encode() for k in ("stdout", "stderr"))
            stopped = bool(reply.get("timeout"))
            return subprocess.CompletedProcess([], 124 if stopped else int(reply.get("code", 1)), out, err), stopped
        # systemd stops it (RuntimeMaxSec) when its time is up.
        return guest.ssh_run(
            run.ssh_port,
            run.user,
            guest.remote_command(argv, gui=True, wait=True, env=env, limit=attempt),
            capture=True,
            timeout=attempt + 30,
            track_start=spec.family,
        ), False

    lost = (
        None
        if run.agent_port
        else partial(
            guest.lost, port=run.ssh_port, user=run.user, what=f"step {argv[0][:60]!r}"
        )
    )
    return _checked_command(step, once, lost, capture)


def _checked_command(step: dict, once, lost, capture=None) -> str:
    """Runs a command (`once`, given the seconds it may take; it says whether it was stopped) until it
    gives the step's rc and output, once or (until) every 2 s for the step's time; `lost` tells ssh's
    255 from the command's."""
    # until: the same command every 2 s until it does what the step expects, e.g. a service is up.
    limit = step.get("timeout", 120 if step.get("until") else 600)
    deadline = time.monotonic() + limit
    while True:
        attempt = max(5, deadline - time.monotonic()) if step.get("until") else limit
        start = time.monotonic()
        try:
            r, stopped = once(attempt)
        except subprocess.TimeoutExpired as e:
            # SSH outlived the guest's own limit. Partial output is evidence, not an exit code.
            if capture:
                capture(e)
            raise guest.NoConnection(f"SSH did not return the command's result within {e.timeout:.0f}s") from e
        # Windows ends its lines with \r\n, and an expected output of several lines has \n.
        out, err = (b.decode(errors="replace").replace("\r\n", "\n") for b in (r.stdout, r.stderr))
        problem = None
        if r.returncode != step.get("rc", 0) and (stopped or time.monotonic() - start >= attempt):
            problem = f"still running after {attempt:.0f}s, stopped"
        elif r.returncode != step.get("rc", 0):
            problem = f"exit {r.returncode} (expected {step.get('rc', 0)})"
        elif "output" in step and step["output"] not in out:
            problem = f"output lacks {step['output']!r}"
        if problem is None or not step.get("until") or time.monotonic() + 2 > deadline:
            break
        time.sleep(2)
    if capture:
        capture(r)
    if lost:
        lost(r, allow_disconnect=step.get("rc") == 255)
    if problem is None:
        return out.strip().splitlines()[-1][:120] if out.strip() else ""
    if step.get("until"):
        problem += f" (still, after {limit:.0f}s)"
    shown = [problem]
    if out.strip():
        shown.append("stdout:\n" + tail(out))
    if err.strip():
        shown.append("stderr:\n" + tail(err))
    raise StepFailed("\n".join(shown))


# With a browser machine (browser = IMAGE) these steps go to the guest under test, and the rest (its
# screen, the browser, clicks, keys) to the browser machine.
GUEST_ACTIONS = {"root", "exec", "reboot", "pull", "clock", "disk_add", "disk_rm", "prepare", "offline",
                 "observe_start", "observe_stop", "mark", "usb_add", "usb_rm", "host"}
# A port of the guest under test in an address to open: {guest:80}.
GUEST_PORT = re.compile(r"\{guest:(\d{1,5})\}")


class _Browser:
    """The browser machine as the steps see it (its screen, guest and browser), while what they log,
    events and screenshots, goes into the scenario's run and its one report."""

    def __init__(self, run, owner):
        self._run, self._owner, self.gateway = run, owner, None

    def __getattr__(self, name):
        return getattr(self._run, name)

    def log_event(self, **event) -> None:
        self._owner.log_event(**event)

    def next_shot_path(self, label: str) -> Path:
        return self._owner.next_shot_path(label)


def browser_machine(data: dict):
    """The image of the scenario's browser machine, if it has one: a Linux desktop, whose browser
    desk drives."""
    if not data.get("browser"):
        return None
    spec = load_image(data["browser"])
    spec.need_desktop("the browser machine of a scenario (browser = ...)")
    if spec.family != "linux":
        raise DeskError(f"browser = {spec.name!r}: desk drives the browsers of Linux desktops only")
    return spec


def _guest_url(value: str, run, machine) -> str:
    """{guest:PORT} as the browser reaches that port of the guest under test: a tunnel to the host
    (desk forward), which the browser machine reaches at its gateway (passt maps it to the host); in
    the guest itself, localhost."""
    if machine is None or not GUEST_PORT.search(value):
        return GUEST_PORT.sub(lambda m: f"localhost:{m.group(1)}", value)
    from . import forward

    if machine.gateway is None:
        r = guest.ssh_run(machine.ssh_port, machine.user, "ip -4 route show default", capture=True, timeout=30)
        guest.lost(r, machine.ssh_port, machine.user, "reading the browser machine's gateway")
        found = re.search(r"default via (\S+)", r.stdout.decode(errors="replace"))
        if not found:
            raise NotDone(f"the browser machine {machine.id} has no default route to reach the host through")
        machine.gateway = found.group(1)
    return GUEST_PORT.sub(lambda m: f"{machine.gateway}:{forward.start(run, int(m.group(1)))}", value)


def _pull(run, spec, base: Path, step: dict) -> str:
    """A file of the guest copied to the host for a later scenario to take as an artifact, with the
    SHA-256 the guest computes checked against the copy's."""
    src = step["pull"]
    dest = base / step["to"]
    if step["to"].endswith(("/", "\\")) or dest.is_dir():
        dest = dest / (PureWindowsPath(src) if spec.family == "windows" else PurePosixPath(src)).name
    if spec.family == "windows":
        quoted = src.replace("'", "''")
        script = (f"if (-not (Test-Path -LiteralPath '{quoted}' -PathType Leaf)) {{ exit 3 }}; "
                  f"(Get-FileHash -Algorithm SHA256 -LiteralPath '{quoted}').Hash.ToLower()")
    else:
        script = f"test -f {shlex.quote(src)} || exit 3; sha256sum < {shlex.quote(src)}"
    r = guest.ssh_run(run.ssh_port, run.user, guest.command(spec, [script], limit=600), capture=True, timeout=630)
    guest.lost(r, run.ssh_port, run.user, f"step pull {src[:60]!r}")
    if r.returncode == 3:
        raise StepFailed(f"no file {src} in the guest")
    said = r.stdout.decode(errors="replace").split()
    if r.returncode != 0 or not said or not re.fullmatch(r"[0-9a-f]{64}", said[0]):
        why = r.stderr.decode(errors="replace").strip()[-300:]
        raise NotDone(f"the guest did not give the SHA-256 of {src}: {why or f'exit {r.returncode}'}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    rc = guest.scp(run.ssh_port, f"{run.user}@127.0.0.1:{src}", str(dest), timeout=step.get("timeout", 600))
    if rc != 0:
        raise NotDone(f"copying {src} to {dest} " + ("ran out of time" if rc == 124 else f"failed (scp exit {rc})"))
    digest = hashlib.sha256()
    with dest.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    if digest.hexdigest() != said[0]:
        raise NotDone(f"{dest} has SHA-256 {digest.hexdigest()}, the guest's {src} {said[0]}")
    size = dest.stat().st_size
    run.log_event(pulled=str(dest), bytes=size, sha256=said[0])
    return f"{dest} ({size} bytes, sha256 {said[0]})"


def _find(step: dict) -> dict:
    """How a step that takes an element's name finds it, as click does."""
    return {"role": step.get("role"), "exact": step.get("exact", True), "timeout": step.get("timeout", 60),
            "window": step.get("window")}


@_action("root", _text, "a text", {"timeout", "output", "rc", "until"})
@_action("exec", _text, "a text", {"timeout", "output", "rc", "until"})
def _command(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return _shell(run, spec, step, "root" in step, capture)


@_action("gui", _texts, "a command line or a list of arguments", {"env", "rc", "output", "timeout", "until"})
def _gui(run, spec, steps: Steps, step: dict, capture=None) -> str | None:
    value = step["gui"]
    if isinstance(value, list):
        argv = value
    else:
        argv = split_windows(value) if spec.family == "windows" else shlex.split(value)
    env = {k: str(v) for k, v in step.get("env", {}).items()}
    if {"rc", "output"} & set(step):
        return _gui_waited(run, spec, step, argv, env, capture)
    steps.gui(*argv, env=env)
    return None


@_action("focus", _text, "a text")
def _focus(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return steps.focus(step["focus"])


@_action("click", lambda v: _text(v) or _pixels(v, 2), "a name, or [x, y] in screen pixels",
         {"role", "exact", "timeout", "button", "window", "double"})
def _click(run, spec, steps: Steps, step: dict, capture=None) -> None:
    value = step["click"]
    if isinstance(value, list):
        steps.pointer("click", value, step.get("button", "left"), 2 if step.get("double") else 1)
    else:
        steps.click(value, step.get("role"), step.get("exact", True), step.get("timeout") or 60,
                    step.get("button", "left"), step.get("window"), 2 if step.get("double") else 1)


# By name; a point [x, y] takes none of these options (load says so), press takes button either way.
@_action("move", lambda v: _text(v) or _pixels(v, 2), "an element's name, or [x, y] in screen pixels",
         {"role", "exact", "timeout", "window"})
@_action("drag", lambda v: _pixels(v, 4) or (isinstance(v, list) and len(v) == 2 and all(_text(x) for x in v)),
         "[x1, y1, x2, y2] in screen pixels or [\"from name\", \"to name\"]", {"role", "exact", "timeout", "window"})
@_action("scroll", lambda v: _pixels(v[:2], 2) and len(v) == 3 and _number(v[2]) and isinstance(v[2], int)
         and v[2] != 0 if isinstance(v, list) else False, "[x, y, notches] (positive: down)")
def _pointer(run, spec, steps: Steps, step: dict, capture=None) -> None:
    action, _ = describe(step)
    steps.pointer(action, step[action], **_find(step))


@_action("press", lambda v: _text(v) or _pixels(v, 2), "an element's name, or [x, y] in screen pixels",
         {"role", "exact", "timeout", "window", "button"})
def _press(run, spec, steps: Steps, step: dict, capture=None) -> None:
    steps.press(step["press"], step.get("button", "left"), **_find(step))


@_action("release", lambda v: v is True or _text(v) or _pixels(v, 2),
         "true (where the pointer is), an element's name or [x, y]", {"role", "exact", "timeout", "window"})
def _release(run, spec, steps: Steps, step: dict, capture=None) -> None:
    steps.release(step["release"], **_find(step))


@_action("win", _text, "what follows desk win, e.g. \"taskbar --align left\"")
def _win(run, spec, steps: Steps, step: dict, capture=None) -> str:
    from . import winsettings

    return winsettings.apply(run, spec, winsettings.parse(split_windows(step["win"])))


@_action("offline", lambda v: isinstance(v, bool) or (isinstance(v, list) and bool(v) and all(
    isinstance(p, int) and not isinstance(p, bool) and 0 < p < 65536 for p in v)),
         "true (every outgoing connection but DNS refused), a list of ports ([443]) or false")
def _offline(run, spec, steps: Steps, step: dict, capture=None) -> str:
    from . import offline

    value = step["offline"]
    return offline.off(run, spec) if value is False else offline.on(run, spec, None if value is True else value)


@_action("pull", _text, "a file in the guest", {"to", "timeout"})
def _pull_step(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return _pull(run, spec, steps.base, step)


@_action("set_text", _text, "a text", {"text", "role", "exact", "timeout", "window"})
def _set_text(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return steps.set_text(step["set_text"], step["text"], step.get("role"), step.get("exact", True),
                          step.get("timeout") or 60, step.get("window"))


@_action("type", _text, "a text", {"anywhere"})
def _type(run, spec, steps: Steps, step: dict, capture=None) -> str:
    """Return a reason when the text could not be read, empty only on a matching readback."""
    value, anywhere = step["type"], step.get("anywhere", False)
    protected = steps.type(value, anywhere=anywhere)
    if anywhere:
        return "anywhere = true skips the field check (e.g. page shortcuts)"
    if spec.family != "linux":
        return f"no field readback on {spec.family}"
    if not spec.desktop:
        return "a text console has no readable focused field"
    if protected:
        return "the typing target was a password field"
    time.sleep(0.25)
    return a11y.check_typed_text(run, value)


@_action("key", _texts, "a key combo or a list of them")
def _key(run, spec, steps: Steps, step: dict, capture=None) -> None:
    value = step["key"]
    steps.key(*([value] if isinstance(value, str) else value))


@_action("expect", _text, "a text", {"role", "exact", "timeout", "window", "state", "visible", "confirms_type"})
def _expect(run, spec, steps: Steps, step: dict, capture=None) -> str:
    states = step.get("state")
    node = steps.wait_for(step["expect"], step.get("role"), step.get("exact", False), step.get("timeout") or 30,
                          step.get("window"), [states] if isinstance(states, str) else states)
    if step.get("visible"):
        target = a11y.ref_spec(node)
        x, y = a11y.ensure_visible(run, target)
        return f"{a11y.called(target)} visible at ({x},{y})"
    return a11y.format_node(node, indent=False)


@_action("expect_absent", _text, "a text", {"role", "exact", "timeout", "window"})
def _expect_absent(run, spec, steps: Steps, step: dict, capture=None) -> None:
    # Absent while the page is still loading proves nothing; at least let the screen settle.
    steps.settle()
    steps.wait_gone(step["expect_absent"], step.get("role"), step.get("exact", False), step.get("timeout") or 30,
                    step.get("window"))


@_action("shot", _text, "a text")
def _shot(run, spec, steps: Steps, step: dict, capture=None) -> str:
    png, _ = display.wait_stable(run.dom(), timeout=3)
    path = run.next_shot_path(step["shot"])
    path.write_bytes(png)
    return str(path)


@_action("reboot", lambda v: v is True or _text(v), "true or the command that reboots", {"timeout"})
def _reboot(run, spec, steps: Steps, step: dict, capture=None) -> str:
    # true: an ordinary reboot; a string: the command that reboots (dnf offline reboot -y).
    value = step["reboot"]
    took, _ = guest.reboot(run.ssh_port, spec, timeout=step.get("timeout") or 300,
                           command=value if isinstance(value, str) else None)
    if run.clock_offset:
        clock.apply(run)
    if spec.family != "windows":
        _copy_artifacts(run, spec, steps.artifacts)
    return f"back in {took:.0f}s"


@_action("prepare", lambda v: v is True or _text(v), "true or the name of a prepare step")
def _prepare(run, spec, steps: Steps, step: dict, capture=None) -> str:
    from .steps import run_prepare

    hook = "prepare" if step["prepare"] is True else step["prepare"]
    run_prepare(spec, run, hook)
    return f"{hook} done"


@_action("open", lambda v: _text(v) and browser.address(v), "a path on the site shown (/system) or a whole address",
         {"timeout", "browser"})
def _open(run, spec, steps: Steps, step: dict, capture=None) -> str:
    # A page that did not load fails the step; one the site sent elsewhere (a login) says so.
    shown, asked = browser.open_url(run, step["open"], timeout=step.get("timeout") or 30, browser=step.get("browser"))
    return shown if browser.under(shown, asked) else f"{shown} (opened {asked})"


@_action("display", lambda v: isinstance(v, dict), "a table of monitor settings")
def _display(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return monitors.apply(run, spec, **_display_options(step["display"]))


@_action("viewport", lambda v: isinstance(v, str) and (v == "reset" or re.fullmatch(r"[1-9]\d*x[1-9]\d*", v)),
         "WIDTHxHEIGHT (390x700) or reset", {"browser"})
def _viewport(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return browser.viewport(run, step["viewport"], browser=step.get("browser"))


@_action("disk_add", _text, "a text")
def _disk_add(run, spec, steps: Steps, step: dict, capture=None) -> str:
    return f"disk {disks.add(run, *disks.parse(step['disk_add']))} plugged in"


@_action("usb_add", lambda v: _text(v) and usb.is_query(v), f"a USB device, {usb.QUERY}", {"timeout", "at", "hubs"})
def _usb_add(run, spec, steps: Steps, step: dict, capture=None) -> str:
    # A device that is still coming back (re-enumerating, a reset) gets the step's timeout.
    value, timeout = step["usb_add"], step.get("timeout")
    usb.wait_present(value, 10 if timeout is None else timeout)
    d = usb.add(run, value, at=step.get("at"), hub_options=step.get("hubs"))
    return (f"USB device {d['id']} {d['name']} ({d['bus']}.{d['dev']}) handed to the guest"
            + (f" at port path {d['at']}" if d.get("at") else ""))


@_action("usb_rm", lambda v: _text(v) and (usb.is_query(v) or hubs.AT.fullmatch(v) is not None),
         f"a USB device, {usb.QUERY}, or at:PORTPATH")
def _usb_rm(run, spec, steps: Steps, step: dict, capture=None) -> str:
    d = usb.remove(run, step["usb_rm"])
    if d.get("tree"):
        return f"{d['id']} removed" + (f", with {', '.join(d['below'])} below it" if d.get("below") else "")
    return f"USB device {d['id']} ({d['bus']}.{d['dev']}) back with the host"


@_action("disk_rm", _text, "a text", {"timeout"})
def _disk_rm(run, spec, steps: Steps, step: dict, capture=None) -> str:
    value = step["disk_rm"]
    disks.remove(run, value, timeout=step.get("timeout") or 30)
    return f"disk {value} unplugged"


@_action("console_errors", lambda v: v == "reset" or (isinstance(v, int) and not isinstance(v, bool) and v >= 0),
         "a count, e.g. 0, or \"reset\" (the count starts here)")
def _console_errors(run, spec, steps: Steps, step: dict, capture=None) -> str:
    # New errors in the web console since the scenario started or the previous check.
    value = step["console_errors"]
    lines = browser.console(run)
    found, unknown = browser.errors(lines), browser.unlevelled(lines)
    new, steps.console_seen = found[steps.console_seen:], len(found)
    maybe, steps.console_unlevelled = unknown[steps.console_unlevelled:], len(unknown)
    if value == "reset":
        # Left out, not hidden: the step says how many and which.
        left = new + maybe
        return f"{len(left)} console messages before this point left out" + (
            ": " + " | ".join(left[:3])[:300] if left else "")
    if len(new) > value:
        raise StepFailed(f"{len(new)} console errors (at most {value}): " + " | ".join(new[:3])[:300])
    if maybe:
        raise browser.Unchecked(f"{len(new)} console errors and {browser.unlevelled_note(len(maybe))}: "
                                + " | ".join(maybe[:3])[:300])
    return f"{len(new)} console errors"


@_action("clock", _text, "a text", {"step", "timeout"})
def _clock(run, spec, steps: Steps, step: dict, capture=None) -> str:
    value = step["clock"]
    if value == "reset":
        clock.reset(run)
    elif step.get("step"):
        ran = [u for _, started in clock.advance(run, value, step["step"], timeout=step.get("timeout") or 600)
               for u in started]
        return f"{clock.describe(run)}; started: {', '.join(ran) or 'nothing'}"[:300]
    else:
        clock.set_time(run, value)
    return clock.describe(run)


@_action("wait", lambda v: v is True or (_number(v) and v > 0), "true (until the screen is still) or seconds",
         {"timeout"})
def _wait(run, spec, steps: Steps, step: dict, capture=None) -> None:
    if step["wait"] is True:
        steps.settle(step.get("timeout") or 10)
    else:
        time.sleep(float(step["wait"]))


# Exactly one per step; the value is the action's argument. Taken here, after the last declaration.
ACTIONS = set(DECLARED)


def _step(run, spec, steps: Steps, step: dict, capture=None) -> str:
    action, _ = describe(step)
    said = DECLARED[action].does(run, spec, steps, step, capture)
    return "" if said is None else said


def _event(run, *, diagnostic: bool = False, **event) -> None:
    """A missing event stops a check, but must not replace a failure already seen."""
    try:
        run.log_event(**event)
    except OSError as e:
        why = f"run {run.id}: incomplete report; could not write log.jsonl: {e}"
        if not diagnostic:
            raise NotDone(why) from e
        print(f"[desk] warning: {why}", file=sys.stderr)


def _start_attempt(run, path: Path, data: dict, **fields) -> str:
    """Fingerprint the parsed setup and each successive prefix, before substitutions."""
    setup = {key: value for key, value in data.items() if key != "step"}
    digest = hashlib.sha256(json.dumps(setup, sort_keys=True).encode())
    prefixes = []
    for step in data.get("step", []):
        digest.update(json.dumps(step, sort_keys=True).encode())
        prefixes.append(digest.hexdigest())
    attempt = uuid.uuid4().hex
    _event(
        run,
        scenario=str(path.resolve()),
        browser_image=data.get("browser"),
        steps=len(prefixes),
        attempt=attempt,
        version=digest.hexdigest(),
        prefixes=prefixes,
        **fields,
    )
    return attempt


@dataclass
class _Setup:
    attempt: str
    stage: str = "setup"


@contextmanager
def _setup(run, path: Path, data: dict, **fields):
    setup = _Setup(_start_attempt(run, path, data, setup_expected=True, **fields))
    started = time.monotonic()
    status = "not_checked"
    failure = {}
    try:
        yield setup
        status = "ready"
    except KeyboardInterrupt:
        status = "interrupted"
        raise
    except (DeskError, OSError, subprocess.TimeoutExpired, libvirt.libvirtError) as e:
        failure = dict(setup_stage=setup.stage, detail=str(e))
        raise DeskError(f"setup ({setup.stage}): {e}") from e
    finally:
        _event(
            run,
            diagnostic=status != "ready",
            attempt=setup.attempt,
            setup=status,
            setup_seconds=round(time.monotonic() - started, 3),
            **failure,
        )


def run_scenario(path: Path, keep: bool = False, image: str | None = None, no_build: bool = False,
                 result: dict | None = None) -> bool:
    """One run of the scenario; whether all steps passed. `result`, when given, is filled as the run
    goes with what a repeat needs: "built" once [build] is done, "run" (its id) and "cold" once it is
    up, and "steps" (what _run_steps appends)."""
    result = {} if result is None else result
    data = load(path)
    spec = load_image(image or data["image"])
    check_displays(data, spec)
    data = for_image(data, spec.name)
    _some_step_for(data, spec.name)
    check_observations(data, spec)
    bspec = browser_machine(data)
    _warn(data)
    base = _base(path, data)
    if data.get("usbvfiod"):
        # Before the build: a scenario that needs the controller should not build its product to learn it is missing.
        usbvfiod.check()
    build: dict = {}
    artifacts, built = _build(data, base, skip=no_build, timings=build)
    if built:
        build["build"] = built
    result["built"] = True
    agent, _ = runs.agent_process()
    try:
        run = runs.up(
            spec,
            label=f"scenario {base.name}/{path.name}"
            + (f" ({agent})" if agent else ""),
            displays=data.get("displays", 1),
            usbvfiod=bool(data.get("usbvfiod")),
            source="scenario",
        )
    except (NotDone, OSError, subprocess.SubprocessError, libvirt.libvirtError) as e:
        raise DeskError(f"VM did not start; no scenario report: {e}") from e
    print(f"run {run.id} ({spec.name})", flush=True)
    result.update(run=run.id, cold=run.domain == f"desk-{run.id}", steps=[])
    ok, brun = None, None
    try:
        with _setup(
            run, path, data, start="cold" if result["cold"] else "warm", **build
        ) as setup:
            if data.get("displays", 1) > 1:
                setup.stage = "displays"
                monitors.arrange(run)
            if bspec:
                setup.stage = "browser"
                brun = runs.up(
                    bspec,
                    label=f"scenario {base.name}/{path.name}: browser for {run.id}",
                    source="browser",
                )
                run.log_event(
                    attempt=setup.attempt, browser_run=brun.id, browser_startup=evidence.startup(brun)
                )
                print(f"browser run {brun.id} ({bspec.name})", flush=True)
            if data.get("record"):
                setup.stage = "recording"
                record.start(run)
            setup.stage = "artifact_copy"
            _copy_artifacts(run, spec, artifacts)
            if artifacts and spec.family != "windows":
                setup.stage = "artifact_manifest"
                # --from must restore the same files even if a newer one now matches a glob.
                (run.dir / "artifacts.json").write_text(
                    json.dumps([str(f.absolute()) for f in artifacts])
                )
            for d in data.get("disks", []):
                setup.stage = "disk"
                disks.add(run, *disks.parse(d))
            for device in data.get("usb", []):
                setup.stage = "usb"
                usb.add(run, device)
            # The run's end (evidence.finish) stops and collects whatever is still open, failure or not.
            setup.stage = "observations"
            _observe_before(run, path, data)
        ok = _run_steps(run, runs.spec_for(run), data, attempt=setup.attempt, observed=observations(path, data), base=base,
                        machine=_Browser(brun, run) if brun else None, outcomes=result["steps"], artifacts=artifacts)
    finally:
        # A browser teardown failure must not skip the scenario machine's teardown.
        problem = None
        for machine in (brun, run):
            if machine is None:
                continue
            try:
                report, videos = evidence.finish(
                    machine,
                    keep=keep,
                    running=keep,
                    stopped=True,
                    report=machine is run,
                )
            except (DeskError, OSError, libvirt.libvirtError) as e:
                problem = f"run {machine.id}: incomplete report or teardown: {e}"
                print(f"[desk] warning: {problem}", file=sys.stderr)
                continue
            if report:
                print(f"report: {report / 'report.md'}")
            for v in videos:
                print(f"video: {v}")
        if problem and ok:
            raise DeskError(problem)
    print("scenario passed" if ok else "scenario FAILED")
    if keep and run.live_domain() is not None:
        print(f"run {run.id} left running: desk -r {run.id} COMMAND; desk down {run.id} when done; "
              f"desk -r {run.id} scenario run FILE --from N goes on in it")
        if brun:
            print(f"its browser machine {brun.id} too: desk down {brun.id} when done")
    return ok


def _summary(row: dict) -> str:
    """Keep the reason even for a step that failed in every run."""
    steps = row.get("steps", [])
    if "why" in row:
        where = next(
            (f"step {s['step']}: " for s in steps if s["outcome"] == "not_checked"), ""
        )
        return f"NOT CHECKED: {where}{row['why']}"
    if row["ok"]:
        return "passed"
    failures = []
    for step in steps:
        if step["outcome"] == "failed":
            reason = step["detail"].partition("\n")[0]
            failures.append(f"step {step['step']}: {reason}")
    return "FAILED" + (" at " + "; ".join(failures) if failures else "")


def run_all(path: Path, keep: bool = False, no_build: bool = False) -> int:
    """The scenario on its image and then on each of `images`, one after the other (desk up waits for
    room on the host anyway, and the output of several would interleave). The exit code: 1 when any
    image failed a step, a finding even if others could not be checked; else 2 when desk could not
    run or finish one; 0 only when every image passed."""
    data = load(path)
    images = [data["image"], *data.get("images", [])]
    results: dict[str, dict] = {}
    for name in images:
        print(f"== {name}", flush=True)
        row: dict = {}
        try:
            row["ok"] = run_scenario(
                path, keep=keep, image=name, no_build=no_build, result=row
            )
        except DeskError as e:
            print(f"desk: {e}", flush=True)
            row["why"] = str(e)
        results[name] = row
    width = max(map(len, images))
    print(f"scenario {path.name} on {len(images)} images:")
    for name, row in results.items():
        print(f"  {name:<{width}}  {_summary(row)}")
    if any(row.get("ok") is False for row in results.values()):
        return 1
    unchecked = [name for name, row in results.items() if "why" in row]
    if unchecked:
        print(f"desk: not checked on {', '.join(unchecked)}: see above for why", file=sys.stderr)
        return 2
    return 0


def run_repeat(path: Path, times: int, image: str | None = None, no_build: bool = False) -> int:
    """The scenario `times` times, each in a new run and one after the other, to find the steps that
    pass in one run and fail in another. [build] runs in the first only; the others take its
    artifacts as they are. A run desk could not finish says nothing about any step: it is not
    counted. The exit code: 1 when any counted run failed a step, a finding even if other runs could
    not be checked; else 2 when a run was not checked; 0 only when all passed."""
    rows: list[dict] = []
    for k in range(1, times + 1):
        print(f"== run {k} of {times}", flush=True)
        row: dict = {}
        try:
            row["ok"] = run_scenario(path, image=image, no_build=no_build or k > 1, result=row)
        except DeskError as e:
            if k == 1 and not row.get("built"):
                raise  # nothing was built: every other run would stop at the same place
            print(f"desk: {e}", flush=True)
            row["why"] = str(e)
        rows.append(row)
    counted = [r for r in rows if "ok" in r]
    width = max(len(r.get("run", "-")) for r in rows)
    print(f"scenario {path.name} {times} times:")
    for k, r in enumerate(rows, 1):
        start = "-" if "cold" not in r else "cold" if r["cold"] else "warm"
        print(f"  run {k}  {r.get('run', '-'):<{width}}  {start:<4}  {_summary(r)}")
    if counted:
        _repeat_steps(counted)
    print(f"{len(counted)} of {times} runs counted, {times - len(counted)} not checked")
    if any(not r["ok"] for r in counted):
        return 1
    if len(counted) < times:
        print(f"desk: only {len(counted)} of {times} runs were counted: see above for why", file=sys.stderr)
        return 2
    return 0


def _repeat_steps(counted: list[dict]) -> None:
    """What run_repeat says of each step over the runs that were counted; nothing to say of none."""
    labels: dict[int, str] = {}
    ran: dict[int, list[tuple[str, bool, str, float]]] = {}
    for r in counted:
        for step in r["steps"]:
            i = step["step"]
            labels[i] = step["action"]
            if step["outcome"] in ("passed", "failed"):
                ran.setdefault(i, []).append(
                    (r["run"], step["ok"], step["detail"], step["seconds"])
                )
    print("steps:")
    for i in sorted(labels):
        got = ran.get(i, [])
        said = f"passed {sum(p for _, p, _, _ in got)} of {len(got)}" if got else "skipped"
        if len(got) > 1:
            said += f", {min(s for *_, s in got):.1f}s to {max(s for *_, s in got):.1f}s"
        print(f"  {i:>2}. {labels[i][:60]:<60} {said}")
    mixed = [i for i in sorted(ran) if 0 < sum(p for _, p, _, _ in ran[i]) < len(ran[i])]
    print("steps that both passed and failed:" if mixed else "no step both passed and failed")
    for i in mixed:
        print(f"  {i:>2}. {labels[i][:60]:<60} passed {sum(p for _, p, _, _ in ran[i])} of {len(ran[i])}")
        failures: dict[str, list[str]] = {}
        for run_id, passed, detail, _ in ran[i]:
            if not passed:
                failures.setdefault((detail.splitlines() or [""])[0][:100], []).append(run_id)
        for head, ids in failures.items():
            print(f"        {head}  (run {', '.join(ids)})")


def continue_scenario(path: Path, run, first: int, image: str | None = None) -> bool:
    """Steps `first`.. of the file in a run that is already there (left by --keep): no build, no
    new run. While a scenario is being written, a fixed step is tried again without the ones before
    it; the run stays, and its report (desk down) keeps only a matching prefix."""
    data = load(path)
    spec = load_image(image or data["image"])
    check_observations(data, spec)
    if run.image != spec.name:
        raise DeskError(f"run {run.id} is of {run.image}, the scenario of {spec.name}")
    total = len(data.get("step", []))
    if not 1 <= first <= total:
        raise DeskError(f"--from {first}: the scenario has steps 1 to {total}")
    _some_step_for(data, spec.name, first)
    _warn(data)
    data = for_image(data, spec.name)
    bspec = browser_machine(data)
    pair = (
        evidence.resume_browser(run, path, bspec.name) if bspec else nullcontext(None)
    )
    with pair as kept:
        machine = None
        with _setup(run, path, data, first=first) as setup:
            if kept:
                brun, start = kept
                run.log_event(
                    attempt=setup.attempt, browser_run=brun.id, browser_startup=start
                )
                print(f"browser run {brun.id} ({brun.image})", flush=True)
                machine = _Browser(brun, run)
            if first == 1:
                setup.stage = "observations"
                _observe_before(run, path, data)
            setup.stage = "artifact_manifest"
            manifest = run.dir / "artifacts.json"
            artifacts = (
                [Path(p) for p in json.loads(manifest.read_text())]
                if manifest.is_file()
                else []
            )
        ok = _run_steps(
            run,
            runs.spec_for(run),
            data,
            first,
            attempt=setup.attempt,
            observed=observations(path, data),
            base=_base(path, data),
            machine=machine,
            artifacts=artifacts,
        )
    print(f"steps {first}-{total} passed" if ok else "scenario FAILED")
    print(f"run {run.id} still running: desk down {run.id} writes the report")
    return ok


def _observe_before(run, path: Path, data: dict) -> None:
    """The [[observe]] sessions that start before the first step, so they see the product from its start."""
    for label, table in observations(path, data).items():
        if table.get("start", "before") == "before":
            s = _observe_start(run, label, table)
            print(f"observing: {label} (session {s.id}, {s.provider})", flush=True)


def _warn(data: dict) -> None:
    for w in fixed_waits(data):
        print(f"warning: {w}", flush=True)


def _run_steps(run, spec, data: dict, first: int = 1, observed: dict | None = None,
               base: Path | None = None, machine: _Browser | None = None,
               outcomes: list | None = None, artifacts: list[Path] | None = None, attempt: str = "") -> bool:
    """Steps `first`.. in order, stopping at the first failure that is not soft; whether all passed.
    With a browser machine, the steps that are not GUEST_ACTIONS go to it. The summary and the
    log get the same step events."""
    from .observe import ObserveError

    ok = True
    outcomes = [] if outcomes is None else outcomes
    steps = Steps(spec, run)
    steps.observations = observed or {}
    steps.base = base or Path.cwd()  # where pull's `to` is, as [build]'s artifacts are
    steps.artifacts = artifacts or []
    steps.saved = {}  # what host steps kept with save
    unconfirmed: set[int] = set()  # only keys sent in this attempt
    on_browser = None
    if machine is not None:
        on_browser = (machine, runs.spec_for(machine._run))
        on_browser += (Steps(on_browser[1], machine),)

    def log(**event):
        outcomes.append(event)
        _event(run, diagnostic=event.get("ok") is False, attempt=attempt, **event)

    def capture(index, files, result):
        try:
            path = _save_output(run, index, result)
        except OSError as e:
            files["output_error"] = str(e)
            return
        if path:
            files["output_file"] = path

    try:
        for i, step in enumerate(data.get("step", []), 1):
            if i < first:
                continue
            action, arg = describe(step)
            label = step_label(step)
            if "only" in step and not is_for(step, spec.name):
                # Logged and shown, never counted as passed.
                why = f"only on {', '.join(step['only'])}"
                log(step=i, action=label, kind=action, outcome="skipped", skipped=why)
                print(f"SKIP  {i:>2}. {label[:60]:<60}         {why}", flush=True)
                continue
            t0 = time.monotonic()
            unchecked = None
            extra = {}

            target, tspec, tsteps = on_browser if on_browser and action not in GUEST_ACTIONS else (run, spec, steps)
            try:
                step = _substituted(step, steps.saved)
                if action in ("type", "expect") and not step[action]:
                    raise NotDone(
                        f"{action} needs non-empty text after substitution; check the saved value"
                    )
                if action == "open":
                    step = {**step, "open": _guest_url(step["open"], run, machine)}
                detail = _step(target, tspec, tsteps, step, partial(capture, i, extra))
                if action == "type":
                    if detail:
                        unconfirmed.add(i)
                        extra.update(typing="unconfirmed", typing_reason=detail)
                        detail = f"text unconfirmed: {detail}"
                    else:
                        extra["typing"] = "readback"
                        detail = "text confirmed by field readback"
                elif action == "expect" and step.get("confirms_type") in unconfirmed:
                    source = step["confirms_type"]
                    unconfirmed.remove(source)
                    extra.update(typing="indirect", confirms_type=source)
                    detail = f"indirectly confirms type step {source}: {detail}"
                if action == "shot":
                    run.log_event(attempt=attempt, shot_step=i, shot=detail)
                passed = True
            except KeyboardInterrupt:
                # Not a result: --from must not be able to retain this step.
                run.log_event(
                    attempt=attempt,
                    step=i,
                    kind=action,
                    outcome="interrupted",
                    seconds=round(time.monotonic() - t0, 1),
                )
                raise
            except (StepFailed, DeskError, subprocess.TimeoutExpired, OSError, libvirt.libvirtError) as e:
                detail, passed = str(e), False
                if isinstance(e, a11y.TextMismatch):
                    extra["typing"] = "mismatch"
                # Without the guest no step says anything about the product: desk's failure (exit 2).
                if isinstance(e, guest.NoConnection):
                    extra.update(guest_unavailable=True, reason=e.reason)
                    unchecked = guest.NoConnection(
                        f"{e}; {runs.host_state(target)}", e.reason
                    )
                    detail = str(unchecked)
                elif isinstance(e, (winagent.AgentGone, winagent.AgentBusy)):
                    extra.update(
                        guest_unavailable=True,
                        reason="agent_busy"
                        if isinstance(e, winagent.AgentBusy)
                        else "agent_gone",
                    )
                    unchecked = e
                elif isinstance(e, (browser.Unchecked, ObserveError, NotDone)):
                    unchecked = e
                elif isinstance(
                    e, (subprocess.TimeoutExpired, OSError, libvirt.libvirtError)
                ) or action in ("shot", "display", "disk_add"):
                    unchecked = NotDone(detail)
            seconds = round(time.monotonic() - t0, 1)
            outcome = "passed" if passed else "not_checked" if unchecked else "failed"
            log(step=i, action=label, kind=action, outcome=outcome, ok=passed, detail=detail, seconds=seconds, **extra)
            head, *rest = detail.splitlines() or [""]
            mark = "PASS" if passed else "NOT CHECKED" if unchecked else "FAIL"
            print(
                f"{mark}  {i:>2}. {label[:60]:<60} {seconds:5.1f}s  {head[:100]}",
                flush=True,
            )
            if not passed and rest:
                # A command's error is usually at the end of its output.
                print("\n".join(f"        {line}" for line in rest), flush=True)
            if not passed:
                ok = False
                try:
                    shot = run.next_shot_path(f"failed-step-{i}")
                    shot.write_bytes(display.screenshot(target.dom()))
                except Exception as e:  # noqa: BLE001 - a screenshot must not replace the step's result
                    _event(
                        run,
                        diagnostic=True,
                        attempt=attempt,
                        shot_step=i,
                        shot_error=str(e) or type(e).__name__,
                    )
                else:
                    _event(
                        run,
                        diagnostic=True,
                        attempt=attempt,
                        shot_step=i,
                        shot=str(shot),
                    )
                if unchecked:
                    raise unchecked
                # soft: an independent check whose failure should not hide the ones after it.
                if not step.get("soft"):
                    break
    except KeyboardInterrupt:
        run.log_event(attempt=attempt, interrupted=True)
        raise
    finally:
        for each in (steps, on_browser[2] if on_browser else None):
            if each is None or not each.held:
                continue
            # A button left down would turn every later pointer move in the guest into a drag.
            held = each.held
            try:
                each.release()
                print(f"[desk] the {held} mouse button, held since a press step, was let go", flush=True)
            except DeskError as e:
                print(f"[desk] warning: the mouse button held since a press step could not be let go: {e}",
                      flush=True)
    return ok

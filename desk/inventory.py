"""Public, read-only view of host images. Never forward settings, command output or error text."""

import fcntl
import hashlib
import json
import math
import re
import stat
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from . import config, images, maintain, virt
from .config import ImageSpec


def _definition(spec: ImageSpec) -> tuple[dict, list[dict]]:
    """The source image's own settings before layering, and its blocks in order."""
    name = spec.name
    if (
        spec.derived_from != config.derived_from(name)
        or spec.base_version
        or spec.warm_version
    ):
        raise ValueError("unexpected build or source in definition")
    seen = set()
    while source := config.derived_from(name):
        if source in seen:
            raise ValueError("circular definition")
        seen.add(source)
        name = source
    data = config.read_image(name)
    if spec.base and spec.base != config.image_name(
        data["distro"], data["desktop"], []
    ):
        raise ValueError("unexpected install owner")
    blocks = [("distros", data["distro"])]
    if data["desktop"]:
        blocks.append(("desktops", data["desktop"]))
    blocks.extend(("addons", a) for a in data["addons"])
    return data, [
        {
            "kind": kind[:-1],
            "name": block,
            "origin": "host"
            if config.blocks(kind)[block].is_relative_to(config.CONFIG_DIR)
            else "shipped",
        }
        for kind, block in blocks
    ]


def _allocated(directory: Path) -> int:
    total = 0
    for path in directory.iterdir():
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            total += _allocated(path)
        elif stat.S_ISREG(info.st_mode):
            total += info.st_blocks * 512
    return total


def _build_id(name: str, path: Path) -> str:
    if not re.fullmatch(re.escape(name) + r"\.\d{8}-\d{6}", path.name):
        raise ValueError("invalid build ID")
    return path.name


def _current(link: Path) -> Path | None:
    build = images.current(link)
    if build is None:
        if link.is_symlink() or link.exists():
            raise ValueError("not a current build")
    elif build.parent != link.parent.resolve():
        raise ValueError("wrong build")
    else:
        _build_id(link.name, build)
    return build


def _number(value) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("invalid number")
    return value


def _build(name: str, path: Path | None, meta: dict) -> dict | None:
    if not path:
        return None
    disk = path / "disk.qcow2"
    if (
        meta["image"] != name
        or not disk.is_file()
        or not (path / "VARS.qcow2").is_file()
    ):
        raise ValueError("incomplete or mismatched build")
    return {
        "id": path.name,
        "created": _number(meta["created"]),
        "disk": str(disk),
        "allocated_bytes": _allocated(path),
    }


def _outcome(record: dict) -> dict:
    if record["ok"] is not None and type(record["ok"]) is not bool:
        raise ValueError("invalid outcome")
    return {
        "at": _number(record["t"]),
        "result": {True: "passed", False: "failed", None: "skipped"}[record["ok"]],
    }


def _checks(status: dict, base: Path | None, warm: Path | None, usable: bool) -> dict:
    latest = status.get("selftest")
    attempt = status.get("maintain")
    result = None
    if latest:
        passed, total = latest["passed"], latest["total"]
        if (
            type(passed) is not int
            or type(total) is not int
            or not 0 <= passed <= total
            or not total
            or latest["ok"] is not (passed == total)
        ):
            raise ValueError("inconsistent selftest")
        # Older warm tests named only the warm build. Its metadata must bind it to this base.
        matches = bool(base and latest.get("base") == str(base))
        if warm:
            matches = (
                usable
                and latest.get("warm") == str(warm)
                and ("base" not in latest or matches)
            )
        elif latest.get("warm"):
            matches = False
        result = {
            **_outcome(latest),
            "current": matches,
            "passed": passed,
            "total": total,
        }
    return {
        "last_selftest": result,
        "last_maintenance": _outcome(attempt) if attempt else None,
    }


def _describe(spec: ImageSpec, status: dict) -> dict:
    config.check_resources(spec.name, vars(spec))
    data, blocks = _definition(spec)
    install = images.install_fingerprint(spec)
    provision = images.warm_fingerprint(spec)
    identity = [
        spec.name,
        spec.base,
        spec.derived_from,
        blocks,
        install,
        provision,
        spec.rebuild_days,
        spec.calm_seconds,
        spec.expiry,
    ]
    base = _current(spec.base_dir)
    cold_only = bool(spec.derived_from or spec.family == "macos")
    warm = None if cold_only else _current(spec.warm_dir)
    bm = json.loads((base / "meta.json").read_text()) if base else {}
    wm = json.loads((warm / "meta.json").read_text()) if warm else {}
    base_build = _build(spec.base_name, base, bm)
    warm_build = _build(spec.name, warm, wm)
    if base and bm.get("derived_from") != spec.derived_from:
        raise ValueError("wrong source")
    expires = (bm if spec.derived_from else wm).get("expires")
    left = None if expires is None else (_number(expires) - time.time()) / 86400
    reasons = []
    if not base:
        reasons.append("missing_base")
    elif not (base / "domain.xml").is_file():
        raise ValueError("missing domain")
    elif not spec.derived_from:
        reasons.extend(maintain.install_changes(spec, bm, install, bm["created"], left))
    if warm and warm_build:
        warm_build["base_id"] = _build_id(spec.base_name, Path(wm["base"]))
        reasons.extend(maintain.warm_changes(spec, warm, base, wm, provision))
    saved = bool(warm and (warm / "memory.save").is_file())
    if not cold_only and not saved:
        reasons.append("missing_warm")
    usable = bool(base and warm and wm.get("base") == str(base) and "timezone" in wm)
    cold = base_build["disk"] if base_build else None
    if usable and warm and (warm / images.PROVISIONED).is_file():
        cold = str(warm / images.PROVISIONED)
    row = {
        "name": spec.name,
        "kind": "derived" if spec.derived_from else "variant" if spec.base else "base",
        "state": "warm" if saved else "base" if base else "defined",
        "base": spec.base_name,
        "derived_from": spec.derived_from,
        "blocks": blocks,
        "definition_id": hashlib.sha256(json.dumps(identity).encode()).hexdigest(),
        "vcpus": spec.vcpus,
        "memory_mib": spec.memory_mib,
        "base_build": base_build,
        "warm_build": warm_build,
        "resume_disk": warm_build["disk"] if warm_build and usable and saved else None,
        "cold_disk": cold,
        "expires": expires,
        "stale_reasons": reasons,
        **_checks(status, base, warm, usable and saved),
    }
    if spec.base:
        # An explicit override counts even when it equals the inherited value.
        local = [spec.name, spec.base, blocks, data]
        row["variant_definition_id"] = hashlib.sha256(
            json.dumps(local, sort_keys=True).encode()
        ).hexdigest()
    return row


def _references() -> tuple[set[str], set[Path]]:
    """Include kept runs, both cold and restored, and domains not represented by a run."""
    users = set()
    disks = set()
    # exists() and is_dir() can turn permission errors into false negatives.
    try:
        directories = list(config.RUNS.iterdir())
    except FileNotFoundError:
        directories = []
    for directory in directories:
        if not stat.S_ISDIR(directory.stat().st_mode):
            continue
        files = set(directory.iterdir())
        record = directory / "run.json"
        disk = directory / "disk.qcow2"
        if record in files:
            image = json.loads(record.read_text())["image"]
            if not isinstance(image, str) or not image:
                raise ValueError("unknown run image")
            users.add(image)
        # A disk without a run record still pins its whole chain.
        if disk in files:
            disks.add(disk.resolve(strict=True))
    for domain in virt.conn().listAllDomains(0):
        flags = [0]
        if domain.isPersistent() and domain.isActive():
            flags.append(virt.libvirt.VIR_DOMAIN_XML_INACTIVE)
        for flag in flags:
            for source in ET.fromstring(domain.XMLDesc(flag)).iter("source"):
                if file := source.get("file"):
                    disks.add(Path(file).resolve())
    used: set[Path] = set()
    for disk in disks:
        chain = virt.backing_files(disk, timeout=10)
        if not chain:
            raise ValueError("unknown backing chain")
        used.update(p.parent for p in chain)
    return users, used


def _locked(name: str) -> bool:
    try:
        with (config.HOME / f".lock-{name}").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def _cleanup(rows: list[dict], held: frozenset[str]) -> None:
    variants = [row for row in rows if row.get("kind") == "variant"]
    if not variants:
        return
    try:
        references = _references()
    except Exception:  # noqa: BLE001 - a failed host check must never authorize cleanup
        references = None
    for row in variants:
        name = row["name"]
        blockers = []
        if row["dependents"]:
            blockers.append("definition_in_use")
        if any(other["state"] == "broken" for other in rows):
            blockers.append("dependencies_unknown")
        try:
            if any(_locked(n) for n in (name, row["base"]) if n not in held):
                blockers.append("busy")
            if references is None:
                blockers.append("usage_unknown")
            else:
                users, used = references
                if name in users or used.intersection(
                    images.versions(config.WARM, name)
                ):
                    blockers.append("in_use")
        except OSError:
            blockers.append("usage_unknown")
        row["cleanup_blockers"] = blockers


def inventory(name: str | None = None, *, held: frozenset[str] = frozenset()) -> dict:
    definitions = set(config.list_images())
    current = {
        p.name
        for root in (config.BASE, config.WARM)
        if root.is_dir()
        for p in root.iterdir()
        if p.is_symlink() and not p.name.startswith(".")
    }
    if name is not None and name not in definitions:
        return {
            "schema": 1,
            "error": "missing_definition" if name in current else "unknown_image",
        }
    status = maintain.load_status()
    rows: list[dict] = []
    for image in sorted(definitions | current):
        if image not in definitions:
            rows.append({"name": image, "state": "orphan"})
            continue
        try:
            rows.append(_describe(config.load_image(image), status.get(image, {})))
        except Exception:  # noqa: BLE001 - one bad block or build must not hide the rest or leak its contents
            rows.append({"name": image, "state": "broken", "error": "invalid_image"})
    for row in rows:
        row["dependents"] = [
            r["name"]
            for r in rows
            if r is not row and row["name"] in (r.get("base"), r.get("derived_from"))
        ]
    _cleanup(rows, held)
    if name is not None:
        item = next(row for row in rows if row["name"] == name)
        if "error" in item:
            return {"schema": 1, "error": item["error"]}
        return {"schema": 1, "image": item}
    return {"schema": 1, "images": rows}

"""Preview and conditionally remove one variant, never its install or addon blocks."""

import hashlib
import json
import stat
from contextlib import ExitStack
from pathlib import Path

from . import addons, config, images, inventory, runs, virt
from .addons import Refused
from .config import Busy, DeskError


BLOCKERS = {
    "definition_in_use": "another image needs this definition",
    "dependencies_unknown": "repair broken images before removing builds",
    "busy": "a build is in progress; try again when it finishes",
    "in_use": "a run or domain still needs this variant; check desk ls and kept runs",
    "usage_unknown": "cannot check runs, domains or disk chains; check libvirt and qemu-img",
}


def _contents(build: Path, name: str) -> list[Path]:
    # Warm builds are flat. Never recurse into an unexpected tree or follow links.
    invalid = Refused(
        "invalid_build",
        f"cannot verify {build} as a warm build of {name}; inspect it first",
    )
    if not stat.S_ISDIR(build.lstat().st_mode):
        raise invalid
    files = sorted(build.iterdir())
    if not files:
        return []  # interrupted after the last unlink
    meta = build / "meta.json"
    if meta not in files or any(not stat.S_ISREG(p.lstat().st_mode) for p in files):
        raise invalid
    try:
        data = json.loads(meta.read_bytes())
    except ValueError:
        raise invalid from None
    if not isinstance(data, dict) or data.get("image") != name or not data.get("base"):
        raise invalid
    # Keep proof of ownership until the directory is otherwise empty.
    files.remove(meta)
    return [*files, meta]


def _check_retained(link: Path, builds: list[Path]) -> None:
    """A retained warm disk can have been rebased by hand onto an older version."""
    if not builds:
        return
    targets = {b.resolve(strict=True) for b in builds}
    try:
        for entry in config.WARM.iterdir():
            if entry == link or entry in builds:
                continue
            mode = entry.lstat().st_mode
            if stat.S_ISLNK(mode):
                if entry.resolve() in targets:
                    raise Refused("in_use", f"{entry} points to a selected build")
                continue
            if not stat.S_ISDIR(mode):
                continue
            for disk in entry.iterdir():
                if disk.name not in ("disk.qcow2", images.PROVISIONED):
                    continue
                chain = virt.backing_files(disk, timeout=10)
                if not chain:
                    raise Refused(
                        "usage_unknown",
                        f"cannot read the backing chain of {disk}; inspect it first",
                    )
                if any(p.parent in targets for p in chain):
                    raise Refused(
                        "in_use",
                        f"{disk} uses a selected build; inspect its backing chain",
                    )
    except Refused:
        raise
    except Exception:  # noqa: BLE001 - any failed disk check must block deletion
        raise Refused("usage_unknown", BLOCKERS["usage_unknown"]) from None


def _plan(name: str, held: frozenset[str]) -> dict:
    result = inventory.inventory(name, held=held)
    if "error" in result:
        raise Refused(result["error"], f"cannot read {name!r}; check desk image list")
    row = result["image"]
    if row["kind"] != "variant":
        raise Refused(
            "not_variant",
            f"{name} is not a variant; --with-builds is only for variants",
        )
    if held and row["base"] not in held:
        raise Busy("the install changed; preview again")
    if blockers := row["cleanup_blockers"]:
        reason = blockers[0]
        raise Refused(reason, f"{name}: {BLOCKERS[reason]}", blockers=blockers)

    definition = config._image_file(name)
    link = config.WARM / name
    builds = images.version_entries(config.WARM, name)
    current = row["warm_build"]
    if (
        definition.is_symlink()
        or config.WARM.is_symlink()
        or (current and link.with_name(current["id"]) not in builds)
    ):
        raise Refused(
            "unsafe_path",
            f"unexpected link for {name}; inspect its definition and warm builds",
        )
    paths = [link] if current else []
    for build in builds:
        paths.extend(_contents(build, name))
        paths.append(build)
    paths.append(definition)
    _check_retained(link, builds)
    plan = {
        "name": name,
        "definition_id": row["definition_id"],
        "base_build_id": row["base_build"]["id"] if row["base_build"] else None,
        "warm_build_id": current["id"] if current else None,
        "paths": [str(p) for p in paths],
    }
    # The inventory ID describes effective settings. Bind even hand edits to comments,
    # and replacements of old builds that don't change either current link.
    digest = hashlib.sha256(json.dumps(plan, sort_keys=True).encode())
    digest.update(definition.read_bytes())
    watched = paths.copy()
    if row["base_build"]:
        base_disk = Path(row["base_build"]["disk"])
        watched.extend([config.BASE / row["base"], base_disk.parent, base_disk])
    for path in watched:
        info = path.lstat()
        digest.update(f":{info.st_dev}:{info.st_ino}:{info.st_ctime_ns}".encode())
    plan["plan_id"] = digest.hexdigest()
    return plan


def remove(name: str, confirm: str | None) -> dict:
    if confirm is None:
        return {"action": "preview", **_plan(name, frozenset())}
    with addons.definitions_lock(), ExitStack() as locks:
        if name not in config.list_images():
            raise Refused(
                "unknown_image", f"{name!r} is not defined; check desk image list"
            )
        try:
            spec = config.load_image(name)
        except (DeskError, OSError, ValueError):
            raise Refused(
                "invalid_image", f"cannot read {name!r}; check desk image list"
            ) from None
        held = frozenset((spec.base_name, name))
        for image in held:
            if not locks.enter_context(runs.image_lock_if_free(image)):
                raise Busy(f"{image}: {BLOCKERS['busy']}")
        with runs.state_lock():
            plan = _plan(name, held)
            if plan["plan_id"] != confirm:
                raise Refused(
                    "stale",
                    f"{name} or its builds changed; preview again",
                    remaining=plan["paths"],
                )
            # First detach the current link, then remove only the inspected entries.
            # The definition stays readable for another preview until the very last unlink.
            paths = [Path(p) for p in plan["paths"]]
            for index, path in enumerate(paths):
                try:
                    if stat.S_ISDIR(path.lstat().st_mode):
                        path.rmdir()
                    else:
                        path.unlink()
                except OSError as e:
                    raise Refused(
                        "io",
                        f"{e}; preview again to finish removal",
                        remaining=plan["paths"][index:],
                    ) from None
            return {"action": "removed", **plan}


def command(args) -> None:
    with addons.report_errors(args.json):
        if not args.with_builds:
            raise Refused(
                "invalid_options", "image rm --confirm and --json require --with-builds"
            )
        result = remove(args.name, args.confirm)
    if args.json:
        print(json.dumps({"schema": 1, "ok": True, **result}))
    else:
        print(f"{result['action']}: {args.name}")
        print(*result["paths"], sep="\n")
        if result["action"] == "preview":
            print(
                f"to remove: desk image rm {args.name} --with-builds --confirm {result['plan_id']}"
            )

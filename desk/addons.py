"""Install a host addon as a whole directory. Only the final rename touches a visible block."""

import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import typing
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import config, runs
from .config import Busy, DeskError

MARK = "user.desk.addon"


class Refused(DeskError):
    def __init__(self, reason: str, message: str, **details):
        super().__init__(message)
        self.reason = reason
        self.details = details


def definitions_lock():
    """Image add/set/rm and addon publication share this lock even across different DESK_HOMEs."""
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    return runs._flock(config.CONFIG_DIR / ".definitions.lock", "another change to image definitions", 60)


@contextmanager
def _lock(block: Path, mode: int):
    fd = os.open(block, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"another command is using addon {block.name}; try again when it finishes") from None
        if not os.path.samefile(block, fd):
            raise Busy(f"addon {block.name} changed; try again")
        yield
    finally:
        os.close(fd)


def _file_blocks(spec: config.ImageSpec) -> set[str]:
    """A hand-written block may name a file in a neighbouring addon."""
    root = (config.CONFIG_DIR / "addons").resolve()
    names = set()
    for key in config.PATH_KEYS + config.LIST_KEYS:
        value = getattr(spec, key)
        for item in [value] if isinstance(value, str) else value or []:
            path = spec.path(item).resolve()
            if root in path.parents:
                names.add(path.relative_to(root).parts[0])
    return names


@contextmanager
def building(spec: config.ImageSpec):
    """Keep local blocks stable through the last fingerprint, including across image rm."""
    with ExitStack() as stack:
        names = set(config.read_image(spec.name)["addons"]) | _file_blocks(spec)
        for name in names:
            block = config.CONFIG_DIR / "addons" / name
            if block.is_dir() and not block.is_symlink():
                stack.enter_context(_lock(block, fcntl.LOCK_SH))
        yield


def _target(name: str) -> Path:
    if not re.fullmatch("[a-z0-9]+", name):
        raise Refused("invalid_name", f"an addon name takes lower-case letters and digits (got {name!r})")
    if (config.IMAGES_DIR / "addons" / name).exists():
        raise Refused("builtin", f"{name} ships with desk; pick another name")
    root = config.CONFIG_DIR / "addons"
    if root.is_symlink():
        raise Refused("unsafe_path", f"{root} is a symbolic link; use a directory")
    return root / name


def _digest(block: Path, copy: Path | None = None) -> str:
    """Hash and optionally copy the same bytes. Open each component relative to its parent fd."""
    h = hashlib.sha256()

    def visit(fd: int, relative: Path) -> None:
        for name in sorted(os.listdir(fd)):
            rel = relative / name
            mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            h.update(os.fsencode(rel) + b"\0")
            if stat.S_ISDIR(mode):
                h.update(b"d")
                if copy:
                    (copy / rel).mkdir()
                child = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    visit(child, rel)
                finally:
                    os.close(child)
            elif stat.S_ISREG(mode):
                with ExitStack() as stack:
                    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    src = stack.enter_context(os.fdopen(os.open(name, flags, dir_fd=fd), "rb"))
                    if not stat.S_ISREG(os.fstat(src.fileno()).st_mode):
                        raise Refused("unsafe_path", f"{block / rel} changed; use only regular files")
                    dest = stack.enter_context((copy / rel).open("xb")) if copy else None
                    content = hashlib.sha256()
                    while chunk := src.read(1024 * 1024):
                        content.update(chunk)
                        if dest:
                            dest.write(chunk)
                    if dest:
                        os.fchmod(dest.fileno(), mode & 0o777)
                    h.update(b"f" + (mode & 0o777).to_bytes(2) + content.digest())
            else:
                raise Refused("unsafe_path", f"{block / rel}: use regular files and directories only, no links")

    if not block.is_symlink() and not block.exists():
        raise Refused("missing_file", f"{block} does not exist; give a directory with block.toml")
    if block.is_symlink() or not block.is_dir():
        raise Refused("unsafe_path", f"{block}: give a directory, not a file or link")
    root = os.open(block, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        visit(root, Path())
    finally:
        os.close(root)
    return h.hexdigest()


def _validate(block: Path) -> None:
    manifest = block / "block.toml"
    if not manifest.is_file():
        raise Refused("missing_file", "the addon needs a block.toml file")
    try:
        data = config._toml(manifest)
        config.check_resources("block.toml", data)
    except (DeskError, ValueError) as e:
        raise Refused("invalid_block", str(e)) from None
    hints = typing.get_type_hints(config.ImageSpec)
    hints["distros"] = list[str]
    for key in config.LIST_KEYS:
        hints[key] = str | list[str]
    internal = {"name", "dir", "base", "distro", "derived_from", "base_version", "warm_version"}
    for key, value in data.items():
        if key not in hints or key in internal:
            raise Refused("invalid_block", f"block.toml: {key!r} is not an addon setting")
        if not config._fits(value, hints[key]):
            raise Refused("invalid_block", f"block.toml: {key} takes {config._type_name(hints[key])}")
        if key in ("iso", "virtio_win_iso", "openssh_msi") and (Path(value).name != value or value in ("", "..")):
            raise Refused("unsafe_path", f"block.toml: {key} needs a cache filename")
        if key not in config.PATH_KEYS + config.LIST_KEYS:
            continue
        for rel in [value] if isinstance(value, str) else value:
            p = Path(rel)
            if not rel or "\0" in rel or p.is_absolute() or ".." in p.parts:
                raise Refused("unsafe_path", f"block.toml: {key} needs a path inside the addon (got {rel!r})")
            if not (block / p).exists():
                raise Refused("missing_file", f"block.toml: {key} names {rel!r}, missing from the addon")
            directory = key in ("files", "disk_files")
            if key != "unattend_files" and (block / p).is_dir() != directory:
                kind = "directory" if directory else "file"
                raise Refused("invalid_block", f"block.toml: {key} needs a {kind} (got {rel!r})")
    if "layout" in data and data["layout"] not in config.LAYOUTS:
        raise Refused("invalid_block", f"block.toml: layout takes one of {config.LAYOUTS}")
    if "timezone" in data and not config._zone(data["timezone"]):
        raise Refused("invalid_block", "block.toml: timezone needs a time zone this host knows")


def _record(block: Path) -> dict:
    digest = _digest(block)
    try:
        managed = os.getxattr(block, MARK) == digest.encode()
    except OSError as e:
        if e.errno not in (errno.ENODATA, errno.ENOTSUP):
            raise
        managed = False
    return {"name": block.name, "sha256": digest, "managed": managed}


def _users(name: str, staged: Path | None, *, existing: bool) -> list[str]:
    users = []
    for image in config.list_images():
        data = config._toml(config._image_file(image))
        addons = data.get("addons", [])
        if not config._fits(addons, list[str]):
            raise DeskError(f"{image}: fix its addons list before changing {name}")
        if name in addons and not staged:
            users.append(image)
        elif name in addons:
            spec = config.load_image(image, staged=staged)
            if name in _file_blocks(spec):
                users.append(image)
        elif not data.get("derived_from"):
            try:
                spec = config.load_image(image)
            except DeskError:
                # Even an unnamed addon can supply files to a hand-written block.
                if existing:
                    raise DeskError(
                        f"cannot check file references; fix {image} before changing {name}"
                    ) from None
                continue
            if name in _file_blocks(spec):
                users.append(image)
    return users


def _publish(stage: Path, target: Path, replace: bool) -> None:
    # Linux renameat2: exchange two nonempty directories without a gap, or refuse a new collision.
    libc = ctypes.CDLL(None, use_errno=True)
    at_fdcwd, noreplace, exchange = -100, 1, 2
    if libc.renameat2(at_fdcwd, os.fsencode(stage), at_fdcwd, os.fsencode(target), exchange if replace else noreplace):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), target)


def _change(target: Path, stage: Path, digest: str | None, expected: str | None, allow_manual: bool) -> dict:
    name = target.name
    if target.is_symlink() or (target.exists() and not (target / "block.toml").is_file()):
        raise Refused("conflict", f"{target} is not an addon directory; move it first")
    old = _record(target) if target.exists() else None
    if expected is not None and (not old or old["sha256"] != expected):
        raise Refused("stale", f"{name} is not at the expected version; check desk addon list")
    if digest is None and not old:
        raise Refused("not_found", f"no local addon {name}; check desk addon list")
    if old and not old["managed"] and not (allow_manual and expected):
        raise Refused(
            "manual",
            f"{name} was added or edited by hand; check desk addon list and give --allow-manual with its digest",
        )
    if old and digest == old["sha256"] and old["managed"]:
        return {"action": "unchanged", "addon": old}
    if old and digest and expected is None:
        raise Refused("conflict", f"{name} differs; check desk addon list and give --replace SHA256")
    with ExitStack() as stack:
        if old:
            stack.enter_context(_lock(target, fcntl.LOCK_EX))
        users = _users(name, stage if digest else None, existing=old is not None)
        if users:
            raise Refused(
                "in_use", f"{name} is used by {', '.join(users)}; remove those definitions first", images=users
            )
        if old and _record(target) != old:
            raise Refused("stale", f"{name} changed during validation; check desk addon list")
        if digest is None:
            target.rename(stage)
            return {"action": "removed", "addon": old}
        _publish(stage, target, bool(old))
        return {
            "action": "replaced" if old else "installed",
            "addon": {"name": name, "sha256": digest, "managed": True},
        }


def _run(args) -> dict:
    if args.addon_cmd == "list":
        with definitions_lock():
            root = config.CONFIG_DIR / "addons"
            blocks = sorted(root.iterdir()) if root.exists() else []
            return {"addons": [_record(p) for p in blocks if (p / "block.toml").is_file()]}

    source = args.path.absolute() if args.addon_cmd == "install" else None
    target = _target(source.name if source else args.name)
    if source and config.CONFIG_DIR.resolve().is_relative_to(source.resolve()):
        raise Refused("unsafe_path", "the source must not contain desk's configuration directory")
    target.parent.mkdir(parents=True, exist_ok=True)
    # Even a process killed during the copy leaves nothing in scan_blocks' search path.
    with tempfile.TemporaryDirectory(dir=config.CONFIG_DIR, prefix=".addon-", ignore_cleanup_errors=True) as tmp:
        stage = Path(tmp) / target.name
        digest = None
        if source:
            stage.mkdir(mode=0o700)
            digest = _digest(source, stage)
            _validate(stage)
            os.setxattr(stage, MARK, digest.encode())
        with definitions_lock():
            return _change(target, stage, digest, args.expected, args.allow_manual)


@contextmanager
def report_errors(as_json: bool):
    """Stable refusals for changes to local addons and images."""
    try:
        yield
    except (DeskError, OSError, ValueError) as e:
        if isinstance(e, Refused):
            reason, details = e.reason, e.details
        else:
            reason = "busy" if isinstance(e, Busy) else "io" if isinstance(e, OSError) else "invalid_image"
            details = {}
        message = " ".join(str(e).splitlines())
        if as_json:
            print(json.dumps({"schema": 1, "ok": False, "reason": reason, "message": message, **details}))
        raise DeskError(message) from None


def command(args) -> None:
    with report_errors(args.json):
        result = _run(args)
    if args.json:
        print(json.dumps({"schema": 1, "ok": True, **result}))
    elif "addons" in result:
        for item in result["addons"]:
            print(item["name"], item["sha256"], "managed" if item["managed"] else "manual")
    else:
        print(result["action"], result["addon"]["name"], result["addon"]["sha256"])

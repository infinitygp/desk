"""macOS guests: x86-64 macOS 26 on the QEMU of reims-vgpu (docs/macos.md).

The fork is the host's (`macos_qemu` in config.toml, or $DESK_MACOS_QEMU), as is everything Apple's:
a build of an image (build) has reims-ctl of the same build (`macos_ctl`) fetch Apple's recovery
image and make the VM's OpenCore images, then installs macOS from Recovery and prepares it without
Setup Assistant. The QEMU arguments libvirt has no element for (the CPU model, the SMC and its key,
SMBIOS) come from the command reims-ctl would start that VM with. A run's screen is VMware's SVGA, or
reims-vgpu's Metal device where Vulkan has a GPU; `macos_graphics` forces one. Runs always boot cold."""

import base64
import http.server
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Callable

from . import config, display
from .config import CONFIG_FILE, MACOS_GRAPHICS, DeskError, ImageSpec

# In a build next to disk.qcow2: OpenCore's disks, the guest's boot loader, without reims-vgpu's kexts
# (VMware's SVGA) and with them (Metal). Runs get an overlay of the one for their screen.
LOADER = "opencore.qcow2"
METAL_LOADER = "opencore-metal.qcow2"
# Vulkan devices that are a GPU; llvmpipe is PHYSICAL_DEVICE_TYPE_CPU.
GPU_TYPES = ("PHYSICAL_DEVICE_TYPE_DISCRETE_GPU", "PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU",
             "PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU")
# reims-vgpu wants this kernel at least: older ones hand an AMD GPU wrong pages of the guest.
KERNEL = (7, 2)
# Through which reims-vgpu shares the guest's memory with the GPU.
UDMABUF = Path("/dev/udmabuf")
# What reims-ctl doctor reads too (its runtime.rs): an NVIDIA GPU takes a guest's memory uncopied
# only within vm.max_map_count, a mapping per 4 KiB page; MGLRU's thrashing guard can kill a QEMU
# with RAM free. Both only slow or endanger runs, which work either way.
MAX_MAP_COUNT = Path("/proc/sys/vm/max_map_count")
MIN_TTL = Path("/sys/kernel/mm/lru_gen/min_ttl_ms")
DRM = Path("/sys/class/drm")
NVIDIA = "0x10de"
# The boot screen (black, the logo, a progress bar) packs into about 0.005 bytes a pixel as PNG, the
# desktop into 0.1 and more.
DRAWN = 0.02
# Seconds from Dock and Finder to the desktop on screen; measured: 11-29 s on vmware-svga.
DESKTOP_WAIT = 180.0
# Copying an OpenCore image takes a second; this only ends a copy that hangs.
COPY_TIMEOUT = 600
SETUP = f"macos_qemu = \"/path/to/qemu-system-x86_64\" in {CONFIG_FILE} (or $DESK_MACOS_QEMU)"
SETUP_CTL = f"macos_ctl = \"/path/to/reims-ctl\" in {CONFIG_FILE} (or $DESK_MACOS_CTL)"


def loader(screen: str) -> str:
    """The OpenCore disk a run with this screen boots."""
    return METAL_LOADER if screen == "metal" else LOADER


def qemu() -> str:
    """The fork's qemu-system-x86_64, which every run of a macOS image needs."""
    named = config.MACOS_QEMU
    if not named:
        raise DeskError(f"macOS guests run on the QEMU of reims-vgpu, and this host names none: {SETUP}; "
                        "docs/macos.md says where it comes from, desk doctor checks it")
    path = Path(named).expanduser()
    if not path.is_file():
        raise DeskError(f"macos_qemu is {named}, which is no file: {SETUP}")
    if not os.access(path, os.X_OK):
        raise DeskError(f"macos_qemu is {named}, which this user may not run: chmod u+x -- {path}")
    return str(path)


def _vulkan() -> list[tuple[str, str]]:
    """The host's Vulkan devices, (name, type) each, as vulkaninfo lists them; DeskError with why it
    lists none."""
    try:
        r = subprocess.run(["vulkaninfo", "--summary"], capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        raise DeskError("vulkaninfo is not installed (vulkan-tools)") from None
    except subprocess.TimeoutExpired:
        raise DeskError("vulkaninfo did not answer within 60 s") from None
    if r.returncode != 0:
        # Its last line names the error, after the place in vulkaninfo's source it was raised at.
        said = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else f"exit {r.returncode}"
        said = re.sub(r"^ERROR at \S+:\d+:", "", said)
        raise DeskError(f"vulkaninfo failed: {said[-200:]}")
    devices = parse_vulkan(r.stdout)
    if not devices:
        raise DeskError("vulkaninfo lists no device")
    return devices


def vulkan_devices() -> list[tuple[str, str]]:
    """The host's Vulkan devices, for the choice of a run's screen."""
    try:
        return _vulkan()
    except DeskError as e:
        raise DeskError(f"{e}, so desk cannot tell whether this host has a GPU for macOS guests: install vulkan-tools "
                        f"and the GPU's Vulkan driver, or set macos_graphics = \"vmware-svga\" in {CONFIG_FILE}") from None


def parse_vulkan(summary: str) -> list[tuple[str, str]]:
    devices, kind = [], None
    for line in summary.splitlines():
        key, _, value = line.strip().partition("=")
        if key.strip() == "deviceType":
            kind = value.strip()
        elif key.strip() == "deviceName" and kind:
            devices.append((value.strip(), kind))
            kind = None
    return devices


def choose_graphics(forced: str | None, devices: list[tuple[str, str]]) -> tuple[str, str]:
    """A run's screen and why: what the host forces, else Metal where Vulkan has a GPU, else SVGA."""
    if forced:
        return forced, f"macos_graphics = \"{forced}\" in {CONFIG_FILE}"
    gpus = [name for name, kind in devices if kind in GPU_TYPES]
    if gpus:
        return "metal", f"Vulkan has a GPU here: {gpus[0]}"
    return "vmware-svga", "Vulkan has no GPU here" + (f", only {', '.join(n for n, _ in devices)}" if devices else "")


def graphics() -> tuple[str, str]:
    forced = config.MACOS_SCREEN
    return choose_graphics(forced, [] if forced else vulkan_devices())


def qemu_args(command: str) -> list[str]:
    """Of the command reims-ctl starts a VM with (`reims-ctl command`, or the log of its last start):
    the arguments libvirt has no element for, which a run's domain carries as they are. The SMC key
    among them stays on the host: in the build's domain.xml, never in desk's files or reports."""
    command = "\n" + command
    start = command.find("\nexec ")
    if start < 0:
        raise DeskError("no `exec QEMU ...` line in it")
    end = command.find("\n----", start)
    argv = shlex.split(command[start + len("\nexec "):end if end >= 0 else None].replace("\\\n", " "))
    kept: list[str] = []
    for i, arg in enumerate(argv[1:], 1):
        value = argv[i + 1] if i + 1 < len(argv) else ""
        if arg in ("-cpu", "-smbios", "-global") or (arg == "-device" and value.split(",")[0] == "isa-applesmc"):
            kept += [arg, value]
    if "-cpu" not in kept or not any(v.startswith("isa-applesmc,") for v in kept):
        raise DeskError("it has no -cpu or no -device isa-applesmc (the SMC)")
    return kept


def firmware_of(os_el: ET.Element | None) -> tuple[ET.Element, ET.Element, str]:
    """The loader, the firmware variables and the file they start as, of an <os> libvirt filled in."""
    loader = os_el.find("loader") if os_el is not None else None
    nvram = os_el.find("nvram") if os_el is not None else None
    start = nvram.get("template") if nvram is not None else None
    if loader is None or nvram is None or not start:
        raise DeskError("libvirt chose no UEFI firmware with a variables template for macOS guests (edk2-ovmf)")
    return loader, nvram, start


def _firmware(emulator: str) -> tuple[ET.Element, ET.Element, str]:
    """libvirt's choice of UEFI firmware without Secure Boot (firmware_of): the system's, which svirt
    may read."""
    from .virt import conn

    name = f"desk-firmware-{os.getpid()}"
    xml = (f"<domain type='kvm'><name>{name}</name><memory unit='MiB'>64</memory><vcpu>1</vcpu>"
           "<os firmware='efi'><type arch='x86_64' machine='q35'>hvm</type><firmware>"
           "<feature enabled='no' name='secure-boot'/><feature enabled='no' name='enrolled-keys'/></firmware></os>"
           f"<features><acpi/></features><devices><emulator>{emulator}</emulator></devices></domain>")
    import libvirt

    try:
        dom = conn().defineXML(xml)
    except libvirt.libvirtError as e:
        raise DeskError(f"libvirt chose no UEFI firmware for macOS guests ({e}); desk doctor names what is missing") from None
    try:
        return firmware_of(ET.fromstring(dom.XMLDesc(libvirt.VIR_DOMAIN_XML_INACTIVE)).find("os"))
    finally:
        dom.undefine()


def template(spec: ImageSpec, emulator: str, loader: ET.Element, nvram: ET.Element, args: list[str]) -> str:
    """The domain a build of a macOS image keeps: its two disks on SATA, OpenCore's first, passt, a
    serial console, no screen (each run gets the one the host can give, virt._macos)."""
    from .virt import QEMU_NS

    d = ET.Element("domain", type="kvm")
    ET.SubElement(d, "name").text = f"build-{spec.name}"
    ET.SubElement(d, "memory", unit="MiB").text = str(spec.memory_mib)
    ET.SubElement(d, "vcpu").text = str(spec.vcpus)
    ET.SubElement(ET.SubElement(d, "cpu"), "topology", sockets="1", dies="1", cores=str(spec.vcpus), threads="1")
    os_el = ET.SubElement(d, "os")
    ET.SubElement(os_el, "type", arch="x86_64", machine="q35").text = "hvm"
    os_el.append(loader)
    nvram.text = str(spec.base_nvram)
    os_el.append(nvram)
    features = ET.SubElement(d, "features")
    for tag in ("acpi", "apic"):
        ET.SubElement(features, tag)
    ET.SubElement(features, "ps2", state="off")
    ET.SubElement(d, "clock", offset="utc")
    for event, action in (("on_poweroff", "destroy"), ("on_reboot", "restart"), ("on_crash", "destroy")):
        ET.SubElement(d, event).text = action
    devices = ET.SubElement(d, "devices")
    ET.SubElement(devices, "emulator").text = emulator
    for source, dev in ((spec.base_dir / LOADER, "sda"), (spec.base_disk, "sdb")):
        disk = ET.SubElement(devices, "disk", type="file", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type="qcow2", discard="unmap")
        ET.SubElement(disk, "source", file=str(source))
        # A solid-state disk: a SATA disk of unknown rotation is a hard disk to macOS, whose APFS then
        # defragments it in the background.
        ET.SubElement(disk, "target", dev=dev, bus="sata", rotation_rate="1")
        if dev == "sda":
            ET.SubElement(disk, "boot", order="1")
    ET.SubElement(devices, "controller", type="usb", model="qemu-xhci", ports="7")
    ET.SubElement(devices, "input", type="keyboard", bus="usb")
    ET.SubElement(devices, "input", type="tablet", bus="usb")
    nic = ET.SubElement(devices, "interface", type="user")
    ET.SubElement(nic, "model", type="virtio")
    ET.SubElement(nic, "backend", type="passt")
    ET.SubElement(ET.SubElement(devices, "serial", type="file"), "source", path=str(spec.base_dir / "console.log"))
    ET.SubElement(devices, "memballoon", model="none")
    cmdline = ET.SubElement(d, f"{{{QEMU_NS}}}commandline")
    for arg in args:
        ET.SubElement(cmdline, f"{{{QEMU_NS}}}arg", value=arg)
    ET.SubElement(cmdline, f"{{{QEMU_NS}}}env", name="REIMS_VGPU_WINDOW", value="0")
    ET.indent(d)
    return ET.tostring(d, encoding="unicode")


def _copy(src: Path, dst: Path) -> None:
    # A new image of its own, which the next `reims-ctl set` does not change.
    try:
        r = subprocess.run(["qemu-img", "convert", "-O", "qcow2", str(src), str(dst)], stderr=subprocess.PIPE,
                           text=True, timeout=COPY_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DeskError(f"copying {src} did not end within {COPY_TIMEOUT // 60} min") from None
    if r.returncode != 0:
        raise DeskError(f"copying {src} failed: {r.stderr.strip()[-300:]}")


# How long each part of a build may take. Measured on a nested KVM host: Recovery on the screen 80 s
# after the start; startosinstall prepares for 26 min (it fetches macOS from Apple and checks it) and
# installs for 30 min more.
CTL_TIMEOUT = 1800
RECOVERY_WAIT = 600
SCRIPT_WAIT = 90
# As long as any install may take (images.BUILD_TIMEOUT): the guest says nothing between
# startosinstall's restart and the first boot.
INSTALL_WAIT = 3 * 3600
FIRST_BOOT_WAIT = 900
CLT_TIMEOUT = 1800
CONSENT_WAIT = 120
SETTLE_WAIT = 1800
SHUTDOWN_WAIT = 300
SCREEN_POLL = 2.0


def reims_ctl() -> str:
    """The reims-ctl of the fork's build: it makes a build's OpenCore images, with the kexts of that
    build for Metal, and fetches Apple's recovery image. `macos_ctl`, else the one on PATH."""
    named = config.MACOS_CTL or shutil.which("reims-ctl")
    if not named:
        raise DeskError(f"building a macOS image needs the reims-ctl of the fork's reims-vgpu build, and this host "
                        f"names none: {SETUP_CTL}; docs/macos.md says where it comes from")
    path = Path(named).expanduser()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise DeskError(f"macos_ctl is {named}, which is no file this user may run: {SETUP_CTL}")
    return str(path)


def _ctl(*args: str, timeout: float = CTL_TIMEOUT) -> str:
    """reims-ctl with its files in desk's cache, where Apple's recovery image stays for the next build,
    and the host's fork as its QEMU, whose qemu-img converts that image: one unpacked from a release
    would take the archive's own, which does not start on every host. Its output is not shown: that
    of `command` holds the SMC key."""
    home = config.CACHE / "reims-ctl"
    env = {**os.environ, "REIMS_CTL_QEMU": qemu(), "REIMS_CTL_DATA_DIR": str(home / "data"),
           "REIMS_CTL_CONFIG_DIR": str(home / "config")}
    # A group of its own: what it started (reims-util, qemu-img) ends with it.
    p = subprocess.Popen([reims_ctl(), *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=env, start_new_session=True)
    try:
        out, err = p.communicate(timeout=timeout)
    except BaseException as e:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        if isinstance(e, subprocess.TimeoutExpired):
            raise DeskError(f"reims-ctl {args[0]} did not end within {timeout / 60:.0f} min") from None
        raise
    if p.returncode != 0:
        said = re.sub(r"osk=[^,\s']*", "osk=...", err.strip()[-500:])
        raise DeskError(f"reims-ctl {args[0]} failed (exit {p.returncode}): {said}")
    return out


def kcpassword(password: str) -> bytes:
    """/etc/kcpassword, which logs the account in automatically: the password and a 0 byte, XORed with
    the key loginwindow uses, padded to 12 bytes."""
    key = bytes.fromhex("7d895223d2bcddeaa3b91f")
    data = password.encode() + b"\0"
    data += bytes(-len(data) % 12)
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


def flat_package(ident: str, scripts: dict[str, tuple[int, bytes]]) -> bytes:
    """An installer package without a payload whose `postinstall` runs as root: a product archive (xar)
    with the component's PackageInfo and its scripts as a gzipped odc cpio archive. Unsigned:
    startosinstall --installpackage takes it."""
    import gzip
    import hashlib
    import zlib

    now = int(time.time())
    cpio = bytearray()
    entries = [(".", 0o040755, b"")] + [(f"./{n}", m, d) for n, (m, d) in sorted(scripts.items())]
    for ino, (name, mode, data) in enumerate([*entries, ("TRAILER!!!", 0, b"")], 1):
        raw = name.encode() + b"\0"
        cpio += b"070707%06o%06o%06o%06o%06o%06o%06o%011o%06o%011o" % (
            0, 0 if name == "TRAILER!!!" else ino, mode, 0, 0, 2 if mode & 0o040000 else 1, 0, now, len(raw),
            len(data)) + raw + data
    info = (f'<?xml version="1.0" encoding="utf-8"?>\n<pkg-info format-version="2" identifier="{ident}" version="1.0" '
            'install-location="/" auth="root">\n<payload numberOfFiles="0" installKBytes="0"/>\n'
            '<scripts>\n<postinstall file="./postinstall"/>\n</scripts>\n</pkg-info>\n')
    distribution = (f'<?xml version="1.0" encoding="utf-8"?>\n<installer-gui-script minSpecVersion="2">\n'
                    '<options customize="never" require-scripts="false" hostArchitectures="x86_64"/>\n'
                    f'<choices-outline><line choice="default"><line choice="{ident}"/></line></choices-outline>\n'
                    f'<choice id="default"/>\n<choice id="{ident}" visible="false"><pkg-ref id="{ident}"/></choice>\n'
                    f'<pkg-ref id="{ident}" version="1.0" onConclusion="none">#desk.pkg</pkg-ref>\n'
                    '</installer-gui-script>\n')
    # The heap starts with the TOC's checksum; the files follow, stored as they are.
    heap = bytearray(20)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))

    def entry(i: int, name: str, data: bytes | None, inner: str = "") -> str:
        head = (f'<file id="{i}"><name>{name}</name><mode>{"0755" if data is None else "0644"}</mode><uid>0</uid>'
                f'<gid>0</gid><user>root</user><group>wheel</group><ctime>{stamp}</ctime><mtime>{stamp}</mtime>')
        if data is None:
            return f"{head}<type>directory</type>{inner}</file>"
        offset = len(heap)
        heap.extend(data)
        sha1 = hashlib.sha1(data).hexdigest()
        return (f'{head}<type>file</type><data><length>{len(data)}</length><offset>{offset}</offset>'
                f'<size>{len(data)}</size><encoding style="application/octet-stream"/>'
                f'<extracted-checksum style="sha1">{sha1}</extracted-checksum>'
                f'<archived-checksum style="sha1">{sha1}</archived-checksum></data></file>')

    files = entry(1, "Distribution", distribution.encode()) + entry(
        2, "desk.pkg", None, entry(3, "PackageInfo", info.encode()) + entry(4, "Scripts", gzip.compress(bytes(cpio))))
    toc = (f'<?xml version="1.0" encoding="UTF-8"?>\n<xar><toc><creation-time>{stamp}</creation-time>'
           f'<checksum style="sha1"><offset>0</offset><size>20</size></checksum>{files}</toc></xar>').encode()
    packed = zlib.compress(toc)
    heap[:20] = hashlib.sha1(packed).digest()
    header = (b"xar!" + (28).to_bytes(2, "big") + (1).to_bytes(2, "big") + len(packed).to_bytes(8, "big")
              + len(toc).to_bytes(8, "big") + (1).to_bytes(4, "big"))
    return header + packed + bytes(heap)


class Reports:
    """What a build tells the guest and hears from it: an HTTP server on the host's loopback, which passt
    lets the guest reach at its gateway's address, as any guest can, so its paths start with a token
    of the build's. GET /TOKEN/NAME serves a file of the install; POST /TOKEN/NAME is the log a script
    of the guest sends as it goes, all of it each time, kept as `latest[NAME]` and in DIR/NAME.log."""

    LIMIT = 4 << 20

    def __init__(self, files: dict[str, bytes], logs: Path):
        import secrets

        self.files = files
        self.latest: dict[str, str] = {}
        self.fetched: set[str] = set()
        self.token = secrets.token_hex(8)
        reports = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def name(self) -> str | None:
                head, _, name = self.path.lstrip("/").partition("/")
                return name if head == reports.token else None

            def do_GET(self):
                name = self.name()
                data = reports.files.get(name) if name else None
                self.send_response(200 if data is not None else 404)
                self.send_header("Content-Length", str(len(data or b"")))
                self.end_headers()
                if data is not None and name:
                    self.wfile.write(data)
                    reports.fetched.add(name)

            def do_POST(self):
                name, size = self.name(), int(self.headers.get("Content-Length") or 0)
                if name and re.fullmatch(r"[a-z]+", name) and size <= reports.LIMIT:
                    body = self.rfile.read(size)
                    reports.latest[name] = body.decode(errors="replace")
                    (logs / f"{name}.log").write_bytes(body)
                    self.send_response(204)
                else:
                    self.send_response(404)
                self.end_headers()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def said(self, name: str) -> str:
        """The last line of the log a script sent, "" before it sent one."""
        lines = self.latest.get(name, "").strip().splitlines()
        return lines[-1] if lines else ""

    def ended(self, name: str) -> str:
        """How a script of the guest says it ended: its "desk: done" or "desk: failed: WHY" line, wherever
        in its log (a failure's trace may follow it), or "" while it goes on."""
        lines = self.latest.get(name, "").splitlines()
        return next((line.strip() for line in lines if line.startswith("desk: failed")),
                    next((line.strip() for line in lines if line.strip() == "desk: done"), ""))


def wait_for(dom, what: str, ready: Callable[[bytes | None], bool], timeout: float, shots: Path) -> None:
    """Until `ready` says the screen (None once the VM has stopped) shows what it waits for; every
    screenshot is kept as SHOTS/last.png meanwhile. A wait that runs out ends the build with that
    screen: a step whose screen did not come is no step done."""
    deadline = time.monotonic() + timeout
    last = shots / "last.png"
    while True:
        try:
            png: bytes | None = display.screenshot(dom) if dom.isActive() else None
        except Exception:  # noqa: BLE001 - a transient domain that stopped is gone
            png = None
        if png:
            last.write_bytes(png)
        if ready(png):
            return
        if time.monotonic() > deadline:
            raise DeskError(f"{what} did not come within {timeout / 60:.0f} min; the last screen: {last}")
        time.sleep(SCREEN_POLL)


def drawn_and_still() -> Callable[[bytes | None], bool]:
    """A screen past the boot screen (macOS's logo and progress bar pack small as PNG, DRAWN) that is
    the same in two screenshots in a row."""
    previous: list[bytes] = []

    def ready(png: bytes | None) -> bool:
        if not png:
            return False
        width, height = display.png_size(png)
        still = bool(previous) and previous[-1] == png
        previous[:] = [png]
        return still and len(png) >= DRAWN * width * height
    return ready


@contextmanager
def phase(name: str, times: dict[str, float]):
    began = time.monotonic()
    print(f"[desk] {name}", flush=True)
    yield
    times[name] = round(time.monotonic() - began)
    print(f"[desk] {name}: {times[name] / 60:.1f} min", flush=True)


def build(spec: ImageSpec, force: bool = False, promote_it: bool = True) -> str:
    """A new build of a macOS image (images.build for installer "macos"), made from nothing, and its
    version: reims-ctl fetches Apple's recovery image and makes the VM's OpenCore images; Recovery's
    Terminal erases the system disk and starts the install with desk's package, which makes the
    installed system desk's guest at its first boot instead of Setup Assistant; then the Command Line
    Tools, the consents for SSH and a check of what the image must have. Each part
    has its time limit, and the times go into meta.json."""
    from . import images
    from .virt import lookup

    link = config.BASE / spec.base_name
    if promote_it and images.current(link) and not force:
        raise DeskError(f"{spec.name} already built (use --force to make a new build)")
    emulator, ctl = qemu(), reims_ctl()
    loader_el, nvram_el, start = _firmware(emulator)
    vspec = replace(spec, base_version=images.new_version())
    name = images.build_domain_name(spec)
    # Left by a build that was killed (the image's lock keeps two builds apart): what it installed is
    # not whole.
    if lookup(name) is not None:
        _stop(name, None)
    for old in config.CACHE.glob(f"desk-{spec.name}-*"):
        try:
            _ctl("delete", old.name, "--yes", timeout=120)
        except DeskError:
            pass  # reims-ctl had not recorded it yet
        shutil.rmtree(old, ignore_errors=True)
    vm = f"desk-{spec.name}-{vspec.base_version}"
    work = config.CACHE / vm
    # Screens and logs, which outlast a build that failed and is deleted.
    logs = config.LOGS / name / str(vspec.base_version)
    logs.mkdir(parents=True)
    times: dict[str, float] = {}
    vspec.base_dir.mkdir(parents=True)
    print(f"[desk] building {spec.name} with {ctl}; screens and logs in {logs}", flush=True)
    try:
        with phase("recovery image and OpenCore (reims-ctl)", times):
            _ctl("create", vm, "--dir", str(work), "--macos", spec.release or "latest", "--prev-lang", "en-US:0",
                 "--graphics", "vmware-svga", "--network", "true", "--ssh-port", "0", "--audio", "false")
            try:
                args = qemu_args(_ctl("command", vm))
            except DeskError as e:
                raise DeskError(f"reims-ctl command gave no QEMU command desk can read: {e}") from None
            _copy(work / "opencore.qcow2", vspec.base_dir / LOADER)
            _ctl("set", vm, "--graphics", "reims-vgpu")
            _copy(work / "opencore.qcow2", vspec.base_dir / METAL_LOADER)
            subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(vspec.base_disk), f"{spec.disk_gb}G"],
                           check=True)
            shutil.copyfile(start, vspec.base_nvram)
            vspec.base_nvram.chmod(0o644)
            vspec.base_xml.write_text(template(vspec, emulator, loader_el, nvram_el, args))
        with phase("install from Recovery", times):
            _install(vspec, name, work / "installer.img", logs)
        facts = _finish(vspec, name, logs, times)
        images._seal(vspec, {"reims_ctl": _ctl("--version").strip(), **facts, "minutes": {
            k: round(v / 60, 1) for k, v in times.items()}})
    except BaseException as e:
        shot = _stop(name, logs)
        shutil.rmtree(vspec.base_dir, ignore_errors=True)
        if isinstance(e, DeskError) and shot and "the last screen" not in str(e):
            raise DeskError(f"{e} (the last screen: {shot})") from None
        if shot:
            print(f"[desk] the last screen: {shot}", file=sys.stderr)
        raise
    finally:
        try:
            _ctl("delete", vm, "--yes", timeout=120)
        except DeskError:
            pass  # not made, or made only in part
        shutil.rmtree(work, ignore_errors=True)
    if promote_it:
        images.promote(link, vspec.base_dir)
    return str(vspec.base_version)


def _stop(name: str, logs: Path | None) -> Path | None:
    """Take a build's VM down, keeping its last screen in LOGS; that screenshot, if there was one."""
    from .virt import lookup

    dom = lookup(name)
    shot = None
    if dom is None:
        return None
    try:
        if dom.isActive():
            if logs:
                shot = logs / "failed.png"
                shot.write_bytes(display.screenshot(dom))
            dom.destroy()
    except Exception as e:  # noqa: BLE001 - it may have stopped meanwhile
        print(f"[desk] warning: {name}: {e}", file=sys.stderr)
    return shot if shot and shot.is_file() else None


def _domain(spec: ImageSpec, name: str, port: int, logs: Path, installer: Path | None = None) -> str:
    """A build's VM: the domain runs get, with VMware's SVGA, the build's own disks and, for the
    install, Apple's recovery image as a third disk, under an overlay. The system disk drops the
    guest's flushes meanwhile, as reims-ctl's does during an install: the build is thrown away whole if
    the host goes down."""
    from .virt import prepare_domain_xml

    xml = prepare_domain_xml(spec.base_xml.read_text(), name=name, disk=spec.base_disk, nvram=spec.base_nvram,
                             ssh_port=port, console_log=logs / "console.log", memory_mib=spec.memory_mib,
                             vcpus=spec.vcpus, graphics="vmware-svga", emulator=qemu(),
                             boot_disk=spec.base_dir / LOADER)
    root = ET.fromstring(xml)
    for d in root.iterfind("devices/disk"):
        driver = d.find("driver")
        if d.find("boot") is None and driver is not None:
            driver.set("cache", "unsafe")
    if installer:
        overlay = installer.with_name("installer-overlay.qcow2")
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(installer), str(overlay)],
                       check=True)
        devices = root.find("devices")
        assert devices is not None  # prepare_domain_xml keeps the template's
        disk = ET.SubElement(devices, "disk", type="file", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type="qcow2")
        ET.SubElement(disk, "source", file=str(overlay))
        ET.SubElement(disk, "target", dev="sdc", bus="sata")
    return ET.tostring(root, encoding="unicode")


def _files(spec: ImageSpec, port: int, token: str) -> dict[str, bytes]:
    """What the install fetches from the host: Recovery's script and desk's package, from the files
    of the image's blocks (unattend_files), filled in."""
    from . import images

    by_name = {Path(f).name: spec.path(f) for f in spec.unattend_files or []}

    def text(name: str) -> str:
        if name not in by_name:
            raise DeskError(f"{spec.name} names no {name} in its unattend_files")
        return (images._fill(spec, by_name[name].read_text(), name).replace("@DESK_PORT@", str(port))
                .replace("@DESK_TOKEN@", token).replace("@DISK_BYTES@", str(spec.disk_gb << 30))
                .replace("@KCPASSWORD@", base64.b64encode(kcpassword(spec.user)).decode()))

    package = flat_package("local.desk.provision", {
        "postinstall": (0o100755, text("postinstall").encode()),
        "firstboot.sh": (0o100755, text("firstboot.sh").encode()),
    })
    return {"recovery.sh": text("recovery.sh").encode(), "desk.pkg": package}


def _install(spec: ImageSpec, name: str, installer: Path, logs: Path) -> None:
    """Boot Apple's recovery image, open its Terminal (Shift-Command-T) and type the line that fetches
    and runs desk's script: it erases the system disk and starts startosinstall with desk's package.
    The install restarts the VM a few times; the package's first boot makes the system desk's guest
    and powers it off."""
    from .virt import conn, free_port, lookup

    reports = Reports({}, logs)
    try:
        reports.files.update(_files(spec, reports.port, reports.token))
        dom = conn().createXML(_domain(spec, name, free_port(), logs, installer), 0)
        wait_for(dom, "macOS Recovery", drawn_and_still(), RECOVERY_WAIT, logs)
        line = (f"curl -fsS http://$(route -n get default|awk '/gateway/{{print $2}}'):{reports.port}/"
                f"{reports.token}/recovery.sh|sh")
        for attempt in (1, 2):
            # Its first keys may come before Recovery takes them; once more if they did.
            display.key(dom, "shift+cmd+t")
            time.sleep(5)
            display.type_text(dom, line, layout="us")
            display.key(dom, "ret")
            try:
                wait_for(dom, "Recovery's Terminal fetching desk's script", lambda _: "recovery.sh" in reports.fetched,
                         SCRIPT_WAIT, logs)
                break
            except DeskError:
                if attempt == 2:
                    raise

        shown = [""]

        def installed(png: bytes | None) -> bool:
            failed(reports, logs)
            progress = (reports.said("firstboot") or reports.said("recovery")).strip()[-80:]
            if progress != shown[0]:
                shown[0] = progress
                print(f"[desk] guest: {progress}", flush=True)
            return png is None and lookup(name) is None

        wait_for(dom, "the installed system's first boot powering it off", installed, INSTALL_WAIT, logs)
        failed(reports, logs)
        if reports.ended("firstboot") != "desk: done":
            raise DeskError(f"the VM powered off before the first boot said it was done (Recovery's log: "
                            f"{logs / 'recovery.log'}, the first boot's: {logs / 'firstboot.log'})")
    finally:
        reports.close()


def failed(reports: Reports, logs: Path) -> None:
    """DeskError with the line of a script of the install that says it failed."""
    for script in ("recovery", "firstboot"):
        ended = reports.ended(script)
        if ended.startswith("desk: failed"):
            raise DeskError(f"the install failed in its {script} script: {ended.removeprefix('desk: failed: ')} "
                            f"(its log: {logs / script}.log)")


def _finish(spec: ImageSpec, name: str, logs: Path, times: dict[str, float]) -> dict[str, str]:
    """Boot the installed system as runs do, without the recovery image, and over SSH: the install
    scripts (the Command Line Tools, desk's helper), the consents for accessibility and disk access,
    the checks of what the image must have; then let it settle and power it off. What it is, for
    meta.json."""
    from . import guest, images
    from .virt import conn, free_port

    port = free_port()
    with phase("first boot of the installed system", times):
        dom = conn().createXML(_domain(spec, name, port, logs), 0)
        if not images._boot_and_wait_ssh(dom, port, spec, logs, timeout=FIRST_BOOT_WAIT):
            raise DeskError(f"the installed system went away while booting; last screen: {logs / 'last-boot.png'}")
        guest.wait_ready(port, spec.user, spec.cmd(spec.ready))
        # The account's first login sets up its Dock and caches: minutes on a busy host, where a run's
        # takes seconds.
        wait_desktop(dom, timeout=FIRST_BOOT_WAIT)
    with phase("Command Line Tools and desk's helper (install.sh)", times):
        helper = next((spec.path(f) for f in spec.unattend_files or [] if Path(f).name == "axdump.swift"), None)
        if helper is None:
            raise DeskError(f"{spec.name} names no axdump.swift in its unattend_files")
        r = guest.ssh_run(port, spec.root_user, "mkdir -p /tmp/desk-install && cat > /tmp/desk-install/axdump.swift",
                          input=helper.read_bytes(), capture=True, timeout=60)
        guest.connected(r, "the helper's source could not be copied into the guest")
        images.run_scripts(spec, port, spec.install or [], {}, timeout=CLT_TIMEOUT)
    with phase("accessibility consent", times):
        consent(dom, spec, port, logs)
    with phase("Full Disk Access for Remote Login", times):
        disk_access(dom, spec, port, logs)
    with phase("checks", times):
        facts = verify(spec, port)
    with phase("settling", times):
        settle(dom, spec)
    images._power_off(dom, spec, port, timeout=SHUTDOWN_WAIT, after="once the image was made")
    return facts


def settle(dom, spec: ImageSpec) -> None:
    """Until the guest stays calm for calm_seconds, as `desk selftest` wants it after a start: what
    macOS does in the background after its install (Spotlight, caches) it then does once, here,
    instead of in every run, which boots this disk cold. Not calm within SETTLE_WAIT: said, and the
    selftest judges."""
    from . import calm

    deadline = time.monotonic() + SETTLE_WAIT
    while True:
        average, peak = calm.watch(dom, spec.calm_seconds or 60)
        if average < calm.AVERAGE and peak < calm.PEAK:
            return
        if time.monotonic() > deadline:
            print(f"[desk] warning: the guest was still working after {SETTLE_WAIT // 60} min ({average:.2f} vCPUs "
                  f"on average, {peak:.2f} in its busiest {calm.WINDOW} s)", file=sys.stderr)
            return


def _guest(port: int, user: str, command: str, timeout: float = 120, stdin: bytes = b"") -> str:
    """A command in the guest over SSH and its output; DeskError with its errors where it fails."""
    from . import guest

    r = guest.ssh_run(port, user, guest.macos_command([command], limit=timeout), input=stdin, capture=True,
                      timeout=timeout + 30)
    guest.connected(r, "the guest did not answer over SSH")
    if r.returncode != 0:
        raise DeskError(f"`{command}` failed ({r.returncode}): {r.stderr.decode(errors='replace').strip()[-300:]}")
    return r.stdout.decode(errors="replace")


def _text(png: bytes, port: int) -> list[tuple[int, int, int, int, str]]:
    """The text in a screenshot, as Vision reads it in the guest (axdump --text): x, y, width, height
    in pixels and the text, each."""
    out = _guest(port, "desk", "cat > /tmp/desk-screen.png && /usr/local/bin/axdump --text /tmp/desk-screen.png",
                 stdin=png)
    found = []
    for line in out.splitlines():
        x, y, w, h, text = line.split("\t", 4)
        found.append((int(x), int(y), int(w), int(h), text))
    return found


def _windows(port: int) -> list[tuple[str, int, int, int, int]]:
    """The windows on the guest's screen (axdump --windows), the frontmost first: owner, x, y, width,
    height, in points, which are the screenshot's pixels at the scale of VMware's SVGA."""
    found = []
    for line in _guest(port, "desk", "/usr/local/bin/axdump --windows").splitlines():
        kind, *fields = line.split("\t")
        if kind == "window":
            owner, _layer, x, y, w, h = fields
            found.append((owner, int(x), int(y), int(w), int(h)))
    return found


def _trusted(port: int) -> bool:
    return "AXIsProcessTrusted: true" in _guest(port, "desk", "/usr/local/bin/axdump com.apple.finder 0 || true")


def _wait_text(
    dom, port: int, logs: Path, text: str, *, exact: bool = True
) -> tuple[int, int, int, int]:
    """The box of a label or button in System Settings, in the build's SVGA pixels."""
    found = []

    def ready(png: bytes | None) -> bool:
        for x, y, w, h, label in _text(png, port) if png else []:
            if label.strip() == text if exact else text in label:
                found.append((x, y, w, h))
                return True
        return False

    wait_for(dom, f"'{text}' on the screen", ready, CONSENT_WAIT, logs)
    return found[0]


def _settings_right(windows: list[tuple[str, int, int, int, int]]) -> int:
    # The frontmost System Settings window: a sheet, when one is open.
    for owner, x, _, w, _ in windows:
        if owner == "System Settings":
            return x + w
    raise DeskError("System Settings has no window on the screen")


def consent(dom, spec: ImageSpec, port: int, logs: Path) -> None:
    """The consent to read the accessibility tree over SSH, given as a person gives it, with SIP on:
    macOS asks for it once a program started over SSH asks (axdump --prompt), for the client TCC holds
    responsible, sshd-keygen-wrapper; Privacy & Security then lists it switched off, and switching it on
    asks for the account's password. Clicked where the text Vision reads in screenshots and the
    windows on the screen put the button and the switch; whether it took, the guest says (axdump)."""
    if _trusted(port):
        return
    _guest(port, "desk", "/usr/local/bin/axdump --prompt || true")
    x, y, w, h = _wait_text(dom, port, logs, "Open System Settings", exact=False)
    display.click(dom, x + w // 2, y + h // 2)
    # The row's label alone: the question names sshd-keygen-wrapper too, in quotes and a sentence.
    x, y, w, h = _wait_text(dom, port, logs, "sshd-keygen-wrapper")
    windows = _windows(port)
    # The switch ends the row, at the right of the list: clicked from the window's edge inwards until
    # a window asks for the password (a click beside the switch only selects the row).
    asked = False
    for at in range(_settings_right(windows) - 20, x + w, -12):
        display.click(dom, at, y + h // 2)
        time.sleep(1.5)
        if any(win[0] != "Window Server" and win not in windows for win in _windows(port)):
            asked = True
            break
    if not asked:
        shot = logs / "consent.png"
        shot.write_bytes(display.screenshot(dom))
        raise DeskError(f"no click on the row of sshd-keygen-wrapper asked for the password; the screen: {shot}")
    display.type_text(dom, spec.user, layout="us")
    display.key(dom, "ret")
    deadline = time.monotonic() + CONSENT_WAIT
    while not _trusted(port):
        if time.monotonic() > deadline:
            shot = logs / "consent.png"
            shot.write_bytes(display.screenshot(dom))
            raise DeskError(f"the accessibility consent did not take within {CONSENT_WAIT} s; the screen: {shot}")
        time.sleep(2)
    # Not osascript, which would make macOS ask whether sshd-keygen-wrapper may control them.
    _guest(port, "desk", "pkill -x 'System Settings'; pkill -x universalAccessAuthWarn; true")


def disk_access(dom, spec: ImageSpec, port: int, logs: Path) -> None:
    """Give SSH Full Disk Access through Sharing. The checks below ask both accounts over SSH."""
    _guest(
        port,
        spec.user,
        "open 'x-apple.systempreferences:com.apple.Sharing-Settings.extension?RemoteLogin'",
    )
    # The link opens Sharing at the top. Scroll to the bottom before locating Remote Login.
    x, y, w, h = _wait_text(dom, port, logs, "Printer Sharing")
    display.scroll(dom, x + w // 2, y + h // 2, 18)
    _wait_text(dom, port, logs, "Local hostname")
    _, y, _, h = _wait_text(dom, port, logs, "Remote Login")
    # The info button is to the right of the switch that would turn off SSH.
    display.click(dom, _settings_right(_windows(port)) - 40, y + h // 2)
    label = "Allow full disk access for remote users"
    _, y, _, h = _wait_text(dom, port, logs, label)
    display.click(dom, _settings_right(_windows(port)) - 48, y + h // 2)
    _wait_text(dom, port, logs, "Modify Settings")
    display.type_text(dom, spec.user, layout="us")
    display.key(dom, "ret")
    # The password dialog covers the label until the sheet is back.
    _wait_text(dom, port, logs, label)
    _guest(port, spec.user, "pkill -x 'System Settings'")


def verify(spec: ImageSpec, port: int) -> dict[str, str]:
    """What the image must have, asked of the guest; DeskError naming what it lacks. What it is, for
    meta.json."""
    test = ("printf '#include <stdio.h>\\nint main(void){puts(\"c\");}\\n' > /tmp/u.c && "
            "printf 'print(\"swift\")\\n' > /tmp/u.swift && cd /tmp && "
            "clang -arch x86_64 -arch arm64 -o u-c u.c && "
            "swiftc -target x86_64-apple-macos26 -o u-x u.swift && swiftc -target arm64-apple-macos26 -o u-a u.swift && "
            "lipo -create -output u-swift u-x u-a && lipo -archs u-c && lipo -archs u-swift && ./u-c && ./u-swift && "
            "rm -f u.c u.swift u-c u-x u-a u-swift")
    asked = {
        "SIP": ("root", "csrutil status", "System Integrity Protection status: enabled."),
        "Full Disk Access over SSH": (spec.user, "ls ~/Documents ~/Desktop ~/Downloads >/dev/null && echo yes", "yes"),
        "root's access over SSH": (spec.root_user, "ls /Users/desk/Documents >/dev/null && echo yes", "yes"),
        "sudo without a password": ("desk", "sudo -n true && echo yes", "yes"),
        "logged in automatically": ("root", "stat -f %Su /dev/console", "desk"),
        "no sleep": ("root", "pmset -g | awk '$1 == \"sleep\" {print $2}'", "0"),
        "no updates fetched or installed": ("root", "for k in AutomaticDownload AutomaticallyInstallMacOSUpdates "
                                                    "ConfigDataInstall CriticalUpdateInstall; do defaults read "
                                                    "/Library/Preferences/com.apple.SoftwareUpdate $k; done; "
                                                    "defaults read /Library/Preferences/com.apple.commerce AutoUpdate",
                                            "0\n0\n0\n0\n0"),
        "its own host name": ("root", "scutil --get LocalHostName", "desk-macos"),
        "universal binaries (clang, swiftc)": ("desk", test, "x86_64 arm64\nx86_64 arm64\nc\nswift"),
    }
    missing = []
    for what, (user, command, want) in asked.items():
        try:
            got = _guest(port, user, command, timeout=300).strip()
        except DeskError as e:
            got = str(e)
        if got != want:
            missing.append(f"{what}: {got[-200:]!r}")
    tree = _guest(port, "desk", "/usr/local/bin/axdump com.apple.finder 2 || true")
    if "AXIsProcessTrusted: true" not in tree or "AXMenuBar" not in tree:
        missing.append(f"Finder's accessibility tree over SSH: {tree[-200:]!r}")
    if missing:
        raise DeskError("the image lacks " + "; ".join(missing))
    return {"macos": _guest(port, "root", "sw_vers -productVersion").strip() + " "
            + _guest(port, "root", "sw_vers -buildVersion").strip(),
            "command_line_tools": _guest(port, "root", "pkgutil --pkg-info=com.apple.pkg.CLTools_Executables | "
                                                     "awk '/^version/ {print $2}'").strip()}


def screen(spec: ImageSpec) -> tuple[str, str | None]:
    """A run's screen and QEMU, said once; "" and None for other guests. Asked before the state lock
    is taken, as vulkaninfo takes a moment."""
    if spec.family != "macos":
        return "", None
    chosen, why = graphics()
    emulator = qemu()
    print(f"[desk] macOS screen: {chosen} ({why})")
    return chosen, emulator


def wait_desktop(dom, timeout: float = DESKTOP_WAIT) -> None:
    """Until the screen shows the desktop and holds still: macOS starts Dock and Finder well before
    it draws them, and a boot screen holds still too."""
    deadline = time.monotonic() + timeout
    while True:
        png = display.screenshot(dom)
        width, height = display.png_size(png)
        if len(png) >= DRAWN * width * height:
            break
        if time.monotonic() > deadline:
            raise DeskError(f"macOS did not draw its desktop within {timeout:.0f} s of Dock and Finder starting")
        time.sleep(1)
    _, still = display.wait_stable(dom, timeout=max(30.0, deadline - time.monotonic()), interval=1.0)
    if not still:
        print("[desk] warning: the macOS desktop was still changing when the run was handed over", file=sys.stderr)


# What a fork built on the host links that the host may lack, and the packages with it (Arch, Fedora).
LIBRARIES = {"libspice-server.so.1": ("spice", "spice-server"), "libcacard.so.0": ("libcacard", "libcacard")}


def _label(path: Path) -> str:
    """The SELinux type of a file: unconfined_u:object_r:qemu_exec_t:s0 -> qemu_exec_t."""
    try:
        context = os.getxattr(path, "security.selinux").decode(errors="replace").rstrip("\0")
    except OSError:
        return ""
    return context.split(":")[2] if context.count(":") >= 3 else ""


def _enforcing(flag: Path = Path("/sys/fs/selinux/enforce")) -> bool:
    try:
        return flag.read_text().strip() == "1"
    except OSError:
        return False


def _starts(path: Path, family: str | None) -> tuple[str, str | None]:
    """The fork's version line, or why it does not start and what makes it start."""
    try:
        r = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "", f"the fork {path} does not start ({e})"
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().splitlines()[0], None
    said = r.stderr.strip()[-300:] or f"exit {r.returncode}"
    libs = [lib for lib in LIBRARIES if lib in said]
    if not libs:
        return "", f"the fork {path} does not start ({said}): it was built for another system, build it on this one"
    arch, fedora = (" ".join(LIBRARIES[lib][i] for lib in libs) for i in (0, 1))
    fix = (f"sudo pacman -S --needed {arch}" if family == "arch" else f"sudo dnf install {fedora}" if family == "fedora"
           else f"Arch: sudo pacman -S --needed {arch}; Fedora: sudo dnf install {fedora}")
    return "", f"the fork {path} does not start, as it lacks {', '.join(libs)} ({said}): {fix}"


def check(family: str | None) -> tuple[str, list[str]]:
    """What desk doctor says of macOS guests, and the problems, each with what fixes it: those of
    the fork only where the host names one, as a host without macOS guests needs none of this;
    the kernel's, /dev/udmabuf's and Vulkan's only where runs would get Metal, which needs them."""
    if not config.MACOS_QEMU:
        return f"no QEMU of reims-vgpu named here ({SETUP}), so no macOS runs", []
    path = Path(config.MACOS_QEMU).expanduser()
    problems = []
    if not path.is_file():
        problems.append(f"macos_qemu names {path}, which does not exist: {SETUP} with the path of the fork's "
                        "bin/qemu-system-x86_64")
        said = "missing"
    elif not os.access(path, os.X_OK):
        problems.append(f"macos_qemu names {path}, which this user may not run: chmod u+x -- {path}")
        said = "not executable"
    else:
        said, problem = _starts(path, family)
        problems += [problem] if problem else []
    parts = [f"fork {path}" + (f" ({said})" if said else "")]
    if path.is_file() and _enforcing():
        if _label(path) != "qemu_exec_t":
            problems.append(f"{path} has the SELinux type {_label(path) or 'none'}, which libvirt's QEMU (svirt_t) "
                            f"cannot run: chcon -t qemu_exec_t -- {path}")
        # The ROMs and firmware QEMU loads, each of which svirt_t must be let read.
        share = path.parent.parent / "share" / "qemu"
        unread = [p for p in ([share, *sorted(share.rglob("*"))] if share.is_dir() else [])
                  if _label(p) not in ("usr_t", "virt_content_t")]
        if unread:
            problems.append(f"{len(unread)} files in {share} ({unread[0].name}: {_label(unread[0]) or 'none'}) have a "
                            f"SELinux type libvirt's QEMU (svirt_t) cannot read: chcon -R -t usr_t -- {share.parent}")
    parts.append(_ctl_line(problems))
    try:
        screen, why = graphics()
    except DeskError as e:
        screen, why = "", str(e)
    parts.append(f"runs get {screen} ({why})" if screen else "the screen of runs is not known")
    if not screen:
        problems.append(f"no macOS run can start: {why}")
    if screen == "metal":
        # Asked even where the host forces Metal, which then chose without Vulkan.
        try:
            devices = _vulkan()
        except DeskError as e:
            problems.append(f"macOS runs get Metal here, which runs on Vulkan, and Vulkan does not work ({e}): install "
                            "vulkan-tools and the Vulkan driver of the host's GPU, or set macos_graphics = "
                            f"\"vmware-svga\" in {CONFIG_FILE}")
        else:
            gpus = [name for name, kind in devices if kind in GPU_TYPES]
            parts.append(f"Vulkan: {', '.join(name for name, _ in devices)}")
            if not gpus and _enforcing():
                problems.append(f"macOS runs get Metal here, and Vulkan has no GPU, so Metal would run on the CPU, whose "
                                "compiled code SELinux does not let libvirt's QEMU (svirt_t) run (execmem): set "
                                f"macos_graphics = \"vmware-svga\" in {CONFIG_FILE}")
    m = re.match(r"(\d+)\.(\d+)", os.uname().release)
    kernel = (int(m[1]), int(m[2])) if m else (0, 0)
    udmabuf = UDMABUF
    metal = []
    if kernel < KERNEL:
        metal.append(f"kernel {'.'.join(map(str, kernel))} is older than {'.'.join(map(str, KERNEL))}")
    if not udmabuf.exists():
        metal.append(f"no {udmabuf} (sudo modprobe udmabuf)")
    elif not os.access(udmabuf, os.R_OK | os.W_OK):
        metal.append(f"{udmabuf} is not open to this user (sudo usermod -aG {udmabuf.group()} $USER, then log in again)")
    parts.append("Metal: " + ("; ".join(metal) if metal else f"kernel {'.'.join(map(str, kernel))} and {udmabuf} as it needs"))
    if screen == "metal":
        problems += [f"macOS runs get Metal here, and {m}" for m in metal]
        parts += memory_notes(_memory_mib() if not metal else None)
    return "; ".join(parts), problems


def _number(path: Path) -> int | None:
    try:
        return int(path.read_text().strip())
    except (OSError, ValueError):
        return None


def _nvidia() -> bool:
    """Whether the host has a GPU of NVIDIA's (its PCI vendor id), as reims-ctl asks it."""
    for vendor in DRM.glob("*/device/vendor"):
        try:
            if vendor.read_text().strip() == NVIDIA:
                return True
        except OSError:
            pass
    return False


def _memory_mib() -> int | None:
    """The most memory a macOS image defined here gives its runs; None where there is none."""
    sizes = []
    try:
        for name in config.list_images():
            try:
                spec = config.load_image(name)
            except DeskError:
                continue
            if spec.family == "macos":
                sizes.append(spec.memory_mib)
    except DeskError:
        pass
    return max(sizes, default=None)


def memory_notes(memory_mib: int | None) -> list[str]:
    """What the host's memory settings cost runs with Metal, as reims-ctl doctor says it: notes, not
    problems, as the runs work either way. vm.max_map_count only for the memory of a macOS image
    defined here, on an NVIDIA GPU, once /dev/udmabuf opens (memory_mib None otherwise)."""
    notes = []
    ms = _number(MIN_TTL)
    if ms:
        notes.append(f"note: lru_gen min_ttl_ms is {ms}, so where the kernel cannot keep the pages used in the last "
                     f"{ms} ms it kills a process, which can be a run's QEMU, also with RAM free: echo 0 | sudo tee "
                     f"{MIN_TTL} turns that off, the line 'w {MIN_TTL} - - - - 0' in a file in /etc/tmpfiles.d keeps it off")
    count = _number(MAX_MAP_COUNT)
    if memory_mib and count is not None and _nvidia():
        want = memory_mib * 256 + 16_384 + 8_192
        if count < want:
            notes.append(f"note: vm.max_map_count is {count}, so the NVIDIA GPU gets copies of a {memory_mib // 1024} GiB "
                         f"guest's memory past about {max(count - 24_576, 0) // 256} MiB, which is slower: sudo sysctl "
                         f"-w vm.max_map_count={max(1 << (want - 1).bit_length(), 1 << 20)}, and a file in "
                         "/etc/sysctl.d keeps it")
    return notes


def _ctl_line(problems: list[str]) -> str:
    """What doctor says of the reims-ctl builds take: a problem where the host names one that does not
    run; none where it names none, which only building a macOS image needs."""
    try:
        ctl = reims_ctl()
    except DeskError as e:
        if config.MACOS_CTL:
            problems.append(str(e))
            return "reims-ctl missing"
        return f"no reims-ctl, which building a macOS image needs ({SETUP_CTL})"
    try:
        r = subprocess.run([ctl, "--version"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        r = subprocess.CompletedProcess([], 1, "", str(e))
    if r.returncode != 0 or not r.stdout.strip():
        problems.append(f"{ctl} does not start ({(r.stderr.strip() or f'exit {r.returncode}')[-300:]}), so no macOS "
                        f"image can be built: {SETUP_CTL} with a reims-ctl of the fork's build")
        return f"reims-ctl {ctl} (does not start)"
    return f"builds with {ctl} ({r.stdout.strip().splitlines()[0]})"


def refuse(spec: ImageSpec, message: str) -> None:
    """DeskError with `message`, which says what to do instead, for what desk does not do with macOS guests."""
    if spec.family == "macos":
        raise DeskError(message)


NO_USB = ("desk hands no USB devices to macOS guests, nor the usbvfiod controller: test USB devices on a Linux or "
          "Windows guest")


def check_up(spec: ImageSpec, displays: int = 1, resolution: tuple[int, int] | None = None, scale: int | None = None,
             usbvfiod: bool = False, usb: list[str] | None = None, disks: list | None = None) -> None:
    """What `desk up` of a macOS image refuses before it starts a VM."""
    if spec.family != "macos":
        return
    if displays != 1 or resolution or scale:
        raise DeskError("a macOS run has one monitor, at the size macOS sets: leave out --displays, --resolution and "
                        "--scale")
    if usbvfiod or usb:
        raise DeskError(NO_USB)
    if disks:
        check_disk(graphics()[0])


def check_disk(screen: str) -> None:
    """desk disk add on a run with this screen: refused on macOS ones."""
    if screen in MACOS_GRAPHICS:
        raise DeskError("desk plugs no extra disks into macOS guests" + (
            ": with Metal their devices sit on the root bus, where nothing is plugged in while the guest runs"
            if screen == "metal" else ": macOS does not see a disk plugged into a PCIe root port while it runs")
            + "; copy files with desk push instead")

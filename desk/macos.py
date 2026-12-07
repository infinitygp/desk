"""macOS guests: x86-64 macOS 26 on the QEMU of reims-vgpu (docs/macos.md).

The fork is the host's (`macos_qemu` in config.toml, or $DESK_MACOS_QEMU), as is everything Apple's:
an image is made from the disks of a reims-ctl VM installed outside desk, and the QEMU arguments
libvirt has no element for (the CPU model, the SMC and its key, SMBIOS) come from the command that
VM was last started with. A run's screen is VMware's SVGA, or reims-vgpu's Metal device where Vulkan
has a GPU; `macos_graphics` forces one. Runs always boot cold."""

import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

from . import config, display
from .config import CONFIG_FILE, MACOS_GRAPHICS, DeskError, ImageSpec

# In a build next to disk.qcow2: OpenCore's disk, the guest's boot loader. Runs get an overlay of it.
LOADER = "opencore.qcow2"
# Vulkan devices that are a GPU; llvmpipe is PHYSICAL_DEVICE_TYPE_CPU.
GPU_TYPES = ("PHYSICAL_DEVICE_TYPE_DISCRETE_GPU", "PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU",
             "PHYSICAL_DEVICE_TYPE_VIRTUAL_GPU")
# reims-vgpu wants this kernel at least: older ones hand an AMD GPU wrong pages of the guest.
KERNEL = (7, 2)
# Through which reims-vgpu shares the guest's memory with the GPU.
UDMABUF = Path("/dev/udmabuf")
# The boot screen (black, the logo, a progress bar) packs into about 0.005 bytes a pixel as PNG, the
# desktop into 0.1 and more.
DRAWN = 0.02
# Seconds from Dock and Finder to the desktop on screen; measured: 11-29 s on vmware-svga.
DESKTOP_WAIT = 180.0
# Copying a VM's disk (55 GB) took 6 minutes; this only ends a copy that hangs.
COPY_TIMEOUT = 3 * 3600
SETUP = f"macos_qemu = \"/path/to/qemu-system-x86_64\" in {CONFIG_FILE} (or $DESK_MACOS_QEMU)"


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


def _reims_vm(spec: ImageSpec) -> tuple[Path, Path, list[str], Path]:
    """The system disk, OpenCore's disk and the QEMU arguments of the image's reims-ctl VM, and the
    log they were read from."""
    f = config._image_file(spec.name)
    if not spec.reims_vm:
        raise DeskError(f"{spec.name} is made from the disks of a reims-ctl VM installed outside desk, and {f} names "
                        "none: reims_vm = \"/path/to/the/vm\" (docs/macos.md says how to prepare one)")
    vm = Path(spec.reims_vm).expanduser()
    try:
        with (vm / "vm.toml").open("rb") as fh:
            settings = tomllib.load(fh)
        disk, loader = vm / settings["disk"], vm / settings["q35"]["opencore"]
    except (OSError, tomllib.TOMLDecodeError, KeyError, TypeError) as e:
        raise DeskError(f"reims_vm = {spec.reims_vm!r} in {f} is no reims-ctl VM directory with a vm.toml naming its "
                        f"disk and OpenCore image ({e})") from None
    log = vm / "logs" / "qemu.log"
    try:
        args = qemu_args(log.read_text(errors="replace"))
    except (OSError, DeskError) as e:
        raise DeskError(f"the QEMU command of the reims-ctl VM {vm} cannot be read from {log}, which reims-ctl writes at "
                        f"every start ({e}): start the VM once with reims-ctl, then build again") from None
    for p in (disk, loader):
        if not p.is_file():
            raise DeskError(f"{p} is missing; the reims-ctl VM {vm} is not whole")
    return disk, loader, args, log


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
        ET.SubElement(disk, "target", dev=dev, bus="sata")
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
    # A new image without the VM's snapshots; a running VM's disk is refused (QEMU's lock).
    try:
        r = subprocess.run(["qemu-img", "convert", "-p", "-O", "qcow2", str(src), str(dst)], stderr=subprocess.PIPE,
                           text=True, timeout=COPY_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DeskError(f"copying {src} did not end within {COPY_TIMEOUT // 3600} h") from None
    if r.returncode != 0:
        raise DeskError(f"copying {src} failed: {r.stderr.strip()[-300:]} (is the VM still running?)")


def build(spec: ImageSpec, force: bool = False, promote_it: bool = True) -> str:
    """A build of a macOS image from its reims-ctl VM (images.build for installer "reims-vm"): copies
    of both disks, the system's UEFI firmware with fresh variables, the domain; its version."""
    from . import images

    link = config.BASE / spec.base_name
    if promote_it and images.current(link) and not force:
        raise DeskError(f"{spec.name} already built (use --force to make a new build)")
    disk, loader, args, log = _reims_vm(spec)
    emulator = qemu()
    loader_el, nvram_el, start = _firmware(emulator)
    vspec = replace(spec, base_version=images.new_version())
    vspec.base_dir.mkdir(parents=True)
    try:
        print(f"[desk] copying the disks of {spec.reims_vm} into {vspec.base_dir}", flush=True)
        _copy(loader, vspec.base_dir / LOADER)
        _copy(disk, vspec.base_disk)
        shutil.copyfile(start, vspec.base_nvram)
        vspec.base_nvram.chmod(0o644)
        vspec.base_xml.write_text(template(vspec, emulator, loader_el, nvram_el, args))
        images._seal(vspec, {"disk_from": str(disk), "qemu_args_from": str(log)})
    except BaseException:
        shutil.rmtree(vspec.base_dir, ignore_errors=True)
        raise
    if promote_it:
        images.promote(link, vspec.base_dir)
    return str(vspec.base_version)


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
    return "; ".join(parts), problems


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

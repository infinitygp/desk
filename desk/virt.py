"""libvirt connection and domain XML handling."""

import json
import socket
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import libvirt
import libvirt_qemu

from .config import URI, DeskError, NotDone

libvirt.registerErrorHandler(lambda _ctx, _err: None, None)

QEMU_NS = "http://libvirt.org/schemas/domain/qemu/1.0"
ET.register_namespace("qemu", QEMU_NS)

_conn: libvirt.virConnect | None = None


def conn() -> libvirt.virConnect:
    global _conn
    if _conn is None:
        try:
            _conn = libvirt.open(URI)
        except libvirt.libvirtError as e:
            raise DeskError(f"cannot connect to {URI}: {e}") from e
    return _conn


def close() -> None:
    """Finish the RPC exchange before interpreter shutdown drops the socket."""
    global _conn
    connection, _conn = _conn, None
    if connection is not None:
        connection.close()


def lookup(name: str) -> libvirt.virDomain | None:
    try:
        return conn().lookupByName(name)
    except libvirt.libvirtError:
        return None


def qmp(dom: libvirt.virDomain, execute: str, **arguments) -> object:
    cmd = {"execute": execute}
    if arguments:
        cmd["arguments"] = arguments
    reply = json.loads(libvirt_qemu.qemuMonitorCommand(dom, json.dumps(cmd), 0))
    if "error" in reply:
        raise DeskError(f"QMP {execute}: {reply['error'].get('desc', reply['error'])}")
    return reply.get("return")


def agent(dom: libvirt.virDomain, execute: str, timeout: int = 10, **arguments) -> object:
    cmd = {"execute": execute}
    if arguments:
        cmd["arguments"] = arguments
    try:
        reply = json.loads(libvirt_qemu.qemuAgentCommand(dom, json.dumps(cmd), timeout, 0))
    except libvirt.libvirtError as e:
        raise DeskError(f"guest agent {execute}: {e}") from e
    return reply.get("return")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def discard_disk(path: Path) -> None:
    """Keep the original create or attach error if cleanup also fails."""
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        print(f"[desk] warning: could not remove {path}: {e}", file=sys.stderr)


def qemu_img_create(
    path: Path, label: str, *, size: str | None = None, backing: Path | None = None
) -> None:
    what = f"qemu-img create for {label}"
    args = ["-F", "qcow2", "-b", str(backing)] if backing else []
    args.append(str(path))
    if size:
        args.append(size)
    try:
        # Reserve the name before letting qemu-img write it or cleanup remove it.
        path.touch(exist_ok=False)
    except OSError as e:
        raise NotDone(f"{what}: {e}") from e
    try:
        subprocess.run(
            ["qemu-img", "create", "-q", "-f", "qcow2", *args],
            check=True,
            stderr=subprocess.PIPE,
            timeout=60,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        discard_disk(path)
        if isinstance(e, subprocess.TimeoutExpired):
            raise NotDone(f"{what} timed out after {e.timeout}s") from e
        if isinstance(e, OSError):
            raise NotDone(f"{what}: {e}") from e
        why = " ".join((e.stderr or b"").decode(errors="replace").split())[-500:]
        raise NotDone(
            f"{what} failed (exit {e.returncode})" + (f": {why}" if why else "")
        ) from e


def qemu_img_overlay(backing: Path, overlay: Path) -> None:
    qemu_img_create(overlay, f"overlay {overlay.name}", backing=backing)


def backing_files(disk: Path, *, timeout: float | None = None) -> list[Path]:
    """`disk` and every image below it; [] when it cannot be read (e.g. half deleted)."""
    r = subprocess.run(["qemu-img", "info", "-U", "--backing-chain", "--output=json", str(disk)],
                       capture_output=True, timeout=timeout)
    if r.returncode != 0:
        return []
    return [Path(i["filename"]).resolve() for i in json.loads(r.stdout)]


def reflink_copy(src: Path, dst: Path) -> None:
    subprocess.run(["cp", "--reflink=auto", str(src), str(dst)], check=True)


def prepare_domain_xml(
    template: str, *, name: str, disk: Path, nvram: Path, ssh_port: int, console_log: Path,
    keep_uuid: bool = False, vnc_password: str | None = None, agent_ports: tuple[int, int] | None = None,
    sound: str | None = None, displays: int = 1, resolution: tuple[int, int] | None = None,
    memory_mib: int | None = None, vcpus: int | None = None, shared_memory: bool = False,
    vnc_dir: Path | None = None, graphics: str | None = None, emulator: str | None = None,
    boot_disk: Path | None = None,
) -> str:
    """Turn the golden image's domain XML into a per-run transient domain.

    Works both on the build domain's inactive XML and on the XML stored inside a
    save image, so the guest-visible hardware stays identical between them.

    `graphics` ("vmware-svga" or "metal") makes it the domain of a macOS guest (_macos), whose
    template carries QEMU arguments of its own; `boot_disk` takes the place of the template's disk
    with a boot order (OpenCore's, beside the system disk), `emulator` of its QEMU.
    """
    root = ET.fromstring(template)
    root.find("name").text = name
    # The install's size is only where the build started; the image's settings and the run say
    # what the guest gets.
    if memory_mib:
        for tag in ("memory", "currentMemory"):
            el = root.find(tag)
            if el is not None:
                el.set("unit", "KiB")
                el.text = str(memory_mib * 1024)
    vcpu = root.find("vcpu")
    if vcpus and int(vcpu.text) != vcpus:
        vcpu.text = str(vcpus)
        # One socket of that many cores: libvirt makes each vCPU a socket of its own, and Windows 11
        # used four sockets of six. The install's layout stays where the count does (warm states).
        cpu = root.find("cpu")
        if cpu is None:
            cpu = ET.SubElement(root, "cpu")
        for el in cpu.findall("topology"):
            cpu.remove(el)
        ET.SubElement(cpu, "topology", sockets="1", cores=str(vcpus), threads="1")
    uuid_el = root.find("uuid")
    if uuid_el is None:
        uuid_el = ET.SubElement(root, "uuid")
    # The UUID is guest-visible (SMBIOS), so restoring a save image must keep it.
    if not keep_uuid or not uuid_el.text:
        uuid_el.text = str(uuid.uuid4())

    os_el = root.find("os")
    for tag in ("kernel", "initrd", "cmdline"):
        for el in os_el.findall(tag):
            os_el.remove(el)
    os_el.find("nvram").text = str(nvram)

    if shared_memory:
        # Guest RAM in a memfd that other processes may map: a vfio-user device (desk usb controller)
        # does its DMA there. Only the backing changes; a save image's RAM loads into it as well.
        backing = root.find("memoryBacking")
        if backing is None:
            backing = ET.SubElement(root, "memoryBacking")
        for tag in ("source", "access"):
            for el in backing.findall(tag):
                backing.remove(el)
        ET.SubElement(backing, "source", type="memfd")
        ET.SubElement(backing, "access", mode="shared")
    devices = root.find("devices")
    if emulator:
        devices.find("emulator").text = emulator
    for d in devices.findall("disk"):
        if d.get("device") == "disk":
            d.find("source").set("file", str(boot_disk if boot_disk and d.find("boot") is not None else disk))
            # libvirt fills <backingStore> from the qcow2 header itself.
            for bs in d.findall("backingStore"):
                d.remove(bs)
        else:
            devices.remove(d)

    for iface in devices.findall("interface"):
        if iface.get("type") != "user":
            continue
        for pf in iface.findall("portForward"):
            iface.remove(pf)
        pf = ET.SubElement(iface, "portForward", proto="tcp", address="127.0.0.1")
        ET.SubElement(pf, "range", start=str(ssh_port), to="22")
        if agent_ports:
            pf = ET.SubElement(iface, "portForward", proto="tcp", address="127.0.0.1")
            ET.SubElement(pf, "range", start=str(agent_ports[0]), to=str(agent_ports[1]))

    for serial in devices.findall("serial"):
        src = serial.find("source")
        if src is not None:
            src.set("path", str(console_log))
    # A TPM would tie the save image to swtpm state keyed by the original UUID.
    for tag in ("tpm", "graphics"):
        for el in devices.findall(tag):
            devices.remove(el)
    if not keep_uuid:
        # A save image's devices stay: the state restored has them.
        for k in spare_usb_keyboards(root):
            devices.remove(k)
    if not any(i.get("type") == "tablet" for i in devices.findall("input")):
        ET.SubElement(devices, "input", type="tablet", bus="usb")
    if not graphics and not any(c.find("target") is not None and c.find("target").get("name") == "org.qemu.guest_agent.0"
                                for c in devices.findall("channel")):
        # virt-install leaves it out for some OS profiles (win11); the agent needs it.
        ch = ET.SubElement(devices, "channel", type="unix")
        ET.SubElement(ch, "source", mode="bind")
        ET.SubElement(ch, "target", type="virtio", name="org.qemu.guest_agent.0")
    if sound and devices.find("sound") is None:
        # An emulated sound card with no host output: apps get a real audio endpoint to play to
        # (per-app volume, media keys) and nothing is heard.
        snd = ET.SubElement(devices, "sound", model=sound)
        ET.SubElement(snd, "audio", id="1")
        if not any(a.get("id") == "1" for a in devices.findall("audio")):
            ET.SubElement(devices, "audio", id="1", type="none")
    if displays != 1 or resolution:
        # One virtio GPU per monitor: QEMU leaves a GPU's further heads disconnected until a
        # display UI attaches to them (desk has none), and Windows' viogpudo drives one head per
        # GPU anyway. Needs QEMU's virtio-gpu-pci module (qemu-device-display-virtio-gpu-pci).
        # The resolution is the mode each one offers first.
        video = devices.find("video")
        for extra in devices.findall("video")[1:]:
            devices.remove(extra)
        for i in range(displays):
            v = video if i == 0 else ET.SubElement(devices, "video")
            model = v.find("model") if i == 0 else ET.SubElement(v, "model", type="virtio")
            model.set("heads", "1")
            for r in model.findall("resolution"):
                model.remove(r)
            if resolution:
                ET.SubElement(model, "resolution", x=str(resolution[0]), y=str(resolution[1]))
    if vnc_password:
        # For a person to watch (desk view). Loopback only, through an SSH tunnel; the password
        # keeps other local accounts out, since the VMs run under this user. Forced shared: a
        # viewer asking for the display alone would disconnect everybody else watching.
        g = ET.SubElement(devices, "graphics", type="vnc", port="-1", autoport="yes", passwd=vnc_password,
                          sharePolicy="force-shared")
        ET.SubElement(g, "listen", type="address", address="127.0.0.1")
    if graphics:
        _macos(root, graphics)
    else:
        for el in root.findall(f"{{{QEMU_NS}}}commandline"):
            root.remove(el)
    if vnc_dir and displays > 1:
        # libvirt gives a domain one VNC display, which shows the first monitor; QEMU serves the
        # others on sockets of their own (desk view --monitor N), in a directory only this user
        # reaches and SELinux lets QEMU create sockets in (runs.monitor_sockets).
        cmdline = ET.SubElement(root, f"{{{QEMU_NS}}}commandline")
        for i in range(1, displays):
            path = str(vnc_dir / f"{i + 1}.sock").replace(",", ",,")
            ET.SubElement(cmdline, f"{{{QEMU_NS}}}arg", value="-vnc")
            ET.SubElement(cmdline, f"{{{QEMU_NS}}}arg",
                          value=f"unix:{path},id=desk-monitor{i + 1},display=video{i},share=force-shared")

    # Runtime-only details carried over from a live or saved domain.
    for el in root.findall("seclabel"):
        root.remove(el)
    for ch in devices.findall("channel"):
        src = ch.find("source")
        if src is not None and "path" in src.attrib:
            del src.attrib["path"]
        tgt = ch.find("target")
        if tgt is not None and "state" in tgt.attrib:
            del tgt.attrib["state"]
    return ET.tostring(root, encoding="unicode")


def _macos(root: ET.Element, graphics: str) -> None:
    """What a macOS guest needs of its domain, on top of its template's QEMU arguments (CPU, SMC,
    SMBIOS), which stay. macOS has no PS/2 driver, so the PS/2 keyboard and mouse libvirt gives q35
    go and USB ones take the keys and the pointer; behind an xHCI controller of more than 7+7 ports
    macOS finds no USB device at all."""
    features = root.find("features")
    if features is None:
        features = ET.SubElement(root, "features")
    for el in features.findall("ps2"):
        features.remove(el)
    ET.SubElement(features, "ps2", state="off")
    devices = root.find("devices")
    for i in devices.findall("input"):
        if i.get("bus") == "ps2":
            devices.remove(i)
    if not any(i.get("type") == "keyboard" for i in devices.findall("input")):
        ET.SubElement(devices, "input", type="keyboard", bus="usb")
    usb = [c for c in devices.findall("controller") if c.get("type") == "usb"]
    if not usb:
        usb = [ET.SubElement(devices, "controller", type="usb")]
    for c in usb:
        c.set("model", "qemu-xhci")
        c.set("ports", "7")
    # Guest RAM allocated whole at the start: under nested KVM a page touched for the first time is
    # dear, and the boot took twice as long without it.
    backing = root.find("memoryBacking")
    if backing is None:
        backing = ET.SubElement(root, "memoryBacking")
    for tag in ("source", "access", "allocation"):
        for el in backing.findall(tag):
            backing.remove(el)
    ET.SubElement(backing, "source", type="memfd")
    ET.SubElement(backing, "access", mode="shared")
    ET.SubElement(backing, "allocation", mode="immediate", threads=root.findtext("vcpu").strip())
    for v in devices.findall("video"):
        devices.remove(v)
    video = ET.SubElement(devices, "video")
    cmdline = root.find(f"{{{QEMU_NS}}}commandline")
    if cmdline is None:
        cmdline = ET.SubElement(root, f"{{{QEMU_NS}}}commandline")
    if graphics == "vmware-svga":
        ET.SubElement(video, "model", type="vmvga", vram="16384", heads="1", primary="yes")
    else:
        # reims-vgpu's device, its 1 GiB BAR below 4 GiB, which the window of a PCIe root port does not
        # give: then the guest's driver leaves the device and macOS panics. So it, the network card and
        # the USB controller sit on the root bus at the addresses reims-ctl gives them.
        ET.SubElement(video, "model", type="none")
        for c in devices.findall("controller"):
            if c.get("model") == "pcie-root-port":
                devices.remove(c)
        for el, slot in [*((i, 3) for i in devices.findall("interface")), *((c, 5) for c in usb)]:
            for a in el.findall("address"):
                el.remove(a)
            ET.SubElement(el, "address", type="pci", domain="0x0000", bus="0x00", slot=f"0x{slot:02x}", function="0x0")
        for arg in ("-device", "reims-graphics-pci,id=gfx,bus=pcie.0,addr=0x4", "-machine", "max-ram-below-4g=1G"):
            ET.SubElement(cmdline, f"{{{QEMU_NS}}}arg", value=arg)
    # No window of its own: desk takes the screen through QEMU's console.
    if not any(e.get("name") == "REIMS_VGPU_WINDOW" for e in cmdline.findall(f"{{{QEMU_NS}}}env")):
        ET.SubElement(cmdline, f"{{{QEMU_NS}}}env", name="REIMS_VGPU_WINDOW", value="0")


def spare_usb_keyboards(domain: ET.Element) -> list[ET.Element]:
    """The USB keyboards of a domain that has a PS/2 one too (Windows, whose install needs it: this
    OVMF build ignores PS/2 at the CD prompt).

    Keys go through PS/2 instead: QEMU queues 16 scancodes for the USB one, which the guest takes one
    per poll, and Windows busy for a moment (after a restore, Defender scanning) lost keys typed 40 ms
    apart, an uppercase Polish letter being 8 scancodes; PS/2, read by an interrupt each, kept up at
    2 ms. Left out of the domain rather than unplugged from a running guest, whose Windows took the
    unplug seconds later and lost the keys typed meanwhile.
    """
    keyboards = [i for i in domain.iter("input") if i.get("type") == "keyboard"]
    return [k for k in keyboards if k.get("bus") == "usb"] if any(k.get("bus") == "ps2" for k in keyboards) else []


def domain_uuid(xml: str) -> str | None:
    return ET.fromstring(xml).findtext("uuid")


def domain_size(xml: str) -> tuple[int, int]:
    """Memory in MiB and vCPUs (libvirt writes memory in KiB)."""
    root = ET.fromstring(xml)
    return int(root.findtext("memory")) // 1024, int(root.findtext("vcpu"))


def uuid_active(u: str) -> bool:
    try:
        return conn().lookupByUUIDString(u).isActive()
    except libvirt.libvirtError:
        return False


def vnc_port(dom: libvirt.virDomain) -> int | None:
    g = ET.fromstring(dom.XMLDesc(0)).find("devices/graphics[@type='vnc']")
    port = int(g.get("port", "-1")) if g is not None else -1
    return port if port > 0 else None

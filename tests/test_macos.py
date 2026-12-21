import io
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk import a11y, calm, cli, config, disks, doctor, evidence, guest, images, macos, maintain, runs, snapshot, usb
from desk.config import DeskError, NotDone, load_image
from desk.virt import QEMU_NS, prepare_domain_xml

IMAGES = Path(os.environ["XDG_CONFIG_HOME"]) / "desk" / "images"
# Not Apple's key: what the tests carry in its place.
KEY = "not-the-smc-key"
ARGS = ["-cpu", "Skylake-Client-noTSX-IBRS,kvm=on,vendor=GenuineIntel,+invtsc,vmware-cpuid-freq=on,check",
        "-global", "ICH9-LPC.acpi-pci-hotplug-with-bridge-support=off", "-global", "ICH9-LPC.disable_s3=1",
        "-device", f"isa-applesmc,osk={KEY}", "-smbios", "type=2", "-smbios", "type=16,error_correction=3"]
LOG = f"""reims-ctl 2026-12-06.52b2a7a started mac at 2026-12-07 03:01:37 +0100
#!/bin/sh
# the command
export REIMS_VGPU_LOG=info
exec /opt/reims/bin/qemu-system-x86_64 \\
  -name mac \\
  -machine 'q35,sata=off,memory-backend=ram' \\
  -accel kvm \\
  -cpu '{ARGS[1]}' \\
  -nodefaults \\
  -global '{ARGS[3]}' \\
  -global '{ARGS[5]}' \\
  -device 'pcie-root-port,bus=pcie.0,addr=0x1' \\
  -device '{ARGS[7]}' \\
  -smbios '{ARGS[9]}' \\
  -smbios '{ARGS[11]}' \\
  -device 'vmware-svga,id=gfx,bus=pcie.0,addr=0x4' \\
  -display none
----
2026-12-07T02:01:46.492342Z qemu-system-x86_64: warning: host doesn't support requested feature
"""
FIRMWARE = ("<os><type arch='x86_64' machine='pc-q35-11.2'>hvm</type>"
            "<loader readonly='yes' type='pflash' format='qcow2'>/fw/OVMF_CODE_4M.qcow2</loader>"
            "<nvram template='{vars}' templateFormat='qcow2' format='qcow2'>/x/VARS.qcow2</nvram>"
            "<boot dev='hd'/></os>")
RUN_ARGS = dict(name="desk-r1", disk=Path("/runs/r1/disk.qcow2"), nvram=Path("/runs/r1/VARS.qcow2"), ssh_port=40000,
                console_log=Path("/runs/r1/console.log"), memory_mib=8192, vcpus=4, vnc_password="pw",
                emulator="/new/qemu-system-x86_64", boot_disk=Path("/runs/r1/opencore.qcow2"))


def macos_image(test) -> config.ImageSpec:
    f = IMAGES / "macos-26.toml"
    f.write_text('distro = "macos-26"\n')
    test.addCleanup(f.unlink)
    return load_image("macos-26")


def template(test) -> str:
    spec = replace(macos_image(test), base_version="20261207-120000")
    loader, nvram, _ = macos.firmware_of(ET.fromstring(FIRMWARE.format(vars="/fw/VARS")))
    return macos.template(spec, "/old/qemu-system-x86_64", loader, nvram, ARGS)


def args_of(root) -> list[str]:
    return [a.get("value") for a in root.iter(f"{{{QEMU_NS}}}arg")]


class Template(unittest.TestCase):
    def test_a_build_keeps_both_disks_firmware_and_the_vms_qemu_arguments(self):
        root = ET.fromstring(template(self))
        disks = root.findall("devices/disk")
        self.assertEqual([(d.find("source").get("file").rsplit("/", 1)[1], d.find("target").get("bus"),
                           d.find("target").get("rotation_rate"), d.find("boot") is not None) for d in disks],
                         [("opencore.qcow2", "sata", "1", True), ("disk.qcow2", "sata", "1", False)])
        self.assertEqual(root.findtext("os/loader"), "/fw/OVMF_CODE_4M.qcow2")
        self.assertTrue(root.findtext("os/nvram").endswith("/VARS.qcow2"))
        # Per-device boot order and <os><boot> do not go together; the machine type stays the plain one.
        self.assertIsNone(root.find("os/boot"))
        self.assertEqual(root.find("os/type").get("machine"), "q35")
        self.assertEqual(args_of(root), ARGS)
        self.assertIsNone(root.find("devices/video"))


class MacosDomain(unittest.TestCase):
    def prepare(self, screen: str, **kw) -> ET.Element:
        return ET.fromstring(prepare_domain_xml(template(self), **{**RUN_ARGS, **kw}, graphics=screen))

    def test_svga(self):
        root = self.prepare("vmware-svga")
        self.assertEqual(args_of(root), ARGS)
        self.assertEqual([(e.get("name"), e.get("value")) for e in root.iter(f"{{{QEMU_NS}}}env")],
                         [("REIMS_VGPU_WINDOW", "0")])
        self.assertEqual([d.find("source").get("file") for d in root.findall("devices/disk")],
                         ["/runs/r1/opencore.qcow2", "/runs/r1/disk.qcow2"])
        self.assertEqual(root.findtext("devices/emulator"), "/new/qemu-system-x86_64")
        self.assertEqual(root.find("features/ps2").get("state"), "off")
        self.assertEqual([(c.get("model"), c.get("ports")) for c in root.findall("devices/controller[@type='usb']")],
                         [("qemu-xhci", "7")])
        self.assertEqual(sorted((i.get("type"), i.get("bus")) for i in root.findall("devices/input")),
                         [("keyboard", "usb"), ("tablet", "usb")])
        backing = root.find("memoryBacking")
        self.assertEqual((backing.find("source").get("type"), backing.find("access").get("mode")), ("memfd", "shared"))
        self.assertEqual(backing.find("allocation").attrib, {"mode": "immediate", "threads": "4"})
        self.assertEqual(root.find("devices/video/model").attrib,
                         {"type": "vmvga", "vram": "16384", "heads": "1", "primary": "yes"})
        # macOS has no qemu-guest-agent, and runs no sound card.
        self.assertIsNone(root.find("devices/channel"))
        self.assertIsNone(root.find("devices/sound"))
        self.assertIsNone(root.find("devices/interface/address"))
        self.assertEqual(root.find("devices/graphics").get("type"), "vnc")

    def test_metal(self):
        root = self.prepare("metal")
        self.assertEqual(args_of(root), ARGS + ["-device", "reims-graphics-pci,id=gfx,bus=pcie.0,addr=0x4",
                                                "-machine", "max-ram-below-4g=1G"])
        self.assertEqual(root.find("devices/video/model").attrib, {"type": "none"})
        on_root_bus = {el.tag: (el.find("address").get("bus"), el.find("address").get("slot"))
                       for el in (root.find("devices/interface"), root.find("devices/controller[@type='usb']"))}
        self.assertEqual(on_root_bus, {"interface": ("0x00", "0x03"), "controller": ("0x00", "0x05")})
        self.assertEqual(root.find("features/ps2").get("state"), "off")
        self.assertEqual(root.find("memoryBacking/allocation").get("mode"), "immediate")

    def test_metal_takes_out_the_root_ports_of_a_template(self):
        text = template(self).replace("<memballoon", "<controller type='pci' model='pcie-root-port'/><memballoon")
        root = ET.fromstring(prepare_domain_xml(text, **RUN_ARGS, graphics="metal"))
        self.assertEqual([c.get("model") for c in root.findall("devices/controller")], ["qemu-xhci"])

    def test_what_macos_needs_is_given_to_a_template_without_it(self):
        text = ("<domain><name>x</name><memory unit='KiB'>1</memory><vcpu>6</vcpu><os><nvram>n</nvram></os>"
                "<features><acpi/></features><devices><emulator>/q</emulator>"
                "<disk device='disk'><source file='a'/></disk>"
                "<controller type='usb' model='qemu-xhci' ports='15'/><input type='keyboard' bus='ps2'/>"
                "<input type='mouse' bus='ps2'/><video><model type='virtio'/></video></devices></domain>")
        root = ET.fromstring(prepare_domain_xml(text, **{**RUN_ARGS, "vcpus": None, "boot_disk": None},
                                                graphics="vmware-svga"))
        self.assertEqual(root.find("features/ps2").get("state"), "off")
        self.assertEqual(root.find("devices/controller").get("ports"), "7")
        self.assertEqual(sorted((i.get("type"), i.get("bus")) for i in root.findall("devices/input")),
                         [("keyboard", "usb"), ("tablet", "usb")])
        self.assertEqual(root.find("memoryBacking/allocation").get("threads"), "6")
        self.assertEqual(len(root.findall("devices/video")), 1)

    def test_other_guests_get_none_of_it(self):
        text = template(self)
        root = ET.fromstring(prepare_domain_xml(text, **{k: v for k, v in RUN_ARGS.items()
                                                         if k not in ("emulator", "boot_disk")}))
        self.assertEqual(args_of(root), [])
        self.assertIsNotNone(root.find("devices/channel"))
        self.assertIsNone(root.find("memoryBacking/allocation"))
        self.assertEqual(root.findtext("devices/emulator"), "/old/qemu-system-x86_64")
        self.assertEqual({d.find("source").get("file") for d in root.findall("devices/disk")}, {"/runs/r1/disk.qcow2"})


class Firmware(unittest.TestCase):
    def test_firmware_without_a_variables_template_is_refused(self):
        for text in ("<os><loader>/fw/CODE</loader><nvram>/x</nvram></os>", "<os><nvram template='/t'>/x</nvram></os>"):
            with self.subTest(text=text), self.assertRaisesRegex(DeskError, "edk2-ovmf"):
                macos.firmware_of(ET.fromstring(text))
        with self.assertRaisesRegex(DeskError, "edk2-ovmf"):
            macos.firmware_of(None)


class ReimsCommand(unittest.TestCase):
    def test_what_libvirt_has_no_element_for(self):
        self.assertEqual(macos.qemu_args(LOG), ARGS)

    def test_a_command_without_the_smc_is_refused(self):
        with self.assertRaisesRegex(DeskError, "isa-applesmc"):
            macos.qemu_args(LOG.replace(f"  -device '{ARGS[7]}' \\\n", ""))
        with self.assertRaisesRegex(DeskError, "exec"):
            macos.qemu_args("reims-ctl started mac\n")


def png(width: int, height: int, size: int, fill: int = 0) -> bytes:
    """A screenshot as far as desk looks at one: its size, and how many bytes it packs into."""
    return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + width.to_bytes(4, "big") + height.to_bytes(4, "big") \
        + bytes([fill]) * size


def unpack(package: bytes) -> dict[str, bytes]:
    """The files of a flat package (xar): the TOC, zlib-packed after the header, says where each is."""
    import zlib

    assert package[:4] == b"xar!"
    header, packed = int.from_bytes(package[4:6], "big"), int.from_bytes(package[8:16], "big")
    toc = ET.fromstring(zlib.decompress(package[header:header + packed]))
    heap = package[header + packed:]
    files = {}

    def walk(el, prefix):
        for f in el.findall("file"):
            name = prefix + f.findtext("name")
            data = f.find("data")
            if data is not None:
                offset, length = int(data.findtext("offset")), int(data.findtext("length"))
                files[name] = heap[offset:offset + length]
            walk(f, name + "/")
    walk(toc.find("toc"), "")
    return files


def cpio(archive: bytes) -> dict[str, tuple[int, bytes]]:
    """The entries of an odc cpio archive: name, mode and data."""
    entries, at = {}, 0
    while True:
        assert archive[at:at + 6] == b"070707"
        mode = int(archive[at + 18:at + 24], 8)
        namesize, filesize = int(archive[at + 59:at + 65], 8), int(archive[at + 65:at + 76], 8)
        name = archive[at + 76:at + 76 + namesize - 1].decode()
        data = archive[at + 76 + namesize:at + 76 + namesize + filesize]
        at += 76 + namesize + filesize
        if name == "TRAILER!!!":
            return entries
        entries[name] = (mode, data)


class Package(unittest.TestCase):
    def test_a_product_archive_whose_component_runs_the_scripts(self):
        import gzip

        files = unpack(macos.flat_package("local.desk.provision", {"postinstall": (0o100755, b"#!/bin/sh\n"),
                                                                   "firstboot.sh": (0o100755, b"echo hi\n")}))
        self.assertEqual(set(files), {"Distribution", "desk.pkg/PackageInfo", "desk.pkg/Scripts"})
        distribution = ET.fromstring(files["Distribution"])
        self.assertEqual([r.text for r in distribution.iter("pkg-ref") if r.text], ["#desk.pkg"])
        info = ET.fromstring(files["desk.pkg/PackageInfo"])
        self.assertEqual(info.get("identifier"), "local.desk.provision")
        self.assertEqual(info.find("scripts/postinstall").get("file"), "./postinstall")
        scripts = cpio(gzip.decompress(files["desk.pkg/Scripts"]))
        self.assertEqual(scripts, {".": (0o040755, b""), "./firstboot.sh": (0o100755, b"echo hi\n"),
                                   "./postinstall": (0o100755, b"#!/bin/sh\n")})

    def test_the_toc_checksum_leads_the_heap(self):
        import hashlib

        package = macos.flat_package("x", {"postinstall": (0o100755, b"")})
        packed = int.from_bytes(package[8:16], "big")
        self.assertEqual(package[28 + packed:28 + packed + 20], hashlib.sha1(package[28:28 + packed]).digest())

    def test_kcpassword(self):
        # The bytes of the file that logged macOS 26.7.3 in automatically when it was tried by hand.
        self.assertEqual(macos.kcpassword("desk"), bytes.fromhex("19ec2148d2bcddeaa3b91f7d"))
        self.assertEqual(len(macos.kcpassword("a" * 11)), 12)
        self.assertEqual(len(macos.kcpassword("a" * 12)), 24)

    def test_the_files_of_the_install_are_filled_in(self):
        spec = macos_image(self)
        with mock.patch("desk.images._pubkey", return_value="ssh-ed25519 AAAA desk\n"):
            files = macos._files(spec, 4321, "t0k")
        recovery = files["recovery.sh"].decode()
        self.assertIn(":4321/t0k\"", recovery)
        self.assertIn(f"want={128 << 30}", recovery)
        scripts = cpio(__import__("gzip").decompress(unpack(files["desk.pkg"])["desk.pkg/Scripts"]))
        firstboot = scripts["./firstboot.sh"][1].decode()
        self.assertIn("echo 'ssh-ed25519 AAAA desk'", firstboot)
        self.assertIn("-password 'desk'", firstboot)
        self.assertIn(f"echo '{__import__('base64').b64encode(macos.kcpassword('desk')).decode()}' | base64 -D",
                      firstboot)
        self.assertIn(":4321/t0k/firstboot", firstboot)
        self.assertNotRegex(recovery + firstboot + scripts["./postinstall"][1].decode(), "@[A-Z_]+@")


class Reports(unittest.TestCase):
    def test_files_go_out_and_logs_come_in(self):
        import urllib.request

        with tempfile.TemporaryDirectory() as tmp:
            reports = macos.Reports({"recovery.sh": b"echo hi\n"}, Path(tmp))
            self.addCleanup(reports.close)
            url = f"http://127.0.0.1:{reports.port}/{reports.token}"
            self.assertEqual(urllib.request.urlopen(f"{url}/recovery.sh", timeout=10).read(), b"echo hi\n")
            # The server records the fetch after writing the last byte, which we can read first.
            deadline = time.monotonic() + 2
            while not reports.fetched and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(reports.fetched, {"recovery.sh"})
            # Another guest reaches the host's loopback too, but not the build's token.
            for wrong in (f"{url}/other", f"http://127.0.0.1:{reports.port}/recovery.sh"):
                with self.subTest(wrong=wrong), self.assertRaises(urllib.error.HTTPError) as missing:
                    urllib.request.urlopen(wrong, timeout=10)
                missing.exception.close()
            self.assertEqual((reports.said("firstboot"), reports.ended("firstboot")), ("", ""))
            urllib.request.urlopen(urllib.request.Request(f"{url}/firstboot", data=b"one\ndesk: done\n"), timeout=10)
            self.assertEqual((reports.said("firstboot"), reports.ended("firstboot")), ("desk: done", "desk: done"))
            self.assertEqual((Path(tmp) / "firstboot.log").read_bytes(), b"one\ndesk: done\n")

    def test_a_failure_is_seen_wherever_it_is_in_the_log(self):
        reports = SimpleNamespace(latest={"recovery": "erasing disk0\n", "firstboot": (
            "desk: first boot\n+ createhomedir -c -u desk\ndesk: failed: line 38: createhomedir -c -u desk\n"
            "++ route -n get default\n+ curl -fsS http://10.0.2.2:1/t/firstboot\n")})
        reports.ended = lambda name: macos.Reports.ended(reports, name)
        with self.assertRaisesRegex(DeskError, r"failed in its firstboot script: line 38: createhomedir -c -u desk "
                                               r"\(its log: /logs/firstboot\.log\)"):
            macos.failed(reports, Path("/logs"))
        reports.latest["firstboot"] = "desk: first boot\n"
        macos.failed(reports, Path("/logs"))


class ReimsCtl(unittest.TestCase):
    """reims-ctl runs with desk's files and the host's fork, and ends with all it started."""

    def ctl(self, script: str, tmp: str, *args: str, timeout: float = 30) -> str:
        ctl = Path(tmp) / "reims-ctl"
        ctl.write_text("#!/bin/sh\n" + script)
        ctl.chmod(0o755)
        with mock.patch("desk.config.MACOS_CTL", str(ctl)), mock.patch("desk.macos.qemu", lambda: "/fork/qemu"), \
                mock.patch("desk.config.CACHE", Path(tmp) / "cache"):
            return macos._ctl(*args, timeout=timeout)

    def test_its_files_and_qemu(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = self.ctl('echo "$1 $REIMS_CTL_QEMU $REIMS_CTL_DATA_DIR $REIMS_CTL_CONFIG_DIR"', tmp, "list")
        self.assertEqual(out.split(), ["list", "/fork/qemu", f"{tmp}/cache/reims-ctl/data",
                                       f"{tmp}/cache/reims-ctl/config"])

    def test_a_failure_says_why_without_the_smc_key(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(DeskError) as e:
            self.ctl(f"echo \"-device 'isa-applesmc,osk={KEY}' refused\" >&2; exit 3", tmp, "command")
        self.assertIn("reims-ctl command failed (exit 3)", str(e.exception))
        self.assertNotIn(KEY, str(e.exception))

    def test_over_its_limit_it_ends_with_what_it_started(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid = Path(tmp) / "child"
            with self.assertRaisesRegex(DeskError, "reims-ctl create did not end within"):
                self.ctl(f"sleep 300 & echo $! > {pid}; sleep 301", tmp, "create", timeout=1)
            child = int(pid.read_text())
        deadline = time.monotonic() + 5
        while Commands.alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(Commands.alive(child))


class Steps(unittest.TestCase):
    """A step of a build waits for its screen within a limit, and keeps the last screenshot."""

    def test_a_screen_that_comes(self):
        dom = mock.Mock()
        dom.isActive.return_value = True
        shots = [png(1280, 800, 5000), png(1280, 800, 30000, 1), png(1280, 800, 30000, 1)]
        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.macos.display.screenshot", side_effect=shots), \
                mock.patch("desk.macos.time.sleep"):
            macos.wait_for(dom, "macOS Recovery", macos.drawn_and_still(), 60, Path(tmp))
            self.assertEqual((Path(tmp) / "last.png").read_bytes(), shots[-1])

    def test_a_screen_that_does_not_come_ends_the_build_with_the_last_one(self):
        dom = mock.Mock()
        dom.isActive.return_value = True
        clock = iter(range(0, 10000, 30))
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("desk.macos.display.screenshot", return_value=png(1280, 800, 4000)), \
                mock.patch("desk.macos.time.sleep"), mock.patch("desk.macos.time.monotonic", lambda: next(clock)):
            with self.assertRaisesRegex(DeskError, rf"macOS Recovery did not come within 10 min; the last screen: "
                                                   rf"{tmp}/last\.png"):
                macos.wait_for(dom, "macOS Recovery", macos.drawn_and_still(), 600, Path(tmp))
            self.assertTrue((Path(tmp) / "last.png").is_file())


class Settle(unittest.TestCase):
    def test_until_the_guest_stays_calm(self):
        spec = macos_image(self)
        with mock.patch("desk.calm.watch", side_effect=[(1.6, 3.0), (0.9, 2.5), (0.4, 1.2)]) as watch:
            macos.settle(None, spec)
        self.assertEqual(watch.call_count, 3)
        self.assertEqual(watch.call_args.args[1], 120)

    def test_a_guest_that_does_not_settle_is_left_to_the_selftest(self):
        clock = iter(range(0, 100000, 600))
        with mock.patch("desk.calm.watch", return_value=(1.5, 3.0)), \
                mock.patch("desk.macos.time.monotonic", lambda: next(clock)), mock.patch("sys.stderr") as err:
            macos.settle(None, macos_image(self))
        self.assertIn("still working after 30 min", "".join(c.args[0] for c in err.write.call_args_list))


class Build(unittest.TestCase):
    """A build of the image, with reims-ctl, libvirt and the guest played by the test."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        (self.tmp / "VARS").write_bytes(b"vars")
        self.ctl = []
        self.dom = mock.Mock()
        self.dom.isActive.return_value = True
        conn = mock.Mock()
        self.created = False
        conn.createXML.side_effect = lambda *a: (setattr(self, "created", True), self.dom)[1]
        for target, value in (("desk.config.BASE", self.tmp / "base"), ("desk.config.CACHE", self.tmp / "cache"),
                              ("desk.config.LOGS", self.tmp / "logs"),
                              ("desk.macos.qemu", lambda: "/fork/qemu-system-x86_64"),
                              ("desk.macos.reims_ctl", lambda: "/fork/reims-ctl"),
                              ("desk.macos._ctl", self.reims_ctl),
                              ("desk.macos._firmware", lambda emulator: macos.firmware_of(ET.fromstring(
                                  FIRMWARE.format(vars=self.tmp / "VARS")))),
                              ("desk.macos._copy", lambda src, dst: dst.write_bytes(src.read_bytes())),
                              ("desk.macos.subprocess.run", lambda argv, **kw: Path(argv[-2 if argv[-1].endswith("G")
                                                                                          else -1]).write_bytes(b"")),
                              ("desk.virt.conn", lambda: conn),
                              ("desk.virt.lookup", lambda name: self.dom if self.created else None),
                              ("desk.virt.free_port", lambda: 2222), ("desk.images._pubkey", lambda: "ssh-ed25519 K"),
                              ("desk.macos.time.sleep", lambda s: None), ("sys.stdout", mock.Mock())):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def reims_ctl(self, *args, timeout=0):
        self.ctl.append(args[0])
        if args[0] == "create":
            work = Path(args[args.index("--dir") + 1])
            work.mkdir(parents=True)
            (work / "opencore.qcow2").write_bytes(b"svga")
            (work / "installer.img").write_bytes(b"recovery")
        elif args[0] == "set":
            (self.tmp / "cache" / args[1] / "opencore.qcow2").write_bytes(b"metal")
        return LOG if args[0] == "command" else "reims-ctl 2026-12-06.52b2a7a\n"

    def test_recovery_that_never_shows_ends_the_build_with_its_last_screen_and_switches_nothing(self):
        clock = iter(range(0, 100000, 30))
        with mock.patch("desk.macos.display.screenshot", return_value=png(1280, 800, 4000)), \
                mock.patch("desk.macos.time.monotonic", lambda: next(clock)), \
                self.assertRaisesRegex(DeskError, r"macOS Recovery did not come within 10 min; the last screen: "
                                                  r".*/logs/build-macos-26/\d{8}-\d{6}/last\.png") as e:
            images.build(macos_image(self))
        self.assertTrue(Path(str(e.exception).rsplit(" ", 1)[1]).is_file())
        # Nothing is switched to, nothing of the build is left but its screens, and the VM is down.
        self.assertFalse((self.tmp / "base" / "macos-26").exists())
        self.assertEqual(list((self.tmp / "base").iterdir()), [])
        self.dom.destroy.assert_called_once()
        self.assertEqual(self.ctl[-1], "delete")
        self.assertFalse(any((self.tmp / "cache").iterdir()))

    def test_a_step_that_fails_after_the_install_names_the_screen_it_ended_on(self):
        # The first login, install.sh, the checks: their errors get the screen of the VM they stop.
        def finish(spec, name, logs, times):
            self.created = True
            raise DeskError("the image lacks SIP: 'disabled'")

        with mock.patch("desk.macos._install"), mock.patch("desk.macos._finish", finish), \
                mock.patch("desk.macos.display.screenshot", return_value=png(1280, 800, 9000)), \
                self.assertRaisesRegex(DeskError, r"the image lacks SIP: 'disabled' \(the last screen: "
                                                  r".*/logs/build-macos-26/\d{8}-\d{6}/failed\.png\)") as e:
            images.build(macos_image(self))
        self.assertTrue(Path(str(e.exception).rsplit(" ", 1)[1].rstrip(")")).is_file())
        self.assertFalse((self.tmp / "base" / "macos-26").exists())
        self.dom.destroy.assert_called_once()

    def test_a_build_without_access_to_documents_over_ssh_is_discarded(self):
        def answer(port, user, command, **kw):
            if "Documents" in command:
                raise DeskError(f"{user}: Operation not permitted")
            return ""

        def finish(spec, name, logs, times):
            self.created = True
            return macos.verify(spec, 2222)

        with (
            mock.patch("desk.macos._install"),
            mock.patch("desk.macos._finish", finish),
            mock.patch("desk.macos._guest", answer),
            mock.patch("desk.macos.display.screenshot", return_value=b"png"),
            self.assertRaises(DeskError) as error,
        ):
            images.build(macos_image(self))
        self.assertIn("desk: Operation not permitted", str(error.exception))
        self.assertIn("root: Operation not permitted", str(error.exception))
        self.assertEqual(list((self.tmp / "base").iterdir()), [])
        self.dom.destroy.assert_called_once()

    def test_what_the_build_keeps(self):
        with mock.patch("desk.macos._install"), \
                mock.patch("desk.macos._finish", return_value={"macos": "26.7.3 25G342"}):
            version = images.build(macos_image(self))
        build = self.tmp / "base" / f"macos-26.{version}"
        self.assertEqual((self.tmp / "base" / "macos-26").resolve(), build.resolve())
        self.assertEqual({p.name for p in build.iterdir()}, {"disk.qcow2", "opencore.qcow2", "opencore-metal.qcow2",
                                                             "VARS.qcow2", "domain.xml", "meta.json"})
        self.assertEqual(((build / "opencore.qcow2").read_bytes(), (build / "opencore-metal.qcow2").read_bytes()),
                         (b"svga", b"metal"))
        root = ET.fromstring((build / "domain.xml").read_text())
        self.assertEqual(args_of(root), ARGS)
        meta = __import__("json").loads((build / "meta.json").read_text())
        self.assertEqual(meta["macos"], "26.7.3 25G342")
        self.assertEqual(set(meta["minutes"]), {"recovery image and OpenCore (reims-ctl)", "install from Recovery"})
        self.assertEqual(self.ctl, ["create", "command", "set", "--version", "delete"])

    def test_no_reims_ctl_is_refused_before_anything_is_made(self):
        with mock.patch("desk.macos.reims_ctl", side_effect=DeskError("no reims-ctl")), \
                self.assertRaisesRegex(DeskError, "no reims-ctl"):
            images.build(macos_image(self))
        self.assertFalse((self.tmp / "base").exists())


class Commands(unittest.TestCase):
    """The commands sent to macOS run in bash, and over their limit they end with all they started."""

    def run_here(self, command: str, stdin: bytes = b"") -> subprocess.CompletedProcess:
        # sh: what the root account logs in with; the command brings its bash itself.
        return subprocess.run(["sh", "-c", command], input=stdin, capture_output=True, timeout=60)

    @staticmethod
    def alive(pid: int) -> bool:
        try:
            state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
        except OSError:
            return False
        return state != "Z"

    def test_over_the_limit_the_whole_group_ends(self):
        with tempfile.TemporaryDirectory() as tmp:
            pids = Path(tmp) / "pids"
            command = guest.macos_command([f"sleep 300 & echo $! >> {pids}; (sleep 301; echo late) & "
                                           f"echo $! >> {pids}; sleep 302"], limit=1)
            t0 = time.monotonic()
            r = self.run_here(command)
            took = time.monotonic() - t0
            started = [int(p) for p in pids.read_text().split()]
        self.assertEqual((r.returncode, r.stdout, r.stderr), (143, b"", b""))
        # All of it ends at the TERM. Where init reaps orphans (launchd, systemd) the command returns at
        # once; in a container whose first process does not, their zombies hold the group until the KILL.
        self.assertLess(took, 10)
        deadline = time.monotonic() + 5
        while any(map(self.alive, started)) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual([p for p in started if self.alive(p)], [])

    def test_what_ignores_term_is_killed_before_the_command_returns(self):
        # The leader ends at the TERM and its child, which ignores it, is left: the end of the
        # leader does not call the watchdog off, whose KILL ends the child.
        with tempfile.TemporaryDirectory() as tmp:
            pids = Path(tmp) / "pids"
            command = guest.macos_command([f"(trap '' TERM; exec sleep 300) & echo $! >> {pids}; sleep 301"], limit=1)
            t0 = time.monotonic()
            r = self.run_here(command)
            took = time.monotonic() - t0
            child = int(pids.read_text())
        self.assertEqual((r.returncode, r.stderr), (143, b""))
        self.assertTrue(5 < took < 15, took)
        deadline = time.monotonic() + 2
        while self.alive(child) and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertFalse(self.alive(child))

    def test_output_input_environment_and_exit_code_go_through(self):
        r = self.run_here(guest.macos_command(["read line; echo \"$line $X\"; echo oops >&2; exit 7"], env={"X": "y"},
                                              limit=30), stdin=b"abc\n")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (7, b"abc y\n", b"oops\n"))
        r = self.run_here(guest.macos_command(["printf '%s' \"${BASH_VERSION:+bash}\" \"$(echo 1)\""]))
        self.assertEqual((r.returncode, r.stdout), (0, b"bash1"))

    def test_a_macos_guest_gets_these(self):
        spec = SimpleNamespace(family="macos", shell="bash")
        self.assertIn("set -m", guest.command(spec, ["sleep 9"], limit=5))
        self.assertTrue(guest.command(spec, ["sleep 9"], limit=5).endswith(" _ 5"))


class Calm(unittest.TestCase):
    def test_bsd_cpu_times(self):
        for text, seconds in (("0:07.60", 7.6), ("75:02.50", 4502.5), ("1:01:00.00", 3660.0),
                              ("2-01:00:00.25", 2 * 86400 + 3600.25)):
            with self.subTest(text=text):
                self.assertAlmostEqual(calm.bsd_seconds(text), seconds)

    def test_processes_by_name_from_their_paths(self):
        out = (b"  0:07.60 /sbin/launchd\n  1:02.50 /System/Library/CoreServices/Finder.app/Contents/MacOS/Finder\n"
               b"  0:00.10 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome\n  0:00.40 /sbin/launchd\n")
        run = SimpleNamespace(ssh_port=1)
        spec = SimpleNamespace(family="macos", root_user="root")
        with mock.patch("desk.calm.guest.ssh_run", return_value=subprocess.CompletedProcess([], 0, out, b"")) as ssh:
            used = calm.processes(run, spec)
        self.assertEqual(ssh.call_args.args[2], "ps -axo time=,comm=")
        self.assertEqual(used, {"launchd": 8.0, "Finder": 62.5, "Google Chrome": 0.1})


class Graphics(unittest.TestCase):
    CPU = [("llvmpipe (LLVM 23.1.5, 256 bits)", "PHYSICAL_DEVICE_TYPE_CPU")]
    GPU = CPU + [("NVIDIA GeForce RTX 4090", "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU")]

    def test_no_gpu_gets_svga(self):
        self.assertEqual(macos.choose_graphics(None, self.CPU)[0], "vmware-svga")
        self.assertEqual(macos.choose_graphics(None, [])[0], "vmware-svga")

    def test_a_gpu_gets_metal(self):
        screen, why = macos.choose_graphics(None, self.GPU)
        self.assertEqual(screen, "metal")
        self.assertIn("RTX 4090", why)

    def test_the_host_forces_one_or_the_other(self):
        self.assertEqual(macos.choose_graphics("vmware-svga", self.GPU)[0], "vmware-svga")
        self.assertEqual(macos.choose_graphics("metal", self.CPU)[0], "metal")
        with mock.patch("desk.config.MACOS_SCREEN", "vmware-svga"), \
                mock.patch("desk.macos.subprocess.run", side_effect=AssertionError("vulkaninfo asked")):
            self.assertEqual(macos.graphics()[0], "vmware-svga")

    def test_vulkaninfo(self):
        summary = ("Devices:\n========\nGPU0:\n\tapiVersion = 1.4\n\tdeviceType = PHYSICAL_DEVICE_TYPE_CPU\n"
                   "\tdeviceName = llvmpipe (LLVM 23.1.5, 256 bits)\n\tdriverName = llvmpipe\n")
        self.assertEqual(macos.parse_vulkan(summary), self.CPU)

    def test_a_host_vulkan_cannot_be_asked_on_is_no_host_without_a_gpu(self):
        with mock.patch("desk.config.MACOS_SCREEN", None):
            for outcome in (FileNotFoundError("vulkaninfo"), subprocess.TimeoutExpired("vulkaninfo", 60),
                            subprocess.CompletedProcess([], 1, "", "no ICD")):
                kw = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with self.subTest(outcome=outcome), mock.patch("desk.macos.subprocess.run", **kw), \
                        self.assertRaisesRegex(DeskError, "macos_graphics"):
                    macos.graphics()

    def test_config_toml_takes_only_these(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "config.toml"
            f.write_text('macos_qemu = "/q"\nmacos_graphics = "metal"\n')
            with mock.patch("desk.config.CONFIG_FILE", f):
                self.assertEqual(config._local(), {"macos_qemu": "/q", "macos_graphics": "metal"})
            f.write_text('macos_graphics = "virtio"\n')
            with mock.patch("desk.config.CONFIG_FILE", f), mock.patch("sys.stderr") as err, \
                    self.assertRaises(SystemExit) as e:
                config._local()
            self.assertEqual(e.exception.code, 2)
            self.assertIn("macos_graphics is one of vmware-svga, metal", "".join(c.args[0] for c in err.write.call_args_list))


class Desktop(unittest.TestCase):
    @staticmethod
    def png(size: int) -> bytes:
        return b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (100).to_bytes(4, "big") * 2 + bytes(size)

    def test_the_boot_screen_is_waited_out(self):
        shots = [self.png(10), self.png(10), self.png(400)]
        with mock.patch("desk.macos.display.screenshot", side_effect=shots), mock.patch("desk.macos.time.sleep"), \
                mock.patch("desk.macos.display.wait_stable", return_value=(shots[-1], True)) as stable:
            macos.wait_desktop(None)
        stable.assert_called_once()

    def test_a_desktop_that_never_comes_is_desks_failure(self):
        clock = iter(range(0, 1000, 50))
        with mock.patch("desk.macos.display.screenshot", return_value=self.png(10)), \
                mock.patch("desk.macos.time.sleep"), mock.patch("desk.macos.time.monotonic", lambda: next(clock)), \
                self.assertRaisesRegex(DeskError, "did not draw its desktop within 180 s"):
            macos.wait_desktop(None)

    def test_a_screen_that_cannot_be_taken_says_so(self):
        with mock.patch("desk.macos.display.screenshot", side_effect=DeskError("unexpected screenshot type")), \
                self.assertRaisesRegex(DeskError, "screenshot"):
            macos.wait_desktop(None)


class Refused(unittest.TestCase):
    """What macOS guests do not have ends with exit 2 and what to do instead."""

    def setUp(self):
        self.spec = macos_image(self)
        self.run = SimpleNamespace(id="m1", image="macos-26", graphics="vmware-svga", usbvfiod={}, ssh_port=1, user="desk")
        for target, value in (("desk.cli.runs.resolve", lambda *a, **k: self.run),
                              ("desk.runs.spec_for", lambda run: self.spec)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_clock(self):
        with self.assertRaisesRegex(DeskError, "no guest agent"):
            cli.cmd_clock(SimpleNamespace(run=None, step=None, value="+3d", timeout=60))

    def test_snapshots(self):
        for call in (lambda: snapshot.save(self.run, "s"), lambda: snapshot.restore(self.run, "s"),
                     lambda: snapshot.listing(self.run), lambda: snapshot.delete(self.run, "s")):
            with self.subTest(call=call), self.assertRaisesRegex(DeskError, "macOS runs have no snapshots.*desk image save"):
                call()

    def test_warm_state(self):
        with self.assertRaisesRegex(DeskError, "no warm state.*desk image save"):
            images.warm(self.spec)

    def test_up_with_monitors_usb_or_the_usbvfiod_controller(self):
        for kw in ({"displays": 2}, {"resolution": (1920, 1080)}, {"scale": 150}, {"usbvfiod": True},
                   {"usb": ["1234:5678"]}):
            with self.subTest(kw=kw), self.assertRaises(DeskError):
                macos.check_up(self.spec, **kw)
        with mock.patch("desk.runs.gc_idle") as gc, self.assertRaisesRegex(DeskError, "one monitor"):
            runs.up(self.spec, displays=2)
        gc.assert_not_called()

    def test_disks(self):
        for screen in ("metal", "vmware-svga"):
            self.run.graphics = screen
            with self.subTest(screen=screen), self.assertRaisesRegex(DeskError, "no extra disks.*desk push"):
                disks.add(self.run, "1G")
        with mock.patch("desk.macos.graphics", return_value=("metal", "a GPU")), \
                self.assertRaisesRegex(DeskError, "root bus"):
            macos.check_up(self.spec, disks=[("1G", None)])

    def test_usb(self):
        with self.assertRaisesRegex(DeskError, "no USB devices"):
            usb.add(self.run, "1234:5678")
        with self.assertRaisesRegex(DeskError, "no USB devices"):
            cli.cmd_usb(SimpleNamespace(run=None, usb_cmd="add", device="1234:5678", at=None, hub=None))

    def test_the_guest_agent(self):
        with self.assertRaisesRegex(DeskError, "no guest agent"):
            cli.cmd_exec(SimpleNamespace(run=None, timeout=None, command=["--", "id"], agent=True, gui=False))

    def test_offline(self):
        with self.assertRaisesRegex(DeskError, "desk offline does not work on macOS"):
            cli.cmd_offline(SimpleNamespace(run=None, state="on", ports=None))

    def test_what_needs_a_program_started_in_the_session(self):
        for what in ("desk exec --gui", "desk browser"):
            with self.subTest(what=what), self.assertRaisesRegex(DeskError, "does not work on macOS guests yet.*open -a"):
                self.spec.need_desktop(what)

    def test_the_browser_commands(self):
        from desk import browser

        with mock.patch("desk.browser.load_image", return_value=self.spec), \
                self.assertRaisesRegex(DeskError, "Linux guests"):
            browser.console(self.run)


class GuestLogs(unittest.TestCase):
    def setUp(self):
        self.spec = macos_image(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = mock.Mock(
            id="m1",
            image="macos-26",
            ssh_port=1,
            user="desk",
            dir=Path(tmp.name),
            created=100.0,
            ready=140.0,
            since=140.0,
            clock_offset=0.0,
            usbvfiod={},
        )

    def report(self, *answers):
        with (
            mock.patch("desk.evidence.load_image", return_value=self.spec),
            mock.patch.object(evidence, "REPORTS", Path(tempfile.mkdtemp(dir=self.run.dir))),
            mock.patch.object(guest, "ssh_run", side_effect=answers) as ssh,
        ):
            self.out = evidence.collect(self.run)
            self.ssh = ssh
        return (self.out / "report.md").read_text()

    def test_a_failed_read_never_counts_as_zero(self):
        for answer, reason in [
            (
                subprocess.CompletedProcess([], 255, b"", b"Connection refused"),
                "no SSH connection",
            ),
            (
                subprocess.CompletedProcess([], 143, b"partial", b""),
                "timed out in the guest",
            ),
            (subprocess.TimeoutExpired("ssh", 150), "SSH timed out"),
            (
                subprocess.CompletedProcess([], 1, b"", b"Operation not permitted"),
                "Operation not permitted",
            ),
        ]:
            with self.subTest(reason=reason):
                md = self.report(answer, answer, answer)
                self.assertIn("NOT CHECKED", md)
                self.assertIn(reason, md)
                self.assertNotIn(": 0\n", md)

    def test_journal_filters_system_paths_and_requires_completion(self):
        import json
        from desk.guest_macos_logs import journal

        def entry(path):
            return json.dumps(
                dict(
                    processImagePath=path,
                    timestamp="2026-12-10 12:00:00+0100",
                    eventMessage="two\nlines",
                    messageType="Fault",
                    processID=82,
                )
            )

        entries = [entry("/usr/sbin/BlueTool"), entry("/tmp/BlueTool")]
        self.assertEqual(
            list(journal([*entries, '{"count":2,"finished":1}'])),
            ["2026-12-10 12:00:00+0100 Fault BlueTool[82]: two lines"],
        )
        for records in (entries, [*entries, '{"count":3,"finished":1}']):
            with self.assertRaisesRegex(ValueError, "complete log"):
                list(journal(records))

    @staticmethod
    def ok(data):
        return subprocess.CompletedProcess([], 0, data, b"")

    def test_report_counts_from_ready_and_keeps_the_files(self):
        import base64
        import json

        def ips(name, when):
            content = (
                b'{"bug_type":"309"}\n'
                + json.dumps(
                    dict(
                        captureTime=when,
                        procName="Example",
                        exception={"type": "EXC_CRASH"},
                    )
                ).encode()
            )
            return json.dumps(dict(name=name, data=base64.b64encode(content).decode())).encode() + b"\n"

        reports = (
            ips("Old.ips", "1970-01-01 01:02:10.0000 +0100")
            + ips("Example.ips", "1970-01-01 01:02:30.0000 +0100")
            + b"=== end\n"
        )
        log = b"1970-01-01 01:02:29 Error Example[82]: failed\n"
        packages = b"package-id: old\ninstall-time: 110\n\npackage-id: new\nversion: 1.0\ninstall-time: 145\n"
        md = self.report(self.ok(log + b"=== end\n"), self.ok(packages), self.ok(reports))
        self.assertNotIn("NOT CHECKED", md)
        self.assertNotIn("failed units", md)
        self.assertIn("crashes (.ips): 1", md)
        self.assertIn("01:02:30.0000 +0100 Example EXC_CRASH (Example.ips)", md)
        self.assertIn("errors and faults in the unified log: 1", md)
        self.assertEqual((self.out / "journal.txt").read_bytes(), log)
        self.assertEqual((self.out / "packages.txt").read_text(), "new 1.0\n")
        self.assertEqual(
            (self.out / "Example.ips").read_bytes(),
            base64.b64decode(json.loads(reports.splitlines()[1])["data"]),
        )
        self.assertIn("journal 140.0", self.ssh.call_args_list[0].args[2])

    def test_partial_failures_keep_confirmed_findings(self):
        import base64
        import json

        content = (
            b'{"bug_type":"309"}\n{"captureTime":"1970-01-01 00:03:00.0000 +0000",'
            b'"procName":"Example","exception":{"type":"EXC_BAD_ACCESS"}}'
        )
        reports = (
            b'{"name":"broken.ips","data":""}\n'
            + json.dumps(dict(name="Example.ips", data=base64.b64encode(content).decode())).encode()
            + b"\n=== end\n"
        )
        md = self.report(self.ok(b"partial"), self.ok(b""), self.ok(reports))
        self.assertIn("NOT CHECKED: errors and faults", md)
        self.assertIn("NOT CHECKED: package installs", md)
        self.assertIn("NOT CHECKED: crashes (.ips) (broken.ips:", md)
        self.assertIn("Example EXC_BAD_ACCESS", md)
        self.assertEqual((self.out / "Example.ips").read_bytes(), content)


class AccessibilityTree(unittest.TestCase):
    """desk a11y and what is built on it read macOS's tree through axdump in the guest; where they cannot,
    they exit 2 and say what to do, never with an empty tree."""

    def setUp(self):
        self.spec = macos_image(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.run = SimpleNamespace(id="m1", image="macos-26", ssh_port=1, user="desk", agent_port=0, dir=Path(tmp.name),
                                   dom=lambda: None)
        self.sent: list[str] = []
        for target, value in (("desk.cli.runs.resolve", lambda *a, **k: self.run),
                              ("desk.a11y.display.screenshot", lambda dom: b"png"),
                              ("desk.a11y.display.png_size", lambda png: (1280, 800))):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def answer(self, stdout: bytes, rc: int = 0, stderr: bytes = b""):
        def ssh_run(port, user, command, **kw):
            self.sent.append(command)
            return subprocess.CompletedProcess([], rc, stdout, stderr)
        return mock.patch("desk.a11y.guest.ssh_run", side_effect=ssh_run)

    def exit_code(self, *argv: str) -> tuple[int, str]:
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err, mock.patch("sys.stdout", new_callable=io.StringIO), \
                self.assertRaises(SystemExit) as e:
            cli.main(list(argv))
        return e.exception.code, err.getvalue()

    def test_a_listing_comes_from_axdump_in_the_guest(self):
        listing = (b'{"tops": [{"app": "Finder", "pid": 501, "title": "menu bar", "focus": false, "start": 0}], '
                   b'"nodes": [{"pid": 501, "path": [0, 1], "role": "menu", "name": "File", "depth": 0, '
                   b'"bbox": [40, 0, 40, 24], "states": []}], "truncated": false, "screen": [1280, 800]}')
        with self.answer(listing), mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cli.main(["find", "File", "--role", "menu"])
        self.assertEqual(out.getvalue(), '@e1 menu "File" (60,12)\n')
        self.assertIn("/usr/local/bin/axdump snapshot", self.sent[0])
        self.assertIn("bash -c", self.sent[0])  # guest.macos_command: the time limit is the guest's

    def test_without_the_consent_a11y_and_find_exit_2_with_what_to_do(self):
        refused = b'{"error": "not trusted", "consent": false, "screen": [1280, 800]}'
        for argv in (["a11y"], ["find", "Finder"], ["click", "--name", "Finder"]):
            with self.subTest(argv=argv), self.answer(refused):
                code, said = self.exit_code(*argv)
                self.assertEqual(code, 2)
                self.assertIn("Privacy & Security > Accessibility", said)
                self.assertIn("desk maintain --only macos-26", said)

    def test_an_image_built_before_its_helper_answered_desk_says_to_build_it_again(self):
        # What the axdump of earlier builds prints for an argument it takes for a bundle identifier.
        with self.answer(b"AXIsProcessTrusted: true\nsnapshot is not running\n", rc=1):
            code, said = self.exit_code("a11y")
        self.assertEqual(code, 2)
        self.assertIn("built before desk read the accessibility tree of macOS", said)
        self.assertIn("desk maintain --only macos-26", said)
        with self.answer(b"", rc=127, stderr=b"bash: /usr/local/bin/axdump: No such file or directory\n"):
            code, said = self.exit_code("find", "Finder")
        self.assertEqual(code, 2)
        self.assertIn("No such file or directory", said)

    def test_a_helper_ended_by_its_time_limit_or_an_application_that_does_not_answer(self):
        for rc in (137, 143):
            with self.subTest(rc=rc), self.answer(b"", rc=rc), self.assertRaisesRegex(a11y.Unread, "not read within 50 s"):
                a11y.snapshot(self.run)
        with mock.patch("desk.a11y.guest.ssh_run", side_effect=subprocess.TimeoutExpired("ssh", 80)), \
                self.assertRaisesRegex(a11y.Unread, "did not answer within 80 s"):
            a11y.snapshot(self.run)
        # Neither missing nor of an earlier build: a crash is not sent to an hour's rebuild.
        for out, rc in ((b"", 134), (b"[1, 2]", 0)):
            with self.subTest(out=out), self.answer(out, rc=rc, stderr=b"Fatal error: Unexpectedly found nil\n"), \
                    self.assertRaisesRegex(a11y.Unread, f"axdump in the guest failed \\(exit {rc}: Fatal error"):
                a11y.snapshot(self.run)
        busy = b'{"error": "Finder does not answer accessibility requests (AXError -25204)", "unread": true}'
        with self.answer(busy), self.assertRaisesRegex(a11y.Unread, "Finder does not answer"):
            a11y.snapshot(self.run)
        with self.answer(b'{"error": "button \'OK\' no longer exists"}'), self.assertRaises(DeskError) as e:
            a11y._helper(self.run, "resolve", "{}")
        self.assertNotIsInstance(e.exception, a11y.Unread)

    def test_points_are_turned_into_the_screenshots_pixels(self):
        reply = (b'{"bbox": [10, 20, 30, 40], "point": [25, 40], "showing": true, "covered": null, "clipped": false, '
                 b'"screen": [640, 400]}')
        with self.answer(reply):
            out = a11y._helper(self.run, "resolve", "{}")
        self.assertEqual((out["bbox"], out["point"]), ([20, 40, 60, 80], [50, 80]))
        self.assertNotIn("screen", out)
        with self.answer(reply.replace(b"[640, 400]", b"[1280, 800]")):
            self.assertEqual(a11y._helper(self.run, "resolve", "{}")["bbox"], [10, 20, 30, 40])

    def test_text_is_replaced_with_a_click_into_the_field_and_real_keys(self):
        spec = {"pid": 1, "path": [0], "role": "entry", "name": "To"}
        for selected, keys in ((b"true", []), (b"false", ["cmd+a"])):
            with self.subTest(selected=selected), mock.patch("desk.a11y._visible_point", return_value=(100, 50)), \
                    mock.patch("desk.a11y.display.click") as click, mock.patch("desk.a11y.display.key") as key, \
                    mock.patch("desk.a11y.display.chord") as typed, \
                    self.answer(b'{"done": ' + selected + b', "text": "hello", "screen": [1280, 800]}'):
                note = a11y.replace_text(self.run, spec, "hello")
            self.assertEqual(note, "")
            click.assert_called_once()
            # The text selected through AX (a Save panel's field takes no Command-A), else with Command-A.
            self.assertEqual([c.args[1] for c in key.call_args_list], keys)
            self.assertEqual(typed.call_count, 5)
            self.assertIn("axdump select", self.sent[-2])
            self.assertIn("axdump read", self.sent[-1])

    def test_text_the_keyboard_cannot_type_is_pasted_or_else_set_through_ax_with_a_note(self):
        spec = {"pid": 1, "path": [0], "role": "entry", "name": "Save As:"}
        for shown, note in ((b"za\\u017c\\u00f3\\u0142\\u0107", ""), (b"Untitled", "set through AX only")):
            with self.subTest(shown=shown), mock.patch("desk.a11y._visible_point", return_value=(100, 50)), \
                    mock.patch("desk.a11y.display.click"), mock.patch("desk.a11y.display.key") as key, \
                    mock.patch("desk.a11y.display.wait_stable"), \
                    self.answer(b'{"done": true, "text": "' + shown + b'", "screen": [1280, 800]}'):
                self.assertIn(note, a11y.replace_text(self.run, spec, "zażółć"))
            self.assertEqual([c.args[1] for c in key.call_args_list], ["cmd+v"])
            self.assertIn("axdump clipboard", self.sent[-4 if note else -3])
            self.assertIn("axdump read", self.sent[-2 if note else -1])
            self.assertEqual("axdump set-text" in self.sent[-1], bool(note))

    def test_text_desk_could_not_paste_or_set_is_desks_failure_in_a_scenario(self):
        refused = b'{"error": "the pasteboard did not take the text", "unread": true, "screen": [1280, 800]}'
        with mock.patch("desk.a11y._visible_point", return_value=(100, 50)), mock.patch("desk.a11y.display"), \
                self.answer(refused), self.assertRaisesRegex(a11y.Unread, "pasteboard did not take"):
            a11y.replace_text(self.run, {"pid": 1, "path": [0], "role": "entry", "name": "To"}, "zażółć")
        self.assertIsInstance(a11y.Unread("x"), NotDone)  # a scenario's step ends with exit 2 for it

    def test_a_listing_with_nothing_to_scale_takes_no_screenshot(self):
        with self.answer(b'{"done": "AXPress", "actions": ["AXPress"], "screen": [640, 400]}'), \
                mock.patch("desk.a11y.display.screenshot") as shot:
            a11y._helper(self.run, "action", "{}")
        shot.assert_not_called()

    def test_a_window_macos_keeps_behind_is_not_said_to_have_the_focus(self):
        with self.answer(b'{"title": "Untitled", "focused": false, "screen": [1280, 800]}'), \
                self.assertRaisesRegex(DeskError, "macOS kept 'Untitled' behind"):
            a11y.focus(self.run, "TextEdit")


class Doctor(unittest.TestCase):
    def setUp(self):
        # No reims-ctl named or on PATH, unless a test says otherwise.
        for patch in (mock.patch("desk.config.MACOS_CTL", None), mock.patch("desk.macos.shutil.which", return_value=None)):
            patch.start()
            self.addCleanup(patch.stop)

    def check(self, fork: str | None, family: str = "fedora"):
        with mock.patch("desk.config.MACOS_QEMU", fork), mock.patch("desk.config.MACOS_SCREEN", "vmware-svga"), \
                mock.patch("desk.macos._enforcing", return_value=False):
            return macos.check(family)

    def test_reims_ctl_is_named_where_builds_need_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu"
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o755)
            line, problems = self.check(str(fork))
            self.assertIn("no reims-ctl, which building a macOS image needs (macos_ctl", line)
            self.assertEqual(problems, [])
            ctl = Path(tmp) / "reims-ctl"
            with mock.patch("desk.config.MACOS_CTL", str(ctl)):
                line, problems = self.check(str(fork))
                self.assertEqual(len(problems), 1)
                self.assertIn("macos_ctl is", problems[0])
                ctl.write_text("#!/bin/sh\necho 'error while loading shared libraries' >&2\nexit 127\n")
                ctl.chmod(0o755)
                line, problems = self.check(str(fork))
                self.assertEqual(len(problems), 1)
                self.assertIn("does not start (error while loading shared libraries)", problems[0])
                ctl.write_text("#!/bin/sh\necho 'reims-ctl 2026-12-06.52b2a7a (52b2a7af)'\n")
                line, problems = self.check(str(fork))
                self.assertIn(f"builds with {ctl} (reims-ctl 2026-12-06.52b2a7a (52b2a7af))", line)
                self.assertEqual(problems, [])

    def test_no_fork_named_is_no_problem(self):
        line, problems = self.check(None)
        self.assertIn("macos_qemu", line)
        self.assertEqual(problems, [])

    def test_a_fork_that_is_not_there(self):
        line, problems = self.check("/nonexistent/bin/qemu-system-x86_64")
        self.assertEqual(len(problems), 1)
        self.assertIn("does not exist: macos_qemu", problems[0])

    def test_a_fork_that_does_not_start_names_what_it_lacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu-system-x86_64"
            fork.write_text("#!/bin/sh\necho 'qemu-system-x86_64: error while loading shared libraries: "
                            "libspice-server.so.1: cannot open shared object file: No such file or directory' >&2\n"
                            "exit 127\n")
            fork.chmod(0o755)
            for family, fix in (("fedora", "sudo dnf install spice-server"), ("arch", "sudo pacman -S --needed spice")):
                with self.subTest(family=family):
                    _, problems = self.check(str(fork), family)
                    self.assertEqual(len(problems), 1)
                    self.assertIn(fix, problems[0])
            fork.write_text("#!/bin/sh\necho 'Illegal instruction' >&2\nexit 132\n")
            _, problems = self.check(str(fork))
            self.assertIn("does not start (Illegal instruction)", problems[0])

    def test_a_fork_that_starts(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "bin" / "qemu-system-x86_64"
            fork.parent.mkdir()
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o755)
            line, problems = self.check(str(fork))
            self.assertIn("QEMU emulator version 11.1.90", line)
            self.assertIn("runs get vmware-svga", line)
            self.assertEqual(problems, [])
            # SELinux: QEMU runs as svirt_t, which a file labelled for a home directory does not let in.
            share = fork.parent.parent / "share" / "qemu"
            share.mkdir(parents=True)
            (share / "vgabios-vmware.bin").write_bytes(b"rom")
            labels = {fork: "data_home_t", share: "usr_t", share / "vgabios-vmware.bin": "usr_t"}
            with mock.patch("desk.config.MACOS_QEMU", str(fork)), mock.patch("desk.config.MACOS_SCREEN", "vmware-svga"), \
                    mock.patch("desk.macos._enforcing", return_value=True), \
                    mock.patch("desk.macos._label", side_effect=lambda p: labels[p]):
                _, problems = macos.check("fedora")
                self.assertEqual(len(problems), 1)
                self.assertIn(f"chcon -t qemu_exec_t -- {fork}", problems[0])
                # A ROM in share/ labelled so as well, its directory not.
                labels.update({fork: "qemu_exec_t", share / "vgabios-vmware.bin": "data_home_t"})
                _, problems = macos.check("fedora")
                self.assertEqual(len(problems), 1)
                self.assertIn(f"1 files in {share} (vgabios-vmware.bin: data_home_t)", problems[0])
                self.assertIn(f"chcon -R -t usr_t -- {share.parent}", problems[0])

    def test_a_fork_this_user_may_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu-system-x86_64"
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o644)
            line, problems = self.check(str(fork))
            self.assertIn("(not executable)", line)
            self.assertEqual(len(problems), 1)
            self.assertIn(f"chmod u+x -- {fork}", problems[0])
            with mock.patch("desk.config.MACOS_QEMU", str(fork)), self.assertRaisesRegex(DeskError, "chmod u\\+x --"):
                macos.qemu()

    def test_metal_however_chosen_needs_a_vulkan_that_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu"
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o755)
            broken = subprocess.CompletedProcess([], 1, "", "ERROR: vkCreateInstance: Found no drivers!\nCannot create "
                                                 "Vulkan instance.\nERROR at /build/vulkaninfo.h:627:vkCreateInstance "
                                                 "failed with ERROR_INCOMPATIBLE_DRIVER\n")
            real = subprocess.run
            with mock.patch("desk.config.MACOS_QEMU", str(fork)), mock.patch("desk.config.MACOS_SCREEN", "metal"), \
                    mock.patch("desk.macos.subprocess.run", side_effect=lambda argv, **kw: broken
                               if argv[0] == "vulkaninfo" else real(argv, **kw)) as run, \
                    mock.patch("desk.macos._enforcing", return_value=False):
                line, problems = macos.check("fedora")
            self.assertIn("vulkaninfo", [c.args[0][0] for c in run.call_args_list])
            self.assertIn("runs get metal", line)
            self.assertEqual(len([p for p in problems if "Vulkan does not work (vulkaninfo failed: vkCreateInstance "
                                  "failed with ERROR_INCOMPATIBLE_DRIVER)" in p and "vmware-svga" in p]), 1)
            # A Vulkan on the CPU only: Metal would run there, which SELinux does not let QEMU do.
            cpu = [("llvmpipe (LLVM 23.1.5, 256 bits)", "PHYSICAL_DEVICE_TYPE_CPU")]
            for enforcing, expected in ((True, 1), (False, 0)):
                with self.subTest(enforcing=enforcing), mock.patch("desk.config.MACOS_QEMU", str(fork)), \
                        mock.patch("desk.config.MACOS_SCREEN", "metal"), mock.patch("desk.macos._vulkan", return_value=cpu), \
                        mock.patch("desk.macos._enforcing", return_value=enforcing):
                    line, problems = macos.check("fedora")
                self.assertIn("Vulkan: llvmpipe", line)
                self.assertEqual(len([p for p in problems if "execmem" in p]), expected)

    def test_metal_needs_the_kernel_and_udmabuf(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu"
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o755)
            (Path(tmp) / "udmabuf").write_bytes(b"")
            for screen, expected in (("metal", 1), ("vmware-svga", 0)):
                with self.subTest(screen=screen), mock.patch("desk.config.MACOS_QEMU", str(fork)), \
                        mock.patch("desk.macos.UDMABUF", Path(tmp) / "udmabuf"), \
                        mock.patch("desk.config.MACOS_SCREEN", screen), mock.patch("desk.macos._enforcing", return_value=False), \
                        mock.patch("desk.macos._vulkan", return_value=[("RTX", "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU")]), \
                        mock.patch("desk.macos.os.uname", return_value=SimpleNamespace(release="7.1.3-100.fc44.x86_64")):
                    line, problems = macos.check("fedora")
                self.assertIn("kernel 7.1 is older than 7.2", line)
                self.assertEqual(len(problems), expected)

    def test_memory_settings_are_notes_as_reims_ctl_gives_them(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "card1" / "device").mkdir(parents=True)
            vendor = tmp / "card1" / "device" / "vendor"
            ttl, count = tmp / "min_ttl_ms", tmp / "max_map_count"
            with mock.patch("desk.macos.DRM", tmp), mock.patch("desk.macos.MIN_TTL", ttl), \
                    mock.patch("desk.macos.MAX_MAP_COUNT", count):
                # Neither file readable: nothing to say.
                self.assertEqual(macos.memory_notes(8192), [])
                ttl.write_text("100\n")
                count.write_text("1048576\n")
                vendor.write_text("0x10de\n")
                notes = macos.memory_notes(8192)
                self.assertEqual(len(notes), 2)
                self.assertIn(f"echo 0 | sudo tee {ttl}", notes[0])
                # 8 GiB in 4 KiB pages and what the library keeps for itself, to the next power of two.
                self.assertIn("past about 4000 MiB", notes[1])
                self.assertIn("sudo sysctl -w vm.max_map_count=4194304", notes[1])
                ttl.write_text("0\n")
                self.assertEqual(len(macos.memory_notes(8192)), 1)
                # Enough for the guest, no macOS image defined (or no udmabuf), another GPU: none.
                count.write_text("8388608\n")
                self.assertEqual(macos.memory_notes(8192), [])
                count.write_text("1048576\n")
                self.assertEqual(macos.memory_notes(None), [])
                vendor.write_text("0x1002\n")
                self.assertEqual(macos.memory_notes(8192), [])
        # Sized for the macOS images defined here, none where there is none.
        self.assertIsNone(macos._memory_mib())
        self.assertEqual((macos_image(self).memory_mib, macos._memory_mib()), (8192, 8192))

    def test_memory_notes_only_where_runs_get_metal(self):
        with tempfile.TemporaryDirectory() as tmp:
            fork = Path(tmp) / "qemu"
            fork.write_text("#!/bin/sh\necho 'QEMU emulator version 11.1.90'\n")
            fork.chmod(0o755)
            (Path(tmp) / "udmabuf").write_bytes(b"")
            (Path(tmp) / "min_ttl_ms").write_text("100\n")
            for screen, expected in (("metal", 1), ("vmware-svga", 0)):
                with self.subTest(screen=screen), mock.patch("desk.config.MACOS_QEMU", str(fork)), \
                        mock.patch("desk.macos.UDMABUF", Path(tmp) / "udmabuf"), \
                        mock.patch("desk.macos.MIN_TTL", Path(tmp) / "min_ttl_ms"), \
                        mock.patch("desk.config.MACOS_SCREEN", screen), mock.patch("desk.macos._enforcing", return_value=False), \
                        mock.patch("desk.macos._vulkan", return_value=[("RTX", "PHYSICAL_DEVICE_TYPE_DISCRETE_GPU")]), \
                        mock.patch("desk.macos.os.uname", return_value=SimpleNamespace(release="7.3.6-300.fc45.x86_64")):
                    line, problems = macos.check("fedora")
                self.assertEqual(line.count("lru_gen min_ttl_ms is 100"), expected)
                self.assertEqual(problems, [])

    def test_doctor_fails_on_them(self):
        with mock.patch.object(doctor, "storage", return_value=([], [])), \
                mock.patch.object(doctor, "libvirt_connection", return_value=("libvirt", None)), \
                mock.patch.object(doctor, "kvm", return_value=None), mock.patch.object(doctor, "images", return_value=([], {})), \
                mock.patch.object(doctor, "timer_line", return_value=""), \
                mock.patch.object(doctor, "RUNS", []), mock.patch.object(doctor, "BUILDS", []), \
                mock.patch.object(doctor, "FEATURES", []), \
                mock.patch("desk.doctor.macos.check", return_value=("fork /x (missing)", ["macos_qemu names /x"])), \
                mock.patch("sys.stdout") as out:
            self.assertFalse(doctor.run())
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("problem: macos_qemu names /x", printed)
        self.assertIn("macOS (optional): fork /x (missing)", printed)


class Up(unittest.TestCase):
    """A run of a macOS image: cold, its own OpenCore disk, the host's QEMU and screen, the desktop waited for."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.spec = macos_image(self)
        base = home / "base" / "macos-26"
        base.mkdir(parents=True)
        (base / "domain.xml").write_text("<domain/>")
        for loader in ("opencore.qcow2", "opencore-metal.qcow2"):
            (base / loader).write_bytes(b"")
        self.base = base
        self.events, self.overlays = [], []
        conn = mock.Mock()
        conn.createXML.side_effect = lambda *a: self.events.append("domain started")
        conn.listAllDomains.return_value = []
        self.prepared = mock.Mock(return_value="<domain/>")
        for target, value in (
                ("desk.runs.RUNS", home / "runs"), ("desk.runs.HOME", home), ("desk.config.BASE", home / "base"),
                ("desk.config.WARM", home / "warm"), ("desk.runs.conn", lambda: conn), ("desk.runs.lookup", lambda n: None),
                ("desk.runs.check_memory", lambda spec: None), ("desk.maintain.check_usable", lambda spec: []),
                ("desk.runs._gc_idle_in_background", lambda: None),
                ("desk.runs.qemu_img_overlay", lambda b, o: (self.overlays.append((b.name, o.name)), o.write_bytes(b""))),
                ("desk.runs.reflink_copy", lambda src, dst: dst.write_bytes(b"")),
                ("desk.runs.prepare_domain_xml", self.prepared), ("desk.runs.free_port", lambda: 1),
                ("desk.runs.guest.wait_ssh", lambda *a, **k: self.events.append("ssh")),
                ("desk.runs.guest.wait_ready", lambda *a, **k: self.events.append("Dock and Finder")),
                ("desk.runs.macos.wait_desktop", lambda dom: self.events.append("desktop")),
                ("desk.runs.images.provision", lambda *a, **k: self.events.append("provisioning")),
                ("desk.calm.wait", lambda dom, limit: self.events.append("calm")),
                ("desk.steps.run_prepare", lambda *a, **k: None),
                ("desk.runs.macos.graphics", lambda: ("vmware-svga", "Vulkan has no GPU here")),
                ("desk.runs.macos.qemu", lambda: "/fork/qemu-system-x86_64")):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_cold_with_its_own_opencore_disk(self):
        with mock.patch("sys.stdout") as out:
            run = runs.up(self.spec, run_id="m")
        said = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("booting cold: macOS guests always boot cold", said)
        self.assertIn("macOS screen: vmware-svga (Vulkan has no GPU here)", said)
        self.assertEqual(self.overlays, [("disk.qcow2", "disk.qcow2"), ("opencore.qcow2", "opencore.qcow2")])
        kw = self.prepared.call_args.kwargs
        self.assertEqual((kw["graphics"], kw["emulator"], kw["boot_disk"]),
                         ("vmware-svga", "/fork/qemu-system-x86_64", run.dir / "opencore.qcow2"))
        self.assertEqual(self.events[:4], ["domain started", "ssh", "Dock and Finder", "desktop"])
        self.assertEqual(runs.load("m").graphics, "vmware-svga")

    def test_metal_boots_the_opencore_image_with_the_kexts(self):
        with mock.patch("desk.runs.macos.graphics", lambda: ("metal", "Vulkan has a GPU here: RTX")), \
                mock.patch("sys.stdout"):
            run = runs.up(self.spec, run_id="g")
        self.assertEqual(self.overlays[1], ("opencore-metal.qcow2", "opencore.qcow2"))
        self.assertEqual(self.prepared.call_args.kwargs["boot_disk"], run.dir / "opencore.qcow2")

    def test_a_build_without_it_is_refused(self):
        (self.base / "opencore-metal.qcow2").unlink()
        with mock.patch("desk.runs.macos.graphics", lambda: ("metal", "Vulkan has a GPU here: RTX")), \
                mock.patch("sys.stdout"), self.assertRaisesRegex(DeskError, r"no OpenCore image for metal "
                                                                            r"\(opencore-metal\.qcow2\): desk image "
                                                                            r"build --force macos-26"):
            runs.up(self.spec, run_id="h")


class Add(unittest.TestCase):
    def test_adding_the_image_says_what_builds_it(self):
        self.addCleanup(lambda: (IMAGES / "macos-26.toml").unlink(missing_ok=True))
        with mock.patch("sys.stdout") as out:
            cli.cmd_image(SimpleNamespace(image_cmd="add", distro="macos-26", desktop=None, addon=None, memory=None,
                                          cpus=None, disk=None))
        said = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("build and selftest it with: desk maintain --only macos-26", said)
        self.assertIn("macos_ctl", said)


class HostCannot(unittest.TestCase):
    """What the host lacks for macOS is desk's (exit 2), not a failed selftest of the image."""

    def test_selftest_without_a_fork_records_nothing(self):
        from desk import selftest

        spec = macos_image(self)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.config.BASE", Path(tmp)), \
                mock.patch("desk.config.MACOS_QEMU", None), mock.patch("desk.maintain.record") as record, \
                mock.patch("desk.selftest.runs.up") as up:
            spec.base_xml.parent.mkdir(parents=True)
            spec.base_xml.write_text("<domain/>")
            with self.assertRaisesRegex(DeskError, "macos_qemu"):
                selftest.run_selftest("macos-26")
        up.assert_not_called()
        record.assert_not_called()

    def test_a_copy_that_hangs_ends(self):
        with mock.patch("desk.macos.subprocess.run", side_effect=subprocess.TimeoutExpired("qemu-img", 1)), \
                self.assertRaisesRegex(DeskError, "did not end within 10 min"):
            macos._copy(Path("/vm/disk.qcow2"), Path("/base/disk.qcow2"))


class Maintenance(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.spec = macos_image(self)
        for target in ("desk.config.BASE", "desk.maintain.BASE", "desk.cli.BASE"):
            self.enterContext(mock.patch(target, home / "base"))
        self.enterContext(mock.patch("desk.maintain.STATUS", home / "status.json"))
        self.enterContext(mock.patch("desk.maintain.MAINTAIN", home))

    def build(self, version="20261001-030000"):
        build = replace(self.spec, base_version=version).base_dir
        build.mkdir(parents=True)
        (build / "domain.xml").write_text("<domain/>")
        (build / "disk.qcow2").touch()
        (build / "meta.json").write_text(
            json.dumps(
                {
                    "created": time.time() - 40 * 86400,
                    "fingerprint": images.install_fingerprint(self.spec),
                }
            )
        )
        images.promote(self.spec.base_dir, build)
        return build

    def plan(self, only=None):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertTrue(maintain.maintain(only=only, dry_run=True))
        return next(line for line in out.getvalue().splitlines() if "macos-26:" in line)

    def test_only_an_explicit_request_installs_an_unbuilt_image(self):
        self.assertIn("macos-26: not in use on this host, left alone", self.plan())
        self.assertIn("macos-26: new install (not built)", self.plan("macos-26"))

    def test_a_change_to_the_helper_but_not_age_reinstalls_the_image(self):
        root = self.spec.base_dir.parent.parent
        block = shutil.copytree(self.spec.dir, root / "distros" / "macos")
        with (
            mock.patch("desk.config.BLOCK_ROOTS", (root,)),
            mock.patch("desk.maintain.list_images", return_value=["macos-26"]),
        ):
            self.spec = load_image("macos-26")
            self.build()
            self.assertIn("macos-26: up to date, selftest only", self.plan())
            (block / "axdump.swift").write_text("// changed\n")
            self.assertIn(
                "macos-26: new install (install definition changed)", self.plan()
            )

    def listing(self):
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            cli._image_list()
        return next(
            line for line in out.getvalue().splitlines() if line.startswith("macos-26 ")
        )

    def test_the_result_follows_the_build_that_booted_even_if_the_link_moves(self):
        from desk import selftest

        tested = self.build()

        def start(spec, **kwargs):
            self.assertEqual(spec.base_dir.resolve(), tested)
            self.build("20261201-030000")
            raise DeskError("could not boot")

        with (
            mock.patch("desk.macos.qemu"),
            mock.patch("desk.macos.graphics"),
            mock.patch("desk.runs.up", side_effect=start),
            mock.patch("sys.stdout"),
        ):
            self.assertFalse(selftest.run_selftest("macos-26"))
        note = "last selftest was of another build"
        self.assertIn(note, self.listing())
        images.promote(self.spec.base_dir, tested)
        self.assertIn("0/1", self.listing())
        self.assertNotIn(note, self.listing())
        self.spec.base_dir.unlink()
        self.assertIn(note, self.listing())


class ColdAlways(unittest.TestCase):
    def test_runs_say_why_they_boot_cold(self):
        self.assertEqual(runs.cold_reason(macos_image(self)), "macOS guests always boot cold")

    def test_doctor_does_not_suggest_a_warm_state(self):
        spec = macos_image(self)
        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.config.BASE", Path(tmp)):
            spec.base_xml.parent.mkdir(parents=True)
            spec.base_xml.write_text("<domain/>")
            lines, _ = doctor.images()
        self.assertIn("installed (boots cold, as macOS guests do)", next(line for line in lines if "macos-26" in line))

    def test_maintain_selftests_a_new_build_without_warming_it(self):
        from contextlib import nullcontext

        spec = macos_image(self)
        self.assertEqual(maintain.warm_reasons(spec), [])
        with mock.patch("desk.maintain.runs.image_lock", return_value=nullcontext()), \
                mock.patch("desk.maintain.runs.check_memory"), \
                mock.patch("desk.maintain.base_reasons", return_value=["not built"]), \
                mock.patch("desk.maintain.images.build", return_value="20261207-130000"), \
                mock.patch("desk.maintain.images.warm") as warm, mock.patch("desk.maintain.images.promote") as promote, \
                mock.patch("desk.selftest.run_selftest", return_value=True) as selftest:
            list(maintain._family("macos-26", ["macos-26"], Path("/x"), False, skipped={}, passed=set()))
        warm.assert_not_called()
        self.assertEqual(selftest.call_args.kwargs["spec"].base_version, "20261207-130000")
        promote.assert_called_once()


if __name__ == "__main__":
    unittest.main()

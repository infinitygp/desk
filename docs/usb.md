# USB devices

How a run gets USB devices: a host device handed to the guest's own controller, and the optional
usbvfiod controller, where hubs and devices stand at port paths. The commands as an agent uses
them are in [skill/system.md](../skill/system.md) ("Host USB devices"); this file says how they
work and why.

- [Host devices](#host-devices)
- [The usbvfiod controller](#the-usbvfiod-controller)
- [Port paths](#port-paths)
- [Getting the binary](#getting-the-binary)
- [The server process](#the-server-process)
- [Rules that come from QEMU](#rules-that-come-from-qemu)
- [Shared memory and cold boots](#shared-memory-and-cold-boots)
- [Adding and removing devices](#adding-and-removing-devices)
- [Snapshots](#snapshots)

## Host devices

`desk usb add|rm|ls` (`desk/usb.py`) hands host USB devices to a run as `<hostdev type='usb'>`
by bus and device number, plugged into the guest's xHCI controller.

What it needs on the host:

- QEMU runs as the user (`qemu:///session`), so `desk usb add` checks that the device node is
  the user's to open and otherwise prints the udev rule that gives it to the kvm group.
- Host passthrough also needs QEMU's `usb-host` backend, distinct from the guest's controller.
  `desk doctor` lists it as optional.
- `usb add` and `up --usb` check QEMU's advertised devices before attaching or starting a run,
  with package install hints if the backend is absent or the probe fails. Listing, removal and
  runs without host USB do not need it.

### Naming a device

| Name | Stands for |
|---|---|
| `VENDOR:PRODUCT` | the model |
| `BUS.DEVICE` | the number the host gave it |
| `port:9-2.2` | its port: the name of its directory in `/sys/bus/usb/devices` |
| `serial:…` | its serial number |

The port and the serial number keep while the device number changes. desk looks the number up
each time it needs one and refuses a name that fits several devices.

The scenario steps `usb_add` and `usb_rm` do what `desk usb add|rm` does between other steps;
`usb_add` waits up to its `timeout` for a device that is coming back.

### Devices that left the host

A device that leaves the host (unplugged, or enumerated again under a new number) keeps its
`<hostdev>` in the domain. Each entry holds one of the xHCI controller's 15 ports until `add`
fails with "No free USB ports".

- `desk usb ls` shows such entries as `gone` with their run.
- `desk usb add` takes them out of its run first, each with a line in the run's log.
- Only numbers that no device on the host has (`/sys/bus/usb/devices`, hubs included) count as
  gone, so a device that is there, even during a reset, is never taken from the guest.

## The usbvfiod controller

`desk up IMAGE --usbvfiod` (`desk/usbvfiod.py`, `desk/hotplug.py`, `desk/hubs.py`) gives a run a
second USB controller where hubs and devices stand at port paths. It is for products that
identify hardware by the hubs it sits behind (a base with modules) and for devices that another
process emulates instead of hardware.

The controller is served by usbvfiod, a vfio-user server that emulates an xHCI controller, in its
fork [infinitygp/usbvfiod](https://github.com/infinitygp/usbvfiod) of cyberus-technology/usbvfiod.
The fork adds the hubs, devices served by another process and QEMU's `vfio-user-pci` device.

- `desk doctor` says whether the binary and that QEMU device are here; neither is required for
  anything else.
- The libvirt-managed `qemu-xhci` controller stays, so the run's keyboard, tablet and every other
  `desk usb` use keep working beside it.

## Port paths

A port path is the ports from the root port down: `5.1.4` is port 4 of the hub on port 1 of the
hub on root port 5.

| Root ports | Speed | Hubs |
|---|---|---|
| 1-4 | USB 3 | none |
| 5-8 | USB 2 | virtual USB 2.0 hubs of up to 15 ports, five deep at most |

## Getting the binary

desk finds the binary in `$DESK_USBVFIOD`, else `usbvfiod` in `PATH`; a missing one is refused
before a VM is started.

- A release of the fork holds static binaries: `usbvfiod-*.tar.gz` on its
  [releases page](https://github.com/infinitygp/usbvfiod/releases), or
  `gh release download --repo infinitygp/usbvfiod --pattern 'usbvfiod-*.tar.gz'` for the newest.
  Unpack it and run its `install.sh`, which puts them in `~/.local/bin`.
- The fork also builds with
  `cargo install --locked --git https://github.com/infinitygp/usbvfiod usbvfiod`.

## The server process

usbvfiod runs in a session of its own in the run's directory, so it outlives the command that
started it. Its PID and the paths below are in `run.json`.

| In `usbvfiod/` | |
|---|---|
| the vfio-user socket | what QEMU connects to |
| the hotplug socket | `desk usb socket` prints it |
| `usbvfiod.log` | the server's log at debug level |
| `usb.pcap` | the traffic of the guest's driver |

- The hotplug socket is for the fork's `remote` and for a process that serves emulated devices
  on it. The protocol and an example server: the fork's
  [External Devices](https://github.com/infinitygp/usbvfiod/blob/main/docs/users/external-devices.md).
- The server is started before the domain, and the controller is added with QMP `device_add`
  once the guest is ready, on the highest free PCIe root port (libvirt hands out the lowest, so
  extra disks added later do not meet it).
- It runs without `--reconnect`, so it ends with its QEMU even when desk does not get to stop it.

## Rules that come from QEMU

Two rules come from QEMU 11.1.3, which aborts the VM when a vfio-user device is removed with
`device_del` and can abort it when the server dies:

- desk never removes the controller.
- `runs.down` destroys the domain first and only then stops the server: by PID, after checking
  that the PID still is a usbvfiod of that run's socket; SIGTERM, SIGKILL after 5 s.

A server that ended before is said so:

- `desk ls` shows "usbvfiod ended".
- Every command that needs it names it and its log.
- `desk down` warns, and the report has the section described in
  [scenarios.md](scenarios.md#reports).

## Shared memory and cold boots

The guest's RAM has to be shared memory, which usbvfiod maps for the controller's DMA
(`--shared-memory`, implied).

libvirt restores a saved state only into the memory backing it was saved with, and warm states
are saved with anonymous memory. In libvirt's words:

```text
unsupported configuration: Target memoryBacking source 'memfd' doesn't match source memoryBacking source 'none'
```

So such a run boots cold: Windows 11 is ready in 20 s, a warm restore takes about 1 s.

A second warm state per image, saved with shared memory, would remove that. It costs 10-25
minutes of maintenance and a disk's worth of space per image, so nothing builds it unasked
("Optional stays optional" in [AGENTS.md](../AGENTS.md)) and desk does not offer it yet.

## Adding and removing devices

`desk usb add DEVICE [--at PATH] [--hub PATH=[VID:PID][/PORTS][/hs|/fs]]…` opens the host
device's node itself and hands it to the controller.

| Command or option | What happens |
|---|---|
| `usb add DEVICE --at PATH` | the device stands at PATH; the hubs on the way that do not exist yet are made first, top down |
| `--hub PATH=[VID:PID][/PORTS][/hs\|/fs]` | says what a hub is; by default 0409:55aa, 8 ports, high speed. A hub that exists keeps what it is |
| `usb add DEVICE` without `--at` | the controller takes the first free root port that fits the device's speed, and the tree says which |
| `usb rm DEVICE`, `usb rm at:PORTPATH` | detaches; a hub too, and everything below goes |
| `usb ls` | adds the hubs and devices of every controller's tree |

- A device the controller refuses takes the hubs made for it away again.
- The tree is read from the controller each time and desk keeps no copy: other clients of the
  same socket make hubs of their own.
- A command is a connection with a limit of 10 s (usbvfiod gives a client 5 s), and a lock of the
  run orders desk's own commands.
- The scenario steps `usb_add` (`at`, `hubs`) and `usb_rm` (`at:PORTPATH`) do the same between
  other steps, with `usbvfiod = true` at the top of the scenario.

## Snapshots

Snapshots of a run with the controller are refused:

- The controller is added to the running guest, so the domain definition a restore starts from
  does not hold it. A raw `virsh save` and `restore` gave a guest with the qemu-xhci controller
  only.
- The save has already ended the server's connection.

What keeps a prepared guest for such runs is a derived image (`desk image save`,
[images.md](images.md#derived-images)): runs start cold from its disk, with everything
installed.

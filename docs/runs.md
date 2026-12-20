# Runs

What a run has besides its guest and how each part works: monitors, snapshots, extra disks, the
guest clock, forwarded ports, live views of the screen, and the list of runs that other programs
read. The commands as an agent uses them are in [skill/SKILL.md](../skill/SKILL.md) ("Commands")
and [skill/system.md](../skill/system.md); USB devices have a file of their own, [usb.md](usb.md).

- [Monitors](#monitors)
- [Snapshots](#snapshots)
- [Extra disks](#extra-disks)
- [Guest clock](#guest-clock)
- [Forwarding ports](#forwarding-ports)
- [Watching a run](#watching-a-run)
- [Programs that show runs](#programs-that-show-runs)
- [Run list as JSON](#run-list-as-json)
- [Host conditions for a measurement](#host-conditions-for-a-measurement)

## Host conditions for a measurement

`desk measure` (`desk/measure.py`) observes the local host from outside the run, without
the state lock, a hold, screenshots or a guest command. It samples roughly every half
second and once at the end of the command. The first acceptable interval lets the command
start once. This is a sample, not a reservation: short bursts between readings can go
unnoticed. A separate sampler keeps a stalled libvirt call from holding up the deadline.

The JSON records `limits`, the selected `run` and its `created` time when given, and the
`before` and `during` samples. `seconds` is the offset of the reading from the start of
its phase. `started` is the command's Unix start time; durations use a monotonic clock.
Each sample lists all violations in `reasons`:

- `cpu`: `cpu_percent` is the share of all host CPU ticks spent outside idle and I/O
  wait, less the selected domain's CPU time (as in `desk/calm.py`). Linux includes guest
  ticks in user time. The final fraction of a second can be noisy; a tail under 100 ms
  also uses the preceding command interval when available. Host-side helpers still count.
- `memory`: `memory_full_avg60` from Linux PSI measures the fraction of time all
  non-idle tasks stalled for memory over the last minute, in percent. It must not exceed
  the requested limit or reach the startup safety threshold. Unreadable PSI invalidates
  the measurement. `desk up` retains its own memory checks.
- `other_vms`: names of other active domains on the configured libvirt connection,
  even those without a run directory. The run's disk identifies its domain; a changed
  domain ID or missing VM invalidates the measurement.

Use the JSON `status` to distinguish a command that itself exited 2 from a missing or
disturbed measurement. See [the comparison example](../skill/SKILL.md#comparing-performance-on-one-vm).

## Monitors

`desk up --resolution/--scale/--displays` and `desk display` (`desk/monitors.py`):

- Each monitor is a virtio GPU of its own, as Windows' viogpudo drives one head per GPU and QEMU
  leaves further heads disconnected without a display UI; this needs QEMU's `virtio-gpu-pci`.
- Screens are put side by side into one screenshot. Pointer events go to the console of the
  monitor under the point, on Windows through the agent for all but the primary one, which is
  all its absolute tablet reaches.
- Several monitors are refused on GNOME guests: mutter never updates a second GPU's monitor
  without 3D acceleration.

Scaling and disconnecting:

- Windows can disconnect and restore secondary monitors in its display settings. The GPUs stay
  attached; desk saves the previous mode and only includes active outputs in screenshots.
- Windows changes DPI in the desktop session, using the per-source relative scale steps of
  `DisplayConfigSetDeviceInfo`
  ([packet definitions](https://github.com/lihas/windows-DPI-scaling-sample/blob/738ac18b7a7ce2d8fdc157eb825de9cb5eee0448/DPIHelper/DpiHelper.h)).
- The Windows helper verifies the effective DPI of each monitor; the registry and a new sign-in
  are a fallback for a desktop-wide change when live scaling is unavailable.
- GNOME scales through `gdctl` in the logical layout, and desk turns the logical positions
  toolkits report into screen pixels.

How the other Linux desktops set the mode and scale is in [desktops.md](desktops.md#desktops).

## Snapshots

`desk snapshot save|restore|list|delete` works like the warm state, for a running run:

- Saving: the guest's memory is saved (the VM stops for a few seconds), disk and firmware
  variables are reflink copies, and the run carries on restored from the saved memory.
- Restoring destroys the domain, puts the copies back and restores the memory.
- Snapshots live in `runs/<id>/snapshots/`.

A run with the usbvfiod controller cannot be snapshotted ([usb.md](usb.md#snapshots)).

## Extra disks

`desk disk add|rm|ls` hot-plugs empty qcow2 disks (`runs/<id>/disks/NAME.qcow2`) as virtio-blk
into the spare PCIe root ports, serial = name; snapshots copy them along.

## Guest clock

`desk clock` (`desk/clock.py`) sets the guest's time through qemu-guest-agent with the guest's
time sync off and keeps the offset in `run.json`.

- The offset is put back after snapshot restores and reboots (tried for 20 s, as the agent may
  answer a moment late after a restore).
- A moved clock that could not be put back is an error, not a warning.
- `desk up` reads the clock back after a restore (once the guest is calm, for an image with
  `calm_seconds`) and warns with the difference when it is 2 s or more or could not be read: a
  time service in the guest can set it back after desk set it.

## SSH connections

SSH and SCP share a connection for up to a minute after its last use. `desk doctor` shows
the socket path. Under `$XDG_RUNTIME_DIR/desk-ssh` a hash of the absolute home separates
stores, and OpenSSH's `%C` separates hosts, ports and users. The fallback is `ssh/mux`
in the store itself. The socket directory must be private and its path short enough for
OpenSSH's temporary name too. If neither location works, each command connects separately.

## Forwarding ports

`desk forward` keeps an SSH tunnel per guest port in a background process
(`python -m desk.forward`), restarted when SSH drops and stopped by `desk down`.

ssh holds the host port only while connected, so while a guest reboots no other run's
`desk forward` takes it.

## Watching a run

### For a person

`desk view`: every run has a VNC display on 127.0.0.1 with a per-run password; the command prints
the SSH tunnel to use from a workstation. The display is forced shared, so a viewer that asks for
it alone does not disconnect the others.

### For another program

`desk view --socket PATH` serves a run's screen to another program (a session viewer that tunnels
it to a browser) as plain RFB without authentication on a unix socket of mode 0600.

- A background process (`python -m desk.view`) serves it. It lives as long as the run, and
  `desk down` stops it, closing its viewers' connections and removing the socket.
- The password stays with libvirt: the process gets each connection to QEMU from
  `virDomainOpenGraphicsFD` with `SKIPAUTH`.
- libvirt can put the VNC display on a unix socket itself, but QEMU has no view-only mode for a
  client, so the process stands between.
- It speaks to QEMU as a shared client whatever the viewer asks for.

What the process does with a viewer's messages without `--control`:

| Message | |
|---|---|
| SetPixelFormat, SetEncodings, update requests | passed on |
| keys, pointer, clipboard, desktop resizes, power requests | dropped |
| a message it cannot size | ends the viewer's connection |

### Monitors 2 and on

libvirt gives a domain one VNC display, the first monitor's. With `--displays N` QEMU serves the
others on `<dir>/desk/<run>/<monitor>.sock` (`-vnc` through `qemu:commandline`, as libvirt has no
element for it).

- `<dir>` is where libvirt keeps a session's runtime files: `$XDG_RUNTIME_DIR`, else
  `~/.cache/libvirt/qemu` (`$XDG_CACHE_HOME`).
- Both are this user's alone, and under SELinux the VMs may create sockets there (`user_tmp_t`,
  `svirt_home_t`), which they may not in desk's default home.
- When that directory cannot be made, `desk up` says so and the run goes on without a picture of
  monitors 2 and on.

### Control of a Windows guest's other monitors

`--control` on a Windows guest's monitor 2 and on moves the pointer through the in-session agent,
as `desk click` does there: QEMU's absolute tablet, which Windows maps onto the primary monitor,
would put it on monitor 1.

- One thread sends the events in order and only the newest position between button changes, no
  closer together than the viewer sent them.
- Keys and the viewer's other input wait in the same line, so a key typed after a click reaches
  the window the click made active.
- A viewer that leaves lets go of the buttons it held, and so does `desk view --stop` (within
  3 s) before the process ends.

## Programs that show runs

Programs that show runs (a dashboard, a session viewer) have these commands:

| Command | What it gives |
|---|---|
| `desk ls --json --no-screens` | the list of runs for polling ([Run list as JSON](#run-list-as-json)) |
| `desk ls --json` | the same list with current screen sizes |
| `desk shot --peek -o FILE` | a screenshot |
| `desk view --socket PATH` | a view-only socket |
| `desk view --stop` | the end of a view |

- None of these commands resets the idle clock or adds to the run's timeline, so `desk gc` still
  takes the run down after `DESK_TTL` even with a viewer connected.
- `--peek` writes only the file `-o` names, never into the run's `shots/` or report.
- Opening a socket with `--control` counts as activity.

## Run list as JSON

```sh
desk ls --json --no-screens   # poll state and ownership without taking screenshots
desk ls --json                # also read each running monitor's size
```

Both print a JSON array, `[]` without runs, one object per run. `--no-screens` requires
`--json` and omits the `screens` key altogether, even for stopped runs. `monitors` still
comes from the run, without asking the guest. The full form can wait for a restore to finish
before libvirt takes a screenshot.

To detect support, run `desk ls --help` once per installed version. If it succeeds but does not
list `--no-screens`, use `desk ls --json` on that older desk only if screenshots are acceptable.
A failed help command leaves support unknown. Do not retry a failed listing as a full one:
exit 2 can also mean libvirt is unavailable, even with no local runs. Treat that as a failed
read, not `[]` or evidence that a VM stopped.

| Field | |
|---|---|
| `id`, `image` | the run and the image it started from |
| `created` | when the run was created, in Unix seconds; distinguishes runs that reuse the same `id` |
| `state` | `running`, or `stopped` when its domain is gone (QEMU ended, destroyed outside desk); also for the moment `desk up` starts it, so `stopped` alone is no reason to clean up |
| `needs_recovery` | `true` for a stopped run held for [observation recovery](observation.md#recovering-an-incomplete-observation) |
| `usbvfiod_ended` | the run's usbvfiod has ended (`desk up --usbvfiod`); `false` without one |
| `idle_seconds` | since the last command that used the run |
| `label` | who holds it, as `desk ls` shows it (scenario, `--label` / `$DESK_LABEL`, agent @ directory); `null`: none |
| `owner` | `$AGENT_SESSION` at `desk up`, whatever the starting program put there to find its runs again; `null`: not set |
| `agent_alive` | the coding agent that started the run still runs; `null`: no agent started it |
| `monitors` | how many monitors the run has |
| `screens` (full form only) | `[width, height]` of each monitor as the guest drives it now; `null` when stopped or when the look failed. Each size costs a screenshot of that monitor |
| `dir` | the run's directory |

Fields may be added later; the ones above keep their names and meaning.

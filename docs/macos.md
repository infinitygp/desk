# macOS guests

How desk runs x86-64 macOS 26 on the QEMU of reims-vgpu: what the host provides, how an image is
made from a VM installed outside desk, what a run's domain gets, how a run starts and how commands
reach the guest, and what desk refuses on macOS and why. What an agent needs to know to test on
macOS is in [skill/macos.md](../skill/macos.md); this file holds the choices behind it.

- [The host](#the-host)
- [Images](#images)
- [A run's domain](#a-runs-domain)
- [Starting](#starting)
- [Commands](#commands)
- [What macOS guests do not have](#what-macos-guests-do-not-have)

## The host

macOS runs on the QEMU fork of [reims-vgpu](https://github.com/steelbrain/reims-vgpu) (the CPU and
SMC changes macOS needs, the `reims-graphics-pci` device whose Metal runs on the host's GPU through
Vulkan). desk does not build or patch QEMU: the host names the fork's `qemu-system-x86_64` as
`macos_qemu` in `config.toml` (or `$DESK_MACOS_QEMU`), and each run starts it as its emulator, so
a new fork needs no new image. The fork changes daily upstream; a host keeps the build it tested.

What `desk doctor` checks under "macOS", once the host names a fork:

| Check | Problem and fix |
|---|---|
| the fork exists and `--version` runs | missing: the path to set; not executable: `chmod u+x -- BIN`; a library missing: the package with it (`libspice-server.so.1`: Fedora `spice-server`, Arch `spice`; `libcacard.so.0`: `libcacard`) |
| SELinux, when enforcing | QEMU of a session runs as `svirt_t`, which enters only `qemu_exec_t` and reads the ROMs and firmware in the fork's `share/qemu` only as `usr_t` (or `virt_content_t`), each file of it: `chcon -t qemu_exec_t -- BIN`, `chcon -R -t usr_t -- SHARE` |
| the screen runs get | `vulkaninfo` (vulkan-tools) lists the GPUs; without an answer no run starts unless `macos_graphics` names the screen, since no GPU is not the same as not knowing |
| what Metal needs | a Vulkan that answers, asked also where `macos_graphics` forces Metal, and on a host with SELinux a GPU in it: Metal on the CPU (lavapipe) compiles code, which `svirt_t` may not run (`execmem`); kernel 7.2 or newer (older kernels give an AMD GPU wrong guest pages) and `/dev/udmabuf` open to the user. Problems only where runs would get Metal |

A host without a fork has no macOS runs and no problem for lacking one.

## Images

Nothing of Apple's is in desk: no installer, no disk, no SMC key. The image `macos-26` (block
`images/distros/macos`, `installer = "reims-vm"`) is made from a reims-ctl VM the host prepared,
which the host's image file names:

```toml
# ~/.config/desk/images/macos-26.toml
distro = "macos-26"
reims_vm = "/path/to/reims-ctl/vms/NAME"
```

The VM is made with `reims-ctl create` and installed through its Recovery (`startosinstall`), then
prepared once, from its own Terminal and over SSH:

- the account `desk` (its password `desk`), logged in automatically (`/etc/kcpassword` and
  `autoLoginUser`: `sysadminctl -autologin` fails with error 22), no sleep (`pmset -a sleep 0
  displaysleep 0`), no automatic updates;
- `sudo` without a password for `desk`, SSH on (`launchctl enable system/com.openssh.sshd`), and
  desk's key (`<home>/keys/id_ed25519.pub`) in the `authorized_keys` of `desk` and of root
  (`/var/root/.ssh`): root logs in with a key, as `PermitRootLogin prohibit-password` allows;
- Xcode Command Line Tools for building (`softwareupdate -i "Command Line Tools for Xcode ..."`,
  no Apple ID needed).

reims-ctl writes the command it starts the VM with into the VM's `logs/qemu.log` at every start,
where desk reads it; the VM is shut down before the build. `desk image build macos-26` (or `desk
maintain --only macos-26`) then makes a build:

- copies of the VM's two disks, `qemu-img convert`ed without the VM's snapshots (55 GB and 6
  minutes for a macOS with the Command Line Tools): the system disk, and OpenCore's, which boots
  it. A running VM's disk is locked by its QEMU and refused;
- the arguments libvirt has no element for, as reims-ctl starts the VM with them: `-cpu`
  (`vendor=GenuineIntel`, `+invtsc`, `vmware-cpuid-freq`), the SMC (`isa-applesmc` with its
  key), `-smbios`, `-global`. The key stays on the host, in the build's `domain.xml` and in
  libvirt's log of each run; desk's reports never hold the domain;
- the system's UEFI firmware without Secure Boot, chosen by libvirt, with fresh variables: QEMU
  under `svirt_t` cannot read a firmware file kept in a home directory, and macOS boots from
  OpenCore with any variables;
- a domain with both disks on SATA, OpenCore's first with `boot order='1'`: NVMe, which reims-ctl
  uses, cannot be saved by libvirt, and with memory preallocated SATA came within seconds of
  reims-ctl's start.

The build is the place to change when desk installs macOS itself: runs only read the build's
disks, its `domain.xml` and its variables. Everything installed later is kept with `desk image
save`, which copies OpenCore's disk along.

## A run's domain

`prepare_domain_xml` with `graphics` (`virt._macos`) keeps the template's QEMU arguments, which it
drops for every other guest, and gives the run:

- `<ps2 state='off'/>`: macOS has no PS/2 driver, and a domain whose only keyboard is PS/2 (desk
  leaves out the USB one where there is a PS/2 one, for Windows) gets no key through; without the
  PS/2 devices libvirt gives q35 the USB keyboard and tablet are all there is;
- a `qemu-xhci` of `ports='7'`: behind 15+15 ports macOS lists no USB device, and the keyboard and
  tablet are lost;
- its RAM as a shared memfd, allocated at the start (`<allocation mode='immediate'>`): under
  nested KVM the boot took twice as long without it (60 s to SSH instead of 27);
- no guest agent channel, no sound card, its own copy of OpenCore's disk (QEMU opens it for
  writing), and the host's fork as emulator;
- its screen, from the host: VMware's SVGA where Vulkan has no GPU, `reims-graphics-pci` (Metal)
  where it has one; `macos_graphics = "vmware-svga"` or `"metal"` in `config.toml` forces one, so a
  host with a GPU can still test on SVGA. With Metal the device's 1 GiB BAR must lie below 4 GiB,
  which no PCIe root port's window gives (the guest's driver leaves the device and macOS
  panics), so it, the network card and the USB controller sit on the root bus at reims-ctl's
  addresses, without root ports, with `-machine max-ram-below-4g=1G`.

`REIMS_VGPU_WINDOW=0` keeps the fork from opening a window: desk takes the screen through QEMU
(`screendump`), as for every guest, and VNC shows the same console.

Not settled for Metal: on a host with SELinux and no GPU (lavapipe), QEMU under `svirt_t` was
refused `execmem` and crashed; it ran with `<seclabel type='none'/>`, which desk does not give.
The device's option ROM (`romfile=`) is not passed either.

## Starting

macOS runs always boot cold: there is no warm state and no snapshot, also with SVGA, where a
saved state would restore. Six starts of `desk up` with SVGA on a nested KVM host without a GPU
(4 vCPUs, 8 GiB) took from the start of the domain 30-161 s to SSH, 57-195 s to the desktop on
the screen and 111-333 s to a calm guest, when the run is handed over. The slowest start was the
one during which other runs loaded the host (load 15-21); the rest of the spread is not explained.

`desk up` waits for SSH, then for Dock and Finder (`ready`), then for the desktop on the screen:
Dock and Finder run 11-29 s before macOS draws them, and the boot screen holds still meanwhile,
so a still screen alone is no desktop. The boot screen (black, the logo, a progress bar) packs into
about 0.005 bytes a pixel as PNG, the desktop into 0.1 and more; desk waits for a screen over 0.02
and then for three equal frames a second apart (`macos.wait_desktop`, at most 180 s).

Provisioning runs in every run, since there is no warm state to keep it: the guest's own name,
`desk-macos` (passt hands a guest the host's name, which macOS takes), and the time zone of the
host's guests, set by its link with a notification for running programs (`systemsetup
-settimezone` fails over SSH with error -99 and sets it later). Then the run waits until the guest
is calm (`calm_seconds`, [windows.md](windows.md#a-calm-guest)): macOS works in the background for
a minute or more after the desktop appears, on all four vCPUs at first.

## Commands

Commands run in bash 3.2 whatever the account's login shell (zsh for `desk`, sh for root). macOS
has neither `timeout` nor `setsid`, so the time limit uses job control: `set -m` puts the command
in a process group of its own, and a watchdog in another one sends the group TERM, then KILL to
what is left 5 s later; what the command started in the background ends with it. Once it has
fired, the watchdog ignores TERM, so the end of the command's first process does not call it off
while a child that ignores TERM goes on, and the shell waits for it: the command returns once its
whole group is gone, at once when all of it ends at the TERM. The shell's own job notices go to a
stderr that is dropped, the command's to the session's. `desk selftest` tries it in the guest
every time.

## What macOS guests do not have

Each of these ends with exit 2 and what to do instead:

| | Why |
|---|---|
| the accessibility tree (`desk a11y`, `find`, clicks by name, `focus`, `action`, `set-text`), `desk exec --gui`, `desk browser` | not read on macOS yet: reading it needs a TCC consent for `sshd-keygen-wrapper`. A program started by `desk exec -- open -a APP` opens in the logged-in session |
| `desk clock`, `desk exec --agent` | no qemu-guest-agent for macOS |
| a warm state, `desk snapshot` | every run boots cold; `desk image save` keeps a prepared disk instead |
| `desk up --displays/--resolution/--scale`, `desk display --resolution/--scale` | one monitor, at the size macOS sets |
| `desk usb`, `desk up --usb/--usbvfiod` | desk hands no USB devices to macOS |
| `desk disk add` | with Metal nothing is plugged into the root bus while the guest runs; with SVGA libvirt plugs a virtio disk into a free root port, and macOS does not see it |
| `desk offline` | desk has no firewall rules for macOS |

The report of a macOS run says NOT CHECKED where other guests list failed units and log errors:
desk does not read macOS's logs yet.

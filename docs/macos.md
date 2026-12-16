# macOS guests

How desk runs x86-64 macOS 26 on the QEMU of reims-vgpu: what the host provides, how desk installs
an image, what a run's domain gets, how a run starts, how commands reach the guest, how desk reads
the accessibility tree there, and what desk refuses on macOS and why. What an agent needs to know
to test on macOS is in [skill/macos.md](../skill/macos.md); this file holds the choices behind it.

- [The host](#the-host)
- [Images](#images)
- [A run's domain](#a-runs-domain)
- [Starting](#starting)
- [Commands](#commands)
- [The accessibility tree](#the-accessibility-tree)
- [The report](#the-report)
- [What macOS guests do not have](#what-macos-guests-do-not-have)

## The host

macOS runs on the QEMU fork of [reims-vgpu](https://github.com/steelbrain/reims-vgpu) (the CPU and
SMC changes macOS needs, the `reims-graphics-pci` device whose Metal runs on the host's GPU through
Vulkan). desk does not build or patch QEMU: the host names the fork's `qemu-system-x86_64` as
`macos_qemu` in `config.toml` (or `$DESK_MACOS_QEMU`), and each run starts it as its emulator; a
build of an image also needs the fork's reims-ctl ([Images](#images)). The fork changes daily
upstream; a host keeps the build it tested.

What `desk doctor` checks under "macOS", once the host names a fork:

| Check | Problem and fix |
|---|---|
| the fork exists and `--version` runs | missing: the path to set; not executable: `chmod u+x -- BIN`; a library missing: the package with it (`libspice-server.so.1`: Fedora `spice-server`, Arch `spice`; `libcacard.so.0`: `libcacard`) |
| SELinux, when enforcing | QEMU of a session runs as `svirt_t`, which enters only `qemu_exec_t` and reads the ROMs and firmware in the fork's `share/qemu` only as `usr_t` (or `virt_content_t`), each file of it: `chcon -t qemu_exec_t -- BIN`, `chcon -R -t usr_t -- SHARE` |
| the screen runs get | `vulkaninfo` (vulkan-tools) lists the GPUs; without an answer no run starts unless `macos_graphics` names the screen, since no GPU is not the same as not knowing |
| reims-ctl, which a build needs | `macos_ctl`, else `reims-ctl` on `PATH`, and its `--version`: a problem only where it is named and does not run; where there is none, the line says that building an image needs it |
| what Metal needs | a Vulkan that answers, asked also where `macos_graphics` forces Metal, and on a host with SELinux a GPU in it: Metal on the CPU (lavapipe) compiles code, which `svirt_t` may not run (`execmem`); kernel 7.2 or newer (older kernels give an AMD GPU wrong guest pages) and `/dev/udmabuf` open to the user. Problems only where runs would get Metal |
| the host's memory settings, where runs get Metal | notes, not problems, as reims-ctl doctor gives them, since runs work either way: `lru_gen min_ttl_ms` above 0 lets the kernel kill a run's QEMU with RAM free (`echo 0 \| sudo tee /sys/kernel/mm/lru_gen/min_ttl_ms`, and a line in `/etc/tmpfiles.d` to keep it); with an NVIDIA card, a `vm.max_map_count` below a mapping per 4 KiB page of the largest macOS image's memory makes the GPU copy the rest of it (`sudo sysctl -w vm.max_map_count=N`, and a file in `/etc/sysctl.d`) |

A host without a fork has no macOS runs and no problem for lacking one.

## Images

Nothing of Apple's is in desk: no installer, no disk, no OpenCore image, no SMC key. `desk maintain
--only macos-26` (or `desk image build macos-26`) makes the image `macos-26` (block
`images/distros/macos`, `installer = "macos"`) from nothing, with what the host has:

- the fork (`macos_qemu`) and the reims-ctl of the same reims-vgpu build, named as `macos_ctl` in
  `config.toml` (or `$DESK_MACOS_CTL`; else the one on `PATH`), with reims-util beside it. A release
  archive of reims-vgpu has both in its `bin/`, and reims-vgpu's `scripts/install-ctl.sh` installs
  them. The
  build's OpenCore image for Metal holds the kexts of that reims-ctl, which must match the fork's
  `reims-graphics-pci`: a fork of another build needs a new build of the image for Metal runs
  (`desk image build --force macos-26`). The build's `meta.json` names the reims-ctl that made it;
- the network: Apple's recovery image (961 MB, kept for the next build), macOS itself, which the
  recovery's installer fetches (about 14 GB), and the Command Line Tools come from Apple;
- about 40 GB for the disk, and an hour.

Once the base build exists, `desk maintain` (including the optional weekly timer) selftests it
even though macOS has no warm state. It reinstalls only when the install definition changes,
never on age alone. `desk image list` marks the last selftest as being of another build if its
base is no longer current or the image has no build. Older results that did not record a base
get the same note until the next selftest.

desk runs reims-ctl with its files in `<home>/cache/reims-ctl` and the fork as its QEMU
(`REIMS_CTL_QEMU`): one unpacked from an archive would take the archive's own QEMU, which does not
start on Fedora, and the user's own reims-ctl VMs and settings stay as they are.

A build goes through these parts, each with a time limit; the build's `meta.json` records the
minutes each took:

1. reims-ctl makes a VM in the cache (`create --macos 26 --prev-lang en-US:0 --graphics
   vmware-svga`): Apple's recovery image and an OpenCore image that presents one Mac, with its
   serial number, and the installer's language, so Recovery asks for none. `set --graphics
   reims-vgpu` makes the OpenCore image again for Metal, with reims-vgpu's kexts, presenting the
   same Mac; both leave SIP on. `command` gives the QEMU arguments libvirt has no element for. The
   build keeps both OpenCore images, `opencore.qcow2` and `opencore-metal.qcow2`, and deletes the VM.
2. Recovery: a domain like a run's, with VMware's SVGA and the recovery image as a third disk,
   `build-macos-26`, so `desk image shot macos-26` shows its screen. Once Recovery's window holds
   still, desk opens its Terminal (Shift-Command-T) and types one line, which fetches
   `recovery.sh` from a server desk runs for the build on the host's loopback: passt lets the guest
   reach it at its gateway's address, as it lets every guest, so the server answers only paths that
   start with a token of the build. The script erases the disk of the image's size and starts
   `startosinstall --agreetolicense --installpackage desk.pkg`.
3. The install, about 50 minutes and a few restarts. desk's package is a product archive without a
   payload, made by desk (`macos.flat_package`), whose `postinstall` marks Setup Assistant done
   (`.AppleSetupDone`) and leaves `firstboot.sh` to a LaunchDaemon. On macOS 26 the package is
   installed in the installed system's first boot, which goes on to the login window without a
   restart, so `postinstall` starts the LaunchDaemon at once, and `firstboot.sh` waits for the
   installer to be done and the login window to be up. It makes the system desk's guest:
   - the account `desk`, an administrator whose password is `desk`, with the per-account screens
     of Setup Assistant marked seen. Made this early, the account is in the admin group's records
     but not in macOS's membership cache, which SSH's access check (`pam_sacl` for
     `com.apple.access_ssh`) and the password dialogs ask: `dsmemberutil flushcache`;
   - desk's key (`<home>/keys/id_ed25519.pub`) for it and for root (`/var/root/.ssh`: root logs in
     with a key, as `PermitRootLogin prohibit-password` allows), sudo without a password, SSH on;
   - logged in at every boot (`/etc/kcpassword` and `autoLoginUser`: `sysadminctl -autologin` fails
     over SSH with error 22), no windows reopened at login, the wheel scrolling as in other guests
     (no "natural" scrolling, which turns `desk scroll` around);
   - QEMU's USB keyboard declared as ANSI (no Keyboard Setup Assistant), no sleep, the host name
     `desk-macos`, no widgets on the desktop (the weather and the calendar would change every
     screenshot), no screen saver (after 20 idle minutes it plays an aerial video, which without a
     GPU is decoded on the CPU, keeps two vCPUs busy and hides the desktop from screenshots);
   - no updates downloaded or installed by themselves (`AutomaticDownload`,
     `AutomaticallyInstallMacOSUpdates`, `ConfigDataInstall`, `CriticalUpdateInstall`, the App
     Store's `AutoUpdate`). macOS 26 still looks for updates and shows a badge: it drops
     `AutomaticCheckEnabled`, and `softwareupdate --schedule off` changes nothing.

   Then it powers the VM off. The scripts send their log to the host as it grows, and one that fails
   says `desk: failed:` with the line that failed (`firstboot.sh` powers the VM off then too), which
   ends the build with that line.
4. The first boot of the domain runs get (without the recovery image) and, over SSH, `install.sh`:
   the Command Line Tools from Apple's software update, the newest the list offers, without an
   Apple ID, and desk's helper `axdump` (`axdump.swift`) built with them.
5. Accessibility and Full Disk Access over SSH, with SIP on. TCC holds
   `sshd-keygen-wrapper` responsible for what runs over SSH, and its database cannot be written with
   SIP on, so desk gives both permissions as a person does. `axdump --prompt` makes macOS ask, desk
   clicks "Open System Settings", then the switch on the row of `sshd-keygen-wrapper` in Privacy &
   Security, and types the password macOS asks for. It finds them with Vision, which reads the
   text of desk's screenshot in the guest (`axdump --text`), and the windows on the screen
   (`axdump --windows`); whether it took, `axdump` says. Then desk opens General → Sharing,
   scrolls to Remote Login, clicks its info button, switches on “Allow full disk access for remote
   users” and confirms with the account password.
6. The checks, over SSH: SIP on (`csrutil status`), sudo without a password, `desk` logged in, no
   sleep, no updates fetched or installed, the host name, clang and swiftc building universal binaries
   (`lipo -archs`: x86_64 arm64), and Finder's accessibility tree. To check disk access, `ls` must
   list `~/Documents`, `~/Desktop` and `~/Downloads` as `desk` and `/Users/desk/Documents` as root.
   A build that fails any check is discarded.
7. Settling: until the guest stays calm for `calm_seconds`, as `desk selftest` wants it after a
   start, at most 30 minutes. What macOS does in the background after its install (Spotlight,
   caches) it does once, in the build, instead of in every run, which boots the build's disk cold.
   Then the guest powers off; `desk maintain` selftests the build before it switches to it.

Setup Assistant is left out rather than clicked through: its 18 screens would have to be told apart
by their words alone, as no accessibility tree can be read before there is an account with the
consent; the package is one place for the whole preparation, and startosinstall takes it unsigned
(macOS 26.7.3).

A part that does not see what it waits for within its time limit (Recovery on the screen, the
script fetched, the first boot powering the VM off, a dialog of the consent) ends the build: the
error names the last screenshot, kept with the scripts' logs in
`<home>/logs/build-macos-26/<version>/`, the build is deleted, and the image stays at its current
build.

The build's domain keeps the arguments libvirt has no element for, as reims-ctl would start the VM
with them: `-cpu` (`vendor=GenuineIntel`, `+invtsc`, `vmware-cpuid-freq`), the SMC (`isa-applesmc`
with its key), `-smbios`, `-global`. The key stays on the host, in the build's `domain.xml` and in
libvirt's log of each run; desk's reports never hold the domain. The firmware is the system's UEFI
without Secure Boot, chosen by libvirt: QEMU under `svirt_t` cannot read one kept in a home
directory, and macOS boots from OpenCore with any variables. Both disks are on SATA, OpenCore's
first with `boot order='1'`: NVMe, which reims-ctl uses, cannot be saved by libvirt, and with memory
preallocated SATA came within seconds of reims-ctl's start. They say they are solid-state
(`rotation_rate='1'`): a SATA disk of unknown rotation is a hard disk to macOS, whose APFS then
defragments it in the background (`apfsd`).

Everything installed later is kept with `desk image save`, which copies both OpenCore images along.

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

With a GPU (an AMD one with RADV, on Fedora with SELinux enforcing) QEMU runs under libvirt's
dynamic `svirt_t` label: the guest's `system_profiler` shows the host's GPU with Metal 3, and
Metal's compute and render work. Session libvirt gives QEMU an `XDG_CACHE_HOME` in the domain's
own directory (`svirt_image_t`), which goes with the run; the Vulkan driver keeps its shader
cache there. Those runs wrote nothing to `~/.cache/reims-vgpu-rt` (`cache_home_t`), where a run
under `<seclabel type='none'/>` kept reims-vgpu's cache; whether SELinux refused them something
there only the audit log tells. Without a GPU (lavapipe) QEMU under `svirt_t` was refused
`execmem` and crashed; it ran with `<seclabel type='none'/>`, which desk does not give, so
`desk doctor` names that case. The device's option ROM (`romfile=`) is not passed: without it
the screen and input work and VNC answers.

## Starting

macOS runs always boot cold: there is no warm state and no snapshot, also with SVGA, where a
saved state would restore. Six starts of `desk up` with SVGA on a nested KVM host without a GPU
(4 vCPUs, 8 GiB) took from the start of the domain 30-161 s to SSH, 57-195 s to the desktop on
the screen and 111-333 s to a calm guest, when the run is handed over. The slowest start was the
one during which other runs loaded the host (load 15-21); the rest of the spread is not explained.
With Metal, on the same host given an AMD iGPU (RADV), four starts took 22-55 s to SSH, 47-85 s
to the desktop and 100-192 s to calm. The two faster ones began at load 2-3 with all of the
guest's memory on huge pages (the fork's QEMU logs how much, `memory backend 'pc.ram'`), one of
them at load 15 by calm; the slower ones ran at load 20-26 with all of it, and at load 4-6 up to
SSH and 14-17 after it with half of it. The spread is not explained.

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

## The accessibility tree

`desk a11y`, `find`, clicks by name or `@ref`, `focus`, `action`, `set-text` and the scenario steps
built on them read macOS's accessibility API (AX). desk's helper `axdump`, which the image's build
compiles in the guest ([Images](#images)), answers over SSH, as the account, the questions
`desk/guest_a11y.py` answers on Linux and `uia.ps1` on Windows, in the same JSON (`axdump
snapshot|resolve|scroll|action|focus|select|read|set-text|clipboard JSON`), each within 50 s in the
guest. What runs over SSH may use AX because of the image's consent for `sshd-keygen-wrapper`. A
change to `axdump.swift` changes the install definition: the next `desk maintain` rebuilds an
installed image and selftests it before switching.

What a listing holds:

- by default the focused window of the frontmost application, its menu bar and what else that
  application shows (an open menu, the desktop's icons): on a fresh run, where Finder has no
  window, Finder's menu bar and the desktop. The frontmost application is the one NSWorkspace names:
  AX's own answer (`AXFocusedApplication` of the system-wide element) does not reach a process of
  an SSH session (AXError -25204). A sheet (the Save panel) is the focused window, inside the
  window it belongs to, which is listed with it. `--app` lists the windows of the applications
  whose name holds the text, `--all` those of every application with a window on the screen (the
  Dock's list too);
- not walked: minimised windows, a tooltip that is not shown, the items of a closed menu of the menu
  bar (AX keeps them while it is closed, off the screen), the parts of scroll bars; an outline's
  rows only through their cells, which have the names;
- roles in the words desk uses on every guest (AT-SPI's): AXButton `button`, AXCheckBox `check box`
  (`switch`, `toggle button` by its subrole), AXRadioButton `radio button` (`page tab` for a tab),
  AXTextField `entry` (`password text` for a secure one), AXTextArea `text`, AXStaticText `label`,
  AXPopUpButton and AXComboBox `combo box`, AXMenuBarItem and AXMenu `menu`, AXMenuItem `menu item`,
  AXRow `table row` (`tree item` in an outline), AXCell `table cell`, AXWindow `window`, AXSheet and
  dialogs `dialog`; any other AX role in words (AXSplitGroup `split pane`, AXLevelIndicator `level
  bar`);
- names: AXTitle, else AXDescription, else a label's text, else the text of the element AX names as
  its title (a field's label: `entry "Save As:"`), else the placeholder of an empty field; a window's
  title bar buttons are `close`, `minimize`, `zoom` and `full screen`. Marks of the direction of text
  are left out (Calculator puts one before every character it shows). Values: a field's text, a
  pop-up button's choice, a slider's number;
- states: `focused` (the frontmost application's `AXFocusedUIElement`, which takes the keys: AX
  says `AXFocused` of every cell of a list that has the focus), `checked` (AXValue 1 of a check box, radio button or switch, a menu
  item's mark), `selected`, `expanded`, `editable` (a field whose value AX may set), `active` (the
  main window), `disabled`;
- places in the screenshot's pixels: AX gives points from the top left of the screen, and desk
  multiplies them by the screenshot's width over the screen's in points, which the helper reports
  (2 in a Retina-like mode; VMware's SVGA has 1). What a scroll area cuts off is outside the visible
  area (`--offscreen`), also where its box lies over another part of the window.

Before a click by name or `@ref`, the helper asks AX what is at the points of the element's box that
its scroll areas show (`AXUIElementCopyElementAtPosition`), the middle first, and the click goes to
the first where the element itself, something inside it or its label is: Calculator's last row,
which the Dock covers at 1280x800 but for its top, is clicked there. Where something else is at
every point, the click is refused and names it; listings mark what is covered that way too, within
3 s of hit tests. An element scrolled away is brought into view with `AXScrollToVisible`, or else
by each scroll area around it (`AXMakeScreenRectVisible`, all Finder's sidebar has), then clicked.

`desk set-text` clicks into the field, selects its text through AX (`AXSelectedTextRange`; the
remote fields of a sheet, the Save panel's, take no Command keys) and types it with real keys. Text
the keyboard cannot type is pasted (Command-V) through the pasteboard; where that does not reach the
field, it is set through AX, and desk says so (a scenario's `set_text` ends with exit 2). The field
is read back afterwards. `desk focus` makes the application frontmost (`AXFrontmost`), raises the
window and says when macOS kept it behind.

A listing ends after 20 s and says it was cut short; each AX request may take 2 s. Without the
consent, with an image built before its helper answered desk, with a helper that failed, or with an
application of the listing that does not answer, also in its middle (Finder for a moment after a
login), desk did not look: exit 2 with what to do, never a tree without what it could not read. `desk selftest` clicks 7 x 6 = in Calculator by name and reads 42 back.

Not read: the web content of Chromium and Electron applications, which they build only for a screen
reader (AXEnhancedUserInterface, AXManualAccessibility; not tried), the status items at the right
of the menu bar, and the text of containers (`text` in listings). An element that a sticky bar
covers is not moved to the top or bottom edge of its view, as on Linux: AX has no action for it.
`desk action` names AX's actions as they are (`AXPress`, `AXShowMenu`).

## The report

`desk report` and `desk down` count from when `desk up` handed the guest over, after provisioning
and settling, as on other cold boots. A reboot during the run does not reset that time. Over SSH
as root, with the Command Line Tools' Python, desk reads:

- **Crashes.** New `.ips` files directly in `/Library/Logs/DiagnosticReports` and in the logged-in
  user's `~/Library/Logs/DiagnosticReports` (not root's home). Both were readable without Full Disk
  Access. The files go beside `report.md`; the count and list are for process crashes (JSON header
  `bug_type` 309) whose `captureTime` is in the run. The second JSON object names the process and
  the exception. Other diagnostics are not crashes. On macOS 26.7.3 with VMware SVGA, a clean boot
  left **no recurring `.ips` crashes**. The `.diag` and `.shutdownStall` files already on the disk
  came from installation. No crash is filtered by name.
- **Errors and faults.** `log show --start @SECONDS` from the unified log, one entry per line in
  `journal.txt` when there are any. There is no warning level. The guest checks the final count of
  `--style ndjson` before desk accepts the result. It sends just the time, level, process, PID and
  message: a minute of the raw JSON took 8 MiB even without a test running.
- **Package installs.** `pkgutil --regexp --pkg-info '.*'` reports the latest install time of each
  receipt still present. This misses removals, forgotten receipts and apps copied into place.

`launchctl list` does not give a list of failed jobs. On the clean guest eight system jobs and
one user job had nonzero last statuses, including `bluetoothd` and `BlueTool` with live PIDs.
There is no time for the exit either. The report therefore has no failed-services count.

### Noise and limits

The clean guest logged hundreds of errors and faults in the first minute after it was ready.
`desk/guest_macos_logs.py` filters these recurring sources **by system executable path**, so a
test binary of the same name still counts:

- the VM has no Bluetooth or Wi-Fi radio and no iCloud account: skip `BlueTool`, `bluetoothd`,
  `WirelessRadioManagerd`, `audioaccessoryd`, `WiFiAgent`, `searchpartyuseragent`,
  `findmylocateagent`, `cloudd` and `privatecloudcomputed`;
- for shared services skip only the repeated messages about memory limit conversion
  (`runningboardd`), SQLite file protection on this volume (`dasd`), unexpected Mach time
  (`timed`), failed push preference writes (`cfprefsd`, `apsd`), and the thousands of
  `Unhandled type` and missing cloud documents root messages from `XProtectRemediator*`.

The rest includes background activity too. Look for the application's PID before attributing an
error to it. For a service the filter skips, ask `log show` directly.

`ReportCrash` finished writing about 1.6 s after a test program called `abort()`. Desk allows at
least 3 s from the start of collection before scanning the directories, reading the log and
receipts meanwhile. A later report can still be missed. The guest stops `log show` after 90 s,
and each of the other reads after 30 s. An unreadable or incomplete source says `NOT CHECKED`
with the reason; readable crash reports are still listed when another file cannot be read or the
files exceed 64 MiB in total.

## What macOS guests do not have

Each of these ends with exit 2 and what to do instead:

| | Why |
|---|---|
| `desk exec --gui`, a scenario's `gui` step, `desk browser` | desk starts no programs in the session itself; one started by `desk exec -- open -a APP` opens in the logged-in session |
| `desk clock`, `desk exec --agent` | no qemu-guest-agent for macOS |
| a warm state, `desk snapshot` | every run boots cold; `desk image save` keeps a prepared disk instead |
| `desk up --displays/--resolution/--scale`, `desk display --resolution/--scale` | one monitor, at the size macOS sets |
| `desk usb`, `desk up --usb/--usbvfiod` | desk hands no USB devices to macOS |
| `desk disk add` | with Metal nothing is plugged into the root bus while the guest runs; with SVGA libvirt plugs a virtio disk into a free root port, and macOS does not see it |
| `desk offline` | desk has no firewall rules for macOS |

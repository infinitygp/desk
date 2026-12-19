# Windows guests

How the Windows images are installed and provisioned, how desk tells that a Windows guest is
calm, and how the agent in the logged-in session works. What an agent needs to know to test on
Windows is in [skill/windows.md](../skill/windows.md); this file holds the choices behind it.

- [Installation](#installation)
- [Commands](#commands)
- [Keyboard](#keyboard)
- [Background work](#background-work)
- [Defender, settings and other provisioning](#defender-settings-and-other-provisioning)
- [A calm guest](#a-calm-guest)
- [The in-session agent](#the-in-session-agent)

## Installation

`windows-11` stays on Windows 11 Enterprise evaluation **26H2** (build 26300).
Use `desk image add windows-11.25h2` for **25H2** (build 26200). The dot is part of
the version: a dash would make `25h2` an addon of `windows-11`.

Both use [one block](../images/distros/windows/block.toml). The answer file, first boot,
agent, provisioning, idle and licence checks are shared. Each release has its own install,
warm state and 90-day licence. `desk maintain` reinstalls just the release due for renewal.
The ISO, the virtio-win ISO and the Win32-OpenSSH MSI are downloaded into `cache/` when missing
and checked against the SHA-256 values pinned in the block.
The releases share cached copies of virtio-win and OpenSSH. Each download is checked
in a private directory before it becomes visible to another build.

For another release add a `[versions."11.<release>"]` table with a distinct `iso` cache
name, Microsoft's release-specific `iso_url` and `iso_sha256`. Keep `[versions.11]` for
26H2. If the tasks under `\Microsoft\Windows\Setup\` differ, override `windows_setup_tasks`
in that table. 25H2 has no `PITRTask`, so its list is empty. A missing task that *is*
listed still fails provisioning. The warm fingerprint uses the script as sent to the
guest: for 26H2 that is the same script as before the block had versions.
In an image file, `windows_setup_tasks = []` overrides the block's list with no tasks.
Omit the key to inherit the list for that release.

Before listing the new release, build it, warm it, run `desk selftest IMAGE --reboot`
and check the installed build in a run (the desktop watermark can show an older build):

```sh
desk -r RUN exec -- 'Get-ItemProperty "HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion" | Select-Object DisplayVersion,CurrentBuild,UBR,EditionID'
```

| Part | Choice | Note |
|---|---|---|
| TPM | none | LabConfig bypass |
| Disk | virtio, with the viostor driver loaded by Setup | QEMU 10.2's AHCI emulation crashes under Windows |
| Network | e1000e | inbox driver |
| Shell | OpenSSH from the MSI, with PowerShell as the shell | |
| Guest tools | virtio-win | the display driver and qemu-guest-agent |

The install also:

- brings WebView2 up to date with Microsoft's bootstrapper (signature checked);
- compiles .NET's native images;
- turns off what works in the background during tests and no test needs: the updater of Edge and
  WebView2, SysMain, the search indexer, telemetry and Delivery Optimization.

## Commands

Commands are sent as `powershell -EncodedCommand`, since Windows' command line mangles quotes.

A command of several words is a program and its arguments: `guest.command` quotes each for
PowerShell (`& 'prog' 'arg'`) and escapes the double quotes and trailing backslashes that Windows
PowerShell 5.1 leaves as they are when it passes an argument with a space in double quotes.
POSIX quoting (`shlex`) there turned `'a b'` into ` a b `.

## Keyboard

Keys go through the PS/2 keyboard. The install has a USB one as well, as this OVMF build ignores
PS/2 at the CD prompt.

- QEMU queues 16 scancodes for the USB keyboard, which Windows takes one per poll. A Windows busy
  for a moment (after a restore, Defender scanning) lost keys typed 40 ms apart, while PS/2, read
  by an interrupt each, kept up at 2 ms.
- Warm-ups and cold boots leave the USB one out of the domain (`virt.spare_usb_keyboards`).
- Unplugging it from a running guest instead lost keys too: Windows took the unplug seconds
  later, in the middle of typing.
- A warm state saved with it restores as it is, and `desk maintain` makes it again.

The PS/2 queue also holds only 16 bytes. An uppercase Polish letter takes eight
(right Alt, Shift and the letter, down and up). With the guest CPUs paused for a
second after character 24, QEMU accepted every `input-send-event`, but Notepad
received only characters 25 and 26 on resume. The next key typed afterwards
appeared immediately after character 26. Waiting for the screen to settle cannot
recover those lost keys.

The Windows selftest therefore reads the whole prefix in Notepad through UI
Automation before sending the next character. A late read costs part of the same
ten-second retry budget for the line. It never retypes a character. This check is
specific to the selftest, where the editor and its expected contents are known.

## Background work

Provisioning turns off what Windows itself does in the background, each seen keeping an idle
guest busy:

- Automatic Maintenance: defragmenting, clean-up and Defender's scheduled scan, which start
  after minutes without input, and UI Automation and SSH are no input.
- The compatibility appraisal and OneDrive's update tasks.
- Windows Update, whose orchestrator scans and installs Store updates despite the policy of the
  install.

How Windows Update is kept off:

- Its policy names an update server where nothing listens.
- Its services and Delivery Optimization are disabled.
- Its scan tasks, the Store's and the language components' are off. The orchestrator's refuse an
  administrator, so a one-shot task does it as SYSTEM.

Provisioning reads all of it back and fails naming what did not hold.

A guest therefore cannot add optional features or language packs, and the Store and winget's
Store source have no server.

What is left: the Widgets feed still loads once per boot, and Defender still updates its
signatures about a minute after a restore.

## Defender, settings and other provisioning

- Provisioning excludes the folders where tests run and write programs from Defender, whose
  real-time protection Tamper Protection keeps on: `C:\Users`, `C:\desk`, the program folders,
  `C:\ProgramData`, Windows' `Temp` and `Installer`. AMSI blocks a script that excludes the
  whole drive.
- It opts in to early feature updates and enables the taskbar position and size features
  (59213768, 61090762) with ViVeTool v0.3.4 (GPL-3.0, downloaded and checked against a pinned
  SHA-256). A feature flag cannot add a feature the build does not ship.
- `desk/winsettings.py` writes theme, taskbar, transparency and text size where the Settings app
  writes them, applies contrast themes by opening their theme file in the session and the
  wallpaper with `SystemParametersInfo` there (from SSH it changes nothing), and reads every
  setting back.
- No accent colour: Settings derives a palette from it that nothing else computes.
- Notepad's first-run teaching tip is marked closed in its settings: UI Automation gets nothing
  from its window while the tip is open.
- Provisioning turns the IANA time zone into Windows' id with ICU's `ucal_getWindowsTimeZoneID`
  (`icu.dll`, part of Windows), and the layout into the en-US input method (00000409 or
  00000415).

## A calm guest

A guest that was just started or restored may work in the background for minutes, and a test
started meanwhile shares the CPU with it. Two things answer that: the warm state is saved only
once Windows has settled, and `calm_seconds` asks for a guest that stays calm after a start.

### Before the warm state is saved

`idle` waits until Windows' boot work is over (2 minutes in a row under 5 % CPU, as its delayed
work came after shorter lulls) and empties the standby list, the file cache that would make up
almost half of the saved memory.

A warm-up fails when `idle` exits with an error or does not finish within 16 minutes: a guest
that did not settle would hand its background work to every run.

### How calm is measured

`desk/calm.py` measures from the host without asking the guest: the CPU time libvirt reports for
the run's QEMU process (the vCPUs and the device emulation done for the guest), sampled every
3 s.

| | Limit |
|---|---|
| Calm | under 1 vCPU on average and under 2 in any 15 s |
| A start, restored or booted, waits | until the last 15 s averaged under 1 vCPU, 5 minutes at most |
| `desk selftest` watches | for `calm_seconds` after the start (`windows-11`: 180) |

- The number counts all work done for the guest, and depends on the host's speed and load.
- A guest that is waiting for its disk is not busy, and bursts shorter than 15 s are not seen.

### What happens when the guest is not calm

- A start warns when the guest is still working after its 5 minutes. A restored guest finds its
  clock moved on by the age of the warm state and starts what its schedule has overdue.
- The `desk selftest` step fails, naming the processes whose CPU time grew most meanwhile, so
  `desk maintain` does not switch to such a build.
- The processes are read with `Get-Process`; one that ended meanwhile is missed, and when the
  guest cannot list them the step says so and fails all the same.

## The in-session agent

UI Automation and programs on the desktop, which SSH sessions cannot see, go through an agent in
the logged-in session (`images/distros/windows/agent/agent.ps1`, its port forwarded like SSH).

The agent removes `PSExecutionPolicyPreference` from its environment after loading its own
scripts. It runs with `-ExecutionPolicy Bypass`, which every program it starts would inherit, and
a product's own scripts must meet Windows' default policy (Restricted) as on a user's machine.

### One request at a time

The agent serves one request at a time, so nothing may hold it:

- A connection that sends nothing is dropped after 5 s.
- A tree walk ends after 20 s.
- A program that is waited for (`exec --gui --wait`) is waited for on a thread of its own.

A request whose caller gave up waiting (its connection closed) is left undone when the agent gets
to it: the caller was told it failed.

### Lost connections and action ids

A connection can be lost on the way: passt keeps the host's source port, Windows remembers a
connection the agent closed for 120 s, and a new one from a host port used a minute or two
earlier for the same run may go unanswered (reset after ~19 s, or late).

- desk therefore gives every action a random id.
- The agent remembers the last 200 ids it began, with their answers, and does not begin one
  again: it sends the answer again.
- While a program it waits for still runs, it says the action was begun instead; desk reports
  that program's result as lost, exit 2.
- The memory is the agent's own and ends with it: an action begun by an agent that ended may be
  done twice.

### Restarts and retries

- `agent-loop.ps1`, started at logon, starts the agent again when it ends and writes that to
  `C:\desk\agent.log`, which the report lists among the failed units.
- After a lost connection or no answer in time desk waits for the agent to answer a ping (a
  minute at most) and asks once more.
- A listing or a lookup is always asked again; an action under its id only when the ping says the
  agent knows ids (`ids`).
- An older agent (an older warm state or a derived image) is not asked an action again, which it
  may have done.

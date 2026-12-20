# desk: observing what a Windows program does

Part of the desk skill ([SKILL.md](SKILL.md)). `desk observe` records, inside a Windows guest and
with Windows' own or the user's tools, what a program does that the screen does not show: files,
registry and processes (Process Monitor), ETW events (WPR, logman), packets (pktmon, netsh trace),
USB traffic (USBPcap), named pipes and sockets with their processes, and it serves debugger servers
to the host. Every capture is a session of the run; `desk observe stop` copies its files to the
host, compares them with the guest's by SHA-256 and reads them as their format, and the report
lists them. desk never claims more than it checked: a session is "complete" only when every file
it needs was copied whole and read.

```bash
desk observe providers -v                  # what this run's guest can use, the options, what each misses
desk observe start procmon --process app.exe --duration 300
desk exec --gui -- C:/Users/tester/Downloads/app.exe
desk observe mark "clicked Save" --shot    # this moment, in the capture, the timeline and a screenshot
desk observe stop                          # stop, copy, check: prints each file and what was checked
desk down                                  # the report has an Observation section and observe.json
```

| Provider | What it records | Needs |
|---|---|---|
| `procmon` | file system, registry, processes and threads of the whole guest, as PML (`--set csv=true` also CSV) | the user's copy: `desk observe setup procmon ProcessMonitor.zip --accept-eula` (only when the user accepted the Sysinternals licence terms; ask) |
| `wpr` | ETW by WPR profile (`--set profile=GeneralProfile,CPU.Light`), one ETL | Windows |
| `etw` | ETW of the providers named (`--set providers=Microsoft-Windows-Kernel-Process:0x10:4`), one ETL, desk's marks as events | Windows |
| `pktmon` | packets through the network adapters, in segments net1.etl, net2.etl... each with its PCAPNG; 128 bytes of each packet unless `--set pkt_size=0`; `--max-mb` 64 or more, kept to within about two segments | Windows 10 1809+ |
| `netsh` | packets with netsh's capture filters (`--set filters=Protocol=UDP`), ETL only (no PCAPNG of it) | Windows |
| `ipc` | named pipes, TCP and UDP endpoints with their processes, listed at start, every mark and stop | Windows |
| `usbpcap` | USB packets of one root hub with the descriptors of the devices on it, pcap | USBPcap in the guest: its installer's `/S` leaves the driver out, so then `desk exec -- 'Start-Process rundll32.exe -ArgumentList "setupapi.dll,InstallHinfSection DefaultInstall.NTamd64 128 C:\Program Files\USBPcap\USBPcap.inf" -Wait'` and `desk reboot` |
| `dbgsrv`, `ida` | a debugger server in the guest, forwarded to 127.0.0.1 on the host; desk debugs nothing | Debugging Tools for Windows in the guest; IDA's server set up from the user's IDA (`desk observe setup ida IDA/dbgsrv`; IDA 7: `--set server=win64_remote64.exe`) |

- Start the program with `desk exec --gui` (or a `gui` step): one that `Start-Process` starts in
  `desk exec` ends with that command.
- Start before the program does what matters: a capture sees nothing from before its start.
  `--process app.exe` (or `--pid N`) follows that program and its children by PID and creation
  time; the report lists them, so traces can be filtered by the right PIDs. An image name follows
  every process of it: `--process powershell.exe` also follows desk's own PowerShell.
- Every capture stops itself (30 min, 4 GiB unless `--duration`/`--max-mb`), also when desk is
  gone; `desk down` stops and collects whatever is still open. One ProcMon, one packet capture
  and one WPR at a time per run. Sizes seen on a Windows 11 guest: ProcMon unfiltered 5-13
  MiB/s (4 GiB in 5-12 minutes), in 256 MiB steps, so `--max-mb` below 256 ends it at once;
  WPR GeneralProfile 150 MiB in 47 s; WPR FileIO next to ProcMon 1.6 GiB in 2 minutes, as each
  records the other's writes.
- desk stops only what it started. A ProcMon or packet capture already running in the guest
  makes `start` refuse (exit 2): close it, or report it; never stop it by hand unless you started it.
  `observe stop --force` ends only desk's identified ProcMon process by PID, even when no other
  ProcMon exists; use it after `/Terminate` refuses or hangs. The resulting PML may be incomplete:
  desk checks it and reports exit 2 rather than treating forced termination as a successful capture.
- With ProcMon running each `desk observe` command takes about 5 s (once 80 s), and a mark's
  IPC listing comes after the mark: the report says how long after, and keep what a mark must
  see open longer than that. `stop --all`, `observe_stop = true` and `desk down` stop every
  capture before copying any, so captures do not record desk's own copies.
- `desk observe status` while it runs (file size, lost events); `desk observe list` the sessions.
- A reboot or a snapshot restore ends or rewinds captures: the session says "interrupted" or
  that what was recorded after the snapshot's moment is gone; `stop` collects what is left.
  IPC sessions restored after collection have separate host folders and retain the listings made
  before the save; previously verified files are never overwritten by the new session.
  IDA/dbgsrv endpoints instead become interrupted: desk stops the restored owned server and
  removes its host forward/password. Start a new session explicitly; restored memory does not
  restore usable host credentials or forwarding.
  If cleanup fails, restore reports exit 2 and keeps the session interrupted with its error;
  retry `desk observe stop SESSION` to finish owned-server cleanup before starting another.
- Exit 2 from any `desk observe` command, or a scenario step that observes, is desk's failure:
  the tool was missing, refused, or its file is not whole. It is no finding about the product;
  say what failed and that the capture is missing.
  This includes automatic collection at scenario end: a missing, corrupt or uncollected capture
  cannot turn into `scenario passed`. Without `--keep`, desk still stops the VM but retains its
  run directory and disk when evidence collection fails, including a failed explicit stop.
  The error names that directory; [recover its files](#recovery) before removing it. `--keep` retains
  the manual workflow: open captures and the VM stay running until explicitly stopped.
  A refused start whose cleanup succeeded does not poison a later `desk down`; if start cleanup
  fails, its session stays interrupted and can be retried with `desk observe stop SESSION`.
- Network captures hold packet metadata and only the first bytes of payload; TLS stays
  encrypted, loopback traffic does not pass the adapter. IPC listings show endpoints, never the
  data sent through them; `desk observe pipe NAME --send TEXT --read 64` connects to one pipe as a
  client, which the server sees like any client: use it only on the product's own pipes.
- `ida` asks IDA for a password: desk makes one unless `--set password=` gives it (which then
  stands on the host's command line: leave it to desk), prints it at start and keeps it in a file only you can read (`desk observe status` names it) until the
  server stops. It reaches the server through its environment, never a command line, the
  session or the report; a ProcMon running when the server starts records that environment.
- Open the files with the user's tools (ProcMon for PML, WPA for ETL, Wireshark for PCAPNG and
  USBPcap's pcap). You cannot read them yourself beyond what the report says of them.

In a scenario:

```toml
[[observe]]
provider = "procmon"
label = "app"              # steps name it; default: the provider's name
process = "app.exe"
duration = 600             # seconds, as --duration (default 1800)
max_mb = 1024              # MiB its files may grow to, as --max-mb (default 4096)
options = {csv = true}     # the provider's options, as --set takes them
# start = "step"           # instead of before the first step: at an observe_start step
[[step]]
mark = "before saving"     # in every running session
[[step]]
observe_stop = "app"       # or true: every open session; the run's end stops the others
```

`observe_start = "LABEL"` starts a `start = "step"` session. `desk scenario check` checks the
providers and their options without a guest.

## Recovery

Ctrl-C during collection in `desk observe stop` or `desk down` stops the VM and keeps the
run (exit 130). A copy error at teardown also keeps the run (`desk down` exits 2).
Even for a complete session, use the original trace, not a short file in the report.
If `desk gc` or `desk ls` names a damaged session file and field, save the original
file with the trace before any repair. A repair does not clear a recovery marker.
For ProcMon, save the PML even if the session omits it or names a CSV instead.
If GC names a damaged `run.json`, save the whole directory and restore that file
from the same run before using `desk down`.
Look for `needs_recovery: true` in `desk ls --json`. Save `observe/` from
the listed directory, including `sessions/*.json` and partial files that may be missing
from the report. Compare SHA-256 with `guest_sha256`; matching files alone do not make a
session complete. Recover missing files from the stopped guest's `disk.qcow2` read-only
before releasing the run: the overlay needs its backing images. Once recovery is confirmed,
`desk down ID --recovered` deletes that run's directory and disk. Save the report separately
if needed: after release `desk gc` can remove reports older than 14 days.

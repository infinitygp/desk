# Observation

How `desk observe` records what a program does inside a Windows guest, and what it guarantees
about a capture: who owns it, when it stops, and when it counts as made. How an agent starts,
marks and collects captures is in [skill/observe.md](../skill/observe.md).

- [Tools and code](#tools-and-code)
- [Sessions](#sessions)
- [What runs in the guest](#what-runs-in-the-guest)
- [desk stops only what it started](#desk-stops-only-what-it-started)
- [Stopping and watchdogs](#stopping-and-watchdogs)
- [When a capture counts](#when-a-capture-counts)
- [Secrets](#secrets)
- [Clocks and marks](#clocks-and-marks)
- [Reboots and snapshots](#reboots-and-snapshots)
- [Checking the providers](#checking-the-providers)

## Tools and code

`desk observe` (`desk/observe/`) records inside a Windows guest with Windows' own tools and the
user's:

| Tool | Output |
|---|---|
| Process Monitor | PML |
| ETW through WPR or logman | ETL |
| pktmon | ETL, PCAPNG |
| netsh trace | ETL |
| USBPcap | pcap |
| listings of pipes and sockets | |
| debugger servers | forwarded to the host |

Providers build command lines and read answers; the orchestration
(`desk/observe/__init__.py`) keeps the session and its guarantees.

Providers (`base.Provider`) say what they need (`probe_request`, `assess`), start, stop and name
their files (`artifacts`, `convert`), and keep their guest state in `session.tool`; they never
touch the store, the report or the run.

## Sessions

- A session belongs to its run (`runs/<id>/observe/`).
- Its states are starting, running, ended, interrupted, stopping, stopped and failed.
- A lock per session keeps two commands from stopping one capture twice.
- Guest folders and trace names carry the run and session (`C:\desk\observe\<run>-<sN>`,
  `desk_<run>_<sN>`).

## What runs in the guest

What runs in the guest goes through one helper, `helper.ps1`:

- It is pushed when its SHA-256 differs and run as a script block (no execution policy applies),
  over the same SSH as `desk exec`, with the time limit kept in the guest.
- Captures and watchdogs are started through WMI (`Win32_Process.Create`), outside the SSH
  session. Windows' OpenSSH ends every process of a session when it closes, and one WMI creates
  holds none of its handles and keeps the elevated token.
- Nothing is started through the in-session agent, which serves one request at a time.
- Processes are told apart by PID and creation time, as Windows reuses PIDs.

## desk stops only what it started

| Tool | How desk tells its own |
|---|---|
| ProcMon, packet captures | one desk did not start makes `start` refuse |
| ProcMon | `procmon /Terminate`, which ends every instance, runs only while desk's is alone |
| WPR | records under an instance name of desk's own |
| logman | records under a session name of desk's own |
| packet captures | the capture is desk's when its trace session writes the session's folder (its LocalFilePath); netsh's session is named `NetTrace-<hex>` on Windows 11 |
| any | a tool that desk never recorded, because desk was killed while starting it, is found by the session's folder on its command line |

## Stopping and watchdogs

Every capture has a watchdog in the guest (`helper.ps1 -Watch`):

- It stops the capture at its duration (by a stopwatch, so `desk clock` does not move it) or its
  files' size, also when desk is gone, and writes why.
- `desk down`, gc and the end of a scenario stop and collect what is open.

Stopping several sessions (`stop --all`, `observe_stop = true`, `desk down`) goes in two passes:

1. Every capture is stopped.
2. Each is converted and copied, so no capture records desk taking the others' files.

A capture that does not stop keeps its state and gets a watchdog for the time it has left, to be
stopped again; the others are collected.

## When a capture counts

A capture counts as made only by its file:

- The file is copied, compared by SHA-256 with the guest's, and read as its format
  (`formats.py`): PML header and tables, pcap and pcapng record by record, ETL only as there and
  not empty.
- A file that is not whole stays on the host marked so, and one that could not be copied stays in
  the guest. The session is then not complete: exit 2, desk's failure.

pktmon writes segments (`--log-mode multi-file`, net1.etl, net2.etl...):

- Its default circular file overwrote what did not fit, and one that went round kept no packet
  while pktmon said none were lost.
- Every segment is copied and turned into PCAPNG; one missing from the row makes the capture
  incomplete.

Lost events are what the trace session counted before it stopped (ControlTrace's query:
EventsLost, LogBuffersLost, RealTimeBuffersLost; the session's CIM class holds only its
settings). Where Windows does not answer, the report says they were not measured.

## Secrets

Secrets (IDA's password) are options marked `secret`:

- They are never kept with the session, its report or the timeline (`--set password=` shows as
  hidden).
- They are sent to the guest on SSH's standard input, as the helper's request is the guest
  command line every process listing shows, and handed to the tool in its environment.
- Without one desk makes one, kept in a 0600 file next to the session until the server stops.

## Clocks and marks

The guest's time is sampled through qemu-guest-agent at start, every mark and stop, so guest
times are moved onto the host's, which the timeline, screenshots and video use. When the agent
does not answer, the helper's own clock is used, with its larger uncertainty said.

A mark writes two things:

- a file the guest's file system sees (ProcMon, file I/O traces);
- an event of the EventSource `Desk-Observe-Marker`, whose provider GUID follows from its name
  and which desk's logman sessions enable.

How long things took is kept with them:

- Every helper answer says when its work began and how long it took in the guest.
- An IPC listing keeps when it was made and how long after its mark.
- A mark that desk took long over says so: one desk call took 4-5 s under ProcMon (SSH and
  PowerShell's start 3-4 s of it) and up to 80 s once.

## Reboots and snapshots

- Reboots end captures: Windows' boot counter, BootId, differs, and the capture is interrupted.
  The boot time is not used, as it would move with the clock desk sets after a warm restore.
- Snapshots carry the sessions, so a restore says which captures went back to the snapshot's
  moment and which were never there.
- A restore brings a capture that was collected since back as a session of its own.

## Checking the providers

To check the providers in a Windows 11 guest:

- The workload in `tests/fixtures/observe/` (`workload.ps1`) does a fixed set of things and
  writes a manifest of them.
- Its scenarios capture it with each provider
  (`bin/desk scenario run tests/fixtures/observe/scenarios/... --keep`).
- `expect.py` looks for the manifest's events in the captures.

The guest side without a VM runs on GitHub's Windows runner
(`.github/workflows/observe-windows.yml`, started by hand).

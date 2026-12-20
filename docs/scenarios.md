# Scenarios and evidence

How scenario steps behave and why, and what a run leaves behind as evidence: its report, the
clean-up of idle runs and screen recordings. The scenario format, its steps and the options of
`desk scenario run` are in the skill ([skill/SKILL.md](../skill/SKILL.md), "Scenarios:
repeatable tests" and "Evidence report"); this file holds the reasons and the mechanisms.

- [Scenarios](#scenarios)
- [When desk could not check](#when-desk-could-not-check)
- [Host steps](#host-steps)
- [Browser machine](#browser-machine)
- [Offline](#offline)
- [Mouse steps and builds](#mouse-steps-and-builds)
- [Several images](#several-images)
- [Repeating](#repeating)
- [Evidence](#evidence)
- [Run summary (JSON)](#run-summary-json)

## Scenarios

`desk scenario run FILE` runs a repeatable end-to-end test described in TOML: build on the host,
copy the artifacts in, start a run, steps with the same real input as the CLI (`desk/steps.py`),
report with the steps in its timeline. Projects keep theirs in `test/desk/`.

The runner records `outcome` in each `log.jsonl` step event when it knows the result:

| `outcome` | Meaning |
|---|---|
| `passed` | The step succeeded (`ok: true`). |
| `failed` | An expectation was not met (`ok: false`, exit 1), including a guest command returning 2 when 0 was expected. |
| `not_checked` | Desk could not make the check (`ok: false`, exit 2). It stops even at a soft step. |
| `skipped` | `only` left the step out (`skipped` says why, no `ok`). |
| `interrupted` | Ctrl-C during a step: its elapsed time, no `ok` or retained result. |

`detail` gives the reason. An older `ok: false` without a category stays unclassified:
the report never guesses from the message. An interrupted attempt has missing step numbers,
not a failed step for the interruption (Ctrl-C exits 130). A completed run with no failures
exits 0. If a soft failure precedes a technical stop, the report shows both and the run is
`NOT CHECKED`, as in the summaries of `--all` and `--repeat`.

The `typing` field records evidence separately from `outcome`. A passing `type` logs
`readback` (the focused field contained the literal text) or `unconfirmed` with a
`typing_reason`. A readable field missing that text logs `mismatch` and fails the step.
An error reaching the guest is still `not_checked`. The label omits the argument even
before the run, when desk cannot know whether the target is a password field.

The log is append-only. The first passing `expect` explicitly linked to an unconfirmed
input in that attempt records `typing: indirect` and `confirms_type` (the earlier step
number); its own `step` identifies the check. The author chooses a result specific to
that input. The original event still describes what was known when the keys were sent.
The report counts each passing `type` once, resolving links only in the retained results.
An older entry without `typing` is not evidence of a readback.

`--from N` runs steps N.. in a run left by `--keep`, to try a fixed step again without the ones
before it. The timeline keeps every attempt. The summary starts over at each attempt, carrying
forward only results before N from the preceding summary for the same resolved file.

Each start logs an attempt ID (also on its step results) and a SHA-256 digest of the parsed
scenario with the build selected for this image. Desk hashes the setup first, then each full
step in order, sorting table keys and saving the digest after each step. The final digest is
the version. A match through step i covers its options and everything that led up to it, even
when later steps changed. This identifies the scenario, not the contents of external artifacts.
Older logs without these digests count only results since the last start. A retry discards
previous results from N onwards even if it stops early. Missing steps are listed separately
from failures and skips; without a failure they make the result `INCOMPLETE`.

## When desk could not check

A step's failure reads as a finding about the product, so whatever desk could not do or confirm
ends a scenario with exit 2 instead (`config.NotDone`, from which these derive):

- lost SSH;
- an in-session agent that does not answer;
- an accessibility tree that could not be read for as long as a step waited;
- a point off the screen;
- a Windows setting that does not take.

A step that loses the guest (exit 2) says whether its VM still runs and what the host had then
(`runs.host_state`: free disk where the run and libvirt's logs are, memory, swap, other runs),
since a full disk that ends QEMU shows in the step only as "Connection refused".

How a lost connection is told from a command's own exit code 255, and what is sent again:

- For `exec`, `root`, waited GUI commands over SSH and the reboot command, the
  login shell writes a short prefix before running the command and a suffix
  for a program that exits 255. Desk removes both from stdout. A nested ssh
  can print exactly the same errors as desk's own ssh; after the prefix,
  these errors cannot trigger a transport retry.
- Desk reads ssh's last diagnostic at `LogLevel=ERROR`. For a disconnect after too
  many authentication failures the reason precedes `Disconnected from` for the same peer.
- For commands without these markers, when ssh prints nothing (a closed
  connection is logged at INFO), it is told by `exit 0` failing too.
- Desk retries a handshake reset. A peerless `kex_exchange_identification` after
  other stderr output is not enough to retry: a guest command may already have run.
- A lone banner exchange timeout counts as a failed handshake, but names no peer.
  Desk does not resend the command on that evidence: it could have run ssh itself.
- `rc = 255` accepts a guest exit of 255 or a disconnect during a command such
  as a reboot. Failures before the command starts, including a bad control
  socket path, a refused session or a rejected exec request, are `NOT CHECKED`.
  A `reboot` step also requires a different boot ID and a ready guest. SSH may
  go away while waiting for them; if it is still gone at the deadline the step
  is `NOT CHECKED`, as it is when SSH refuses the initial boot ID or reboot.

## Host steps

A `host` step runs a program on the host between guest steps (a device emulator, a power switch,
a test server):

- It runs as desk's user, from a list with no shell in between, from where `[build]` runs.
- It is checked like an `exec` step (`timeout`, `rc`, `output`, `until`).
- It has `DESK_RUN`, `DESK_RUN_DIR` and `DESK_SSH_PORT` in its environment, so it can aim at the
  run.
- Its line in the report and the timeline is the command, its exit code and its time.

`save = "NAME"` keeps its stdout, and `{NAME}` in any later step becomes that value (an address
to `usb_add`, a value an `exec` checks):

- Loading refuses a `{NAME}` that no step before it saves.
- A step run with `--from` past the one that saves it fails as desk's.
- `type` and `expect` still require non-empty text after substitution. Otherwise no keys
  would be sent, or any result could match (exit 2).
- Only `{` and a name in capitals count, so `{guest:80}` and code in braces stay as they are.

## Browser machine

A guest without a desktop gets a browser machine (`browser = IMAGE`): a second run, of a Linux
desktop image, whose Firefox opens the guest's pages. So a11y, console errors, screenshots and
the report work there as they do on any desktop, with no browser to install on the host and no
second way of finding elements.

- `{guest:PORT}` in an address becomes a `desk forward` tunnel of the guest under test, which
  the browser machine reaches at its default gateway, the address passt maps to the host.
- Commands go to the guest under test, the rest to the browser machine, whose events and
  screenshots are logged into the scenario's run (`scenario._Browser`).
- Each attempt records the browser run's ID, creation time and image under its own attempt
  ID. `--from` checks the latest attempt for the same resolved file, the requested image
  and the live run before starting a new attempt. A reused name, even on the same image,
  is a different machine. If the pairing is missing or ambiguous (including older logs
  with no attempt ID on the browser start), start the whole scenario again.
- A matching prefix also requires the same browser start on both attempts, or no browser
  machine on either. An unknown pairing cannot carry results forward.

## Offline

`desk offline` and the offline step cut a guest off with its own firewall. The ways from outside
the guest do not work:

- passt, which connects the guest, cannot filter what goes out: `--no-tcp` would take SSH along,
  and the `--outbound` address that would keep only the host is not something libvirt passes on.
- Unplugging the NIC (`domif-setlink`) drops SSH and the Windows agent too.

So each kind of guest gets rules of its own:

| Guest | Rules |
|---|---|
| Linux | an nft table of desk's (`/etc/desk-offline.nft`), loaded again at boot by `desk-offline.service` |
| OpenWrt | a chain in fw4's table (`/etc/nftables.d/99-desk-offline.nft`); fw4 keeps an unknown chain, emptied, when it reloads, so `off` deletes it |
| Windows | a rule group in Windows Firewall whose block rules win over any allow rule |

Each refuses what goes out but DNS, the answers of connections into the guest (desk's SSH and
agent) and loopback, and is read back after the change.

## Mouse steps and builds

Mouse steps send the machine's input like `desk click` does:

- A `press` keeps the button down for the steps after it, and a `move` with it held glides as
  `drag` does, since toolkits start a drag-and-drop only after motion with the button down.
- A button still held when the steps end or one fails is let go, as every later move would
  otherwise be a drag.

Builds:

- `[build.image.NAME]` gives another image its own build over `[build]`, and a file that has
  such tables refuses an image it has none for rather than copy another's packages.
- `--no-build` takes the newest artifacts as they are and the report names them.

## Several images

`images` lists the others a file is for and `--all` runs them one after the other
(`scenario.run_all`), not side by side, since `desk up` waits for room on the host anyway and the
output of several would interleave. The default stays one image, so the whole set is run when
asked for.

- A step's `only` names blocks or images, matched by the image's name and the blocks it is made
  of, a distro with versions by its block's name too. `scenario.image_blocks` reads them from the
  names, so an image this host has not defined matches as on one that has.
- A skipped step is logged with `skipped`, not `ok`, so the report counts it apart and never as
  passed.
- A name in `only` that none of the images has, or an image that every step skips, is refused
  when the file loads, as either would pass having checked nothing.
- `--all` exits 1 when any image failed a step, as that is a finding about the product whatever
  the others did, else 2 when desk could not check one.

## Repeating

`--repeat N` runs the scenario N times, each in a new run, to find the steps that pass in one
run and fail in another (`scenario.run_repeat`); a state one run left behind cannot decide the
next.

- `[build]` runs in the first only, so every run tests the same artifacts.
- A failed build stops the series. After the build, a failed overlay leaves the run without
  a VM, a failed `disks` entry stops setup at `disk`, and a refused `disk_add` stops at that
  step. All three are `NOT CHECKED`. The counts come from memory, so a failed log write
  cannot hide the disk error or prevent the next run.
- A run desk could not finish counts for nothing, neither as passed nor as failed steps, and the
  exit code follows `--all`'s rule (1, then 2, then 0).
- The summary names the steps that both passed and failed with each failure's first line.
- The scenario header in a run's `log.jsonl` records whether the run started `warm` or `cold`,
  and each step event its `kind` (the action) next to the label.

## Evidence

### Reports

`desk down` writes `reports/<run>/report.md`. What it holds:

- how the run started: restored from the warm state or booted cold, which leaves the guest in
  another state;
- failed units, and unit failures from the journal since the start across reboots;
- SELinux denials, coredumps and journal warnings;
- package changes (dnf's UTC times made local);
- the timeline with screenshots;
- with `--diff`, the files the run changed, from `virt-diff` against the image the run started
  from.

What the guest could not be asked about says "NOT CHECKED" instead of counting nothing.
These automatic checks are independent of the scenario result. So is missing evidence:
the timeline names a missing output or screenshot instead of linking a file the report
does not have. `output_error` records a failed write; `shot_step` and `attempt` tie a
scenario screenshot or its `shot_error` to the step. Copy errors are kept in
`copy-errors.txt` and the run's files are retained. A recording that ended without a video
is noted only when recording was attempted.

A run with the usbvfiod controller says in "Found automatically" whether its server runs or has
ended (and that the VM may have gone with it), how many warnings and errors its log has, and the
controller's tree at the end. `usbvfiod.log` and the pcap of the guest's USB traffic (up to
32 MiB) go into the report's directory.

One command at a time takes a run down; a second `desk down` of it is refused.

### Run summary (JSON)

`summary.json` next to `report.md` is a cumulative snapshot, not an increment. Read
`schema` first (currently `1`); ignore unknown fields. Older reports have no such file.
Use **`(run.id, run.created)`** as the start key, preserving the fractional seconds.
The same name tomorrow is another VM. A non-null `browser` describes another start in
the same format. `browser` describes the latest attempt; `attempts[].browser` records
each verified pairing. Count each distinct start key once across attempts and reports,
even if the browser did not get a separate report.
`owner_sha256` is the lowercase SHA-256 of the UTF-8 session identifier (`AGENT_SESSION`
at startup), or null. No command, label, file name, field value or error message is needed.

To count costs across reports:

1. Count each start key once. `source` is `manual` (`desk up`), `scenario`, `browser`
   or `selftest`. The `startup` log entry records the choice at the time: `warm` with
   reason `available`, or `cold` with `requested` (`--cold`), `missing`, `stale`, `busy`
   (another run holds the warm state), `size` (RAM or CPU), `display`, `shared_memory`,
   `usbvfiod`, `derived` or `macos`. Old runs may lack these fields (null).
2. Within each start, take each `attempts[].id` once. `--from` has `resume: true`
   and a new ID, even from step 1. `version` is the scenario digest. Only compare
   legacy attempts without IDs within one snapshot. For overlapping snapshots use
   the one with the longest log for that attempt. Sum `steps_seconds` across those
   attempts, **including** results later replaced. Count each report's own
   `evidence.seconds` separately.
3. For the verdict use the latest scenario start and only steps with `retained: true`.
   Their enclosing attempt identifies the source of each result, including a reused
   prefix. Top-level `result`, `missing_steps` and `typing` describe this selection;
   they are null and `attempts` is empty without a scenario. The attempt's own
   `result` and `typing` cover its requested range `first` through `total` only.

All durations are **seconds on the host's monotonic clock**. `null` means no measurement;
`0` is measured, possibly rounded. `created` (run allocation), `started` (attempt header
`t`) and `reported` (summary publication) are host Unix timestamps in seconds.

| Field | Interval or source |
|---|---|
| `run.wait_seconds` | Admission to the host: idle cleanup, state lock and memory checks including retries, until the start is admitted. |
| `run.prepare_seconds` | From admission through image selection, domain creation or restore, guest readiness and startup checks. Includes work before `created`. |
| `attempts[].build_seconds` | Host build command before starting the VM. Null without that command, including `build_skipped: true` (`--no-build` or a repeat using existing artifacts). |
| `attempts[].setup_seconds` | From the attempt header until setup ends, including copies, devices and observations. Includes the browser VM's wait and preparation if started here; do not add them twice. |
| `attempts[].steps[].seconds` | `log.jsonl` step duration including transport, waits and retries, rounded to 0.1 s. Null for a skip. `steps_seconds` sums those readings, including a partial step interrupted by Ctrl-C; null if none. |
| `guest_steps_seconds` | Null: the guest does not supply an independent duration. Neither host round trips nor adjustable guest wall clocks are guest execution times. |
| `evidence.seconds` | This collection through Markdown and file copies, including any observation shutdown and video encoding/copy at teardown, excluding VM destruction. |

`result` is `passed`, `failed` (expectation), `not_checked` (technical stop),
`interrupted` (Ctrl-C), `incomplete` (missing steps or a missing setup result) or
`unclassified` (legacy failure). `stop` identifies a setup failure or interruption,
or is `incomplete` if the header has `setup_expected: true` but no setup event followed.
This matters even with zero steps. Otherwise `stop` is null.
`setup_stage` names the operation that failed (for example
`artifact_copy`), even for a scenario with no steps. Each step has its number,
`kind`, `outcome` (including `skipped`) and `guest_unavailable` (lost SSH or
unavailable session agent). When known, `reason` distinguishes
`ssh_control_path`, `ssh_connection_refused`, `ssh_handshake`, `ssh_negotiation`,
`ssh_authentication`, `ssh_session` (opening the session or starting the command), `ssh_disconnect`,
`ssh_unavailable`, `agent_busy` and `agent_gone`. The full diagnostic stays in
`log.jsonl` and `report.md`. An interrupted step supplies time,
not a retained result. `typing` counts passing inputs by `readback`, `indirect`,
`unconfirmed` and `unknown` (no verification data).

`evidence.complete` requires empty `missing` and `pending` maps. These count issues
for the **whole report**, independently of the verdict. Missing categories are
`guest_logs`, `diff` when requested, `screenshot`, `output`, `video`, `copy`,
`video_copy`, `observation`, `observation_metadata`, `observation_collection` and
`artifact` (required observation files absent or unverified). One copy failure can
also leave a required file missing; do not add these counts as unique files. Open
observations and recordings are pending. A live `desk report` does not copy videos;
the final report checks them after the copy.

Examples (selected fields; IDs abbreviated):

```json
{"schema":1,"run":{"id":"a","created":100.2,"image":"arch-gnome","source":"scenario","kind":"warm","reason":"available","wait_seconds":0.006,"prepare_seconds":2.5},
 "attempts":[{"id":"p","started":102.7,"build_seconds":null,"setup_seconds":0,"steps_seconds":0.3,"steps":[{"step":1,"kind":"exec","seconds":0.3,"outcome":"passed","retained":true}]}],
 "guest_steps_seconds":null,"result":"passed","evidence":{"reported":103.2,"seconds":0.2,"complete":true,"missing":{},"pending":{}}}
```

```json
{"schema":1,"run":{"id":"b","created":102.8,"image":"arch-gnome","source":"scenario","kind":"cold","reason":"busy","wait_seconds":0.01,"prepare_seconds":18.4},
 "attempts":[{"id":"q","started":121.2,"build_seconds":0.8,"setup_seconds":0.1,"steps_seconds":0.5,"result":"failed"},
             {"id":"r","started":137.1,"resume":true,"first":2,"build_seconds":null,"setup_seconds":0,"steps_seconds":0.2,"result":"passed"}],
 "guest_steps_seconds":null,"result":"passed","evidence":{"reported":138,"seconds":0.4,"complete":false,"missing":{"screenshot":1},"pending":{}}}
```

```json
{"schema":1,"run":{"id":"a","created":180.5,"image":"arch-gnome","source":"manual","kind":"cold","reason":"requested","wait_seconds":0.005,"prepare_seconds":17.4},
 "attempts":[],"guest_steps_seconds":null,"result":null,"evidence":{"reported":212,"seconds":0.3,"complete":true,"missing":{},"pending":{}}}
```

### Cleaning up

`desk gc` removes reports older than 14 days and takes down runs idle for `DESK_TTL` seconds
(2 hours), writing their report first unless the owner comes back meanwhile.
It keeps stopped runs with [incomplete observations](observation.md#recovering-an-incomplete-observation)
and their reports until recovery is acknowledged.

Every `desk up` starts the same in the background (`logs/gc-idle.log`). It does it itself only
while it waits for memory, or when an idle run of its image may hold the warm state it restores:
another run's report and video can take minutes.

### Recording

`desk record start|stop` (or `desk up --record`) takes screenshots at a steady rate in a
background process and encodes them when it stops.

| | |
|---|---|
| Rate | 4 fps; `--fps` 1-10 |
| Unchanged frames | hard links, so a still screen costs nothing |
| Encoding | GStreamer, to WebM (VP9), with the wall-clock time in a bar below the picture |
| Ends by itself | after 30 minutes (`--limit`) or 4 GiB |

`desk down` copies the videos next to the report.

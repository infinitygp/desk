# Exit codes, locks and limits

What the exit code of a desk command means, how long a command waits for a lock before it gives
up, and where the time limit of a guest command is enforced.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | done |
| 1 | the check a command stands for failed: a scenario step, `selftest`, `find`, `wait`, `browser open`, `doctor` |
| 2 | desk could not do what was asked; one line says why, also when a host tool, libvirt or the disk failed (`DESK_DEBUG=1` adds the traceback) |
| 124 | a guest command ran out of time: `desk exec`, and `push`/`pull` too |
| 130 | interrupted |

`desk exec` passes on the guest command's code, with two exceptions:

- 124 when the command ran out of time.
- 1 for a code an exit status cannot hold (Windows' -196608 or 0xC0000135), which it prints in
  full: as its last byte -196608 would read as success.

A scenario ends with 2 rather than 1 for whatever desk could not do or confirm; the cases are in
[scenarios.md](scenarios.md#when-desk-could-not-check).

## Locks

The state lock (`<home>/.lock`) is held while a domain is started or destroyed, not while a guest
boots or a report is written, so a cold boot does not hold up other runs.

A command that waits for a lock says who holds it and gives up after a time:

| Lock | Gives up after |
|---|---|
| the state lock | 15 minutes |
| an image's lock | 6 hours |
| the lock around a change of a run's `run.json` | a minute |

## Limits in the guest

What a command in the guest may take is enforced in the guest (`timeout`, a watchdog on BusyBox,
macOS and Windows), for `desk exec`, `desk wait --until-exec` and scenario steps alike.

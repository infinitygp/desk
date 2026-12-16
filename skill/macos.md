# desk: macOS guests

Part of the desk skill ([SKILL.md](SKILL.md)); the commands and pitfalls there apply.

## macOS 26

`macos-26` is macOS 26 for Intel Macs (x86-64) on the QEMU of reims-vgpu, logged in as `desk`
(password `desk`, `sudo` without one), with the Xcode Command Line Tools (`clang`, `swift`,
`lipo`): it builds universal binaries and runs their x86_64 part, not their arm64 one. desk installs
it on a host that has reims-vgpu's QEMU and reims-ctl (`desk doctor`, its macOS line): `desk maintain
--only macos-26` builds and selftests it in about an hour. Where `desk image list` does not show it
and the host has no reims-ctl, tell the user.

After the first build, `desk maintain` selftests macOS on each run (weekly with the optional
timer). It reinstalls when the install definition changes, not because of the build's age.
If `desk image list` says `last selftest was of another build`, check the current base with
`desk selftest macos-26`, or build it first if the state is `-`.

```bash
desk up macos-26                              # boots cold every time: ~1 min to the desktop, then until calm
desk push build/Foo.pkg /tmp/
desk exec --root -- installer -pkg /tmp/Foo.pkg -target /
desk exec -- open -a Foo                      # opens in the logged-in session
desk wait --change && desk a11y               # its window and the menu bar, through AX
desk click --name "File" --role menu && desk click --name "New Window"
desk set-text @e7 'some text' && desk key cmd+s
desk down
```

- Works as on other guests: `desk shot`, `click X Y`, `move`, `drag`, `scroll`, `type`, `key`
  (`cmd` is Command, `alt` Option), `exec` (bash 3.2; `--root` as root; the time limit ends what
  the command started too), `push`, `pull`, `ssh`, `view`, `wait`, `forward`, `reboot`, `record`,
  `down`, and the accessibility tree (AX): `desk a11y`, `find`, clicks by name or `@ref`, `focus`,
  `action`, `set-text`.
- `desk a11y` lists the focused window of the frontmost app with that app's menu bar (`menu
  "File"`; an open menu's `menu item`s) and what else it shows (a sheet as `dialog`); `--all` adds
  every other window and the Dock (`button "Safari"`). Roles are those of other guests (`button`,
  `check box`, `entry`, `text`, `label`, `table cell`, `menu item`); a title bar's buttons are
  `close`, `minimize`, `zoom`, `full screen`; `desk action` takes AX's names (`AXPress`,
  `AXShowMenu`). Finder's sidebar is `table cell "Documents"`. Not read: the web content of
  Chromium and Electron apps, the status items right of the menu bar: use screenshots there.
- `desk set-text` clicks into the field, selects its text through AX and types it (the Save panel's
  `entry "Save As:"` too); text the keyboard cannot type it pastes, or sets through AX and says so.
- Without the image's accessibility consent (`tccutil reset Accessibility` takes it away) the tree
  commands exit 2 and say how to give it again; they never answer with an empty tree.
- Scenario files work: start programs with `exec = "open -a Foo"` (`gui` is refused), then `click`,
  `expect`, `set_text`, `focus` by name as on other guests.
- Every run boots cold; there are no snapshots and no warm state. To start from a state with
  software installed, prepare a run and keep its disk: `desk image save NAME RUN` (SKILL.md,
  "Derived images").
- Refused, with exit 2: `desk exec --gui` and a scenario's `gui` (`desk exec -- open -a APP`
  instead); `desk clock` and `exec --agent` (no guest agent: a test that needs another time sets
  it with `desk exec --root -- date`); `desk snapshot`; `--displays`, `--resolution` and `--scale`,
  also of `desk display`; `desk usb`, `--usb` and `--usbvfiod`; `desk disk add`; `desk offline`;
  `desk browser`.
- The screen: on a host without a GPU desk can use it is VMware's SVGA at 1280x800, without
  Metal, so apps that need Metal fail there; on a host with one, Metal on the host's GPU at
  1920x1080. `desk up` prints which, and why.
- `desk type` types US key codes (the guest's ABC layout) and refuses characters that layout has
  no key for.
- Do not send `osascript` to apps (System Events, Finder): macOS asks on the screen whether
  `sshd-keygen-wrapper` may control them, and the command hangs.
- Remote Login has Full Disk Access. `exec`, `push` and `pull` can read and write `Documents`,
  `Desktop` and `Downloads`. Quote `~` so the host leaves it for the guest:
  `desk exec -- 'ls ~/Documents'`, `desk pull '~/Documents/Note.rtf' .`,
  `desk push sample.txt '~/Desktop/'`. With `--root`, use `/Users/desk/Documents` for the
  desktop user's documents.
- `desk report` and `desk down` list process crashes (time, name and exception, `.ips` files
  beside the report), unified log errors and faults (`journal.txt`) and package installs with
  receipts since `desk up` returned. No launchd failure count. Even a clean guest logs errors:
  check the process and PID. Desk skips noisy system services (radios, iCloud) and recurring
  system messages. For the unfiltered log of one app, `desk exec -- /usr/bin/log show --last 10m
  --predicate 'process == "Foo"'`. Crash reports can arrive late: if one is missing, check both
  `~/Library/Logs/DiagnosticReports` and `/Library/Logs/DiagnosticReports` before `desk down`.

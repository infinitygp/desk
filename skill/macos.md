# desk: macOS guests

Part of the desk skill ([SKILL.md](SKILL.md)); the commands and pitfalls there apply.

## macOS 26

`macos-26` is macOS 26 for Intel Macs (x86-64) on the QEMU of reims-vgpu, logged in as `desk`
(password `desk`, `sudo` without one), with the Xcode Command Line Tools (`clang`, `swift`,
`lipo`): it builds universal binaries and runs their x86_64 part, not their arm64 one. desk installs
it on a host that has reims-vgpu's QEMU and reims-ctl (`desk doctor`, its macOS line): `desk maintain
--only macos-26` builds and selftests it in about an hour. Where `desk image list` does not show it
and the host has no reims-ctl, tell the user.

```bash
desk up macos-26                              # boots cold every time: ~1 min to the desktop, then until calm
desk push build/Foo.pkg /tmp/
desk exec --root -- installer -pkg /tmp/Foo.pkg -target /
desk exec -- open -a Foo                      # opens in the logged-in session
desk wait --change && desk shot
desk click 640 400 && desk type 'some text' && desk key cmd+s
desk down
```

- Works as on other guests: `desk shot`, `click X Y`, `move`, `drag`, `scroll`, `type`, `key`
  (`cmd` is Command, `alt` Option), `exec` (bash 3.2; `--root` as root; the time limit ends what
  the command started too), `push`, `pull`, `ssh`, `view`, `wait`, `forward`, `reboot`, `record`,
  `down`.
- Scenario files have not been tried on macOS yet: their steps use the commands above.
- Every run boots cold; there are no snapshots and no warm state. To start from a state with
  software installed, prepare a run and keep its disk: `desk image save NAME RUN` (SKILL.md,
  "Derived images").
- Refused, with exit 2: the accessibility tree (`desk a11y`, `find`, clicks by name or `@ref`,
  `focus`, `action`, `set-text`): judge from screenshots and click by coordinates; `desk exec
  --gui` (`desk exec -- open -a APP` instead); `desk clock` and `exec --agent` (no guest agent: a
  test that needs another time sets it with `desk exec --root -- date`); `desk snapshot`;
  `--displays`, `--resolution` and `--scale`, also of `desk display`; `desk usb`, `--usb` and
  `--usbvfiod`; `desk disk add`; `desk offline`; `desk browser`.
- The screen: on a host without a GPU desk can use it is VMware's SVGA at 1280x800, without
  Metal, so apps that need Metal fail there; on a host with one, Metal. `desk up` prints which,
  and why.
- `desk type` types US key codes (the guest's ABC layout) and refuses characters that layout has
  no key for.
- Do not send `osascript` to apps (System Events, Finder): macOS asks on the screen whether
  `sshd-keygen-wrapper` may control them, and the command hangs.
- The report has no guest logs (NOT CHECKED): read what the product logs yourself, `desk exec --
  log show --last 10m --predicate 'process == "Foo"'`, and its crash reports in
  `~/Library/Logs/DiagnosticReports`.

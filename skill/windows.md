# desk: Windows guests

Part of the desk skill ([SKILL.md](SKILL.md)); the commands and pitfalls there apply.

## Windows guests

Use `desk up windows-11` for 26H2 (build 26300) or `desk up windows-11.25h2` for
25H2 (build 26200). In scenarios `only = ["windows"]` matches both, `only = ["windows-11"]`
only 26H2 and its variants. Quote the dotted name in a build table: `[build.image."windows-11.25h2"]`.
A saved copy matches the release of its source, even if its own name starts with `windows-11-`.

- `desk exec -- CMD` runs PowerShell as `tester`, who is an administrator with a full token, so
  `--root` changes nothing; `desk exec --agent -- CMD` runs as SYSTEM (session 0, no desktop).
  Quoting is safe: commands reach PowerShell encoded.
- In `desk exec` and scenario `exec` and `root` steps, a program's stderr goes to stderr without
  changing its exit code. A PowerShell error (a failed cmdlet, for example) gives exit 1 unless
  the program already returned a nonzero code. An exit code outside 0-255 (-196608 from
  `powershell -File` with a missing script, 0xC0000135) is printed in full and desk exits 1.
- Script files run under Windows' default execution policy, Restricted, in `desk exec` and in the
  programs `exec --gui` and `gui` steps start, so a product's own `.ps1` meets the refusal its users
  would. Run a helper script with `powershell.exe -NoProfile -ExecutionPolicy Bypass -File X.ps1`,
  or `Set-ExecutionPolicy -Scope Process Bypass -Force; & X.ps1` in one `exec`; a command typed
  into `desk exec` itself is no script file and needs neither.
- Several words after `desk exec --` are a program and its arguments: desk quotes each for
  PowerShell and escapes the double quotes and backslashes that PowerShell 5.1 would drop, so
  `desk exec -- powershell -NoProfile -Command "Write-Output 'a b'"` prints `a b` and
  `desk exec -- curl.exe -d '{"a":1}'` sends `{"a":1}`. One word is PowerShell code as typed, and
  the next point applies to the programs it calls.
- Windows PowerShell 5.1 then passes arguments to programs its own way: it splits an unquoted
  `-name.x=1` at the dot (`./pkg.test.exe -test.count=1` gets `-test .count=1`; write
  `'-test.count=1'`), and drops the double quotes inside one (`curl.exe -d '{"a":1}'` sends
  `{a:1}`; write `'{\"a\":1}'` or pass a file, `-d '@C:/x.json'`).
- Open Win32 menus (context menus, a window's system menu) show up as a focused window "menu"
  whose `menu item`s, disabled ones marked, `desk click --name ... --role "menu item"` clicks;
  they come from MSAA, as UI Automation does not see them.
- The desktop is a window too: `desk a11y --all` lists its icons as `list item`s under
  "Program Manager" with their positions (read through MSAA, since UI Automation shows the icon
  view empty), so `desk click --name "Recycle Bin" --role "list item"`, `desk drag` an icon and
  `desk find NAME --all --role "list item"` to read where it ended up all work. The wallpaper is
  the fixed Windows 11 default (no Spotlight), so screenshots of the desktop are comparable.
- `desk exec --gui -- app.exe ARGS` starts the program on the desktop (through an agent in the
  user's session) and brings its window to the front, as starting it from the Start menu would.
- `desk a11y` / `find` / `click --name` use UI Automation; names are the ones Narrator would read
  (Calculator: "Seven", "Multiply by", "Equals"; result "Display is 42").
- If that agent ends, it is started again within a minute. When a request to it gets no answer
  (it ended, or the connection was lost on the way), desk waits for it and asks once more: a
  listing or lookup as it is, anything else under the same request id, so an agent that had begun
  it does not do it again (it sends its answer again; a program waited for that is still running
  fails the step with "its result went with that connection"). An agent that ended forgets those
  ids, so an action it had begun may happen twice; an older agent that knows none (an older warm
  state) is not asked an action again: that fails with "in-session agent not reachable". The
  report lists each end among the failed units, with the error that ended it when there was one.
- After a reset, if SSH or the desktop agent does not come back, check `desk ls --json
  --no-screens`. For your running VM, open the PNG from `desk -r ID shot` before another
  reset: it needs neither service. "Preparing Automatic Repair" or a blue "Automatic Repair"
  screen with "Advanced options" means Windows is in recovery, not at the desktop. Keep the
  shot and report the guest's boot problem separately. A scenario exit 2 means desk could
  not check the step. An unreachable agent or a failed screenshot alone proves neither a
  boot failure nor a product defect.
- Installers: `desk push setup.msi C:/Users/tester/Downloads/` then
  `desk exec -- 'Start-Process msiexec -ArgumentList "/i C:\Users\tester\Downloads\setup.msi /qn" -Wait'`,
  or run the installer UI with `exec --gui` and click through it. UAC prompts do not appear for
  `tester` over SSH, but do for programs started on the desktop: handle them like any dialog.
- A process `Start-Process` starts in `desk exec` (without `-Wait`) ends when that command ends:
  Windows' OpenSSH ends every process of its session. Start what must keep running with
  `exec --gui` (or a `gui` step).
- Background helpers started with `exec --gui` (a test tone, a mock server) get a console window
  that covers the desktop, since Windows Terminal ignores `-WindowStyle Hidden`: start them as
  `desk exec --gui -- conhost.exe --headless powershell.exe -NoProfile -Command "..."`.
- What only the desktop session sees (FindWindow, UI Automation, the session's environment):
  `desk exec --gui --wait -- powershell.exe -NoProfile -Command "..."` returns the output and exit
  code, with no console window; other desk commands (a11y, clicks) work while it runs. UTF-8 output comes through as it is (Rust, or PowerShell after
  `[Console]::OutputEncoding = [Text.Encoding]::UTF8`); console tools' OEM code page is converted.
- Windows PowerShell 5.1 writes files in the ANSI code page by default: use
  `Set-Content -Encoding UTF8` / `Get-Content -Encoding UTF8` for text with Polish letters.
- If `desk a11y` says a window's contents are "not available through UI Automation", a popup of
  that app is in the way (a first-run tip, say): look at a screenshot, close it.
- Dialogs owned by elevated processes (UAC, the Windows Firewall "allow access" prompt) are not in
  the tree at all; they are on screen, so click them by pixels from a screenshot. Classic Win32
  installers (NSIS, Inno) are readable: buttons, fields and texts show up as usual.
- A clean Windows has no Visual C++ runtime. A program that needs `VCRUNTIME140.dll` dies before
  showing anything (exit code 0xC0000135, or a "System Error" dialog); check with
  `Start-Process <exe> -PassThru -Wait` and the exit code when something silently does not start.
- Settings tests switch often, without clicking through the Settings app:
  `desk win theme dark|light [--only apps|system]` (applied at once; `--only system` is a dark
  taskbar over light apps), `desk win taskbar [--edge bottom|top|left|right] [--size default|small]
  [--align left|center] [--autohide on|off]` (restarts Explorer, ~5 s; auto-hide only works with the
  taskbar at the bottom), `desk win transparency on|off`, `desk win contrast
  aquatic|desert|dusk|night-sky|off` (`off`: the Windows light theme, its wallpaper and light mode
  too; Settings opens and is closed again), `desk win text-size 100-225` (programs started
  afterwards show it; one already open, Notepad, keeps its size) and `desk win wallpaper PATH` (an
  image file in the guest).
  Each reads the setting back and fails (exit 2) when Windows does not have it afterwards; in a
  scenario the same words are a step, `win = "taskbar --align left"`. No accent colour: Windows
  derives a palette from it that only Settings computes.
- Windows enables some features for a share of machines only (Controlled Feature Rollout). The
  image opts in to "Get the latest updates as soon as they're available" and forces on, with
  ViVeTool: taskbar position (59213768) and taskbar size (61090762). Everything else is as a
  fresh install of that build has it; if the app's behaviour depends on a feature outside that
  list, say so in the report instead of assuming users see the same.
- Edge and the WebView2 runtime stay at the version the image was installed with (their updater
  is off), and the search indexer is off: Start's search finds apps but says "Search indexing was
  turned off", and file search is unindexed. Say so in the report when the app depends on either.
- Defender is on but skips `C:\Users`, the program folders, `C:\ProgramData` and Windows' `Temp`
  and `Installer`: a detection or slowdown it would cause users does not show here.
- Windows does none of its own background work during a run: Automatic Maintenance, Windows
  Update (services disabled, no update server), the Store's scans and OneDrive's updater are off.
  So optional features and language packs cannot be added (`Add-WindowsCapability`, DISM online),
  and the Store and winget's `msstore` source do not answer; winget's own source and plain
  downloads work. Say so in the report when the app needs one of them.
- What the program does inside (files, registry, processes, ETW, packets, USB, pipes), and
  debugger servers: `desk observe` ([observe.md](observe.md)).
- The report reads the event log (service failures, application errors and crashes, MSI
  installs); a "Network List Service terminated" entry comes from restoring the saved state, not
  from the app under test. `desk diff` works on NTFS too.

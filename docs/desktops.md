# Linux desktops, browsers and input

How desk gets window positions, the clipboard and the screen mode from each Linux desktop, how
Firefox and Chromium are set up in the images, and how a click or typed text reaches an
application. The commands themselves (`desk a11y`, `desk click`, `desk browser`) are in
[skill/SKILL.md](../skill/SKILL.md), "Commands" and "Pitfalls".

- [Desktops](#desktops)
- [Browsers](#browsers)
- [Clicking and typing](#clicking-and-typing)

## Desktops

Window positions, the clipboard and the screen's mode come from the desktop, each in its own way,
in `desk/guest_a11y.py` (`shell_windows`, `focus`, `clipboard`) and `desk/monitors.py`; which one
an image runs is `desktop` (the desktop block's name). `desk image blocks` lists the desktops each
distro was tried with.

| Desktop | Windows on the screen | Clipboard (`desk set-text`) | Screen (`desk display`) | Logs in | selftest drives |
|---|---|---|---|---|---|
| `gnome` | the shell extension `desk-helper` | the extension | `gdctl` | GDM | GNOME's calculator and text editor |
| `kde` | a KWin script loaded for each listing, which calls the helper back over D-Bus | Klipper | `kscreen-doctor` | Plasma Login Manager, SDDM | KCalc, KWrite |
| `xfce`, `cinnamon` | libwnck, with GTK's shadow (`_GTK_FRAME_EXTENTS`, read through libX11) | `xclip` | `xrandr` (no scaling on X11) | LightDM | GNOME's calculator; Mousepad, GNOME's editor |
| `hyprland` | `hyprctl clients` (the focus history stands for the stacking order) | `wl-copy` | `hyprctl keyword monitor` | greetd, through uwsm | GNOME's calculator and text editor |

What each desktop needed beyond that:

- KDE: KWin tells an XWayland window from a Wayland one only by its class (`KWin::X11Window`),
  and places windows by their client area, which leaves out the decoration KWin draws.
- KDE: KWrite names its text after the document, which changes with what is typed;
  `desk set-text` reads the focused field at its place back.
- X11 (Xfce, Cinnamon): AT-SPI's screen coordinates are right for GTK 3 and Qt but not GTK 4,
  which counts from its window there too. So every toolkit is placed as on Wayland, from the
  window X knows (GTK's shadow included) and the frame GTK draws inside it.
- The Hyprland block writes `hyprland.conf` before the first login. If Hyprland generates
  `hyprland.lua` anyway (as 0.57.2 does), provisioning writes the desktop settings there
  instead. Deleting it would bring back the default US layout on the next boot. On that
  layout the right Alt and O meant for `ó` open the editor's Open menu.
- Hyprland applies a monitor rule only with its next frame, which desk has it draw.
- greetd starts the automatic session once per boot (`/run/greetd.run`, which the relogin
  removes), on the terminal its unit keeps getty off: Debian's and Ubuntu's tty7. On tty1 there,
  getty hung the session up within a second.

`desk display` on Plasma and Hyprland reads the mode and scale back: one the desktop did not take
(Hyprland takes a scale that does not divide the mode as one near it) is refused and the one
before put back.

## Browsers

`desk browser` drives the browser asked for (`--browser`), else the one in the focused window,
else Firefox.

### Firefox

- Firefox writes every page's console and uncaught errors to its output, so to the journal
  (`images/shared/desktop/desk-firefox.js`), where `desk browser console` and the report read
  them.
- Promises keep their rejection stack without the devtools open. An autoconfig script
  (`desk.cfg`, loaded into every content process) adds the thrown value and stack of each
  uncaught exception as a `JavaScript error detail:` line, which desk joins to its error.
- Addresses opened from outside (`desk browser open`, `firefox URL`) replace the current tab.
- An address that differs from the page shown only after `#` would leave an empty tab that never
  loads, so `desk browser open` goes through `about:blank` for it, quickly: Cockpit ends its
  session when none of its pages is open for a few seconds.
- Its policies (`desk-firefox-policies.json`) leave out first-run pages, prompts and Mozilla's
  Terms of Use dialog, which Mozilla's own builds (Ubuntu's Firefox) show over the first page.
- The Remote Agent (WebDriver BiDi) is not used, as it marks the browser window;
  `desk browser viewport` types the sizes into the responsive design mode.

### Chromium

Chromium gets its policies and flags from `images/shared/desktop/desk-chromium-*`. Where the
flags are read from differs:

| Distro | Flags file |
|---|---|
| Fedora | `/etc/chromium/chromium.conf`, read by its wrapper |
| Debian | `/etc/chromium.d/` |
| Arch | `/etc/chromium-flags.conf`, read by its launcher |

The flags and why each is set:

| Flag | Why |
|---|---|
| `--password-store=basic` | GDM logs in without a password and leaves no unlocked keyring, for which Chromium would ask a new password |
| `--force-renderer-accessibility` | without it the accessibility tree of a Chromium just started holds only its frame |
| `--same-tab` | external links in the current tab, as in Firefox |
| `--start-maximized` | as Firefox's window is, for the height of a phone's page in the device mode |
| `--enable-logging=stderr` | the web console |

What else differs from Firefox:

- Every console call of a page is logged at one level, so desk lists the messages as
  `Chromium console:` and counts only uncaught exceptions (`Uncaught ...`) as errors. A
  `console_errors` step that meets one of the others fails with exit 2 rather than pass
  unlooked.
- Error pages and the certificate warning (`chrome-error://`) are told by their ids and classes.
  While it waits for a server, Chromium keeps the page before and its address bar
  (`OmniboxViewViews`) shows the address it waits for.
- The device mode belongs to DevTools: `desk browser viewport` opens them (ctrl+shift+i) and
  their device toolbar (ctrl+shift+m), sets its zoom to 100 % and types the sizes, again if the
  toolbar, redrawn after a change, emptied them. The zoom matters because, fitted to the window,
  the page is smaller on screen than AT-SPI's boxes.
- Window coordinates come from the surface, shadow included, as in GTK 3, and fields count as
  editable by their state (no EditableText interface).

## Clicking and typing

`desk click @ref|--name` asks the application, through AT-SPI hit tests, what is at the point it
is about to click. An element there that is neither the target nor inside it (a sticky footer, a
toast) covers it, and another point of the target or scrolling is tried; `desk a11y` marks covered
elements.

- Firefox does not mark the buttons of sticky footers as showing; when the hit test reaches the
  footer around them, they count as visible.
- A label of the target (AT-SPI's labelled-by) over it does not cover it: a click on a label
  reaches its control, and PatternFly's selectable tiles lay one over the whole card, radio button
  included.
- Firefox's hit test also answers with an element where a scrolling container cuts it off (a
  table row reaching below Cockpit's main area). So the points tried come inside every
  ancestor's box first, and `desk a11y` lists such a point rather than the middle.
- An element with no such point is scrolled into view first; a menu hanging out of its
  container's box stays clickable where the hit test finds it.

Typing:

- `desk set-text` focuses the field, selects all and types (or pastes through the shell
  extension's `SetClipboard`), since AT-SPI's text replacement leaves web pages' input events
  out.
- `desk type` into a browser window whose focus is not in a text field is refused.

Walks of the tree stop after 20 s.

# Images

How an image is put together from blocks, how a block is defined and provisioned, and how builds
are kept, renewed and derived from runs. Which images exist and which to pick for a test is in
the skill ([skill/SKILL.md](../skill/SKILL.md), "Images"); this file is for defining, building
and changing them.

- [Blocks](#blocks)
- [Commands](#commands)
- [Image inventory as JSON](#image-inventory-as-json)
- [Definitions](#definitions)
- [Local addon commands](#local-addon-commands)
- [Provisioning](#provisioning)
- [OpenWrt](#openwrt)
- [Derived images](#derived-images)
- [Builds and maintenance](#builds-and-maintenance)

## Blocks

An image is made of blocks: a distro (how it is installed and how desk talks to it), the desktop
it runs and addons on top.

A host defines the images it tests on with `desk image add`, which writes
`~/.config/desk/images/<name>.toml`; none is required, and nothing builds one unasked.

The name is the blocks (`fedora-44-gnome`, `fedora-44-gnome-cockpit`), so a scenario's `image`
means the same on every host, and `desk up` of an image the host has not defined prints the
`desk image add` that defines it.

| Block | Kind | Install, or what it adds | Notes |
|---|---|---|---|
| `fedora` | distro, versions 44, 45 | kickstart over the network, the system without a desktop | |
| `arch` | distro | official cloud image: users by cloud-init (NoCloud seed), the rest by `install.sh` | rolling; no Secure Boot, no Firefox |
| `debian` | distro, version 13 | official cloud image (generic: the genericcloud one's kernel drives no display), likewise | Firefox ESR |
| `ubuntu` | distro, version 26.04 | official cloud image, likewise | Firefox from Mozilla's repository; no Chromium (Ubuntu has only its snap) |
| `windows` | distro, `windows-11` (26H2), `windows-11.25h2` (25H2) | [evaluation ISO](windows.md#installation) + `autounattend.xml` on a second CD | comes with its desktop; 90-day evaluation, reinstalled by `desk maintain` |
| `openwrt` | distro, version 25.12 | the release's disk image (x86-64 ext4 combined, EFI), grown and preconfigured offline | no desktop: BusyBox ash, procd, apk, LuCI |
| `gnome` | desktop | the Workstation's packages (Fedora), the gnome group (Arch), gnome-core (Debian), ubuntu-desktop-minimal (Ubuntu), automatic login; shell extension, settings for steady screenshots | |
| `kde` | desktop | Plasma on Wayland, logged in by Plasma Login Manager (Fedora, Arch) or SDDM (Debian, Ubuntu) | |
| `xfce` | desktop | Xfce on X11, logged in by LightDM | |
| `cinnamon` | desktop | Cinnamon on X11, logged in by LightDM | |
| `hyprland` | desktop | Hyprland (Wayland, tiling), started by greetd through uwsm | not on Fedora 44, which has no Hyprland; Debian's from trixie-backports |
| `cockpit` | addon | Cockpit, Firefox logged in with administrative access | Fedora 44 |

The Linux images with a desktop have Chromium (not Ubuntu's) and Firefox (not Arch's).

## Commands

```bash
bin/desk image blocks                              # the distros and their versions, desktops, addons
bin/desk image add fedora-44 gnome                 # defines fedora-44-gnome on this host
bin/desk image add fedora-44 gnome --addon cockpit # fedora-44-gnome-cockpit
bin/desk image set fedora-44-gnome --memory 8G     # sizes (--disk 60G is a new install)
bin/desk image show fedora-44-gnome-cockpit        # the settings its blocks add up to
bin/desk maintain --only fedora-44-gnome           # build, warm and selftest it
bin/desk image build fedora-44-gnome               # by hand: unattended install, ~10 min, needs network
bin/desk image warm fedora-44-gnome                # boot, provision, shut down, boot again, save the desktop
bin/desk image shot windows-11                     # look at a graphical installer while it runs
bin/desk image list                                # state, build date, last selftest, licence, problems
bin/desk image rm fedora-44-gnome-cockpit          # the definition; its builds stay until deleted by hand
bin/desk image save windows-11-xlu RUN             # keep the disk of a prepared run as an image (see Derived images)
```

## Image inventory as JSON

`desk image list --json` writes `{"schema": 1, "images": [...]}`. `desk image show NAME --json`
writes `{"schema": 1, "image": {...}}` with the same fields as one list entry. Check the exit
code and schema; ignore extra fields within a known schema. Try the standalone reader:

```bash
desk image list --json | python3 scripts/image_inventory.py
```

These are observations of the host, without starting a guest or running any block. Each list
entry has a `name`, `dependents` (direct users of its definition) and `state`. An `orphan` has
a current build link but no definition; a `broken` entry has `error: "invalid_image"` instead
of details. `show` fails with exit 2 and a `schema` and `error` on stdout: `unknown_image`,
`missing_definition` (orphan) or `invalid_image`. Use the text commands locally for diagnostics:
the JSON omits script bodies, command lines, environment, user settings and free-form errors.

For readable images:

- `kind`: `base`, `variant` or `derived`. `base` is the name that owns the install, the
  image itself except for a variant. `derived_from` names the source of a saved copy's
  settings, otherwise null. Its disk is independent. `blocks` lists the effective layers
  in order, each with `kind` (`distro`, `desktop`, `addon`), `name` and `origin` (`shipped`
  or `host`). `vcpus` and `memory_mib` (MiB) are positive integers.
- `definition_id` is an opaque change token for the definition, including the install and
  warm fingerprints (so changing a provisioning file counts), block identities and renewal
  settings. Compare it for equality, not as a build ID.
- `variant_definition_id` (variants only) identifies the variant name, its shared base,
  the ordered block names, kinds and origins, and the settings explicitly set in the
  variant's own file. Even pinning the RAM to its inherited value counts. Comments, key
  order, inherited settings, block contents and build switches do not. For example, after
  a distro provisioning script changes, this token stays the same but `definition_id`
  changes. Use the latter and the build IDs to decide whether an earlier check still applies.
  Compare the variant token with one you recorded when defining the variant. It does not
  prove ownership. Check `managed` and `sha256` separately with `desk addon list --json`;
  a `host` block can be manual. Older schema 1 replies may omit the token: treat that
  as unknown, not a match.
- `state` describes what is present: `defined` only, `base` installed or `warm` with saved
  memory. `base_build` and `warm_build` are the current links' targets, null when absent.
  Each gives `id` (versioned directory name within that kind), `created`, `disk` (absolute
  host path) and `allocated_bytes`. `warm_build.base_id` is the install it was made on;
  that may differ from today's `base_build.id`. Times here, `expires` (licence end or null)
  and check times are Unix seconds.
- `resume_disk` and `cold_disk` are the backing files for a restore and a cold boot respectively,
  null if unavailable. A usable warm build supplies `disk.qcow2` and `provisioned.qcow2`.
  Otherwise a cold boot can use the install disk. These paths describe disk selection, not
  whether the guest can start now or what a run started earlier still uses.
- `stale_reasons` lists metadata and file checks: `missing_base`, `install_changed`, `base_age`,
  `licence_due`, `missing_warm`, `base_changed`, `unknown_settings`, `settings_changed`,
  `warm_changed`, `missing_provisioned`. An empty list is no selftest or inspection of the
  saved hardware. Derived images are not renewed; macOS and derived images need no warm state.
- `last_maintenance` and `last_selftest` are null without a recorded result, otherwise
  `at` and `result` (`passed`, `failed`, or for maintenance `skipped`). A failed renewal
  can leave the old builds current. The selftest adds `passed` and `total` counts and
  `current`: only **current and passed** is a pass of these builds. That does not mean
  the builds match today's definition. Only the latest test is kept.

### Space and variant cleanup

`allocated_bytes` sums the filesystem blocks (`st_blocks` × 512 bytes) of regular files
under that build, without following symlinks. Count a shared install once by ID. Only
the warm build is extra for a variant. This excludes older builds, runs and directory
overhead; hard links, reflinks and snapshots may share space. Neither this number nor the
virtual disk capacity tells how many bytes deletion would free.

Only a `variant` with `cleanup_blockers: []` is a candidate for removing its definition and
own warm files. Keep the shared install. Blockers: `definition_in_use` (including a derived
copy), `dependencies_unknown` (broken image), `busy` (build lock), `in_use` (run or domain,
including kept disks on older builds), `usage_unknown` (could not check). Treat missing or
unknown information as a refusal. This inventory holds no reservation.

### Removing one variant with its builds

Plain `desk image rm NAME` removes only the definition. To also remove a variant's warm
builds, including old ones, preview first:

```bash
desk image rm fedora-44-gnome-cockpit --with-builds --json
desk image rm fedora-44-gnome-cockpit --with-builds --confirm PLAN_ID --json
```

Exit 0 returns `schema: 1`, `ok: true`, `action` (`preview` or `removed`), `name`,
`definition_id`, `base_build_id` and `warm_build_id` (the current inventory IDs, null
for an absent build), `paths` in removal order and `plan_id`. Check the IDs against the
variant you manage and review **all** paths. Pass that exact `plan_id` to confirm. It binds
the IDs, the definition file and the selected files, including older versions. The shared
install and the addon directories are never part of the plan. Omit `--json` for text.

Confirmation takes the definition, install and variant locks and rechecks the plan and all
blockers under the VM state lock. Use the same configuration, desk home and libvirt connection
as for the runs. Do not edit them or move files by hand during removal.

Exit 2 returns `ok: false`, `message` and a stable `reason`: a cleanup blocker above,
`unknown_image`, `missing_definition`, `invalid_image`, `not_variant`, `invalid_build`
(cannot verify the contents or owner of a warm directory), `unsafe_path`, `invalid_options`,
`stale` (the plan no longer matches) or `io`. Argument and startup errors may have no JSON.
An interrupted command may exit 130 without a reply.

The current link goes first, each build's metadata after its other files and the definition
last, so a partially deleted build cannot be started and a new preview can still find the
rest. A failure during deletion reports `remaining` paths. After interruption or a stale
plan, preview again and check what is left before confirming the new plan. If the definition
is already gone, check `image list --json`; do not recreate it to replay a removal.

## Definitions

A block is a directory with a `block.toml` of `ImageSpec` fields (`desk/config.py`), next to the
files it names relative to itself (kickstart or `user-data`, `provision.sh`, `prepare.py`). The
first sentence of its first comment is what `desk image blocks` says of it.

### Layering

An image layers its distro, its desktop and its addons in that order:

- A setting of a later block wins; `install`, `provision`, `files` and `unattend_files` add up,
  and only one block brings a `prepare`.
- A distro lists the desktops it was tried with (`desktops`, a version's own where they differ);
  one without the list comes with its desktop (Windows) or has none (OpenWrt). An addon may list
  the distros it works on (`distros`). `desk image add` refuses other combinations.
- The image's own file names its blocks and sets what names no file: sizes, `layout`,
  `timezone`, `rebuild_days`. `desk image add` and `desk image set` write it whole, without
  comments; it may be edited by hand as well.

### Versions of a distro

A distribution is one block, its versions in a table each (`[versions.44]`, `[versions."26.04"]`):

- A version is listed once it was tried, with the settings that differ for it, which replace the
  block's (a list such as `desktops` as a whole).
- A version may name files of the block like the block's own (`kickstart = "ks-46.cfg"`).
- In the block's strings, lists' included, `{version}` stands for the version (Fedora's
  `location` and `release`). A setting that holds more than the version (Debian's code name,
  OpenWrt's point release in `disk_image_url`) is set whole in the version's table.
- A new version is often a table with nothing in it, as Fedora 45's: what differs from 44 is
  `{version}`, and 44 lists more desktops than the block.

Images still name the distro by the block and the version (`fedora-44`): image names
(`fedora-44-gnome`), `desk image add fedora-44 gnome`, `distro = "fedora-44"` in an image's file,
so the files hosts have stay as they are.

- The block's name alone is no distro to build, and a version it does not list is refused with
  the ones it does.
- In a scenario's `only` and an addon's `distros` the block's name stands for every version
  (`only = ["fedora"]`).
- Fingerprints name a version's files as that version's (`distros/fedora-44/ks.cfg`), as they
  were named when each version was a block of its own.

### Settings that shape a run

| Setting | What it sets |
|---|---|
| `installer` | how the image is installed: `kickstart`, `cloudimg`, `disk`, `windows`, or `macos`, from Apple's recovery image with the files `unattend_files` names ([macos.md](macos.md#images)) |
| `family` | how desk talks to the guest: `linux`, `windows`, `openwrt` or `macos` |
| `desktop` | the session desk drives: the desktop block's name (`windows` on Windows). Without one the screen is a text console, and commands that need a session refuse |
| `layout` | the guest's keyboard layout, which `desk type` types through: `us` or `pl` |
| `timezone` | the guest's time zone, in which `desk clock` and the report read guest times |
| `sound` | an emulated sound card without host output (`windows-11`: `ich9`), so programs get an audio device to play to |
| `secure_boot` | `false` for a boot loader that is not signed for UEFI Secure Boot (Arch) |
| `memory_mib`, `vcpus` | the size of the VM |
| `install` | scripts run as root over SSH on the installed system before it becomes the base image |
| `calm_seconds` | for how long after a start the guest must stay calm (`windows-11`: 180); see [windows.md](windows.md#a-calm-guest) |
| `rebuild_days`, `expiry`, `install_marker` | see [Builds and maintenance](#builds-and-maintenance) |

What some of them mean in full, and what a change of one costs:

- `layout`: `pl` is Polish (programmer's), US plus AltGr letters, so Polish letters are real key
  presses too; any other layout moves keys desk cannot know of.
- Unless the image sets them, `timezone` comes from `config.toml`, else the host, and `layout`
  from `config.toml`, else `us` ([Host requirements](../README.md#host-requirements)).
- Provisioning applies `layout` and `timezone`, so a change is a new warm state; a run keeps the
  ones its guest was provisioned with in `run.json`.
- `memory_mib` and `vcpus`: use positive integers in each block and image file. To inherit a
  size, omit the key. Even a later override cannot mask a bad value. `desk addon install`
  refuses such a block before publishing it (`invalid_block`), including on replacement.
  The warm-up and every run set the sizes on the installed domain, so a
  change is a new warm state, not a new install. `desk up --memory/--cpus` gives one run other
  sizes, booting cold when they differ from the warm state's.
- `install`: the distro's scripts run first (Arch's system around any desktop), then the
  desktop's (its packages and the automatic login); a change is a new install.
- The installers put down only the system without a desktop (Fedora's kickstart; cloud-init
  makes the users), so an `install` script that fails says why at once instead of leaving the
  install to time out.

### Variants

An image whose addons only add to the warm state (provisioning, files, a prepare script) is a
variant: it runs on the install of the image without them, which `desk image add` defines too
when it is missing, and has a warm state of its own.

What that image's file sets comes between the desktop and the addons, so the variant's addons and
its own file win over it; an install setting (`disk_gb`) is set there only.

### Prepare scripts

`prepare = "prepare.py"` runs `prepare(steps)` on the host once the provisioned session is up,
before the warm state is saved (and after cold boots): what a user does before the tests start,
with real input (`desk/steps.py`: `gui`, `wait_for`, `click`, `type`, `key`).

The `cockpit` addon logs in to Cockpit that way. Its Cockpit serves a certificate from a CA of
the image's own, which Firefox and Chromium trust, and its session has no idle timeout, since
restoring the warm state moves the clock forward.

### Blocks of the host's own

Blocks only one host needs (its language, its hardware) are kept on that host, in
`~/.config/desk/distros/`, `desktops/` and `addons/` (`$XDG_CONFIG_HOME`), laid out like
`images/` (a distro with versions alike). desk offers them with the shipped ones, within these
limits:

- A shipped distro takes only the desktops it lists: a desktop of the host's own goes with a
  distro of the host's own, and brings itself what the shipped desktops get from
  `images/shared/desktop.sh`.
- A version of a shipped distro that it does not list is a distro of the host's own named like
  one (`distros/fedora-46/`), which `only = ["fedora"]` does not cover.
- A name is in one of the two places only. A name desk cannot use (a block's or a distro
  version's in both places, a desktop's or an addon's with a '-', a distro's that with a '-'
  begins another's) fails only the images that use it, and `desk image blocks` says why.
- A block moved from one to the other keeps its builds: fingerprints name files within their
  root, as they do for a checkout and a release of the same commit.

## Local addon commands

`desk addon install PATH` checks and copies a trusted local directory into the host's
`addons/`. The directory's name (lower-case ASCII letters and digits) is the addon name.
Include `block.toml` and all its files, with relative paths inside the directory: no `..`,
absolute paths, symlinks or special files. Keep the source still during the copy. Neither
install nor list runs any scripts. Review what you install: `prepare` runs **on the host**
when the image is prepared, and install and provisioning scripts run as root in the guest.

For example, with `sample/block.toml` containing `distros = ["openwrt"]` and
`provision = "setup.sh"` on separate lines, and `sample/setup.sh` containing
`echo ready > /etc/sample`, in a fresh configuration:

```python
import json
import subprocess

def addon(*args, expected=0):
    p = subprocess.run(["desk", "addon", *args, "--json"], capture_output=True, timeout=90)
    if p.returncode != expected or not p.stdout:
        raise RuntimeError(p.stderr.decode())
    result = json.loads(p.stdout)
    assert result["schema"] == 1 and result["ok"] == (expected == 0)
    return result

first = addon("install", "./sample")
assert first["action"] == "installed"
assert addon("install", "./sample")["action"] == "unchanged"
assert first["addon"] in addon("list")["addons"]
assert addon("remove", "cockpit", expected=2)["reason"] == "builtin"
```

The source can now go away. `desk image add openwrt-25.12 --addon sample` defines the
variant; `desk maintain --only openwrt-25.12-sample` builds and tests it, and
`desk up openwrt-25.12-sample` starts it. After taking the run down, remove the definition
with `desk image rm openwrt-25.12-sample` before `desk addon remove sample`. The base image
and all builds stay. Installing a new definition alone does not refresh existing builds.

### JSON contract (schema 1)

Append `--json` to each command for one object on stdout. Exit 0 means `ok: true`:

- `desk addon list` returns `addons`, the local blocks in name order. Each has `name`,
  `sha256` (lower-case hex) and `managed` (boolean). Use `desk image blocks` for shipped blocks too.
- `desk addon install PATH [--replace SHA256]` returns `addon` and `action`: `installed`,
  `unchanged` or `replaced`. Different content requires `--replace` with the current digest.
  When supplied it must match even for identical content or if the block went away.
- `desk addon remove NAME [--if-sha256 SHA256]` returns `action: "removed"` and the old `addon`.
  Pass the digest to avoid removing a concurrent update.

The digest covers relative names, directories, file permission bits and file contents,
including files not referenced by the block. It is not a build fingerprint. A hand-written
or locally edited block has `managed: false`. To replace or remove it, supply both its digest
and `--allow-manual`. This affects the **whole directory**. Desk marks the directory with
the `user.desk.addon` extended attribute; losing the mark makes it manual again.
Desk serializes changes to definitions and refuses to change a block during a build
that uses it. Do not edit the installed directory by hand during these commands.
On Linux the copy is staged outside `addons/` and published by a single `renameat2`;
the configuration filesystem must support user attributes and atomic directory exchange.

Exit 2 on refusal: `ok: false`, `message` for a person and `reason` for programs:
`invalid_name`, `invalid_block`, `missing_file`, `unsafe_path`, `builtin`, `manual`,
`conflict` (occupied name), `stale` (digest mismatch), `not_found`, `in_use` (with `images`,
the names of dependent definitions), `invalid_image` (cannot check definitions or the new
block would break one), `busy` (retry after the build or other change) or `io`.
Diagnostics go to stderr. Argument errors and startup failures can exit 2 without JSON;
interruption exits 130. When no reply arrives, check `desk addon list --json` before retrying.

## Provisioning

Provisioning (`provision`, `files`) runs in the warm-up's first boot, which then shuts down
cleanly. That disk (`provisioned.qcow2` in the warm build) is what the warm state boots before it
is saved and what cold runs boot.

Both therefore start from the same files, and cold runs skip provisioning and the relogin; with
no current warm build they boot the base disk and provision it.

What a desktop image gets, in this order:

1. `images/shared/desktop.sh`: the browsers set up for desk, the time zone and keyboard layout,
   the accessibility switches of Gecko, Chromium and Qt, quiet maintenance timers and the polkit
   rule `desk reboot` needs.
2. Its desktop's own script. On GNOME (`images/desktops/gnome/provision.sh`): the shell
   extension, settings for a still screen, and GNOME Software masked, whose banners and prompts
   would cover the app under test.

Every script has these in its environment; the installs themselves are UTC and US:

| Variable | Value |
|---|---|
| `DESK_TIMEZONE` | the time zone, an IANA name |
| `DESK_POSIX_TZ` | its POSIX rule, from the host's zone file, for OpenWrt |
| `DESK_LAYOUT` | the keyboard layout |

## OpenWrt

`installer = "disk"`, `family = "openwrt"`, `desktop = false`:

- The install checks the image from `disk_image_url` against the `sha256sums` next to it, grows its
  last partition and ext4 to `disk_gb` (parted, guestfish) and writes `disk_files` onto it: the SSH
  key, a uci-defaults script (LAN as a DHCP client on passt, so SSH and LuCI come in through the
  LAN zone; root's password) and an `rc.local` that powers the first boot
  off, which ends the install (~30 s).
- Provisioning (`sh -s`, no bash) adds qemu-ga and the SFTP server (scp), keeps the system log
  in `/desk/syslog` and sets the time zone as a POSIX rule (OpenWrt has no zone files).
- Commands that need a desktop refuse; screenshots show the text console. `desk exec`'s time
  limit is a `setsid` watchdog (BusyBox has no `timeout`), and `desk forward` leads to the LAN
  address, where router services listen.

## Derived images

`desk image save NAME RUN` keeps the disk of a prepared run as a new image, so that runs start
from it with everything installed.

It is what replaces a snapshot for a run with the usbvfiod controller
([usb.md](usb.md#snapshots)): that run cannot be snapshotted (the controller is added to the
running guest) and always boots cold, so software installed in it would be installed again in
every run.

```bash
bin/desk up windows-11 --usbvfiod --name prep      # install and set up what the tests need
bin/desk image save windows-11-xlu prep            # shuts the guest down, copies the disk, takes the run down
bin/desk up windows-11-xlu --usbvfiod              # cold in ~25 s (Windows) and until the guest is calm, with everything installed
```

### Saving a run

- NAME is a name of its own: lower-case letters, digits and `-`, not defined yet, not the name
  of an image that blocks make and without builds left from an image of that name.
- The guest of a running RUN is shut down through the guest (the image's `sync`, then its
  `poweroff`, within 10 minutes), because the disk of a Windows guest that is copied while it
  runs does not boot.
- A guest that does not answer is left running and the command fails; a run that is off is saved
  as it is.
- A failed save leaves the run (off) for another try and no half an image.

### What the build holds

- The run's whole backing chain is flattened with `qemu-img convert -O qcow2` into
  `base/NAME.<version>/disk.qcow2`, a build like any other. With no backing file, it never
  depends on the base and warm builds of the image it came from, which `desk maintain` replaces
  and `desk gc` deletes.
- Beside it are the `domain.xml` of the base build the run's disk stands on (the hardware the
  run was started with), the run's `VARS.qcow2` (UEFI variables) and a `meta.json` like a base
  build's.
- That `meta.json` also has `derived_from`, `source_run`, `source_base`, the zone and layout of
  the guest and, for an image that tracks its licence, `expires`.
- The disk is made read-only, `base/NAME` points to the build, and
  `~/.config/desk/images/NAME.toml` holds `derived_from = "IMAGE"` and nothing else.
- The run's extra disks (`desk disk`) are not part of the image.
- It is a full copy: about the size of the used disk (~13 GiB for a Windows run). Old builds of
  it go like those of any image; the current one stays.

Last, the run is taken down as `desk down` does, report included.

### Runs of a derived image

- A run always boots cold, from an overlay on the saved disk with the saved firmware variables,
  and says "a derived image has no warm state" (`--usbvfiod` and `--shared-memory` work as they
  do for any image).
- It is not provisioned again: its disk has been, and has what the run it was saved from had
  installed.
- The image's prepare script still runs, as after any cold boot, and the zone and layout are
  those of the saved guest.

### Settings, maintenance and licence

- Its settings are those of the image it was saved from, read from that image's definition
  (`desk image show NAME`); `desk image set` refuses it, and `desk up --memory/--cpus` change
  them for one run.
- Removing the source's definition is allowed, but a run of the derived image needs it again,
  which `desk image rm` says; its builds are not needed.
- `desk image build` and `warm` refuse a derived image, and `desk maintain` leaves it out: a
  definition that changed, a base that grew old or a failed selftest of its source rebuild
  nothing of it, as that would replace the saved content.
- `desk image list` shows "derived from IMAGE (run RUN)".
- For a Windows evaluation image the licence clock of its source goes on in the copy: `expires`
  is copied, `desk up` warns three weeks before it ends and refuses after it, and says to renew
  the source and save a new image from a run of it.

## Builds and maintenance

Every install and every warm state is a build of its own, `base/<image>.<version>/` and
`warm/<image>.<version>/` (the version is the UTC time it began), with `base/<image>` and
`warm/<image>` symlinks to the current ones.

- Runs pin the builds they start from, so a new build never disturbs a running or kept run;
  `desk gc` deletes builds nothing uses any more.
- Builds of an image whose definition is gone stay until they are deleted by hand.
- A derived image has a base build and no warm build.

### When an image is rebuilt

`desk maintain` reinstalls an image family (a base image and its variants) when

- the base is a day short of `rebuild_days` old (the Fedora, Debian and Ubuntu images: 28 days,
  four weekly runs, since a stable release's updates are mostly security fixes; `arch-gnome`,
  rolling: 14),
- its install definition changed, or
- its licence (`expiry`, the Windows evaluation) has less than 14 days left,

and re-warms the images whose definition changed. [macOS](macos.md) has no warm state and
sets no `rebuild_days`: only a change to the install definition calls for a new install.

The inventory, `desk up` (including `--cold`) and `desk maintain` use the earliest licence
end recorded in the current warm states made from this install. A variant may have the
only reading. Without one, `expires` is null, even if a warm state from the previous
install still has a date. A saved copy uses its own recorded date.

New builds are selftested next to the current ones and become current only when every member of
the family passes; otherwise the current builds stay, and `desk up` and `desk image list` show
the failure. An image with `calm_seconds` must also stay calm for that long after its start
(Windows and macOS).

### What a failed or stuck build leaves

- Reports and screenshots of failures go to `<home>/maintain/<date>/`.
- An install that hangs leaves `logs/build-<image>-stuck.png` and its serial console in
  `logs/build-<image>.log`.
- An install counts as stuck after 3 hours.
- An install is kept only if it powered off by itself and, where the image names an
  `install_marker` (Windows: `firstboot.ps1` reports on the serial console), said that its setup
  succeeded.

### Maintenance is optional

`desk maintain` looks after images with a warm state and macOS images with a current base build.
It skips derived images. Adding a definition alone never triggers an install: use `--only NAME`
for the first build. Run maintenance by hand or from the optional weekly timer (12 hours at most).
Even when nothing needs rebuilding, maintenance runs the selftest. `desk up` warns three weeks
before a licence runs out and refuses an expired image.

```bash
bin/desk maintain --dry-run         # what is due
bin/desk maintain --only windows-11 # one image family, now
bin/desk maintain --install-timer   # optional: weekly, Monday 03:00 (systemd user timer, needs lingering)
systemctl --user list-timers desk-maintain.timer
journalctl --user -u desk-maintain  # output of the last runs
```

### When the host is short of memory

Before each warm-up, `desk maintain` checks the memory of the image it is about to start.
A variant can need more than its base, and another VM may have started since the last check.
Desk subtracts memory promised to booting VMs from available RAM and includes the host reserve
in the amount needed. With too little left or heavy swapping, `--only NAME` reports the
refusal (exit 2) and keeps the current build. Retry the command when memory is available.
`--dry-run` only describes the work.

On a start by `desk-maintain.timer`, desk tries the other families before returning to a
memory check that refused a start (too little available memory or swapping). It waits at least
15 minutes between attempts, at most three retries per family. No retry starts more than an
hour after that family's first refusal. Another install or selftest can use up that hour.
The service's 12-hour limit still applies. The queue lives only for that run. Running
`desk maintain` by hand does not schedule retries.

`maintain/<date>/report.md` and the journal name the pending images, the reason and the
earliest next attempt, even while desk waits. `desk image list` shows a skip separately from
the last selftest. If time runs out the skip stays visible and maintenance exits 2 (1 if a
selftest failed). A busy image lock or warm state, an install error and a failed selftest
do not schedule retries.

Desk resumes at the refused start, without repeating successful selftests. Before resuming it
checks the selection, definitions and current builds again. A change cancels the retry. Only
an unfinished build keeps its family's image locks while waiting, so garbage collection cannot
remove it. The timer never forces a start or stops idle runs to make room.

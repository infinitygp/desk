# desk

`desk` gives a coding agent a computer to test on: a VM with a real desktop session that starts
in seconds and is thrown away after the test.

Unit tests do not say whether a package installs, whether the app's window opens or what its
dialog asks. In a desk run the agent installs what it built, uses it with the machine's mouse
and keyboard as a person would, and judges what it sees in screenshots and the accessibility
tree.

The agent learns the commands from a skill, [skill/SKILL.md](skill/SKILL.md), which
`desk install` puts where agents look for skills (`~/.agents/skills`, `~/.claude/skills`).
People can run the same commands by hand.

- Guests: Fedora, Arch, Debian or Ubuntu with GNOME, KDE Plasma, Xfce, Cinnamon or Hyprland;
  Windows 11; OpenWrt, which has no desktop; macOS 26 (x86-64), which desk installs on a host
  that has reims-vgpu ([docs/macos.md](docs/macos.md)).
- Host: x86-64 Arch Linux or Fedora, or a distribution built on them, with KVM; Python 3.11 or
  newer as `/usr/bin/python3`. Each image takes 5-25 GiB. Details:
  [Host requirements](#host-requirements).
- Status: maintained by one author; releases are 0.x, so commands and the scenario format can
  still change between minor releases. A scenario key or command option that is renamed or
  removed keeps working, with a warning that names what replaces it, in every release of the
  minor version that changes it (all of 0.3.x when 0.3.0 renames it), and a release's notes list
  such changes first. Issues are welcome ([Contributing](#contributing)).

How it works:

- KVM (nested KVM in a VM works too), libvirt `qemu:///session` (no root), passt networking.
- Out of band: screenshots through libvirt, pointer and keyboard through QMP, so it works
  regardless of what runs in the guest (login screen, Wayland, polkit, crashes).
- In band: SSH as the desktop user, qemu-guest-agent as root.
- Accessibility tree (AT-SPI) with refs that map to screen pixels; the desktop supplies window
  positions, which AT-SPI on Wayland does not know ([docs/desktops.md](docs/desktops.md)).
- Golden image -> provisioned disk -> warm state (saved RAM of a logged-in desktop) -> per-run
  qcow2 overlay.
  `desk up` restores in seconds, `desk down` discards everything.

## Installing

A host that only uses desk needs no checkout. `desk.pyz` runs on the system's `python3` with
the distribution's libvirt bindings (see [Host requirements](#host-requirements)).
For a release tag, [GitHub Actions](.github/workflows/release.yml) builds `desk.pyz`, signs it
with the dedicated SSH release key and checks it against the tag before publishing both
`desk.pyz` and `desk.pyz.sig`.

**First install, including the move from v0.2.0:** save the single `ssh-ed25519 …` key from
[desk/release_signers](desk/release_signers) without the `desk-release ` prefix as
`~/.ssh/desk-release.pub`. Run `ssh-keygen -lf ~/.ssh/desk-release.pub` and confirm the fingerprint
`SHA256:U6PgNxSwePnHlVZvTfecE1poZcE04XptV0ucGN7D04A` with the owner over a trusted channel
independent of the download. The old `v0.2.0` updater can fetch the new file but cannot check
this first signature.

Verify the two downloads together before installing or running anything. This replaces
`~/.local/bin/desk` only if verification succeeds:

```sh
sh -eu -c '
mkdir -p "$HOME/.local/bin"
dir=$(mktemp -d "$HOME/.local/bin/.desk.XXXXXXXX")
cd "$dir"
url=https://github.com/infinitygp/desk/releases/latest/download
curl -fLO --max-time 300 "$url/desk.pyz"
curl -fLO --max-time 60 "$url/desk.pyz.sig"
echo "desk-release $(head -n 1 "$HOME/.ssh/desk-release.pub")" > signers
ssh-keygen -Y verify -f signers -I desk-release -n desk-release -s desk.pyz.sig < desk.pyz
chmod 755 desk.pyz
mv -fT desk.pyz "$HOME/.local/bin/desk"
rm desk.pyz.sig signers
cd "$HOME"
rmdir "$dir"
"$HOME/.local/bin/desk" install
'
```

`desk install` puts the skill into `~/.agents/skills/desk` (and `~/.claude/skills/desk`), then
runs `desk doctor`. **Later, run `desk update`** for the newest release and skill. It downloads
both files from the repository the release was built from, over HTTPS or, if that fails, with
`gh release download` (for a private repository, `gh auth login`). It checks the signature with
`ssh-keygen` and the [key in the installed copy](desk/release_signers). A missing or invalid
signature leaves both desk and the skill in place. A signature authenticates the file, not how
recent it is.

On its first start a release unpacks itself into `~/.cache/desk/<build>/` and runs from there,
so the blocks and the helpers it starts or copies into guests are ordinary files;
builds unpacked earlier go after a week unused. `desk --version` says which release runs and
from where.

To work on desk, clone the repository instead; `bin/desk install` links `bin/desk` into
`~/.local/bin` and the skill directory into `~/.agents/skills/desk`, so edits show at once, and
leaves a desk that is already there alone. A checkout and a release of the same commit see the
same blocks, so switching between them rebuilds nothing.

## First run

```sh
desk doctor                           # what the host lacks, and the command that installs it
desk image add fedora-44 gnome        # define the image fedora-44-gnome on this host
desk maintain --only fedora-44-gnome  # build, warm and selftest it: 10-25 minutes, needs network
desk up fedora-44-gnome               # a run from the warm state, ready in seconds
desk exec --gui -- gnome-calculator   # start an app in the desktop session
desk wait --change                    # until its window has appeared and settled
desk a11y                             # the focused window as text, with refs to click
desk shot                             # a screenshot; prints its path
desk down                             # destroy the run and write its report (screenshots, logs)
```

What an agent does in a run, and the scenario files that repeat it: [skill/SKILL.md](skill/SKILL.md).

## Host requirements

Arch Linux and Fedora, and what is built on them (CachyOS, EndeavourOS, ...). `bin/desk doctor`
checks the host and prints the one command that installs what is missing; it needs only Python's
libvirt bindings to run.

| | Arch | Fedora |
|---|---|---|
| To start runs | `libvirt` `libvirt-python` `qemu-system-x86` `qemu-hw-display-virtio-vga` `qemu-img` `edk2-ovmf` `passt` `openssh` | `libvirt-daemon-driver-qemu` `python3-libvirt` `qemu-system-x86-core` `qemu-device-display-virtio-vga` `qemu-img` `edk2-ovmf` `passt` `openssh-clients` |
| To verify releases (`ssh-keygen`) | `openssh` | `openssh` |
| To build images | `virt-install` `openssh`; cloud images (`arch`, `debian`, `ubuntu`): `curl` `openssl`; `openwrt`: `curl` `gzip` `gptfdisk` `parted` `libguestfs`; `windows-11`: `curl` `7zip` `libisoburn` | `virt-install` `openssh`; cloud images (`arch`, `debian`, `ubuntu`): `curl` `openssl`; `openwrt`: `curl` `gzip` `gdisk` `parted` `libguestfs`; `windows-11`: `curl` `7zip` `xorriso` |
| macOS guests | the QEMU of reims-vgpu, and to build the image its reims-ctl, named in `config.toml`; `vulkan-tools`; for a fork built here `spice` `libcacard`; for Metal the GPU's Vulkan driver | the QEMU of reims-vgpu, and to build the image its reims-ctl, named in `config.toml`; `vulkan-tools`; for a fork built here `spice-server` `libcacard`; for Metal the GPU's Vulkan driver |
| Single features | `python-pillow` (crops, several monitors), `qemu-hw-display-virtio-gpu-pci` (`--resolution`, `--displays`), `qemu-hw-usb-host` (`usb add`, `up --usb`), `guestfs-tools` (`desk diff`), `gstreamer` `gst-plugins-base` `gst-plugins-good` (`desk record`), `github-cli` (`desk update` from a repository that needs a login) | `python3-pillow`, `qemu-device-display-virtio-gpu-pci`, `qemu-device-usb-host`, `guestfs-tools`, `gstreamer1` `gstreamer1-plugins-base` `gstreamer1-plugins-good`, `gh` |

The user needs `/dev/kvm` (the `kvm` group where it is not open to everybody); VMs run under
`qemu:///session`, so nothing runs as root.

What is the host's own lives outside the repository:

- Images, runs and reports are in `~/.local/share/desk` unless `~/.config/desk/config.toml` says
  otherwise (`$DESK_HOME` and `$DESK_URI` win over the file).
- The guests' time zone and keyboard layout are set in the same file. `desk doctor` shows the
  ones guests get and where they come from.
- The host's images are in `~/.config/desk/images/` and its own blocks beside them
  ([docs/images.md](docs/images.md#blocks-of-the-hosts-own)).

```toml
# ~/.config/desk/config.toml
home = "/srv/desk"           # a file system with reflinks (btrfs, XFS) and room: 5-25 GiB an image
uri = "qemu:///session"      # the default
timezone = "Europe/Berlin"   # default: the host's (where /etc/localtime links), else UTC
layout = "pl"                # us (the default) or pl
macos_qemu = "/opt/reims-vgpu/qemu/bin/qemu-system-x86_64"   # the fork macOS guests run on; $DESK_MACOS_QEMU wins
macos_ctl = "/opt/reims-vgpu/bin/reims-ctl"   # its reims-ctl, which builds the image; $DESK_MACOS_CTL wins
macos_graphics = "vmware-svga"  # or "metal"; default: Metal where Vulkan has a GPU
```

Snapshots, warm-ups and `desk diff` copy disks as reflinks; on a file system without them every
copy is a full one and `desk diff` does not work (`desk doctor` says which it is). With SELinux
enforcing (Fedora) the default home works as it is: libvirt labels what its VMs use.

## Documentation

[skill/SKILL.md](skill/SKILL.md) and the files next to it say how desk is used: the commands,
the scenario format, the pitfalls. The files in `docs/` say how desk is built and why:

- [docs/images.md](docs/images.md): the blocks images are made of, how they are defined and
  provisioned, derived images, and how `desk maintain` keeps builds current.
- [docs/desktops.md](docs/desktops.md): where window positions, the clipboard and the screen
  mode come from on each Linux desktop, how Firefox and Chromium are set up, and how clicks and
  typing reach an application.
- [docs/windows.md](docs/windows.md): how the Windows 11 image is installed and kept quiet, how
  desk tells that a guest is calm, and the agent in the logged-in session.
- [docs/runs.md](docs/runs.md): what a run has besides its guest: monitors, snapshots, extra
  disks, the guest clock, forwarded ports, live views, and the fields of `desk ls --json`.
- [docs/usb.md](docs/usb.md): host USB devices in a run, and the usbvfiod controller with hubs
  and devices at port paths (`desk up --usbvfiod`, `desk usb add --at`).
- [docs/macos.md](docs/macos.md): macOS guests on the QEMU of reims-vgpu: what the host provides,
  how desk installs the image, the screen a run gets, how it reads the accessibility tree (AX),
  and what desk refuses there.
- [docs/scenarios.md](docs/scenarios.md): how scenario steps behave and why, and the evidence a
  run leaves: its report, the clean-up of idle runs and screen recordings.
- [docs/observation.md](docs/observation.md): how `desk observe` records inside a Windows guest
  and what it guarantees about its captures.
- [docs/exit-codes.md](docs/exit-codes.md): exit codes 0, 1, 2, 124 and 130, how long a command
  waits for a lock, and the time limits of guest commands.

## Layout

```text
bin/desk             entry point of a checkout (the system's python3 with the distribution's libvirt bindings)
scripts/             build.py makes desk.pyz, the release; pyz_main.py is its entry point;
                     verify_release.py checks the signed file against the checkout;
                     notes.py the release notes; observe_windows_ci.py the desk observe checks on a Windows runner
skill/               agent skill: SKILL.md, and a file per task it points to
docs/                how desk is built and why, a file per topic (see Documentation)
desk/                harness code (guest_a11y.py runs inside the guest)
tests/               unit tests; fixtures/observe/ a Windows workload, scenarios that capture it, its checker
images/              blocks images are made of: distros/, desktops/, addons/; shared/ what desktops share
<home>/              base/, warm/, runs/, reports/, maintain/, cache/, logs/, keys/, ssh/  (see Host requirements)
```

## Contributing

Issues are welcome: a bug report with the command, its output, `desk --version` and what
`desk doctor` says. Open an issue before a pull request, so the change is agreed on first.

```bash
/usr/bin/python3 -m unittest discover -s tests -t .   # unit tests, no VM (Python's libvirt bindings, ssh, ssh-keygen)
ruff check desk scripts tests                         # lint, with the rules ruff.toml chooses
mypy desk                                             # types, in the modules mypy.ini does not list yet
bin/desk selftest fedora-44-gnome --reboot            # end to end in a real run, ~1 min
```

How desk is changed and checked (what must stay true, which checks a change needs, how a release
is made): [AGENTS.md](AGENTS.md).

## Licence

MIT, see [LICENSE](LICENSE). Tools the images download (ViVeTool, Win32-OpenSSH, virtio-win)
keep their own licences and are not part of this repository.

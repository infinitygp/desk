"""In-band access to the guest: SSH for everyday work, qemu-guest-agent when there is no network."""

import base64
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import time
from pathlib import Path

from .config import HOME, SSH_KEY, DeskError
from .virt import agent

_SSH_OPTS = [
    "-i", str(SSH_KEY),
    "-o", "StrictHostKeyChecking=no",
    "-o", "UserKnownHostsFile=/dev/null",
    "-o", "LogLevel=ERROR",
    "-o", "ConnectTimeout=5",
    # passt keeps the TCP connection up even when the guest hangs; this notices within 2 min.
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=4",
    "-o", "BatchMode=yes",
]


def _owned_directory(path: Path, forbidden: int) -> bool:
    info = path.lstat()
    return (
        stat.S_ISDIR(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & forbidden
        and os.access(path, os.W_OK | os.X_OK)
    )


def control_path() -> str | None:
    """A private socket per store and SSH connection, or no sharing."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    candidates = []
    if runtime:
        store = hashlib.sha256(os.fsencode(HOME.absolute())).hexdigest()[:16]
        candidates.append((Path(runtime), "desk-ssh", f"{store}-%C", 0o077))
    # Older homes have a 0755 ssh directory. Leave its permissions alone.
    candidates.append((HOME.absolute(), "ssh/mux", "%C", 0o022))
    for root, subdir, name, forbidden in candidates:
        directory = root / subdir
        path = str(directory / name)
        # OpenSSH expands %C to 40 hex digits and binds a temporary .<16 random
        # characters> before linking the socket. Linux sun_path includes the NUL.
        if len(os.fsencode(path.removesuffix("%C"))) + 40 + 17 >= 108:
            continue
        # -o parses ssh_config syntax and expands tokens and environment variables.
        if not root.is_absolute() or re.search(r"""[\s"'\\%$#]""", str(root)):
            continue
        try:
            if not _owned_directory(root, forbidden):
                continue
            if directory.parent != root:
                directory.parent.mkdir(mode=0o700, exist_ok=True)
                if not _owned_directory(directory.parent, 0o022):
                    continue
            directory.mkdir(mode=0o700, exist_ok=True)
            if _owned_directory(directory, 0o077):
                return path
        except OSError:
            continue
    return None


def _ssh_options() -> list[str]:
    # A click by name takes several commands; a new connection costs ~0.2 s.
    path = control_path()
    if path is None:
        return [*_SSH_OPTS, "-o", "ControlPath=none", "-o", "ControlMaster=no", "-o", "ControlPersist=no"]
    return [*_SSH_OPTS, "-o", f"ControlPath={path}", "-o", "ControlMaster=auto", "-o", "ControlPersist=60"]


def ssh_argv(port: int, user: str, tty: bool = False) -> list[str]:
    return ["ssh", *_ssh_options(), *(["-t"] if tty else []), "-p", str(port), f"{user}@127.0.0.1"]


def remote_command(argv: list[str], gui: bool = False, wait: bool = False,
                   env: dict[str, str] | None = None, limit: float | None = None, shell: str = "bash") -> str:
    # A single argument is a shell snippet (`a && b | c`); wrap it whole so that the
    # session scope applies to all of it, not just the first command.
    cmd = shlex.join(argv) if len(argv) > 1 else argv[0]
    setenv = "".join(f" -E {shlex.quote(f'{k}={v}')}" for k, v in (env or {}).items())
    if env and not gui:
        cmd = "env " + " ".join(shlex.quote(f"{k}={v}") for k, v in env.items()) + f" {shell} -c " + shlex.quote(cmd)
    if limit and not gui and shell != "bash":
        # BusyBox without `timeout` (OpenWrt): the command in a session of its own, which a
        # watchdog (in another one, holding no output open) stops whole; stdin kept on fd 3
        # first, as a background job reads /dev/null.
        watchdog = 'sleep "$1"; kill -TERM -"$2"; sleep 5; kill -KILL -"$2"'
        cmd = (f"exec 3<&0; setsid sh -c {shlex.quote(cmd)} <&3 3<&- & p=$!; exec 3<&-; "
               f"setsid sh -c {shlex.quote(watchdog)} _ {_seconds(limit)} $p </dev/null >/dev/null 2>&1 & w=$!; "
               "wait $p; rc=$?; kill -TERM -$w $w 2>/dev/null; exit $rc")
    elif limit and not gui:
        # Stopped in the guest too: closing SSH would leave a hung command running there. The
        # command reaches its shell through the environment, not as an argument: `pgrep -f X`
        # would otherwise find `timeout ... bash -c 'pgrep -f X'` and count it.
        cmd = (f"DESK_CMD={shlex.quote(cmd)} timeout -k 5 {_seconds(limit)} bash -c "
               + shlex.quote('c=$DESK_CMD; unset DESK_CMD; eval "$c"'))
    if limit and gui:
        setenv += f" -p RuntimeMaxSec={_seconds(limit)}"
    if gui:
        # Starts the program inside the logged-in graphical session and returns at once. The
        # language comes from the shell's own environment: the systemd user manager can outlive
        # a relogin and still carry the locale it started with.
        cmd = ("shell=$(pgrep -u \"$(id -u)\" -x 'gnome-shell|plasmashell|xfce4-session|cinnamon|Hyprland' "
               "| head -n1); "
               "lang=$( [ -n \"$shell\" ] && tr '\\0' '\\n' < /proc/$shell/environ "
               "| grep -E '^(LANG|LANGUAGE|LC_[A-Z]+)=' | sed 's/^/-E /'); "
               f"systemd-run --user --collect --quiet{' --wait --pipe' if wait else ''} $lang{setenv} "
               f"-- bash -c {shlex.quote(cmd)}")
    return cmd


def _seconds(limit: float) -> int:
    """A limit as the guest's tools take it: whole seconds, and never 0, which means none to
    `timeout` and systemd (and at once to the Windows watchdog)."""
    return max(1, round(limit))


def macos_command(argv: list[str], env: dict[str, str] | None = None, limit: float | None = None) -> str:
    """A command for a macOS guest, run by bash (3.2) whatever the account's login shell (zsh, sh).
    macOS has neither `timeout` nor `setsid`: job control (set -m) gives the command a process group
    of its own, which a watchdog in another one ends whole after `limit` seconds: TERM, then KILL
    for what is left after 5 s. Once it has fired it ignores TERM, so the end of the command's leader
    does not call it off, and the shell waits for it: the command returns when its group is gone.
    Their notices go to the shell's own stderr, which is dropped; the command's stderr is the session's."""
    cmd = remote_command(argv, env=env)
    script = 'c=$DESK_CMD; unset DESK_CMD; eval "$c"'
    if limit:
        script = ('exec 3>&2 2>/dev/null; set -m; c=$DESK_CMD; unset DESK_CMD; (eval "$c" 2>&3 3>&-) & p=$!; '
                  '(sleep "$1"; trap "" TERM; kill -TERM -$p; for i in 1 2 3 4 5; do kill -0 -$p || exit 0; sleep 1; '
                  'done; kill -KILL -$p) </dev/null >/dev/null 3>&- & w=$!; '
                  'wait $p; rc=$?; kill -TERM -$w; wait $w; exit $rc')
    return f"DESK_CMD={shlex.quote(cmd)} bash -c {shlex.quote(script)}" + (f" _ {_seconds(limit)}" if limit else "")


def command(spec, argv: list[str], env: dict[str, str] | None = None, limit: float | None = None) -> str:
    """`argv` (one element: a shell snippet) as it is sent over SSH to this kind of guest, stopped
    in the guest after `limit` seconds: closing the SSH connection would leave it running there."""
    if spec.family == "macos":
        return macos_command(argv, env=env, limit=limit)
    if spec.family != "windows":
        return remote_command(argv, env=env, limit=limit, shell=spec.shell)
    script = "".join(f"$env:{k} = '{v.replace(chr(39), chr(39) * 2)}'; " for k, v in (env or {}).items())
    # One element is PowerShell code; several are a program and its arguments, which POSIX
    # quoting (shlex) would garble there: ' a b ' for 'a b'.
    script += argv[0] if len(argv) == 1 else "& " + " ".join(_ps_argument(a) for a in argv)
    if limit:
        # Processes outlive a closed SSH session on Windows, so a watchdog in the guest ends the
        # command and everything it started.
        script = (f"$deskWatch = Start-Process powershell.exe -WindowStyle Hidden -PassThru -ArgumentList "
                  f"'-NoProfile', '-Command', \"Start-Sleep {_seconds(limit)}; taskkill.exe /T /F /PID $PID\"; "
                  f"try {{ {script}\n}} finally {{ Stop-Process -Id $deskWatch.Id -Force -ErrorAction Ignore }}")
    return spec.cmd(script)


def _ps_argument(arg: str) -> str:
    """`arg` as one argument of a program called from Windows PowerShell 5.1. It puts an argument
    with a space in double quotes but leaves the quotes and backslashes inside as they are, so they
    are escaped here the way the program's C runtime reads them back."""
    arg = re.sub(r'(\\*)"', lambda m: m[1] * 2 + '\\"', arg)
    if re.search(r"\s", arg):
        arg = re.sub(r"(\\+)$", lambda m: m[1] * 2, arg)
    return "'" + arg.replace("'", "''") + "'"


_START = "desk-start:"
_EXIT_255 = "desk-exit:255"


def _tracked(command: str, family: str) -> str:
    """Keep the login shell around to distinguish its child's 255 from ssh's.
    The Windows wrapper exits with the encoded PowerShell's LASTEXITCODE."""
    if family == "windows":
        return (
            f"[Console]::Out.Write('{_START}'); try {{ {command} }} finally {{ "
            f"if ($LASTEXITCODE -eq 255) {{ [Console]::Out.Write('{_EXIT_255}') }} }}"
        )
    # Do not keep a parent with the snippet in its argv (pgrep -f would
    # match it). The subshell lets a snippet use exit or exec itself.
    shell = "sh" if family == "openwrt" else "bash"
    script = (
        "c=$DESK_STEP; unset DESK_STEP; "
        f'printf {_START}; (eval "$c"); rc=$?; '
        f'if [ "$rc" = 255 ]; then printf {_EXIT_255}; fi; exit "$rc"'
    )
    return f"DESK_STEP={shlex.quote(command)} exec {shell} -c {shlex.quote(script)}"


class _StepResult(subprocess.CompletedProcess):
    """The login shell's start and exit evidence, separate from program output."""

    def __init__(self, result: subprocess.CompletedProcess):
        before, prefix, output = result.stdout.partition(_START.encode())
        self.started = bool(prefix)
        self.exited_255 = result.returncode == 255 and output.endswith(_EXIT_255.encode())
        if self.exited_255:
            output = output.removesuffix(_EXIT_255.encode())
        super().__init__(result.args, result.returncode, before + output, result.stderr)


def _ssh_failure(r: subprocess.CompletedProcess, port: int, *, for_retry: bool = False) -> str | None:
    """Classify ssh's last diagnostic at LogLevel=ERROR, without copying guest output."""
    if r.returncode != 255:
        return None
    if isinstance(r, _StepResult) and r.started:
        return None if r.exited_255 else "ssh_disconnect"
    lines = (r.stderr or b"").decode(errors="replace").strip().splitlines()
    host = rf"127\.0\.0\.1 port {port}"
    line = lines[-1] if lines else ""
    # For probes without a start prefix, stdout is the only evidence.
    started = not isinstance(r, _StepResult) and bool(r.stdout)
    if not started and re.match(
        r"channel \d+: open failed: |(?:exec|shell) request failed on channel \d+|"
        r"mux_client_request_session: session request failed: |Session open refused by peer",
        line,
    ):
        return "ssh_session"
    if re.match(rf"\S+: Connection to {host}: |client_loop: |mux_client_", line):
        return "ssh_unavailable" if isinstance(r, _StepResult) else "ssh_disconnect"
    if started:
        return None
    if re.match(r"ControlPath |unix_listener: |muxserver_listen: ", line):
        return "ssh_control_path"
    # These diagnostics name no peer. A nested ssh could have timed out or
    # printed a reset after the command already wrote something to stderr.
    if (
        for_retry
        and len(lines) > 1
        and line.startswith("kex_exchange_identification: ")
    ):
        return None
    if not for_retry and lines == ["Connection timed out during banner exchange"]:
        return "ssh_handshake"
    if re.match(rf"ssh: connect to host {host}: Connection refused", line):
        return "ssh_connection_refused"
    if re.match(
        rf"kex_exchange_identification: |ssh: connect to host {host}: |banner exchange: Connection to {host}: ",
        line,
    ):
        return "ssh_handshake"
    if re.match(
        rf"Unable to negotiate with {host}: |Host key verification failed\.", line
    ):
        return "ssh_negotiation"
    if re.match(r"\S+@127\.0\.0\.1: Permission denied \(", line):
        return "ssh_authentication"
    # OpenSSH can follow the server's reason with a generic disconnect line.
    if len(lines) > 1 and re.fullmatch(rf"Disconnected from {host}", line):
        line = lines[-2]
    if re.fullmatch(
        rf"Received disconnect from {host}:\d+: (?:Too many authentication failures|No more authentication methods available)",
        line,
    ):
        return "ssh_authentication"
    if isinstance(r, _StepResult):
        return "ssh_unavailable"
    return None


def ssh_run(
    port: int,
    user: str,
    command: str,
    *,
    capture: bool = False,
    input: bytes | None = None,
    timeout: float | None = None,
    track_start: str | None = None,
) -> subprocess.CompletedProcess:
    # On a step's own channel, before any user code: even a silent nested ssh
    # must not turn its handshake error into permission to run the step twice.
    if track_start:
        capture = True
        command = _tracked(command, track_start)
    # A guest's sshd now and then resets a new connection in the handshake (Windows under load):
    # nothing was started, so the command is sent again rather than reported as failed.
    for pause in (1, 2, None):
        try:
            r = subprocess.run([*ssh_argv(port, user), command], input=input, capture_output=capture, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            if track_start and e.output:
                e.output = e.output.replace(_START.encode(), b"", 1)
            raise
        if track_start:
            r = _StepResult(r)
        if (
            pause is None
            or not capture
            or _ssh_failure(r, port, for_retry=True) not in ("ssh_connection_refused", "ssh_handshake")
        ):
            return r
        time.sleep(pause)


class NoConnection(DeskError):
    """ssh did not reach the guest or lost it: desk could not ask, nothing failed in the guest."""

    def __init__(self, message: str, reason: str = "ssh_unavailable"):
        super().__init__(message)
        self.reason = reason


def connected(
    r: subprocess.CompletedProcess, what: str, reason: str = "ssh_unavailable"
) -> subprocess.CompletedProcess:
    """ssh exits 255 when it did not reach the guest or lost it: then there is no answer, which
    callers must not read as an empty one (no failed units, no console errors)."""
    if r.returncode == 255:
        why = " ".join((r.stderr or b"").decode(errors="replace").splitlines()).strip()[-300:]
        raise NoConnection(
            f"{what}: no SSH connection to the guest" + (f" ({why})" if why else ""),
            reason,
        )
    return r


def ssh_check(
    port: int, user: str, command: str, what: str, *, timeout: float, input: bytes | None = None
) -> subprocess.CompletedProcess:
    """A desk probe or setting, where 255 is never an expected answer."""
    try:
        r = ssh_run(port, user, command, capture=True, timeout=timeout, input=input)
    except subprocess.TimeoutExpired as e:
        raise NoConnection(f"{what}: SSH did not answer within {timeout:g}s") from e
    return connected(r, what, _ssh_failure(r, port) or "ssh_unavailable")


def lost(r: subprocess.CompletedProcess, port: int, user: str, what: str, *, allow_disconnect: bool = False) -> None:
    """NoConnection when a command's 255 was ssh's own: ssh said so last, or the guest does not
    answer `exit 0` either. A program may exit 255 itself (`return -1`), and that is its result,
    not desk's failure; a connection lost for a moment answers the `exit 0` and only ssh's line tells."""
    if r.returncode != 255 or (isinstance(r, _StepResult) and r.exited_255):
        return
    reason = _ssh_failure(r, port)
    # A reboot may close the connection silently and leave no guest to probe.
    if allow_disconnect and reason in (None, "ssh_disconnect"):
        return
    if (
        reason
        or ssh_run(port, user, "exit 0", capture=True, timeout=30).returncode == 255
    ):
        connected(r, what, reason or "ssh_unavailable")


def _why(r: subprocess.CompletedProcess | None) -> str:
    """What the last attempt of a wait said: a refused key, a refused connection and a guest that
    does not answer are different problems."""
    if r is None:
        return "the guest accepted the connection but did not answer"
    said = (r.stderr or b"").decode(errors="replace").strip().splitlines()
    return said[-1][-200:] if said else f"exit {r.returncode}"


def _check_socket(r: subprocess.CompletedProcess, port: int) -> None:
    # Waiting for the guest to boot cannot fix a local socket error.
    if _ssh_failure(r, port) == "ssh_control_path":
        line = r.stderr.decode(errors="replace").strip().splitlines()[-1]
        raise NoConnection(f"local SSH control socket: {line}; check XDG_RUNTIME_DIR and DESK_HOME",
                           "ssh_control_path")


def wait_ssh(port: int, user: str, timeout: float = 180) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            # `exit 0` means the same in POSIX shells and in PowerShell (Windows guests).
            last = ssh_run(port, user, "exit 0", capture=True, timeout=15)
            _check_socket(last, port)
            if last.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            last = None
        time.sleep(2)
    raise DeskError(f"SSH on port {port} not reachable after {timeout:.0f}s: {_why(last)}")


def wait_ready(port: int, user: str, ready: str, timeout: float = 300) -> None:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        # While a guest reboots, passt still accepts the connection and SSH then hangs waiting for
        # the banner; a timeout there just means "not yet".
        try:
            last = ssh_run(port, user, ready, capture=True, timeout=20)
            _check_socket(last, port)
            if last.returncode == 0:
                return
        except subprocess.TimeoutExpired:
            last = None
        time.sleep(2)
    # 255 is ssh's own failure; anything else is the check answering "not yet".
    if last is None or last.returncode == 255:
        reason = _ssh_failure(last, port) if last else None
        raise NoConnection(f"guest not ready after {timeout:.0f}s (SSH: {_why(last)})", reason or "ssh_unavailable")
    why = f"the check still exits {last.returncode}"
    raise DeskError(f"guest not ready after {timeout:.0f}s ({why}): {ready[:200]}")


# Long enough for a disk image over the loopback; a copy that hangs must not hang its caller.
COPY_TIMEOUT = 600.0


def scp(port: int, src: str, dst: str, timeout: float | None = COPY_TIMEOUT) -> int:
    """scp's exit code; 124 when it was stopped after `timeout` seconds (None: no limit)."""
    try:
        return subprocess.run(["scp", *_ssh_options(), "-r", "-P", str(port), src, dst], timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        return 124


def agent_exec(dom, argv: list[str], timeout: float = 120) -> tuple[int, bytes, bytes]:
    res = agent(dom, "guest-exec", path=argv[0], arg=argv[1:], **{"capture-output": True})
    pid = res["pid"]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        st = agent(dom, "guest-exec-status", pid=pid)
        if st.get("exited"):
            out = base64.b64decode(st.get("out-data", ""))
            err = base64.b64decode(st.get("err-data", ""))
            return st.get("exitcode", -1), out, err
        time.sleep(0.2)
    raise DeskError(f"guest-exec {argv[0]} still running after {timeout:.0f}s")


# After a restore libvirt now and then takes a moment to see the guest agent's channel as
# connected again (measured: one restore in ten, well under a second).
AGENT_WAIT = 20.0


def agent_set_time(dom, offset: float = 0.0, wait: float = AGENT_WAIT) -> None:
    """The host's time plus `offset` seconds into the guest. After restoring a saved state its
    clock lags by however long the image sat on disk. Tried again for `wait` seconds while the
    agent does not answer."""
    deadline = time.monotonic() + wait
    while True:
        try:
            agent(dom, "guest-set-time", time=time.time_ns() + int(offset * 1e9))
            return
        except DeskError as e:
            # Not a guest that refuses the time, or a domain that is gone: those stay as they are.
            away = any(sign in str(e) for sign in ("not responding", "not connected", "not available"))
            if not away or time.monotonic() >= deadline:
                raise
            time.sleep(0.5)


def boot_id(port: int, user: str, command: str = "cat /proc/sys/kernel/random/boot_id") -> str:
    r = ssh_check(port, user, command, "reading the guest boot id", timeout=15)
    if r.returncode != 0 or not r.stdout.strip():
        raise DeskError("cannot read the guest boot id")
    return r.stdout.decode().strip()


def shutdown_inhibitors(port: int, user: str) -> list[str]:
    r = ssh_check(
        port,
        user,
        "busctl --json=short call org.freedesktop.login1 /org/freedesktop/login1 "
        "org.freedesktop.login1.Manager ListInhibitors",
        "reading shutdown inhibitors",
        timeout=15,
    )
    if r.returncode != 0:
        return []
    # a(ssssuu): what, who, why, mode, uid, pid
    return [f"{who}: {why}" for what, who, why, mode, _uid, _pid in json.loads(r.stdout)["data"][0]
            if mode == "block" and "shutdown" in what.split(":")]


def reboot(port: int, spec, timeout: float = 300, command: str | None = None) -> tuple[float, list[str]]:
    """Reboot and return once a new boot is ready, plus whatever was blocking shutdown.

    Apps with unsaved work make gnome-session block shutdown; a user would see a dialog.
    The harness reboots anyway and reports the inhibitors instead. `command` reboots another
    way (`dnf offline reboot -y` into a system upgrade); boots without SSH on the way are waited out.
    """
    user, ready = spec.user, spec.cmd(spec.ready)
    inhibitors = shutdown_inhibitors(port, user) if spec.family == "linux" else []
    before = boot_id(port, user, spec.cmd(spec.boot_id))
    t0 = time.monotonic()
    try:
        # No stdin: a command that asks first (dnf offline reboot without -y) fails at once
        # instead of waiting for an answer while the boot id check below waits for a reboot.
        r = ssh_run(
            port,
            spec.root_user,
            spec.cmd(command or spec.reboot),
            capture=True,
            timeout=30,
            input=b"",
            track_start=spec.family,
        )
        lost(r, port, spec.root_user, "sending the reboot command", allow_disconnect=True)
        if r.returncode not in (0, 255):  # 255: the connection dropped as the guest went down
            raise DeskError(f"reboot refused: {r.stderr.decode(errors='replace').strip()}")
    except subprocess.TimeoutExpired as e:
        # A session can hang as the guest goes down. Only a new ready boot
        # confirms the reboot; otherwise keep the missing answer as evidence.
        send_error = NoConnection(f"SSH did not answer the reboot command within {e.timeout:g}s")
    else:
        send_error = None
    unavailable = send_error
    deadline = t0 + timeout
    while time.monotonic() < deadline:
        time.sleep(2)
        try:
            if boot_id(port, user, spec.cmd(spec.boot_id)) != before:
                break
            unavailable = send_error
        except NoConnection as e:
            if e.reason == "ssh_control_path":
                raise
            unavailable = e
        except DeskError:
            unavailable = send_error
    else:
        if unavailable:
            raise unavailable
        raise DeskError(f"guest did not come back within {timeout:.0f}s")
    wait_ready(port, user, ready, timeout=max(deadline - time.monotonic(), 30))
    return time.monotonic() - t0, inhibitors


def wait_session_gone(port: int, user: str, ready: str, timeout: float = 60) -> None:
    """After restarting the display manager, wait until the old session has actually ended."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = ssh_run(port, user, ready, capture=True, timeout=20)
            _check_socket(result, port)
            if result.returncode != 0:
                return
        except subprocess.TimeoutExpired:
            return  # SSH no longer answering: the session (and machine) is going down
        time.sleep(1)
    raise DeskError(f"old session still running {timeout:.0f}s after relogin")

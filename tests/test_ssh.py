import os
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk import guest
from tests import short_dir


class ControlSockets(unittest.TestCase):
    def setUp(self):
        self.root = short_dir(self)
        self.enterContext(mock.patch.dict(os.environ))
        os.environ.pop("XDG_RUNTIME_DIR", None)
        self.home = self.root / ("a" * 100)
        self.home.mkdir()
        self.enterContext(mock.patch.object(guest, "HOME", self.home))
        self.enterContext(mock.patch.object(guest, "SSH_KEY", self.root / "key"))

    def expanded(self, port=2222, user="tester"):
        # Ask OpenSSH to expand the real options, without connecting or reading host config.
        argv = guest.ssh_argv(port, user)
        result = subprocess.run(
            ["ssh", "-F", "/dev/null", "-G", *argv[1:]],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
        options = dict(
            line.split(" ", 1) for line in result.stdout.splitlines() if " " in line
        )
        path = options.get("controlpath", "none")
        if path == "none":
            self.assertIn(options["controlmaster"], ("no", "false"))
            return None
        self.assertEqual(options["controlmaster"], "auto")
        self.assertLess(len(os.fsencode(path)) + 17, 108)
        self.assertEqual(Path(path).parent.stat().st_mode & 0o777, 0o700)
        return Path(path)

    def test_long_stores_do_not_share_a_master_even_for_the_same_guest(self):
        os.environ["XDG_RUNTIME_DIR"] = str(self.root)
        path = self.expanded()
        self.assertIsNotNone(path)
        self.assertEqual(path, self.expanded())
        self.assertNotEqual(path, self.expanded(port=2223))
        self.assertNotEqual(path, self.expanded(user="other"))
        with mock.patch.object(guest, "HOME", self.home / "other"):
            other = self.expanded()
            self.assertIsNotNone(other)
            self.assertNotEqual(path, other)

    def test_bytes_and_temporary_suffix_count_even_without_a_runtime_directory(self):
        # 107 bytes with the temporary suffix, then 108 with one more ASCII byte.
        name = "ą" * 8 + "x"
        for extra in ("", "x"):
            home = self.root / (name + extra)
            home.mkdir()
            with mock.patch.object(guest, "HOME", home):
                if extra:
                    self.assertIsNone(self.expanded())
                else:
                    self.assertIsNotNone(self.expanded())

    def test_no_safe_path_disables_sharing_for_both_clients(self):
        self.assertIsNone(self.expanded())
        os.environ["XDG_RUNTIME_DIR"] = str(self.home)
        self.assertIsNone(self.expanded())
        os.environ["XDG_RUNTIME_DIR"] = str(self.root)
        directory = self.root / "desk-ssh"
        directory.symlink_to(self.home)
        self.assertIsNone(self.expanded())
        directory.unlink()
        directory.mkdir()
        directory.chmod(0o777)
        self.assertIsNone(self.expanded())
        with mock.patch.object(subprocess, "run") as copy:
            guest.scp(2222, "file", "tester@127.0.0.1:file")
        self.assertIn("ControlPath=none", copy.call_args.args[0])

    def test_real_openssh_path_error_stops_the_first_probe(self):
        # Force the old failure. Even if ssh accepts the path, it cannot contact a server.
        with (
            mock.patch.object(
                guest, "control_path", return_value=str(self.home / "%C")
            ),
            mock.patch.object(
                guest, "_SSH_OPTS", ["-F", "/dev/null", "-o", "ProxyCommand=false"]
            ),
            mock.patch.object(
                guest.time, "sleep", side_effect=AssertionError("retried")
            ),
            self.assertRaisesRegex(
                guest.NoConnection,
                "local SSH control socket: ControlPath too long",
            ),
        ):
            guest.wait_ssh(2222, "tester", timeout=5)

    def test_local_bind_failure_is_not_a_slow_desktop(self):
        failed = subprocess.CompletedProcess(
            [],
            255,
            b"",
            b"unix_listener: cannot bind to path /socket: Permission denied\n",
        )
        with (
            mock.patch.object(guest, "ssh_run", return_value=failed) as run,
            self.assertRaisesRegex(guest.NoConnection, "cannot bind"),
        ):
            guest.wait_ready(2222, "tester", "ready", timeout=1)
        run.assert_called_once()

    def test_bad_socket_after_reboot_is_not_a_missing_guest(self):
        spec = SimpleNamespace(
            user="tester",
            root_user="root",
            family="windows",
            cmd=str,
            boot_id="boot-id",
            ready="ready",
            reboot="restart",
        )
        before = subprocess.CompletedProcess([], 0, b"old", b"")
        dropped = subprocess.CompletedProcess([], 255, b"", b"")
        failed = subprocess.CompletedProcess(
            [], 255, b"", b'unix_listener: path "x" too long for Unix domain socket\n'
        )
        with (
            mock.patch.object(guest, "ssh_run", side_effect=[before, dropped, failed]),
            mock.patch.object(guest.time, "sleep"),
            self.assertRaisesRegex(
                guest.NoConnection, "too long for Unix domain socket"
            ),
        ):
            guest.reboot(2222, spec)

import errno
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from desk import cli, config, guest
from desk.cli import _cpus_arg, _memory_arg, _text_args, explain


class Size(unittest.TestCase):
    def test_memory(self):
        self.assertEqual((_memory_arg("8G"), _memory_arg("1536M")), (8192, 1536))
        for text in ("8", "0G", "8GB", "1.5G", "-1G"):
            with self.subTest(text=text), self.assertRaises(cli.argparse.ArgumentTypeError):
                _memory_arg(text)

    def test_cpus_up_to_the_hosts(self):
        with mock.patch("desk.cli.os.cpu_count", return_value=8):
            self.assertEqual(_cpus_arg("8"), 8)
            for text in ("0", "9", "x", "-2"):
                with self.subTest(text=text), self.assertRaises(cli.argparse.ArgumentTypeError):
                    _cpus_arg(text)


class TextArgs(unittest.TestCase):
    def test_text_starting_with_a_dash_is_text(self):
        self.assertEqual(_text_args(["type", "---"]), ["type", "--", "---"])
        self.assertEqual(_text_args(["-r", "abc", "type", "--shot", "-v"]), ["-r", "abc", "type", "--shot", "--", "-v"])
        self.assertEqual(_text_args(["type", "--settle", "2", "-x"]), ["type", "--settle", "2", "--", "-x"])
        self.assertEqual(_text_args(["set-text", "@e3", "-5"]), ["set-text", "@e3", "--", "-5"])

    def test_everything_else_untouched(self):
        for argv in (["type", "--", "-a"], ["type", "abc"], ["click", "--name", "-x"], ["type", "--anywhere", "-"],
                     ["type", "-"]):
            with self.subTest(argv=argv):
                self.assertEqual(_text_args(argv), argv)


class WaitUntilExec(unittest.TestCase):
    def wait(self, code: int, probe: int = 0):
        run = mock.Mock(ssh_port=1, user="tester")
        answers = [subprocess.CompletedProcess([], c, b"", b"Connection refused" if c == 255 else b"")
                   for c in (code, probe)]
        args = SimpleNamespace(timeout=0, root=False, until_exec="test -f /tmp/x")
        with mock.patch("desk.cli.runs.spec_for"), mock.patch("desk.cli.guest.command", return_value="x"), \
                mock.patch("desk.cli.guest.ssh_run", side_effect=answers):
            cli._wait_exec(run, args)

    def test_a_guest_that_never_answered_is_not_a_failed_check(self):
        with self.assertRaisesRegex(guest.NoConnection, "Connection refused"):
            self.wait(255, probe=255)

    def test_a_command_that_kept_failing_is(self):
        for code in (1, 255):  # 255 too when the guest answers otherwise: the program's own
            with self.subTest(code=code), self.assertRaises(SystemExit) as e:
                self.wait(code)
            self.assertEqual(e.exception.code, 1)


class Exec(unittest.TestCase):
    def exec(self, code: int, probe: int = 0) -> int:
        run = mock.Mock(ssh_port=1, user="tester")
        answers = [subprocess.CompletedProcess([], c, b"", b"Connection refused" if c == 255 else b"")
                   for c in (code, probe)]
        args = SimpleNamespace(run=None, timeout=None, command=["--", "true"], agent=False, root=False, gui=False,
                               wait=False, env=None)
        with mock.patch("desk.cli.runs.resolve", return_value=run), mock.patch("desk.cli.runs.spec_for"), \
                mock.patch("desk.cli.guest.command", return_value="x"), \
                mock.patch("desk.cli.guest.ssh_run", side_effect=answers), self.assertRaises(SystemExit) as e:
            cli.cmd_exec(args)
        return e.exception.code

    def test_a_guest_that_does_not_answer_is_desks_failure(self):
        with self.assertRaisesRegex(guest.NoConnection, "exec 'true': no SSH connection.*Connection refused"):
            self.exec(255, probe=255)

    def test_the_commands_own_code_goes_through(self):
        self.assertEqual(self.exec(255), 255)
        self.assertEqual(self.exec(3), 3)

    def test_a_code_that_does_not_fit_an_exit_status_is_said_and_fails(self):
        # Windows' codes: PowerShell's for a missing -File would otherwise end as 0, a success.
        for code, said in ((-196608, "0xFFFD0000"), (3221225781, "0xC0000135")):
            with self.subTest(code=code), mock.patch("sys.stderr") as err:
                self.assertEqual(cli._exit_status(code), 1)
            self.assertIn(f"exit code {code} ({said}) does not fit", "".join(c.args[0] for c in err.write.call_args_list))
        self.assertEqual(cli._exit_status(255), 255)


class ScenarioFrom(unittest.TestCase):
    def test_from_0_is_refused_not_a_fresh_run(self):
        args = SimpleNamespace(file="a.toml", action="run", from_step=0, run=None, image=None, keep=False,
                               all=False, repeat=None)
        data = {"image": "a", "step": [{}]}
        with mock.patch("desk.cli.runs.resolve", return_value=mock.Mock(image="a")), \
                mock.patch("desk.scenario.load", return_value=data), \
                mock.patch("desk.scenario.load_image", return_value=mock.Mock()) as image, \
                mock.patch("desk.scenario.run_scenario") as fresh, \
                self.assertRaisesRegex(cli.DeskError, "--from 0"):
            image.return_value.name = "a"
            cli.cmd_scenario(args)
        fresh.assert_not_called()

    def test_all_takes_no_image_or_from(self):
        for extra in ({"image": "b", "from_step": None}, {"image": None, "from_step": 2}):
            args = SimpleNamespace(file="a.toml", action="run", run=None, keep=False, no_build=False, all=True,
                                   repeat=None, **extra)
            with self.subTest(extra=extra), mock.patch("desk.scenario.run_all") as every, \
                    self.assertRaisesRegex(cli.DeskError, "--all .* takes no --image or --from"):
                cli.cmd_scenario(args)
            every.assert_not_called()

    def repeat(self, **given):
        args = SimpleNamespace(**{"file": "a.toml", "action": "run", "run": None, "image": None, "keep": False,
                                  "no_build": False, "all": False, "from_step": None, "repeat": 3, **given})
        with mock.patch("desk.scenario.run_repeat", return_value=1) as many, \
                mock.patch("desk.scenario.run_scenario") as one, mock.patch("desk.scenario.run_all") as every, \
                self.assertRaises(SystemExit) as left:
            cli.cmd_scenario(args)
        one.assert_not_called()
        every.assert_not_called()
        return many, left.exception.code

    def test_repeat_runs_the_file_that_many_times_and_exits_with_its_code(self):
        many, code = self.repeat(image="b")
        many.assert_called_once_with(Path("a.toml"), 3, image="b", no_build=False)
        self.assertEqual(code, 1)
        self.assertEqual(cli.build_parser().parse_args(["scenario", "run", "a.toml", "--repeat", "3"]).repeat, 3)
        self.assertIsNone(cli.build_parser().parse_args(["scenario", "run", "a.toml"]).repeat)

    def test_repeat_takes_two_or_more_and_no_keep_all_or_from(self):
        for change, said in (({"repeat": 1}, "2 or more"), ({"repeat": 0}, "2 or more"), ({"repeat": -3}, "2 or more"),
                             ({"keep": True}, "no --keep: the runs would all be left running"),
                             ({"all": True}, "no --all: .*one image"),
                             ({"from_step": 2}, "no --from: .*one existing run")):
            args = SimpleNamespace(**{"file": "a.toml", "action": "run", "run": None, "image": None, "keep": False,
                                      "no_build": False, "all": False, "from_step": None, "repeat": 3, **change})
            with self.subTest(change=change), mock.patch("desk.scenario.run_repeat") as many, \
                    mock.patch("desk.scenario.run_scenario") as one, self.assertRaisesRegex(cli.DeskError, said):
                cli.cmd_scenario(args)
            many.assert_not_called()
            one.assert_not_called()


class Failures(unittest.TestCase):
    def test_what_desk_relies_on_gets_one_line(self):
        self.assertEqual(explain(subprocess.CalledProcessError(1, ["qemu-img", "create"], stderr=b"No space left\n")),
                         "qemu-img failed (exit 1): No space left")
        self.assertEqual(explain(subprocess.TimeoutExpired(["ssh", "-p", "1"], 60)),
                         "the guest did not answer over SSH within 60s")
        self.assertIn("guestfish is not installed", explain(FileNotFoundError(errno.ENOENT, "No such file", "guestfish")))
        self.assertEqual(explain(FileNotFoundError(errno.ENOENT, "No such file or directory", "/tmp/x.rpm")),
                         "No such file or directory: /tmp/x.rpm")
        self.assertIn("no space left", explain(OSError(errno.ENOSPC, "No space left on device")))
        self.assertIsNone(explain(KeyError("a bug")))

    def run_main(self, error: BaseException) -> int:
        def fail(_args):
            raise error
        parser = mock.Mock()
        parser.parse_args.return_value = mock.Mock(func=fail)
        with mock.patch("desk.cli.build_parser", return_value=parser), mock.patch("sys.stderr"), \
                self.assertRaises(SystemExit) as stopped:
            cli.main(["ls"])
        return stopped.exception.code

    def test_exit_1_is_kept_for_a_failed_check(self):
        self.assertEqual(self.run_main(subprocess.CalledProcessError(1, ["cp"])), 2)
        self.assertEqual(self.run_main(KeyError("a bug")), 2)
        self.assertEqual(self.run_main(KeyboardInterrupt()), 130)
        # What a command decides itself goes through: a failed scenario, a guest command's code.
        self.assertEqual(self.run_main(SystemExit(1)), 1)
        self.assertEqual(self.run_main(SystemExit(124)), 124)


class Down(unittest.TestCase):
    def test_a_run_whose_vm_is_gone_is_reported_before_its_files_go(self):
        import json
        import tempfile
        import time
        from pathlib import Path

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            (run_dir / "shots").mkdir(parents=True)
            (run_dir / "shots" / "0001.png").write_bytes(b"png")
            (run_dir / "log.jsonl").write_text(json.dumps({"t": time.time(), "shot": str(run_dir / "shots" / "0001.png")})
                                               + "\n")
            run = mock.Mock(id="gone", dir=run_dir, image="fedora-44-gnome", created=time.time() - 60, ready=0.0, usbvfiod={},
                             vnc_dir="")
            run.live_domain.return_value = None  # QEMU ended under it
            args = SimpleNamespace(id=None, run=None, all=False, keep=False, diff=False, no_report=False, recovered=False)
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"), \
                    mock.patch("desk.cli.runs.resolve", return_value=run), mock.patch("sys.stdout"):
                cli.cmd_down(args)
            md = (Path(tmp) / "reports" / "gone" / "report.md").read_text()
            self.assertFalse(run_dir.exists())
        self.assertIn("the VM was not running", md)
        self.assertIn("shots/0001.png", md)


class Observer(unittest.TestCase):
    """desk ls --json and desk shot --peek, for programs that watch runs without using them."""

    def setUp(self):
        import tempfile

        from desk import runs

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.domains = {}
        self.connection = mock.Mock(listAllDomains=lambda flags: self.domains.values())
        for target, value in (("desk.runs.RUNS", self.home / "runs"), ("desk.runs.HOME", self.home),
                              ("desk.evidence.REPORTS", self.home / "reports"),
                              ("desk.virt._conn", None),
                              ("desk.virt.libvirt.open", lambda uri: self.connection),
                              ("desk.runs.lookup", self.domains.get)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.runs = runs

    def make_run(self, run_id: str, idle_hours: float = 0, running: bool = True, **fields):
        import time

        then = time.time() - idle_hours * 3600
        run = self.runs.Run(id=run_id, image="fedora-44-gnome", domain=f"desk-{run_id}", ssh_port=1, user="tester",
                            created=then, last_used=then, **fields)
        run.dir.mkdir(parents=True)
        run.save()
        if running:
            self.domains[run.domain] = mock.Mock(isActive=lambda: True,
                                                 XMLDesc=lambda flags: str(run.dir / "disk.qcow2"))
            self.domains[run.domain].name.return_value = run.domain
        return run

    def ls(self, *options, sizes=((1024, 768),)) -> list:
        import io
        import json

        out = io.StringIO()
        looked = {"side_effect": sizes} if isinstance(sizes, Exception) else {"return_value": list(sizes)}
        with (
            mock.patch("sys.stdout", out),
            mock.patch("desk.display.screen_sizes", **looked) as screens,
        ):
            cli.main(["ls", "--json", *options])
        if "--no-screens" in options:
            screens.assert_not_called()
        return json.loads(out.getvalue())

    def test_no_runs_is_an_empty_list(self):
        self.assertEqual(self.ls(), [])
        self.assertEqual(self.ls("--no-screens"), [])
        self.assertEqual(self.connection.close.call_count, 2)

    @mock.patch("desk.runs.time.time", return_value=10000)
    def test_no_screens_keeps_the_run_details_without_activity(self, _now):
        a = self.make_run(
            "a", idle_hours=2, owner="session-1", label="work", displays=2, holder=1
        )
        b = self.make_run("b", running=False, idle_hours=1, owner="session-2")
        # A stopped run from the same warm image has the same domain name but a different disk.
        b.domain = a.domain
        b.save()
        with mock.patch("desk.runs.holder_alive", return_value=True):
            full = self.ls(sizes=((1024, 768), (800, 600)))
            with mock.patch("desk.display._head_png") as shot:
                light = self.ls("--no-screens")
        shot.assert_not_called()
        self.assertEqual(full[0].pop("screens"), [[1024, 768], [800, 600]])
        self.assertIsNone(full[1].pop("screens"))
        self.assertEqual(light, full)
        self.assertEqual([r["state"] for r in light], ["running", "stopped"])
        self.assertEqual([r["idle_seconds"] for r in light], [7200, 3600])
        self.assertEqual(light[0]["monitors"], 2)
        self.assertTrue(light[0]["agent_alive"])
        for run in (a, b):
            self.assertEqual(self.runs.load(run.id).last_used, run.last_used)
            self.assertFalse((run.dir / "log.jsonl").exists())

    def test_failed_inventory_is_neither_empty_nor_stopped(self):
        import io

        import libvirt

        def fails(options):
            with (
                mock.patch("sys.stdout", new_callable=io.StringIO) as out,
                mock.patch("sys.stderr"),
                self.assertRaises(SystemExit) as stopped,
            ):
                cli.main(["ls", "--json", *options])
            self.assertEqual(stopped.exception.code, 2)
            self.assertEqual(out.getvalue(), "")

        with mock.patch(
            "desk.virt.libvirt.open", side_effect=libvirt.libvirtError("offline")
        ):
            fails([])
            fails(["--no-screens"])
        run = self.make_run("a")
        dom = self.domains[run.domain]
        dom.XMLDesc = mock.Mock(side_effect=libvirt.libvirtError("lost connection"))
        fails(["--no-screens"])
        self.connection.close.assert_called_once_with()
        gone = libvirt.libvirtError("gone")
        gone.get_error_code = lambda: libvirt.VIR_ERR_NO_DOMAIN
        dom.XMLDesc.side_effect = gone
        self.assertEqual(self.ls("--no-screens")[0]["state"], "stopped")

    def test_each_run_with_what_a_watcher_needs(self):
        active = self.make_run("a", owner="session-1", label="claude @ work", holder=1, displays=1)
        stopped = self.make_run("b", running=False)
        with mock.patch("desk.runs.holder_alive", return_value=False):
            a, b = self.ls()
        self.assertEqual(a, {"id": "a", "created": active.created, "image": "fedora-44-gnome",
                             "state": "running", "usbvfiod_ended": False, "needs_recovery": False,
                             "idle_seconds": 0, "label": "claude @ work", "owner": "session-1", "agent_alive": False,
                             "monitors": 1, "screens": [[1024, 768]], "dir": str(self.home / "runs" / "a")})
        # Its domain gone: listed, not looked at.
        self.assertEqual(b["created"], stopped.created)
        self.assertEqual((b["state"], b["screens"], b["owner"], b["label"], b["agent_alive"]),
                         ("stopped", None, None, None, None))

    def test_screens_that_could_not_be_looked_at_are_null_not_guessed(self):
        import libvirt

        self.make_run("a")
        self.assertIsNone(self.ls(sizes=libvirt.libvirtError("Domain not found"))[0]["screens"])

    def test_only_a_named_stopped_unused_recovery_can_be_deleted(self):
        run = self.make_run("held")
        (run.dir / ".observation-recovery").touch()
        self.make_run("plain", running=False)
        for args in (["--all"], [], ["held"], ["plain"], ["held", "--keep"]):
            with (
                self.subTest(args=args),
                self.assertRaisesRegex(config.DeskError, "recovered"),
            ):
                cli.cmd_down(cli.build_parser().parse_args(["down", "--recovered", *args]))
        self.assertTrue(run.dir.exists())
        self.assertFalse(self.ls()[0]["needs_recovery"])
        self.domains.clear()
        self.assertTrue(self.ls()[0]["needs_recovery"])
        args = cli.build_parser().parse_args(["down", "held", "--recovered"])
        with run.exclusive() as free, self.assertRaisesRegex(config.DeskError, "in use"):
            self.assertTrue(free)
            cli.cmd_down(args)
        with mock.patch("desk.runs.conn", side_effect=config.DeskError("no connection")), \
                self.assertRaisesRegex(config.DeskError, "no connection"):
            cli.cmd_down(args)
        self.assertTrue(run.dir.exists())
        with mock.patch("sys.stdout"):
            cli.cmd_down(args)
        self.assertEqual([r["id"] for r in self.ls()], ["plain"])

    def test_peeking_is_no_activity(self):
        import json
        import struct

        run = self.make_run("old", idle_hours=3)
        png = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 800, 600)
        out = self.home / "peek.png"
        args = SimpleNamespace(run="old", peek=True, output=str(out), settle=0, region=None, window=None, zoom=1,
                               label=None)
        with mock.patch("desk.display.screenshot", return_value=png), mock.patch("sys.stdout"):
            cli.cmd_shot(args)
            self.ls()
        self.assertEqual(out.read_bytes(), png)
        self.assertEqual(json.loads((run.dir / "run.json").read_text())["last_used"], run.last_used)
        self.assertEqual(json.loads((run.dir / "run.json").read_text())["shots"], 0)
        self.assertFalse((run.dir / "log.jsonl").exists())
        self.assertFalse(run.in_use())
        with mock.patch("desk.evidence.collect", return_value=self.home / "reports" / "old"):
            removed = self.runs.gc_idle(verbose=False)
        self.assertEqual(len(removed), 1)
        self.assertFalse(run.dir.exists())

    def test_peeking_needs_a_file_of_its_own(self):
        args = SimpleNamespace(run="old", peek=True, output=None)
        with self.assertRaisesRegex(config.DeskError, "--peek writes only where -o says"):
            cli.cmd_shot(args)


class Copy(unittest.TestCase):
    def copy(self, rc: int, family: str = "linux"):
        run = mock.Mock(ssh_port=1, user="tester")
        args = SimpleNamespace(run=None, root=False, local="a.rpm", remote="/tmp/", timeout=600)
        with mock.patch("desk.cli.runs.resolve", return_value=run), \
                mock.patch("desk.cli.runs.spec_for", return_value=SimpleNamespace(family=family)), \
                mock.patch("desk.cli.guest.scp", return_value=rc), mock.patch("sys.stderr"):
            cli._copy(args, push=True)

    def test_a_failed_copy_is_desks_failure_not_a_failed_check(self):
        with self.assertRaisesRegex(cli.DeskError, r"copying failed \(scp exit 1\); its folder may not exist, or.*--root"):
            self.copy(1)

    def test_the_timeline_has_the_exit_code_of_desk(self):
        run = mock.Mock(ssh_port=1, user="tester")
        args = SimpleNamespace(run=None, root=False, local="a.rpm", remote="/tmp/", timeout=600)
        with mock.patch("desk.cli.runs.resolve", return_value=run), mock.patch("desk.cli.runs.spec_for"), \
                mock.patch("desk.cli.guest.scp", return_value=1), self.assertRaises(cli.DeskError):
            cli._copy(args, push=True)
        run.log_event.assert_called_once_with(rc=2)

    def test_windows_is_not_told_of_root(self):
        # tester is an administrator there, and --root changes nothing.
        with self.assertRaises(cli.DeskError) as e:
            self.copy(1, family="windows")
        self.assertEqual(str(e.exception), "copying failed (scp exit 1); its folder may not exist")

    def test_running_out_of_time_is_124(self):
        with self.assertRaises(SystemExit) as e:
            self.copy(124)
        self.assertEqual(e.exception.code, 124)


class ImageCommands(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile
        from pathlib import Path

        self.images = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.images)
        patch = mock.patch("desk.config.IMAGES", self.images)
        patch.start()
        self.addCleanup(patch.stop)

    def desk(self, *argv: str) -> tuple[int, str, str]:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def test_add_show_set_rm(self):
        code, out, _ = self.desk("image", "add", "fedora-44", "gnome", "--addon", "cockpit", "--memory", "6G")
        self.assertEqual(code, 0)
        self.assertIn("added fedora-44-gnome, whose install fedora-44-gnome-cockpit runs on", out)
        self.assertIn("desk maintain --only fedora-44-gnome-cockpit", out)
        code, out, _ = self.desk("image", "show", "fedora-44-gnome-cockpit")
        self.assertIn("memory_mib = 6144\n", out)
        self.assertIn("provision = [shared/desktop.sh, desktops/gnome/provision.sh, addons/cockpit/provision.sh]\n", out)
        self.assertIn('agent_wrapper = ["/usr/local/libexec/desk-ga-run"]\n', out)
        self.assertIn('base = "fedora-44-gnome"\n', out)
        self.assertEqual(self.desk("image", "set", "fedora-44-gnome", "--disk", "60G")[0], 0)
        code, _, err = self.desk("image", "set", "fedora-44-gnome-cockpit", "--disk", "60G")
        self.assertEqual(code, 2)
        self.assertIn("set disk_gb there", err)
        self.assertEqual(self.desk("image", "set", "fedora-44-gnome")[0], 2)
        code, out, _ = self.desk("image", "rm", "fedora-44-gnome-cockpit")
        self.assertEqual(code, 0)
        warm = config.WARM / "fedora-44-gnome-cockpit"
        self.assertIn(f"its builds stay until deleted by hand ({warm}, {warm}.YYYYmmdd-HHMMSS)\n", out)
        self.assertEqual(sorted(p.name for p in self.images.iterdir()), ["fedora-44-gnome.toml"])
        code, out, _ = self.desk("image", "rm", "fedora-44-gnome")
        base, warm = config.BASE / "fedora-44-gnome", config.WARM / "fedora-44-gnome"
        self.assertIn(f"({base}, {base}.YYYYmmdd-HHMMSS, {warm}, {warm}.YYYYmmdd-HHMMSS)\n", out)
        # A variant whose file is broken has warm builds only all the same.
        self.assertEqual(self.desk("image", "add", "fedora-44", "gnome", "--addon", "cockpit")[0], 0)
        (self.images / "fedora-44-gnome-cockpit.toml").write_text("distro = \n")
        code, out, _ = self.desk("image", "rm", "fedora-44-gnome-cockpit")
        warm = config.WARM / "fedora-44-gnome-cockpit"
        self.assertIn(f"({warm}, {warm}.YYYYmmdd-HHMMSS)\n", out)

    def derive(self, name: str = "xlu", source: str = "windows-11"):
        """A derived image whose build is under a base of its own."""
        import shutil
        import tempfile
        from pathlib import Path

        self.assertEqual(self.desk("image", "add", source)[0], 0)
        (self.images / f"{name}.toml").write_text(f'derived_from = "{source}"\n')
        home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, home)
        for target in ("desk.cli.BASE", "desk.config.BASE"):
            patch = mock.patch(target, home / "base")
            patch.start()
            self.addCleanup(patch.stop)
        for target in ("desk.cli.WARM", "desk.config.WARM"):
            patch = mock.patch(target, home / "warm")
            patch.start()
            self.addCleanup(patch.stop)
        return home

    def test_a_derived_image_is_listed_with_where_it_comes_from_shown_and_removed(self):
        import json
        import time

        home = self.derive()
        build = home / "base" / "xlu.20261001-030000"
        build.mkdir(parents=True)
        (build / "domain.xml").write_text("<domain/>")
        (build / "meta.json").write_text(json.dumps({"created": time.time(), "source_run": "xlu-run",
                                                     "expires": time.time() + 5 * 86400}))
        (home / "base" / "xlu").symlink_to(build.name)
        code, out, _ = self.desk("image", "list")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"(?m)^xlu +base +\d{4}-\d\d-\d\d +- +derived from windows-11 \(run xlu-run\); "
                              r"licence ends in 5 days$")
        self.assertNotRegex(out, r"builds without a definition")
        code, out, _ = self.desk("image", "show", "xlu")
        self.assertEqual(code, 0)
        self.assertIn(f"# {self.images / 'xlu.toml'}: derived from windows-11, a disk saved from a run", out)
        self.assertIn('derived_from = "windows-11"\n', out)
        self.assertIn("family = \"windows\"\n", out)
        # Its source goes first: a run of xlu needs its definition, which is said.
        code, out, _ = self.desk("image", "rm", "windows-11")
        self.assertEqual(code, 0)
        self.assertIn("xlu derived from windows-11: a run of it takes its settings from that definition, so define it "
                      "again before one starts (desk image add windows-11)", out)
        code, out, _ = self.desk("image", "rm", "xlu")
        self.assertEqual(code, 0)
        base = home / "base" / "xlu"
        self.assertIn(f"removed xlu; its builds stay until deleted by hand ({base}, {base}.YYYYmmdd-HHMMSS)\n", out)
        self.assertEqual(list(self.images.iterdir()), [])
        # The builds are left without a definition, as for any image.
        code, out, _ = self.desk("image", "list")
        self.assertRegex(out, r"(?m)^xlu +- +- +- +builds without a definition: delete them by hand$")

    def test_a_derived_image_is_not_changed_built_or_warmed(self):
        self.derive()
        code, _, err = self.desk("image", "set", "xlu", "--memory", "8G")
        self.assertEqual(code, 2)
        self.assertIn("xlu is derived from windows-11 and has its settings", err)
        with mock.patch("desk.cli.images.build") as build, mock.patch("desk.cli.images.warm") as warm, \
                mock.patch("desk.cli.runs.image_lock") as lock:
            for command in ("build", "warm"):
                code, _, err = self.desk("image", command, "xlu", "--force")
                self.assertEqual(code, 2)
                self.assertIn(f"xlu is derived from windows-11: its disk was saved from a run, so desk image {command} "
                              "does not apply to it (desk image save makes a new one from a run", err)
        build.assert_not_called()
        warm.assert_not_called()
        lock.assert_not_called()

    def test_save_takes_the_run_down_once_the_image_is_saved(self):
        order = []
        run = mock.Mock(id="r1")
        with mock.patch("desk.cli.runs.resolve", return_value=run) as resolve, \
                mock.patch("desk.derive.save", side_effect=lambda name, r: order.append(("save", name, r))), \
                mock.patch("desk.cli._down", side_effect=lambda r: order.append(("down", r))):
            code, _, _ = self.desk("image", "save", "xlu", "r1")
            self.assertEqual(code, 0)
            self.assertEqual(order, [("save", "xlu", run), ("down", run)])
            resolve.assert_called_once_with("r1")
        # A save that failed leaves the run as it is, for another try.
        order.clear()
        with mock.patch("desk.cli.runs.resolve", return_value=run), \
                mock.patch("desk.derive.save", side_effect=cli.DeskError("qemu-img failed: no space")), \
                mock.patch("desk.cli._down", side_effect=lambda r: order.append(("down", r))):
            code, _, err = self.desk("image", "save", "xlu", "r1")
        self.assertEqual((code, order), (2, []))
        self.assertIn("qemu-img failed: no space", err)

    def test_save_refuses_a_name_before_the_run_is_looked_at(self):
        self.assertEqual(self.desk("image", "add", "windows-11")[0], 0)
        with mock.patch("desk.cli.runs.resolve") as resolve, mock.patch("desk.derive.save") as save:
            for name, said in (("windows-11", "windows-11 is defined already"), ("Bad Name", "image names are"),
                               ("arch-gnome", "is the name of an image that blocks make")):
                with self.subTest(name=name):
                    code, _, err = self.desk("image", "save", name, "r1")
                    self.assertEqual(code, 2)
                    self.assertIn(said, err)
        resolve.assert_not_called()
        save.assert_not_called()

    def test_save_of_a_run_that_does_not_exist(self):
        code, _, err = self.desk("image", "save", "xlu", "nosuch")
        self.assertEqual(code, 2)
        self.assertIn("no run 'nosuch'", err)

    def test_the_run_is_held_while_it_is_saved_so_that_idle_gc_leaves_it(self):
        import tempfile
        from pathlib import Path

        from desk import runs

        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.runs.RUNS", Path(tmp)):
            run = runs.Run(id="r1", image="windows-11", domain="desk-r1", ssh_port=1, user="tester", created=1.0,
                           last_used=1.0)
            run.dir.mkdir()
            run.save()
            seen = []
            with mock.patch("desk.derive.save", side_effect=lambda name, r: seen.append(r.in_use())), \
                    mock.patch("desk.cli._down"):
                self.assertEqual(self.desk("image", "save", "xlu", "r1")[0], 0)
        self.assertEqual(seen, [True])

    def test_a_broken_definition_hides_no_other(self):
        self.assertEqual(self.desk("image", "add", "arch", "gnome")[0], 0)
        (self.images / "fedora-44-twm.toml").write_text('distro = "fedora-44"\ndesktop = "twm"\n')
        (self.images / "fedora-44-gnome.toml").write_text('distro = "fedora-44"\ndesktop = 5\n')
        code, out, _ = self.desk("image", "list")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"arch-gnome +- ")
        self.assertRegex(out, r"fedora-44-twm +- .*broken definition: fedora-44 needs one of the desktops gnome")
        self.assertRegex(out, r"fedora-44-gnome +- .*broken definition: .*desktop is the name of a block")

    def test_shot_of_an_install_is_of_that_image(self):
        import shutil
        import tempfile

        self.assertEqual(self.desk("image", "add", "fedora-44", "gnome")[0], 0)
        doms = [mock.Mock(**{"name.return_value": n, "isActive.return_value": True})
                for n in ("desk-install-fedora-44-gnome-xx-20261025-030135",
                          "desk-install-fedora-44-gnome-20261025-024826")]
        logs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, logs)
        libvirt = mock.Mock(**{"listAllDomains.return_value": doms})
        with mock.patch("desk.virt.lookup", return_value=None), mock.patch("desk.virt.conn", return_value=libvirt), \
                mock.patch("desk.cli.display.screenshot", return_value=b"png") as shot, \
                mock.patch("desk.images.LOGS", logs):
            self.assertEqual(self.desk("image", "shot", "fedora-44-gnome")[0], 0)
            shot.assert_called_once_with(doms[1])
            libvirt.listAllDomains.return_value = doms[:1]
            code, _, err = self.desk("image", "shot", "fedora-44-gnome")
            self.assertEqual(code, 2)
            self.assertIn("no install of fedora-44-gnome is running", err)

    def test_what_blocks_do_not_make_is_refused(self):
        code, _, err = self.desk("image", "add", "windows-11", "gnome")
        self.assertEqual(code, 2)
        self.assertIn("windows-11 comes with its desktop", err)
        code, _, err = self.desk("up", "arch-gnome")
        self.assertEqual(code, 2)
        self.assertIn("define it with: desk image add arch gnome", err)

    def test_blocks(self):
        code, out, _ = self.desk("image", "blocks")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"distros\n(  .*\n)*  arch +Arch Linux.*\(desktops: gnome, kde\b")
        # A distro with versions once, its versions below it, with their desktops where they differ.
        self.assertRegex(out, r"\n  fedora +Fedora, installed over the network with a kickstart\.\n"
                              r"    fedora-44 +desktops: gnome, kde, xfce, cinnamon\n    fedora-45 +desktops: gnome\n")
        self.assertRegex(out, r"\n  debian +Debian: .*\(desktops: gnome, kde\b.*\)\n    debian-13\n")
        self.assertRegex(out, r"\n  windows +Windows 11 Enterprise evaluation .*windows-11 is 26H2.*"
                              r"windows-11\.25h2 is 25H2.*\n    windows-11\n    windows-11\.25h2\n")
        self.assertNotRegex(out, r"\n  fedora-44 ")
        self.assertRegex(out, r"addons\n(  .*\n)*  cockpit +Cockpit.*\(distros: fedora-44, fedora-45\)")
        own = config.CONFIG_DIR / "addons" / "my-lang"
        own.mkdir(parents=True)
        self.addCleanup(own.rmdir)
        (own / "block.toml").touch()
        self.addCleanup((own / "block.toml").unlink)
        code, out, _ = self.desk("image", "blocks")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"  cockpit +Cockpit")
        self.assertRegex(out, r"  my-lang +refused: .*my-lang: the name of a desktop or an addon has no '-'")
        (own.parent / "xx").mkdir()
        self.addCleanup((own.parent / "xx").rmdir)
        (own.parent / "xx" / "block.toml").write_text("distros = \n")
        self.addCleanup((own.parent / "xx" / "block.toml").unlink)
        code, out, _ = self.desk("image", "blocks")
        self.assertEqual(code, 0)
        self.assertRegex(out, r"  xx +broken: .*block.toml: not valid TOML")
        desktop = config.CONFIG_DIR / "desktops" / "yy"
        desktop.mkdir(parents=True)
        self.addCleanup(desktop.rmdir)
        (desktop / "block.toml").write_text("ready = \n")
        self.addCleanup((desktop / "block.toml").unlink)
        code, out, _ = self.desk("image", "blocks")
        self.assertRegex(out, r"desktops\n(  .*\n)*  yy +broken: .*block.toml: not valid TOML")
        # A distro with versions refused (defined twice): once.
        twin = config.CONFIG_DIR / "distros" / "fedora"
        twin.mkdir(parents=True)
        self.addCleanup(twin.rmdir)
        (twin / "block.toml").write_text("[versions.44]\n")
        self.addCleanup((twin / "block.toml").unlink)
        code, out, _ = self.desk("image", "blocks")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("refused: distro 'fedora' is defined twice"), 1, out)
        self.assertNotRegex(out, r"\n    fedora-4")

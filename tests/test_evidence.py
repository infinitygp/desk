import errno
import os
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import libvirt

from desk.config import DeskError
from desk.evidence import (
    format_changes,
    guest_problems,
    local_dnf_times,
    parse_virt_diff,
    unit_failures,
)

# Trimmed real virt-diff output (Fedora guest, warm image vs run overlay).
SAMPLE = """\
+ d 0755         12 /etc/desktest
+ - 0644          3 /etc/desktest/a.conf
- d 0755       4490 /etc
+ d 0755       4506 /etc
# changed: st_size
= - 0644          0 /etc/.updated
@@ -0,0 +1,4 @@
+# This file was created by systemd-update-done.
@@ End of diff @@
- - 0644        120 /etc/hosts
+ - 0644        140 /etc/hosts
- - 0644         50 /etc/removed.conf
+ d 0755          0 /var/lib/dnf
+ - 0644       1000 /var/log/dnf5.log
+ - 0644         10 /home/tester/.cache/x
+ - 0755      99000 /usr/bin/htop
"""


class ParseVirtDiff(unittest.TestCase):
    def test_buckets_and_noise(self):
        ch = parse_virt_diff(SAMPLE)
        self.assertEqual(ch.added, ["/etc/desktest/", "/etc/desktest/a.conf", "/usr/bin/htop"])
        self.assertEqual(ch.changed, ["/etc/hosts"])
        self.assertEqual(ch.removed, ["/etc/removed.conf"])
        # /etc/.updated, /var/lib/dnf, /var/log/..., ~/.cache are routine
        self.assertEqual(ch.hidden, 4)

    def test_all_paths(self):
        ch = parse_virt_diff(SAMPLE, all_paths=True)
        self.assertIn("/var/log/dnf5.log", ch.added)
        self.assertIn("/etc/.updated", ch.changed)
        self.assertNotIn("/etc", ch.changed, "a directory whose listing changed is not a change by itself")

    def test_format(self):
        out = format_changes(parse_virt_diff(SAMPLE)).splitlines()
        self.assertIn("+ /usr/bin/htop", out)
        self.assertIn("~ /etc/hosts", out)
        self.assertIn("- /etc/removed.conf", out)
        self.assertTrue(out[-1].startswith("3 added, 1 changed, 1 removed; 4 routine paths hidden"))


class WindowsNoise(unittest.TestCase):
    def test_routine_windows_paths_hidden(self):
        sample = "\n".join([
            "+ - 0644         10 /DeskTest/hello.txt",
            "+ - 0644         10 /Windows/Prefetch/SVCHOST.EXE-09F4AEA4.pf",
            "+ - 0644         10 /Windows/System32/config/SECURITY.LOG1",
            "+ - 0644         10 /Users/tester/AppData/Local/Microsoft/OneDrive/logs/x.aodl",
            "+ - 0644         10 /Windows/System32/config/SOFTWARE",
        ])
        ch = parse_virt_diff(sample)
        self.assertEqual(ch.added, ["/DeskTest/hello.txt", "/Windows/System32/config/SOFTWARE"])
        self.assertEqual(ch.hidden, 3)


class GuestProblems(unittest.TestCase):
    RUN = SimpleNamespace(image="fedora-44-gnome", ssh_port=1, since=0.0, clock_offset=0.0,
                          dir=Path("/nonexistent"))

    def collect(self, returncode: int, stdout: bytes, stderr: bytes = b"") -> dict:
        answer = subprocess.CompletedProcess([], returncode, stdout, stderr)
        with mock.patch("desk.evidence.guest.ssh_run", return_value=answer):
            return guest_problems(self.RUN)

    def test_sections(self):
        self.assertEqual(self.collect(0, b"=== failed\n=== journal\nline one\nline two\n"),
                         {"failed": "", "journal": "line one\nline two"})

    def test_a_lost_connection_is_not_a_clean_guest(self):
        with self.assertRaisesRegex(DeskError, "no SSH connection.*Connection refused"):
            self.collect(255, b"", b"ssh: connect to host 127.0.0.1 port 1: Connection refused")
        # Cut off half way: what came through would read as "nothing else was wrong".
        with self.assertRaisesRegex(DeskError, "no SSH connection"):
            self.collect(255, b"=== failed\n")

    def test_no_output_is_not_a_clean_guest(self):
        with self.assertRaisesRegex(DeskError, "gave nothing.*bash: not found"):
            self.collect(127, b"", b"bash: not found")


if __name__ == "__main__":
    unittest.main()


class ScenarioAttempts(unittest.TestCase):
    def setUp(self):
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = mock.Mock(id="r1", dir=self.root, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
        self.run.live_domain.return_value = None
        self.events = []
        self.run.log_event.side_effect = lambda **ev: self.events.append({"t": 100.0, **ev})

    def start(self, steps, first=1, file="a.toml", **setup):
        from desk import scenario

        self.attempt = scenario._start_attempt(self.run, self.root / file, {"step": steps, **setup}, first=first)
        return self.attempt

    def step(self, i, ok=True, attempt=None):
        result = {"skipped": "only on kde"} if ok is None else {"ok": ok, "detail": "", "seconds": 1.0}
        self.run.log_event(step=i, action="check", attempt=attempt or self.attempt, **result)

    def report(self):
        import json

        from desk import evidence

        (self.root / "log.jsonl").write_text("".join(json.dumps(ev) + "\n" for ev in self.events))
        with mock.patch.object(evidence, "REPORTS", self.root / "reports"):
            out = evidence.collect(self.run)
            self.summary = json.loads((out / "summary.json").read_text())
            return (out / "report.md").read_text()

    def execute(self, steps, code, *options, finish_error=None):
        from desk import cli, scenario

        path = self.root / "check.toml"
        path.write_text('image = "fedora-44-gnome"\nimages = ["arch-gnome"]\n' + steps)
        with (
            mock.patch.object(scenario.runs, "up", return_value=self.run),
            mock.patch.object(scenario.runs, "spec_for", return_value=scenario.load_image(self.run.image)),
            mock.patch.object(
                scenario.evidence,
                "finish",
                return_value=(None, []),
                side_effect=finish_error,
            ),
            mock.patch.object(scenario.display, "screenshot", side_effect=DeskError("VM gone")),
            mock.patch("sys.stdout") as out,
            mock.patch("sys.stderr") as err,
            self.assertRaises(SystemExit) as stopped,
        ):
            cli.main(["scenario", "run", str(path), *options])
        self.assertEqual(stopped.exception.code, code)
        self.stderr = "".join(c.args[0] for c in err.write.call_args_list)
        return "".join(c.args[0] for c in out.write.call_args_list)

    def test_typing_evidence_is_separate_from_passing(self):
        steps = """
[[step]]
type = "query"
[[step]]
type = "hidden"
[[step]]
type = "search"
anywhere = true
[[step]]
expect = "unrelated"
[[step]]
expect = "search result"
confirms_type = 3
[[step]]
type = "shortened"
soft = true
[[step]]
expect = "other"
confirms_type = 6
"""
        with (
            mock.patch("desk.display.type_text"),
            mock.patch("desk.scenario.time.sleep"),
            mock.patch(
                "desk.a11y._helper",
                side_effect=[
                    {},
                    {"text": "query"},
                    {"role": "password text"},
                    {},
                    {"role": "entry", "name": "Search", "text": "short"},
                ],
            ),
            mock.patch("desk.steps.Steps.wait_for"),
            mock.patch("desk.a11y.format_node", return_value="result"),
        ):
            said = self.execute(steps, 1)
        md = self.report()
        self.assertNotIn("hidden", said + str(self.events) + md)
        steps = [e for e in self.events if "step" in e]
        self.assertIn("password field", steps[1]["typing_reason"])
        self.assertEqual(
            self.summary["typing"],
            dict(readback=1, indirect=1, unconfirmed=1, unknown=0),
        )
        self.assertEqual(
            [ev.get("typing") for ev in self.events if "step" in ev],
            [
                "readback",
                "unconfirmed",
                "unconfirmed",
                None,
                "indirect",
                "mismatch",
                None,
            ],
        )
        self.assertEqual(steps[4]["confirms_type"], 3)
        self.assertIn(
            "1 confirmed by field readback, 1 indirectly confirmed, 1 unconfirmed", md
        )
        self.assertIn("unconfirmed type steps: 2", md)
        self.assertIn("type step 3: indirectly confirmed by expect step 5", md)
        self.assertIn("failed at step 6", md)

    def test_empty_saved_text_cannot_confirm_typing(self):
        setup = '[[step]]\nhost = ["true"]\nsave = "EMPTY"\n'
        with (
            mock.patch("desk.display.type_text") as send,
            mock.patch("desk.steps.Steps.wait_for") as find,
        ):
            self.execute(setup + '[[step]]\ntype = "{EMPTY}"\n', 2)
            send.assert_not_called()
            self.execute(
                setup + '[[step]]\ntype = "needle"\nanywhere = true\n'
                '[[step]]\nexpect = "{EMPTY}"\nconfirms_type = 2\n',
                2,
            )
            find.assert_not_called()
        md = self.report()
        self.assertIn("0 indirectly confirmed, 1 unconfirmed", md)
        self.assertIn("expect needs non-empty text", md)

    def test_unsupported_password_character_is_not_printed(self):
        with mock.patch(
            "desk.a11y.focused_field", return_value={"role": "password text"}
        ):
            said = self.execute('[[step]]\ntype = "ü"\n', 1)
        self.assertIn("cannot type character 1", said)
        self.assertNotIn("ü", said + str(self.events) + self.report())

    def test_skipped_or_failed_expect_does_not_confirm_typing(self):
        with (
            mock.patch("desk.display.type_text"),
            mock.patch("desk.steps.Steps.wait_for", side_effect=DeskError("not found")),
        ):
            self.execute(
                '[[step]]\ntype = "needle"\nanywhere = true\n'
                '[[step]]\nexpect = "result"\nconfirms_type = 1\nonly = ["arch"]\n'
                '[[step]]\nexpect = "result"\nconfirms_type = 1\n',
                1,
            )
        self.assertIn("0 indirectly confirmed, 1 unconfirmed", self.report())

    def test_retrying_an_assertion_does_not_confirm_an_earlier_attempt(self):
        from desk import scenario

        steps = [
            {"type": "needle", "anywhere": True},
            {"expect": "result", "confirms_type": 1},
        ]
        with (
            mock.patch(
                "desk.scenario._step", side_effect=["anywhere", "result", "result"]
            ),
            mock.patch("sys.stdout"),
        ):
            for first in (1, 2):
                scenario._run_steps(
                    self.run,
                    None,
                    {"step": steps},
                    first,
                    attempt=self.start(steps, first),
                )
        md = self.report()
        self.assertIn("0 indirectly confirmed, 1 unconfirmed", md)
        self.assertEqual(md.count("indirectly confirms type step 1"), 1)

    def test_missing_element_and_missing_screenshot_are_separate(self):
        with mock.patch("desk.a11y.snapshot", return_value={"nodes": [], "tops": [], "truncated": False}), \
                mock.patch("desk.a11y.explain_missing", return_value=""), mock.patch("desk.steps.time.sleep"):
            self.execute('[[step]]\nexpect = "Done"\ntimeout = 0.01\n', 1)
        self.assertEqual([e["outcome"] for e in self.events if "step" in e], ["failed"])
        md = self.report()
        self.assertEqual(self.summary["result"], "failed")
        self.assertEqual(self.summary["evidence"]["missing"]["screenshot"], 1)
        self.assertIn("result: FAILED,", md)
        self.assertIn("failed at step 1 (expect Done): element 'Done' did not appear", md)
        self.assertIn("missing screenshot for step 1: VM gone", md)
        self.assertNotIn("missing recording", md)

    def test_a_diagnostic_screenshot_does_not_replace_a_requested_one(self):
        self.start([{"shot": "before"}])
        self.run.log_event(
            attempt=self.attempt,
            step=1,
            kind="shot",
            action="shot before",
            ok=False,
            outcome="not_checked",
            seconds=0.1,
            detail="capture failed",
        )
        (self.root / "shots").mkdir()
        (self.root / "shots" / "later.png").write_bytes(b"image")
        self.run.log_event(attempt=self.attempt, shot_step=1, shot="later.png")
        self.report()
        self.assertEqual(self.summary["evidence"]["missing"]["screenshot"], 1)

    def test_unread_tree_after_soft_failure_stops_the_run(self):
        with mock.patch("desk.a11y.snapshot", side_effect=DeskError("bus unavailable")), \
                mock.patch("desk.steps.time.sleep"), mock.patch("desk.guest.ssh_run",
                    return_value=subprocess.CompletedProcess([], 2, b"", b"")):
            said = self.execute('[[step]]\nexec = "test"\nsoft = true\n[[step]]\nexpect = "Done"\ntimeout = 0.01\n', 2)
        self.assertIn("NOT CHECKED", said)
        self.assertEqual([e["outcome"] for e in self.events if "step" in e], ["failed", "not_checked"])
        md = self.report()
        self.assertIn("result: NOT CHECKED", md)
        self.assertIn("failed at step 1 (exec test): exit 2 (expected 0)", md)
        self.assertIn("not checked at step 2 (expect Done): the accessibility tree", md)
        self.assertIn("bus unavailable", md)
        self.assertIn("step 2 NOT CHECKED", md)
        self.assertNotIn("step 2 FAILED", md)

    def test_all_keeps_both_reasons_and_guest_exit_two_is_a_finding(self):
        from desk import guest

        with mock.patch("desk.guest.ssh_run", side_effect=[subprocess.CompletedProcess([], 2, b"", b""),
                                                          guest.NoConnection("SSH lost")]), \
                mock.patch("desk.runs.host_state", return_value="VM gone"):
            said = self.execute('[[step]]\nexec = "test"\n', 1, "--all")
        summary = said.split("on 2 images:")[-1]
        self.assertIn("FAILED at step 1: exit 2 (expected 0)", summary)
        self.assertIn("NOT CHECKED: step 1: SSH lost; VM gone", summary)
        self.assertIn("not checked at step 1 (exec test): SSH lost; VM gone", self.report())
        self.assertEqual(self.summary["result"], "not_checked")
        self.assertTrue(self.summary["attempts"][-1]["steps"][0]["guest_unavailable"])

    def test_missing_files_leave_available_output_and_result_intact(self):
        with mock.patch("desk.guest.ssh_run", side_effect=[subprocess.CompletedProcess([], rc, b"saved", b"")
                                                          for rc in (0, 2)]):
            self.execute('[[step]]\nexec = "one"\n[[step]]\nexec = "two"\n', 1)
        kept, gone = [e["output_file"] for e in self.events if "output_file" in e]
        (self.root / gone).unlink()
        self.run.log_event(shot="gone.png", shot_step=2)
        md = self.report()
        self.assertIn("result: FAILED,", md)
        self.assertIn(f"[output]({kept})", md)
        self.assertNotIn(f"[output]({gone})", md)
        self.assertIn(f"missing output: `{gone}`", md)
        self.assertIn("missing screenshot for step 2: `shots/gone.png`", md)
        self.assertEqual(self.summary["evidence"]["missing"]["output"], 1)

    def test_interruption_after_four_of_eight(self):
        with mock.patch("desk.scenario._step", side_effect=[""] * 4 + [KeyboardInterrupt()]):
            self.execute('[[step]]\nexec = "true"\n' * 8, 130)
        md = self.report()
        self.assertIn("result: INCOMPLETE, 4 of 8 steps passed", md)
        self.assertEqual(self.summary["result"], "interrupted")
        self.assertEqual(self.summary["missing_steps"], 4)
        (attempt,) = self.summary["attempts"]
        partial = attempt["steps"][-1]
        self.assertEqual(
            (partial["step"], partial["outcome"], partial["retained"]),
            (5, "interrupted", False),
        )
        self.assertIsNotNone(partial["seconds"])
        self.assertIn("steps not checked for this version: 5-8", md)
        self.assertNotIn("failed at step", md)

    def test_legacy_failure_does_not_infer_category_from_detail(self):
        self.run.log_event(scenario="old.toml", steps=1)
        self.run.log_event(step=1, action="check", ok=False, detail="no SSH connection", seconds=1)
        md = self.report()
        self.assertIn("result: FAILED (unclassified)", md)
        self.assertIn("step 1 FAILED (unclassified): check (1 s) → no SSH connection", md)

    def test_partial_output_after_ssh_timeout_is_not_a_guest_exit_code(self):
        timeout = subprocess.TimeoutExpired("ssh", 31, output=b"working")
        with mock.patch("desk.guest.ssh_run", side_effect=timeout), \
                mock.patch("desk.runs.host_state", return_value="VM running"):
            self.execute('[[step]]\nexec = "test"\nrc = 124\ntimeout = 1\n', 2)
        md = self.report()
        self.assertIn("result: NOT CHECKED", md)
        self.assertIn("SSH did not return", md)
        self.assertIn("[output](step-output/", md)

    def test_copy_error_keeps_other_files_and_the_reason(self):
        shots = self.root / "shots"
        shots.mkdir()
        (shots / "good.png").write_bytes(b"image")
        (shots / "gone.png").symlink_to(shots / "missing")
        for name in ("good.png", "gone.png"):
            self.run.log_event(shot=str(shots / name))
        md = self.report()
        self.assertIn("![good.png](shots/good.png)", md)
        self.assertIn("missing screenshot: `shots/gone.png` [Errno 2]", md)

    def test_output_write_error_does_not_replace_an_assertion(self):
        answer = subprocess.CompletedProcess([], 2, b"partial output", b"")
        with mock.patch("desk.guest.ssh_run", return_value=answer), \
                mock.patch("desk.scenario._save_output", side_effect=OSError("quota exceeded")):
            self.execute('[[step]]\nexec = "test"\n', 1)
        md = self.report()
        self.assertIn("result: FAILED,", md)
        self.assertIn("exit 2 (expected 0)", md)
        self.assertIn("partial output", md)
        self.assertIn("missing output: quota exceeded", md)

    def test_missing_video_is_independent_of_the_checks(self):
        self.start([{"exec": "true"}])
        self.step(1)
        self.run.log_event(record="stop", video=None, video_error="encoder timed out")
        md = self.report()
        self.assertIn("result: passed, 1 of 1 steps passed", md)
        self.assertIn("missing recording: encoder timed out", md)

    def test_kept_browser_runs_only_the_requested_tail_on_the_original_pair(self):
        from desk import scenario

        path = self.root / "pair.toml"
        path.write_text(
            'image = "fedora-44-gnome"\nbrowser = "arch-gnome"\n'
            '[[step]]\nexec = "true"\n[[step]]\nexpect = "ready"\n'
        )
        browser = mock.Mock(
            id="b", created=99.25, image="arch-gnome", dir=self.root / "b"
        )
        browser.dir.mkdir()
        with (
            mock.patch("desk.runs.up", side_effect=[self.run, browser]),
            mock.patch("desk.runs.resolve", return_value=browser),
            mock.patch(
                "desk.runs.spec_for", side_effect=lambda r: scenario.load_image(r.image)
            ),
            mock.patch("desk.evidence.finish", return_value=(None, [])),
            mock.patch("desk.scenario._step", return_value="") as step,
            mock.patch("sys.stdout"),
        ):
            self.assertTrue(scenario.run_scenario(path, keep=True))
            self.report()
            step.reset_mock()
            self.assertTrue(scenario.continue_scenario(path, self.run, 2))
            step.assert_called_once()
            self.assertIs(step.call_args.args[0]._run, browser)
            self.assertEqual(step.call_args.args[3], {"expect": "ready"})
        self.assertIn("browser run: `b`", self.report())
        self.assertEqual(self.summary["run"]["id"], "r1")
        self.assertEqual(self.summary["browser"]["id"], "b")
        first, retry = self.summary["attempts"]
        self.assertNotEqual(first["id"], retry["id"])
        self.assertEqual(first["browser"], retry["browser"])
        self.assertEqual([s["retained"] for s in first["steps"]], [True, False])
        self.assertTrue(retry["steps"][0]["retained"])
        self.assertEqual(self.summary["result"], "passed")

    def test_browser_mismatch_refuses_before_activity_or_steps(self):
        from desk import cli

        path = self.root / "a.toml"
        image = "arch-gnome"
        self.start([{"expect": "ready"}], browser=image)
        original = dict(id="b", created=99.25, image=image)
        self.run.log_event(
            attempt=self.attempt, browser_run="b", browser_startup=original
        )
        self.report()
        for requested, live in (
            ("fedora-44-gnome", original),
            (image, {**original, "created": 99.26}),
            (image, {**original, "image": "fedora-44-gnome"}),
            (image, {**original, "id": "other"}),
        ):
            path.write_text(
                f'image = "{self.run.image}"\nbrowser = "{requested}"\n[[step]]\nexpect = "ready"\n'
            )
            candidate = mock.Mock(**live)
            with (
                self.subTest(requested=requested, live=live),
                mock.patch(
                    "desk.runs.resolve", side_effect=[self.run, candidate]
                ) as resolve,
                mock.patch("desk.scenario._run_steps") as steps,
                mock.patch("sys.stderr") as err,
                self.assertRaises(SystemExit) as stopped,
            ):
                cli.main(["-r", "r1", "scenario", "run", str(path), "--from", "1"])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn(
                "desk scenario run FILE --keep", err.write.call_args_list[0].args[0]
            )
            self.assertEqual(
                resolve.call_args_list[1:],
                [] if requested != image else [mock.call("b", activity=False)],
            )
            steps.assert_not_called()
            self.assertEqual(len(self.events), 2)

    def test_browser_replaced_while_taking_the_lock_is_not_activated(self):
        from desk import evidence

        start = dict(id="b", created=99.25, image="arch-gnome")
        self.start([{"expect": "ready"}], browser=start["image"])
        self.run.log_event(attempt=self.attempt, browser_run="b", browser_startup=start)
        self.report()
        original = mock.Mock(**start, dir=self.root)
        replacement = mock.Mock(**{**start, "created": 99.26})
        with (
            mock.patch(
                "desk.runs.resolve", side_effect=[original, replacement]
            ) as resolve,
            self.assertRaisesRegex(DeskError, "replaced"),
        ):
            with evidence.resume_browser(
                self.run, self.root / "a.toml", start["image"]
            ):
                self.fail("replaced browser")
        self.assertEqual(resolve.call_args_list, [mock.call("b", activity=False)] * 2)
        replacement.dom.assert_not_called()

    def test_late_browser_link_cannot_select_another_attempt_or_retain_its_prefix(self):
        from desk import evidence

        steps = [{"expect": "ready"}] * 2
        image = "arch-gnome"
        old = self.start(steps, browser=image)
        self.step(1)
        new = self.start(steps, first=2, browser=image)
        for attempt, created in ((new, 99.26), (old, 99.25)):
            self.run.log_event(
                attempt=attempt,
                browser_run="b",
                browser_startup=dict(id="b", created=created, image=image),
            )
        self.step(2)
        self.assertIn("steps not checked for this version: 1", self.report())
        self.assertEqual(self.summary["browser"]["created"], 99.26)
        self.assertFalse(self.summary["attempts"][0]["steps"][0]["retained"])
        browser = mock.Mock(id="b", created=99.26, image=image, dir=self.root)
        with mock.patch("desk.runs.resolve", return_value=browser):
            with evidence.resume_browser(self.run, self.root / "a.toml", image) as (
                selected,
                start,
            ):
                self.assertIs(selected, browser)
                self.assertEqual(start["created"], 99.26)

    def test_unverified_browser_does_not_authorize_a_retry_or_a_prefix(self):
        from desk import evidence

        for legacy in (True, False):
            self.events.clear()
            steps = [{"expect": "ready"}] * 2
            for i in (1, 2):
                self.start(steps, first=i, browser="arch-gnome")
                if legacy:
                    self.events[-1].pop("browser_image")
                    self.run.log_event(browser_run="b")
                else:
                    self.run.log_event(
                        attempt=self.attempt,
                        browser_run="b",
                        browser_startup=dict(id="b", image="arch-gnome"),
                    )
                self.step(i)
            self.assertIn("steps not checked for this version: 1", self.report())
            self.assertIsNone(self.summary["browser"])
            with (
                mock.patch("desk.runs.resolve") as resolve,
                self.assertRaisesRegex(DeskError, "new pair"),
            ):
                with evidence.resume_browser(
                    self.run, self.root / "a.toml", "arch-gnome"
                ):
                    self.fail("unverified pair")
            resolve.assert_not_called()

    def test_second_file_starts_over_but_keeps_history(self):
        self.start([{"exec": "true"}] * 246)
        for i in range(1, 247):
            self.step(i)
        self.start([{"exec": "true"}] * 23, file="b.toml")
        for i in range(1, 24):
            self.step(i)
        summary, timeline = self.report().split("## Timeline")
        self.assertIn("result: passed, 23 of 23 steps passed", summary)
        self.assertNotIn("a.toml", summary)
        self.assertIn("a.toml", timeline)
        self.assertIn("step 246 ok", timeline)
        self.assertIn("b.toml", timeline)

    def test_changed_option_invalidates_every_step_from_that_point(self):
        steps = [{"exec": "true", "name": "check"}] * 4
        self.start(steps)
        for i in range(1, 5):
            self.step(i)
        self.start([steps[0], {**steps[1], "rc": 1}, *steps[2:]], first=4)
        self.step(4)
        md = self.report()
        self.assertIn("result: INCOMPLETE, 2 of 4 steps passed", md)
        self.assertIn("steps not checked for this version: 2-3", md)

    def test_retry_and_then_fix_the_tail_keep_a_matching_prefix(self):
        steps = [{"exec": "true"}, {"exec": "true", "only": ["kde"]}, {"exec": "check"}, {"exec": "old"}]
        self.start(steps)
        self.step(1)
        self.step(2, None)
        self.step(3, False)
        self.start(steps, first=3)
        self.step(3)
        self.step(4, False)
        self.start([*steps[:3], {"exec": "fixed"}], first=4)
        self.step(4)
        md = self.report()
        self.assertIn("result: passed, 3 of 4 steps passed, 1 skipped", md)
        self.assertNotIn("failed at step", md)
        self.assertIn("step 3 FAILED", md)
        attempts = self.summary["attempts"]
        self.assertEqual(self.summary["result"], "passed")
        self.assertEqual([a["steps_seconds"] for a in attempts], [2, 2, 1])
        self.assertIsNone(attempts[0]["steps"][1]["seconds"])
        self.assertEqual(
            [[s["step"] for s in a["steps"] if s["retained"]] for a in attempts],
            [[1, 2], [3], [4]],
        )

    def test_summary_identifies_the_start_once_without_copying_user_data(self):
        import hashlib
        import json

        self.run.owner = "/home/private/session"
        self.run.log_event(argv=["exec", "private-command"])
        self.start([{"type": "private-text"}], file="private-file.toml")
        self.run.log_event(
            attempt=self.attempt,
            step=1,
            action="private-label",
            detail="private-output",
            seconds=0.0,
            ok=True,
            kind="type",
        )
        self.report()
        first = self.summary
        self.assertNotIn("private", json.dumps(first))
        self.assertEqual(
            first["owner_sha256"], hashlib.sha256(self.run.owner.encode()).hexdigest()
        )
        self.assertEqual(first["typing"]["unknown"], 1)
        self.assertEqual(first["attempts"][0]["steps_seconds"], 0)
        self.assertIsNone(first["run"]["wait_seconds"])
        self.assertIsNone(first["guest_steps_seconds"])
        self.report()
        self.assertEqual(first["run"], self.summary["run"])
        self.assertEqual(first["attempts"], self.summary["attempts"])
        self.events.clear()
        self.run.created += 0.1
        self.report()
        self.assertNotEqual(first["run"]["created"], self.summary["run"]["created"])
        self.assertIsNone(self.summary["result"])
        self.assertEqual(self.summary["attempts"], [])

    def test_ssh_failures_before_reboot_are_not_expected_disconnects(self):
        for diagnostic, reason, calls in (
            ("ssh: connect to host 127.0.0.1 port 2222: Connection refused", "ssh_connection_refused", 3),
            ("Connection timed out during banner exchange", "ssh_handshake", 1),
            ("ControlPath too long ('/long/path' >= 108 bytes)", "ssh_control_path", 1),
            ("channel 0: open failed: administratively prohibited: open failed", "ssh_session", 1),
            ("exec request failed on channel 0", "ssh_session", 1),
            ("mux_client_request_session: session request failed: Session open refused by peer", "ssh_session", 1),
            (
                "Received disconnect from 127.0.0.1 port 2222:14: No more authentication methods available\n"
                "Disconnected from 127.0.0.1 port 2222",
                "ssh_authentication",
                1,
            ),
            (
                "Received disconnect from 127.0.0.1 port 2222:2: Too many authentication failures\n"
                "Disconnected from 127.0.0.1 port 2222",
                "ssh_authentication",
                1,
            ),
        ):
            with self.subTest(reason=reason):
                self.events.clear()
                self.check_ssh_failure(diagnostic, reason, calls)

    def check_ssh_failure(self, diagnostic, reason, calls):
        self.run.ssh_port = 2222
        self.run.user = "tester"
        refusal = (diagnostic + "\n").replace("\n", "\r\n").encode()
        with (
            mock.patch("desk.guest.ssh_argv", return_value=["ssh"]),
            mock.patch("desk.guest.subprocess") as transport,
            mock.patch("desk.guest.time.sleep"),
            mock.patch("desk.runs.host_state", return_value="VM running"),
        ):
            transport.run.return_value = subprocess.CompletedProcess(
                [], 255, b"", refusal
            )
            said = self.execute('[[step]]\nexec = "reboot"\nrc = 255\n[[step]]\nexec = "next"\n', 2)
        self.assertEqual(transport.run.call_count, calls)
        self.assertNotIn("PASS", said)
        (step,) = [ev for ev in self.events if "step" in ev]
        self.assertEqual(step["outcome"], "not_checked")
        self.assertEqual(step["reason"], reason)
        self.assertIn(" ".join(diagnostic.splitlines()), step["detail"])
        md = self.report()
        self.assertIn("result: NOT CHECKED", md)
        self.assertIn("not checked at step 1 (exec reboot)", md)
        self.assertIn(" ".join(diagnostic.splitlines()), md)
        self.assertIn("[output](step-output/", md)
        self.assertEqual(self.summary["result"], "not_checked")
        (saved,) = self.summary["attempts"][0]["steps"]
        self.assertTrue(saved["guest_unavailable"])
        self.assertEqual(
            (saved["step"], saved["outcome"], saved["reason"]),
            (1, "not_checked", reason),
        )
        self.assertNotIn("reboot", str(self.summary))

    def test_indirect_ssh_refusals_stop_the_scenario_and_reach_both_reports(self):
        self.run.ssh_port = 2222
        self.run.clock_offset = 0
        self.run.resolution = []
        self.run.displays = 1
        linux = self.run.image
        inhibitors = subprocess.CompletedProcess([], 0, b'{"data":[[]]}', b"")
        boot = subprocess.CompletedProcess([], 0, b"before", b"")
        refused = subprocess.CompletedProcess(
            [], 255, b"", b"ssh: connect to host 127.0.0.1 port 2222: Connection refused\n"
        )
        denied = subprocess.CompletedProcess([], 255, b"", b"root@127.0.0.1: Permission denied (publickey).\n")
        for image, step, answers, reason in (
            (linux, "reboot = true", [inhibitors, refused], "ssh_connection_refused"),
            (linux, "reboot = true", [inhibitors, boot, denied], "ssh_authentication"),
            (linux, 'clock = "+1d"', [refused], "ssh_connection_refused"),
            (linux, "display = {scale = 100}", [denied], "ssh_authentication"),
            ("windows-11", 'win = "theme dark"', [denied], "ssh_authentication"),
        ):
            with (
                self.subTest(step=step, reason=reason),
                mock.patch("desk.guest.ssh_run", side_effect=answers),
                mock.patch("desk.runs.host_state", return_value="VM running"),
            ):
                self.events.clear()
                self.run.image = image
                said = self.execute(f'[[step]]\n{step}\n[[step]]\nexec = "next"\n', 2, "--image", image)
                self.assertIn("NOT CHECKED", said)
                (event,) = [ev for ev in self.events if "step" in ev]
                self.assertIn("result: NOT CHECKED", self.report())
                self.assertEqual(self.summary["result"], "not_checked")
                (saved,) = self.summary["attempts"][0]["steps"]
                for data in (event, saved):
                    self.assertTrue(data["guest_unavailable"])
                    self.assertEqual((data["outcome"], data["reason"]), ("not_checked", reason))

    def test_repeat_does_not_count_an_unreachable_clock_as_a_failure(self):
        self.run.clock_offset = 0
        denied = subprocess.CompletedProcess([], 255, b"", b"root@127.0.0.1: Permission denied (publickey).\n")
        with (
            mock.patch("desk.guest.ssh_run", return_value=denied),
            mock.patch("desk.runs.host_state", return_value="VM running"),
        ):
            said = self.execute('[[step]]\nclock = "+1d"\n', 2, "--repeat", "2")
        self.assertIn("0 of 2 runs counted, 2 not checked", said)
        self.assertNotIn("FAILED", said)

    def test_reboot_waits_out_a_disconnect_for_a_new_ready_boot(self):
        from desk import guest

        self.run.clock_offset = 0
        answers = [
            subprocess.CompletedProcess([], 0, b'{"data":[[]]}', b""),
            subprocess.CompletedProcess([], 0, b"before", b""),
            subprocess.CompletedProcess([], 255, guest._START.encode(), b"client_loop: send disconnect: Broken pipe\n"),
            subprocess.CompletedProcess([], 255, b"", b"Connection refused\n"),
            subprocess.CompletedProcess([], 0, b"before", b""),
            subprocess.CompletedProcess([], 0, b"after", b""),
            subprocess.CompletedProcess([], 1, b"", b""),
            subprocess.CompletedProcess([], 0, b"", b""),
        ]
        with (
            mock.patch("desk.guest.ssh_argv", return_value=["ssh"]),
            mock.patch("desk.guest.subprocess") as transport,
            mock.patch("desk.guest.time.sleep"),
        ):
            transport.run.side_effect = answers
            self.execute("[[step]]\nreboot = true\n", 0)
        self.assertEqual(transport.run.call_count, len(answers))
        self.assertIn("result: passed", self.report())

    def test_guest_exit_and_reboot_disconnect_can_both_be_expected(self):
        answers = [
            subprocess.CompletedProcess(
                [],
                255,
                b"finished\n",
                b"kex_exchange_identification: read: Connection reset by peer\n",
            ),
            subprocess.CompletedProcess(
                [], 255, b"restarting\n", b"client_loop: send disconnect: Broken pipe\n"
            ),
        ]
        with mock.patch("desk.guest.ssh_run", side_effect=answers) as ssh:
            self.execute(
                '[[step]]\nexec = "echo finished; exit 255"\nrc = 255\noutput = "finished"\n'
                '[[step]]\nroot = "echo restarting; reboot"\nrc = 255\noutput = "restarting"\n',
                0,
            )
        self.assertEqual(ssh.call_count, 2)
        self.assertIn("result: passed, 2 of 2 steps passed", self.report())

    def test_ssh_negotiation_is_not_a_reboot_disconnect(self):
        self.run.ssh_port = 2222
        refusal = b"Unable to negotiate with 127.0.0.1 port 2222: no matching host key type found\n"
        with (
            mock.patch(
                "desk.guest.ssh_run",
                return_value=subprocess.CompletedProcess([], 255, b"", refusal),
            ),
            mock.patch("desk.runs.host_state", return_value="VM running"),
        ):
            self.execute('[[step]]\nexec = "reboot"\nrc = 255\n', 2)
        self.assertIn("Unable to negotiate", self.report())
        self.assertEqual(
            self.summary["attempts"][0]["steps"][0]["reason"], "ssh_negotiation"
        )

    def test_agent_failure_stops_even_a_soft_step_but_a_reply_can_fail_the_check(self):
        from desk import winagent

        self.run.agent_port = 1234
        steps = '[[step]]\ngui = ["cmd.exe"]\nrc = 0\nsoft = true\n[[step]]\nexec = "true"\n'
        for error, reason in (
            (winagent.AgentBusy("still busy"), "agent_busy"),
            (winagent.AgentGone("agent ended"), "agent_gone"),
        ):
            with (
                self.subTest(reason=reason),
                mock.patch("desk.winagent.request", side_effect=error),
                mock.patch("desk.steps.time.sleep"),
            ):
                self.events.clear()
                said = self.execute(steps, 2)
                self.assertIn(str(error), said)
                md = self.report()
                self.assertIn("not checked at step 1", md)
                self.assertIn(str(error), md)
                (saved,) = self.summary["attempts"][0]["steps"]
                self.assertTrue(saved["guest_unavailable"])
                self.assertEqual(
                    (saved["outcome"], saved["reason"]), ("not_checked", reason)
                )
                self.events.clear()
                self.execute('[[step]]\nexpect = "Done"\ntimeout = 0.01\n', 2)
                self.assertIn(str(error), self.report())
                self.assertEqual(
                    self.summary["attempts"][0]["steps"][0]["reason"], reason
                )
        with mock.patch("desk.winagent.request", return_value={"code": 2}):
            self.events.clear()
            self.execute('[[step]]\ngui = ["cmd.exe"]\nrc = 0\n', 1)
            self.assertIn("exit 2 (expected 0)", self.report())
            self.assertEqual(self.summary["result"], "failed")

    def test_display_distinguishes_a_missing_agent_from_a_refused_setting(self):
        from desk import winagent

        self.run.image = "windows-11"
        self.run.displays = 1
        self.run.disconnected = {}
        self.run.agent_port = 1234
        for error, reason in (
            (winagent.AgentBusy("still busy"), "agent_busy"),
            (winagent.AgentGone("agent ended"), "agent_gone"),
            (DeskError("unsupported mode"), None),
        ):
            with (
                self.subTest(error=error),
                mock.patch("desk.winagent.request", side_effect=error),
            ):
                self.events.clear()
                self.execute(
                    "[[step]]\ndisplay = {scale = 125}\n", 2, "--image", self.run.image
                )
                self.assertIn(str(error), self.report())
                (saved,) = self.summary["attempts"][0]["steps"]
                self.assertEqual(
                    (saved["kind"], saved["outcome"]), ("display", "not_checked")
                )
                self.assertEqual(saved["guest_unavailable"], reason is not None)
                self.assertEqual(saved["reason"], reason)

    def test_unfinished_setup_does_not_pass_and_has_no_step_time(self):
        for count in (0, 1):
            with (
                self.subTest(count=count),
                mock.patch(
                    "desk.scenario._copy_artifacts", side_effect=DeskError("no copy")
                ),
            ):
                self.events.clear()
                self.execute('[[step]]\nexec = "true"\n' * count, 2)
                setup = next(ev for ev in self.events if "setup" in ev)
                self.assertEqual(
                    (setup["setup"], setup["detail"]), ("not_checked", "no copy")
                )
                md = self.report()
                self.assertIn(f"result: NOT CHECKED, 0 of {count} steps passed", md)
                self.assertIn("setup (artifact_copy) NOT CHECKED: no copy", md)
                self.assertEqual(self.summary["result"], "not_checked")
                (attempt,) = self.summary["attempts"]
                self.assertEqual(attempt["setup_stage"], "artifact_copy")
                self.assertGreaterEqual(attempt["setup_seconds"], 0)
                self.assertIsNone(attempt["steps_seconds"])

    def test_setup_failure_in_a_series_counts_only_the_good_run(self):
        with mock.patch(
            "desk.scenario._copy_artifacts", side_effect=[None, DeskError("no copy")]
        ):
            said = self.execute('[[step]]\nhost = ["true"]\n', 2, "--repeat", "2")
        self.assertIn("NOT CHECKED: setup (artifact_copy): no copy", said)
        self.assertIn("1 of 2 runs counted, 1 not checked", said)
        self.assertIn("result: NOT CHECKED", self.report())
        self.assertEqual(
            [a["result"] for a in self.summary["attempts"]], ["passed", "not_checked"]
        )
        self.start([])
        verdict, history = self.report().split("## Timeline")
        self.assertNotIn("no copy", verdict)
        self.assertIn("no copy", history)

    def fail_first_disk_create(self):
        self.run.dom.return_value.XMLDesc.return_value = "<domain/>"
        tool = self.root / "qemu-img"
        tool.write_text("""#!/bin/sh
: > "$5"
if mkdir "$5.tried" 2>/dev/null; then
    echo "No space left on device" >&2
    exit 1
fi
""")
        tool.chmod(0o755)
        self.enterContext(
            mock.patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")
        )

    def test_disk_creation_failure_does_not_stop_a_series_after_build(self):
        self.fail_first_disk_create()
        said = self.execute(
            'disks = ["1G:data"]\n[build]\nrun = "mkdir built"\n'
            '[[step]]\nhost = ["test", "-d", "built"]\n',
            2,
            "--repeat",
            "2",
        )
        self.assertIn("NOT CHECKED: setup (disk): qemu-img create", said)
        self.assertIn("No space left on device", said)
        self.assertIn("1 of 2 runs counted, 1 not checked", said)
        self.run.dom.return_value.attachDeviceFlags.assert_called_once()
        failed, ready = [ev for ev in self.events if "setup" in ev]
        self.assertEqual(
            (failed["setup"], failed["setup_stage"]), ("not_checked", "disk")
        )
        self.assertIn("No space left on device", failed["detail"])
        self.assertEqual(ready["setup"], "ready")
        self.assertIn("setup (disk) NOT CHECKED: " + failed["detail"], self.report())
        first, second = self.summary["attempts"]
        self.assertEqual(
            (first["result"], first["setup_stage"]), ("not_checked", "disk")
        )
        self.assertEqual(first["steps"], [])
        self.assertTrue(second["build_skipped"])
        self.assertEqual(second["result"], "passed")

    def refuse_attachment(self):
        dom = self.run.dom.return_value
        dom.XMLDesc.return_value = "<domain/>"
        dom.attachDeviceFlags.side_effect = libvirt.libvirtError("attachment refused")
        tool = self.root / "qemu-img"
        tool.write_text('#!/bin/sh\necho data > "$5"\n')
        tool.chmod(0o755)
        self.enterContext(
            mock.patch.dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}")
        )

    def test_disk_refusals_are_not_product_failures(self):
        self.refuse_attachment()
        said = self.execute('[[step]]\ndisk_add = "32M:data"\n', 2, "--repeat", "2")
        self.assertEqual(self.run.dom.return_value.attachDeviceFlags.call_count, 2)
        self.assertFalse((self.root / "disks/data.qcow2").exists())
        self.assertIn("0 of 2 runs counted, 2 not checked", said)
        self.assertNotIn("FAILED", said)
        for text in (said, self.report()):
            self.assertIn("disk data: attachment refused", text)
        self.assertEqual(
            [a["result"] for a in self.summary["attempts"]], ["not_checked"] * 2
        )
        self.assertEqual(
            [e["outcome"] for e in self.events if "step" in e], ["not_checked"] * 2
        )

    def test_disk_error_survives_failed_setup_log_and_report_after_build(self):
        self.fail_first_disk_create()
        saved = self.run.log_event.side_effect
        full = OSError(errno.ENOSPC, "no room for log")

        def log(**event):
            if event.get("setup") == "not_checked":
                raise full
            saved(**event)

        self.run.log_event.side_effect = log
        with mock.patch("desk.scenario._copy_artifacts") as copy:
            said = self.execute(
                'disks = ["32M:data"]\n[build]\nrun = "mkdir built && touch built/app"\n'
                'artifacts = ["built/app"]\n[[step]]\nhost = ["test", "-f", "built/app"]\n',
                2,
                "--repeat",
                "2",
                finish_error=[full, (None, [])],
            )
        self.assertIn("NOT CHECKED: setup (disk): qemu-img create", said)
        self.assertIn("No space left on device", said)
        self.assertIn("incomplete report", self.stderr)
        self.assertIn("log.jsonl: [Errno 28] no room for log", self.stderr)
        self.assertIn("1 of 2 runs counted, 1 not checked", said)
        self.assertEqual(
            [c.args[2] for c in copy.call_args_list], [[self.root / "built/app"]] * 2
        )
        self.assertIn("scenario passed", said)

    def test_missing_setup_event_cannot_pass_a_scenario_with_no_steps(self):
        self.fail_first_disk_create()
        saved = self.run.log_event.side_effect

        def log(**event):
            if "setup" in event:
                raise OSError(errno.ENOSPC, "no room for setup")
            saved(**event)

        self.run.log_event.side_effect = log
        self.execute('disks = ["32M:data"]\n', 2)
        self.assertIn("setup (disk): qemu-img create", self.stderr)
        self.assertIn("result: INCOMPLETE", self.report())
        self.assertEqual(self.summary["result"], "incomplete")

    def test_lost_disk_step_and_screenshot_events_preserve_the_refusal(self):
        self.refuse_attachment()
        saved = self.run.log_event.side_effect

        def log(**event):
            if "step" in event or "shot_step" in event:
                raise OSError(errno.ENOSPC, "no room for events")
            saved(**event)

        self.run.log_event.side_effect = log
        said = self.execute(
            '[[step]]\ndisk_add = "32M:data"\n',
            2,
            "--repeat",
            "2",
            finish_error=libvirt.libvirtError("domain disappeared"),
        )
        self.assertIn(
            "NOT CHECKED: step 1: could not plug in disk data: attachment refused", said
        )
        self.assertIn("0 of 2 runs counted", said)
        self.assertIn("no room for events", self.stderr)
        self.assertIn("domain disappeared", self.stderr)

    def test_product_failure_counts_even_if_next_disk_is_refused(self):
        self.refuse_attachment()
        said = self.execute(
            '[[step]]\nhost = ["sh", "-c", "test -d tried || { mkdir tried; exit 1; }"]\n'
            '[[step]]\ndisk_add = "32M:data"\n',
            1,
            "--repeat",
            "2",
        )
        self.assertIn("FAILED at step 1", said)
        self.assertIn("NOT CHECKED: step 2", said)
        self.assertIn("1 of 2 runs counted, 1 not checked", said)

    def test_build_time_is_not_artifact_lookup_and_commands_stay_out(self):
        steps = '[build]\nrun = "echo private"\n[[step]]\nhost = ["true"]\n'
        self.execute(steps, 0)
        self.execute(steps, 0, "--no-build")
        self.report()
        built, skipped = self.summary["attempts"]
        self.assertGreaterEqual(built["build_seconds"], 0)
        self.assertIsNone(skipped["build_seconds"])
        self.assertTrue(skipped["build_skipped"])
        self.assertNotIn("private", str(self.summary))

    def test_incomplete_guest_sections_and_later_commands(self):
        from desk import evidence

        self.run.live_domain.return_value = object()
        self.run.since = 99
        self.run.clock_offset = 0
        self.run.log_event(argv=["shot"])

        def partial(*args, **kwargs):
            with (self.root / "log.jsonl").open("a") as log:
                log.write('{"t": 102, "argv": ["later"]}\n')
            return subprocess.CompletedProcess([], 0, b"=== failed\n", b"")

        with mock.patch("desk.guest.ssh_run", side_effect=partial):
            md = self.report()
        self.assertIn("missing guest log sections", md)
        self.assertEqual(self.summary["evidence"]["missing"]["guest_logs"], 1)
        self.assertNotIn("later", md)
        with mock.patch.object(evidence, "REPORTS", self.root / "reports"):
            self.assertFalse(evidence.reported(self.run))

    def test_interrupted_retry_does_not_reuse_the_tail_or_late_results(self):
        steps = [{"exec": "true"}] * 3
        old = self.start(steps)
        for i in range(1, 4):
            self.step(i)
        self.start(steps, first=2)
        self.step(2, attempt=old)
        self.assertIn("steps not checked for this version: 2-3", self.report())

    def test_same_steps_under_a_different_path_or_setup_do_not_match(self):
        steps = [{"exec": "true"}] * 2
        for change in ({"file": "b.toml"}, {"build": {"dir": "subdir"}}):
            with self.subTest(change=change):
                self.start(steps)
                self.step(1)
                self.start(steps, first=2, **change)
                self.step(2)
                self.assertIn("result: INCOMPLETE, 1 of 2 steps passed", self.report())


class Report(unittest.TestCase):
    def test_clock_steps_are_not_scenario_steps(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            events = [
                {"t": 100.0, "scenario": "/x/retention.toml", "steps": 2},
                {"t": 101.0, "step": 1, "action": "clock +3d", "ok": True, "detail": "", "seconds": 9.0},
                # Written by desk clock --step before its step size had a key of its own.
                {"t": 101.0, "clock": "+3d", "step": "1d", "offset": 259200},
                {"t": 102.0, "clock": "+1d", "clock_step": "6h", "offset": 345600},
                {"t": 103.0, "step": 2, "action": "expect done", "ok": True, "detail": "", "seconds": 1.0},
            ]
            (run_dir / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                md = (evidence.collect(run) / "report.md").read_text()
        self.assertIn("2 of 2 steps passed", md)
        self.assertIn("clock +3d in steps of 1d", md)
        self.assertIn("clock +1d in steps of 6h", md)

    def test_old_log_without_versions_cannot_prove_the_prefix(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            events = [
                {"t": 100.0, "scenario": "/x/a.toml", "steps": 3},
                {"t": 101.0, "step": 1, "action": "gui app", "ok": True, "detail": "", "seconds": 1.0},
                {"t": 102.0, "step": 2, "action": "click Sav", "ok": False, "detail": "element 'Sav' did not appear",
                 "seconds": 1.0},
                # desk scenario run a.toml --from 2, after fixing the step
                {"t": 110.0, "scenario": "/x/a.toml", "steps": 3, "first": 2},
                {"t": 111.0, "step": 2, "action": "click Save", "ok": True, "detail": "", "seconds": 1.0},
                {"t": 112.0, "step": 3, "action": "expect Saved", "ok": True, "detail": "", "seconds": 1.0},
            ]
            (run_dir / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                md = (evidence.collect(run) / "report.md").read_text()
        self.assertIn("result: INCOMPLETE, 2 of 3 steps passed", md)
        self.assertIn("steps not checked for this version: 1", md)
        self.assertNotIn("failed at step", md)
        self.assertIn("step 2 FAILED", md)  # the timeline keeps the first attempt
        self.assertNotIn("- build:", md)

    def test_the_report_says_how_the_run_started(self):
        import tempfile

        from desk import evidence

        said = {}
        for how, domain, ready in (("warm", "desk-warm-fedora-44-gnome-1", 0.0), ("cold", "desk-r1", 120.0),
                                   ("unfinished", "desk-r1", 0.0)):
            with tempfile.TemporaryDirectory() as tmp:
                run_dir = Path(tmp) / "r1"
                run_dir.mkdir()
                (run_dir / "log.jsonl").write_text("")
                run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=ready, usbvfiod={},
                                domain=domain)
                run.live_domain.return_value = None
                with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                    said[how] = (evidence.collect(run) / "report.md").read_text()
        self.assertIn("- restored from the image's warm state", said["warm"])
        self.assertIn("- booted cold: the image was provisioned in the run until", said["cold"])
        self.assertNotIn("restored", said["cold"])
        self.assertIn("- booted cold; the start did not get as far", said["unfinished"])

    def test_a_build_skipped_with_no_build_is_in_the_report(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            said = "skipped (--no-build); artifacts: target/release/app (2026-11-02 01:00)"
            events = [{"t": 100.0, "scenario": "/x/a.toml", "steps": 1, "build": said},
                      {"t": 101.0, "step": 1, "action": "gui app", "ok": True, "detail": "", "seconds": 1.0},
                      {"t": 110.0, "scenario": "/x/a.toml", "steps": 1, "first": 1}]  # then --from 1
            (run_dir / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                md = (evidence.collect(run) / "report.md").read_text()
        self.assertIn(f"- build: {said}", md)


class DiffFailure(unittest.TestCase):
    def test_a_diff_that_fails_leaves_the_rest_of_the_report(self):
        import tempfile

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            # cp --reflink=always on a file system without reflinks
            no_reflink = subprocess.CalledProcessError(1, ["cp", "--reflink=always"])
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"), \
                    mock.patch.object(evidence, "file_changes", side_effect=no_reflink):
                self.assertFalse(evidence.reported(run))
                md = (evidence.collect(run, diff=True) / "report.md").read_text()
                self.assertTrue(evidence.reported(run))
        self.assertIn("reflink", md)

    def test_a_report_the_run_went_on_after_is_not_its_report(self):
        import tempfile

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            run = mock.Mock(id="r1", dir=run_dir, created=time.time() - 60, usbvfiod={})
            (Path(tmp) / "r1").mkdir()
            report = Path(tmp) / "r1" / "report.md"
            report.write_text("# a scenario's report, the run kept")
            os.utime(report, (time.time() - 30,) * 2)
            with mock.patch.object(evidence, "REPORTS", Path(tmp)):
                self.assertTrue(evidence.reported(run))
                (run_dir / "log.jsonl").write_text('{"observe": "start"}\n')
                self.assertFalse(evidence.reported(run))

    def test_a_report_directory_without_a_report_is_not_a_report(self):
        import tempfile

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "r1" / "shots").mkdir(parents=True)
            with mock.patch.object(evidence, "REPORTS", Path(tmp)):
                self.assertFalse(evidence.reported(mock.Mock(id="r1", created=0.0)))


class StepLabels(unittest.TestCase):
    def test_messages_go_to_the_step_running_then(self):
        from desk.evidence import _step_labels

        events = [
            {"t": 110.0, "step": 1, "action": "root dnf install", "ok": True, "seconds": 10.0},
            {"t": 120.0, "step": 2, "action": "click Example", "ok": True, "seconds": 2.0},
            # desk clock +1d during step 3: guest times run a day ahead from here on.
            {"t": 125.0, "clock": "+1d", "offset": 86400},
            {"t": 126.0, "step": 3, "action": "clock +1d", "ok": True, "seconds": 3.0},
        ]
        self.assertEqual(_step_labels([50.0, 105.0, 119.0, 123.0 + 86400], events),
                         ["before the first step", "step 1: root dnf install", "step 2: click Example",
                          "step 3: clock +1d"])


class UnitFailures(unittest.TestCase):
    def test_system_and_user_units(self):
        text = ("2026-10-09T15:17:58+02:00 desk-fedora systemd[1]: deskfail.service: Failed with result 'exit-code'.\n"
                "2026-10-09T15:17:59+02:00 desk-fedora systemd[1318]: app.service: Failed with result 'timeout'.\n"
                "2026-10-09T15:18:00+02:00 desk-fedora systemd[1]: Started foo.service.\n")
        self.assertEqual(unit_failures(text), ["15:17:58 deskfail.service: exit-code",
                                               "15:17:59 app.service (user): timeout"])


class DnfTimes(unittest.TestCase):
    def test_utc_becomes_the_guests_local_time_whatever_the_hosts(self):
        from zoneinfo import ZoneInfo

        text = "installed foo-1.0-1.noarch\n 3 dnf install -y /tmp/foo.rpm 2026-10-08 21:30:00     1"
        for host in ("UTC", "America/New_York"):
            with self.subTest(host=host), mock.patch.dict("os.environ", {"TZ": host}):
                time.tzset()
                self.assertEqual(local_dnf_times(text, ZoneInfo("Europe/Warsaw")).splitlines(),
                                 ["installed foo-1.0-1.noarch", " 3 dnf install -y /tmp/foo.rpm 2026-10-08 23:30:00     1"])
                self.assertIn("2026-10-08 17:30:00", local_dnf_times(text, ZoneInfo("America/New_York")))
        time.tzset()


class Timeline(unittest.TestCase):
    def test_long_commands_and_scripts_take_one_line(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from desk import evidence

        script = "set -e\n" + "echo step && " * 40 + "true"
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            events = [
                {"t": 100.0, "argv": ["exec", "--root", "--", script]},
                {"t": 101.0, "scenario": "/x/a.toml", "steps": 1},
                {"t": 102.0, "step": 1, "action": f"root {script}", "ok": False, "detail": "exit 1", "seconds": 1.0},
            ]
            (run_dir / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                md = (evidence.collect(run) / "report.md").read_text()
        timeline = md.split("## Timeline", 1)[1].strip().splitlines()
        self.assertEqual(len(timeline), 3)
        self.assertIn("scenario `/x/a.toml` (version unknown, from step 1 of 1)", timeline[1])
        self.assertTrue(timeline[0].startswith("- +00:01 `desk exec --root -- set -e echo step && "))
        self.assertTrue(timeline[0].endswith("…`"))
        self.assertLess(max(len(line) for line in timeline), 180)
        self.assertIn("failed at step 1 (root set -e echo step", md)


class PruneReports(unittest.TestCase):
    def test_a_report_another_gc_removes_meanwhile_is_skipped(self):
        import os
        import tempfile

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            for name in ("old", "gone", "new"):
                (Path(tmp) / name).mkdir()
            os.utime(Path(tmp) / "old", (0, 0))
            stat = Path.stat

            def vanishing(path, *args, **kwargs):
                if path.name == "gone":
                    raise FileNotFoundError(path)
                return stat(path, *args, **kwargs)

            with mock.patch.object(evidence, "REPORTS", Path(tmp)), mock.patch.object(Path, "stat", vanishing):
                evidence.prune_reports(verbose=False)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["gone", "new"])


class SkippedSteps(unittest.TestCase):
    def test_a_step_only_for_other_images_shows_and_is_not_counted_as_passed(self):
        import json
        import tempfile
        from pathlib import Path
        from unittest import mock

        from desk import evidence

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run"
            run_dir.mkdir()
            events = [
                {"t": 100.0, "scenario": "/x/a.toml", "steps": 3},
                {"t": 101.0, "step": 1, "action": "gui app", "ok": True, "detail": "", "seconds": 1.0},
                {"t": 101.5, "step": 2, "action": "click Close", "skipped": "only on kde"},
                {"t": 102.0, "step": 3, "action": "expect Saved", "ok": True, "detail": "", "seconds": 1.0},
            ]
            (run_dir / "log.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
            run = mock.Mock(id="r1", dir=run_dir, image="fedora-44-gnome", created=99.0, ready=0.0, usbvfiod={})
            run.live_domain.return_value = None
            with mock.patch.object(evidence, "REPORTS", Path(tmp) / "reports"):
                md = (evidence.collect(run) / "report.md").read_text()
        self.assertIn("result: passed, 2 of 3 steps passed, 1 skipped on fedora-44-gnome (only)", md)
        self.assertIn("step 2 skipped: click Close → only on kde", md)

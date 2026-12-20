import io
import json
import os
import shutil
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from unittest import mock

from desk import evidence, observe, runs
from desk.config import DeskError
from desk.observe.session import Session, Store


class NoDomains:
    def listAllDomains(self, _flags):
        return []


class IdleTtl(unittest.TestCase):
    def test_seconds_or_the_default(self):
        with mock.patch.dict(os.environ, {"DESK_TTL": "5"}):
            self.assertEqual(runs.idle_ttl(), 5)
        with mock.patch.dict(os.environ, {"DESK_TTL": ""}):
            self.assertEqual(runs.idle_ttl(), 7200)

    def test_anything_else_is_desks_error_and_only_where_it_is_used(self):
        with mock.patch.dict(os.environ, {"DESK_TTL": "2h"}), self.assertRaisesRegex(DeskError, "DESK_TTL.*'2h'"):
            runs.idle_ttl()


class RunFile(unittest.TestCase):
    def test_commands_side_by_side_keep_each_others_changes(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.runs.RUNS", Path(tmp)):
            first = runs.Run(id="r1", image="fedora-44-gnome", domain="desk-r1", ssh_port=1, user="tester",
                             created=1.0)
            first.dir.mkdir()
            first.save()
            # Two commands that loaded the run before either wrote: desk clock and desk shot.
            clock, shot = runs.load("r1"), runs.load("r1")
            with clock.edit() as r:
                r.clock_offset = -7200.0
            shot.touch()
            paths = {shot.next_shot_path(), runs.load("r1").next_shot_path()}
            self.assertEqual(len(paths), 2)
            saved = runs.load("r1")
            self.assertEqual((saved.clock_offset, saved.shots), (-7200.0, 2))
            self.assertEqual(shot.clock_offset, -7200.0)  # taken over by the object too

    def test_a_command_stuck_with_the_run_file_is_not_waited_for_ever(self):
        import fcntl
        import itertools

        from desk.config import Busy

        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.runs.RUNS", Path(tmp)), \
                mock.patch("desk.runs.HOME", Path(tmp)):
            run = runs.Run(id="r1", image="fedora-44-gnome", domain="desk-r1", ssh_port=1, user="tester", created=1.0)
            run.dir.mkdir()
            run.save()
            with open(run.dir / ".run.lock", "a+") as other:  # as a stopped desk process holds it
                fcntl.flock(other, fcntl.LOCK_EX)
                with mock.patch("desk.runs.time.monotonic", side_effect=itertools.count(0, 30)), \
                        mock.patch("desk.runs.time.sleep"), mock.patch("sys.stderr"), \
                        self.assertRaisesRegex(Busy, "another command changing run r1"):
                    run.touch()


class RunNames(unittest.TestCase):
    def test_only_names_that_stay_in_the_runs_directory(self):
        for bad in ("a/b", "../x", "", ".hidden", "with space", "x" * 41):
            with self.subTest(bad=bad), self.assertRaisesRegex(DeskError, "run names are"):
                runs.up(mock.Mock(), run_id=bad)
        for good in ("ab12cd", "selftest-0f3a9c", "my_run-2", "f44.test"):
            self.assertEqual(runs._checked_id(good), good)

    def test_runs_named_before_the_check_are_still_found_but_nothing_outside(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch("desk.runs.RUNS", Path(tmp) / "runs"):
            old = runs.Run(id="my test", image="fedora-44-gnome", domain="desk-my test", ssh_port=1, user="tester",
                           created=1.0)
            old.dir.mkdir(parents=True)
            old.save()
            self.assertEqual([r.id for r in runs.all_runs()], ["my test"])
            with mock.patch.object(runs.Run, "hold"), mock.patch.object(runs.Run, "log_event"):
                self.assertEqual(runs.resolve("my test").id, "my test")
            for bad in ("../runs/my test", "..", "."):
                with self.subTest(bad=bad), self.assertRaisesRegex(DeskError, "no run"):
                    runs.resolve(bad)


class LiveDomain(unittest.TestCase):
    def test_a_domain_destroyed_meanwhile_is_not_running(self):
        import libvirt

        gone = mock.Mock()
        gone.isActive.side_effect = libvirt.libvirtError("Domain not found: no domain with matching uuid")
        run = runs.Run(id="r1", image="fedora-44-gnome", domain="desk-r1", ssh_port=1, user="tester", created=1.0)
        with mock.patch("desk.runs.lookup", return_value=gone):
            self.assertIsNone(run.live_domain())


class Gc(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for target, value in (("desk.runs.RUNS", self.home / "runs"), ("desk.runs.HOME", self.home),
                              ("desk.evidence.REPORTS", self.home / "reports"),
                              ("desk.runs.conn", NoDomains), ("desk.runs.lookup", lambda name: None)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def run_idle_for(self, run_id: str, hours: float) -> runs.Run:
        then = time.time() - hours * 3600
        run = runs.Run(id=run_id, image="fedora-44-gnome", domain=f"desk-{run_id}", ssh_port=1, user="tester",
                       created=then, last_used=then)
        (run.dir / "shots").mkdir(parents=True)
        (run.dir / "shots" / "0001.png").write_bytes(b"png")
        run.save()
        run.log_event(argv=["shot"])
        run.log_event(shot=str(run.dir / "shots" / "0001.png"))
        return run

    def test_an_idle_run_leaves_a_report_behind(self):
        old, fresh = self.run_idle_for("old", 3), self.run_idle_for("fresh", 0.1)
        removed = runs.gc_idle(verbose=False)
        self.assertEqual(len(removed), 1)
        self.assertRegex(removed[0], r"^old \(stopped, idle 3\.0 h\); report: .*/reports/old/report\.md$")
        self.assertFalse(old.dir.exists())
        self.assertTrue(fresh.dir.exists())
        report = (self.home / "reports" / "old" / "report.md").read_text()
        self.assertIn("desk gc takes the run down (stopped, idle 3.0 h)", report)
        self.assertIn("shots/0001.png", report)
        self.assertTrue((self.home / "reports" / "old" / "shots" / "0001.png").exists())

    def test_a_run_reported_before_is_not_reported_again(self):
        old = self.run_idle_for("old", 3)
        report = evidence.collect(old) / "report.md"  # desk down --keep wrote it then
        report.with_name("summary.json").unlink()  # a report by an earlier release
        # The run's last command before it, gc's own line after it.
        os.utime(old.dir / "log.jsonl", (time.time() - 10,) * 2)
        os.utime(report, (time.time() - 5,) * 2)
        written = report.stat().st_mtime
        runs.gc_idle(verbose=False)
        self.assertFalse(old.dir.exists())
        self.assertEqual([p.name for p in (self.home / "reports").iterdir()], ["old"])
        self.assertEqual(report.stat().st_mtime, written)

    def test_summary_checks_the_video_after_the_copy(self):
        run = self.run_idle_for("movie", 3)
        run.log_event(record="start")
        run.log_event(record="stop", video="video-1.webm", seconds=2)
        (run.dir / "videos").mkdir()
        (run.dir / "videos" / "video-1.webm").write_bytes(b"video")
        with (
            mock.patch("desk.record.save_videos", side_effect=OSError("quota")),
            mock.patch("sys.stderr"),
        ):
            out, _ = evidence.finish(run, stopped=True)
        missing = json.loads((out / "summary.json").read_text())["evidence"]["missing"]
        self.assertEqual(missing["video"], 1)
        self.assertEqual(missing["video_copy"], 1)
        out, _ = evidence.finish(run, stopped=True)
        self.assertEqual(
            json.loads((out / "summary.json").read_text())["evidence"]["missing"],
            {"guest_logs": 1},
        )

    def test_an_earlier_run_of_the_same_name_does_not_count_as_its_report(self):
        yesterday = self.home / "reports" / "old"
        yesterday.mkdir(parents=True)
        os.utime(yesterday, (time.time() - 86400,) * 2)
        self.run_idle_for("old", 3)
        self.assertRegex(runs.gc_idle(verbose=False)[0], "report: ")
        self.assertEqual(len(list((self.home / "reports").iterdir())), 2)

    def test_old_reports_go_on_the_way(self):
        reports = self.home / "reports"
        for name, days in (("stale", 15), ("recent", 13)):
            (reports / name).mkdir(parents=True)
            os.utime(reports / name, (time.time() - days * 86400,) * 2)
        runs.gc_idle(verbose=False)
        self.assertEqual([p.name for p in reports.iterdir()], ["recent"])

    def test_a_run_whose_owner_came_back_meanwhile_stays(self):
        old = self.run_idle_for("old", 3)

        def collect_slowly(run, diff=False, *, deferred):
            runs.load(run.id).touch()  # desk shot -r old, while the report is written
            return self.home / "reports" / run.id

        with mock.patch("desk.evidence.collect", collect_slowly):
            self.assertEqual(runs.gc_idle(verbose=False), [])
        self.assertTrue((old.dir / "run.json").exists())

    def capture(self, run):
        store = Store(run)
        path = store.files("s1") / "capture.pml"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"complete trace")
        digest = sha256(path.read_bytes()).hexdigest()
        session = Session(
            "s1", "procmon", run.id, run.created, state="stopped", complete=True
        )
        session.artifacts.append(
            dict(
                name=path.name,
                path=str(path),
                sha256=digest,
                guest_sha256=digest,
                transferred=True,
                verified=True,
            )
        )
        store.save(session)
        return path

    def procmon(self, run, csv=True):
        store = Store(run)
        session = Session(
            "s1", "procmon", run.id, run.created, state="stopped", complete=True
        )
        store.files("s1").mkdir(parents=True)
        for suffix, data in (("pml", b"full trace"), ("csv", b"csv export")):
            if suffix == "csv" and not csv:
                continue
            path = store.files("s1") / f"procmon.{suffix}"
            path.write_bytes(data)
            digest = sha256(data).hexdigest()
            session.artifacts.append(
                dict(
                    name=path.name,
                    path=str(path),
                    required=suffix == "pml",
                    sha256=digest,
                    guest_sha256=digest,
                    bytes=len(data),
                    guest_bytes=len(data),
                    transferred=True,
                    verified=True,
                )
            )
        store.save(session)
        run.log_event(
            observe="stop",
            session="s1",
            provider="procmon",
            complete=True,
            artifacts=[a["name"] for a in session.artifacts],
        )
        return session

    def test_first_gc_requires_the_pml_in_its_own_place(self):
        for damage in ("omitted", "empty", "redirected", "unverified", "stale"):
            with (
                self.subTest(damage=damage),
                mock.patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                run = self.run_idle_for(damage, 3)
                session = self.procmon(run)
                pml, csv = session.artifacts
                trace = Path(pml["path"])
                if damage == "omitted":
                    session.artifacts.remove(pml)
                elif damage == "empty":
                    session.artifacts.clear()
                elif damage == "redirected":
                    pml["path"] = csv["path"]
                elif damage == "unverified":
                    pml["verified"] = False
                else:
                    pml["guest_sha256"] = csv["sha256"]
                Store(run).save(session)
                self.assertEqual(runs.gc_idle(False), [])
                self.assertIn("s1.json", err.getvalue())
                self.assertIn(f"desk down {damage} --recovered", err.getvalue())
                self.assertEqual(sha256(trace.read_bytes()).hexdigest(), pml["sha256"])
                self.assertFalse((evidence.REPORTS / damage).exists())
                evidence.recovered(run)

    def test_first_gc_keeps_verified_files_with_or_without_csv(self):
        for csv in (False, True):
            run = self.run_idle_for(f"trace-{csv}", 3)
            self.procmon(run, csv)
            self.assertEqual(len(runs.gc_idle(False)), 1)
            self.assertFalse(run.dir.exists())
            out = evidence.REPORTS / run.id
            session = json.loads((out / "observe.json").read_text())["sessions"][0]
            self.assertTrue(session["complete"])
            self.assertEqual(len(session["artifacts"]), 1 + csv)
            for a in session["artifacts"]:
                self.assertTrue(a["verified"])
                self.assertEqual(
                    sha256((out / a["report_path"]).read_bytes()).hexdigest(),
                    a["guest_sha256"],
                )

    def test_an_unrecognized_csv_format_does_not_invalidate_an_intact_log(self):
        run = self.run_idle_for("optional", 3)
        session = self.procmon(run)
        session.artifacts[1]["verified"] = False
        Store(run).save(session)
        self.assertEqual(len(runs.gc_idle(False)), 1)
        out = evidence.REPORTS / run.id
        result = json.loads((out / "observe.json").read_text())["sessions"][0]
        self.assertTrue(result["complete"])
        self.assertFalse(result["artifacts"][1]["verified"])
        self.assertEqual(
            (out / result["artifacts"][1]["report_path"]).read_bytes(), b"csv export"
        )

    def test_same_size_substitution_is_not_a_verified_report(self):
        for stage in ("source", "incomplete", "report"):
            with self.subTest(stage=stage):
                run = self.run_idle_for(stage, 3)
                pml, csv = self.procmon(run).artifacts
                if stage != "report":
                    if stage == "incomplete":
                        with Store(run).edit("s1") as session:
                            session.complete = False
                    Path(pml["path"]).write_bytes(Path(csv["path"]).read_bytes())
                    self.assertTrue(observe.needs_recovery(run))
                    out = evidence.collect(run)
                else:

                    def replace(src, dest):
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(b"csv export")

                    with (
                        mock.patch("desk.observe.report._keep", replace),
                        mock.patch("sys.stderr"),
                    ):
                        self.assertEqual(runs.gc_idle(False), [])
                    out = evidence.REPORTS / run.id
                    self.assertEqual(Path(pml["path"]).read_bytes(), b"full trace")
                session = json.loads((out / "observe.json").read_text())["sessions"][0]
                self.assertFalse(session["complete"])
                self.assertFalse(session["artifacts"][0]["verified"])
                self.assertIsNone(session["artifacts"][0]["report_path"])
                md = (out / "report.md").read_text()
                self.assertNotIn("stopped, complete", md)
                self.assertNotIn("(procmon): complete", md)
                self.assertIn("SHA-256", md)
                self.assertFalse(evidence.reported(run))
                evidence.recovered(run)

    def test_damaged_trace_does_not_block_idle_cleanup_or_report_retention(self):
        run = self.run_idle_for("damaged", 3)
        broken = self.run_idle_for("broken", 3)
        other_trace = self.capture(broken)
        metadata = broken.dir / "run.json"
        original = metadata.read_bytes()
        metadata.write_text("[]")
        trace = self.capture(run)
        store = Store(run)
        complete = store.load("s1")
        damaged = store.load("s1")
        del damaged.artifacts[0]["name"]
        store.save(damaged)
        timeline = (run.dir / "log.jsonl").read_bytes()
        idle = self.run_idle_for("idle", 3)
        busy = self.run_idle_for("busy", 3)
        reports = evidence.REPORTS
        for name in ("damaged", "damaged-123", "broken-1", "expired"):
            out = reports / name
            out.mkdir(parents=True)
            (out / "report.md").write_text("existing report")
            os.utime(out, (time.time() - 15 * 86400,) * 2)

        self.assertTrue(observe.needs_recovery(run))
        self.assertFalse(evidence.reported(run))
        with (
            busy.exclusive() as held,
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertTrue(held)
            removed = runs.gc_idle(verbose=False)
            self.assertEqual(len(removed), 1)
            self.assertIn("idle (stopped", removed[0])
            self.assertFalse(idle.dir.exists())
            self.assertIn(
                "desk gc takes the run down", (reports / "idle/report.md").read_text()
            )
            self.assertFalse((reports / "expired").exists())
            for text in (
                str(metadata),
                "expected an object",
                "run damaged",
                "s1.json",
                "artifacts[0].name",
                "recover files from",
                "desk down damaged --recovered",
            ):
                self.assertIn(text, err.getvalue())
            for _ in range(3):
                self.assertEqual(runs.gc_idle(verbose=False), [])
            with ThreadPoolExecutor(2) as pool:
                checks = [pool.submit(runs.gc_idle, False) for _ in range(2)]
                self.assertEqual([c.result(timeout=5) for c in checks], [[], []])
            self.assertEqual(runs.load(busy.id).last_used, busy.last_used)
            self.assertEqual((run.dir / "log.jsonl").read_bytes(), timeline)
            self.assertCountEqual(
                [p.name for p in reports.iterdir()],
                ["damaged", "damaged-123", "broken-1", "idle"],
            )
            self.assertEqual(other_trace.read_bytes(), b"complete trace")
            metadata.write_bytes(original)
            runs.load(broken.id).touch()
            saved = shutil.copy2(trace, self.home / "saved.pml")
            self.assertEqual(
                sha256(saved.read_bytes()).hexdigest(),
                complete.artifacts[0]["guest_sha256"],
            )
            store.save(complete)
            self.assertEqual(
                runs.gc_idle(verbose=False), []
            )  # repairing the description is not acknowledgement
            evidence.recovered(runs.load(run.id))
            self.assertFalse(run.dir.exists())
            runs.gc_idle(verbose=False)
            self.assertEqual(list(reports.iterdir()), [reports / "idle"])

    def test_bad_artifacts_are_not_an_empty_capture_without_a_marker(self):
        run = self.run_idle_for("bad", 3)
        trace = self.capture(run)
        store = Store(run)
        session = store.load("s1")
        for value, reason in (
            ({}, "artifacts must be a list"),
            (None, "artifacts must be a list"),
            ("", "artifacts must be a list"),
            ([None], "artifacts[0] must be an object"),
            ([{"path": str(trace)}], "artifacts[0].name"),
            ([{"path": str(trace), "name": "../x"}], "artifacts[0].name"),
            ([{"path": [], "name": trace.name}], "artifacts[0].path"),
        ):
            session.artifacts = value
            store.save(session)
            with (
                self.subTest(value=value),
                mock.patch.object(Path, "touch", side_effect=OSError("quota")),
                mock.patch("sys.stderr", new_callable=io.StringIO) as err,
            ):
                with self.assertRaises(DeskError) as raised:
                    evidence.finish(run, stopped=True)
                self.assertEqual(runs.gc_idle(verbose=False), [])
                for text in ("run bad", "s1.json", reason, "desk down bad --recovered"):
                    self.assertIn(text, str(raised.exception))
                    self.assertIn(text, err.getvalue())
                self.assertFalse((run.dir / ".observation-recovery").exists())
                self.assertTrue(observe.needs_recovery(runs.load(run.id)))
                self.assertEqual(trace.read_bytes(), b"complete trace")
                self.assertFalse(evidence.REPORTS.exists())

    def test_live_teardown_reports_the_good_session_and_names_the_damaged_one(self):
        run = self.run_idle_for("mixed", 3)
        trace = self.capture(run)
        store = Store(run)
        bad = Session(
            "s2", "procmon", run.id, run.created, state="stopped", complete=True
        )
        bad.artifacts = {}
        store.save(bad)
        live = mock.Mock()
        live.XMLDesc.return_value = str(run.dir / "disk.qcow2")
        live.destroy.side_effect = lambda: setattr(live.isActive, "return_value", False)
        with (
            mock.patch("desk.runs.lookup", return_value=live),
            mock.patch("desk.evidence.guest_problems", return_value={}),
            mock.patch("sys.stderr"),
            self.assertRaisesRegex(
                DeskError, "s2.json.*artifacts must be a list.*down mixed --recovered"
            ),
        ):
            evidence.finish(run)
        live.destroy.assert_called_once()
        out = evidence.REPORTS / run.id
        self.assertIn("s2.json", (out / "report.md").read_text())
        self.assertEqual(
            (out / "observe/s1/capture.pml").read_bytes(), trace.read_bytes()
        )
        missing = json.loads((out / "summary.json").read_text())["evidence"]["missing"]
        self.assertEqual(missing["observation_metadata"], 1)
        bad.artifacts = []
        store.save(bad)
        self.assertFalse(evidence.reported(run))
        self.assertEqual(runs.gc_idle(verbose=False), [])
        evidence.recovered(run)

    def test_gc_preserves_a_complete_trace_that_could_not_be_reported(self):
        run = self.run_idle_for("old", 3)
        trace = self.capture(run)
        live = mock.Mock()
        live.XMLDesc.return_value = str(run.dir / "disk.qcow2")
        live.destroy.side_effect = lambda: setattr(live.isActive, "return_value", False)

        def partial(src, dest):
            dest.write_bytes(b"short")
            raise OSError("quota")

        with (
            mock.patch("desk.runs.lookup", return_value=live),
            mock.patch("desk.evidence.guest_problems", return_value={}),
            mock.patch("os.link", side_effect=OSError("cross-device link")),
            mock.patch("shutil.copy2", side_effect=partial),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertEqual(runs.gc_idle(verbose=False), [])
        live.destroy.assert_called_once()
        for text in (
            "capture.pml",
            "quota",
            str(run.dir / "observe"),
            "desk down old --recovered",
        ):
            self.assertIn(text, err.getvalue())
        out = evidence.REPORTS / run.id
        self.assertIn("quota", (out / "copy-errors.txt").read_text())
        self.assertEqual(list((out / "observe/s1").iterdir()), [])
        self.assertTrue(Store(run).load("s1").complete)
        self.assertTrue(observe.needs_recovery(run))
        self.assertFalse(evidence.reported(run))
        timeline = (run.dir / "log.jsonl").read_bytes()
        os.utime(out, (time.time() - 15 * 86400,) * 2)
        for _ in range(3):
            self.assertEqual(runs.gc_idle(verbose=False), [])
        with ThreadPoolExecutor(2) as pool:
            checks = [pool.submit(runs.gc_idle, False) for _ in range(2)]
            self.assertEqual([c.result(timeout=5) for c in checks], [[], []])
        self.assertEqual((run.dir / "log.jsonl").read_bytes(), timeline)
        self.assertEqual(list(evidence.REPORTS.iterdir()), [out])
        saved = shutil.copy2(trace, self.home / "saved.pml")
        self.assertEqual(
            sha256(saved.read_bytes()).hexdigest(),
            Store(run).load("s1").artifacts[0]["guest_sha256"],
        )
        evidence.recovered(run)
        self.assertFalse(run.dir.exists())
        runs.gc_idle(verbose=False)
        self.assertFalse(out.exists())

    def test_partial_report_without_either_failure_marker_stays_protected(self):
        run = self.run_idle_for("old", 3)
        trace = self.capture(run)
        write = Path.write_text

        def no_space(path, *args, **kwargs):
            if path.name == "copy-errors.txt":
                raise OSError("quota")
            return write(path, *args, **kwargs)

        def partial(src, dest):
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"short")
            raise OSError("quota")

        with (
            mock.patch("desk.observe.report._keep", partial),
            mock.patch.object(Path, "write_text", no_space),
            mock.patch.object(Path, "touch", side_effect=OSError("quota")),
            mock.patch("sys.stderr"),
            self.assertRaisesRegex(DeskError, "capture.pml.*quota.*--recovered"),
        ):
            evidence.finish(run, stopped=True)
        out = evidence.REPORTS / run.id
        self.assertFalse((out / "copy-errors.txt").exists())
        self.assertFalse((run.dir / ".observation-recovery").exists())
        self.assertTrue(observe.needs_recovery(runs.load(run.id)))
        self.assertEqual(runs.gc_idle(verbose=False), [])
        self.assertEqual(trace.read_bytes(), b"complete trace")
        self.assertEqual(list(evidence.REPORTS.iterdir()), [out])
        evidence.recovered(run)

    def test_a_report_index_alone_is_not_proof_of_a_complete_copy(self):
        run = self.run_idle_for("old", 3)
        trace = self.capture(run)
        out = evidence.collect(run)
        dest = out / "observe/s1/capture.pml"
        dest.unlink()
        for bad in (b"short", b"x" * trace.stat().st_size):
            dest.write_bytes(bad)
            self.assertTrue(observe.needs_recovery(runs.load(run.id)))
            self.assertFalse(evidence.reported(run))
            self.assertEqual(runs.gc_idle(verbose=False), [])
            self.assertEqual(trace.read_bytes(), b"complete trace")
        self.assertEqual(list(evidence.REPORTS.iterdir()), [out])
        evidence.recovered(run)

    def test_complete_report_allows_idle_cleanup_with_or_without_hard_links(self):
        for name in ("link", "copy"):
            run = self.run_idle_for(name, 3)
            trace = self.capture(run)
            if name == "copy":
                with mock.patch("os.link", side_effect=OSError("cross-device link")):
                    out = evidence.collect(run)
            else:
                out = evidence.collect(run)
            self.assertTrue(evidence.reported(run))
            self.assertEqual(len(runs.gc_idle(verbose=False)), 1)
            self.assertFalse(trace.exists())
            self.assertEqual(
                (out / "observe/s1/capture.pml").read_bytes(), b"complete trace"
            )

    def test_an_earlier_copy_does_not_hide_a_failed_teardown_without_a_marker(self):
        run = self.run_idle_for("old", 3)
        self.capture(run)
        earlier = evidence.collect(run)
        os.utime(earlier / "observe.json", (time.time() - 10,) * 2)
        with (
            mock.patch("desk.observe.report._keep", side_effect=OSError("quota")),
            mock.patch.object(Path, "touch", side_effect=OSError("quota")),
            mock.patch("sys.stderr"),
            self.assertRaisesRegex(DeskError, "--recovered"),
        ):
            evidence.finish(run, stopped=True)
        self.assertTrue(observe.needs_recovery(run))
        self.assertFalse(evidence.reported(run))
        self.assertEqual(runs.gc_idle(verbose=False), [])
        self.assertEqual(len(list(evidence.REPORTS.iterdir())), 2)
        evidence.recovered(run)

    def test_a_numeric_suffix_in_another_runs_name_is_not_a_failed_report(self):
        run = self.run_idle_for("demo", 3)
        self.capture(run)
        other = self.run_idle_for("demo-2", 1)
        self.capture(other).write_bytes(b"another trace")
        evidence.collect(other)
        self.assertFalse(observe.needs_recovery(run))
        self.assertEqual(len(runs.gc_idle(verbose=False)), 1)
        self.assertFalse(run.dir.exists())

    def test_legacy_recovery_keeps_matching_files_and_reports_despite_a_stale_timeline(self):
        run = self.run_idle_for("old", 3)
        store = Store(run)
        for sid in ("s1", "s2"):
            session = Session(sid, "procmon", run.id, run.created, state="stopped", complete=sid == "s1")
            if not session.complete:
                session.error = "collecting stopped: KeyboardInterrupt"
            store.files(sid).mkdir(parents=True)
            for name in ("capture.pml", "capture.csv"):
                path = store.files(sid) / name
                path.write_bytes(f"{sid}-{name}".encode())
                digest = sha256(path.read_bytes()).hexdigest()
                session.artifacts.append(dict(name=name, path=str(path), sha256=digest, guest_sha256=digest,
                                              transferred=True, verified=True))
            store.save(session)
        reports = [evidence.collect(run), evidence.collect(run)]
        for report in reports:
            os.utime(report, (time.time() - 15 * 86400,) * 2)
        run.log_event(gc="desk gc takes the run down")
        timeline = (run.dir / "log.jsonl").read_bytes()
        for _ in range(3):
            self.assertEqual(runs.gc_idle(verbose=False), [])
        self.assertEqual((run.dir / "log.jsonl").read_bytes(), timeline)
        self.assertCountEqual(evidence.REPORTS.iterdir(), reports)
        self.assertFalse(store.load("s2").complete)
        for s in store.all():
            for a in s.artifacts:
                for root in [run.dir, *reports]:
                    path = root / "observe" / s.id / a["name"]
                    self.assertEqual(sha256(path.read_bytes()).hexdigest(), a["guest_sha256"])
        with self.assertRaisesRegex(DeskError, "down old --recovered"):
            evidence.finish(run, report=False)
        evidence.recovered(run)
        self.assertEqual(runs.all_runs(), [])
        self.assertCountEqual(evidence.REPORTS.iterdir(), reports)

    def test_two_collectors_only_log_and_report_an_incomplete_run_once(self):
        run = self.run_idle_for("old", 3)
        live = mock.Mock()
        live.XMLDesc.return_value = str(run.dir / "disk.qcow2")
        live.destroy.side_effect = lambda: setattr(live.isActive, "return_value", False)

        def while_locked(*args):
            self.assertEqual(runs.gc_idle(verbose=False), [])
            return ["observation interrupted"]

        with (
            mock.patch("desk.runs.lookup", return_value=live),
            mock.patch("sys.stderr"),
            mock.patch("desk.evidence.guest_problems", return_value={}),
            mock.patch("desk.observe.collect_all", side_effect=while_locked),
        ):
            runs.gc_idle(verbose=False)
            runs.gc_idle(verbose=False)
        live.destroy.assert_called_once()
        self.assertEqual(
            sum("gc" in json.loads(line) for line in (run.dir / "log.jsonl").read_text().splitlines()),
            1,
        )
        self.assertEqual(list(evidence.REPORTS.iterdir()), [evidence.REPORTS / run.id])

    def test_unreadable_session_or_orphaned_files_cannot_be_collected_as_an_empty_run(self):
        run = self.run_idle_for("old", 3)
        sessions = run.dir / "observe" / "sessions"
        sessions.mkdir(parents=True)
        damaged = sessions / "s1.json"
        damaged.write_text("{")
        with (
            mock.patch("desk.evidence.os.open", side_effect=OSError("quota")),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            self.assertEqual(runs.gc_idle(verbose=False), [])
            self.assertIn("s1.json", err.getvalue())
            self.assertIn("desk down old --recovered", err.getvalue())
        self.assertFalse((run.dir / ".observation-recovery").exists())
        damaged.unlink()
        (sessions.parent / "s1").mkdir()
        with run.edit() as old:
            old.last_used = 0
        self.assertEqual(runs.gc_idle(verbose=False), [])
        self.assertEqual(runs.load(run.id).last_used, 0)

    def test_a_report_that_cannot_be_written_leaves_the_files_it_would_be_made_of(self):
        old = self.run_idle_for("old", 3)
        with mock.patch("desk.evidence.collect", side_effect=KeyError("name")), mock.patch("sys.stderr"):
            report, _ = evidence.finish(old, stopped=True)
        self.assertIsNone(report)
        self.assertTrue((old.dir / "shots" / "0001.png").exists())

    def test_one_teardown_at_a_time(self):
        old = self.run_idle_for("old", 3)

        def second_down(run, diff=False, *, deferred):
            with self.assertRaisesRegex(runs.DeskError, "being taken down by another"):
                evidence.finish(run)
            return self.home / "reports" / run.id

        with mock.patch("desk.evidence.collect", second_down):
            evidence.finish(old, stopped=True)
        self.assertFalse(old.dir.exists())
        with self.assertRaisesRegex(runs.DeskError, "gone already"):
            evidence.finish(old)


class WarmupDomain:
    def __init__(self, home: Path):
        self.xml = (f"<domain><devices><disk device='disk'><source file='{home}/warm/fedora-44-gnome."
                    "20261013-021139/disk.qcow2'/></disk></devices></domain>")
        self.destroyed = False

    def name(self):
        return "desk-warm-fedora-44-gnome-20261013-021139"

    def XMLDesc(self, _flags):
        return self.xml

    def destroy(self):
        self.destroyed = True


class GcWarmups(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.dom = WarmupDomain(self.home)
        conn = mock.Mock()
        conn.listAllDomains.return_value = [self.dom]
        for target, value in (("desk.runs.RUNS", self.home / "runs"), ("desk.runs.HOME", self.home),
                              ("desk.config.WARM", self.home / "warm"), ("desk.runs.conn", lambda: conn)):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_spared_while_somebody_warms_the_image(self):
        import fcntl

        with open(self.home / ".lock-fedora-44-gnome", "a+") as warming:
            fcntl.flock(warming, fcntl.LOCK_EX)
            self.assertEqual(runs.gc(verbose=False), [])
        self.assertFalse(self.dom.destroyed)

    def test_destroyed_when_nobody_does(self):
        self.assertEqual(runs.gc(verbose=False), ["abandoned warm-up domain desk-warm-fedora-44-gnome-20261013-021139"])
        self.assertTrue(self.dom.destroyed)


class ColdReason(unittest.TestCase):
    def test_no_warm_state_and_an_outdated_one(self):
        from desk.config import load_image

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            spec = load_image("fedora-44-gnome")
            with mock.patch("desk.config.WARM", home / "warm"), mock.patch("desk.config.BASE", home / "base"):
                self.assertIn("no warm state", runs.cold_reason(spec))
                (home / "warm" / "fedora-44-gnome").mkdir(parents=True)
                (home / "warm" / "fedora-44-gnome" / "memory.save").write_bytes(b"")
                (home / "warm" / "fedora-44-gnome" / "meta.json").write_text('{"base": "/some/other/build"}')
                (home / "base" / "fedora-44-gnome").mkdir(parents=True)
                self.assertIn("predates its base image", runs.cold_reason(spec))
                base = str((home / "base" / "fedora-44-gnome").resolve())
                # Made by a desk that did not record its guest's time zone and layout.
                (home / "warm" / "fedora-44-gnome" / "meta.json").write_text(json.dumps({"base": base}))
                self.assertIn("does not say which time zone and keyboard layout", runs.cold_reason(spec))
                self.assertFalse(runs.warm_is_current(spec))

    def test_a_warm_state_held_by_a_run_and_one_without_a_uuid(self):
        from desk.config import load_image

        with tempfile.TemporaryDirectory() as tmp:
            spec = load_image("fedora-44-gnome")
            (Path(tmp) / "memory.save").write_bytes(b"")
            saved = mock.Mock()
            with mock.patch("desk.runs.warm_stale", return_value=None), \
                    mock.patch("desk.runs.conn", return_value=saved), \
                    mock.patch("desk.runs.uuid_active", return_value=True) as active:
                saved.saveImageGetXMLDesc.return_value = "<domain><uuid>8a1c</uuid></domain>"
                self.assertEqual(runs.cold_reason(spec, Path(tmp)), "warm state of fedora-44-gnome is in use by another run")
                active.assert_called_once_with("8a1c")
                saved.saveImageGetXMLDesc.return_value = "<domain><name>desk-x</name></domain>"
                with self.assertRaisesRegex(DeskError, r"names no domain UUID .*\(desk image warm fedora-44-gnome --force\)"):
                    runs.cold_reason(spec, Path(tmp))


class Up(unittest.TestCase):
    """The state lock is held until the domain runs, and not while its guest boots."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.events = []
        base = self.home / "base" / "fedora-44-gnome"
        base.mkdir(parents=True)
        (base / "domain.xml").write_text("<domain/>")

        def held(what):
            return lambda *a, **k: self.events.append((what, bool(runs._locked.get(self.home / ".lock"))))

        conn = self.conn = mock.Mock()
        conn.createXML.side_effect = held("domain started")
        conn.listAllDomains.return_value = []
        for target, value in (
                ("desk.runs.RUNS", self.home / "runs"), ("desk.runs.HOME", self.home),
                ("desk.config.BASE", self.home / "base"), ("desk.config.WARM", self.home / "warm"),
                ("desk.runs.conn", lambda: conn), ("desk.runs.lookup", lambda name: None),
                ("desk.runs.check_memory", lambda spec: None), ("desk.maintain.check_usable", lambda spec: []),
                ("desk.runs._gc_idle_in_background", lambda: None),
                ("desk.runs.qemu_img_overlay", lambda backing, overlay: overlay.write_bytes(b"")),
                ("desk.runs.reflink_copy", lambda src, dst: dst.write_bytes(b"")),
                ("desk.runs.prepare_domain_xml", lambda *a, **k: "<domain/>"), ("desk.runs.free_port", lambda: 1),
                ("desk.runs.guest.wait_ssh", held("waiting for the guest")),
                ("desk.runs.guest.wait_ready", held("waiting for the session")),
                ("desk.runs.images.provision", held("provisioning")), ("desk.steps.run_prepare", held("preparing"))):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_refused_overlay_after_build_never_starts_a_domain_or_leaves_a_disk(self):
        from contextlib import redirect_stderr, redirect_stdout

        from desk import scenario, virt

        path = self.home / "check.toml"
        path.write_text(
            'image = "fedora-44-gnome"\n[build]\nrun = "mkdir built"\n'
            '[[step]]\nhost = ["test", "-d", "built"]\n'
        )
        tool = self.home / "qemu-img"
        tool.write_text("""#!/bin/sh
echo partial > "$9"
echo "overlay refused" >&2
exit 1
""")
        tool.chmod(0o755)
        out = io.StringIO()
        with (
            mock.patch.dict(os.environ, PATH=f"{self.home}:{os.environ['PATH']}"),
            mock.patch("desk.runs.qemu_img_overlay", virt.qemu_img_overlay),
            redirect_stdout(out),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(scenario.run_repeat(path, 2), 2)
        self.assertIn("0 of 2 runs counted", out.getvalue())
        self.assertIn("NOT CHECKED: VM did not start", out.getvalue())
        self.assertIn("overlay refused", out.getvalue())
        self.conn.createXML.assert_not_called()
        self.conn.restoreFlags.assert_not_called()
        self.assertEqual(list((self.home / "runs").iterdir()), [])

    def test_lock_given_back_once_the_domain_runs(self):
        from desk.config import load_image

        with mock.patch("sys.stdout"):
            run = runs.up(load_image("fedora-44-gnome"), run_id="t")
        self.assertEqual(self.events, [("domain started", True), ("waiting for the guest", False),
                                       ("waiting for the session", False), ("provisioning", False),
                                       ("preparing", False)])
        self.assertTrue(run.ready)
        start = evidence.startup(run)
        self.assertEqual(
            (start["kind"], start["reason"], start["source"]),
            ("cold", "missing", "manual"),
        )
        self.assertGreaterEqual(start["wait_seconds"], 0)
        self.assertGreaterEqual(start["prepare_seconds"], 0)
        self.assertTrue(run.in_use())  # held by this process, so gc leaves it to it
        self.assertFalse(runs._locked)

    def test_the_owner_is_the_session_in_the_environment_at_up(self):
        from desk.config import load_image

        for i, (session, owner) in enumerate((("s-1", "s-1"), (None, None), ("", None))):
            with self.subTest(session=session), mock.patch.dict(os.environ), mock.patch("sys.stdout"):
                os.environ.pop("AGENT_SESSION", None)
                if session is not None:
                    os.environ["AGENT_SESSION"] = session
                runs.up(load_image("fedora-44-gnome"), run_id=f"t{i}")
                self.assertEqual(json.loads((self.home / "runs" / f"t{i}" / "run.json").read_text())["owner"], owner)

    def test_other_sizes_than_the_warm_states_boot_cold(self):
        from dataclasses import replace

        from desk.config import load_image

        spec = load_image("fedora-44-gnome")
        warm = self.home / "warm" / "fedora-44-gnome"
        warm.mkdir(parents=True)
        (warm / "memory.save").write_bytes(b"")
        (warm / "meta.json").write_text(json.dumps({"base": str((self.home / "base" / "fedora-44-gnome").resolve()),
                                                    "timezone": "UTC", "layout": "us"}))
        self.conn.saveImageGetXMLDesc.return_value = ("<domain><name>desk-warm-x</name><uuid>u</uuid>"
                                                      "<memory unit='KiB'>4194304</memory><vcpu>4</vcpu></domain>")
        prepared = mock.Mock(return_value="<domain/>")
        with mock.patch("desk.runs.uuid_active", return_value=False), mock.patch("desk.runs.prepare_domain_xml", prepared), \
                mock.patch("sys.stdout") as out:
            runs.up(replace(spec, memory_mib=8192), run_id="t")
        self.assertIn("booting cold: the warm state has 4096 MiB and 4 vCPUs, this run 8192 MiB and 4",
                      "".join(c.args[0] for c in out.write.call_args_list))
        self.conn.restoreFlags.assert_not_called()
        self.assertEqual(self.events[0], ("domain started", True))
        self.assertEqual((prepared.call_args.kwargs["memory_mib"], prepared.call_args.kwargs["vcpus"]), (8192, 4))

    def test_shared_memory_boots_cold_whatever_warm_state_there_is(self):
        from desk.config import load_image

        spec = load_image("fedora-44-gnome")
        warm = self.home / "warm" / "fedora-44-gnome"
        warm.mkdir(parents=True)
        (warm / "memory.save").write_bytes(b"")
        prepared = mock.Mock(return_value="<domain/>")
        with mock.patch("desk.runs.prepare_domain_xml", prepared), mock.patch("sys.stdout") as out:
            runs.up(spec, run_id="t", shared_memory=True)
        self.assertIn("booting cold: the warm state's RAM is not shared memory",
                      "".join(c.args[0] for c in out.write.call_args_list))
        self.conn.restoreFlags.assert_not_called()
        self.assertTrue(prepared.call_args.kwargs["shared_memory"])
        self.assertTrue(runs.load("t").shared_memory)

    def test_the_usbvfiod_controller_boots_cold_with_shared_memory_and_comes_after_the_guest_is_ready(self):
        from desk.config import load_image

        spec = load_image("fedora-44-gnome")
        warm = self.home / "warm" / "fedora-44-gnome"
        warm.mkdir(parents=True)
        (warm / "memory.save").write_bytes(b"")
        prepared = mock.Mock(return_value="<domain/>")
        held = lambda what: lambda *a, **k: self.events.append((what, False))  # noqa: E731
        with mock.patch("desk.runs.prepare_domain_xml", prepared), mock.patch("sys.stdout") as out, \
                mock.patch("desk.usbvfiod.start", side_effect=held("server started")) as start, \
                mock.patch("desk.usbvfiod.attach_controller", side_effect=held("controller added")) as add:
            run = runs.up(spec, run_id="t", usbvfiod=True)
        self.assertEqual([e for e, _ in self.events],
                         ["server started", "domain started", "waiting for the guest", "waiting for the session",
                          "provisioning", "preparing", "controller added"])
        start.assert_called_once_with(run)
        self.assertEqual(add.call_args.args[0], run)
        self.assertIn("booting cold: the warm state's RAM is not shared memory, which the usbvfiod controller needs",
                      "".join(c.args[0] for c in out.write.call_args_list))
        self.conn.restoreFlags.assert_not_called()
        self.assertTrue(prepared.call_args.kwargs["shared_memory"])
        self.assertTrue(runs.load("t").shared_memory)

    def test_a_run_without_the_controller_never_touches_usbvfiod(self):
        from desk.config import load_image

        with mock.patch("sys.stdout"), mock.patch("desk.usbvfiod.start") as start, \
                mock.patch("desk.usbvfiod.attach_controller") as add:
            runs.up(load_image("fedora-44-gnome"), run_id="t")
        start.assert_not_called()
        add.assert_not_called()

    @staticmethod
    def noted(run, then=None):
        """What usbvfiod.start does before it waits for the server: note it in run.json."""
        with run.edit() as r:
            r.usbvfiod = {"pid": 1, "vfio": "v", "hotplug": "h", "log": "l", "pcap": "p", "bus": ""}
        if then:
            raise then

    def test_a_server_that_does_not_start_leaves_no_domain_and_no_server(self):
        from desk.config import load_image

        with mock.patch("sys.stdout"), mock.patch("sys.stderr"), mock.patch(
                "desk.usbvfiod.start", side_effect=lambda run: self.noted(run, DeskError("usbvfiod ended"))), \
                mock.patch("desk.usbvfiod.alive", return_value=False), \
                mock.patch("desk.usbvfiod.stop") as stop, self.assertRaisesRegex(DeskError, "usbvfiod ended"):
            runs.up(load_image("fedora-44-gnome"), run_id="t", usbvfiod=True)
        self.conn.createXML.assert_not_called()
        stop.assert_called_once()
        self.assertTrue((self.home / "runs" / "t").exists())  # kept, with the log

    def test_a_controller_that_cannot_be_added_takes_the_run_down_and_stops_the_server_after_the_domain(self):
        from desk.config import load_image

        order = []
        dom = mock.Mock()
        dom.isActive.return_value = True
        dom.XMLDesc.return_value = str(self.home / "runs" / "t" / "disk.qcow2")
        dom.destroy.side_effect = lambda: order.append("domain destroyed")
        self.conn.createXML.return_value = dom
        with mock.patch("sys.stdout"), mock.patch("sys.stderr"), mock.patch("desk.runs.lookup", return_value=dom), \
                mock.patch("desk.usbvfiod.start", side_effect=self.noted), \
                mock.patch("desk.usbvfiod.attach_controller", side_effect=DeskError("no PCIe port")), \
                mock.patch("desk.display.screenshot", side_effect=DeskError("no screen")), \
                mock.patch("desk.usbvfiod.stop", side_effect=lambda run: order.append("server stopped")), \
                mock.patch("desk.usbvfiod.alive", return_value=True), \
                mock.patch("desk.runs.Run.live_domain", return_value=dom), \
                self.assertRaisesRegex(DeskError, "no PCIe port"):
            runs.up(load_image("fedora-44-gnome"), run_id="t", usbvfiod=True)
        self.assertEqual(order, ["domain destroyed", "server stopped"])

    def test_a_run_that_provisions_keeps_the_images_zone_and_layout(self):
        from dataclasses import replace

        from desk.config import load_image

        with mock.patch("sys.stdout"):
            run = runs.up(replace(load_image("fedora-44-gnome"), timezone="Asia/Kolkata", layout="pl"), run_id="t")
        self.assertIn(("provisioning", False), self.events)
        self.assertEqual((runs.load("t").timezone, runs.load("t").layout), ("Asia/Kolkata", "pl"))
        self.assertEqual(run.timezone, "Asia/Kolkata")

    def test_a_run_from_a_warm_build_keeps_the_zone_and_layout_it_was_made_with(self):
        from dataclasses import replace

        from desk import images
        from desk.config import load_image

        warm = self.home / "warm" / "fedora-44-gnome"
        warm.mkdir(parents=True)
        (warm / images.PROVISIONED).write_bytes(b"")
        (warm / "VARS.qcow2").write_bytes(b"")
        (warm / "meta.json").write_text(json.dumps({"base": str((self.home / "base" / "fedora-44-gnome").resolve()),
                                                    "timezone": "America/New_York", "layout": "us"}))
        # config.toml says otherwise now; the guest has what its build was provisioned with.
        spec = replace(load_image("fedora-44-gnome"), timezone="Asia/Kolkata", layout="pl")
        with mock.patch("sys.stdout"):
            runs.up(spec, run_id="t", cold=True)
        self.assertNotIn(("provisioning", False), self.events)
        self.assertEqual((runs.load("t").timezone, runs.load("t").layout), ("America/New_York", "us"))

    def test_a_warm_build_that_does_not_say_what_its_guest_has_is_provisioned_again(self):
        from desk import images
        from desk.config import load_image

        warm = self.home / "warm" / "fedora-44-gnome"
        warm.mkdir(parents=True)
        (warm / images.PROVISIONED).write_bytes(b"")
        (warm / "meta.json").write_text(json.dumps({"base": str((self.home / "base" / "fedora-44-gnome").resolve())}))
        with mock.patch("sys.stdout"):
            runs.up(load_image("fedora-44-gnome"), run_id="t", cold=True)
        self.assertIn(("provisioning", False), self.events)

    def derived(self):
        """A derived image whose build is BASE/xlu, with the source's settings (fedora-44-gnome)."""
        from desk import config

        definition = config.IMAGES / "xlu.toml"
        definition.write_text('derived_from = "fedora-44-gnome"\n')
        self.addCleanup(definition.unlink)
        base = self.home / "base" / "xlu"
        base.mkdir()
        (base / "domain.xml").write_text("<domain>of xlu</domain>")
        (base / "meta.json").write_text(json.dumps({"timezone": "Europe/Warsaw", "layout": "pl"}))
        # Warm state of the source, which a derived image must not take for its own.
        warm = self.home / "warm" / "xlu"
        warm.mkdir(parents=True)
        (warm / "memory.save").write_bytes(b"")
        return config.load_image("xlu")

    def test_a_derived_image_boots_cold_from_its_own_disk_and_is_not_provisioned_again(self):
        spec = self.derived()
        overlay = mock.Mock(side_effect=lambda backing, overlay: overlay.write_bytes(b""))
        copied = mock.Mock(side_effect=lambda src, dst: dst.write_bytes(b""))
        prepared = mock.Mock(return_value="<domain/>")
        with mock.patch("desk.runs.qemu_img_overlay", overlay), mock.patch("desk.runs.reflink_copy", copied), \
                mock.patch("desk.runs.prepare_domain_xml", prepared), mock.patch("sys.stdout") as out:
            run = runs.up(spec, run_id="t")
        base = (self.home / "base" / "xlu").resolve()
        overlay.assert_called_once_with(base / "disk.qcow2", self.home / "runs" / "t" / "disk.qcow2")
        copied.assert_called_once_with(base / "VARS.qcow2", self.home / "runs" / "t" / "VARS.qcow2")
        self.assertEqual(prepared.call_args.args[0], "<domain>of xlu</domain>")
        self.assertFalse(prepared.call_args.kwargs["keep_uuid"])
        shown = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("booting cold: a derived image has no warm state", shown)
        self.assertNotIn("desk image warm", shown)
        self.conn.restoreFlags.assert_not_called()
        # Cold, but not provisioned: the disk holds what provisioning and the run it was saved from did.
        self.assertEqual([e for e, _ in self.events],
                         ["domain started", "waiting for the guest", "waiting for the session", "preparing"])
        self.assertTrue(run.ready)
        self.assertEqual(run.domain, "desk-t")
        # The zone and layout of the guest as the build says, not config.toml's of today.
        self.assertEqual((runs.load("t").timezone, runs.load("t").layout), ("Europe/Warsaw", "pl"))

    def test_a_derived_image_with_the_usbvfiod_controller_says_why_it_boots_cold_once(self):
        spec = self.derived()
        overlay = mock.Mock(side_effect=lambda backing, overlay: overlay.write_bytes(b""))
        prepared = mock.Mock(return_value="<domain/>")
        held = lambda what: lambda *a, **k: self.events.append((what, False))  # noqa: E731
        with mock.patch("desk.runs.qemu_img_overlay", overlay), mock.patch("desk.runs.prepare_domain_xml", prepared), \
                mock.patch("sys.stdout") as out, \
                mock.patch("desk.usbvfiod.start", side_effect=held("server started")), \
                mock.patch("desk.usbvfiod.attach_controller", side_effect=held("controller added")):
            runs.up(spec, run_id="t", usbvfiod=True)
        self.assertEqual(overlay.call_args.args[0], (self.home / "base" / "xlu").resolve() / "disk.qcow2")
        shown = "".join(c.args[0] for c in out.write.call_args_list)
        self.assertIn("booting cold: a derived image has no warm state", shown)
        self.assertNotIn("RAM is not shared memory", shown)
        self.assertEqual([e for e, _ in self.events],
                         ["server started", "domain started", "waiting for the guest", "waiting for the session",
                          "preparing", "controller added"])
        self.assertTrue(prepared.call_args.kwargs["shared_memory"])
        self.conn.restoreFlags.assert_not_called()

    def test_a_derived_image_asked_to_boot_cold_does_not_say_so(self):
        spec = self.derived()
        with mock.patch("sys.stdout") as out:
            runs.up(spec, run_id="t", cold=True)
        self.assertNotIn("booting cold", "".join(c.args[0] for c in out.write.call_args_list))
        self.assertNotIn(("provisioning", False), self.events)

    def test_a_derived_image_has_no_warm_state_to_restore_or_to_wait_for(self):
        spec = self.derived()
        self.assertEqual(runs.cold_reason(spec), "a derived image has no warm state")
        self.assertEqual(runs.warm_meta(spec)["layout"], "pl")

    def test_a_derived_image_whose_build_is_gone_says_so(self):
        spec = self.derived()
        shutil.rmtree(self.home / "base" / "xlu")
        with self.assertRaisesRegex(DeskError, "the saved disk of xlu is missing.*desk image save makes a new one"):
            runs.up(spec, run_id="t")

    def test_a_start_that_fails_gives_the_lock_back_too(self):
        from desk.config import load_image

        with mock.patch("desk.runs.guest.wait_ssh", side_effect=runs.DeskError("SSH on port 1 not reachable")), \
                mock.patch("sys.stdout"), self.assertRaises(runs.DeskError):
            runs.up(load_image("fedora-44-gnome"), run_id="t")
        self.assertFalse(runs._locked)
        with runs.state_lock():
            pass


class Memory(unittest.TestCase):
    """Guests that are still booting have not taken the memory they will take."""

    def booting(self, run_id: str, domain: str, ready: float, max_mib: int, rss_mib: int):
        dom = mock.Mock()
        dom.maxMemory.return_value = max_mib * 1024
        dom.memoryStats.return_value = {"rss": rss_mib * 1024}
        return mock.Mock(id=run_id, domain=domain, ready=ready, live_domain=lambda: dom)

    def test_promised(self):
        fleet = [
            self.booting("a", "desk-a", 0.0, 6144, 1024),                    # booting cold: 5120 to come
            self.booting("b", "desk-b", 1.0, 4096, 2048),                    # handed over: as MemAvailable has it
            self.booting("c", "desk-warm-fedora-44-gnome-1", 0.0, 4096, 512),  # restored: its memory is loaded
            mock.Mock(id="d", domain="desk-d", ready=0.0, live_domain=lambda: None),  # a start that failed
        ]
        with mock.patch("desk.runs.all_runs", return_value=fleet):
            self.assertEqual(runs._promised_mib(), 5120)

    def test_a_second_cold_boot_does_not_count_the_firsts_memory_as_free(self):
        from desk.config import load_image

        spec = load_image("fedora-44-gnome")
        need = spec.memory_mib + runs.HOST_RESERVE_MIB
        first = [self.booting("a", "desk-a", 0.0, spec.memory_mib, 200)]
        with mock.patch("desk.runs._mem_available_mib", return_value=need + 500):
            with mock.patch("desk.runs.all_runs", return_value=[]):
                runs.check_memory(spec)
            with mock.patch("desk.runs.all_runs", return_value=first), self.assertRaisesRegex(runs.DeskError, "memory"):
                runs.check_memory(spec)


class Locks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / ".lock"
        patch = mock.patch("desk.runs.HOME", Path(tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_held_again_by_what_the_holder_calls(self):
        with runs._flock(self.path, "the test", 1):
            self.assertIn("pid", self.path.read_text())
            with runs._flock(self.path, "the test", 1):
                pass
            self.assertEqual(runs._locked[self.path], 1)
        self.assertNotIn(self.path, runs._locked)
        self.assertEqual(self.path.read_text(), "")

    def test_waiting_ends_and_names_the_holder(self):
        import fcntl

        with open(self.path, "a+") as other:  # another open file: as another process holds it
            fcntl.flock(other, fcntl.LOCK_EX)
            other.write("desk up windows-11 (pid 1, since 03:00:00)")
            other.flush()
            with mock.patch("sys.stderr"), self.assertRaisesRegex(runs.DeskError, r"held by desk up windows-11 \(pid 1"):
                with runs._flock(self.path, "the test", 0.2):
                    self.fail("got a lock somebody else holds")
        with runs._flock(self.path, "the test", 1):
            pass


class PruneVersions(unittest.TestCase):
    def test_nothing_is_deleted_while_a_run_disk_cannot_be_read(self):
        def unreachable():
            raise AssertionError("went on to look for builds to delete")

        with tempfile.TemporaryDirectory() as tmp:
            disk = Path(tmp) / "runs" / "kept" / "disk.qcow2"
            disk.parent.mkdir(parents=True)
            disk.write_bytes(b"")
            # As when qemu-img cannot read it (half deleted, qemu-img itself failing).
            with mock.patch("desk.runs.RUNS", Path(tmp) / "runs"), mock.patch("desk.runs.conn", unreachable), \
                    mock.patch("desk.virt.backing_files", return_value=[]), mock.patch("sys.stderr"):
                self.assertEqual(runs.prune_versions(verbose=False), [])

    def test_the_base_under_a_warm_up_that_runs_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old, new = (home / "base" / f"fedora-44-gnome.2026100{i}-000000" for i in (1, 2))
            warming = home / "warm" / "fedora-44-gnome-pl.20261003-000000"
            for d in (old, new, warming):
                d.mkdir(parents=True)
                (d / "disk.qcow2").write_bytes(b"")
            (home / "base" / "fedora-44-gnome").symlink_to(new)  # rebuilt while the variant warms up
            xml = f"<domain><devices><disk><source file='{warming / 'disk.qcow2'}'/></disk></devices></domain>"
            chains = {warming / "disk.qcow2": [warming / "disk.qcow2", old / "disk.qcow2"]}
            domain = mock.Mock(XMLDesc=lambda _flags: xml)
            with mock.patch("desk.runs.RUNS", home / "runs"), mock.patch("desk.runs.HOME", home), \
                    mock.patch("desk.config.BASE", home / "base"), mock.patch("desk.config.WARM", home / "warm"), \
                    mock.patch("desk.config.list_images", return_value=["fedora-44-gnome"]), \
                    mock.patch("desk.runs.conn", return_value=mock.Mock(listAllDomains=lambda _f: [domain])), \
                    mock.patch("desk.virt.backing_files", side_effect=lambda f: chains.get(f, [f])):
                self.assertEqual(runs.prune_versions(verbose=False), [])
            self.assertTrue(old.exists())

    def test_old_builds_of_a_derived_image_go_like_any_others_and_its_current_one_stays(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            old, new = (home / "base" / f"xlu.2026100{i}-000000" for i in (1, 2))
            for d in (old, new):
                d.mkdir(parents=True)
                (d / "disk.qcow2").write_bytes(b"")
            (home / "base" / "xlu").symlink_to(new)
            with mock.patch("desk.runs.RUNS", home / "runs"), mock.patch("desk.runs.HOME", home), \
                    mock.patch("desk.config.BASE", home / "base"), mock.patch("desk.config.WARM", home / "warm"), \
                    mock.patch("desk.config.list_images", return_value=["xlu"]), \
                    mock.patch("desk.runs.conn", return_value=mock.Mock(listAllDomains=lambda _f: [])):
                self.assertEqual(runs.prune_versions(verbose=False), [str(old.resolve())])
            self.assertFalse(old.exists())
            self.assertTrue((new / "disk.qcow2").exists())


class AbandonedWarmup(unittest.TestCase):
    def xml(self, disk: Path) -> str:
        return f"<domain><devices><disk device='disk'><source file='{disk}'/></disk></devices></domain>"

    def test_only_a_warm_up_guest_is_one(self):
        from desk.config import RUNS, WARM

        name = "desk-warm-openwrt-25.12-20261013-021139"
        warming = self.xml(WARM / "openwrt-25.12.20261013-021139" / "disk.qcow2")
        self.assertEqual(runs.abandoned_warmup(name, warming), "openwrt-25.12")
        # A run restored from that warm state has its name, and is somebody's.
        self.assertIsNone(runs.abandoned_warmup(name, self.xml(RUNS / "ab12cd" / "disk.qcow2")))
        self.assertIsNone(runs.abandoned_warmup("desk-ab12cd", warming))

    def test_so_is_the_guest_of_install_scripts(self):
        from desk.config import BASE, WARM

        name = "desk-install-arch-kde-20261025-020452"
        self.assertEqual(runs.abandoned_warmup(name, self.xml(BASE / "arch-kde.20261025-020452" / "disk.qcow2")),
                         "arch-kde")
        self.assertIsNone(runs.abandoned_warmup(name, self.xml(WARM / "arch-kde.20261025-020452" / "disk.qcow2")))


if __name__ == "__main__":
    unittest.main()

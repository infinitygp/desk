import json
import os
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from desk import cli, measure, runs
from desk.config import DeskError
from desk.measure import Reading, sample


class HostConditions(unittest.TestCase):
    def test_command_finishes_during_a_read(self):
        for end in (990, 1010):
            stop = threading.Event()
            report = dict(started=1, before=[], during=[])

            totals = iter([0, 500, 1000, end])

            def readings(run, totals=totals, stop=stop, end=end):
                total = next(totals)
                if total == 1000:
                    stop.set()
                return Reading(0, total, 0, None, 0, ["other"] if total == end else [])

            with (
                mock.patch.object(measure, "INTERVAL", 0),
                mock.patch.object(measure, "read", side_effect=readings),
                mock.patch.object(measure.virt, "close"),
            ):
                measure.watch(None, 10, 1, threading.Event(), stop, report, 0)
            if end < 1000:
                self.assertIn("backwards", report["error"])
            else:
                self.assertEqual(report["during"][-1]["reasons"], ["other_vms"])

    def test_only_the_measurement_domain_is_subtracted(self):
        first = Reading(0, 0, 0, 17, 0, [])
        last = Reading(60, 200, 40 / os.sysconf("SC_CLK_TCK"), 17, 0, [])
        point = sample(first, last, 10, 1)
        self.assertEqual(point["cpu_percent"], 10)
        self.assertEqual(point["reasons"], [])
        busy = replace(last, busy=61, pressure=5, others=["another"])
        self.assertEqual(sample(first, busy, 10, 5)["reasons"], ["cpu", "memory", "other_vms"])
        for invalid in (first, replace(last, domain_id=18), replace(last, busy=0)):
            with self.assertRaises(DeskError):
                sample(first, invalid, 10, 1)

    def test_missing_psi_is_not_zero_pressure(self):
        for data in ("some avg60=0.0", "full avg60=nan", "full avg60=bad"):
            with (
                mock.patch.object(Path, "read_text", return_value=data),
                self.assertRaises(ValueError),
            ):
                runs.memory_pressure()

    def test_reused_name_does_not_exclude_another_vm(self):
        run = mock.Mock(domain="warm")
        run.match_domain.return_value = None
        dom = mock.Mock()
        dom.name.return_value = "warm"
        with mock.patch.object(measure.virt, "conn") as conn:
            conn.return_value.listAllDomains.return_value = [dom]
            with self.assertRaisesRegex(DeskError, "not active"):
                measure.read(run)


class Measure(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.output = Path(folder.name) / "host.json"
        self.marker = Path(folder.name) / "starts"

    def invoke(self, readings, expected, *args):
        command = [
            sys.executable,
            "-c",
            "import os,sys; open(sys.argv[1],'a').write(os.environ['DESK_RUN']); sys.exit(1)",
            str(self.marker),
        ]
        with (
            mock.patch.object(measure.runs, "resolve", return_value=mock.Mock(created=5)) as resolve,
            mock.patch.object(measure, "INTERVAL", 0.02),
            mock.patch.object(measure, "read", side_effect=readings),
            mock.patch("sys.stderr"),
            self.assertRaises(SystemExit) as result,
        ):
            cli.main(
                [
                    "-r",
                    "vm",
                    "measure",
                    "-o",
                    str(self.output),
                    "--wait",
                    "1",
                    *args,
                    "--",
                    *command,
                ]
            )
        resolve.assert_called_once_with("vm", activity=False)
        self.assertEqual(result.exception.code, expected)
        return json.loads(self.output.read_text())

    def test_wait_then_start_once_and_pass_through_failure(self):
        def readings(run):
            self.tick += 1
            return Reading(0, self.tick * 100, 0, 1, 0, ["other"] if self.tick < 5 else [])

        self.tick = 0
        report = self.invoke(readings, 1)
        self.assertEqual(report["status"], "measured")
        self.assertEqual(self.marker.read_text(), "vm")
        self.assertEqual(report["before"][0]["reasons"], ["other_vms"])
        self.assertGreaterEqual(report["wait_seconds"], 0.08)
        self.assertGreaterEqual(report["duration_seconds"], 0)
        self.assertTrue(report["during"])

    def test_timeout_does_not_launch(self):
        def readings(run):
            self.tick += 1
            return Reading(self.tick, self.tick, 0, 1, 0, [])

        self.tick = 0
        report = self.invoke(readings, 2)
        self.assertIn("cpu", report["error"])
        self.assertNotIn("duration_seconds", report)
        self.assertFalse(self.marker.exists())

    def test_missing_reading_before_and_during(self):
        for started in (False, True):
            points = [Reading(0, i, 0, 1, 0, []) for i in range(2)] if started else []
            report = self.invoke([*points, OSError("no counters")], 2)
            self.assertEqual(report["status"], "unavailable")
            self.assertIn("no counters", report["error"])
            self.assertEqual(self.marker.exists(), started)
            self.output.unlink()

    def test_disturbance_is_not_a_product_failure(self):
        def readings(run):
            self.tick += 1
            return Reading(0, self.tick, 0, 1, 3 if self.tick > 2 else 0, [])

        self.tick = 0
        report = self.invoke(readings, 2)
        self.assertEqual(report["status"], "disturbed")
        self.assertEqual(report["exit_code"], 1)
        self.assertEqual(report["during"][0]["reasons"], ["memory"])
        self.assertGreater(report["during"][0]["seconds"], 0)
        self.assertEqual(self.marker.read_text(), "vm")

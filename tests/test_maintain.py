import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from desk import config, images, maintain, runs
from desk.config import Busy, DeskError, load_image

DAY = 86400


class Families(unittest.TestCase):
    def test_variants_go_with_their_base(self):
        fams = maintain.families()
        self.assertEqual(fams["fedora-44-gnome"][0], "fedora-44-gnome")
        self.assertIn("fedora-44-gnome-cockpit", fams["fedora-44-gnome"])
        self.assertNotIn("fedora-44-gnome-cockpit", fams)
        self.assertEqual(fams["windows-11"], ["windows-11"])

    def test_a_definition_that_cannot_be_read_does_not_stop_the_others(self):
        def load(name):
            if name == "arch-gnome":
                raise DeskError("images/arch-gnome.toml: not valid TOML")
            return load_image(name)

        with mock.patch("desk.maintain.load_image", load):
            broken = {}
            fams = maintain.families(broken)
            self.assertEqual(broken, {"arch-gnome": "images/arch-gnome.toml: not valid TOML"})
            self.assertIn("fedora-44-gnome", fams)
            self.assertNotIn("arch-gnome", fams)
            with self.assertRaises(DeskError):
                maintain.families()
            # The unattended run goes on with the rest and ends as failed: desk's failure, not a check's.
            with mock.patch("desk.maintain.selected", return_value=[]), mock.patch("desk.maintain._log"), \
                    self.assertRaisesRegex(DeskError, "not every image"):
                maintain.maintain(dry_run=True)


class Due(unittest.TestCase):
    """What makes `desk maintain` reinstall an image or warm it up again."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for target in ("desk.maintain.BASE", "desk.config.BASE"):
            self.patch(target, self.home / "base")
        for target in ("desk.maintain.WARM", "desk.config.WARM"):
            self.patch(target, self.home / "warm")
        self.spec = load_image("windows-11")

    def patch(self, target, value):
        p = mock.patch(target, value)
        p.start()
        self.addCleanup(p.stop)

    def build(self, root: str, age_days: float = 0, *, name=None, **meta) -> Path:
        name = name or self.spec.name
        number = len(images.versions(self.home / root, name)) + 1
        d = self.home / root / f"{name}.202610{number:02d}-030000"
        d.mkdir(parents=True)
        (d / "disk.qcow2").write_bytes(b"")
        (d / "meta.json").write_text(
            json.dumps({"created": time.time() - age_days * DAY, **meta})
        )
        images.promote(self.home / root / name, d)
        return d

    def test_base(self):
        self.assertEqual(maintain.base_reasons(self.spec, [self.spec]), ["not built"])
        self.build("base", fingerprint=images.install_fingerprint(self.spec))
        self.assertEqual(maintain.base_reasons(self.spec, [self.spec]), [])
        self.build("base", fingerprint="of another definition")
        self.assertEqual(maintain.base_reasons(self.spec, [self.spec]), ["install definition changed"])

    def test_base_by_age(self):
        fedora = load_image("fedora-44-gnome")
        d = self.home / "base" / "fedora-44-gnome.20261001-030000"
        d.mkdir(parents=True)
        (d / "disk.qcow2").write_bytes(b"")
        (d / "meta.json").write_text(json.dumps({"created": time.time() - 30 * DAY,
                                                 "fingerprint": images.install_fingerprint(fedora)}))
        images.promote(self.home / "base" / "fedora-44-gnome", d)
        self.assertEqual(maintain.base_reasons(fedora, [fedora]), ["base is 30 days old"])

    def test_licence(self):
        base = self.build("base", fingerprint=images.install_fingerprint(self.spec))
        warm = self.build("warm", base=str(base), expires=time.time() + 5 * DAY)
        (warm / "memory.save").write_bytes(b"")
        self.assertEqual(maintain.base_reasons(self.spec, [self.spec]), ["licence runs out in 5 days"])
        self.assertEqual(maintain.check_usable(self.spec),
                         ["the licence of windows-11 runs out in 5 days (desk maintain reinstalls it)"])

    def test_windows_releases_renew_independently(self):
        self.patch("desk.config.IMAGES", self.home / "images")
        for name, days in (("windows-11", 60), ("windows-11.25h2", 5)):
            config.add_image(name, None, [], {})
            self.spec = load_image(name)
            base = self.build("base", fingerprint=images.install_fingerprint(self.spec))
            warm = self.build("warm", base=str(base), expires=time.time() + days * DAY)
            (warm / "memory.save").touch()
        self.assertEqual(maintain.families(), {"windows-11": ["windows-11"], "windows-11.25h2": ["windows-11.25h2"]})
        newer = load_image("windows-11")
        self.assertTrue(newer.expiry)
        self.assertEqual(self.spec.expiry, newer.expiry)
        self.assertEqual(maintain.base_reasons(newer, [newer]), [])
        self.assertEqual(maintain.base_reasons(self.spec, [self.spec]), ["licence runs out in 5 days"])
        self.assertEqual(images.versions(config.BASE, newer.name), [newer.base_dir.resolve()])

    def windows_variant(self, name):
        self.patch("desk.config.IMAGES", self.home / "images")
        self.patch("desk.config.BLOCK_ROOTS", (config.IMAGES_DIR, self.home))
        addon = self.home / "addons" / "sample"
        addon.mkdir(parents=True, exist_ok=True)
        (addon / "block.toml").write_text('distros = ["windows"]\n')
        _, variant = config.add_image(name, None, ["sample"], {})
        self.spec = load_image(name)
        return self.build(
            "base", fingerprint=images.install_fingerprint(self.spec)
        ), variant

    def saved_state(self, name, base, days):
        spec = load_image(name)
        warm = self.build(
            "warm",
            name=name,
            base=str(base),
            expires=time.time() + days * DAY,
            timezone=spec.timezone,
            layout=spec.layout,
            fingerprint=images.warm_fingerprint(spec),
        )
        (warm / "memory.save").touch()
        (warm / images.PROVISIONED).touch()

    def plan(self, only=None):
        with (
            mock.patch.object(maintain, "_log") as log,
            mock.patch.object(images, "build") as build,
            mock.patch.object(images, "warm") as warm,
            mock.patch("desk.selftest.run_selftest") as test,
        ):
            self.assertTrue(maintain.maintain(only=only, dry_run=True))
        build.assert_not_called()
        warm.assert_not_called()
        test.assert_not_called()
        return [call.args[0] for call in log.call_args_list]

    def test_variant_alone_renews_its_windows_release(self):
        for name in ("windows-11", "windows-11.25h2"):
            base, variant = self.windows_variant(name)
            self.saved_state(variant, base, 5)
            due = f"- {name}: new install (licence runs out in 5 days)"
            self.assertIn(due, self.plan())
            self.assertEqual(self.plan(variant), [due])
            self.assertIn("runs out in 5 days", maintain.check_usable(self.spec)[0])
            self.saved_state(name, base, 60)
            self.assertEqual(self.plan(variant), [due])
            self.assertIn("runs out in 5 days", maintain.check_usable(self.spec)[0])

    def test_earliest_licence_of_this_install_only(self):
        name = "windows-11"
        base, variant = self.windows_variant(name)
        self.saved_state(name, base, 60)
        self.saved_state(variant, base, 5)
        self.assertEqual(
            self.plan(), [f"- {name}: new install (licence runs out in 5 days)"]
        )
        config.write_image("copy", {"derived_from": variant})
        self.build("base", name="copy", expires=time.time() + DAY)
        self.saved_state(variant, base, 60)
        self.assertEqual(
            self.plan(), [f"- {name}, {variant}: up to date, selftest only"]
        )
        self.saved_state(name, base, 3)
        self.assertIn(
            "runs out in 3 days", maintain.check_usable(load_image(variant))[0]
        )
        self.assertEqual(
            self.plan(variant), [f"- {name}: new install (licence runs out in 3 days)"]
        )
        new = self.build("base", fingerprint=images.install_fingerprint(self.spec))
        self.saved_state(variant, new, 60)
        self.assertEqual(
            self.plan(), [f"- {name}: new warm state (base build changed)"]
        )

    def test_an_expired_licence_stops_runs(self):
        base = self.build("base")
        warm = self.build("warm", base=str(base), expires=time.time() - 3 * DAY)
        (warm / "memory.save").write_bytes(b"")
        with self.assertRaisesRegex(DeskError, "ran out 3 days ago"):
            maintain.check_usable(self.spec)

    def test_warm(self):
        self.assertEqual(maintain.warm_reasons(self.spec), ["no warm state"])
        base = self.build("base")
        made = dict(base=str(base), fingerprint=images.warm_fingerprint(self.spec), timezone=self.spec.timezone,
                    layout=self.spec.layout)
        warm = self.build("warm", **made)
        self.assertEqual(maintain.warm_reasons(self.spec), ["no warm state"])  # no saved memory yet
        (warm / "memory.save").write_bytes(b"")
        # Made before cold runs booted the provisioned disk.
        self.assertEqual(maintain.warm_reasons(self.spec), ["no provisioned disk for cold runs"])
        (warm / images.PROVISIONED).write_bytes(b"")
        self.assertEqual(maintain.warm_reasons(self.spec), [])
        # Saved by a warm-up that had the install's USB keyboard (Windows).
        keyboards = "<domain><devices><input type='keyboard' bus='usb'/><input type='keyboard' bus='ps2'/></devices></domain>"
        (base / "domain.xml").write_text(keyboards)
        saved = mock.Mock(**{"saveImageGetXMLDesc.return_value": keyboards})
        with mock.patch("desk.maintain.conn", return_value=saved):
            self.assertEqual(maintain.warm_reasons(self.spec), ["saved with the install's USB keyboard, which loses keys"])
            saved.saveImageGetXMLDesc.return_value = keyboards.replace("<input type='keyboard' bus='usb'/>", "")
            self.assertEqual(maintain.warm_reasons(self.spec), [])
        (base / "domain.xml").unlink()
        # config.toml or the host's zone changed since.
        meta = json.loads((warm / "meta.json").read_text())
        (warm / "meta.json").write_text(json.dumps({**meta, "timezone": "Asia/Kolkata"}))
        self.assertEqual(maintain.warm_reasons(self.spec),
                         [f"guests get {self.spec.timezone} and the {self.spec.layout} layout now"])
        (warm / "meta.json").write_text(json.dumps({k: v for k, v in meta.items() if k not in ("timezone", "layout")}))
        self.assertEqual(maintain.warm_reasons(self.spec), ["made before desk recorded its guest's time zone and layout"])
        (warm / "meta.json").write_text(json.dumps(meta))
        self.build("base")
        self.assertEqual(maintain.warm_reasons(self.spec), ["base build changed"])

    def test_only_images_in_use_here_are_looked_after(self):
        family = ["windows-11", "windows-11-pl"]
        # Nothing built: a timer must not install it; naming it does.
        self.assertEqual(maintain.selected("windows-11", family, None), [])
        self.assertEqual(maintain.selected("windows-11", family, "windows-11"), ["windows-11"])
        self.assertEqual(maintain.selected("windows-11", family, "windows-11-pl"), ["windows-11-pl"])
        # Installed, but no warm state anywhere: nobody uses it yet.
        self.build("base")
        self.assertEqual(maintain.selected("windows-11", family, None), [])
        # In use: renewed, and only the variants that are in use with it.
        self.build("warm")
        self.assertEqual(maintain.selected("windows-11", family, None), ["windows-11"])
        self.assertEqual(maintain.selected("windows-11", family, "windows-11-pl"), family)

    def test_a_failed_maintenance_is_shown_until_a_newer_warm_state(self):
        warm = self.build("warm", age_days=2)
        (warm / "memory.save").write_bytes(b"")
        failed = {"windows-11": {"maintain": {"t": time.time() - DAY, "ok": False, "note": "selftest of windows-11 failed"}}}
        with mock.patch("desk.maintain.load_status", return_value=failed):
            self.assertIn("selftest of windows-11 failed", maintain.check_usable(self.spec)[0])
            self.build("warm")
            self.assertEqual(maintain.check_usable(self.spec), [])


class Derived(unittest.TestCase):
    """An image saved from a run is never installed or warmed again: that would replace what was saved."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / "images").mkdir()
        (self.home / "images" / "windows-11.toml").write_text('distro = "windows-11"\n')
        (self.home / "images" / "xlu.toml").write_text('derived_from = "windows-11"\n')
        for target, value in (("desk.config.IMAGES", self.home / "images"), ("desk.maintain.BASE", self.home / "base"),
                              ("desk.config.BASE", self.home / "base"), ("desk.maintain.WARM", self.home / "warm"),
                              ("desk.config.WARM", self.home / "warm")):
            patch = mock.patch(target, value)
            patch.start()
            self.addCleanup(patch.stop)

    def saved(self, expires: float | None) -> Path:
        d = self.home / "base" / "xlu.20261001-030000"
        d.mkdir(parents=True)
        (d / "disk.qcow2").write_bytes(b"")
        # Another definition than today's: a rebuild would be due for any other image.
        (d / "meta.json").write_text(json.dumps({"created": time.time() - 400 * DAY, "fingerprint": "of the past",
                                                 **({"expires": expires} if expires else {})}))
        images.promote(self.home / "base" / "xlu", d)
        return d

    def test_it_is_in_no_family(self):
        self.assertEqual(maintain.families(), {"windows-11": ["windows-11"]})

    def test_maintain_looks_after_the_others_and_names_it_when_asked(self):
        self.saved(None)
        with mock.patch("desk.maintain.selected", return_value=["windows-11"]) as selected, \
                mock.patch("desk.maintain._family", return_value=(s for s in ["- windows-11: up to date"])) as family, \
                mock.patch("desk.maintain.images.build") as build, mock.patch("desk.maintain.images.warm") as warm, \
                mock.patch("desk.maintain._log"):
            self.assertTrue(maintain.maintain(dry_run=True))
            self.assertEqual([c.args[0] for c in selected.call_args_list], ["windows-11"])
            self.assertEqual([c.args[0] for c in family.call_args_list], ["windows-11"])
            with self.assertRaisesRegex(DeskError, "xlu is derived from windows-11: desk maintain never renews a disk "
                                                   "that was saved from a run.*maintain --only windows-11"):
                maintain.maintain(only="xlu", dry_run=True)
        build.assert_not_called()
        warm.assert_not_called()

    def test_its_licence_is_the_one_its_build_says_not_a_warm_states(self):
        spec = load_image("xlu")
        self.assertIsNone(maintain.days_left(spec))
        self.assertEqual(maintain.check_usable(spec), [])
        self.saved(time.time() + 5 * DAY)
        self.assertAlmostEqual(maintain.days_left(spec), 5, delta=0.01)
        self.assertEqual(maintain.check_usable(spec),
                         ["the licence of xlu runs out in 5 days (desk maintain does not renew a derived image; renew "
                          "windows-11 with desk maintain --only windows-11 and save a new xlu from a run of it with "
                          "desk image save)"])

    def test_an_expired_licence_stops_runs_and_says_what_renews_it(self):
        self.saved(time.time() - 3 * DAY)
        with self.assertRaisesRegex(DeskError, "licence of xlu ran out 3 days ago.*Desk maintain does not renew a "
                                               "derived image; renew windows-11 with desk maintain --only windows-11"):
            maintain.check_usable(load_image("xlu"))


class ExitCode(unittest.TestCase):
    """1 is a selftest that failed; what kept desk from looking after an image is desk's."""

    def maintain(self, failure: Exception):
        with mock.patch("desk.maintain.families", return_value={"x": ["x"]}), \
                mock.patch("desk.maintain.selected", return_value=["x"]), \
                mock.patch("desk.maintain._family", side_effect=failure), \
                mock.patch("desk.maintain._log"):
            return maintain.maintain(dry_run=True)

    def test_a_failed_selftest_is_a_failed_check(self):
        self.assertFalse(self.maintain(maintain.SelftestFailed("selftest of x failed on the new build")))

    def test_what_kept_desk_from_it_is_not(self):
        for failure in (Busy("not enough free memory for x"), DeskError("download failed")):
            with self.subTest(failure=failure), self.assertRaisesRegex(DeskError, "not every image"):
                self.maintain(failure)


class BusyMember(unittest.TestCase):
    """A member with nothing new whose warm state another run holds does not cost the others theirs."""

    def family(self, new_variant: bool):
        from contextlib import nullcontext

        def selftest(m, reboot, spec, shots_dir, unattended):
            if spec.warm_version:
                return True
            raise Busy(f"warm state of {m} is in use by another run")

        warm = {"fedora-44-gnome": [], "fedora-44-gnome-cockpit": ["definition changed"] if new_variant else []}
        with mock.patch("desk.maintain.runs.image_lock", return_value=nullcontext()), \
                mock.patch("desk.maintain.runs.check_memory"), \
                mock.patch("desk.maintain.base_reasons", return_value=[]), \
                mock.patch("desk.maintain.warm_reasons", side_effect=lambda spec: warm[spec.name]), \
                mock.patch("desk.maintain.images.warm", return_value="20261019-000000"), \
                mock.patch("desk.maintain.images.promote") as promote, \
                mock.patch("desk.selftest.run_selftest", side_effect=selftest):
            members = ["fedora-44-gnome", "fedora-44-gnome-cockpit"]
            lines = list(maintain._family(members[0], members, Path("/x"), False, skipped={}, passed=set()))
        return lines, promote

    def test_the_new_build_of_another_member_is_promoted(self):
        lines, promote = self.family(new_variant=True)
        self.assertIn("- fedora-44-gnome: selftest skipped", "\n".join(lines))
        self.assertEqual(promote.call_count, 1)

    def test_nothing_tested_at_all_is_skipped(self):
        with self.assertRaises(Busy):
            self.family(new_variant=False)


class Weekly(unittest.TestCase):
    base = "fedora-44-gnome"
    variant = "fedora-44-gnome-cockpit"
    other = "openwrt-25.12"

    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for module in (maintain, config):
            self.enterContext(mock.patch.object(module, "BASE", self.home / "base"))
            self.enterContext(mock.patch.object(module, "WARM", self.home / "warm"))
        self.enterContext(mock.patch.object(runs, "HOME", self.home))
        self.enterContext(mock.patch.object(maintain, "MAINTAIN", self.home / "maintain"))
        self.enterContext(mock.patch.object(maintain, "STATUS", maintain.MAINTAIN / "status.json"))
        self.enterContext(mock.patch.dict(os.environ, TRIGGER_UNIT="desk-maintain.timer", SYSTEMD_EXEC_PID=str(os.getpid())))
        self.enterContext(mock.patch.object(maintain, "_log"))
        self.enterContext(mock.patch.object(runs, "prune_versions", return_value=[]))
        self.warm_reasons = self.enterContext(mock.patch.object(maintain, "warm_reasons", return_value=[]))
        self.reasons = self.enterContext(mock.patch.object(maintain, "base_reasons", return_value=[]))
        self.build = self.enterContext(mock.patch.object(images, "build", return_value="20261002-000000"))
        self.warm = self.enterContext(mock.patch.object(images, "warm", return_value="20261002-000001"))
        self.check_memory = runs.check_memory
        self.check = self.enterContext(mock.patch.object(runs, "check_memory"))
        self.test = self.enterContext(mock.patch("desk.selftest.run_selftest", return_value=True))
        self.now = 100.0
        self.clock = self.enterContext(mock.patch.object(maintain, "time", wraps=time))
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.sleep.side_effect = self.advance
        self.short = runs.MemoryPressure("the host is swapping")
        self.install(self.base)

    def install(self, name):
        for root in (config.BASE, config.WARM):
            build = root / f"{name}.20261001-000000"
            build.mkdir(parents=True)
            images.promote(root / name, build)

    def advance(self, seconds):
        self.now += seconds

    def status(self, name):
        return maintain.load_status()[name]["maintain"]

    def larger_variant(self):
        self.install(self.variant)
        definitions = self.home / "images"
        definitions.mkdir()
        for name, mib in ((self.base, 6144), (self.variant, 8192)):
            file = name + ".toml"
            (definitions / file).write_text(
                (config.IMAGES / file).read_text() + f"memory_mib = {mib}\n"
            )
        self.enterContext(mock.patch.object(config, "IMAGES", definitions))
        self.warm_reasons.side_effect = lambda spec: (
            ["changed"] if spec.name == self.variant else []
        )
        self.check.side_effect = self.check_memory
        self.enterContext(
            mock.patch.object(runs, "_mem_available_mib", return_value=10240)
        )
        self.stall = self.enterContext(
            mock.patch.object(runs, "_memory_stall_percent", return_value=0)
        )
        return self.enterContext(
            mock.patch.object(runs, "_promised_mib", return_value=2048)
        )

    def test_only_checks_the_variant_before_warming_and_can_be_retried(self):
        promised = self.larger_variant()
        link = config.WARM / self.variant
        old = images.current(link)
        (config.WARM / self.base).unlink()
        with self.assertRaises(runs.MemoryPressure) as refused:
            maintain.maintain(only=self.variant)
        self.assertIn(
            f"{self.variant}: 8192 MiB available, 9216 MiB needed",
            refused.exception.reason,
        )
        self.assertIsNone(self.status(self.variant)["ok"])
        self.assertNotIn("--force", str(refused.exception))
        self.assertIn(
            refused.exception.reason,
            Path(self.status(self.variant)["report"]).read_text(),
        )
        self.assertEqual(images.current(link), old)
        self.warm.assert_not_called()
        self.test.assert_not_called()
        self.clock.sleep.assert_not_called()

        promised.return_value = 0
        self.assertTrue(maintain.maintain(only=self.variant))
        self.warm.assert_called_once()
        self.assertEqual(self.warm.call_args.args[0].memory_mib, 8192)
        self.assertEqual(self.test.call_args.args[0], self.variant)
        self.assertEqual(
            self.test.call_args.kwargs["spec"].warm_version, self.warm.return_value
        )
        self.assertEqual(
            link.resolve().name, f"{self.variant}.{self.warm.return_value}"
        )

    def test_only_rechecks_pressure_after_the_base_selftest(self):
        self.larger_variant().return_value = 0

        def passed(*args, **kwargs):
            self.stall.return_value = runs.THRASH_PERCENT
            return True

        self.test.side_effect = passed
        with self.assertRaisesRegex(runs.MemoryPressure, "swapping"):
            maintain.maintain(only=self.variant)
        self.warm.assert_not_called()
        self.test.assert_called_once()
        self.assertTrue(self.status(self.base)["ok"])
        self.assertIsNone(self.status(self.variant)["ok"])

    def test_timer_retries_the_variant_warm_up_without_retesting_the_base(self):
        promised = self.larger_variant()

        def wait(seconds):
            self.warm.assert_not_called()
            self.advance(seconds)
            promised.return_value = 0

        self.clock.sleep.side_effect = wait
        self.assertTrue(maintain.maintain())
        self.clock.sleep.assert_called_once_with(maintain.RETRY_INTERVAL)
        self.warm.assert_called_once()
        self.assertEqual(
            [call.args[0] for call in self.test.call_args_list],
            [self.base, self.variant],
        )

    def test_dry_run_only_plans_the_variant(self):
        self.larger_variant()
        self.assertTrue(maintain.maintain(only=self.variant, dry_run=True))
        self.check.assert_not_called()
        self.build.assert_not_called()
        self.warm.assert_not_called()
        self.test.assert_not_called()

    def test_only_the_delayed_image_returns_and_the_report_exists_during_the_wait(self):
        self.install(self.other)
        self.check.side_effect = [None, self.short, None]

        def wait(seconds):
            self.advance(seconds)
            pending = self.status(self.other)
            self.assertIsNone(pending["ok"])
            self.assertRegex(Path(pending["report"]).read_text(),
                             r"openwrt-25.12: SKIPPED .*swapping; retry 1/3 no earlier than \d{4}-\d\d-\d\d \d\d:\d\d")
            with runs.image_lock_if_free(self.other) as free:
                self.assertTrue(free)

        self.clock.sleep.side_effect = wait
        self.assertTrue(maintain.maintain())
        self.assertEqual([call.args[0] for call in self.test.call_args_list], [self.base, self.other])
        self.assertTrue(self.status(self.other)["ok"])
        self.assertTrue(self.test.call_args.kwargs["unattended"])
        self.assertNotIn("windows-11", maintain.load_status())  # defined but not installed

    def test_memory_lost_after_a_new_build_keeps_the_candidates_and_the_first_result(self):
        self.install(self.variant)
        self.reasons.return_value = ["due"]
        self.test.side_effect = [True, self.short, True]
        self.assertTrue(maintain.maintain())
        self.build.assert_called_once()
        self.assertEqual(self.warm.call_count, 2)
        self.assertEqual([call.args[0] for call in self.test.call_args_list], [self.base, self.variant, self.variant])
        self.assertEqual(self.test.call_args_list[1].kwargs["spec"], self.test.call_args_list[2].kwargs["spec"])
        self.assertEqual((config.BASE / self.base).resolve().name, self.base + ".20261002-000000")

    def test_persistent_pressure_leaves_a_visible_skip_and_never_starts(self):
        self.check.side_effect = self.short
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.assertEqual(self.check.call_count, 4)
        self.assertEqual(self.now, 100 + 45 * 60)
        self.assertIsNone(self.status(self.base)["ok"])
        self.assertIn("retry limit reached", self.status(self.base)["note"])
        self.build.assert_not_called()
        self.test.assert_not_called()

    def test_slow_other_work_can_close_the_window(self):
        self.install(self.other)
        self.check.side_effect = [self.short, None]
        self.test.side_effect = lambda *a, **kw: self.advance(3601) or True
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.assertIn("window closed", self.status(self.base)["note"])
        self.clock.sleep.assert_not_called()
        self.test.assert_called_once()

    def test_removed_warm_state_is_not_recreated(self):
        self.check.side_effect = [self.short, None]
        self.clock.sleep.side_effect = lambda seconds: (config.WARM / self.base).unlink()
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.assertIn("retry cancelled", self.status(self.base)["note"])
        self.warm.assert_not_called()
        self.test.assert_not_called()

    def test_manual_maintenance_can_take_over_without_its_result_being_replaced(self):
        self.check.side_effect = [self.short, None]
        self.clock.sleep.side_effect = lambda seconds: maintain.maintain(only=self.base)
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.test.assert_called_once()
        self.assertFalse(self.test.call_args.kwargs["unattended"])
        self.assertTrue(self.status(self.base)["ok"])

    def test_a_timer_skip_does_not_hide_the_lock_owners_failure(self):
        def manual(*args, **kwargs):
            with self.assertRaises(DeskError):
                maintain.maintain()
            return False

        self.test.side_effect = manual
        self.assertFalse(maintain.maintain(only=self.base))
        self.assertIs(self.status(self.base)["ok"], False)
        self.assertIn("selftest", self.status(self.base)["note"])
        self.test.assert_called_once()

    def test_manual_busy_variant_does_not_discard_an_independent_warm_build(self):
        self.install(self.variant)
        self.test.side_effect = [True, self.short]
        with mock.patch.object(maintain, "warm_reasons", side_effect=[["changed"], []]), self.assertRaises(runs.MemoryPressure):
            maintain.maintain(only=self.base)
        self.assertEqual((config.WARM / self.base).resolve().name, self.base + ".20261002-000001")
        self.assertTrue(self.status(self.base)["ok"])
        self.assertIsNone(self.status(self.variant)["ok"])
        self.clock.sleep.assert_not_called()

    def test_a_provision_script_changed_while_waiting_cancels_the_switch(self):
        script = self.home / "provision.sh"
        script.write_text("echo first")
        spec = load_image(self.base)
        spec.provision = str(script)
        self.reasons.return_value = ["due"]
        self.test.side_effect = [self.short, True]
        self.clock.sleep.side_effect = lambda seconds: script.write_text("echo second")
        with mock.patch.object(maintain, "load_image", side_effect=lambda n: spec if n == self.base else load_image(n)), \
                self.assertRaises(DeskError):
            maintain.maintain()
        self.assertIn("retry cancelled", self.status(self.base)["note"])
        self.assertEqual((config.BASE / self.base).resolve().name, self.base + ".20261001-000000")
        self.test.assert_called_once()

    def test_a_held_lock_is_not_memory_pressure(self):
        with runs.image_lock(self.base), self.assertRaises(DeskError):
            maintain.maintain()
        self.clock.sleep.assert_not_called()
        self.build.assert_not_called()
        self.assertIsNone(self.status(self.base)["ok"])

    def test_the_first_selftest_does_not_follow_a_changed_build(self):
        self.install(self.variant)
        self.test.side_effect = [True, self.short, True]
        warm = config.WARM / self.base
        old = warm.resolve()
        maintain.record(self.base, "selftest", warm=str(old), ok=True)
        new = config.WARM / (self.base + ".20261002-000000")
        new.mkdir()
        self.clock.sleep.side_effect = lambda seconds: images.promote(warm, new)
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.assertEqual(self.test.call_count, 2)
        self.assertEqual(maintain.load_status()[self.base]["selftest"]["warm"], str(old))
        self.assertIn("retry cancelled", self.status(self.variant)["note"])

    def test_no_retry_or_switch_on_a_failed_selftest(self):
        self.reasons.return_value = ["due"]
        self.test.return_value = False
        self.assertFalse(maintain.maintain())
        self.clock.sleep.assert_not_called()
        self.assertFalse(self.status(self.base)["ok"])
        self.assertEqual((config.BASE / self.base).resolve().name, self.base + ".20261001-000000")

    def test_build_errors_are_not_retried(self):
        self.reasons.return_value = ["due"]
        self.build.side_effect = DeskError("download failed")
        with self.assertRaises(DeskError):
            maintain.maintain()
        self.clock.sleep.assert_not_called()
        self.assertIs(self.status(self.base)["ok"], False)
        self.assertIn("download failed", self.status(self.base)["note"])

    def test_manual_run_does_not_wait(self):
        self.check.side_effect = self.short
        with mock.patch.dict(os.environ, SYSTEMD_EXEC_PID="1"), self.assertRaises(DeskError):
            maintain.maintain()
        self.clock.sleep.assert_not_called()


class SelftestStart(unittest.TestCase):
    def test_a_host_without_room_is_no_result_rather_than_a_failed_one(self):
        from desk import selftest

        with mock.patch("desk.selftest.runs.require_build"), \
                mock.patch("desk.selftest.runs.up", side_effect=Busy("not enough free memory for fedora-44-gnome")), \
                mock.patch("desk.maintain.record") as record, \
                self.assertRaises(Busy):
            selftest.run_selftest("fedora-44-gnome", spec=load_image("fedora-44-gnome"))
        record.assert_not_called()

    def test_an_image_not_built_is_no_result_rather_than_a_failed_one(self):
        from desk import selftest

        # The test home has no builds; the start fails as runs.up does there.
        missing = DeskError("base image fedora-44-gnome not built yet (desk image build fedora-44-gnome)")
        with mock.patch("desk.selftest.runs.up", side_effect=missing) as up, mock.patch("desk.maintain.record") as record, \
                self.assertRaisesRegex(DeskError, r"base image fedora-44-gnome not built yet \(desk image build fedora-44-gnome\)"):
            selftest.run_selftest("fedora-44-gnome", spec=load_image("fedora-44-gnome"))
        up.assert_not_called()
        record.assert_not_called()

    def test_a_warm_state_another_run_holds_is_not_passed_over_by_a_cold_boot(self):
        from types import SimpleNamespace

        from desk import selftest

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "memory.save").write_bytes(b"")
            spec = SimpleNamespace(family="linux", desktop="gnome", base_xml=Path(tmp) / "memory.save", base_dir=Path(tmp),
                                   warm_dir=Path(tmp), warm_version=None, derived_from=None)
            held = "warm state of x is in use by another run"
            with mock.patch("desk.selftest.runs.cold_reason", return_value=held), \
                    mock.patch("desk.selftest.runs.warm_is_current", return_value=True), \
                    mock.patch("desk.selftest.runs.up") as up, mock.patch("desk.maintain.record") as record, \
                    self.assertRaisesRegex(Busy, "in use by another run"):
                selftest.run_selftest("x", spec=spec)
        up.assert_not_called()
        record.assert_not_called()

    def test_a_warm_state_taken_while_waiting_to_start_is_not_the_images_failure(self):
        from types import SimpleNamespace

        from desk import selftest

        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "memory.save").write_bytes(b"")
            spec = SimpleNamespace(name="x", family="linux", desktop="gnome", base_xml=Path(tmp) / "memory.save", base_dir=Path(tmp),
                                   warm_dir=Path(tmp), warm_version=None, derived_from=None)
            cold = mock.Mock(id="ab12cd", domain="desk-ab12cd")
            with mock.patch("desk.selftest.runs.cold_reason", return_value=None), \
                    mock.patch("desk.selftest.runs.warm_is_current", return_value=True), \
                    mock.patch("desk.selftest.runs.up", return_value=cold), \
                    mock.patch("desk.selftest.runs.down") as down, mock.patch("desk.maintain.record") as record, \
                    self.assertRaisesRegex(Busy, "taken by another run"):
                selftest.run_selftest("x", spec=spec)
        down.assert_called_once_with(cold)
        record.assert_not_called()


if __name__ == "__main__":
    unittest.main()

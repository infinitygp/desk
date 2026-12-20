import contextlib
import fcntl
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from desk import cli, config, images, inventory, maintain, runs, selftest


class ImageFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.enterContext(
            mock.patch.multiple(
                config,
                HOME=home,
                RUNS=home / "runs",
                BASE=home / "base",
                WARM=home / "warm",
                IMAGES=home / "images",
            )
        )
        self.enterContext(mock.patch.object(maintain, "STATUS", home / "status.json"))
        self.enterContext(mock.patch.multiple(runs, HOME=home, RUNS=config.RUNS))
        self.conn = self.enterContext(mock.patch("desk.virt.conn")).return_value
        self.conn.listAllDomains.return_value = []
        self.base = "windows-11"
        self.name = self.base + "-extra"
        addon = config.CONFIG_DIR / "addons" / "extra"
        addon.mkdir(parents=True, exist_ok=True)
        self.script = addon / "provision.sh"
        self.script.write_text("echo script-secret")
        (addon / "block.toml").write_text(
            'provision = "provision.sh"\nready = "command-secret"\n'
        )
        self.addCleanup((addon / "block.toml").unlink)
        self.addCleanup(self.script.unlink)
        config.add_image(self.base, None, ["extra"], {})
        self.spec = config.load_image(self.name)

    def build(self, warm=False, version="20261001-100000", spec=None, expires=None):
        spec = spec or self.spec
        link = spec.warm_dir if warm else spec.base_dir
        target = link.with_name(f"{link.name}.{version}")
        target.mkdir(parents=True)
        meta = {"image": link.name, "created": time.time()}
        if expires is not None:
            meta["expires"] = expires
        (target / "VARS.qcow2").touch()
        if warm:
            meta.update(
                base=str(spec.base_dir.resolve()),
                timezone=spec.timezone,
                layout=spec.layout,
                fingerprint=images.warm_fingerprint(spec),
            )
            (target / "memory.save").write_bytes(b"memory")
            (target / images.PROVISIONED).write_bytes(b"provisioned")
        else:
            meta.update(fingerprint=images.install_fingerprint(spec))
            (target / "domain.xml").write_text("<domain/>")
        (target / "disk.qcow2").write_bytes(b"disk")
        (target / "meta.json").write_text(json.dumps(meta))
        images.promote(link, target)
        return target

    def show(self):
        return inventory.inventory(self.name)["image"]


class Inventory(ImageFixture):
    def test_a_bad_variant_reading_does_not_expire_its_base(self):
        base = config.load_image(self.base)
        self.build()
        end = time.time() + 60 * 86400
        self.build(True, spec=base, expires=end)
        self.build(True, expires=False)
        rows = {r["name"]: r for r in inventory.inventory()["images"]}
        self.assertEqual(rows[self.base]["expires"], end)
        self.assertEqual(rows[self.name]["state"], "broken")
        self.assertEqual(maintain.check_usable(base), [])

    def test_up_rechecks_the_install_after_waiting_for_memory(self):
        base = config.load_image(self.base)
        self.build()
        self.build(True, spec=base, expires=time.time() + 60 * 86400)

        def promote(_):
            self.build(version="20261002-100000")
            self.build(True, expires=time.time() - 3 * 86400)

        with (
            mock.patch.object(runs, "check_memory", side_effect=promote),
            mock.patch.object(runs, "qemu_img_overlay") as overlay,
            self.assertRaisesRegex(config.DeskError, "ran out 3 days ago"),
        ):
            runs.up(base, cold=True, unattended=True)
        overlay.assert_not_called()

    def test_windows_licence_follows_the_install(self):
        self.enterContext(
            mock.patch.multiple(maintain, BASE=config.BASE, WARM=config.WARM)
        )
        self.enterContext(mock.patch.multiple(cli, BASE=config.BASE, WARM=config.WARM))
        _, older = config.add_image("windows-11.25h2", None, ["extra"], {})
        expired, valid = time.time() - 3 * 86400, time.time() + 60 * 86400
        for variant in (self.name, older):
            spec = config.load_image(variant)
            base = config.load_image(spec.base)
            self.build(spec=base)
            self.build(True, spec=base, expires=expired)
            current = self.build(version="20261002-100000", spec=base)
            self.assertIsNone(inventory.inventory(base.name)["image"]["expires"])
            self.assertEqual(maintain.check_usable(base), [])
            for version, days, end, old in (
                ("20261002-100000", 60, valid, expired),
                ("20261003-100000", -3, expired, valid),
            ):
                with self.subTest(image=base.name, days=days):
                    warm = base.warm_dir / "meta.json"
                    warm.write_text(
                        json.dumps({**json.loads(warm.read_text()), "expires": old})
                    )
                    self.build(True, version, spec, end)
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        cli.main(["image", "list"])
                    line = next(
                        s
                        for s in out.getvalue().splitlines()
                        if s.split()[0] == base.name
                    )
                    self.assertIn("predates its base image", line)
                    self.assertIn(f"licence ends in {days} days", line)
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        cli.main(["image", "list", "--json"])
                    rows = {r["name"]: r for r in json.loads(out.getvalue())["images"]}
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        cli.main(["image", "show", base.name, "--json"])
                    row = json.loads(out.getvalue())["image"]
                    self.assertEqual(row, rows[base.name])
                    self.assertEqual(row["expires"], end)
                    self.assertEqual(rows[variant]["expires"], end)
                    self.assertIn("base_changed", row["stale_reasons"])
                    self.assertEqual("licence_due" in row["stale_reasons"], days < 0)
                    self.assertEqual(row["cold_disk"], str(current / "disk.qcow2"))
                    self.assertIsNone(row["resume_disk"])
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        self.assertTrue(maintain.maintain(only=variant, dry_run=True))
                    if days > 0:
                        self.assertEqual(maintain.check_usable(base), [])
                        self.assertIn(
                            "new warm state (base build changed)", out.getvalue()
                        )
                        self.assertNotIn("new install", out.getvalue())
                    else:
                        self.assertIn(
                            "new install (licence runs out in -3 days)", out.getvalue()
                        )
                        with (
                            mock.patch.object(runs, "_up") as start,
                            contextlib.redirect_stderr(io.StringIO()) as err,
                            self.assertRaises(SystemExit) as exit,
                        ):
                            cli.main(["up", base.name, "--cold"])
                        start.assert_not_called()
                        self.assertEqual(exit.exception.code, 2)
                        self.assertIn(
                            f"desk maintain --only {base.name}", err.getvalue()
                        )

    def test_variant_token_in_both_cli_views_and_across_builds(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["image", "list", "--json"])
        listing = json.loads(out.getvalue())
        self.assertEqual(listing["schema"], 1)
        rows = {r["name"]: r for r in listing["images"]}
        self.assertNotIn("variant_definition_id", rows[self.base])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["image", "show", self.name, "--json"])
        self.assertEqual(
            json.loads(out.getvalue()), {"schema": 1, "image": rows[self.name]}
        )
        token = rows[self.name]["variant_definition_id"]
        for version in ("20261001-100000", "20261002-100000"):
            self.build(version=version)
            self.build(True, version)
            self.assertEqual(self.show()["variant_definition_id"], token)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["addon", "list", "--json"])
        addons = json.loads(out.getvalue())["addons"]
        self.assertFalse(next(a for a in addons if a["name"] == "extra")["managed"])

    def test_explicit_and_inherited_memory_are_distinct(self):
        before = self.show()
        memory = before["memory_mib"] + 1024
        config.set_image(self.base, {"memory_mib": memory})
        inherited = self.show()
        self.assertNotEqual(before["definition_id"], inherited["definition_id"])
        self.assertEqual(
            before["variant_definition_id"], inherited["variant_definition_id"]
        )
        config.set_image(self.name, {"memory_mib": memory})
        pinned = self.show()
        self.assertEqual(pinned["definition_id"], inherited["definition_id"])
        self.assertNotEqual(
            pinned["variant_definition_id"], inherited["variant_definition_id"]
        )
        config.set_image(self.name, {"memory_mib": memory + 1024})
        self.assertNotEqual(
            pinned["variant_definition_id"], self.show()["variant_definition_id"]
        )

    def test_block_origin_and_mismatched_assignment(self):
        before = self.show()
        shipped = config.HOME / "shipped"
        shutil.copytree(self.script.parent, shipped / "addons" / "extra")
        with mock.patch.object(config, "BLOCK_ROOTS", (config.IMAGES_DIR, shipped)):
            after = self.show()
            self.assertEqual(after["blocks"][-1]["origin"], "shipped")
            self.assertNotEqual(
                before["variant_definition_id"], after["variant_definition_id"]
            )
        config.write_image(self.name, {"distro": self.base, "addons": ["other"]})
        self.assertEqual(inventory.inventory(self.name)["error"], "invalid_image")

    def test_variant_and_saved_copy(self):
        self.assertEqual(self.show()["state"], "defined")
        base = self.build()
        self.assertEqual(self.show()["cold_disk"], str(base / "disk.qcow2"))
        warm = self.build(True)
        config.write_image("saved", {"derived_from": self.name})
        rows = {r["name"]: r for r in inventory.inventory()["images"]}
        self.assertEqual(rows[self.base]["dependents"], [self.name])
        self.assertEqual(rows["saved"]["kind"], "derived")
        self.assertEqual(rows["saved"]["derived_from"], self.name)
        self.assertIsNone(rows["saved"]["base_build"])
        variant = rows[self.name]
        self.assertEqual(variant["blocks"][-1]["origin"], "host")
        self.assertEqual(variant["cleanup_blockers"], ["definition_in_use"])
        self.conn.listAllDomains.side_effect = config.DeskError("offline")
        self.assertEqual(
            self.show()["cleanup_blockers"], ["definition_in_use", "usage_unknown"]
        )
        self.assertEqual(variant["base_build"], rows[self.base]["base_build"])
        self.assertEqual(variant["warm_build"]["base_id"], base.name)
        self.assertEqual(variant["resume_disk"], str(warm / "disk.qcow2"))
        self.assertEqual(variant["cold_disk"], str(warm / "provisioned.qcow2"))
        self.assertEqual(
            variant["warm_build"]["allocated_bytes"],
            sum(p.stat().st_blocks * 512 for p in warm.iterdir()),
        )
        self.assertIsNone(variant["last_selftest"])

    def test_changed_files_failed_renewal_and_switched_base(self):
        self.build()
        warm = self.build(True)
        old = self.show()
        self.script.write_text("echo changed")
        test = dict(t=1, ok=True, passed=7, total=7, warm=str(warm))
        status = {
            "selftest": test,
            "maintain": dict(t=2, ok=False, note="failure-secret"),
        }
        maintain.STATUS.write_text(json.dumps({self.name: status}))
        row = self.show()
        self.assertNotEqual(row["definition_id"], old["definition_id"])
        self.assertEqual(row["variant_definition_id"], old["variant_definition_id"])
        self.assertEqual(row["stale_reasons"], ["warm_changed"])
        self.assertEqual(row["last_maintenance"]["result"], "failed")
        self.assertTrue(row["last_selftest"]["current"])
        self.assertNotIn("secret", json.dumps(row))
        self.assertEqual(row["warm_build"], old["warm_build"])
        self.build(version="20261002-100000")
        row = self.show()
        self.assertFalse(row["last_selftest"]["current"])
        self.assertIn("base_changed", row["stale_reasons"])
        self.assertIsNone(row["resume_disk"])
        self.assertEqual(row["cold_disk"], row["base_build"]["disk"])

    def test_bad_metadata_never_supplies_a_pass_or_arbitrary_text(self):
        self.build()
        warm = self.build(True)
        path = warm / "meta.json"
        meta = json.loads(path.read_text())
        for key in ("base", "image"):
            path.write_text(json.dumps({**meta, key: "secret"}))
            self.assertEqual(
                inventory.inventory(self.name), {"schema": 1, "error": "invalid_image"}
            )
        path.write_text(json.dumps(meta))
        bad = dict(t=1, ok=True, passed=1, total=7, warm=str(warm))
        maintain.STATUS.write_text(json.dumps({self.name: {"selftest": bad}}))
        self.assertEqual(inventory.inventory(self.name)["error"], "invalid_image")
        maintain.STATUS.unlink()
        (warm / "VARS.qcow2").unlink()
        self.assertEqual(inventory.inventory(self.name)["error"], "invalid_image")

    def test_selftest_records_the_build_it_started(self):
        self.build()
        warm = self.build(True)

        def start(spec, **kwargs):
            self.build(True, "20261002-100000")
            self.assertEqual(spec.warm_dir.resolve(), warm)
            raise config.DeskError("failed to restore")

        with (
            mock.patch("desk.runs.up", side_effect=start),
            mock.patch("desk.runs.cold_reason", return_value=None),
            mock.patch("desk.maintain.record") as record,
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertFalse(selftest.run_selftest(self.name))
        self.assertEqual(record.call_args.kwargs["warm"], str(warm))
        maintain.STATUS.write_text(
            json.dumps({self.name: {"selftest": dict(record.call_args.kwargs, t=1)}})
        )
        self.assertFalse(self.show()["last_selftest"]["current"])

    def test_cleanup_checks_locks_kept_disks_and_domains(self):
        self.build()
        old = self.build(True)
        self.build(True, "20261002-100000")
        self.assertEqual(self.show()["cleanup_blockers"], [])
        lock = config.HOME / f".lock-{self.name}"
        self.assertFalse(lock.exists())
        with lock.open("w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            self.assertIn("busy", self.show()["cleanup_blockers"])
        disk = config.RUNS / "kept" / "disk.qcow2"
        disk.parent.mkdir(parents=True)
        disk.touch()
        with mock.patch("desk.virt.backing_files", return_value=[]) as chain:
            self.assertIn("usage_unknown", self.show()["cleanup_blockers"])
            chain.return_value = [disk, old / images.PROVISIONED]
            self.assertIn("in_use", self.show()["cleanup_blockers"])
            disk.unlink()
            dom = mock.Mock()
            dom.XMLDesc.return_value = f'<domain><source file="{disk}"/></domain>'
            self.conn.listAllDomains.return_value = [dom]
            self.assertIn("in_use", self.show()["cleanup_blockers"])
        self.conn.listAllDomains.side_effect = config.DeskError("offline")
        self.assertIn("usage_unknown", self.show()["cleanup_blockers"])

    def test_public_cli_isolates_bad_input_without_dumping_values(self):
        broken = config.CONFIG_DIR / "distros" / "bad"
        broken.mkdir(parents=True, exist_ok=True)
        (broken / "block.toml").write_bytes(b"bad-secret\xff")
        self.addCleanup((broken / "block.toml").unlink)
        config.write_image("bad", {"distro": "bad"})
        config.write_image(
            "arch-gnome",
            {"distro": "arch", "desktop": "gnome", "memory_mib": "access-secret"},
        )
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            mock.patch.dict(os.environ, TOKEN="env-secret"),
        ):
            cli.main(["image", "list", "--json"])
        self.assertNotIn("secret", out.getvalue())
        data = json.loads(out.getvalue())
        self.assertEqual(data["schema"], 1)
        rows = {row["name"]: row for row in data["images"]}
        self.assertEqual(rows["bad"]["state"], "broken")
        self.assertEqual(rows["arch-gnome"]["state"], "broken")
        self.assertEqual(rows[self.name]["kind"], "variant")
        for name, why in [
            ("arch-gnome", "invalid_image"),
            ("missing", "unknown_image"),
        ]:
            with (
                contextlib.redirect_stdout(io.StringIO()) as out,
                contextlib.redirect_stderr(io.StringIO()) as err,
                self.assertRaises(SystemExit) as exit,
            ):
                cli.main(["image", "show", name, "--json"])
            self.assertEqual(exit.exception.code, 2)
            self.assertEqual(json.loads(out.getvalue())["error"], why)
            self.assertNotIn("secret", err.getvalue())


class Removal(ImageFixture):
    def rm(self, confirm=None, *, name=None, refusal=None):
        args = ["image", "rm", name or self.name, "--with-builds", "--json"]
        if confirm is not None:
            args.extend(["--confirm", confirm])
        with (
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            if refusal:
                with self.assertRaises(SystemExit) as exit:
                    cli.main(args)
                self.assertEqual(exit.exception.code, 2)
            else:
                cli.main(args)
        result = json.loads(out.getvalue())
        self.assertEqual(result["schema"], 1)
        self.assertIs(result["ok"], not refusal)
        self.assertEqual(result.get("reason"), refusal)
        return result

    def test_bad_sizes_isolate_one_variant_and_block_cleanup(self):
        token = self.rm()["plan_id"]
        _, other = config.add_image("fedora-44", "gnome", ["cockpit"], {})
        definition = config._image_file(other)
        original = definition.read_bytes()
        for setting in (b"vcpus = 0\n", b"memory_mib = -1\n"):
            definition.write_bytes(original + setting)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                cli.main(["image", "list", "--json"])
            rows = {r["name"]: r for r in json.loads(out.getvalue())["images"]}
            self.assertEqual(rows[other]["state"], "broken")
            self.assertEqual(rows[other]["error"], "invalid_image")
            self.assertNotIn("vcpus", rows[other])
            self.assertEqual(rows[self.name]["vcpus"], self.spec.vcpus)
            self.assertIn("dependencies_unknown", rows[self.name]["cleanup_blockers"])
            with (
                contextlib.redirect_stderr(io.StringIO()) as err,
                self.assertRaises(SystemExit) as exit,
            ):
                cli.main(["image", "show", other])
            self.assertEqual(exit.exception.code, 2)
            self.assertIn(setting.split()[0].decode(), err.getvalue())
            self.rm(token, refusal="dependencies_unknown")
            self.assertEqual(definition.read_bytes(), original + setting)
            self.assertTrue(config._image_file(self.name).exists())

    def test_only_the_selected_variant_including_old_builds(self):
        base = self.build()
        old = self.build(True)
        current = self.build(True, "20261002-100000")
        block = config.CONFIG_DIR / "addons" / "more" / "block.toml"
        block.parent.mkdir(exist_ok=True)
        block.write_text("")
        self.addCleanup(block.unlink)
        config.add_image(self.base, None, ["extra", "more"], {})
        other = config.load_image(self.name + "-more")
        sibling = self.build(True, spec=other)
        self.enterContext(
            mock.patch(
                "desk.virt.backing_files",
                side_effect=lambda disk, **kw: [disk, base / "disk.qcow2"],
            )
        )
        plan = self.rm()
        self.assertEqual(plan["action"], "preview")
        self.assertEqual(plan["definition_id"], self.show()["definition_id"])
        self.assertEqual(plan["warm_build_id"], current.name)
        paths = {
            old,
            current,
            *old.iterdir(),
            *current.iterdir(),
            self.spec.warm_dir,
            config._image_file(self.name),
        }
        self.assertEqual(set(map(Path, plan["paths"])), paths)
        self.assertTrue(all(p.exists() for p in paths))
        self.assertEqual(self.rm(plan["plan_id"])["action"], "removed")
        self.assertFalse(any(p.exists() or p.is_symlink() for p in paths))
        self.assertEqual(config.load_image(other.name), other)
        self.assertEqual(other.warm_dir.resolve(strict=True), sibling)
        self.assertEqual(other.base_dir.resolve(strict=True), base)
        self.assertTrue(self.script.exists())
        with self.assertRaisesRegex(config.DeskError, "not defined"):
            runs._up(self.spec, "queued", True, queued=0, source="manual")
        self.assertFalse((config.RUNS / "queued").exists())

    def test_inherited_provision_change_invalidates_only_effective_identity_and_plan(
        self,
    ):
        shipped = config.HOME / "shipped"
        distro = shipped / "distros" / self.spec.dir.name
        shutil.copytree(self.spec.dir, distro)
        with mock.patch.object(config, "BLOCK_ROOTS", (shipped, config.CONFIG_DIR)):
            before = self.show()
            plan = self.rm()
            (distro / "provision.ps1").write_text("Write-Output changed")
            after = self.show()
            self.assertEqual(
                before["variant_definition_id"], after["variant_definition_id"]
            )
            self.assertNotEqual(before["definition_id"], after["definition_id"])
            self.rm(plan["plan_id"], refusal="stale")
            self.assertTrue(config._image_file(self.name).exists())

    def test_new_build_old_build_or_manual_edit_invalidates_confirmation(self):
        self.build()
        old = self.build(True)
        plan = self.rm()
        current = self.build(True, "20261002-100000")
        self.rm(plan["plan_id"], refusal="stale")
        plan = self.rm()
        (old / "console.log").touch()
        self.rm(plan["plan_id"], refusal="stale")
        plan = self.rm()
        definition = config._image_file(self.name)
        definition.write_text(definition.read_text() + "# hand edit\n")
        self.rm(plan["plan_id"], refusal="stale")
        self.assertIn("hand edit", definition.read_text())
        self.assertEqual(self.spec.warm_dir.resolve(strict=True), current)
        self.assertTrue((old / "disk.qcow2").exists())

    def test_rechecks_held_builds_kept_chains_and_new_dependencies(self):
        self.build()
        old = self.build(True)
        current = self.build(True, "20261002-100000")
        token = self.rm()["plan_id"]
        for name in (self.name, self.base):
            with runs.image_lock(name):
                self.rm(token, refusal="busy")
        disk = config.RUNS / "kept" / "disk.qcow2"
        disk.parent.mkdir(parents=True)
        disk.touch()
        with mock.patch("desk.virt.backing_files", return_value=[]) as chain:
            self.rm(token, refusal="usage_unknown")
            chain.return_value = [disk, old / images.PROVISIONED]
            self.rm(token, refusal="in_use")
            disk.unlink()
            dom = mock.Mock()
            dom.XMLDesc.return_value = f'<domain><source file="{disk}"/></domain>'
            self.conn.listAllDomains.return_value = [dom]
            self.rm(token, refusal="in_use")
        self.conn.listAllDomains.return_value = []
        config.write_image("saved", {"derived_from": self.name})
        self.rm(token, refusal="definition_in_use")
        self.assertEqual(self.spec.warm_dir.resolve(strict=True), current)
        self.assertTrue((old / images.PROVISIONED).exists())
        self.assertTrue(config._image_file(self.name).exists())

    def test_interruption_reports_only_remaining_paths_and_can_finish(self):
        self.build()
        warm = self.build(True)
        plan = self.rm()
        unlink = Path.unlink

        def interrupt(path, **kwargs):
            if path == warm / "meta.json":
                raise PermissionError("locked")
            unlink(path, **kwargs)

        with mock.patch.object(Path, "unlink", interrupt):
            remaining = self.rm(plan["plan_id"], refusal="io")["remaining"]
        self.assertEqual(
            list(map(Path, remaining)),
            [warm / "meta.json", warm, config._image_file(self.name)],
        )
        self.assertEqual(
            self.rm(plan["plan_id"], refusal="stale")["remaining"], remaining
        )
        retry = self.rm()
        self.assertEqual(retry["paths"], remaining)
        self.rm(retry["plan_id"])
        self.assertFalse(warm.exists())
        self.assertNotIn(self.name, config.list_images())

    def test_retained_build_uses_old_disk_or_is_unreadable(self):
        self.build()
        old = self.build(True)
        self.build(True, "20261002-100000")
        token = self.rm()["plan_id"]
        disk = config.WARM / "another.20261001-100000" / "disk.qcow2"
        disk.parent.mkdir()
        disk.touch()
        with mock.patch("desk.virt.backing_files", return_value=[]) as chain:
            self.rm(token, refusal="usage_unknown")
            chain.return_value = [disk, old / images.PROVISIONED]
            self.rm(token, refusal="in_use")
        self.assertTrue((old / images.PROVISIONED).exists())

    def test_inaccessible_run_and_malformed_definition(self):
        token = self.rm()["plan_id"]
        kept = config.RUNS / "kept"
        kept.mkdir(parents=True)
        iterdir = Path.iterdir

        def scan(path):
            if path == kept:
                raise PermissionError("not readable")
            return iterdir(path)

        with mock.patch.object(Path, "iterdir", scan):
            self.rm(token, refusal="usage_unknown")
        definition = config._image_file(self.name)
        definition.write_bytes(b"bad-secret\xff")
        error = self.rm(token, refusal="invalid_image")
        self.assertNotIn("secret", json.dumps(error))
        self.assertTrue(definition.exists())

    def test_unknown_ownership_and_plain_rm(self):
        base = self.build()
        old = self.build(True)
        warm = self.build(True, "20261002-100000")
        self.rm(name=self.base, refusal="not_variant")
        token = self.rm()["plan_id"]
        (old / "meta.json").write_text('{"image": "another", "base": "other"}')
        self.rm(token, refusal="invalid_build")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            cli.main(["image", "rm", self.name])
        self.assertIn("builds stay", out.getvalue())
        self.assertEqual(self.spec.warm_dir.resolve(strict=True), warm)
        self.assertTrue(old.exists() and base.exists())
        self.rm(token, refusal="unknown_image")

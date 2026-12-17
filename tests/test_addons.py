import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from desk import addons, config, images


class LocalAddons(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "sample"
        self.source.mkdir()
        (self.source / "block.toml").write_text('provision = "setup.sh"\nfiles = ["data"]\n')
        (self.source / "setup.sh").write_text("echo ready\n")
        (self.source / "data").mkdir()
        self.payload = self.source / "data" / "message"
        self.payload.write_text("first")
        local = self.root / "config" / "desk"
        self.target = local / "addons" / "sample"
        self.enterContext(
            mock.patch.multiple(
                config, CONFIG_DIR=local, IMAGES=local / "images", BLOCK_ROOTS=(config.IMAGES_DIR, local)
            )
        )

    def call(self, *args, reason=None):
        # A client with no access to the caller's Python state or build locks.
        p = subprocess.run(
            [config.PROJECT / "bin/desk", "addon", *args, "--json"],
            env={**os.environ, "XDG_CONFIG_HOME": str(self.root / "config"), "DESK_HOME": str(self.root / "home")},
            capture_output=True,
            timeout=15,
        )
        response = json.loads(p.stdout)
        self.assertEqual(response["schema"], 1)
        self.assertEqual(p.returncode, 2 if reason else 0, p.stderr)
        self.assertIs(response["ok"], not reason)
        self.assertEqual(response.get("reason"), reason)
        return response

    def install(self):
        result = self.call("install", self.source)
        self.assertEqual(result["action"], "installed")
        self.assertTrue(result["addon"]["managed"])
        return result["addon"]

    def test_external_client_repeats_and_removes_only_the_unused_block(self):
        block = self.install()
        self.assertEqual(self.call("install", self.source)["action"], "unchanged")
        self.assertEqual(self.call("list")["addons"], [block])
        other = self.root / "other"
        shutil.copytree(self.source, other)
        self.call("install", other)
        shutil.rmtree(self.source)
        base, image = config.add_image("windows-11", None, ["sample"], {})
        (other_image,) = config.add_image("windows-11", None, ["other"], {})
        before = images.warm_fingerprint(config.load_image(other_image))
        spec = config.load_image(image)
        self.assertEqual(spec.base, base)
        self.assertEqual(Path(spec.provision_scripts[-1]).read_text(), "echo ready\n")
        self.assertEqual(self.call("remove", "sample", reason="in_use")["images"], [image])
        config.remove_image(image)
        self.call("remove", "sample", "--if-sha256", block["sha256"])
        self.assertEqual(config.list_images(), [base, other_image])
        self.assertEqual(images.warm_fingerprint(config.load_image(other_image)), before)
        self.assertFalse(self.target.exists())

    def test_invalid_packages_never_change_a_working_copy(self):
        old = self.install()
        for data, reason in [
            ('prepare = "gone.py"', "missing_file"),
            ('files = [".."]', "unsafe_path"),
            ('install = "/etc/passwd"', "unsafe_path"),
            ('files = "setup.sh"', "invalid_block"),
            ('distros = "arch"', "invalid_block"),
            ('base = "x"', "invalid_block"),
            ("typo = true", "invalid_block"),
            ("broken =", "invalid_block"),
        ]:
            with self.subTest(data=data):
                (self.source / "block.toml").write_text(data)
                self.call("install", self.source, "--replace", old["sha256"], reason=reason)
        (self.source / "block.toml").write_text('prepare = "go"')
        (self.source / "go").symlink_to(self.payload)
        self.call("install", self.source, "--replace", old["sha256"], reason="unsafe_path")
        self.call("install", config.IMAGES_DIR / "addons/cockpit", reason="builtin")
        self.call("remove", "../sample", reason="invalid_name")
        self.assertEqual(self.call("list")["addons"], [old])

    def test_invalid_sizes_never_reach_the_installed_block(self):
        manifest = self.source / "block.toml"
        invalid = [
            ("vcpus", "0"),
            ("memory_mib", "-1"),
            ("vcpus", "2.0"),
            ("memory_mib", "true"),
        ]
        for key, value in invalid:
            manifest.write_text(f"{key} = {value}\n")
            error = self.call("install", self.source, reason="invalid_block")
            self.assertIn(key, error["message"])
            self.assertFalse(self.target.exists())

        manifest.write_text("vcpus = 2\n")
        old = self.install()
        base, image = config.add_image("windows-11", None, ["sample"], {})
        spec = config.load_image(image)
        self.assertEqual(
            (spec.vcpus, spec.memory_mib), (2, config.load_image(base).memory_mib)
        )
        before = images.warm_fingerprint(spec)
        for key, value in invalid:
            manifest.write_text(f"{key} = {value}\n")
            error = self.call(
                "install",
                self.source,
                "--replace",
                old["sha256"],
                reason="invalid_block",
            )
            self.assertIn(key, error["message"])
            self.assertEqual(self.call("list")["addons"], [old])
            self.assertEqual(images.warm_fingerprint(config.load_image(image)), before)

    def test_manual_and_locally_modified_copies_need_consent(self):
        shutil.copytree(self.source, self.target)
        (manual,) = self.call("list")["addons"]
        self.assertFalse(manual["managed"])
        self.payload.write_text("new")
        args = ("install", self.source, "--replace", manual["sha256"])
        self.call(*args, reason="manual")
        self.assertEqual(self.call("list")["addons"], [manual])
        self.call(*args, "--allow-manual")
        (self.target / "notes").write_text("keep")
        self.call("remove", "sample", reason="manual")

    def test_a_manual_block_can_use_a_neighbouring_script(self):
        old = self.install()
        neighbour = self.target.parent / "other"
        neighbour.mkdir()
        (neighbour / "block.toml").write_text('provision = "../sample/setup.sh"')
        _, image = config.add_image("windows-11", None, ["other"], {})
        self.assertEqual(self.call("remove", "sample", reason="in_use")["images"], [image])
        with addons.building(config.load_image(image)):
            self.call("remove", "sample", reason="busy")
        (neighbour / "block.toml").write_text(
            'provision = "../sample/setup.sh"\nvcpus = 0\n'
        )
        self.call("remove", "sample", reason="invalid_image")
        (self.source / "block.toml").write_text("")
        (self.source / "setup.sh").unlink()
        self.call(
            "install", self.source, "--replace", old["sha256"], reason="invalid_image"
        )
        self.assertTrue((self.target / "setup.sh").is_file())

    def test_disk_files_can_come_from_outside_the_distro(self):
        (self.source / "block.toml").write_text('disk_files = "data"')
        self.install()
        (image,) = config.add_image("openwrt-25.12", None, ["sample"], {})
        spec = config.load_image(image)
        self.assertIsNone(spec.base)
        out = self.root / "disk.tar"
        images._disk_files_tar(spec, out)
        with tarfile.open(out) as tar:
            self.assertEqual(tar.extractfile("message").read(), b"first")

    def test_install_checks_prepare_without_running_it(self):
        marker = self.root / "ran"
        (self.source / "block.toml").write_text('prepare = "prepare.py"')
        (self.source / "prepare.py").write_text(f"open({str(marker)!r}, 'w').close()")
        self.install()
        self.assertFalse(marker.exists())

    def test_concurrent_replacements_have_only_one_winner(self):
        old = self.install()
        second = self.root / "another/sample"
        shutil.copytree(self.source, second)
        self.payload.write_text("second")
        (second / "data/message").write_text("third")

        def replace(path):
            return subprocess.run(
                [config.PROJECT / "bin/desk", "addon", "install", path, "--replace", old["sha256"], "--json"],
                env={
                    **os.environ,
                    "XDG_CONFIG_HOME": str(self.root / "config"),
                    "DESK_HOME": str(path.parent / "builds"),
                },
                capture_output=True,
                timeout=15,
            )

        with ThreadPoolExecutor(2) as pool:
            won, lost = sorted(pool.map(replace, [self.source, second]), key=lambda p: p.returncode)
        self.assertEqual((won.returncode, lost.returncode), (0, 2))
        self.assertEqual(json.loads(lost.stdout)["reason"], "stale")
        winner = json.loads(won.stdout)["addon"]
        self.assertEqual(self.call("list")["addons"], [winner])
        self.call("remove", "sample", "--if-sha256", old["sha256"], reason="stale")

    def test_build_holds_files_and_replacement_must_still_compose(self):
        old = self.install()
        _, image = config.add_image("fedora-44", "gnome", ["sample"], {})
        before = images.warm_fingerprint(config.load_image(image))
        self.payload.write_text("new")
        args = ("install", self.source, "--replace", old["sha256"])
        with addons.building(config.load_image(image)):
            self.call(*args, reason="busy")
        manifest = self.source / "block.toml"
        contents = manifest.read_text()
        manifest.write_text(contents + 'distros = ["arch"]')
        self.call(*args, reason="invalid_image")
        self.assertEqual(images.warm_fingerprint(config.load_image(image)), before)
        manifest.write_text(contents)
        self.call(*args)
        self.assertNotEqual(images.warm_fingerprint(config.load_image(image)), before)

    def test_interrupted_publication_never_exposes_staging(self):
        old = self.install()
        self.payload.write_text("new")

        def stop(stage, target, replace):
            self.assertEqual((stage / "data/message").read_text(), "new")
            self.assertEqual((target / "data/message").read_text(), "first")
            self.assertEqual(set(config.blocks("addons")), {"cockpit", "sample"})
            raise KeyboardInterrupt

        args = mock.Mock(addon_cmd="install", path=self.source, expected=old["sha256"], allow_manual=False)
        with mock.patch.object(addons, "_publish", stop), self.assertRaises(KeyboardInterrupt):
            addons.command(args)
        self.assertEqual(self.call("list")["addons"], [old])

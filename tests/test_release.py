"""The single-file release: built from the checkout, unpacked on first start, installed and
updated without the repository."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Stands in for `gh release download`, handing out $FAKE_RELEASE and its detached signature.
FAKE_GH = """#!/bin/sh
while [ $# -gt 0 ]; do
    case "$1" in
        --pattern) asset=$2 ;;
        --output) out=$2 ;;
    esac
    shift
done
case "$asset" in
    desk.pyz) cp "$FAKE_RELEASE" "$out" ;;
    desk.pyz.sig) cp "$FAKE_RELEASE.sig" "$out" ;;
    *) exit 1 ;;
esac
"""


def keygen(key: Path) -> str:
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], timeout=10, check=True)
    return "desk-release " + key.with_suffix(".pub").read_text()


def sign(pyz: Path, key: Path, namespace: str = "desk-release") -> None:
    pyz.with_suffix(".pyz.sig").unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", key, "-n", namespace, pyz], timeout=10, check=True)


class Release(unittest.TestCase):
    def test_a_changed_file_mode_is_rejected_before_signing(self):
        from desk.config import DeskError
        from scripts.verify_release import check_build

        candidate = self.dir / "unsigned.pyz"
        check_build("v9.9.9-test", self.pyz)
        with zipfile.ZipFile(self.pyz) as src, candidate.open("wb") as target:
            target.write(b"#!/usr/bin/python3\n")
            with zipfile.ZipFile(target, "w") as dst:
                for item in src.infolist():
                    if item.filename == "images/desktops/gnome/provision.sh":
                        item.external_attr &= ~(0o100 << 16)
                    dst.writestr(item, src.read(item))
        with self.assertRaisesRegex(DeskError, "provision.sh differs"):
            check_build("v9.9.9-test", candidate)

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.pyz = cls.build("v9.9.9-test")
        cls.key = cls.dir / "test-key"
        cls.signers = cls.dir / "signers"
        cls.signers.write_text(keygen(cls.key))
        # A private copy with a throwaway trust root. A real release has no override for its key.
        cls.client = cls.dir / "client.pyz"
        with zipfile.ZipFile(cls.pyz) as src, zipfile.ZipFile(cls.client, "w") as dst:
            for item in src.infolist():
                dst.writestr(item, cls.signers.read_bytes() if item.filename == "desk/release_signers" else src.read(item))
        cls.client.write_bytes(b"#!/usr/bin/python3\n" + cls.client.read_bytes())
        sign(cls.client, cls.key)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    @classmethod
    def build(cls, version: str, name: str = "desk.pyz") -> Path:
        out = cls.dir / name
        subprocess.run([sys.executable, str(ROOT / "scripts" / "build.py"), "--version", version, "--output", str(out)],
                       check=True, capture_output=True)
        return out

    def desk(self, launcher: Path, *args: str, home: Path, **env) -> subprocess.CompletedProcess:
        environ = {**os.environ, "HOME": str(home), "XDG_CACHE_HOME": str(home / ".cache"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "PATH": f"{home / 'bin'}:{os.environ['PATH']}", **env}
        environ.pop("DESK_LAUNCHER", None)
        # The HTTPS download fails at once (nothing listens on port 9), so updates come from the fake gh.
        environ.update(https_proxy="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", no_proxy="", NO_PROXY="")
        return subprocess.run([sys.executable, str(launcher), *args], capture_output=True, text=True, env=environ,
                              timeout=120)

    def home(self) -> Path:
        home = Path(tempfile.mkdtemp(dir=self.dir))
        (home / ".claude").mkdir()
        (home / "bin").mkdir()
        (home / "bin" / "gh").write_text(FAKE_GH)
        (home / "bin" / "gh").chmod(0o755)
        return home

    def test_contents(self):
        with zipfile.ZipFile(self.pyz) as z:
            names = set(z.namelist())
            build = json.loads(z.read("BUILD.json"))
            provision = z.getinfo("images/desktops/gnome/provision.sh")
        self.assertLessEqual({"__main__.py", "desk/cli.py", "desk/guest_a11y.py", "images/distros/windows/block.toml",
                              "images/distros/windows/agent/agent.ps1", "skill/SKILL.md", "desk/release_signers"}, names)
        self.assertFalse([n for n in names if n.startswith(("tests/", ".git", "dist/")) or "__pycache__" in n])
        self.assertEqual(build["version"], "v9.9.9-test")
        self.assertRegex(build["repo"], r"^[\w.-]+/[\w.-]+$")
        self.assertTrue(provision.external_attr >> 16 & 0o111)  # a script keeps its mode
        self.assertTrue(self.pyz.read_bytes().startswith(b"#!/usr/bin/python3\n"))

    def test_the_packed_release_key_matches_the_first_install_fingerprint(self):
        with zipfile.ZipFile(self.pyz) as z:
            lines = z.read("desk/release_signers").decode().splitlines()
        [signer] = [line for line in lines if line and not line.startswith("#")]
        identity, key = signer.split(" ", 1)
        self.assertEqual(identity, "desk-release")
        fingerprint = subprocess.run(["ssh-keygen", "-l", "-E", "sha256", "-f", "-"], input=key + "\n",
                                     capture_output=True, text=True, timeout=10, check=True).stdout.split()[1]
        self.assertIn(fingerprint, (ROOT / "README.md").read_text())

    def test_the_build_id_covers_the_entry_point(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("build", ROOT / "scripts" / "build.py")
        build = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build)
        tree = self.dir / "tree"
        (tree / "scripts").mkdir(parents=True)
        (tree / "desk").mkdir()
        (tree / "desk" / "cli.py").write_text("code\n")
        (tree / "scripts" / "pyz_main.py").write_text("entry\n")
        before = build.build_id(tree, ["desk/cli.py"])
        (tree / "scripts" / "pyz_main.py").write_text("entry, changed\n")
        self.assertNotEqual(build.build_id(tree, ["desk/cli.py"]), before)

    def test_runs_unpacked_with_the_files_modes(self):
        home = self.home()
        with zipfile.ZipFile(self.pyz) as z:
            commit = json.loads(z.read("BUILD.json"))["commit"]
        expected = f"desk v9.9.9-test (release {commit}, {self.pyz})"
        # Give argparse room for the whole line, even with hyphens in the path.
        r = self.desk(self.pyz, "--version", home=home, COLUMNS=str(len(expected) + 10))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, expected + "\n")
        [unpacked] = (home / ".cache" / "desk").iterdir()
        self.assertTrue(os.access(unpacked / "images/desktops/gnome/provision.sh", os.X_OK))

    def installed(self, home: Path) -> Path:
        launcher = home / ".local" / "bin" / "desk"
        launcher.parent.mkdir(parents=True)
        launcher.write_bytes(self.client.read_bytes())
        r = self.desk(launcher, "install", "--quiet", home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        return launcher

    def test_install_and_update_without_the_repository(self):
        home = self.home()
        launcher = self.installed(home)
        skill = home / ".agents" / "skills" / "desk" / "SKILL.md"
        self.assertEqual(skill.read_text(), (ROOT / "skill" / "SKILL.md").read_text())
        self.assertFalse(skill.parent.is_symlink())  # a copy: the unpacked build is pruned some day
        self.assertEqual((home / ".claude" / "skills" / "desk").resolve(), skill.parent)

        same = self.desk(launcher, "update", home=home, FAKE_RELEASE=str(self.client))
        self.assertIn("is the newest release", same.stdout, same.stderr)
        broken = self.dir / "broken.pyz"
        broken.write_text("<html>rate limited</html>")
        sign(broken, self.key)
        r = self.desk(launcher, "update", home=home, FAKE_RELEASE=str(broken))
        self.assertEqual(r.returncode, 2)
        self.assertIn("is not a desk release", r.stderr)
        self.assertEqual(sorted(p.name for p in launcher.parent.iterdir()), ["desk"])  # no download left behind

        # A later release, whose skill says something else and has one file less.
        self.assertTrue((skill.parent / "openwrt.md").exists())
        rebuilt = self.dir / "newer.pyz"
        with zipfile.ZipFile(self.client) as src, zipfile.ZipFile(rebuilt, "w") as dst:
            for item in src.infolist():
                if item.filename == "skill/openwrt.md":
                    continue
                data = src.read(item.filename)
                if item.filename == "BUILD.json":
                    data = json.dumps({**json.loads(data), "version": "v9.9.10-test", "id": "newer-build"}).encode()
                elif item.filename == "skill/SKILL.md":
                    data = b"the newer skill\n"
                dst.writestr(item, data)
        rebuilt.write_bytes(b"#!/usr/bin/python3\n" + rebuilt.read_bytes())
        sign(rebuilt, self.key)
        r = self.desk(launcher, "update", home=home, FAKE_RELEASE=str(rebuilt))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("v9.9.9-test", r.stdout)
        self.assertIn("-> v9.9.10-test", r.stdout)
        self.assertEqual(launcher.read_bytes(), rebuilt.read_bytes())
        self.assertIn("v9.9.10-test", self.desk(launcher, "--version", home=home).stdout)
        self.assertEqual(skill.read_text(), "the newer skill\n")
        self.assertFalse((skill.parent / "openwrt.md").exists())

        # A second installation, with no gh on PATH. Only the HTTPS responses are local.
        home = self.home()
        launcher = self.installed(home)
        (home / "bin" / "ssh-keygen").symlink_to("/usr/bin/ssh-keygen")
        (home / "bin" / "gh").unlink()
        (home / "sitecustomize.py").write_text("""
import os, urllib.request
def fetch(url, timeout):
    assert url.startswith("https://github.com/") and "/releases/latest/download/" in url
    return open(os.environ["FAKE_RELEASE"] + {"desk.pyz": "", "desk.pyz.sig": ".sig"}[url.rsplit("/", 1)[1]], "rb")
urllib.request.urlopen = fetch
""")
        r = self.desk(launcher, "update", home=home, FAKE_RELEASE=str(rebuilt), PYTHONPATH=str(home),
                      PATH=str(home / "bin"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("v9.9.9-test", r.stdout)
        self.assertIn("-> v9.9.10-test", r.stdout)
        self.assertEqual(launcher.read_bytes(), rebuilt.read_bytes())

    def test_untrusted_downloads_are_not_read_as_releases_or_run(self):
        home = self.home()
        launcher = self.installed(home)
        skill = home / ".agents" / "skills" / "desk" / "SKILL.md"
        skill.write_text("installed skill\n")
        other = home / "other"
        other_signers = keygen(other)
        candidate = home / "desk.pyz"
        with zipfile.ZipFile(candidate, "w") as z:
            z.writestr("BUILD.json", json.dumps({"id": "candidate", "version": "v10", "commit": "abc"}))
            z.writestr("desk/release_signers", other_signers)
            z.writestr("__main__.py", "from pathlib import Path\n(Path.home() / 'ran').touch()")

        def refused(reason: str):
            r = self.desk(launcher, "update", home=home, FAKE_RELEASE=str(candidate))
            self.assertEqual(r.returncode, 2, r)
            self.assertIn(reason, r.stderr)
            self.assertNotIn("Traceback", r.stderr)
            self.assertFalse((home / "ran").exists())
            self.assertEqual(launcher.read_bytes(), self.client.read_bytes())
            self.assertEqual(skill.read_text(), "installed skill\n")
            self.assertEqual(list(launcher.parent.iterdir()), [launcher])

        refused("desk.pyz.sig")
        sign(candidate, other)
        refused("not a valid signature")
        sign(candidate, self.key, "file")
        refused("not a valid signature")
        sign(candidate, self.key)
        altered = bytearray(candidate.read_bytes())
        altered[altered.index(b"abc")] ^= 1
        candidate.write_bytes(altered)
        refused("not a valid signature")
        candidate.write_bytes(b"not even a zip file")
        refused("not a valid signature")
        candidate.write_bytes(self.client.read_bytes())  # even "already current" must verify
        refused("not a valid signature")

    def test_no_update_when_ssh_keygen_cannot_check(self):
        from unittest import mock

        from desk.config import DeskError
        from desk.install import verify_signature

        for error in (FileNotFoundError(), subprocess.TimeoutExpired("ssh-keygen", 30)):
            with self.subTest(error=error), mock.patch("subprocess.run", side_effect=error), \
                    self.assertRaisesRegex(DeskError, "ssh-keygen"):
                verify_signature(self.client)

    def test_the_release_gate_checks_the_pair_and_the_revision(self):
        from unittest import mock

        from desk.config import DeskError
        from scripts.verify_release import verify

        with mock.patch("desk.install.SIGNERS", self.signers):
            with self.assertRaisesRegex(DeskError, "missing desk.pyz.sig"):
                verify("v9.9.9-test", self.pyz)
            sign(self.pyz, self.key)
            verify("v9.9.9-test", self.pyz)
            with self.assertRaisesRegex(DeskError, "expected version"):
                verify("v9.9.10-test", self.pyz)
            with mock.patch("scripts.verify_release.git", return_value="0" * 40), \
                    self.assertRaisesRegex(DeskError, "expected revision"):
                verify("v9.9.9-test", self.pyz)
            # Valid signature, same BUILD.json, but a different payload.
            with self.assertRaisesRegex(DeskError, "release_signers differs"):
                verify("v9.9.9-test", self.client)
            self.pyz.with_suffix(".pyz.sig").write_bytes(self.client.with_suffix(".pyz.sig").read_bytes())
            with self.assertRaisesRegex(DeskError, "not a valid signature"):
                verify("v9.9.9-test", self.pyz)

    def test_without_libvirt_it_says_what_to_install(self):
        home = self.home()
        blocker = home / "nolibvirt"
        blocker.mkdir()
        (blocker / "libvirt.py").write_text("raise ModuleNotFoundError(name='libvirt')\n")
        r = self.desk(self.pyz, "--version", home=home, PYTHONPATH=str(blocker))
        self.assertEqual(r.returncode, 2)
        self.assertIn("sudo dnf install python3-libvirt", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_another_desk_on_path_is_left_alone(self):
        home = self.home()
        other = home / ".local" / "bin" / "desk"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\necho another desk\n")
        r = self.desk(self.pyz, "install", "--quiet", home=home)
        self.assertIn("is another desk", r.stdout)
        self.assertEqual(other.read_text(), "#!/bin/sh\necho another desk\n")

    def test_a_checkout_links_and_is_updated_by_git(self):
        home = self.home()
        r = self.desk(ROOT / "bin" / "desk", "install", "--quiet", home=home)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((home / ".local" / "bin" / "desk").resolve(), ROOT / "bin" / "desk")
        self.assertEqual((home / ".agents" / "skills" / "desk").resolve(), ROOT / "skill")
        r = self.desk(ROOT / "bin" / "desk", "update", home=home)
        self.assertEqual(r.returncode, 2)
        self.assertIn("git pull", r.stderr)


class Download(unittest.TestCase):
    """desk update fetches over HTTPS and turns to gh only when that fails."""

    def setUp(self):
        from desk import install

        self.install = install
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "desk.pyz"

    def response(self, *chunks: bytes):
        from unittest import mock

        r = mock.MagicMock()
        r.__enter__.return_value.read.side_effect = [*chunks, b""]
        return r

    def test_https_first_without_gh(self):
        from unittest import mock

        with mock.patch("urllib.request.urlopen", return_value=self.response(b"PK", b"zip")) as urlopen, \
                mock.patch("subprocess.run") as run:
            self.install._download("owner/desk", self.out)
        self.assertEqual(urlopen.call_args.args[0], "https://github.com/owner/desk/releases/latest/download/desk.pyz")
        run.assert_not_called()
        self.assertEqual(self.out.read_bytes(), b"PKzip")

    def test_gh_when_https_fails(self):
        import urllib.error
        from unittest import mock

        missing = urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        self.addCleanup(missing.close)
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch("urllib.request.urlopen", side_effect=missing), \
                mock.patch("shutil.which", return_value="/usr/bin/gh"), mock.patch("subprocess.run", return_value=done) as run:
            self.install._download("owner/desk", self.out)
        self.assertEqual(run.call_args.args[0][:5], ["gh", "release", "download", "--repo", "owner/desk"])

    def test_both_failing_names_both(self):
        import urllib.error
        from unittest import mock

        from desk.config import DeskError

        refused = urllib.error.URLError("Connection refused")
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 401: Bad credentials")
        with mock.patch("urllib.request.urlopen", side_effect=refused), \
                mock.patch("shutil.which", return_value="/usr/bin/gh"), mock.patch("subprocess.run", return_value=failed), \
                self.assertRaises(DeskError) as e:
            self.install._download("owner/desk", self.out)
        self.assertIn("Connection refused", str(e.exception))
        self.assertIn("Bad credentials", str(e.exception))
        with mock.patch("urllib.request.urlopen", side_effect=refused), mock.patch("shutil.which", return_value=None), \
                self.assertRaises(DeskError) as e:
            self.install._download("owner/desk", self.out)
        self.assertIn("gh auth login", str(e.exception))

    def test_a_download_that_trickles_ends_at_the_deadline(self):
        from unittest import mock

        with mock.patch("urllib.request.urlopen", return_value=self.response(b"a", b"b", b"c")), \
                mock.patch("time.monotonic", side_effect=[0, 1, 400, 401]), self.assertRaises(TimeoutError):
            self.install._fetch("https://example.org/desk.pyz", self.out, limit=300)


class Unpack(unittest.TestCase):
    def test_an_old_build_another_desk_removes_meanwhile_is_skipped(self):
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location("pyz_main", ROOT / "scripts" / "pyz_main.py")
        pyz_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pyz_main)
        with tempfile.TemporaryDirectory() as tmp:
            archive, cache = Path(tmp) / "desk.pyz", Path(tmp) / "cache"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("BUILD.json", json.dumps({"id": "new"}))
            (cache / "old").mkdir(parents=True)
            stat = Path.stat

            def gone(path, *args, **kwargs):
                if path.name == "old":
                    raise FileNotFoundError(path)
                return stat(path, *args, **kwargs)

            with mock.patch.object(Path, "stat", gone):
                self.assertEqual(pyz_main.unpack(archive, cache), cache / "new")

    def test_an_unpack_cut_off_leaves_nothing_behind(self):
        import errno
        import importlib.util
        from unittest import mock

        spec = importlib.util.spec_from_file_location("pyz_main", ROOT / "scripts" / "pyz_main.py")
        pyz_main = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(pyz_main)
        with tempfile.TemporaryDirectory() as tmp:
            archive, cache = Path(tmp) / "desk.pyz", Path(tmp) / "cache"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("BUILD.json", json.dumps({"id": "new"}))
            with mock.patch.object(zipfile.ZipFile, "extract", side_effect=OSError(errno.ENOSPC, "No space left")), \
                    self.assertRaises(OSError):
                pyz_main.unpack(archive, cache)
            self.assertEqual(list(cache.iterdir()), [])


class Notes(unittest.TestCase):
    """The notes of a release, from a repository of their own."""

    def setUp(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("notes", ROOT / "scripts" / "notes.py")
        self.notes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.notes)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q")

    def git(self, *args: str, cwd: Path | None = None):
        # Not the host's git settings (signing, hooks), and an identity where there is none (CI).
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.org",
               "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.org"}
        subprocess.run(["git", "-C", str(cwd or self.repo), *args], check=True, capture_output=True, env=env)

    def commit(self, *subjects: str):
        for subject in subjects:
            self.git("commit", "-q", "--allow-empty", "-m", subject)

    def test_breaking_changes_first_and_every_commit_once(self):
        self.commit("feat: the first command")
        self.git("tag", "v0.1.0")
        self.commit("fix: a step that times out says which", "docs: the scenario format")
        self.git("switch", "-q", "-c", "side")
        self.commit("feat!: the option --old is --new now", "fix: an @ref in a <pre> is found")
        self.git("switch", "-q", "-")
        self.git("merge", "-q", "--no-ff", "-m", "Merge branch 'side'", "side")
        self.commit("feat: a new command", "a subject without a type", "fix!: a key is refused where it was ignored")
        self.assertEqual(self.notes.notes(self.repo), """Changes since v0.1.0.

## Breaking changes

- the option --old is --new now
- a key is refused where it was ignored

## New

- a new command

## Fixes

- a step that times out says which
- an `@ref` in a `<pre>` is found

## Other changes

- docs: the scenario format
- a subject without a type
""")

    def test_the_tag_of_the_release_itself_is_not_its_base(self):
        self.commit("feat: the first command")
        self.git("tag", "v0.1.0")
        self.commit("fix: a step that times out says which")
        before = self.notes.notes(self.repo, "v0.2.0")
        self.assertIn("Changes since v0.1.0.", before)
        self.git("tag", "v0.2.0")
        self.assertEqual(self.notes.notes(self.repo, "v0.2.0"), before)  # as the workflow sees it
        self.assertEqual(self.notes.notes(self.repo), "Nothing changed since v0.2.0.\n")
        self.assertEqual(self.notes.notes(self.repo, "v0.2.1"), "Nothing changed since v0.2.0.\n")

    def test_without_an_earlier_tag_the_whole_history(self):
        self.commit("feat: the first command", "fix: a step that times out says which")
        whole = "The first release: every change so far.\n\n## New\n\n- the first command\n\n## Fixes\n\n" \
                "- a step that times out says which\n"
        self.assertEqual(self.notes.notes(self.repo), whole)
        self.git("tag", "v0.1.0")
        self.assertEqual(self.notes.notes(self.repo, "v0.1.0"), whole)

    def test_a_shallow_clone_is_refused_rather_than_read_as_the_first_release(self):
        self.commit("feat: the first command")
        self.git("tag", "v0.1.0")
        self.commit("fix: a step that times out says which")
        shallow = self.repo.parent / "shallow"
        self.git("clone", "-q", "--depth", "1", f"file://{self.repo}", str(shallow), cwd=self.repo.parent)
        with self.assertRaises(SystemExit) as e:
            self.notes.notes(shallow, "v0.2.0")
        self.assertIn("fetch-depth: 0", str(e.exception))


if __name__ == "__main__":
    unittest.main()

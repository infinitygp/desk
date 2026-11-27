"""The scenario format is a contract with the scenario files of the projects that use desk. The
corpus (tests/fixtures/scenarios/) holds files desk has accepted; `desk scenario check` must go on
accepting each one, and together they use every action and option. Files are added, never edited:
a change that needs one edited breaks files like it elsewhere."""

import contextlib
import io
import re
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from desk import cli, config, scenario
from desk.config import DeskError

CORPUS = Path(__file__).resolve().parent / "fixtures" / "scenarios"


def files() -> list[Path]:
    return sorted(CORPUS.glob("*.toml"))


def check(path: Path) -> str:
    """What `desk scenario check PATH` prints; a file it refuses raises its DeskError."""
    args = cli.build_parser().parse_args(["scenario", "check", str(path)])
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        args.func(args)
    return out.getvalue()


def unused(names: set[str], key: str) -> list[str]:
    """Those of `names` that no [[step]] (key "step") or [[observe]] table of the corpus uses."""
    used = set()
    for f in files():
        with f.open("rb") as fh:
            used.update(k for table in tomllib.load(fh).get(key, []) for k in table)
    return sorted(names - used)


class Corpus(unittest.TestCase):
    def test_scenario_check_accepts_every_file(self):
        self.assertTrue(files())
        for f in files():
            with self.subTest(f=f.name):
                # An image this host has not defined would be listed, not checked.
                self.assertNotIn("NOT CHECKED", check(f))

    def test_every_action_and_option_is_used(self):
        self.assertEqual(unused(scenario.ACTIONS, "step"), [], "actions no corpus file uses")
        self.assertEqual(unused(scenario.OPTIONS, "step"), [], "options no corpus file uses")
        self.assertEqual(unused(scenario.OBSERVE_KEYS, "observe"), [], "[[observe]] keys no corpus file uses")

    def test_only_the_images_the_tests_define(self):
        defined = {p.stem for p in (config.CONFIG_DIR / "images").glob("*.toml")}
        for f in files():
            with f.open("rb") as fh:
                data = tomllib.load(fh)
            named = {data["image"], *data.get("images", []), *data.get("build", {}).get("image", {}),
                     *([data["browser"]] if "browser" in data else [])}
            with self.subTest(f=f.name):
                self.assertLessEqual(named, defined)

    def test_a_dropped_action_names_the_file_and_step(self):
        with mock.patch.object(scenario, "ACTIONS", scenario.ACTIONS - {"scroll"}), \
                self.assertRaisesRegex(DeskError, r"linux-desktop\.toml: step \d+ needs exactly one of .*'scroll'"):
            check(CORPUS / "linux-desktop.toml")

    def test_a_new_action_without_a_file_is_named(self):
        with mock.patch.object(scenario, "ACTIONS", scenario.ACTIONS | {"teleport"}):
            self.assertEqual(unused(scenario.ACTIONS, "step"), ["teleport"])


if __name__ == "__main__":
    unittest.main()

"""Agents know desk from its skill: a command or a scenario key the skill does not name does not
exist for them. The bar: every command and subcommand of the parser is named in skill/*.md, but
for the few in HOST_ONLY, each named in the README or the docs/ file given there instead; every
action, option and [[observe]] key of the scenario format is named in skill/*.md.

Named means written in a code span or a fenced block: a command as `desk` followed by its words,
with global options (`desk -r RUN ssh`) between them allowed; a key as `key = ...` or as a span
of its own (`exact`). Whether the text around it says what the command does is not checked."""

import argparse
import re
import unittest
from pathlib import Path
from unittest import mock

from desk import cli, scenario

ROOT = Path(__file__).resolve().parent.parent
SKILL = sorted((ROOT / "skill").glob("*.md"))
# Commands only the host's owner runs: why, and the file that describes them instead of the skill.
HOST_ONLY = {
    "install": ("puts desk and its skill on the host, before an agent has either", "README.md"),
    "update": ("replaces the host's release of desk, skill included", "README.md"),
    "image set": ("changes the sizes the host builds and starts an image with; a run gets its own "
                  "with desk up --memory/--cpus, which the skill names", "docs/images.md"),
}
FENCE = re.compile(r"^```.*?^```", re.M | re.S)
# Markdown lets a code span go on over a line break, not over a blank line.
SPAN = re.compile(r"`((?:[^`\n]|\n(?!\n))+)`")
GLOBAL_OPTIONS = r"(?:\s+(?:-r|--run)(?:\s+|=)\S+)*"


def code(text: str) -> list[str]:
    """The fenced blocks and code spans of a Markdown text."""
    return FENCE.findall(text) + SPAN.findall(FENCE.sub("", text))


def code_of(paths: list[Path]) -> list[str]:
    return [c for p in paths for c in code(p.read_text())]


def commands(parser: argparse.ArgumentParser, words: tuple[str, ...] = ()) -> list[str]:
    """Every command and subcommand of the parser, as its words: "image set"."""
    found = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found += [" ".join((*words, name)), *commands(sub, (*words, name))]
    return found


def names_command(command: str, snippets: list[str]) -> bool:
    words = "".join(rf"\s+{re.escape(w)}" for w in command.split())
    pattern = re.compile(rf"(?<![\w-])desk{GLOBAL_OPTIONS}{words}(?![\w-])")
    return any(pattern.search(s) for s in snippets)


def names_key(key: str, snippets: list[str]) -> bool:
    pattern = re.compile(rf"(?<![\w-]){re.escape(key)}\s*=")
    return any(s.strip() == key or pattern.search(s) for s in snippets)


def relative(paths: list[Path]) -> str:
    return ", ".join(str(p.relative_to(ROOT)) for p in paths)


def unnamed_commands(parser: argparse.ArgumentParser) -> list[str]:
    skill = code_of(SKILL)
    missing = []
    for command in commands(parser):
        where = [ROOT / HOST_ONLY[command][1]] if command in HOST_ONLY else SKILL
        if not names_command(command, code_of(where) if command in HOST_ONLY else skill):
            missing.append(f"desk {command}: named in none of {relative(where)} (describe it in the skill, or "
                           "add it to HOST_ONLY with its reason and the file that describes it)")
    return missing


def unnamed_keys() -> list[str]:
    skill = code_of(SKILL)
    return [f"{key}: named in none of {relative(SKILL)}"
            for key in sorted(scenario.ACTIONS | scenario.OPTIONS | scenario.OBSERVE_KEYS)
            if not names_key(key, skill)]


class Docs(unittest.TestCase):
    def test_every_command_is_named(self):
        self.assertTrue(SKILL)
        self.assertEqual(unnamed_commands(cli.build_parser()), [])

    def test_every_action_option_and_observe_key_is_named_in_the_skill(self):
        self.assertEqual(unnamed_keys(), [])

    def test_each_host_only_command_has_a_reason_and_its_file(self):
        known = commands(cli.build_parser())
        for command, (reason, file) in HOST_ONLY.items():
            with self.subTest(command=command):
                self.assertIn(command, known, "no longer a command: drop it from HOST_ONLY")
                self.assertTrue(reason.strip())
                self.assertTrue(file == "README.md" or re.fullmatch(r"docs/[\w-]+\.md", file), file)
                self.assertTrue(names_command(command, code_of([ROOT / file])), f"{file} does not name it")

    def test_a_new_subcommand_is_named_with_the_files_searched(self):
        parser = cli.build_parser()
        root = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
        image = next(a for a in root.choices["image"]._actions if isinstance(a, argparse._SubParsersAction))
        image.add_parser("teleport")
        new = [m for m in unnamed_commands(parser) if m.startswith("desk image teleport: ")]
        self.assertEqual(len(new), 1)
        self.assertIn(f"named in none of {relative(SKILL)} (", new[0])

    def test_a_new_action_is_named(self):
        with mock.patch.object(scenario, "ACTIONS", scenario.ACTIONS | {"teleport"}):
            self.assertIn(f"teleport: named in none of {relative(SKILL)}", unnamed_keys())

    def test_global_options_may_stand_before_the_command(self):
        for text in ("`desk -r RUN ssh`", "`desk --run=ID ssh`", "```bash\nbin/desk -r a -r b ssh  # x\n```",
                     "`desk ssh`", "a span that goes on `desk\nssh` over a line"):
            with self.subTest(text=text):
                self.assertTrue(names_command("ssh", code(text)))
        for text in ("desk -r RUN ssh, in prose", "`desk sshd`", "`desk exec -- ssh host`", "`desk-ssh`",
                     "`desk\n\nssh`"):
            with self.subTest(text=text):
                self.assertFalse(names_command("ssh", code(text)))

    def test_a_key_is_named_as_toml_or_a_span_of_its_own(self):
        self.assertTrue(names_key("exact", code("with `role`, `exact`")))
        self.assertTrue(names_key("max_mb", code("```toml\nmax_mb = 1024\n```")))
        self.assertFalse(names_key("name", code("`desk click --name TEXT`, `name: x`")))
        self.assertFalse(names_key("pull", code("`desk pull REMOTE LOCAL`")))


if __name__ == "__main__":
    unittest.main()

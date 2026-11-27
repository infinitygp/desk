#!/usr/bin/python3
"""Prints the notes of a release: the subjects of the commits since the tag of the release before
it, breaking changes (`!` after the type, AGENTS.md "Commits") first, then new features, fixes and
the rest. Run by the release workflow, and before a tag by hand:

    /usr/bin/python3 scripts/notes.py [--version vX.Y.Z]
"""

import argparse
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SUBJECT = re.compile(r"(\w+)(?:\([^)]*\))?(!)?: (.+)")
SECTIONS = {"breaking": "Breaking changes", "feat": "New", "fix": "Fixes", "other": "Other changes"}


def git(repo: Path, *args: str) -> str:
    # stderr is not captured: a git that fails (no repository, dubious ownership) says why.
    return subprocess.run(["git", "-C", str(repo), *args], stdout=subprocess.PIPE, text=True, check=True).stdout.strip()


def literal(subject: str) -> str:
    """GitHub turns @name into a mention that notifies that user and takes <name> for HTML; a code
    span keeps such a word as it was written."""
    return re.sub(r"\S*[@<>]\S*", lambda m: f"`{m[0]}`", subject)


def notes(repo: Path, version: str | None = None) -> str:
    """The notes of HEAD released as version. Their base is the newest release tag HEAD contains,
    other than version's own: in the workflow HEAD has that tag already, before it HEAD has not."""
    if git(repo, "rev-parse", "--is-shallow-repository") == "true":
        raise SystemExit("notes: a shallow clone has no earlier tags to start from; fetch the whole history (fetch-depth: 0)")
    tags = [t for t in git(repo, "tag", "--list", "v*", "--merged", "HEAD", "--sort=-v:refname").splitlines() if t != version]
    base = tags[0] if tags else None
    subjects = git(repo, "log", "--no-merges", "--reverse", "--format=%s", f"{base}..HEAD" if base else "HEAD").splitlines()
    if not subjects:
        return f"Nothing changed since {base}.\n"
    groups = {key: [] for key in SECTIONS}
    for subject in subjects:
        m = SUBJECT.fullmatch(subject)
        if m and m[2]:
            groups["breaking"].append(m[3])
        elif m and m[1] in ("feat", "fix"):
            groups[m[1]].append(m[3])
        else:
            groups["other"].append(subject)
    lines = [f"Changes since {base}." if base else "The first release: every change so far."]
    for key, title in SECTIONS.items():
        if groups[key]:
            lines += ["", f"## {title}", "", *(f"- {literal(s)}" for s in groups[key])]
    return "\n".join(lines) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--version", help="the release the notes are for, e.g. v0.3.0 (its own tag is not their base)")
    print(notes(ROOT, ap.parse_args().version), end="")


if __name__ == "__main__":
    main()

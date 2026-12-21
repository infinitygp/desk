"""Check the signed file against the checkout without running or rebuilding it.

    /usr/bin/python3 -m scripts.verify_release vX.Y.Z dist/desk.pyz
"""

import argparse
import hashlib
import json
import zipfile
from pathlib import Path

from desk.config import DeskError
from desk.install import verify_signature
from scripts.build import ROOT, build_id, git, repo_slug, sources


def verify(version: str, pyz: Path) -> None:
    verify_signature(pyz)
    check_build(version, pyz)


def check_build(version: str, pyz: Path) -> None:
    """Compare a candidate with a clean checkout before signing. Downloads must use verify()."""
    files = sources()
    revision = git("rev-parse", "HEAD")
    expected = {"version": version, "revision": revision, "repo": repo_slug(), "id": build_id(ROOT, files)}
    with pyz.open("rb") as f:
        if f.readline(128) != b"#!/usr/bin/python3\n":
            raise DeskError("desk.pyz: expected /usr/bin/python3 as the interpreter")
    with zipfile.ZipFile(pyz) as z:
        info = json.loads(z.read("BUILD.json"))
        for field, value in expected.items():
            if info.get(field) != value:
                raise DeskError(f"desk.pyz: expected {field} {value}, got {info.get(field)}")
        # A local git may abbreviate a commit to a different length than the runner's.
        if not info.get("commit") or not revision.startswith(info["commit"]):
            raise DeskError(f"desk.pyz: wrong commit for {revision}")
        if sorted(p for p in z.namelist() if not p.endswith("/")) != sorted([*files, "__main__.py", "BUILD.json"]):
            raise DeskError("desk.pyz: file list differs from the checkout")
        for name in [*files, "__main__.py"]:
            source = ROOT / ("scripts/pyz_main.py" if name == "__main__.py" else name)
            executable = bool(z.getinfo(name).external_attr >> 16 & 0o100)
            if z.read(name) != source.read_bytes() or executable != bool(source.stat().st_mode & 0o100):
                raise DeskError(f"desk.pyz: {name} differs from the checkout")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("version")
    ap.add_argument("pyz", type=Path)
    args = ap.parse_args()
    try:
        verify(args.version, args.pyz)
    except (DeskError, OSError, KeyError, ValueError, zipfile.BadZipFile) as e:
        ap.error(str(e))
    print(f"Verified {args.version}: sha256:{hashlib.sha256(args.pyz.read_bytes()).hexdigest()}  {args.pyz}")

"""Example: desk image list --json | python3 scripts/image_inventory.py"""

import json
import sys


def main():
    data = json.load(sys.stdin)
    if data.get("schema") != 1:
        sys.exit("unsupported image inventory schema")
    for image in data["images"]:
        name = image["name"]
        if image.get("kind") != "variant":
            print(name, image["state"])
            continue
        base = image["base_build"]
        warm = image["warm_build"]
        test = image["last_selftest"]
        checked = test and test["current"] and test["result"] == "passed"
        print(
            name,
            "on",
            base["id"] if base else "no install",
            "extra bytes:",
            warm["allocated_bytes"] if warm else 0,
            "passed" if checked else "no current pass",
            "cleanup candidate" if image.get("cleanup_blockers") == [] else "keep",
        )


if __name__ == "__main__":
    main()

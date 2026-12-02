#!/usr/bin/env python3
"""Print the `tam label rename` commands for the entity vocabulary (TAM-862).

    python3 tools/vocabulary/apply.py                 # review the commands
    python3 tools/vocabulary/apply.py | sh            # apply them (local or TAM_API_URL)

Labels already renamed, or absent from the board, make `tam` exit non-zero for
that one line; the rest still run. Re-running is harmless.

The real mapping is entity_labels.local.json beside this file, kept out of git
because the repo is public. entity_labels.json has the same shape with
placeholder codenames; applying it would rename labels to the placeholders, so
it is refused.
"""

import json
import shlex
import sys
from pathlib import Path


HERE = Path(__file__).resolve().parent
LOCAL = HERE / "entity_labels.local.json"


def mapping(path=None):
    if path is None:
        if not LOCAL.exists():
            sys.exit(f"{LOCAL.name} not found: the committed entity_labels.json has placeholder "
                     f"codenames. Put the real mapping in {LOCAL} (git-ignored).")
        path = LOCAL
    data = json.loads(Path(path).read_text())
    return [(old, prefix + old) for prefix, olds in data.items() if not prefix.startswith("_")
            for old in olds]


def main():
    for old, new in mapping(*sys.argv[1:2]):
        print(f"tam label rename {shlex.quote(old)} {shlex.quote(new)}")


if __name__ == "__main__":
    main()

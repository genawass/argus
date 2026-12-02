#!/usr/bin/env python3
"""Print the `tam label rename` commands for the entity vocabulary (TAM-862).

    python3 tools/vocabulary/apply.py                 # review the commands
    python3 tools/vocabulary/apply.py | sh            # apply them (local or TAM_API_URL)

Labels already renamed, or absent from the board, make `tam` exit non-zero for
that one line; the rest still run. Re-running is harmless.
"""

import json
import shlex
import sys
from pathlib import Path


def mapping(path=Path(__file__).with_name("entity_labels.json")):
    data = json.loads(Path(path).read_text())
    return [(old, prefix + old) for prefix, olds in data.items() if not prefix.startswith("_")
            for old in olds]


def main():
    for old, new in mapping(*sys.argv[1:2]):
        print(f"tam label rename {shlex.quote(old)} {shlex.quote(new)}")


if __name__ == "__main__":
    main()

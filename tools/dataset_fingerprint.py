#!/usr/bin/env python3
"""Fingerprint a dataset's labels, for the `dataset_sha256` run param (TAM-860).

    python3 tools/dataset_fingerprint.py /mnt/datasets/data/detection/<dataset>

Hashes every regular file under <dataset>/labels (or the whole directory when
there is no labels/), so the result changes when a label changes, appears,
disappears or moves, and not when an mtime or an image does. Labels are what
silently diverged in TAM-846; images are large and do not change.

The value is exactly what coreutils gives, so a node without this repo can
compute it too:

    cd <dataset>/labels && find . -type f -print0 | LC_ALL=C sort -z \
        | xargs -0 sha256sum | sha256sum | cut -d' ' -f1

Record it with the run, and register a dataset's value as `sha256` in the
config.json `datasets` entry, so the nightly lint flags a run whose labels differ:

    tam param set TAM-123 dataset_sha256=$(python3 tools/dataset_fingerprint.py DIR)

Stdlib only, so it runs on any node.
"""

import argparse
import hashlib
import os
import sys


def fingerprint(directory, subdir="labels"):
    base = os.path.join(directory, subdir) if subdir else directory
    if subdir and not os.path.isdir(base):
        base = directory
    if not os.path.isdir(base):
        raise SystemExit(f"not a directory: {base}")
    paths = []
    for root, dirs, files in os.walk(base):
        dirs.sort()
        for name in files:
            full = os.path.join(root, name)
            if os.path.isfile(full) and not os.path.islink(full):
                paths.append(os.path.relpath(full, base))
    outer = hashlib.sha256()
    # `sha256sum` lines over `find .` paths, in byte order: see the docstring.
    for rel in sorted(paths, key=os.fsencode):
        inner = hashlib.sha256()
        with open(os.path.join(base, rel), "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                inner.update(chunk)
        outer.update(inner.hexdigest().encode() + b"  ./" + os.fsencode(rel) + b"\n")
    return outer.hexdigest(), len(paths)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("directory")
    ap.add_argument("--subdir", default="labels",
                    help="part of the dataset to hash (default labels; '' for everything)")
    ap.add_argument("-v", "--verbose", action="store_true", help="report the file count on stderr")
    args = ap.parse_args(argv)
    digest, n = fingerprint(args.directory, args.subdir)
    if args.verbose:
        print(f"{n} files", file=sys.stderr)
    print(digest)


if __name__ == "__main__":
    main()

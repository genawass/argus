#!/usr/bin/env python3
"""Index code and Markdown with Graphify's local structural extractor.

Run with the Python interpreter from the installed Graphify environment, from
the repository root, then run `graphify cluster-only . --no-label`.
"""
import json
from pathlib import Path

from graphify.detect import detect
from graphify.extract import extract


def main():
    root = Path.cwd()
    detected = detect(root)
    code = [Path(p) for p in detected['files']['code']]
    docs = [Path(p) for p in detected['files'].get('document', [])
            if Path(p).suffix.lower() in ('.md', '.mdx', '.qmd')]
    result = extract(code + docs, root=root, cache_root=root, max_workers=2)
    output = root / 'graphify-out' / 'graph.json'
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False))
    print(f"Indexed {len(code)} code files and {len(docs)} Markdown files: "
          f"{len(result['nodes'])} nodes, {len(result['edges'])} edges; "
          "run graphify cluster-only . --no-label")


if __name__ == '__main__':
    main()

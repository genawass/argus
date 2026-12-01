#!/usr/bin/env python3
"""Render each entity's findings into the page shape the TAM-845 pilot used.

    python3 render.py WORKDIR

Writes WORKDIR/pages/<entity>.md. Only accepted findings appear in the main sections;
superseded ones are listed with what replaced them, and rejected ones are only counted.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import read_json  # noqa: E402

SECTIONS = (("result", "Results"), ("ruled_out", "Ruled out / what did not work"),
            ("pitfall", "Pitfalls"), ("supersedes", "Corrections"))


def page(entity, findings):
    mine = [f for f in findings if entity in f["entities"]]
    cur = [f for f in mine if f["status"] == "current"]
    sup = [f for f in mine if f["status"] == "superseded"]
    rej = [f for f in mine if f["status"] == "rejected"]
    by_id = {f["id"]: f for f in findings}
    sources = sorted({f["source"] for f in cur}, key=lambda k: int(k.split("-")[1]))
    out = ["---", 'type: "TAM knowledge page"', f'entity: "{entity}"',
           'generated: {"by": "tools/knowledge_ingest"}',
           f"sources: [{', '.join(sources)}]", "---", "",
           f"# {entity}", "",
           f"{len(cur)} current findings from {len(sources)} issues; "
           f"{len(sup)} superseded; {len(rej)} rejected by the checks (not shown).", ""]
    for kind, title in SECTIONS:
        items = [f for f in cur if f["kind"] == kind]
        if not items:
            continue
        out += [f"## {title}", ""]
        for f in items:
            flag = " ⚠ unverified numbers: " + ", ".join(f["checks"]["numbers_unverified"]) \
                if f["checks"]["numbers_unverified"] else ""
            if f.get("disputed_with"):          # TAM-858: two current findings in tension
                flag += " ⚠ disputed with " + ", ".join(
                    f"{d} [{by_id[d]['source']}]" for d in f["disputed_with"] if d in by_id)
            out.append(f"- {f['claim']} [{f['source']}] ({f['id']}){flag}")
        out.append("")
    if sup:
        out += ["## Superseded", ""]
        for f in sup:
            new = by_id.get(f.get("superseded_by"), {})
            out.append(f"- ~~{f['claim']}~~ [{f['source']}] ({f['id']}) → {new.get('id')}: "
                       f"{new.get('claim')} [{new.get('source')}]")
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("workdir")
    args = ap.parse_args()
    W = Path(args.workdir)
    findings = read_json(W / "findings.json", [])
    entities = sorted({e for f in findings for e in f["entities"]})
    (W / "pages").mkdir(parents=True, exist_ok=True)
    for e in entities:
        (W / "pages" / f"{e}.md").write_text(page(e, findings) + "\n")
        print(f"pages/{e}.md")


if __name__ == "__main__":
    main()

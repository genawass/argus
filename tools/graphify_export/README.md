# Graphify findings experiment

See [BENCHMARK.md](BENCHMARK.md) for the initial retrieval comparison and its limits.

This prototype copies a snapshot of TAM findings into a separate Graphify node-link
JSON graph. It does not change TAM or the original Graphify graph. Finding nodes
contain the full source record in `tam_finding`, including quote, review fields,
status, and links. Edges connect entities to findings and findings to source issues;
supersession and dispute edges are included when both findings are in the snapshot.
The source record retains links to findings outside the snapshot. `EXTRACTED` on an
edge means the relationship was copied from structured TAM data, not that the claim
was verified. Finding labels include status; check the full source record and issue
before relying on a claim. Rejected and superseded findings are included unless the
snapshot is filtered.

```sh
./bin/tam finding list --json > /tmp/findings.json
python3 tools/graphify_export/export.py /tmp/findings.json \
  --base /path/to/graphify-out/graph.json --out /tmp/combined.json
graphify explain 'tam:entity:tool/argus' --graph /tmp/combined.json
```

The base must be a persisted Graphify node-link graph with `links` (run Graphify
clustering on raw extraction output first). Omit `--base` for a findings-only graph.
The output contains potentially sensitive findings and quotes: store it with the
same care as TAM data. Rebuild from a fresh snapshot and original base for updates;
this is not a synchronization service. Existing graph clusters are not recomputed.

To connect an entity to a code node, provide a reviewed JSON object mapping exact
TAM entity labels to exact base graph node IDs with `--map /path/to/map.json`, e.g.
`{"tool/argus": "some_graphify_node_id"}`. No automatic entity matching is done.
The example mapping must refer to a real entity in the snapshot and a node in the
base. Graphify rebuilds can change node IDs, so revalidate mappings on each run.
Graphify's display may omit custom attributes; inspect `tam_finding` in the JSON
for quote and review details. An undirected base graph does not preserve direction
in Graphify traversal, even though relation names remain attached to edges.

## Rebuild the local code and documentation graph

The structural indexer uses the installed Graphify Python environment. It extracts
code, SQL and Markdown headings and explicit references locally; it does not perform
semantic document analysis. The SQL parser must be available to that environment.
For a temporary parser installation, set `GRAPHIFY_PY` to the Python interpreter
used by your Graphify installation:

```sh
uv pip install --target /tmp/argus-graphify-deps tree-sitter-sql
PYTHONPATH=/tmp/argus-graphify-deps \
  "$GRAPHIFY_PY" tools/graphify_export/index_structural.py
PYTHONPATH=/tmp/argus-graphify-deps graphify cluster-only . --no-label
```

The interpreter path is installation-specific. Indexing rewrites `graph.json`;
clustering then refreshes the report and visualization. Rebuild the combined findings
graph separately afterwards. Review the extractor's warnings for incomplete files.

#!/usr/bin/env python3
"""Build an experimental Graphify graph from a TAM finding-list snapshot."""
import argparse
import json
from pathlib import Path


def build(snapshot, base=None, mappings=None):
    findings = snapshot.get('data') if isinstance(snapshot, dict) else snapshot
    if not isinstance(findings, list):
        raise ValueError('expected a TAM finding list or JSON envelope')
    graph = json.loads(json.dumps(base)) if base is not None else {
        'directed': True, 'multigraph': False, 'graph': {}, 'nodes': [], 'links': []}
    if 'links' not in graph or not isinstance(graph.get('nodes'), list):
        raise ValueError('expected a Graphify node-link graph with nodes and links')
    nodes, links = graph['nodes'], graph['links']
    ids = {n['id'] for n in nodes}
    if len(ids) != len(nodes):
        raise ValueError('base graph has duplicate node IDs')
    base_ids = set(ids)
    pairs = {(e['source'], e['target']) for e in links}
    if not graph.get('directed', False):
        pairs |= {(b, a) for a, b in pairs}

    def node(id, **attrs):
        if id in ids:
            raise ValueError(f'node ID already exists: {id}')
        ids.add(id)
        nodes.append(dict(id=id, **attrs))

    def edge(source, target, relation):
        if (source, target) in pairs:
            raise ValueError(f'duplicate edge endpoints: {source}, {target}')
        pairs.add((source, target))
        links.append(dict(source=source, target=target, relation=relation,
                          confidence='EXTRACTED', source_file='TAM findings'))

    finding_ids = {str(f['id']).removeprefix('F') for f in findings}
    if len(finding_ids) != len(findings):
        raise ValueError('duplicate finding IDs')
    entities = sorted({e for f in findings for e in f['entities']})
    issues = sorted({f['issue'] for f in findings})
    for entity in entities:
        node('tam:entity:' + entity, label=entity, type='tam_entity', source_file='TAM')
    for issue in issues:
        node('tam:issue:' + issue, label=issue, type='tam_issue', source_file='TAM')
    for f in findings:
        fid = str(f['id']).removeprefix('F')
        # Keep every field from the source, including the quote and review state.
        node('tam:finding:' + fid, label=f"F{fid} [{f['status']}] {f['claim']}",
             type='tam_finding', source_file=f['issue'], tam_finding=f)
        edge('tam:entity:' + f['entities'][0], 'tam:finding:' + fid, 'has_finding')
        for entity in f['entities'][1:]:
            edge('tam:entity:' + entity, 'tam:finding:' + fid, 'has_finding')
        edge('tam:finding:' + fid, 'tam:issue:' + f['issue'], 'sourced_from')
    for f in findings:
        fid = str(f['id']).removeprefix('F')
        for target in f.get('supersedes', []):
            target = str(target).removeprefix('F')
            if target in finding_ids:
                edge('tam:finding:' + fid, 'tam:finding:' + target, 'supersedes')
        for target in f.get('disputed_with', []):
            target = str(target).removeprefix('F')
            if target in finding_ids and fid < target:
                edge('tam:finding:' + fid, 'tam:finding:' + target, 'disputed')
    for entity, target in (mappings or {}).items():
        if entity not in entities or target not in base_ids:
            raise ValueError(f'unknown entity or base node: {entity} -> {target}')
        edge('tam:entity:' + entity, target, 'mapped_to')
    return graph


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('findings', type=Path, help='tam finding list --json output')
    p.add_argument('--base', type=Path, help='existing Graphify graph.json')
    p.add_argument('--map', type=Path, help='JSON object mapping TAM entities to base node IDs')
    p.add_argument('--out', type=Path, required=True, help='new graph file (never the input)')
    a = p.parse_args()
    inputs = [x.resolve() for x in (a.findings, a.base, a.map) if x]
    if a.out.resolve() in inputs:
        p.error('output must not overwrite an input')
    try:
        read = lambda path: json.loads(path.read_text())
        graph = build(read(a.findings), read(a.base) if a.base else None,
                      read(a.map) if a.map else None)
        a.out.write_text(json.dumps(graph, indent=2, ensure_ascii=False) + '\n')
    except (ValueError, KeyError, TypeError, OSError) as exc:
        p.exit(1, f'export failed: {exc}\n')
    print(f"Wrote {len(graph['nodes'])} nodes and {len(graph['links'])} edges to {a.out}")


if __name__ == '__main__':
    main()

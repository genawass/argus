# Retrieval comparison, 2026-12-21

This is a small diagnostic, not a blind or representative evaluation. One live
Argus entity had 256 findings. We selected six questions and eight target finding
IDs from a local snapshot, including two questions where both sides of a dispute
were targets. The selection and questions were made after inspecting the findings;
they are not an independently judged ground truth. All six target retrieval of
findings; they do not measure complete cross-issue, documentation, or code answers.
The snapshot and query outputs
contain site data and are not committed.

The Argus baseline was `tam finding list --entity <entity> --json`, plus
`tam finding show <id> --json` for detail. The list returned all 256 records in
ID order; this is not a question-ranked search. The target records appeared at
positions 1, 2, 3, 4, 68, 73, 82 and 130. Direct lookup included the source issue,
quote, status and dispute IDs. Those positions measure scanning burden, not recall
at a relevance rank.

For Graphify, the entity's findings were exported into the existing code/document
Graphify graph. We ran each natural-language question with `graphify query`, a
2,000-token budget and default traversal, then repeated it with the entity as a
seed at depth two. A target counted as returned only if its `F<id>` label appeared
in CLI output. A question passed only if all its selected targets appeared.

| Question type | Targets | Unseeded | Entity seeded |
| --- | ---: | ---: | ---: |
| Whether a requested metric was logged | 1 | 1/1 | 0/1 |
| Whether per-class metrics were logged | 1 | 1/1 | 0/1 |
| Whether a pretraining dataset was misconfigured | 1 | 0/1 | 0/1 |
| What happened to a pretraining run | 1 | 0/1 | 0/1 |
| Missing data and the disputed recommended manifest | 2 | 2/2 | 1/2 |
| Training schedule: dispute and supersession | 2 | 2/2 | 0/2 |

Unseeded output included all selected targets for 4/6 questions (6/8 target
occurrences). Seeded output included one of eight targets and no complete answer.
These results are sensitive to the question wording, budget, graph ordering and
snapshot. They do not establish that Graphify improves overall retrieval.

None of the eight target source quotes appeared in the unseeded query output;
they remain in the JSON node's `tam_finding.quote`. Graphify `explain` for a
known finding did show its source issue. Targeted undirected `path` calls showed
one dispute and one supersession edge, but the base graph is undirected, so the
path output must not be used to infer which finding supersedes which. The Argus
finding record remains authoritative for direction and review state.

**Decision:** keep this as a local experiment. The current test demonstrates
navigation and some keyword retrieval, but not a quality advantage over the Argus
baseline, and it exposes an evidence-display gap. Do not schedule publication or
automatic synchronization based on this result. A follow-up should use a wider,
preselected and independently judged question set, compare an actual ranked
baseline, and present source quotes and both sides of disputes before treating the
graph as an answer source.

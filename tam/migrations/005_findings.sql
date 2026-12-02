-- Findings: what the board has learned, as data (TAM-859).
--
-- An issue records work; a finding records one claim the next engineer on an
-- entity (a model, a dataset, a tool) should know before starting, with a
-- verbatim quote from the issue it came from. Findings are written by the
-- off-core ingest job (tools/knowledge_ingest) over the API; the core holds the
-- rules and stays model-free.
--
-- finding         one claim, its source issue, provenance and review state
-- finding_entity  the entity labels it is about (an issue can touch several)
-- finding_link    `supersedes` (the target becomes superseded) or `disputed`
--                 (both stay current, a reader sees the tension)

CREATE TABLE finding (
    id                 INTEGER PRIMARY KEY,
    issue_id           INTEGER REFERENCES issue(id) ON DELETE SET NULL,
    issue_key          TEXT NOT NULL,     -- survives deletion of the issue
    kind               TEXT NOT NULL
                       CHECK (kind IN ('result','ruled_out','supersedes','pitfall')),
    claim              TEXT NOT NULL,
    quote              TEXT NOT NULL CHECK (length(trim(quote)) > 0),
    status             TEXT NOT NULL DEFAULT 'current'
                       CHECK (status IN ('current','superseded','rejected')),
    superseded_by      INTEGER REFERENCES finding(id) ON DELETE SET NULL,
    numbers_unverified TEXT,              -- JSON list from ingest's number check
    observed_at        TEXT NOT NULL,     -- the issue state it was read from
    generated_by       TEXT,              -- model + prompt version, or a person
    verified_by        TEXT,
    verified_at        TEXT,
    review_note        TEXT,
    created_at         TEXT NOT NULL
);
CREATE INDEX idx_finding_issue  ON finding(issue_key);
CREATE INDEX idx_finding_status ON finding(status);

CREATE TABLE finding_entity (
    finding_id INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE,
    entity     TEXT NOT NULL,
    PRIMARY KEY (finding_id, entity)
);
CREATE INDEX idx_finding_entity ON finding_entity(entity);

CREATE TABLE finding_link (
    id         INTEGER PRIMARY KEY,
    from_id    INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE,
    to_id      INTEGER NOT NULL REFERENCES finding(id) ON DELETE CASCADE,
    relation   TEXT NOT NULL CHECK (relation IN ('supersedes','disputed')),
    reason     TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (from_id, to_id, relation),
    CHECK (from_id <> to_id)
);
CREATE INDEX idx_finding_link_to ON finding_link(to_id);

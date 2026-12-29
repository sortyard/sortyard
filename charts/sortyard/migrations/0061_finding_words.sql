-- 0061 — what a review found, as who may answer the item reads it (SY-DEC-049).
--
-- One row per stay whose detail holds findings or a fix's answers: a copy of the words in it
-- (each finding's key, file and text, each answer's reason), with every secret the lanes know and
-- every credential-shaped text masked. The kernel service writes it
-- (sortyard.services.finding_words); getItemFindings alone reads it. The stay itself is never
-- changed. `made_of` is the md5 of the detail the copy was made from: a stay written again since
-- has no copy until the next pass. `whole` is false while a fix's whole result, which holds its
-- reasons uncut, is not kept yet: the copy is then made again.
--
-- Reverses with:
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.finding_words;
--   DELETE FROM sortyard.schema_migration WHERE version = '0061_finding_words';
--   COMMIT;
CREATE TABLE sortyard.finding_words (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sequence integer NOT NULL,
    made_of text NOT NULL,
    words jsonb NOT NULL,
    whole boolean NOT NULL,
    made_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, sequence),
    FOREIGN KEY (workspace_id, item_id, sequence)
        REFERENCES sortyard.item_run (workspace_id, item_id, sequence) ON DELETE CASCADE
);

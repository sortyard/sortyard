-- 0061 — what a review found, as who may answer the item reads it (SY-DEC-049).
--
-- One row per stay whose detail holds findings or a fix's answers: a copy of the words in it
-- (each finding's key, file and text, each answer's reason, a delivery review's reason), with every
-- secret the lanes know and every credential-shaped text masked. The kernel service writes it
-- (sortyard.services.finding_words); getItemFindings alone reads it. The stay itself is never
-- changed. `made_of` is the md5 of the detail the copy was made from: a stay written again since
-- has no copy until the next pass.
--
-- And credential_gone: when the object of each credential value that a slot once held was deleted
-- (sortyard.secrets.revision.collect). Nothing can mask such a value any more, so the words of a
-- Job that began before then, unless copied before, are withheld. Never a value. Of the values
-- deleted before this migration there is no record: each slot written more than once stands for its
-- own, at its last write and the ten minutes a replaced value is kept (revision.GRACE).
--
-- Reverses with:
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.finding_words;
--   DROP TABLE IF EXISTS sortyard.credential_gone;
--   DELETE FROM sortyard.schema_migration WHERE version = '0061_finding_words';
--   COMMIT;
CREATE TABLE sortyard.finding_words (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sequence integer NOT NULL,
    made_of text NOT NULL,
    words jsonb NOT NULL,
    made_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id, sequence),
    FOREIGN KEY (workspace_id, item_id, sequence)
        REFERENCES sortyard.item_run (workspace_id, item_id, sequence) ON DELETE CASCADE
);

CREATE TABLE sortyard.credential_gone (
    ref text PRIMARY KEY,
    gone_at timestamptz NOT NULL
);
INSERT INTO sortyard.credential_gone (ref, gone_at)
SELECT slot, least(updated_at + interval '10 minutes', now()) FROM sortyard.credential_slot WHERE revision > 1;

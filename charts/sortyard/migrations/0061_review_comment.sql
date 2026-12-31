-- 0061 — the comment that says on a pull request what its reviews found, in counts
-- (sy-review-result-on-the-pull).
--
-- The kernel's review-comment loop (sortyard.services.review_comment) keeps one comment on the
-- pull request of each item that was reviewed. One row per item: the pull request, the id of its
-- comment there (so an edit needs no search), the SHA-256 of the text last written (so the same
-- text is not sent twice), the item's transition the loop last looked at, when, and whether that
-- look is still to be done again (`failed`: GitHub refused or was away, or the kernel stopped).
-- `creating` is set before the comment is made and cleared with GitHub's answer: found set, the
-- comment may be there with its id lost, and is looked for before another is made.
--
-- An item that has ended by now is marked as looked at: no comment is written on old pull requests.
--
-- Reverses with:
--   BEGIN;
--   DROP TABLE IF EXISTS sortyard.review_comment;
--   DELETE FROM sortyard.schema_migration WHERE version = '0061_review_comment';
--   COMMIT;
CREATE TABLE sortyard.review_comment (
    workspace_id text NOT NULL,
    item_id text NOT NULL,
    sequence integer NOT NULL,
    pull_number integer,
    comment_id bigint,
    creating boolean NOT NULL DEFAULT false,
    written text,
    failed boolean NOT NULL DEFAULT false,
    tried_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, item_id),
    FOREIGN KEY (workspace_id, item_id) REFERENCES sortyard.item (workspace_id, id)
);
INSERT INTO sortyard.review_comment (workspace_id, item_id, sequence)
    SELECT workspace_id, id, sequence FROM sortyard.item WHERE state_kind = 'terminal';

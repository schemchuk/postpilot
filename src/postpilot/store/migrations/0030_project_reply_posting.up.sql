-- ADR 030 decisions 3, 5: where a reply was posted, and Delete from its notice.
ALTER TABLE project_replies
    ADD COLUMN channel text,
    ADD COLUMN video text,
    ADD COLUMN reply_id text,
    ADD COLUMN posted_at timestamptz,
    ADD COLUMN delete_requested_at timestamptz,
    ADD CONSTRAINT project_replies_posted CHECK (
        (state IN ('POSTED', 'DELETED'))
        = (reply_id IS NOT NULL AND channel IS NOT NULL AND posted_at IS NOT NULL)
    );

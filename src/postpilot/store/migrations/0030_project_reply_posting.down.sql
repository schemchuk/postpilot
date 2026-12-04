ALTER TABLE project_replies
    DROP CONSTRAINT project_replies_posted,
    DROP COLUMN channel,
    DROP COLUMN video,
    DROP COLUMN reply_id,
    DROP COLUMN posted_at,
    DROP COLUMN delete_requested_at;

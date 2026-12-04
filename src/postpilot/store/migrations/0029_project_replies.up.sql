-- ADR 030: reply releases post his approved replies under YouTube comments.
CREATE TABLE project_replies (
    reply_uuid uuid PRIMARY KEY,
    project text NOT NULL,
    id text NOT NULL,
    tag text NOT NULL CHECK (tag = 'reply/' || id),
    target text NOT NULL,
    target_item uuid NOT NULL REFERENCES items (id),
    comment text NOT NULL,
    approval text NOT NULL CHECK (approval IN ('auto', 'tap')),
    release_at timestamptz NOT NULL,
    reply text NOT NULL CHECK (char_length(reply) BETWEEN 1 AND 10000),
    assets jsonb NOT NULL,
    channels text[] NOT NULL CHECK (cardinality(channels) > 0),
    state text NOT NULL CHECK (
        state IN (
            'AWAITING_APPROVAL', 'APPROVED', 'SKIPPED', 'POSTING', 'POSTED', 'FAILED', 'DELETED'
        )
    ),
    approved_by bigint,
    fingerprint text NOT NULL,
    preview_message_id bigint,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project, id)
);

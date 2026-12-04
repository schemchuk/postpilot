-- ADR 029: edit releases change a published YouTube video's title, description and cover.
CREATE TABLE project_edits (
    edit_uuid uuid PRIMARY KEY,
    project text NOT NULL,
    id text NOT NULL,
    tag text NOT NULL CHECK (tag = 'edit/' || id),
    target text NOT NULL,
    target_item uuid NOT NULL REFERENCES items (id),
    approval text NOT NULL CHECK (approval IN ('auto', 'tap')),
    release_at timestamptz NOT NULL,
    title text,
    description text,
    assets jsonb NOT NULL,
    channels text[] NOT NULL CHECK (cardinality(channels) > 0),
    state text NOT NULL CHECK (
        state IN ('AWAITING_APPROVAL', 'APPROVED', 'SKIPPED', 'APPLYING', 'APPLIED', 'FAILED')
    ),
    approved_by bigint,
    fingerprint text NOT NULL,
    preview_message_id bigint,
    old_values jsonb,
    error text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (project, id),
    CHECK (title IS NOT NULL OR description IS NOT NULL OR assets ? 'cover.png')
);

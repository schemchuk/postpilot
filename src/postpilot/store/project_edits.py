"""Edit releases of a project (ADR 029): new packaging for a published YouTube video."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from postpilot.store.project_items import Asset

type EditStatus = Literal["new", "replaced", "unchanged", "refused"]


@dataclass(frozen=True)
class EditTarget:
    item_id: UUID
    ai: bool
    # YouTube channel -> video id, only publications that reached PUBLISHED.
    videos: dict[str, str]


@dataclass(frozen=True)
class ProjectEdit:
    id: str
    project: str
    target: str
    target_item: UUID
    ai: bool
    approval: str
    release_at: datetime
    title: str | None
    description: str | None
    assets: dict[str, Asset]
    channels: tuple[str, ...]
    fingerprint: str

    @property
    def tag(self) -> str:
        return f"edit/{self.id}"


@dataclass(frozen=True)
class StoredEdit:
    uuid: UUID
    edit: ProjectEdit
    state: str
    # channel -> {title, description: before the edit; applied; new_title, new_description}
    old_values: dict[str, dict[str, object]]


class ProjectEditStore:
    def __init__(self, conn: Connection[TupleRow]) -> None:
        self.conn = conn

    def target(self, project: str, reel: str) -> EditTarget | None:
        """The project's reel and its published YouTube videos (ADR 029 decision 1)."""
        with self.conn.transaction():
            row = self.conn.execute(
                "SELECT item_id, ai FROM project_items "
                "WHERE project = %s AND id = %s AND kind = 'reel'",
                (project, reel),
            ).fetchone()
            if row is None:
                return None
            item_id, ai = row
            rows = self.conn.execute(
                # The LIKE pair is network_of(channel) == "youtube" (ADR 027 decision 6).
                "SELECT channel, remote_id FROM item_publications WHERE item_id = %s "
                "AND status = 'PUBLISHED' AND remote_id IS NOT NULL "
                "AND (channel = 'youtube' OR channel LIKE 'youtube-%%') ORDER BY channel",
                (item_id,),
            ).fetchall()
        return EditTarget(UUID(str(item_id)), bool(ai), dict(rows))

    def seen(self, project: str, tag: str, fingerprint: str) -> bool:
        with self.conn.transaction():
            return (
                self.conn.execute(
                    """
                SELECT 1 FROM project_edits WHERE project = %s AND tag = %s AND fingerprint = %s
                UNION ALL
                SELECT 1 FROM project_rejections WHERE project = %s AND tag = %s AND fingerprint = %s
                """,
                    (project, tag, fingerprint) * 2,
                ).fetchone()
                is not None
            )

    def save(self, edit: ProjectEdit) -> tuple[EditStatus, UUID | None]:
        """Store a new edit or replace one not yet applied; returns its uuid."""
        state = "APPROVED" if edit.approval == "auto" else "AWAITING_APPROVAL"
        values = (
            edit.target,
            edit.target_item,
            edit.approval,
            edit.release_at,
            edit.title,
            edit.description,
            Jsonb(edit.assets),
            list(edit.channels),
            state,
            edit.fingerprint,
        )
        with self.conn.transaction():
            self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext(%s))",
                (f"edit:{edit.project}:{edit.id}",),
            )
            previous = self.conn.execute(
                "SELECT edit_uuid, state, target, release_at, title, description, assets, "
                "channels FROM project_edits WHERE project = %s AND id = %s FOR UPDATE",
                (edit.project, edit.id),
            ).fetchone()
            if previous is None:
                edit_uuid = uuid4()
                self.conn.execute(
                    """
                    INSERT INTO project_edits (edit_uuid, project, id, tag, target, target_item,
                        approval, release_at, title, description, assets, channels, state,
                        fingerprint)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (edit_uuid, edit.project, edit.id, edit.tag, *values),
                )
                return "new", edit_uuid
            edit_uuid, previous_state, *previous_values = previous
            if previous_state in {"APPLYING", "APPLIED", "SKIPPED"}:
                return "refused", None
            current = (
                edit.target,
                edit.release_at,
                edit.title,
                edit.description,
                edit.assets,
                list(edit.channels),
            )
            if tuple(previous_values) == current:
                self.conn.execute(
                    "UPDATE project_edits SET fingerprint = %s WHERE edit_uuid = %s",
                    (edit.fingerprint, edit_uuid),
                )
                return "unchanged", edit_uuid
            self.conn.execute(
                """
                UPDATE project_edits SET target = %s, target_item = %s, approval = %s,
                    release_at = %s, title = %s, description = %s, assets = %s, channels = %s,
                    state = %s, fingerprint = %s, approved_by = NULL, preview_message_id = NULL,
                    error = NULL, updated_at = now(),
                    -- A replaced failed edit goes to every channel again; the values from
                    -- before the first attempt stay the old ones.
                    old_values = (
                        SELECT jsonb_object_agg(key, value || '{"applied": false}'::jsonb)
                        FROM jsonb_each(old_values)
                    )
                WHERE edit_uuid = %s
                """,
                (*values, edit_uuid),
            )
            return "replaced", edit_uuid

    def set_preview_message(self, edit_uuid: UUID, message_id: int) -> None:
        self.conn.execute(
            "UPDATE project_edits SET preview_message_id = %s WHERE edit_uuid = %s",
            (message_id, edit_uuid),
        )

    def resolve_preview(
        self, edit_uuid: UUID, message_id: int, sender: int, approve: bool
    ) -> bool:
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    """
                    UPDATE project_edits SET state = %s, approved_by = %s, updated_at = now()
                    WHERE edit_uuid = %s AND preview_message_id = %s
                        AND approval = 'tap' AND state = 'AWAITING_APPROVAL'
                    """,
                    (
                        "APPROVED" if approve else "SKIPPED",
                        sender if approve else None,
                        edit_uuid,
                        message_id,
                    ),
                ).rowcount
            )

    # --- T35b: applying edits on YouTube (ADR 029 decisions 4, 6; ADR 022) ---

    def due(self, now: datetime) -> list[UUID]:
        """Approved edits whose time has come; APPLYING ones were interrupted and resume."""
        with self.conn.transaction():
            rows = self.conn.execute(
                "SELECT edit_uuid FROM project_edits "
                "WHERE state IN ('APPROVED', 'APPLYING') AND release_at <= %s "
                "ORDER BY release_at, edit_uuid",
                (now,),
            ).fetchall()
        return [UUID(str(edit_uuid)) for (edit_uuid,) in rows]

    def get(self, edit_uuid: UUID) -> StoredEdit | None:
        with self.conn.transaction():
            row = self.conn.execute(
                """
                SELECT e.id, e.project, e.target, e.target_item, f.ai, e.approval,
                    e.release_at, e.title, e.description, e.assets, e.channels,
                    e.fingerprint, e.state, e.old_values
                FROM project_edits e JOIN project_items f ON f.item_id = e.target_item
                WHERE e.edit_uuid = %s
                """,
                (edit_uuid,),
            ).fetchone()
        if row is None:
            return None
        (
            edit_id,
            project,
            target,
            target_item,
            ai,
            approval,
            release_at,
            title,
            description,
            assets,
            channels,
            fingerprint,
            state,
            old_values,
        ) = row
        edit = ProjectEdit(
            edit_id,
            project,
            target,
            UUID(str(target_item)),
            bool(ai),
            approval,
            release_at,
            title,
            description,
            assets,
            tuple(channels),
            fingerprint,
        )
        return StoredEdit(edit_uuid, edit, state, old_values or {})

    def start(self, edit_uuid: UUID) -> bool:
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    "UPDATE project_edits SET state = 'APPLYING', updated_at = now() "
                    "WHERE edit_uuid = %s AND state IN ('APPROVED', 'APPLYING')",
                    (edit_uuid,),
                ).rowcount
            )

    def hold(self, edit_uuid: UUID) -> None:
        """Back to the queue (quota): the next run carries on."""
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE project_edits SET state = 'APPROVED', updated_at = now() "
                "WHERE edit_uuid = %s AND state = 'APPLYING'",
                (edit_uuid,),
            )

    def keep_old(
        self, edit_uuid: UUID, channel: str, title: str, description: str
    ) -> None:
        """The video's values before the first change; a retry keeps the first ones."""
        with self.conn.transaction():
            self.conn.execute(
                """
                UPDATE project_edits SET old_values = coalesce(old_values, '{}'::jsonb)
                    || jsonb_build_object(%s::text, jsonb_build_object(
                        'title', %s::text, 'description', %s::text, 'applied', false))
                WHERE edit_uuid = %s AND NOT coalesce(old_values, '{}'::jsonb) ? %s
                """,
                (channel, title, description, edit_uuid, channel),
            )

    def channel_applied(
        self, edit_uuid: UUID, channel: str, title: str, description: str
    ) -> None:
        with self.conn.transaction():
            self.conn.execute(
                """
                UPDATE project_edits SET old_values = jsonb_set(old_values, ARRAY[%s::text],
                    old_values -> %s::text || jsonb_build_object('applied', true,
                        'new_title', %s::text, 'new_description', %s::text))
                WHERE edit_uuid = %s AND old_values ? %s
                """,
                (channel, channel, title, description, edit_uuid, channel),
            )

    def finish(self, edit_uuid: UUID, error: str | None) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE project_edits SET state = %s, error = %s, updated_at = now() "
                "WHERE edit_uuid = %s AND state = 'APPLYING'",
                ("FAILED" if error else "APPLIED", error, edit_uuid),
            )

    def resolve_failed(self, edit_uuid: UUID, message_id: int, retry: bool) -> bool:
        """Retry or Skip on a failure notice (ADR 022); the message holds the buttons."""
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    """
                    UPDATE project_edits SET state = %s, error = NULL, updated_at = now()
                    WHERE edit_uuid = %s AND preview_message_id = %s AND state = 'FAILED'
                    """,
                    ("APPROVED" if retry else "SKIPPED", edit_uuid, message_id),
                ).rowcount
            )

    def set_result_message(self, edit_uuid: UUID, message_id: int) -> None:
        """The failure notice's message carries Retry / Skip (column shared with previews)."""
        with self.conn.transaction():
            self.set_preview_message(edit_uuid, message_id)

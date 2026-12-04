"""Reply releases of a project (ADR 030): his approved replies under YouTube comments."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import TupleRow
from psycopg.types.json import Jsonb

from postpilot.store.project_edits import EditTarget, ProjectEditStore
from postpilot.store.project_items import Asset

type ReplyStatus = Literal["new", "replaced", "unchanged", "refused"]
# A reply that reached YouTube (or was dropped) is never replaced by a new release.
FINAL_STATES = frozenset({"POSTING", "POSTED", "SKIPPED", "DELETED"})


@dataclass(frozen=True)
class ProjectReply:
    id: str
    project: str
    target: str
    target_item: UUID
    comment: str
    approval: str
    release_at: datetime
    reply: str
    assets: dict[str, Asset]
    channels: tuple[str, ...]
    fingerprint: str

    @property
    def tag(self) -> str:
        return f"reply/{self.id}"


@dataclass(frozen=True)
class StoredReply:
    uuid: UUID
    reply: ProjectReply
    state: str
    created_at: datetime
    channel: str | None
    video: str | None
    reply_id: str | None


class ProjectReplyStore:
    def __init__(self, conn: Connection[TupleRow]) -> None:
        self.conn = conn

    def target(self, project: str, reel: str) -> EditTarget | None:
        """The project's reel and its published YouTube videos (ADR 030 decision 1)."""
        return ProjectEditStore(self.conn).target(project, reel)

    def seen(self, project: str, tag: str, fingerprint: str) -> bool:
        with self.conn.transaction():
            return (
                self.conn.execute(
                    """
                SELECT 1 FROM project_replies WHERE project = %s AND tag = %s AND fingerprint = %s
                UNION ALL
                SELECT 1 FROM project_rejections WHERE project = %s AND tag = %s AND fingerprint = %s
                """,
                    (project, tag, fingerprint) * 2,
                ).fetchone()
                is not None
            )

    def save(self, reply: ProjectReply) -> tuple[ReplyStatus, UUID | None]:
        """Store a new reply or replace one not yet posted; returns its uuid."""
        state = "APPROVED" if reply.approval == "auto" else "AWAITING_APPROVAL"
        values = (
            reply.target,
            reply.target_item,
            reply.comment,
            reply.approval,
            reply.release_at,
            reply.reply,
            Jsonb(reply.assets),
            list(reply.channels),
            state,
            reply.fingerprint,
        )
        with self.conn.transaction():
            self.conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(current_schema()), hashtext(%s))",
                (f"reply:{reply.project}:{reply.id}",),
            )
            previous = self.conn.execute(
                "SELECT reply_uuid, state, target, comment, release_at, reply, assets, "
                "channels FROM project_replies WHERE project = %s AND id = %s FOR UPDATE",
                (reply.project, reply.id),
            ).fetchone()
            if previous is None:
                reply_uuid = uuid4()
                self.conn.execute(
                    """
                    INSERT INTO project_replies (reply_uuid, project, id, tag, target,
                        target_item, comment, approval, release_at, reply, assets, channels,
                        state, fingerprint)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (reply_uuid, reply.project, reply.id, reply.tag, *values),
                )
                return "new", reply_uuid
            reply_uuid, previous_state, *previous_values = previous
            if previous_state in FINAL_STATES:
                return "refused", None
            current = (
                reply.target,
                reply.comment,
                reply.release_at,
                reply.reply,
                reply.assets,
                list(reply.channels),
            )
            if tuple(previous_values) == current:
                self.conn.execute(
                    "UPDATE project_replies SET fingerprint = %s WHERE reply_uuid = %s",
                    (reply.fingerprint, reply_uuid),
                )
                return "unchanged", reply_uuid
            self.conn.execute(
                """
                UPDATE project_replies SET target = %s, target_item = %s, comment = %s,
                    approval = %s, release_at = %s, reply = %s, assets = %s, channels = %s,
                    state = %s, fingerprint = %s, approved_by = NULL, preview_message_id = NULL,
                    error = NULL, updated_at = now()
                WHERE reply_uuid = %s
                """,
                (*values, reply_uuid),
            )
            return "replaced", reply_uuid

    def set_preview_message(self, reply_uuid: UUID, message_id: int) -> None:
        self.conn.execute(
            "UPDATE project_replies SET preview_message_id = %s WHERE reply_uuid = %s",
            (message_id, reply_uuid),
        )

    def resolve_preview(
        self, reply_uuid: UUID, message_id: int, sender: int, approve: bool
    ) -> bool:
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    """
                    UPDATE project_replies SET state = %s, approved_by = %s, updated_at = now()
                    WHERE reply_uuid = %s AND preview_message_id = %s
                        AND approval = 'tap' AND state = 'AWAITING_APPROVAL'
                    """,
                    (
                        "APPROVED" if approve else "SKIPPED",
                        sender if approve else None,
                        reply_uuid,
                        message_id,
                    ),
                ).rowcount
            )

    # --- T36b: posting replies on YouTube (ADR 030 decisions 3, 4, 5; ADR 022) ---

    def due(self, now: datetime) -> list[UUID]:
        """Approved replies whose time has come; POSTING ones were interrupted and resume."""
        with self.conn.transaction():
            rows = self.conn.execute(
                "SELECT reply_uuid FROM project_replies "
                "WHERE state IN ('APPROVED', 'POSTING') AND release_at <= %s "
                "ORDER BY release_at, reply_uuid",
                (now,),
            ).fetchall()
        return [UUID(str(reply_uuid)) for (reply_uuid,) in rows]

    def to_delete(self) -> list[UUID]:
        with self.conn.transaction():
            rows = self.conn.execute(
                "SELECT reply_uuid FROM project_replies "
                "WHERE state = 'POSTED' AND delete_requested_at IS NOT NULL "
                "ORDER BY delete_requested_at, reply_uuid"
            ).fetchall()
        return [UUID(str(reply_uuid)) for (reply_uuid,) in rows]

    def get(self, reply_uuid: UUID) -> StoredReply | None:
        with self.conn.transaction():
            row = self.conn.execute(
                """
                SELECT id, project, target, target_item, comment, approval, release_at,
                    reply, assets, channels, fingerprint, state, created_at, channel, video,
                    reply_id
                FROM project_replies WHERE reply_uuid = %s
                """,
                (reply_uuid,),
            ).fetchone()
        if row is None:
            return None
        (
            reply_id_,
            project,
            target,
            target_item,
            comment,
            approval,
            release_at,
            text,
            assets,
            channels,
            fingerprint,
            state,
            created_at,
            channel,
            video,
            reply_id,
        ) = row
        reply = ProjectReply(
            reply_id_,
            project,
            target,
            UUID(str(target_item)),
            comment,
            approval,
            release_at,
            text,
            assets,
            tuple(channels),
            fingerprint,
        )
        return StoredReply(
            reply_uuid, reply, state, created_at, channel, video, reply_id
        )

    def posted_since(self, project: str, since: datetime) -> int:
        """Replies of the project posted at or after `since` (deleted ones count too)."""
        with self.conn.transaction():
            row = self.conn.execute(
                "SELECT count(*) FROM project_replies "
                "WHERE project = %s AND posted_at >= %s",
                (project, since),
            ).fetchone()
        return int(row[0]) if row is not None else 0

    def start(self, reply_uuid: UUID) -> bool:
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    "UPDATE project_replies SET state = 'POSTING', updated_at = now() "
                    "WHERE reply_uuid = %s AND state IN ('APPROVED', 'POSTING')",
                    (reply_uuid,),
                ).rowcount
            )

    def hold(self, reply_uuid: UUID) -> None:
        """Back to the queue (quota): the next run carries on."""
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE project_replies SET state = 'APPROVED', updated_at = now() "
                "WHERE reply_uuid = %s AND state = 'POSTING'",
                (reply_uuid,),
            )

    def posted(
        self,
        reply_uuid: UUID,
        channel: str,
        video: str,
        reply_id: str,
        now: datetime,
    ) -> None:
        with self.conn.transaction():
            self.conn.execute(
                """
                UPDATE project_replies SET state = 'POSTED', channel = %s, video = %s,
                    reply_id = %s, posted_at = %s, error = NULL, updated_at = now()
                WHERE reply_uuid = %s AND state = 'POSTING'
                """,
                (channel, video, reply_id, now, reply_uuid),
            )

    def failed(self, reply_uuid: UUID, error: str) -> None:
        with self.conn.transaction():
            self.conn.execute(
                "UPDATE project_replies SET state = 'FAILED', error = %s, updated_at = now() "
                "WHERE reply_uuid = %s AND state = 'POSTING'",
                (error, reply_uuid),
            )

    def set_result_message(self, reply_uuid: UUID, message_id: int) -> None:
        """The result notice carries Delete or Retry / Skip (column shared with previews)."""
        with self.conn.transaction():
            self.set_preview_message(reply_uuid, message_id)

    def resolve_failed(self, reply_uuid: UUID, message_id: int, retry: bool) -> bool:
        """Retry or Skip on a failure notice (ADR 022); the message holds the buttons."""
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    """
                    UPDATE project_replies SET state = %s, error = NULL, updated_at = now()
                    WHERE reply_uuid = %s AND preview_message_id = %s AND state = 'FAILED'
                    """,
                    ("APPROVED" if retry else "SKIPPED", reply_uuid, message_id),
                ).rowcount
            )

    def request_delete(self, reply_uuid: UUID, message_id: int) -> bool:
        """Delete on the posted notice: only a reply postpilot posted (ADR 030 decision 5)."""
        with self.conn.transaction():
            return bool(
                self.conn.execute(
                    """
                    UPDATE project_replies SET delete_requested_at = now(), updated_at = now()
                    WHERE reply_uuid = %s AND preview_message_id = %s AND state = 'POSTED'
                        AND reply_id IS NOT NULL AND delete_requested_at IS NULL
                    """,
                    (reply_uuid, message_id),
                ).rowcount
            )

    def deleted(self, reply_uuid: UUID, error: str | None) -> None:
        """After comments.delete: DELETED, or back to POSTED with the error kept."""
        with self.conn.transaction():
            self.conn.execute(
                """
                UPDATE project_replies SET state = %s, error = %s,
                    delete_requested_at = NULL, updated_at = now()
                WHERE reply_uuid = %s AND state = 'POSTED'
                """,
                ("POSTED" if error else "DELETED", error, reply_uuid),
            )


def day_start(now: datetime, tz: ZoneInfo) -> datetime:
    """Midnight of `now`'s day in `tz`: the 20-a-day window (ADR 030 decision 4)."""
    local = now.astimezone(tz)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight

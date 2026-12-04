"""Reply releases of a project (ADR 030): his approved replies under YouTube comments."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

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

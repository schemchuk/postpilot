"""Intake of `reply/<id>` releases (ADR 030): his approved reply under a YouTube comment."""

import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from postpilot.notify.handles import account_label
from postpilot.notify.telegram import Notifier
from postpilot.notify.words import WEEKDAYS, status_label
from postpilot.projects import Project, Projects
from postpilot.sources.release_assets import (
    ProjectRelease,
    Rejected,
    _asset_hash,
    _release_time,
    _text,
)
from postpilot.store.project_replies import ProjectReply, ProjectReplyStore

REPLY_KEYS = {"v", "kind", "id", "release_at", "ai", "target", "comment"}
REPLY_LIMIT = 10_000  # YouTube's limit for a comment, in characters
_TARGET = re.compile(r"reel/([a-z0-9]+(?:-[a-z0-9]+)*)")
# A top-level comment (thread) id; a reply's id has a dot and is refused.
_COMMENT = re.compile(r"[A-Za-z0-9_-]{10,100}")


def read_reply(
    release: ProjectRelease,
    project: Project,
    data: dict[str, object],
    reply_id: str,
    now: datetime,
    fingerprint: str,
    store: ProjectReplyStore,
) -> ProjectReply:
    missing, unknown = REPLY_KEYS - data.keys(), data.keys() - REPLY_KEYS
    if missing or unknown:
        raise Rejected(
            f"manifest.json keys are invalid (missing: {sorted(missing)}, unknown: {sorted(unknown)})"
        )
    if not isinstance(data["ai"], bool):
        raise Rejected("ai must be a boolean")
    release_at = _release_time(data["release_at"], now)
    comment = data["comment"]
    if not isinstance(comment, str) or not _COMMENT.fullmatch(comment):
        raise Rejected("comment must be the id of a top-level YouTube comment")
    target_tag = data["target"]
    match = _TARGET.fullmatch(target_tag) if isinstance(target_tag, str) else None
    if match is None or len(match[1]) > 80:
        raise Rejected("target must be the tag of a reel, reel/<id>")
    target = store.target(project.key, match[1])
    if target is None:
        raise Rejected(f"target {target_tag} is not a reel of project {project.key}")
    channels = tuple(c for c in target.videos if c in project.channels)
    if not channels:
        raise Rejected(
            f"target {target_tag} has no published YouTube video on the project's channels"
        )
    if "reply.txt" not in release.metadata:
        raise Rejected("reply.txt is required")
    content = release.download("reply.txt", release.asset_url("reply.txt"))
    # Used as written (ADR 030 decision 2): only the file's surrounding whitespace goes.
    text = _text(content, "reply.txt", 4 * REPLY_LIMIT).strip()
    if len(text) > REPLY_LIMIT:
        raise Rejected(f"reply.txt must be 1-{REPLY_LIMIT} characters after trimming")
    return ProjectReply(
        reply_id,
        project.key,
        match[1],
        target.item_id,
        comment,
        project.approval,
        release_at,
        text,
        {"reply.txt": _asset_hash(content)},
        channels,
        fingerprint,
    )


def reply_notice(
    project: Project,
    reply: ProjectReply,
    status: str,
    store: ProjectReplyStore,
    projects: Projects,
) -> str:
    local = reply.release_at.astimezone(ZoneInfo("Europe/Berlin"))
    when = f"{WEEKDAYS[local.weekday()]} {local:%d.%m %H:%M} за Берліном"
    target = store.target(reply.project, reply.target)
    videos = target.videos if target is not None else {}
    lines = [
        f"Проєкт {project.key} {reply.tag} · відповідь під reel/{reply.target} · {when} · {status_label(status)}",
        f"Коментар: {reply.comment}",
    ]
    for channel in reply.channels:
        account = projects.account(channel)
        name = (
            account_label(channel, account.network, account.handle)
            if account is not None and account.handle is not None
            else channel
        )
        video = quote(videos.get(channel, ""), safe="")
        lines.append(
            f"{name}: https://www.youtube.com/watch?v={video}&lc={quote(reply.comment)}"
        )
    lines += [
        "Відповідь (як написано, без позначки ШІ):",
        reply.reply,
        f"https://github.com/{project.repo}/releases/tag/{quote(reply.tag)}",
    ]
    return "\n".join(lines)


def intake_reply(
    release: ProjectRelease,
    project: Project,
    projects: Projects,
    data: dict[str, object],
    reply_id: str,
    now: datetime,
    fingerprint: str,
    store: ProjectReplyStore,
    notify: Notifier,
) -> bool:
    """True when a preview now waits for his Approve."""
    reply = read_reply(release, project, data, reply_id, now, fingerprint, store)
    with store.conn.transaction():
        status, reply_uuid = store.save(reply)
        if status == "refused":
            raise Rejected(
                "replacement refused: the reply was already posted, skipped or deleted"
            )
        if status == "unchanged":
            return False
        assert reply_uuid is not None
        notice = reply_notice(project, reply, status, store, projects)
        if project.approval == "auto":
            notify.send_alert(notice)
            return False
        message_id = notify.send_reply_preview(reply_uuid, notice)
        store.set_preview_message(reply_uuid, message_id)
        return True


def is_reply(tag: str) -> bool:
    return tag.partition("/")[0] == "reply"

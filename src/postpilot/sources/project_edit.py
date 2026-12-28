"""Intake of `edit/<id>` releases (ADR 029): new packaging for a published YouTube video."""

import re
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from postpilot.channels.youtube import _MAX_THUMBNAIL_BYTES, youtube_description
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
from postpilot.store.project_edits import ProjectEdit, ProjectEditStore
from postpilot.store.project_items import Asset

EDIT_KEYS = {"v", "kind", "id", "release_at", "ai", "target"}
EDIT_ASSETS = ("title.txt", "description.txt", "cover.png")
_TARGET = re.compile(r"reel/([a-z0-9]+(?:-[a-z0-9]+)*)")
_PNG = b"\x89PNG\r\n\x1a\n"
_DESCRIPTION_BYTES = 5000


def read_edit(
    release: ProjectRelease,
    project: Project,
    projects: Projects,
    data: dict[str, object],
    edit_id: str,
    now: datetime,
    fingerprint: str,
    store: ProjectEditStore,
) -> tuple[ProjectEdit, bytes | None]:
    missing, unknown = EDIT_KEYS - data.keys(), data.keys() - EDIT_KEYS
    if missing or unknown:
        raise Rejected(
            f"manifest.json keys are invalid (missing: {sorted(missing)}, unknown: {sorted(unknown)})"
        )
    ai = data["ai"]
    if not isinstance(ai, bool):
        raise Rejected("ai must be a boolean")
    release_at = _release_time(data["release_at"], now)
    target_tag = data["target"]
    match = _TARGET.fullmatch(target_tag) if isinstance(target_tag, str) else None
    if match is None or len(match[1]) > 80:
        raise Rejected("target must be the tag of a reel, reel/<id>")
    target = store.target(project.key, match[1])
    if target is None:
        raise Rejected(f"target {target_tag} is not a reel of project {project.key}")
    if ai != target.ai:
        raise Rejected(f"ai must match the target reel ({str(target.ai).lower()})")
    channels = tuple(c for c in target.videos if c in project.channels)
    if not channels:
        raise Rejected(
            f"target {target_tag} has no published YouTube video on the project's channels"
        )
    names = [name for name in EDIT_ASSETS if name in release.metadata]
    if not names:
        raise Rejected("provide at least one of title.txt, description.txt, cover.png")
    assets: dict[str, Asset] = {}

    def download(name: str) -> bytes:
        content = release.download(name, release.asset_url(name))
        assets[name] = _asset_hash(content)
        return content

    title = description = cover = None
    if "title.txt" in names:
        title = _text(download("title.txt"), "title.txt", 400).strip()
        if len(title) > 100:
            raise Rejected("title.txt must be 1-100 characters after trimming")
    if "description.txt" in names:
        description = _text(
            download("description.txt"), "description.txt", _DESCRIPTION_BYTES
        )
        for channel in channels:
            account = projects.account(channel)
            label = account.ai_label if account is not None else None
            if (
                len(youtube_description(description, ai, label).encode())
                > _DESCRIPTION_BYTES
            ):
                raise Rejected(
                    "description.txt exceeds 5000 UTF-8 bytes on YouTube (including any AI label)"
                )
    if "cover.png" in names:
        cover = download("cover.png")
        if not cover.startswith(_PNG):
            raise Rejected("cover.png must have a PNG signature")
        if len(cover) > _MAX_THUMBNAIL_BYTES:
            raise Rejected("cover.png exceeds 2097152 bytes for a YouTube thumbnail")
    edit = ProjectEdit(
        edit_id,
        project.key,
        match[1],
        target.item_id,
        ai,
        project.approval,
        release_at,
        title,
        description,
        assets,
        channels,
        fingerprint,
    )
    return edit, cover


def _links(edit: ProjectEdit, store: ProjectEditStore, projects: Projects) -> list[str]:
    target = store.target(edit.project, edit.target)
    videos = target.videos if target is not None else {}
    lines = []
    for channel in edit.channels:
        account = projects.account(channel)
        name = (
            account_label(channel, account.network, account.handle)
            if account is not None and account.handle is not None
            else channel
        )
        video = quote(videos.get(channel, ""), safe="")
        lines.append(f"{name}: https://www.youtube.com/shorts/{video}")
    return lines


def edit_notice(
    project: Project,
    edit: ProjectEdit,
    status: str,
    store: ProjectEditStore,
    projects: Projects,
) -> str:
    local = edit.release_at.astimezone(ZoneInfo("Europe/Berlin"))
    when = f"{WEEKDAYS[local.weekday()]} {local:%d.%m %H:%M} за Берліном"
    lines = [
        f"Проєкт {project.key} {edit.tag} · правка reel/{edit.target} · {when} · {status_label(status)}",
        *_links(edit, store, projects),
        f"Новий заголовок: {edit.title}"
        if edit.title is not None
        else "Заголовок: без змін",
        "Нова обкладинка: так"
        if "cover.png" in edit.assets
        else "Обкладинка: без змін",
    ]
    if edit.description is not None:
        lines.append(f"Новий опис (позначка ШІ {'лишається' if edit.ai else 'немає'}):")
        lines.append(edit.description)
    else:
        lines.append("Опис: без змін")
    lines.append(f"https://github.com/{project.repo}/releases/tag/{quote(edit.tag)}")
    return "\n".join(lines)


def intake_edit(
    release: ProjectRelease,
    project: Project,
    projects: Projects,
    data: dict[str, object],
    edit_id: str,
    now: datetime,
    fingerprint: str,
    store: ProjectEditStore,
    notify: Notifier,
) -> bool:
    """True when a preview now waits for his Approve."""
    edit, cover = read_edit(
        release, project, projects, data, edit_id, now, fingerprint, store
    )
    with store.conn.transaction():
        status, edit_uuid = store.save(edit)
        if status == "refused":
            raise Rejected(
                "replacement refused: the edit was already applied or skipped"
            )
        if status == "unchanged":
            return False
        assert edit_uuid is not None
        notice = edit_notice(project, edit, status, store, projects)
        if project.approval == "auto":
            notify.send_alert(notice, photo=cover)
            return False
        message_id = notify.send_edit_preview(edit_uuid, cover, notice)
        store.set_preview_message(edit_uuid, message_id)
        return True


def is_edit(tag: str) -> bool:
    return tag.partition("/")[0] == "edit"

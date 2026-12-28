"""Apply approved edit releases on YouTube (ADR 029 decisions 4, 6; T35b)."""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from hashlib import sha256
from urllib.parse import quote

import httpx

from postpilot.channels.base import ChannelError, ChannelHeld
from postpilot.channels.youtube import Snippet, YouTubeChannel
from postpilot.notify.handles import account_label
from postpilot.notify.telegram import Notifier, TelegramError
from postpilot.projects import Projects
from postpilot.sources.release_assets import ProjectRelease, Rejected
from postpilot.store.project_edits import ProjectEditStore, StoredEdit

logger = logging.getLogger(__name__)
_COVER = "cover.png"
_PNG = b"\x89PNG\r\n\x1a\n"


def release_cover(
    client: httpx.Client, projects: Projects, stored: StoredEdit
) -> bytes:
    """cover.png of the edit release, unchanged since intake."""
    edit = stored.edit
    project = projects.get(edit.project)
    if project is None:
        raise ChannelError(f"Project {edit.project} is not configured")
    try:
        release = ProjectRelease(client, project.repo, edit.tag)
        data = release.download(_COVER, release.asset_url(_COVER))
    except Rejected as error:
        raise ChannelError(f"Edit release {edit.tag}: {error}") from None
    if edit.assets.get(_COVER) != {
        "size": len(data),
        "sha256": sha256(data).hexdigest(),
    }:
        raise ChannelError(f"Edit asset {_COVER} changed since intake")
    if not data.startswith(_PNG):
        raise ChannelError(f"Edit asset {_COVER} must have a PNG signature")
    return data


def _name(projects: Projects, channel: str) -> str:
    account = projects.account(channel)
    if account is None or account.handle is None:
        return channel
    return account_label(channel, account.network, account.handle)


def _change(label: str, old: object, new: object) -> list[str]:
    if old == new:
        return [f"{label}: без змін"]
    return [f"{label} був:", str(old), f"{label} тепер:", str(new)]


def result_notice(
    stored: StoredEdit,
    videos: Mapping[str, str],
    projects: Projects,
    errors: Mapping[str, str],
) -> str:
    edit = stored.edit
    status = "не вдалося" if errors else "застосовано"
    lines = [f"Проєкт {edit.project} {edit.tag} · правка reel/{edit.target} · {status}"]
    for channel in edit.channels:
        name = _name(projects, channel)
        video = videos.get(channel)
        link = (
            f" https://www.youtube.com/shorts/{quote(video, safe='')}" if video else ""
        )
        if channel in errors:
            lines.append(f"{name}:{link} · не вдалося: {errors[channel][:300]}")
            continue
        lines.append(f"{name}:{link}")
        values = stored.old_values.get(channel, {})
        if not values.get("applied"):
            continue
        lines += _change("Заголовок", values.get("title"), values.get("new_title"))
        lines += _change(
            "Опис", values.get("description"), values.get("new_description")
        )
        if _COVER in edit.assets:
            lines.append("Обкладинку замінено")
    if errors:
        lines.append("«Повторити» застосує її ще раз; зроблене не повторюється.")
    return "\n".join(lines)


def apply_due_edits(
    store: ProjectEditStore,
    projects: Projects,
    channels: Mapping[str, YouTubeChannel],
    read_token: Callable[[str], str | None],
    load_cover: Callable[[StoredEdit], bytes],
    notifier: Notifier,
    now: datetime,
) -> None:
    for edit_uuid in store.due(now):
        stored = store.get(edit_uuid)
        if stored is not None:
            _apply(store, projects, channels, read_token, load_cover, notifier, stored)


def _apply(
    store: ProjectEditStore,
    projects: Projects,
    channels: Mapping[str, YouTubeChannel],
    read_token: Callable[[str], str | None],
    load_cover: Callable[[StoredEdit], bytes],
    notifier: Notifier,
    stored: StoredEdit,
) -> None:
    edit = stored.edit
    project = projects.get(edit.project)
    # Held, not failed: a disabled project, a paused channel or a missing token waits.
    if project is None or not project.enabled or "edit" not in project.kinds:
        logger.info("Edit %s held: project unavailable", edit.tag)
        return
    pending = [
        channel
        for channel in edit.channels
        if not stored.old_values.get(channel, {}).get("applied")
    ]
    tokens = {channel: read_token(channel) for channel in pending}
    if any(channel not in channels or not tokens[channel] for channel in pending):
        logger.info("Edit %s held: YouTube channel or token unavailable", edit.tag)
        return
    if not store.start(stored.uuid):
        return
    target = store.target(edit.project, edit.target)
    videos = target.videos if target is not None else {}
    errors: dict[str, str] = {}
    cover = None
    if pending and _COVER in edit.assets:
        try:
            cover = load_cover(stored)
        except ChannelError as error:
            errors = dict.fromkeys(pending, str(error))
    for channel in pending if not errors else ():
        video = videos.get(channel)
        if video is None:
            errors[channel] = "Video not found on YouTube (deleted?)"
            continue
        try:
            new = channels[channel].apply_edit(
                video,
                tokens[channel] or "",
                title=edit.title,
                description=edit.description,
                ai=edit.ai,
                cover=cover,
                keep_old=partial(_keep, store, stored, channel),
            )
        except ChannelHeld:
            store.hold(stored.uuid)
            logger.info("Edit %s held: YouTube quota", edit.tag)
            return
        except ChannelError as error:
            errors[channel] = str(error)
            continue
        store.channel_applied(stored.uuid, channel, new.title, new.description)
    store.finish(stored.uuid, "; ".join(f"{c}: {e}" for c, e in errors.items()) or None)
    final = store.get(stored.uuid) or stored
    text = result_notice(final, videos, projects, errors)
    try:
        message_id = notifier.send_edit_result(text, stored.uuid if errors else None)
    except TelegramError:
        logger.warning("Telegram edit notice failed (%s)", edit.tag)
        return
    if errors:
        store.set_result_message(stored.uuid, message_id)


def _keep(
    store: ProjectEditStore, stored: StoredEdit, channel: str, old: Snippet
) -> None:
    store.keep_old(stored.uuid, channel, old.title, old.description)

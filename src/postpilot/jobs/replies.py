"""Post approved reply releases under YouTube comments (ADR 030 decisions 3-5; T36b)."""

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

from postpilot.channels.base import ChannelError, ChannelHeld, UncertainPublication
from postpilot.channels.youtube import YouTubeChannel
from postpilot.notify.handles import account_label
from postpilot.notify.telegram import Notifier, TelegramError
from postpilot.projects import Projects
from postpilot.store.project_replies import ProjectReplyStore, StoredReply, day_start

logger = logging.getLogger(__name__)
DAILY_REPLIES = 20  # per project and Berlin day: a reply flood looks like spam
_BERLIN = ZoneInfo("Europe/Berlin")


def _name(projects: Projects, channel: str) -> str:
    account = projects.account(channel)
    if account is None or account.handle is None:
        return channel
    return account_label(channel, account.network, account.handle)


def reply_link(video: str, comment_id: str) -> str:
    return (
        f"https://www.youtube.com/watch?v={quote(video, safe='')}"
        f"&lc={quote(comment_id, safe='')}"
    )


def post_due_replies(
    store: ProjectReplyStore,
    projects: Projects,
    channels: Mapping[str, YouTubeChannel],
    read_token: Callable[[str], str | None],
    notifier: Notifier,
    now: datetime,
) -> None:
    for reply_uuid in store.to_delete():
        stored = store.get(reply_uuid)
        if stored is not None:
            _delete(store, projects, channels, read_token, notifier, stored)
    for reply_uuid in store.due(now):
        stored = store.get(reply_uuid)
        if stored is not None:
            _post(store, projects, channels, read_token, notifier, stored, now)


def _post(
    store: ProjectReplyStore,
    projects: Projects,
    channels: Mapping[str, YouTubeChannel],
    read_token: Callable[[str], str | None],
    notifier: Notifier,
    stored: StoredReply,
    now: datetime,
) -> None:
    reply = stored.reply
    project = projects.get(reply.project)
    # Held, not failed: a disabled project, a paused channel or a missing token waits.
    if project is None or not project.enabled or "reply" not in project.kinds:
        logger.info("Reply %s held: project unavailable", reply.tag)
        return
    tokens = {channel: read_token(channel) for channel in reply.channels}
    if any(c not in channels or not tokens[c] for c in reply.channels):
        logger.info("Reply %s held: YouTube channel or token unavailable", reply.tag)
        return
    if store.posted_since(reply.project, day_start(now, _BERLIN)) >= DAILY_REPLIES:
        logger.info("Reply %s waits: %s replies today", reply.tag, DAILY_REPLIES)
        return
    if not store.start(stored.uuid):
        return
    target = store.target(reply.project, reply.target)
    videos = target.videos if target is not None else {}
    first = reply.channels[0]
    try:
        thread = channels[first].read_thread(reply.comment, tokens[first] or "")
        channel = next(
            (c for c in reply.channels if videos.get(c) == thread.video_id), None
        )
        if channel is None:
            raise ChannelError(
                "Comment belongs to another video, not the target reel's"
            )
        token = tokens[channel] or ""
        youtube = channels[channel]
        if thread.reply_count and youtube.answered_since(
            reply.comment, thread.channel_id, stored.created_at, token
        ):
            raise ChannelError(
                "The channel already answered in this thread since the release"
            )
        reply_id = youtube.post_reply(reply.comment, reply.reply, token)
    except ChannelHeld:
        store.hold(stored.uuid)
        logger.info("Reply %s held: YouTube quota", reply.tag)
        return
    except ChannelError as error:
        store.failed(stored.uuid, str(error))
        _notify(
            store,
            notifier,
            stored,
            "\n".join(
                [
                    _heading(stored, "не вдалося"),
                    f"Коментар: {reply.comment}",
                    f"Відповідь:\n{reply.reply}",
                    f"Помилка: {str(error)[:300]}",
                    (
                        "Можливо, її опубліковано. «Повторити» спершу читає гілку "
                        "і не публікує двічі."
                    )
                    if isinstance(error, UncertainPublication)
                    else "Нічого не опубліковано. «Повторити» опублікує під час наступного запуску.",
                ]
            ),
            "failed",
        )
        return
    video = videos[channel]
    store.posted(stored.uuid, channel, video, reply_id, now)
    _notify(
        store,
        notifier,
        stored,
        "\n".join(
            [
                _heading(stored, "опубліковано"),
                f"{_name(projects, channel)}: {reply_link(video, reply_id)}",
                f"Коментар від {thread.author}:" if thread.author else "Коментар:",
                thread.text[:1000],
                f"Відповідь:\n{reply.reply}",
            ]
        ),
        "posted",
    )


def _delete(
    store: ProjectReplyStore,
    projects: Projects,
    channels: Mapping[str, YouTubeChannel],
    read_token: Callable[[str], str | None],
    notifier: Notifier,
    stored: StoredReply,
) -> None:
    channel, reply_id = stored.channel, stored.reply_id
    if channel is None or reply_id is None:
        return
    token = read_token(channel)
    if channel not in channels or not token:
        logger.info("Reply %s delete held: token unavailable", stored.reply.tag)
        return
    try:
        channels[channel].delete_reply(reply_id, token)
    except ChannelHeld:
        logger.info("Reply %s delete held: YouTube quota", stored.reply.tag)
        return
    except ChannelError as error:
        store.deleted(stored.uuid, str(error))
        _notify(
            store,
            notifier,
            stored,
            f"{_heading(stored, 'не видалено')}\nПомилка: {str(error)[:300]}\n"
            "Відповідь лишається на YouTube; «Видалити» спробує ще раз.",
            "posted",
        )
        return
    store.deleted(stored.uuid, None)
    _notify(
        store,
        notifier,
        stored,
        f"{_heading(stored, 'видалено')}\n{_name(projects, channel)}: відповідь прибрано",
        None,
    )


def _heading(stored: StoredReply, status: str) -> str:
    reply = stored.reply
    return f"Проєкт {reply.project} {reply.tag} · відповідь під reel/{reply.target} · {status}"


def _notify(
    store: ProjectReplyStore,
    notifier: Notifier,
    stored: StoredReply,
    text: str,
    buttons: str | None,
) -> None:
    try:
        message_id = notifier.send_reply_result(text, stored.uuid, buttons)
    except TelegramError:
        logger.warning("Telegram reply notice failed (%s)", stored.reply.tag)
        return
    if buttons is not None:
        store.set_result_message(stored.uuid, message_id)

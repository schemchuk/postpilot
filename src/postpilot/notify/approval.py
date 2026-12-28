import logging
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from html import escape
from typing import Any
from uuid import UUID

from psycopg import Error

from postpilot.ai.client import AIError
from postpilot.core.limits import LINKEDIN_TEXT_LIMIT
from postpilot.core.models import Language
from postpilot.core.states import IllegalTransition, ItemState
from postpilot.engagement.drafts import ReplyDrafter
from postpilot.engagement.job import comment_message
from postpilot.engagement.store import EngagementEvent, EngagementStore
from postpilot.engagement.threads import (
    THREADS_REPLY_LIMIT,
    ThreadsReplyClient,
    ThreadsReplyError,
    ThreadsReplyPermissionError,
    UncertainThreadsReply,
)
from postpilot.notify import pending
from postpilot.notify.renewal import RenewalHandler
from postpilot.notify.telegram import (
    TIKTOK_PRIVACY,
    TIKTOK_TOGGLES,
    KeyboardRows,
    Notifier,
    TelegramApi,
    TelegramError,
    send_callback_result,
    tiktok_button_label,
    video_preview_markup,
)
from postpilot.projects import Projects
from postpilot.sources.github import GitHubClient, GitHubError
from postpilot.sources.own_video import OwnVideoInbox
from postpilot.sources.series import (
    ActiveSeriesExists,
    NoActiveSeries,
    QueuedSeriesExists,
    SeriesStore,
)
from postpilot.sources.telegram import TelegramInbox
from postpilot.stats import StatsStore, format_stats
from postpilot.store.bot_state import PROFILE_LIMIT
from postpilot.store.project_edits import ProjectEditStore
from postpilot.store.project_items import ProjectItemStore
from postpilot.store.project_replies import ProjectReplyStore
from postpilot.store.repo import EditTooLong, ItemRepo
from postpilot.store.tiktok_settings import TikTokSettingsStore
from postpilot.store.update_inbox import UpdateInbox
from postpilot.trace import trace
from postpilot.video.store import VideoStore

_LOG = logging.getLogger(__name__)

_PROFILE_COMMAND = re.compile(
    r"^/(profile_add|profile_clear|profile|advise)(?:@[a-zA-Z0-9_]+)?(?=\s|$)"
)
_SERIES_COMMAND = re.compile(
    r"^/(series_start|series_stop|series_next_cancel|series_next|series)"
    r"(?:@[a-zA-Z0-9_]+)?(?=\s|$)"
)
_SERIES_USAGE = "Як: /series_start <repo> [частин (2-10)]"
_SERIES_NEXT_USAGE = "Як: /series_next <repo> [частин (2-10)]"


def _parts_label(parts: int | None) -> str:
    return f"частин: {parts}" if parts else "без кінця"


_FAILURE_ACTIONS = {
    "retry": (ItemState.PUBLISHING, "Повторюю"),
    "skipfail": (ItemState.SKIPPED, "Пропущено"),
}
_PROJECT_ACTIONS = {"papprove", "preject"}
_EDIT_ACTIONS = {"eapprove", "ereject"}  # ADR 029 decision 5
_EDIT_FAILURE_ACTIONS = {"eretry", "eskip"}  # ADR 029 decision 6, ADR 022
_REPLY_ACTIONS = {"rapprove", "rreject"}  # ADR 030 decision 4
_REPLY_RESULT_ACTIONS = {"rretry", "rskip", "rdelete"}  # ADR 030 decision 5, ADR 022
_VIDEO_ACTIONS = {"vapprove", "vreject", "vlinkedin"}
_AWAITING = ItemState.AWAITING_APPROVAL
_ACTIONS = {
    "approve": (ItemState.APPROVED, "Схвалено"),
    "skip": (ItemState.SKIPPED, "Пропущено"),
    "regen": (ItemState.DRAFT, "Переписую"),
}


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _reply[**P](method: Callable[P, object], *args: P.args, **kwargs: P.kwargs) -> bool:
    try:
        method(*args, **kwargs)
    except TelegramError:
        _LOG.warning("Telegram callback reply failed")
        return False
    return True


class ApprovalHandler:
    def __init__(
        self,
        repo: ItemRepo,
        api: TelegramApi,
        allowed_user_id: int,
        *,
        on_regenerate: Callable[[UUID], None] | None = None,
        on_retry: Callable[[UUID], None] | None = None,
        recovered_regenerations: set[UUID] | None = None,
        series: SeriesStore | None = None,
        github_factory: Callable[[], GitHubClient] | None = None,
        github_owner: str = "",
        renewal: RenewalHandler | None = None,
        inbox: TelegramInbox | None = None,
        own_video: OwnVideoInbox | None = None,
        video_store: VideoStore | None = None,
        project_store: ProjectItemStore | None = None,
        tiktok_settings: TikTokSettingsStore | None = None,
        engagement: EngagementStore | None = None,
        drafter: ReplyDrafter | None = None,
        stats: StatsStore | None = None,
        threads_reply_client: Callable[[], ThreadsReplyClient | None] | None = None,
        projects: Callable[[], Projects] = Projects,
    ) -> None:
        self.projects = projects
        self.advice_chat_id: int | None = None
        self.recovered_regenerations = recovered_regenerations or set()
        self.series = series
        self.github_factory = github_factory
        self.github_owner = github_owner
        self.stats = stats
        self.threads_reply_client = threads_reply_client
        self.engagement = engagement
        self.drafter = drafter
        self.renewal = renewal
        self.inbox = inbox
        self.own_video = own_video
        self.video_store = video_store
        self.project_store = project_store
        self.tiktok_settings = tiktok_settings
        self.repo = repo
        self.api = api
        self.allowed_user_id = allowed_user_id
        self.on_regenerate = on_regenerate
        self.on_retry = on_retry

    def handle_update(self, update: dict[str, Any]) -> None:
        is_callback = "callback_query" in update
        event = _object(update.get("callback_query" if is_callback else "message"))
        sender = _object(event.get("from")).get("id")
        if type(sender) is not int or sender != self.allowed_user_id:
            return

        update_id = update.get("update_id")
        if is_callback:
            self._handle_callback(event, sender, update_id)
        elif (
            self.own_video is not None
            and type(update_id) is int
            and type(chat := _object(event.get("chat")).get("id")) is int
            and self.own_video.message(update_id, chat, event)
        ):
            return
        elif isinstance(event.get("text"), str):
            chat_id = _object(event.get("chat")).get("id")
            if re.match(r"^/stats(?:@[a-zA-Z0-9_]+)?(?:\s|$)", event["text"]):
                if self.stats is not None and type(chat_id) is int:
                    _reply(
                        self.api.send_message,
                        chat_id,
                        format_stats(self.stats.read(datetime.now(UTC))),
                        parse_mode="HTML",
                    )
                return
            if re.match(r"^/pending(?:@[a-zA-Z0-9_]+)?(?:\s|$)", event["text"]):
                if type(chat_id) is int:
                    self.send_pending(chat_id)
                return
            if match := _PROFILE_COMMAND.match(event["text"]):
                if type(chat_id) is int:
                    self._handle_profile_command(
                        chat_id, match[1], event["text"][match.end() :].strip()
                    )
                return
            if match := _SERIES_COMMAND.match(event["text"]):
                if type(chat_id) is int:
                    self._handle_series_command(
                        chat_id, match[1], event["text"][match.end() :].split()
                    )
                return
            if event["text"].startswith("/renew"):
                message_id = event.get("message_id")
                if (
                    self.renewal is not None
                    and type(chat_id) is int
                    and type(message_id) is int
                ):
                    self.renewal.handle_message(chat_id, message_id, event["text"])
                return
            if type(chat_id) is int:
                reply_id = _object(event.get("reply_to_message")).get("message_id")
                if (
                    chat_id == sender
                    and type(reply_id) is int
                    and not event["text"].lstrip().startswith("/")
                    and self._edit_engagement_reply(chat_id, reply_id, event["text"])
                ):
                    return
                self._handle_text(
                    sender, chat_id, event["text"], update.get("update_id")
                )

    def _handle_series_command(
        self, chat_id: int, command: str, args: list[str]
    ) -> None:
        store = self.series
        try:
            if store is None:
                reply = "Команди серій недоступні."
            elif command in ("series_start", "series_next"):
                reply = self._start_series(store, args, queue=command == "series_next")
            elif args:
                reply = f"Як: /{command}"
            elif command == "series_next_cancel":
                cancelled = store.cancel_queued()
                reply = (
                    f"Серію в черзі про {cancelled.repo} скасовано."
                    if cancelled
                    else "Серії в черзі немає."
                )
            elif command == "series_stop":
                stopped = store.stop()
                reply = (
                    f"Серію про {stopped.repo} зупинено після частини {stopped.part - 1}."
                    if stopped
                    else "Активної серії немає."
                )
                if stopped and (following := store.get_active()) is not None:
                    reply += f"\nNext series started: {following.repo}."
            elif active := store.get_active():
                reply = f"Активна серія: {active.repo}, наступна частина {active.part}"
                if active.total_parts is not None:
                    reply += f"/{active.total_parts}"
                if (queued := store.get_queued()) is not None:
                    reply += f"\nQueued next: {queued.repo}, " + _parts_label(
                        queued.total_parts
                    )
            else:
                reply = "Активної серії немає."
                if posted := sorted(store.posted_repos()):
                    reply += f"\nВже були: {', '.join(posted)}."
                reply += "\nStart one with /series_start <repo> [parts]."
        except GitHubError:
            reply = "Перевірка GitHub не вдалася, серію не почато."
        except Error:
            reply = "Не вдалося зберегти серію."
        _reply(self.api.send_message, chat_id, reply)

    def _start_series(self, store: SeriesStore, args: list[str], *, queue: bool) -> str:
        usage = _SERIES_NEXT_USAGE if queue else _SERIES_USAGE
        if not 1 <= len(args) <= 2 or not re.fullmatch(
            r"[A-Za-z0-9._-]{1,100}", args[0]
        ):
            return usage
        parts = None
        if len(args) == 2:
            try:
                parts = int(args[1], 10)
            except ValueError:
                return usage
            if not 2 <= parts <= 10:
                return usage
        try:
            active = store.get_active()
            if queue and active is None:
                raise NoActiveSeries
            if not queue and active is not None:
                raise ActiveSeriesExists
            if queue and store.get_queued() is not None:
                raise QueuedSeriesExists
            if self.github_factory is None:
                raise GitHubError
            meta = self.github_factory().get_repo(args[0])
            if (
                meta is None
                or meta.visibility != "public"
                or meta.is_private
                or meta.archived
                or meta.fork
                or meta.owner.casefold() != self.github_owner.casefold()
            ):
                return usage
            if queue:
                queued = store.queue(meta.name, parts)
                return (
                    f"Серію поставлено в чергу: {queued.repo}, {_parts_label(parts)}. "
                    "Почнеться, коли скінчиться активна."
                )
            started = store.start(meta.name, parts)
        except ActiveSeriesExists:
            active = store.get_active()
            name = active.repo if active else args[0]
            return (
                f"Серія про {name} вже йде. Зупини її через /series_stop"
                " або постав наступну в чергу через /series_next."
            )
        except NoActiveSeries:
            return "Активної серії немає. Почни через /series_start <repo> [частин]."
        except QueuedSeriesExists:
            waiting = store.get_queued()
            name = waiting.repo if waiting else args[0]
            return f"Серія про {name} вже в черзі. Скасуй її через /series_next_cancel."
        return f"Серію почато: {started.repo}, {_parts_label(parts)}"

    def _handle_profile_command(self, chat_id: int, command: str, text: str) -> None:
        if command == "advise":
            self.advice_chat_id = chat_id
            return

        state = self.repo.bot_state
        try:
            if command == "profile_clear":
                state.delete_linkedin_profile()
                reply = "Профіль очищено."
            elif not text:
                reply = f"Як: /{command} <текст>"
            else:
                length = state.set_linkedin_profile(
                    text, append=command == "profile_add"
                )
                reply = (
                    f"Профіль збережено ({length} знаків)."
                    if length is not None
                    else f"Профіль довший за {PROFILE_LIMIT:,} знаків."
                )
        except (Error, ValueError):
            raise RuntimeError("Profile storage operation failed.") from None
        _reply(self.api.send_message, chat_id, reply)

    def _handle_text(
        self, sender: int, chat_id: int, text: str, update_id: object
    ) -> None:
        if self.inbox is None:
            item = self.repo.apply_pending_edit(sender, text)
        else:
            if type(update_id) is not int or not text.strip() or text.startswith("/"):
                return
            if self.repo.has_inbox_update(update_id):
                return
            try:
                item = self.repo.apply_pending_edit(sender, text, update_id=update_id)
            except EditTooLong:
                self.api.send_message(
                    chat_id, f"Правка довша за {LINKEDIN_TEXT_LIMIT} знаків."
                )
                return
            if item is None:
                self.inbox.handle_text(update_id, chat_id, text)
                return
        if item is not None and item.source == "own_video" and self.own_video:
            self.own_video.preview(chat_id, item)
        elif item is not None:
            Notifier(self.api, chat_id).send_preview(
                item, self.repo.get_variants(item.id)
            )

    def _handle_callback(
        self, event: dict[str, Any], sender: int, update_id: object
    ) -> None:
        data, callback_id = event.get("data"), event.get("id")
        if not isinstance(data, str) or not isinstance(callback_id, str):
            return
        action, _, raw_id = data.rpartition(":")
        if action == pending.ALL_ACTION or any(
            action.startswith(prefix) and action.removeprefix(prefix) in {"p", "e", "r"}
            for prefix in (pending.ROW_PREFIX, pending.REJECT_PREFIX)
        ):
            self._handle_pending(action, raw_id, event, sender, callback_id)
            return
        intake_action = (
            action.removeprefix("own:intake:")
            if action.startswith("own:intake:")
            else ""
        )
        tiktok_action = action.startswith(("ttp:", "ttt:"))
        if (
            not tiktok_action
            and not intake_action
            and action not in _ACTIONS
            and action
            not in {
                *_FAILURE_ACTIONS,
                "edit",
                "own:gen",
                "own:skip",
                *_VIDEO_ACTIONS,
                *_PROJECT_ACTIONS,
                *_EDIT_ACTIONS,
                *_EDIT_FAILURE_ACTIONS,
                *_REPLY_ACTIONS,
                *_REPLY_RESULT_ACTIONS,
                "eng:redraft",
                "eng:send",
                "ack",
            }
        ):
            return
        try:
            item_id = UUID(raw_id)
        except ValueError:
            return

        message = _object(event.get("message"))
        chat_id = _object(message.get("chat")).get("id")
        message_id = message.get("message_id")
        keyboard = _object(message.get("reply_markup")).get("inline_keyboard", [])
        if action == "ack":
            # T42: an answer that only closes the question ("Keep", "Done", "Not now").
            if chat_id == self.allowed_user_id and type(message_id) is int:
                _reply(self.api.answer_callback_query, callback_id, "OK")
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if tiktok_action:
            if chat_id == self.allowed_user_id and type(message_id) is int:
                self._handle_tiktok(
                    data, item_id, chat_id, message_id, keyboard, callback_id, update_id
                )
            return
        if action in _EDIT_FAILURE_ACTIONS:
            if (
                self.project_store is None
                or chat_id != self.allowed_user_id
                or type(message_id) is not int
            ):
                return
            retry = action == "eretry"
            changed = ProjectEditStore(self.project_store.conn).resolve_failed(
                item_id, message_id, retry
            )
            label = (
                ("Повтор поставлено в чергу" if retry else "Пропущено")
                if changed
                else "Вже оброблено"
            )
            send_callback_result(self.api, chat_id, message_id, label)
            if changed:
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if action in _REPLY_RESULT_ACTIONS:
            if (
                self.project_store is None
                or chat_id != self.allowed_user_id
                or type(message_id) is not int
            ):
                return
            replies = ProjectReplyStore(self.project_store.conn)
            if action == "rdelete":
                changed = replies.request_delete(item_id, message_id)
                done = "Видалю під час наступного запуску"
            else:
                retry = action == "rretry"
                changed = replies.resolve_failed(item_id, message_id, retry)
                done = "Повтор поставлено в чергу" if retry else "Пропущено"
            send_callback_result(
                self.api, chat_id, message_id, done if changed else "Вже оброблено"
            )
            if changed:
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if action in _REPLY_ACTIONS:
            if (
                self.project_store is None
                or chat_id != self.allowed_user_id
                or type(message_id) is not int
            ):
                return
            approve = action == "rapprove"
            changed = ProjectReplyStore(self.project_store.conn).resolve_preview(
                item_id, message_id, sender, approve
            )
            label = (
                ("Відповідь схвалено" if approve else "Відповідь відхилено")
                if changed
                else self._refused("r", item_id, message_id)
            )
            send_callback_result(self.api, chat_id, message_id, label)
            if changed:
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if action in _EDIT_ACTIONS:
            if (
                self.project_store is None
                or chat_id != self.allowed_user_id
                or type(message_id) is not int
            ):
                return
            edits = ProjectEditStore(self.project_store.conn)
            approve = action == "eapprove"
            changed = edits.resolve_preview(item_id, message_id, sender, approve)
            label = (
                ("Правку схвалено" if approve else "Правку відхилено")
                if changed
                else self._refused("e", item_id, message_id)
            )
            send_callback_result(self.api, chat_id, message_id, label)
            if changed:
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if action in _PROJECT_ACTIONS:
            if (
                self.project_store is None
                or chat_id != self.allowed_user_id
                or type(message_id) is not int
            ):
                return
            approve = action == "papprove"
            if approve and self._needs_tiktok_privacy(item_id, keyboard, callback_id):
                return
            changed = self.project_store.resolve_preview(
                item_id, message_id, sender, approve
            )
            label = (
                ("Випуск схвалено" if approve else "Випуск відхилено")
                if changed
                else self._refused("p", item_id, message_id)
            )
            send_callback_result(self.api, chat_id, message_id, label)
            if changed:
                _reply(
                    self.api.edit_message_reply_markup,
                    chat_id,
                    message_id,
                    {"inline_keyboard": []},
                )
            return
        if intake_action:
            if self.own_video and type(chat_id) is int and type(update_id) is int:
                self.own_video.intake_callback(
                    update_id, chat_id, message_id, intake_action, item_id
                )
            return
        if action in _FAILURE_ACTIONS:
            if type(chat_id) is not int or type(message_id) is not int:
                return
            if action == "retry" and self.on_retry is None:
                send_callback_result(
                    self.api, chat_id, message_id, "Повтор недоступний"
                )
                return
            state, label = _FAILURE_ACTIONS[action]
            try:
                self.repo.resolve_failed_item(item_id, state, message_id)
            except (IllegalTransition, KeyError):
                send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
                return
            send_callback_result(self.api, chat_id, message_id, label)
            _reply(
                self.api.edit_message_reply_markup,
                chat_id,
                message_id,
                {"inline_keyboard": []},
            )
            if action == "retry" and self.on_retry is not None:
                self.on_retry(item_id)
            return
        own = self.own_video
        if action in {"own:gen", "own:skip"}:
            if own and type(chat_id) is int and type(update_id) is int:
                own.callback(update_id, chat_id, message_id, action, item_id)
            return
        if action in {"eng:redraft", "eng:send"}:
            if type(chat_id) is int and chat_id == sender and type(message_id) is int:
                handler = (
                    self._send_engagement_reply
                    if action == "eng:send"
                    else self._redraft
                )
                handler(item_id, chat_id, message_id)
            return
        if action in _VIDEO_ACTIONS:
            store = self.video_store
            if store is None:
                return
            if not isinstance(message.get("video"), dict) or not any(
                _object(button).get("callback_data") == data
                for row in keyboard
                for button in row
            ):
                send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
                return
            if action == "vlinkedin":
                if type(chat_id) is not int or type(message_id) is not int:
                    send_callback_result(
                        self.api, chat_id, message_id, "Хибний перегляд"
                    )
                    return
                linkedin = store.toggle_linkedin(item_id)
                if linkedin is None:
                    send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
                else:
                    _reply(
                        self.api.edit_message_reply_markup,
                        chat_id,
                        message_id,
                        video_preview_markup(item_id, linkedin),
                    )
                return
            approve = action == "vapprove"
            changed = (
                store.approve(item_id, sender, datetime.now(UTC))
                if approve
                else store.reject(item_id, sender)
            )
            if not changed:
                send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
            elif type(chat_id) is int and type(message_id) is int:
                label = "Відео схвалено" if approve else "Відео відхилено"
                _reply(self.api.edit_message_caption, chat_id, message_id, label)
            return
        item = self.repo.get_item(item_id)
        if item is None or item.state != _AWAITING or item.source == "project":
            send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
            return

        # Telegram may replay the callback that was in flight when the poll died.
        if action == "regen" and item_id in self.recovered_regenerations:
            send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
            return

        if (
            action == "regen"
            and item.source == "own_video"
            and own
            and type(chat_id) is int
            and type(update_id) is int
        ):
            own.callback(update_id, chat_id, message_id, action, item_id)
            return
        if action == "regen" and (
            item.source in {"telegram", "own_video"} or self.on_regenerate is None
        ):
            send_callback_result(self.api, chat_id, message_id, "Переписати не можна")
            return

        if action == "edit":
            if type(chat_id) is not int:
                return
            variants = self.repo.get_variants(item_id)
            lang: Language = (
                "de"
                if item.source == "telegram"
                or any(variant.lang == "de" for variant in variants)
                else "ua"
            )
            self.repo.bot_state.set_pending_edit(sender, item_id, lang)
            _reply(
                self.api.send_message,
                chat_id,
                f"Що має бути в новому тексті {lang.upper()}?",
            )
            return

        if (
            action == "approve"
            and item.source == "own_video"
            and self._needs_tiktok_privacy(item_id, keyboard, callback_id)
        ):
            return

        state, label = _ACTIONS[action]
        try:
            self.repo.transition(
                item_id,
                state,
                expected_state=_AWAITING,
                approved_by=sender if action == "approve" else None,
            )
        except IllegalTransition:
            trace("approval", "already-handled", item=item_id, action=action)
            send_callback_result(self.api, chat_id, message_id, "Вже оброблено")
            return
        trace("approval", "transition", item=item_id, action=action, state=state)

        if type(chat_id) is int and type(message_id) is int:
            if (
                action == "approve"
                and item.source == "own_video"
                and self.tiktok_settings
            ):
                _reply(
                    self.api.edit_message_text,
                    chat_id,
                    message_id,
                    label,
                    reply_markup={"inline_keyboard": []},
                )
            else:
                _reply(self.api.edit_message_text, chat_id, message_id, label)
        if action == "regen" and self.on_regenerate is not None:
            self.on_regenerate(item_id)

    def _refused(self, kind: pending.Kind, id: UUID, message_id: int) -> str:
        assert self.project_store is not None
        if pending.resent(self.project_store.conn, kind, id, message_id):
            return pending.RESENT
        return "Вже оброблено"

    def send_pending(self, chat_id: int) -> None:
        """T45: /pending, every release waiting for him at the bottom of the chat."""
        if self.project_store is None:
            return
        settings = self.tiktok_settings
        try:
            pending.send_pending(
                self.api,
                chat_id,
                self.project_store.conn,
                self.projects(),
                None if settings is None else lambda id: settings.get(id) is None,
            )
        except TelegramError:
            _LOG.warning("Telegram pending list failed")

    def _resolve_listed(
        self, kind: pending.Kind, id: UUID, message_id: int, sender: int, approve: bool
    ) -> bool:
        assert self.project_store is not None
        conn = self.project_store.conn
        if kind == "p":
            return self.project_store.resolve_preview(id, message_id, sender, approve)
        store = ProjectEditStore(conn) if kind == "e" else ProjectReplyStore(conn)
        return store.resolve_preview(id, message_id, sender, approve)

    def _handle_pending(
        self,
        action: str,
        raw_id: str,
        event: dict[str, Any],
        sender: int,
        callback_id: str,
    ) -> None:
        message = _object(event.get("message"))
        chat_id = _object(message.get("chat")).get("id")
        message_id = message.get("message_id")
        if (
            self.project_store is None
            or chat_id != self.allowed_user_id
            or type(chat_id) is not int
            or type(message_id) is not int
        ):
            return
        keyboard = _object(message.get("reply_markup")).get("inline_keyboard", [])
        rows = pending.listed(keyboard)
        if action == pending.ALL_ACTION:
            chosen = rows
        else:
            try:
                id = UUID(raw_id)
            except ValueError:
                return
            chosen = [row for row in rows if row[1] == id]
            if not chosen:
                _reply(self.api.answer_callback_query, callback_id, "Вже оброблено")
                return
        approve = not action.startswith(pending.REJECT_PREFIX)
        approved, skipped = [], []
        for kind, id, label in chosen:
            tag = label.removeprefix("Схвалити ").removeprefix("Approve ")
            if self._resolve_listed(kind, id, message_id, sender, approve):
                approved.append(tag)
            else:
                skipped.append(tag)
        if action != pending.ALL_ACTION:
            done = "Схвалено" if approve else "Відхилено"
            _reply(
                self.api.answer_callback_query,
                callback_id,
                f"{done} {approved[0]}"
                if approved
                else f"{skipped[0]}: вже оброблено або змінено після цього списку",
            )
        else:
            _reply(self.api.answer_callback_query, callback_id, "OK")
            lines = [f"Схвалено {len(approved)}: {', '.join(approved) or '-'}"]
            if skipped:
                lines.append(
                    f"Пропущено, вже оброблені або змінені після цього списку: {', '.join(skipped)}"
                )
            send_callback_result(self.api, chat_id, message_id, "\n".join(lines))
        _reply(
            self.api.edit_message_reply_markup,
            chat_id,
            message_id,
            pending.keyboard_without(keyboard, {id for _, id, _ in chosen}),
        )

    def _needs_tiktok_privacy(
        self, item_id: UUID, keyboard: KeyboardRows, callback_id: str
    ) -> bool:
        if (
            self.tiktok_settings is not None
            and any(
                button.get("callback_data", "").startswith("ttp:")
                for row in keyboard
                for button in row
            )
            and self.tiktok_settings.get(item_id) is None
        ):
            _reply(
                self.api.answer_callback_query,
                callback_id,
                "Спершу вибери, хто бачитиме в TikTok",
            )
            return True
        return False

    def _handle_tiktok(
        self,
        data: str,
        item_id: UUID,
        chat_id: int,
        message_id: int,
        keyboard: KeyboardRows,
        callback_id: str,
        update_id: object,
    ) -> None:
        store = self.tiktok_settings
        if store is None or not any(
            button.get("callback_data") == data for row in keyboard for button in row
        ):
            return
        action, _, _ = data.rpartition(":")
        kind, _, code = action.partition(":")
        # Use the same row lock as project scheduling and item transitions.
        projects = self.project_store or ProjectItemStore(store.conn)
        with projects.lock_item(item_id):
            item = self.repo.get_item(item_id)
            project = (
                projects.get_by_item(item_id)
                if item and item.source == "project"
                else None
            )
            now = datetime.now(UTC)
            locked = project is not None and now >= project.release_at
            open_for_choice = item is not None and (
                (item.source == "own_video" and item.state == _AWAITING)
                or (
                    project is not None
                    and item.state
                    == (ItemState.APPROVED if project.approval == "auto" else _AWAITING)
                )
            )
            if locked:
                label = "Вибір для TikTok зафіксовано в час випуску"
                state = None
            elif not open_for_choice:
                _reply(self.api.answer_callback_query, callback_id, "Вже оброблено")
                return
            else:
                # Commit the mutation and inbox acknowledgement together.
                if type(update_id) is int and not UpdateInbox(
                    store.conn
                ).mark_processed(update_id):
                    return
                if kind == "ttp" and code in TIKTOK_PRIVACY:
                    store.set_privacy(item_id, TIKTOK_PRIVACY[code][0], now)
                elif kind == "ttt" and code in TIKTOK_TOGGLES:
                    store.flip_toggle(item_id, TIKTOK_TOGGLES[code][0], now)
                else:
                    return
                label = None
                state = store.get_partial(item_id)

        rows = []
        for row in keyboard:
            buttons = []
            for button in row:
                action, _, id_text = button.get("callback_data", "").rpartition(":")
                if id_text != str(item_id) or not action.startswith(("ttp:", "ttt:")):
                    buttons.append(button)
                elif (
                    state is not None
                    and (text := tiktok_button_label(action, state)) is not None
                ):
                    buttons.append({**button, "text": text})
            if buttons:
                rows.append(buttons)
        _reply(self.api.answer_callback_query, callback_id, label)
        _reply(
            self.api.edit_message_reply_markup,
            chat_id,
            message_id,
            {"inline_keyboard": rows},
        )

    def _redraft(self, id: UUID, chat_id: int, message_id: int) -> None:
        store, drafter = self.engagement, self.drafter
        if store is None:
            send_callback_result(
                self.api, chat_id, message_id, "Інший варіант недоступний"
            )
            return
        try:
            comment = store.get(id)
        except Error:
            raise RuntimeError("Could not load engagement comment") from None
        if (
            comment is None
            or comment.kind != "comment"
            or comment.telegram_message_id != message_id
        ):
            send_callback_result(self.api, chat_id, message_id, "Коментар недоступний")
            return
        if comment.reply_status in ("SENT", "SENDING"):
            send_callback_result(
                self.api, chat_id, message_id, "Відповідь уже надіслано"
            )
            return
        if drafter is None or not comment.text:
            send_callback_result(
                self.api, chat_id, message_id, "Інший варіант недоступний"
            )
            return
        try:
            draft = drafter.redraft(comment.text, comment.reply_draft or "")
        except AIError:
            draft = None
        if not draft:
            send_callback_result(
                self.api, chat_id, message_id, "Інший варіант недоступний"
            )
            return
        if not self._save_engagement_draft(store, comment, draft, chat_id):
            send_callback_result(
                self.api, chat_id, message_id, "Відповідь уже надіслано"
            )

    def _edit_engagement_reply(self, chat_id: int, message_id: int, text: str) -> bool:
        store = self.engagement
        if store is None:
            return False
        try:
            comment = store.find_by_message_id(message_id)
        except Error:
            raise RuntimeError("Could not load engagement comment") from None
        if comment is None:
            return False
        draft = text.strip()
        if comment.reply_status in ("SENT", "SENDING"):
            _reply(self.api.send_message, chat_id, "Відповідь уже надіслано")
        elif not draft:
            _reply(self.api.send_message, chat_id, "Відповідь порожня")
        elif comment.channel == "threads" and len(draft) > THREADS_REPLY_LIMIT:
            _reply(self.api.send_message, chat_id, "Відповідь довша за 500 знаків")
        elif not self._save_engagement_draft(store, comment, draft, chat_id):
            _reply(self.api.send_message, chat_id, "Відповідь уже надіслано")
        return True

    def _save_engagement_draft(
        self, store: EngagementStore, comment: EngagementEvent, draft: str, chat_id: int
    ) -> bool:
        try:
            changed = store.set_reply_draft(comment.id, draft)
        except Error:
            raise RuntimeError("Could not save engagement draft") from None
        if changed:
            self._edit_engagement_message(chat_id, replace(comment, reply_draft=draft))
        return changed

    def _edit_engagement_message(
        self, chat_id: int, comment: EngagementEvent, sent_link: str | None = None
    ) -> bool:
        message_id = comment.telegram_message_id
        if message_id is None:
            return False
        text, keyboard = comment_message(comment)
        if comment.reply_status == "SENT":
            text += (
                f"\n\nНадіслано: {escape(sent_link)}" if sent_link else "\n\nНадіслано"
            )
        return _reply(
            self.api.edit_message_text,
            chat_id,
            message_id,
            text,
            parse_mode="HTML",
            reply_markup=keyboard,
        )

    def _send_engagement_reply(self, id: UUID, chat_id: int, message_id: int) -> None:
        store = self.engagement
        if store is None:
            return
        try:
            comment = store.get(id)
            if (
                comment is None
                or comment.kind != "comment"
                or comment.channel != "threads"
                or comment.telegram_message_id != message_id
            ):
                return
            claimed = store.claim_reply(id, datetime.now(UTC))
            if claimed is None:
                current = store.get(id)
                answer: str | None = (
                    "Вже надіслано"
                    if current and current.reply_status == "SENT"
                    else "Надсилаю"
                )
            else:
                answer = self._publish_engagement_reply(store, claimed, chat_id)
        except Error:
            raise RuntimeError("Could not store engagement reply") from None
        if answer is not None:
            send_callback_result(self.api, chat_id, message_id, answer)

    def _publish_engagement_reply(
        self, store: EngagementStore, comment: EngagementEvent, chat_id: int
    ) -> str | None:
        client = self.threads_reply_client() if self.threads_reply_client else None
        if client is None:
            store.mark_reply_failed(comment.id)
            return "Токен Threads недоступний"
        container = comment.reply_container_id
        try:
            status = client.container_status(container) if container else None
            remote_id = None
            if status == "IN_PROGRESS":
                return "Невідомо, чи надіслано: натисни ще раз через 5 хвилин"
            if status != "PUBLISHED":
                if status != "FINISHED" or container is None:
                    container = client.create_reply_container(
                        comment.source_ref, comment.reply_draft or ""
                    )
                    store.save_reply_container(comment.id, container)
                remote_id = client.publish(container)
        except UncertainThreadsReply:
            return "Невідомо, чи надіслано: натисни ще раз через 5 хвилин"
        except ThreadsReplyError as exc:
            store.mark_reply_failed(comment.id)
            if isinstance(exc, ThreadsReplyPermissionError):
                return "Токену бракує threads_manage_replies, випусти новий (runbook)"
            return "Не надіслано"

        store.mark_reply_sent(comment.id, remote_id, datetime.now(UTC))
        link = client.permalink(remote_id) if remote_id else None
        edited = self._edit_engagement_message(
            chat_id, replace(comment, reply_status="SENT"), link or comment.post_url
        )
        return None if edited else "Надіслано"

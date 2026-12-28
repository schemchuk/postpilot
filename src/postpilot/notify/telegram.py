import json
import logging
from collections.abc import Callable, Iterable
from typing import Any
from uuid import UUID

import httpx

from postpilot.channels.linkedin import LINKEDIN_TEXT_CHANNELS
from postpilot.channels.paused import is_paused
from postpilot.core.models import (
    Item,
    Language,
    Publication,
    PublicationStatus,
    Variant,
)
from postpilot.core.tiktok import TikTokSelection, TikTokToggle
from postpilot.notify.ask import ack_button, ask, either, warn_unclear
from postpilot.notify.handles import tiktok_open
from postpilot.video.publications import LINKEDIN_VIDEO_CHANNELS
from postpilot.video.store import VideoRender
from postpilot.video.tiktok import CreatorInfo

_MESSAGE_LIMIT = 4096
_VIDEO_LIMIT = 50_000_000
_BOT_URL = "https://api.telegram.org/bot"
_FILE_URL = "https://api.telegram.org/file/bot"


class TelegramError(RuntimeError):
    pass


def _exclude_bot_requests(record: logging.LogRecord) -> bool:
    # HTTPX includes the full credential-bearing URL in its request log.
    return not any(url in record.getMessage() for url in (_BOT_URL, _FILE_URL))


logging.getLogger("httpx").addFilter(_exclude_bot_requests)


def video_preview_markup(render_id: UUID, linkedin: bool) -> dict[str, Any]:
    targets = _linkedin_targets(LINKEDIN_VIDEO_CHANNELS)
    return {
        "inline_keyboard": [
            [
                {"text": "Схвалити", "callback_data": f"vapprove:{render_id}"},
                {"text": "Відхилити", "callback_data": f"vreject:{render_id}"},
            ],
            [
                {
                    "text": f"Також у {', '.join(targets)}: {'так' if linkedin else 'ні'}",
                    "callback_data": f"vlinkedin:{render_id}",
                }
            ],
        ]
    }


class TelegramApi:
    def __init__(self, token: str, *, client: httpx.Client | None = None) -> None:
        self._token = token
        self._client = client

    def _request(
        self,
        method: str,
        files: dict[str, tuple[str, bytes, str]] | None = None,
        /,
        **payload: object,
    ) -> Any:
        url = f"{_BOT_URL}{self._token}/{method}"
        post = httpx.post if self._client is None else self._client.post
        try:
            if files is None:
                response = post(url, json=payload, follow_redirects=False)
            else:
                response = post(
                    url,
                    data=payload,
                    files=files,
                    timeout=120.0,
                    follow_redirects=False,
                )
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, ValueError):
            pass
        else:
            if isinstance(data, dict) and data.get("ok") is True and "result" in data:
                return data["result"]
        # Raise outside the exception handler to avoid retaining the request exception.
        raise TelegramError(f"Telegram {method} failed")

    def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: dict[str, Any] | None = None,
        *,
        parse_mode: str | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        warn_unclear(text, reply_markup)
        payload: dict[str, object] = {"chat_id": chat_id, "text": text}
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if reply_to_message_id is not None:
            payload["reply_parameters"] = {
                "message_id": reply_to_message_id,
                "allow_sending_without_reply": True,
            }
        result = self._request("sendMessage", **payload)
        if (
            isinstance(result, dict)
            and type(message_id := result.get("message_id")) is int
        ):
            return message_id
        raise TelegramError("Telegram sendMessage returned an invalid message id")

    def get_file(self, file_id: str) -> str:
        result = self._request("getFile", file_id=file_id)
        if isinstance(result, dict) and isinstance(
            path := result.get("file_path"), str
        ):
            return path
        raise TelegramError("Telegram getFile returned an invalid path")

    def download_file(self, path: str) -> bytes:
        get = httpx.get if self._client is None else self._client.get
        try:
            response = get(f"{_FILE_URL}{self._token}/{path}", follow_redirects=False)
            response.raise_for_status()
            return response.content
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError):
            pass
        raise TelegramError("Telegram file download failed")

    def send_photo(self, chat_id: int, photo: bytes) -> None:
        filename, mime = (
            ("image.jpg", "image/jpeg")
            if photo.startswith(b"\xff\xd8\xff")
            else ("cover.png", "image/png")
        )
        self._request("sendPhoto", {"photo": (filename, photo, mime)}, chat_id=chat_id)

    def send_video(
        self,
        chat_id: int,
        video: bytes | str,
        caption: str = "",
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        warn_unclear(caption, reply_markup)
        payload: dict[str, object] = {"chat_id": chat_id, "caption": caption}
        if isinstance(video, str):
            if reply_markup is not None:
                payload["reply_markup"] = reply_markup
            self._request("sendVideo", video=video, **payload)
            return
        if reply_markup is not None:
            payload["reply_markup"] = json.dumps(reply_markup)
        self._request(
            "sendVideo",
            {"video": ("preview.mp4", video, "video/mp4")},
            supports_streaming="true",
            **payload,
        )

    def send_document_ref(self, chat_id: int, file_id: str) -> None:
        self._request("sendDocument", chat_id=chat_id, document=file_id)

    def send_document(
        self, chat_id: int, filename: str, content: bytes, caption: str | None = None
    ) -> None:
        payload: dict[str, object] = {"chat_id": chat_id}
        if caption is not None:
            payload["caption"] = caption
        self._request(
            "sendDocument",
            {"document": (filename, content, "text/markdown")},
            **payload,
        )

    def edit_message_caption(self, chat_id: int, message_id: int, caption: str) -> None:
        self._request(
            "editMessageCaption",
            chat_id=chat_id,
            message_id=message_id,
            caption=caption,
            reply_markup={"inline_keyboard": []},
        )

    def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: dict[str, Any]
    ) -> None:
        self._request(
            "editMessageReplyMarkup",
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=reply_markup,
        )

    def delete_message(self, chat_id: int, message_id: int) -> None:
        self._request("deleteMessage", chat_id=chat_id, message_id=message_id)

    def edit_message_text(
        self,
        chat_id: int,
        message_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        warn_unclear(text, reply_markup)
        payload: dict[str, object] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text,
        }
        if parse_mode is not None:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        self._request("editMessageText", **payload)

    def set_my_commands(self, commands: list[tuple[str, str]]) -> None:
        self._request(
            "setMyCommands",
            commands=[
                {"command": name, "description": about} for name, about in commands
            ],
        )

    def answer_callback_query(self, id: str, text: str | None = None) -> None:
        payload = {} if text is None else {"text": text}
        self._request("answerCallbackQuery", callback_query_id=id, **payload)

    def get_updates(
        self, offset: int, timeout: int = 0, *, limit: int | None = None
    ) -> list[dict[str, Any]]:
        payload = {"offset": offset, "timeout": timeout}
        if limit is not None:
            payload["limit"] = limit
        result = self._request("getUpdates", **payload)
        if not isinstance(result, list):
            raise TelegramError("Telegram getUpdates returned an invalid result")
        return result


def _truncate(text: str, limit: int = _MESSAGE_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _linkedin_targets(channels: dict[str, Language]) -> list[str]:
    return [
        f"LinkedIn {lang.upper()}"
        for name, lang in channels.items()
        if not is_paused(name)
    ]


def _preview_heading(item: Item, *, reels: bool = False) -> str:
    targets = [*_linkedin_targets(LINKEDIN_TEXT_CHANNELS), "Threads"]
    if reels:
        targets.extend(("Instagram", "Facebook", "YouTube", "TikTok"))
    return f"Допис {item.id.hex[:8]} · {item.source}\nКанали: {', '.join(targets)}"


def _variant_label(lang: Language) -> str:
    if lang == "ua" and is_paused("linkedin-ua"):
        return "UA (не публікується: LinkedIn UA на паузі)"
    return lang.upper()


def render_preview(
    item: Item,
    variants: Iterable[Variant],
    *,
    source_details: str = "",
    question: str = "",
) -> str:
    preview = _preview_heading(item)
    entries = [
        (f"\n\n{_variant_label(variant.lang)}\n", variant.text) for variant in variants
    ]
    footer = (
        f"\n\n{source_details}" if source_details and item.source == "github" else ""
    )
    if question:
        footer += f"\n\n{question}"
    remaining = (
        _MESSAGE_LIMIT
        - len(preview)
        - len(footer)
        - sum(len(header) for header, _ in entries)
    )
    for index, (header, text) in enumerate(entries):
        # Reserve room for later variants, even if the first text is very long.
        budget = remaining - sum(
            min(len(later), remaining // (len(entries) - index))
            for _, later in entries[index + 1 :]
        )
        excerpt = _truncate(text, budget)
        preview += header + excerpt
        remaining -= len(excerpt)
    return preview + footer


def approval_keyboard(
    item_id: UUID, *, regenerate: bool = True, edit: bool = True
) -> dict[str, list[list[dict[str, str]]]]:
    return {
        "inline_keyboard": [
            [
                {"text": label, "callback_data": f"{action}:{item_id}"}
                for label, action in (
                    ("Схвалити", "approve"),
                    ("Змінити", "edit"),
                    ("Переписати", "regen"),
                    ("Пропустити", "skip"),
                )
                if (regenerate or action != "regen") and (edit or action != "edit")
            ]
        ]
    }


def approval_question(*, regenerate: bool = True, edit: bool = True) -> str:
    """T42: the question the approval_keyboard answers."""
    answers = [
        "Схвалити цей допис",
        *(["змінити його"] if edit else []),
        *(["переписати його"] if regenerate else []),
        "пропустити його",
    ]
    return f"{either(*answers)}?"


type KeyboardRows = list[list[dict[str, str]]]
_TIKTOK_FIRST = "TikTok: спершу вибери, хто його бачитиме, потім схвалюй."


def question_tail(question: str, rows: KeyboardRows | None = None) -> str:
    """The question, after a TikTok line when a privacy choice must come first."""
    needs_privacy = any(
        button.get("callback_data", "").startswith("ttp:")
        for row in rows or []
        for button in row
    )
    return ask(_TIKTOK_FIRST if needs_privacy else "", question)


TIKTOK_PRIVACY = {
    "pub": ("PUBLIC_TO_EVERYONE", "Усі"),
    "fri": ("MUTUAL_FOLLOW_FRIENDS", "Друзі"),
    "fol": ("FOLLOWER_OF_CREATOR", "Підписники"),
    "me": ("SELF_ONLY", "Лише я"),
}
TIKTOK_TOGGLES: dict[str, tuple[TikTokToggle, str]] = {
    "c": ("comment", "Коментарі"),
    "d": ("duet", "Дует"),
    "s": ("stitch", "Склейка"),
}


def tiktok_button_label(action: str, state: TikTokSelection) -> str | None:
    kind, _, code = action.partition(":")
    if kind == "ttp" and code in TIKTOK_PRIVACY:
        privacy, label = TIKTOK_PRIVACY[code]
        return f"✓ {label}" if state.privacy_level == privacy else label
    if kind == "ttt" and code in TIKTOK_TOGGLES:
        toggle, label = TIKTOK_TOGGLES[code]
        return f"{label}: {'так' if getattr(state, f'allow_{toggle}') else 'ні'}"
    return None


def tiktok_rows(
    item_id: UUID, creator: CreatorInfo, state: TikTokSelection
) -> KeyboardRows:
    codes = {option: code for code, (option, _) in TIKTOK_PRIVACY.items()}
    privacy = []
    for option in dict.fromkeys(creator.privacy_level_options):
        if option in codes:
            privacy.append(f"ttp:{codes[option]}")
        else:
            logging.getLogger(__name__).warning("Unknown TikTok privacy option")
    toggles = [
        f"ttt:{code}"
        for code, (toggle, _) in TIKTOK_TOGGLES.items()
        if not getattr(creator, f"{toggle}_disabled")
    ]
    return [
        [
            {"text": label, "callback_data": f"{action}:{item_id}"}
            for action in actions
            if (label := tiktok_button_label(action, state)) is not None
        ]
        for actions in (privacy, toggles)
        if actions
    ]


def tiktok_preview(
    item_id: UUID,
    creator_source: Callable[[], CreatorInfo | None] | None,
    get_state: Callable[[UUID], TikTokSelection],
    *,
    inbox_fallback: bool = False,
) -> tuple[str, KeyboardRows]:
    if creator_source is None:
        return "", []
    creator = creator_source()
    if creator is None:
        fallback = (
            "піде у вхідні TikTok" if inbox_fallback else "пропущено для цього допису"
        )
        return f"\nTikTok: налаштування недоступні, TikTok {fallback}.", []
    return (
        f"\nАкаунт TikTok: {creator.creator_nickname}",
        tiktok_rows(item_id, creator, get_state(item_id)),
    )


def send_callback_result(
    api: TelegramApi, chat_id: object, message_id: object, text: str
) -> None:
    if type(chat_id) is not int:
        return
    try:
        if type(message_id) is int:
            api.send_message(chat_id, text, reply_to_message_id=message_id)
        else:
            api.send_message(chat_id, text)
    except TelegramError:
        logging.getLogger(__name__).warning("Telegram callback reply failed")


class Notifier:
    def __init__(self, api: TelegramApi, chat_id: int) -> None:
        self.api = api
        self.chat_id = chat_id

    def send_preview(
        self,
        item: Item,
        variants: Iterable[Variant],
        *,
        source_details: str = "",
        reels: bool = False,
        extra_rows: KeyboardRows | None = None,
    ) -> int:
        regenerate = item.source != "telegram"
        markup = approval_keyboard(item.id, regenerate=regenerate)
        markup["inline_keyboard"].extend(extra_rows or [])
        tail = question_tail(approval_question(regenerate=regenerate), extra_rows)
        if item.source in {"telegram", "own_video"}:
            heading = _preview_heading(item, reels=reels)
            if item.source == "own_video" and source_details:
                heading += f"\n{source_details}"
            sections = [
                f"{_variant_label(variant.lang)}\n{variant.text}"
                for variant in variants
            ]
            preview = "\n\n".join([heading, *sections, tail])
            if len(preview) > _MESSAGE_LIMIT:
                # Each variant fits on its own. Offer approval after both are sent.
                for section in sections[:-1]:
                    self.api.send_message(self.chat_id, f"{heading}\n\n{section}")
                preview = f"{heading}\n\n{sections[-1]}\n\n{tail}"
        else:
            preview = render_preview(
                item, variants, source_details=source_details, question=tail
            )
        return self.api.send_message(self.chat_id, preview, markup)

    def send_project_preview(
        self,
        item_id: UUID,
        cover: bytes | None,
        heading: str,
        post_de: str | None,
        threads: str | None,
        *,
        extra_rows: KeyboardRows | None = None,
        tiktok_details: str = "",
    ) -> int:
        if cover is not None:
            self.api.send_photo(self.chat_id, cover)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Схвалити", "callback_data": f"papprove:{item_id}"},
                    {"text": "Відхилити", "callback_data": f"preject:{item_id}"},
                ]
            ]
        }
        markup["inline_keyboard"].extend(extra_rows or [])
        sections = [heading]
        if post_de is not None:
            sections.append(f"LinkedIn DE\n{post_de}")
        if threads is not None:
            sections.append(f"Threads\n{threads}")
        preview = "\n\n".join(sections)
        tail = (
            tiktok_details
            + "\n\n"
            + question_tail("Схвалити цей випуск чи відхилити?", extra_rows)
        )
        if len((preview + tail).encode("utf-16-le")) // 2 <= _MESSAGE_LIMIT:
            return self.api.send_message(self.chat_id, preview + tail, markup)
        # Keep every character when the preview needs multiple Telegram messages.
        for start in range(0, len(preview), 2000):
            end = start + 2000
            message_id = self.api.send_message(
                self.chat_id,
                preview[start:end] + (tail if end >= len(preview) else ""),
                markup if end >= len(preview) else None,
            )
        return message_id

    def send_edit_preview(self, edit_uuid: UUID, cover: bytes | None, text: str) -> int:
        """Approve / Reject for an edit release of a tap project (ADR 029 decision 5)."""
        if cover is not None:
            self.api.send_photo(self.chat_id, cover)
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Схвалити", "callback_data": f"eapprove:{edit_uuid}"},
                    {"text": "Відхилити", "callback_data": f"ereject:{edit_uuid}"},
                ]
            ]
        }
        return self._send_long(text, markup, "Застосувати цю правку чи відхилити?")

    def send_reply_preview(self, reply_uuid: UUID, text: str) -> int:
        """Approve / Reject for a reply release of a tap project (ADR 030 decision 4)."""
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Схвалити", "callback_data": f"rapprove:{reply_uuid}"},
                    {"text": "Відхилити", "callback_data": f"rreject:{reply_uuid}"},
                ]
            ]
        }
        return self._send_long(text, markup, "Опублікувати цю відповідь чи відхилити?")

    def send_reply_result(
        self, text: str, reply_uuid: UUID, buttons: str | None
    ) -> int:
        """Posted reply with Delete, or a failure with Retry / Skip (ADR 030 decision 5, ADR 022)."""
        rows = {
            "posted": [
                ack_button("Залишити", reply_uuid),
                {"text": "Видалити", "callback_data": f"rdelete:{reply_uuid}"},
            ],
            "failed": [
                {"text": "Повторити", "callback_data": f"rretry:{reply_uuid}"},
                {"text": "Пропустити", "callback_data": f"rskip:{reply_uuid}"},
            ],
        }
        questions = {
            "posted": "Залишити цю відповідь на YouTube чи видалити?",
            "failed": "Повторити цю відповідь чи пропустити?",
        }
        if buttons is None:
            return self._send_long(text, None)
        return self._send_long(
            text, {"inline_keyboard": [rows[buttons]]}, questions[buttons]
        )

    def send_edit_result(self, text: str, failed: UUID | None = None) -> int:
        """Old -> new after an edit; Retry / Skip when it failed (ADR 029 decision 6, ADR 022)."""
        markup = (
            {
                "inline_keyboard": [
                    [
                        {"text": "Повторити", "callback_data": f"eretry:{failed}"},
                        {"text": "Пропустити", "callback_data": f"eskip:{failed}"},
                    ]
                ]
            }
            if failed is not None
            else None
        )
        question = "Повторити канали, що не вийшли, чи пропустити?" if failed else None
        return self._send_long(text, markup, question)

    def _send_long(
        self, text: str, markup: dict[str, Any] | None, question: str | None = None
    ) -> int:
        """Text in 2000-character parts; the question and the buttons end the last part."""
        message_id = 0
        for start in range(0, max(len(text), 1), 2000):
            end = start + 2000
            last = end >= len(text)
            part = text[start:end]
            if last and question is not None:
                part = ask(part, question)
            message_id = self.api.send_message(
                self.chat_id, part, markup if last else None
            )
        return message_id

    def send_publish_failure(
        self, item: Item, publications: Iterable[Publication]
    ) -> None:
        lines = [
            f"{row.channel}: {(row.error or '')[:300]}"
            for row in publications
            if row.status == PublicationStatus.FAILED and not is_paused(row.channel)
        ]
        if not lines:
            return
        heading = f"Публікація не вдалася · {str(item.id)[:8]} · {item.source}"
        markup = {
            "inline_keyboard": [
                [
                    {"text": "Повторити", "callback_data": f"retry:{item.id}"},
                    {"text": "Пропустити", "callback_data": f"skipfail:{item.id}"},
                ]
            ]
        }
        text = ask(
            "\n".join([heading, *lines]),
            "Повторити канали, що не вийшли, чи пропустити?",
        )
        try:
            self.api.send_message(self.chat_id, text, markup)
        except TelegramError:
            logging.getLogger(__name__).warning(
                "Telegram publishing failure notification failed"
            )

    def send_video_preview(self, render: VideoRender, video: bytes) -> None:
        if len(video) > _VIDEO_LIMIT:
            self.send_alert(
                f"Відео {render.id} більше за 50 МБ, Telegram його не прийме."
            )
            return
        self.api.send_video(
            self.chat_id,
            video,
            ask(
                "Відео з аватаром, створене ШІ (позначка вшита у відео).",
                "Схвалити його для Instagram і Facebook чи відхилити?",
            ),
            video_preview_markup(render.id, render.linkedin),
        )

    def send_alert(
        self,
        text: str,
        *,
        photo: bytes | None = None,
        extra_rows: KeyboardRows | None = None,
        question: str | None = None,
    ) -> None:
        """A notice; with buttons it waits for him, so it must ask (T42)."""
        if extra_rows and question is None:
            raise ValueError("An alert with buttons needs a question")
        if photo is not None:
            self.api.send_photo(self.chat_id, photo)
        if extra_rows and question is not None:
            context = _truncate(text, _MESSAGE_LIMIT - len(question) - 2)
            self.api.send_message(
                self.chat_id, ask(context, question), {"inline_keyboard": extra_rows}
            )
        else:
            self.api.send_message(self.chat_id, _truncate(text))

    def send_tiktok_draft(
        self,
        caption: str,
        *,
        fallback: bool = False,
        channel: str = "tiktok",
        handle: str | None = None,
    ) -> None:
        open_rows = [[*tiktok_open(handle)[0], ack_button("Готово")]]
        question = "Виклав його зі вхідних TikTok?"
        heading = (
            f"{channel}: до часу випуску вибору для TikTok не було, тож відео у вхідних TikTok. "
            "Доклади його в застосунку TikTok."
            if fallback
            else f"{channel}: відео у вхідних TikTok, доклади його в застосунку TikTok."
        )
        if not caption:
            self.send_alert(
                f"{heading}\nБез підпису.", extra_rows=open_rows, question=question
            )
            return
        note = (
            f"Підпис має {len(caption)} знаків, TikTok дозволяє 2200."
            if len(caption) > 2200
            else ""
        )
        heading += "\nПідпис, щоб скопіювати:"
        message = f"{heading}\n{caption}"
        if note:
            message += f"\n{note}"
        full = ask(message, question)
        if len(full.encode("utf-16-le")) // 2 <= _MESSAGE_LIMIT:
            self.send_alert(message, extra_rows=open_rows, question=question)
            return

        self.send_alert(heading)
        start = size = 0
        for index, character in enumerate(caption):
            width = 2 if ord(character) > 0xFFFF else 1
            if size + width > _MESSAGE_LIMIT:
                self.send_alert(caption[start:index])
                start, size = index, 0
            size += width
        self.send_alert(caption[start:])
        if note:
            self.send_alert(note)
        self.send_alert("", extra_rows=open_rows, question=question)

    def send_renewal_prompt(
        self, provider: str, url: str, *, label: str | None = None
    ) -> None:
        label = label or {
            "linkedin": "LinkedIn",
            "threads": "Threads",
            "tiktok": "TikTok",
        }.get(provider, provider)
        text = f"Оновити токен {label}"
        self.api.send_message(
            self.chat_id,
            ask(
                f"{text}. Посилання діє 30 хвилин.",
                f"Оновити токен {label} зараз?",
            ),
            {"inline_keyboard": [[{"text": text, "url": url}, ack_button("Не зараз")]]},
        )

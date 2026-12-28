"""T42: every message that waits for Volodymyr ends with a question its buttons answer."""

import logging
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from postpilot.core.models import (
    Item,
    ItemState,
    Publication,
    PublicationStatus,
    Variant,
)
from postpilot.core.tiktok import TikTokSelection
from postpilot.engagement.job import comment_message
from postpilot.engagement.store import EngagementEvent
from postpilot.notify.approval import ApprovalHandler
from postpilot.notify.ask import ack_button, ask, asks_clearly, button_texts
from postpilot.notify.telegram import Notifier, TelegramApi, tiktok_rows
from postpilot.sources.own_video import (
    _INTAKE_HINTS,
    _INTAKE_PROMPTS,
    INTERVIEW_PROMPT,
    no_description_preview,
)
from postpilot.store.repo import ItemRepo
from postpilot.video.tiktok import CreatorInfo

NOW = datetime(2026, 12, 17, tzinfo=UTC)


class Recorder:
    """A Telegram API that keeps every message with its buttons."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict | None]] = []

    def send_message(self, _chat, text, reply_markup=None, **_):
        self.sent.append((text, reply_markup))
        return len(self.sent)

    def send_video(self, _chat, _video, caption="", reply_markup=None):
        self.sent.append((caption, reply_markup))

    def send_photo(self, *_):
        pass


def requests(api: Recorder) -> list[tuple[str, dict]]:
    return [(text, markup) for text, markup in api.sent if button_texts(markup)]


def assert_every_request_asks(api: Recorder) -> None:
    asked = requests(api)
    assert asked, "the builder sent no message that waits for him"
    for text, markup in asked:
        assert asks_clearly(text, markup), text[-200:]
    # Only the last message waits; earlier parts carry no buttons.
    assert button_texts(api.sent[-1][1])


def item(source: str) -> Item:
    return Item(uuid4(), source, ItemState.AWAITING_APPROVAL, NOW, NOW, None, None)


def creator() -> CreatorInfo:
    return CreatorInfo(
        creator_nickname="Creator",
        privacy_level_options=["SELF_ONLY", "PUBLIC_TO_EVERYONE"],
        comment_disabled=False,
        duet_disabled=False,
        stitch_disabled=False,
        max_video_post_duration_sec=60,
    )


def test_ask_puts_one_question_last():
    assert ask("Context.", "Approve it?") == "Context.\n\nApprove it?"
    assert ask("", "Approve it?") == "Approve it?"
    for vague in ("Approve it.", "Approve\nit?", ""):
        with pytest.raises(ValueError):
            ask("Context.", vague)


def test_a_message_with_buttons_and_no_question_is_unclear():
    buttons = {"inline_keyboard": [[ack_button("OK")]]}
    assert not asks_clearly("Publishing failed.", buttons)
    assert not asks_clearly("Approve it?\nDetails below.", buttons)
    assert asks_clearly("Failed.\n\nRetry it, or skip it?", buttons)
    assert asks_clearly("Published.", None)
    assert asks_clearly("Published.", {"inline_keyboard": []})


def test_telegram_api_warns_but_still_sends_an_unclear_request(caplog):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    api = TelegramApi("token", client=client)
    with caplog.at_level(logging.WARNING):
        api.send_message(1, "Done.", {"inline_keyboard": [[ack_button("OK")]]})
        api.send_message(
            1, "Done.\n\nKeep it?", {"inline_keyboard": [[ack_button("OK")]]}
        )
    assert len(sent) == 2
    assert caplog.messages == [
        "Telegram message with buttons has no question as its last line"
    ]


@pytest.mark.parametrize("source", ["telegram", "github", "own_video"])
@pytest.mark.parametrize("length", [10, 3000])
def test_approval_previews_ask(source, length):
    api = Recorder()
    post = item(source)
    variants = [Variant(post.id, lang, "x" * length) for lang in ("ua", "de")]
    rows = tiktok_rows(post.id, creator(), TikTokSelection())
    Notifier(api, 1).send_preview(post, variants, extra_rows=rows, reels=True)
    assert_every_request_asks(api)
    text, markup = api.sent[-1]
    assert text.endswith(
        "TikTok: спершу вибери, хто його бачитиме, потім схвалюй.\n\n"
        + (
            "Схвалити цей допис, змінити його чи пропустити його?"
            if source == "telegram"
            else "Схвалити цей допис, змінити його, переписати його чи пропустити його?"
        )
    )
    assert {"Схвалити", "Змінити", "Пропустити"} <= set(button_texts(markup))


@pytest.mark.parametrize("length", [10, 5000])
def test_project_release_preview_asks(length):
    api = Recorder()
    Notifier(api, 1).send_project_preview(
        uuid4(), None, "Проєкт x reel/1", "x" * length, "y", tiktok_details="\nTikTok"
    )
    assert_every_request_asks(api)
    assert api.sent[-1][0].endswith("\n\nСхвалити цей випуск чи відхилити?")
    assert button_texts(api.sent[-1][1]) == ["Схвалити", "Відхилити"]


@pytest.mark.parametrize("length", [10, 4500])
def test_edit_and_reply_previews_and_their_failures_ask(length):
    text, uuid = "z" * length, uuid4()
    cases = [
        (lambda n: n.send_edit_preview(uuid, None, text), ["Схвалити", "Відхилити"]),
        (lambda n: n.send_reply_preview(uuid, text), ["Схвалити", "Відхилити"]),
        (
            lambda n: n.send_reply_result(text, uuid, "failed"),
            ["Повторити", "Пропустити"],
        ),
        (lambda n: n.send_reply_result(text, uuid, "posted"), ["Залишити", "Видалити"]),
        (lambda n: n.send_edit_result(text, uuid), ["Повторити", "Пропустити"]),
    ]
    for send, answers in cases:
        api = Recorder()
        send(Notifier(api, 1))
        assert_every_request_asks(api)
        assert button_texts(api.sent[-1][1]) == answers
        assert "".join(part for part, _ in api.sent).startswith(text)


def test_results_without_buttons_do_not_ask():
    api = Recorder()
    Notifier(api, 1).send_reply_result("Deleted.", uuid4(), None)
    Notifier(api, 1).send_edit_result("Applied.")
    assert api.sent == [("Deleted.", None), ("Applied.", None)]


def test_publish_failure_video_preview_renewal_ask():
    post = item("telegram")
    failed = Publication(
        post.id, "linkedin-de", PublicationStatus.FAILED, None, "rejected", NOW
    )
    for send in (
        lambda n: n.send_publish_failure(post, [failed]),
        lambda n: n.send_video_preview(Mock(id=uuid4(), linkedin=False), b"v"),
        lambda n: n.send_renewal_prompt("linkedin", "https://example.test/renew"),
    ):
        api = Recorder()
        send(Notifier(api, 1))
        assert_every_request_asks(api)
    assert button_texts(api.sent[-1][1]) == ["Оновити токен LinkedIn", "Не зараз"]


@pytest.mark.parametrize("caption", ["", "Hallo", "a" * 5000])
def test_tiktok_inbox_notice_asks(caption):
    api = Recorder()
    Notifier(api, 1).send_tiktok_draft(caption)
    assert_every_request_asks(api)
    assert api.sent[-1][0].endswith("Виклав його зі вхідних TikTok?")
    assert button_texts(api.sent[-1][1]) == ["Відкрити TikTok", "Готово"]


def test_an_alert_with_buttons_must_ask():
    api = Recorder()
    rows = [[ack_button("OK")]]
    with pytest.raises(ValueError):
        Notifier(api, 1).send_alert("Auto release.", extra_rows=rows)
    Notifier(api, 1).send_alert(
        "Auto release.", extra_rows=rows, question="Хто бачитиме його в TikTok?"
    )
    assert_every_request_asks(api)


def event(channel: str, **fields) -> EngagementEvent:
    values = {
        "id": uuid4(),
        "channel": channel,
        "kind": "comment",
        "source_ref": "ref",
        "actor": "Reader",
        "text": "Nice",
        "post_url": f"https://www.{channel}.com/post",
        "reply_draft": "Thanks",
        "occurred_at": NOW,
        "notified_at": None,
        "telegram_message_id": None,
        "created_at": NOW,
    }
    values.update(fields)
    return EngagementEvent(**values)


@pytest.mark.parametrize(
    "comment, answers",
    [
        (
            event("threads"),
            ["Відкрити допис", "Інший варіант", "Надіслати", "Пропустити"],
        ),
        (
            event("threads", reply_draft=None),
            ["Відкрити допис", "Інший варіант", "Пропустити"],
        ),
        (event("linkedin"), ["Відкрити допис", "Інший варіант", "Готово"]),
    ],
)
def test_reply_drafts_ask(comment, answers):
    text, markup = comment_message(comment)
    assert asks_clearly(text, markup)
    assert button_texts(markup) == answers


def test_a_sent_reply_waits_for_nothing():
    _, markup = comment_message(event("threads", reply_status="SENT"))
    assert button_texts(markup) == []


def test_own_video_steps_ask():
    for prompt, buttons in _INTAKE_PROMPTS.values():
        # Every step also has Cancel, so every step waits on its buttons.
        assert prompt.splitlines()[-1].endswith("?"), prompt
        assert len(buttons) != 1 or buttons[0][0] == "Готово"
    assert all(hint.endswith("?") for hint in _INTAKE_HINTS.values())
    assert INTERVIEW_PROMPT.endswith("\n\nНаписати допис зараз чи пропустити це відео?")
    post = item("own_video")
    rows = tiktok_rows(post.id, creator(), TikTokSelection())
    assert no_description_preview("no", "\nАкаунт TikTok: Creator", rows).endswith(
        "TikTok: спершу вибери, хто його бачитиме, потім схвалюй.\n\n"
        "Схвалити цей допис чи пропустити його?"
    )


@pytest.mark.parametrize("sender, chat, cleared", [(7, 7, True), (8, 7, False)])
def test_ack_answer_only_clears_the_buttons(sender, chat, cleared):
    api = Mock(spec=TelegramApi)
    repo = Mock(spec=ItemRepo)
    ApprovalHandler(repo, api, 7).handle_update(
        {
            "update_id": 1,
            "callback_query": {
                "id": "callback",
                "from": {"id": sender},
                "message": {"chat": {"id": chat}, "message_id": 5},
                "data": ack_button("Готово")["callback_data"],
            },
        }
    )
    if cleared:
        api.answer_callback_query.assert_called_once_with("callback", "OK")
        api.edit_message_reply_markup.assert_called_once_with(
            7, 5, {"inline_keyboard": []}
        )
    else:
        api.edit_message_reply_markup.assert_not_called()
    assert repo.method_calls == []
    api.send_message.assert_not_called()

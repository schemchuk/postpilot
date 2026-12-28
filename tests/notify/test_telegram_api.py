import json
import logging
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from postpilot.core.models import Item, Variant
from postpilot.core.states import ItemState
from postpilot.notify.telegram import (
    Notifier,
    TelegramApi,
    TelegramError,
    approval_keyboard,
    render_preview,
)
from postpilot.sources.own_video import OwnVideoInbox
from postpilot.store.own_videos import OwnVideo

TOKEN = "123:private-test-token"
URL = f"https://api.telegram.org/bot{TOKEN}"


def test_request_shapes(caplog):
    calls = []

    def respond(request):
        assert request.method == "POST"
        method = str(request.url).removeprefix(URL + "/")
        calls.append((method, json.loads(request.content)))
        results = {"sendMessage": {"message_id": 42}, "getUpdates": [{"update_id": 8}]}
        return httpx.Response(
            200, json={"ok": True, "result": results.get(method, True)}
        )

    caplog.set_level(logging.INFO, logger="httpx")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = TelegramApi(TOKEN, client=client)
        markup = approval_keyboard(uuid4())
        assert api.send_message(12, "<b>plain</b>", markup) == 42
        api.send_message(12, "Вже оброблено", reply_to_message_id=42)
        Notifier(api, 12).send_alert("x" * 4200)
        api.edit_message_text(12, 42, "Схвалено")
        api.answer_callback_query("callback")
        api.answer_callback_query("old", "Вже оброблено")
        assert api.get_updates(8) == [{"update_id": 8}]
        assert api.get_updates(8, limit=1) == [{"update_id": 8}]
    assert calls == [
        (
            "sendMessage",
            {"chat_id": 12, "text": "<b>plain</b>", "reply_markup": markup},
        ),
        (
            "sendMessage",
            {
                "chat_id": 12,
                "text": "Вже оброблено",
                "reply_parameters": {
                    "message_id": 42,
                    "allow_sending_without_reply": True,
                },
            },
        ),
        ("sendMessage", {"chat_id": 12, "text": "x" * 4095 + "…"}),
        ("editMessageText", {"chat_id": 12, "message_id": 42, "text": "Схвалено"}),
        ("answerCallbackQuery", {"callback_query_id": "callback"}),
        (
            "answerCallbackQuery",
            {"callback_query_id": "old", "text": "Вже оброблено"},
        ),
        ("getUpdates", {"offset": 8, "timeout": 0}),
        ("getUpdates", {"offset": 8, "timeout": 0, "limit": 1}),
    ]
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(api)


@pytest.mark.parametrize("failure", ["api", "status", "transport"])
def test_failures_are_redacted(failure):
    def respond(request):
        if failure == "transport":
            raise httpx.ConnectError(str(request.url), request=request)
        return httpx.Response(
            200 if failure == "api" else 403,
            json={"ok": False, "description": str(request.url)},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(TelegramError) as caught,
    ):
        TelegramApi(TOKEN, client=client).get_updates(0)
    assert caught.value.__context__ is None
    for output in (str(caught.value), repr(caught.value)):
        assert TOKEN not in output
        assert URL not in output


def test_preview_and_keyboard():
    item_id = uuid4()
    now = datetime.now(UTC)
    item = Item(item_id, "github", ItemState.AWAITING_APPROVAL, now, now, None, None)
    preview = render_preview(
        item, [Variant(item_id, "de", "Hallo"), Variant(item_id, "ua", "О" * 4096)]
    )
    assert preview.startswith(
        f"Допис {item_id.hex[:8]} · github\n"
        "Channels: LinkedIn DE, Threads\n\nDE\nHallo\n\n"
        "UA (не публікується: LinkedIn UA на паузі)\n"
    )
    assert len(preview) == 4096
    assert preview.endswith("…")
    buttons = approval_keyboard(item_id)["inline_keyboard"][0]
    assert [button["text"] for button in buttons] == [
        "Схвалити",
        "Змінити",
        "Переписати",
        "Пропустити",
    ]
    assert [button["callback_data"] for button in buttons] == [
        f"{action}:{item_id}" for action in ("approve", "edit", "regen", "skip")
    ]
    assert all(len(button["callback_data"].encode()) < 64 for button in buttons)


def test_long_first_variant_leaves_room_for_second_language():
    item_id = uuid4()
    now = datetime.now(UTC)
    item = Item(item_id, "github", ItemState.AWAITING_APPROVAL, now, now, None, None)
    preview = render_preview(
        item, [Variant(item_id, "de", "x" * 4096), Variant(item_id, "ua", "Привіт")]
    )
    assert len(preview) == 4096
    assert preview.endswith("…\n\nUA (не публікується: LinkedIn UA на паузі)\nПривіт")


@pytest.mark.parametrize("caption", [None, "Profile advice"])
def test_send_document_multipart(caption):
    content = "## Поради".encode()

    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == f"{URL}/sendDocument"
        assert request.headers["content-type"].startswith(
            "multipart/form-data; boundary="
        )
        body = request.read()
        assert b'name="chat_id"\r\n\r\n42\r\n' in body
        assert b'name="document"; filename="profile-advice-2025-01-01.md"' in body
        assert b"Content-Type: text/markdown\r\n\r\n" + content in body
        if caption:
            assert b'name="caption"\r\n\r\nProfile advice\r\n' in body
        else:
            assert b'name="caption"' not in body
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 12}})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        TelegramApi(TOKEN, client=client).send_document(
            42, "profile-advice-2025-01-01.md", content, caption
        )


def test_send_document_error_excludes_token():
    def respond(request):
        raise httpx.ConnectError(str(request.url), request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(TelegramError, match="^Telegram sendDocument failed$") as error,
    ):
        TelegramApi(TOKEN, client=client).send_document(42, "advice.md", b"advice")
    assert error.value.__context__ is None


def test_get_file_download_and_send_video_reference(caplog):
    def respond(request):
        if request.url.path.endswith("/getFile"):
            assert json.loads(request.content) == {"file_id": "document"}
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "files/answer.txt"}}
            )
        if request.method == "GET":
            assert request.url.path == f"/file/bot{TOKEN}/files/answer.txt"
            return httpx.Response(200, content="Відповідь".encode())
        assert request.url.path.endswith("/sendVideo")
        assert json.loads(request.content) == {
            "chat_id": 12,
            "caption": "",
            "video": "file",
        }
        return httpx.Response(200, json={"ok": True, "result": True})

    caplog.set_level(logging.INFO, logger="httpx")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        api = TelegramApi(TOKEN, client=client)
        assert api.download_file(api.get_file("document")).decode() == "Відповідь"
        api.send_video(12, "file")
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("interview", ["Interview", ""])
def test_own_video_preview_lists_youtube(interview):
    now = datetime.now(UTC)
    item = Item(uuid4(), "own_video", ItemState.AWAITING_APPROVAL, now, now, None, None)
    video = OwnVideo(uuid4(), item.id, 1, "file", 30, False, interview, "DONE")
    api = Mock()
    repo = Mock()
    repo.get_variants.return_value = [Variant(item.id, "de", "Hallo")]
    OwnVideoInbox(repo, api, None)._preview(video, item)
    preview = api.send_message.call_args.args[1]
    targets = "Instagram, Facebook, YouTube, TikTok"
    if interview:
        assert f"Channels: LinkedIn DE, Threads, {targets}" in preview
    else:
        assert f"Own video · no description · {targets}" in preview


@pytest.mark.parametrize(
    "caption", ["", "Hallo\nWelt", "a" * 2201, "a" * 4000, "🐝" * 4200]
)
def test_tiktok_draft_notice_preserves_caption_within_message_limit(caption):
    api = Mock()
    Notifier(api, 1).send_tiktok_draft(caption)
    messages = [call.args[1] for call in api.send_message.call_args_list]
    heading = "tiktok: відео у вхідних TikTok, доклади його в застосунку TikTok."
    question = "Виклав його зі вхідних TikTok?"
    if not caption:
        assert messages == [f"{heading}\nБез підпису.\n\n{question}"]
        return
    note = (
        f"Caption is {len(caption)} chars, TikTok allows 2200."
        if len(caption) > 2200
        else ""
    )
    heading += "\nПідпис, щоб скопіювати:"
    assert all(len(message.encode("utf-16-le")) // 2 <= 4096 for message in messages)
    if len(messages) == 1:
        expected = f"{heading}\n{caption}"
        if note:
            expected += f"\n{note}"
        assert messages == [f"{expected}\n\n{question}"]
    else:
        assert messages[0] == heading
        assert messages.pop() == question
        if note:
            assert messages.pop() == note
        assert "".join(messages[1:]) == caption


@pytest.mark.parametrize("caption", ["", "Hallo", "a" * 5000])
def test_tiktok_draft_notice_has_its_buttons_on_the_question_only(caption):
    api = Mock()
    Notifier(api, 1).send_tiktok_draft(caption, channel="tiktok-x (@x)")
    calls = api.send_message.call_args_list
    buttons = calls[-1].args[2]["inline_keyboard"][0]
    assert buttons[0] == {"text": "Відкрити TikTok", "url": "https://www.tiktok.com/"}
    assert buttons[1]["text"] == "Готово"
    assert buttons[1]["callback_data"].startswith("ack:")
    assert calls[0].args[1].startswith("tiktok-x (@x): in your TikTok inbox")
    assert calls[-1].args[1].endswith("\n\nВиклав його зі вхідних TikTok?") or (
        calls[-1].args[1] == "Виклав його зі вхідних TikTok?"
    )
    assert all(len(call.args) == 2 for call in calls[:-1])
    assert (len(calls) > 1) == (len(caption) > 4000)

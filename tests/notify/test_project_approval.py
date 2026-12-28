from unittest.mock import Mock
from uuid import uuid4

import pytest

from postpilot.notify.approval import ApprovalHandler


@pytest.fixture(autouse=True)
def not_resent(monkeypatch):
    """A refused press is on a preview no list has taken over (T45 tests that case)."""
    monkeypatch.setattr("postpilot.notify.pending.resent", lambda *args: False)


@pytest.mark.parametrize(
    ("action", "approve"), [("papprove", True), ("preject", False)]
)
def test_project_callback_checks_owner_chat_and_preview_revision(action, approve):
    owner = 11
    item_id = uuid4()
    store = Mock()
    store.resolve_preview.side_effect = [False, True, False]
    api = Mock()
    handler = ApprovalHandler(Mock(), api, owner, project_store=store)

    def receive(sender, chat, message_id):
        handler.handle_update(
            {
                "callback_query": {
                    "id": "callback",
                    "from": {"id": sender},
                    "data": f"{action}:{item_id}",
                    "message": {"chat": {"id": chat}, "message_id": message_id},
                }
            }
        )

    receive(owner + 1, owner, 10)
    receive(owner, owner + 1, 10)
    store.resolve_preview.assert_not_called()
    receive(owner, owner, 9)
    receive(owner, owner, 10)
    receive(owner, owner, 10)
    assert [call.args for call in store.resolve_preview.call_args_list] == [
        (item_id, message, owner, approve) for message in (9, 10, 10)
    ]
    assert [call.args[1] for call in api.send_message.call_args_list] == [
        "Вже оброблено",
        "Випуск схвалено" if approve else "Випуск відхилено",
        "Вже оброблено",
    ]
    api.edit_message_reply_markup.assert_called_once_with(
        owner, 10, {"inline_keyboard": []}
    )


@pytest.mark.parametrize(
    ("action", "approve"), [("eapprove", True), ("ereject", False)]
)
def test_edit_callback_checks_owner_chat_and_preview(monkeypatch, action, approve):
    owner = 11
    edit_uuid = uuid4()
    edits = Mock()
    edits.resolve_preview.side_effect = [True, False]
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectEditStore", lambda conn: edits
    )
    api = Mock()
    handler = ApprovalHandler(Mock(), api, owner, project_store=Mock())

    def receive(sender, chat):
        handler.handle_update(
            {
                "callback_query": {
                    "id": "callback",
                    "from": {"id": sender},
                    "data": f"{action}:{edit_uuid}",
                    "message": {"chat": {"id": chat}, "message_id": 10},
                }
            }
        )

    receive(owner, owner + 1)
    edits.resolve_preview.assert_not_called()
    receive(owner, owner)
    receive(owner, owner)
    assert [call.args for call in edits.resolve_preview.call_args_list] == [
        (edit_uuid, 10, owner, approve)
    ] * 2
    assert [call.args[1] for call in api.send_message.call_args_list] == [
        "Правку схвалено" if approve else "Правку відхилено",
        "Вже оброблено",
    ]
    api.edit_message_reply_markup.assert_called_once_with(
        owner, 10, {"inline_keyboard": []}
    )


@pytest.mark.parametrize(("action", "retry"), [("eretry", True), ("eskip", False)])
def test_edit_failure_callback_checks_owner_chat_and_message(
    monkeypatch, action, retry
):
    """ADR 022 Retry / Skip on an edit failure notice (ADR 029, T35b)."""
    owner = 11
    edit_uuid = uuid4()
    edits = Mock()
    edits.resolve_failed.side_effect = [True, False]
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectEditStore", lambda conn: edits
    )
    api = Mock()
    handler = ApprovalHandler(Mock(), api, owner, project_store=Mock())

    def receive(chat):
        handler.handle_update(
            {
                "callback_query": {
                    "id": "callback",
                    "from": {"id": owner},
                    "data": f"{action}:{edit_uuid}",
                    "message": {"chat": {"id": chat}, "message_id": 12},
                }
            }
        )

    receive(owner + 1)
    edits.resolve_failed.assert_not_called()
    receive(owner)
    receive(owner)
    assert [call.args for call in edits.resolve_failed.call_args_list] == [
        (edit_uuid, 12, retry)
    ] * 2
    assert [call.args[1] for call in api.send_message.call_args_list] == [
        "Повтор поставлено в чергу" if retry else "Пропущено",
        "Вже оброблено",
    ]
    api.edit_message_reply_markup.assert_called_once_with(
        owner, 12, {"inline_keyboard": []}
    )


def test_edit_result_notice_puts_retry_and_skip_on_the_last_part():
    from postpilot.notify.telegram import Notifier

    api = Mock(**{"send_message.side_effect": [1, 2]})
    edit_uuid = uuid4()
    assert Notifier(api, 5).send_edit_result("x" * 2500, edit_uuid) == 2
    first, last = api.send_message.call_args_list
    assert first.args == (5, "x" * 2000, None)
    assert last.args[2] == {
        "inline_keyboard": [
            [
                {"text": "Повторити", "callback_data": f"eretry:{edit_uuid}"},
                {"text": "Пропустити", "callback_data": f"eskip:{edit_uuid}"},
            ]
        ]
    }
    api.reset_mock(side_effect=True)
    api.send_message.return_value = 3
    assert Notifier(api, 5).send_edit_result("ok") == 3
    api.send_message.assert_called_once_with(5, "ok", None)


@pytest.mark.parametrize(
    ("action", "approve"), [("rapprove", True), ("rreject", False)]
)
def test_reply_callback_checks_owner_chat_and_preview(monkeypatch, action, approve):
    # ADR 030 decision 4: a tap project's reply waits for his Approve.
    owner = 11
    reply_uuid = uuid4()
    replies = Mock()
    replies.resolve_preview.side_effect = [True, False]
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectReplyStore", lambda conn: replies
    )
    api = Mock()
    handler = ApprovalHandler(Mock(), api, owner, project_store=Mock())

    def receive(sender, chat):
        handler.handle_update(
            {
                "callback_query": {
                    "id": "callback",
                    "from": {"id": sender},
                    "data": f"{action}:{reply_uuid}",
                    "message": {"chat": {"id": chat}, "message_id": 10},
                }
            }
        )

    receive(owner, owner + 1)
    replies.resolve_preview.assert_not_called()
    receive(owner, owner)
    receive(owner, owner)
    assert [call.args for call in replies.resolve_preview.call_args_list] == [
        (reply_uuid, 10, owner, approve)
    ] * 2
    assert [call.args[1] for call in api.send_message.call_args_list] == [
        "Відповідь схвалено" if approve else "Відповідь відхилено",
        "Вже оброблено",
    ]
    api.edit_message_reply_markup.assert_called_once_with(
        owner, 10, {"inline_keyboard": []}
    )


@pytest.mark.parametrize(
    ("action", "method", "args", "label"),
    [
        ("rretry", "resolve_failed", (True,), "Повтор поставлено в чергу"),
        ("rskip", "resolve_failed", (False,), "Пропущено"),
        ("rdelete", "request_delete", (), "Видалю під час наступного запуску"),
    ],
)
def test_reply_result_callbacks(monkeypatch, action, method, args, label):
    # ADR 030 decision 5, ADR 022: Delete, Retry and Skip on the reply's result notice.
    owner = 11
    reply_uuid = uuid4()
    replies = Mock()
    getattr(replies, method).side_effect = [True, False]
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectReplyStore", lambda conn: replies
    )
    api = Mock()
    handler = ApprovalHandler(Mock(), api, owner, project_store=Mock())

    def receive(chat):
        handler.handle_update(
            {
                "callback_query": {
                    "id": "callback",
                    "from": {"id": owner},
                    "data": f"{action}:{reply_uuid}",
                    "message": {"chat": {"id": chat}, "message_id": 10},
                }
            }
        )

    receive(owner + 1)
    getattr(replies, method).assert_not_called()
    receive(owner)
    receive(owner)
    assert [c.args for c in getattr(replies, method).call_args_list] == [
        (reply_uuid, 10, *args)
    ] * 2
    assert [c.args[1] for c in api.send_message.call_args_list] == [
        label,
        "Вже оброблено",
    ]
    api.edit_message_reply_markup.assert_called_once_with(
        owner, 10, {"inline_keyboard": []}
    )

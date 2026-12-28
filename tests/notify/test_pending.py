"""T45: `/pending`, the list of releases waiting for his Approve."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest

from postpilot.notify import pending
from postpilot.notify.approval import ApprovalHandler
from postpilot.notify.ask import asks_clearly
from postpilot.notify.pending import PendingRelease
from postpilot.projects import Project, Projects
from postpilot.sources import project_release

OWNER = 11
NOW = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)


def release(kind="p", tag="reel/ep001", hours=0, **changes):
    values = {
        "kind": kind,
        "uuid": uuid4(),
        "project": "history-en",
        "tag": tag,
        "title": "The salt road",
        "release_at": NOW + timedelta(hours=hours),
        "channels": ("youtube-hearsay", "tiktok-hearsay"),
    }
    return PendingRelease(**(values | changes))


def test_render_lists_each_release_with_its_button_and_asks():
    releases = [
        release(),
        release("e", "edit/ep001-1", 24),
        release("r", "reply/ep001-c1", 48),
    ]
    text, markup = pending.render(releases)
    lines = text.splitlines()
    assert lines[0] == "Чекають на твоє схвалення: 3"
    assert lines[1] == (
        "1. history-en reel/ep001 · The salt road · Сб 19.12 10:00 за Києвом · "
        "youtube-hearsay, tiktok-hearsay"
    )
    assert lines[-1] == "Схвалити чи відхилити?" and asks_clearly(text, markup)
    rows = markup["inline_keyboard"]
    assert [[button["text"] for button in row] for row in rows] == [
        ["Схвалити reel/ep001", "Відхилити"],
        ["Схвалити edit/ep001-1", "Відхилити"],
        ["Схвалити reply/ep001-c1", "Відхилити"],
        ["Схвалити всі 3"],
    ]
    assert [[button["callback_data"] for button in row] for row in rows[:3]] == [
        [f"lst{r.kind}:{r.uuid}", f"lsx{r.kind}:{r.uuid}"] for r in releases
    ]
    assert rows[3][0]["callback_data"] == "lstall:0"
    assert all(
        len(button["callback_data"].encode()) <= 64
        for row in markup["inline_keyboard"]
        for button in row
    )


def test_render_one_release_has_no_approve_all_and_empty_says_so():
    _, markup = pending.render([release()])
    assert markup is not None and len(markup["inline_keyboard"]) == 1
    assert pending.render([]) == (pending.NOTHING_WAITS, None)


def test_render_caps_a_long_list():
    text, markup = pending.render([release(tag=f"reel/{n}") for n in range(35)])
    assert len(markup["inline_keyboard"]) == pending.MAX_LISTED + 1
    assert "…і ще 15" in text
    assert len(text) < 4096


def callback(handler, data, keyboard, message_id=50, chat=OWNER):
    handler.handle_update(
        {
            "callback_query": {
                "id": "callback",
                "from": {"id": OWNER},
                "data": data,
                "message": {
                    "chat": {"id": chat},
                    "message_id": message_id,
                    "reply_markup": {"inline_keyboard": keyboard},
                },
            }
        }
    )


@pytest.fixture
def stores(monkeypatch):
    items, edits, replies = Mock(), Mock(), Mock()
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectEditStore", lambda conn: edits
    )
    monkeypatch.setattr(
        "postpilot.notify.approval.ProjectReplyStore", lambda conn: replies
    )
    return items, edits, replies


def test_pending_command_sends_the_list_and_takes_over_the_previews(monkeypatch):
    waiting = [release(), release("e", "edit/ep001-1", 1)]
    projects = Projects()
    seen = {}

    def list_pending(conn, given, tiktok_unchosen):
        seen["projects"] = given
        return waiting

    taken = Mock()
    monkeypatch.setattr(pending, "list_pending", list_pending)
    monkeypatch.setattr(pending, "take_over", taken)
    api = Mock(**{"send_message.return_value": 77})
    store = Mock()
    handler = ApprovalHandler(
        Mock(), api, OWNER, project_store=store, projects=lambda: projects
    )
    handler.handle_update(
        {"message": {"from": {"id": OWNER}, "chat": {"id": OWNER}, "text": "/pending"}}
    )
    chat, text, markup = api.send_message.call_args.args
    assert chat == OWNER and text.startswith("Чекають на твоє схвалення: 2")
    assert len(markup["inline_keyboard"]) == 3
    taken.assert_called_once_with(store.conn, waiting, 77)
    assert seen["projects"] is projects


def test_pending_command_ignores_strangers(monkeypatch):
    monkeypatch.setattr(pending, "send_pending", Mock())
    handler = ApprovalHandler(Mock(), Mock(), OWNER, project_store=Mock())
    handler.handle_update(
        {"message": {"from": {"id": 12}, "chat": {"id": 12}, "text": "/pending"}}
    )
    pending.send_pending.assert_not_called()


def test_a_row_approves_its_release_from_the_list_message(stores):
    items, edits, _ = stores
    waiting = [release(), release("e", "edit/ep001-1"), release("r", "reply/x")]
    _, markup = pending.render(waiting)
    keyboard = markup["inline_keyboard"]
    items.resolve_preview.return_value = True
    api = Mock()
    handler = ApprovalHandler(Mock(), api, OWNER, project_store=items)
    callback(handler, f"lstp:{waiting[0].uuid}", keyboard)
    items.resolve_preview.assert_called_once_with(waiting[0].uuid, 50, OWNER, True)
    edits.resolve_preview.assert_not_called()
    api.answer_callback_query.assert_called_once_with("callback", "Схвалено reel/ep001")
    chat, message, left = api.edit_message_reply_markup.call_args.args
    assert (chat, message) == (OWNER, 50)
    assert [row[0]["text"] for row in left["inline_keyboard"]] == [
        "Схвалити edit/ep001-1",
        "Схвалити reply/x",
        "Схвалити всі 2",
    ]
    assert left["inline_keyboard"][0][1]["text"] == "Відхилити"
    api.send_message.assert_not_called()


def test_reject_on_a_row_rejects_only_that_release(stores):
    _, _, replies = stores
    waiting = [release(), release("r", "reply/x")]
    keyboard = pending.render(waiting)[1]["inline_keyboard"]
    replies.resolve_preview.return_value = True
    api = Mock()
    handler = ApprovalHandler(Mock(), api, OWNER, project_store=Mock())
    callback(handler, f"lsxr:{waiting[1].uuid}", keyboard)
    replies.resolve_preview.assert_called_once_with(waiting[1].uuid, 50, OWNER, False)
    api.answer_callback_query.assert_called_once_with("callback", "Відхилено reply/x")
    left = api.edit_message_reply_markup.call_args.args[2]["inline_keyboard"]
    assert [[b["text"] for b in row] for row in left] == [
        ["Схвалити reel/ep001", "Відхилити"]
    ]


def test_a_row_changed_since_the_list_is_refused_and_dropped(stores):
    _, edits, _ = stores
    waiting = [release("e", "edit/ep001-1"), release()]
    keyboard = pending.render(waiting)[1]["inline_keyboard"]
    edits.resolve_preview.return_value = False
    api = Mock()
    handler = ApprovalHandler(Mock(), api, OWNER, project_store=Mock())
    callback(handler, f"lste:{waiting[0].uuid}", keyboard)
    api.answer_callback_query.assert_called_once_with(
        "callback", "edit/ep001-1: вже оброблено або змінено після цього списку"
    )
    left = api.edit_message_reply_markup.call_args.args[2]["inline_keyboard"]
    assert [row[0]["text"] for row in left] == ["Схвалити reel/ep001"]


def test_approve_all_approves_exactly_the_listed_and_names_the_skipped(stores):
    items, edits, replies = stores
    waiting = [release(tag="reel/a"), release("e", "edit/b"), release("r", "reply/c")]
    keyboard = pending.render(waiting)[1]["inline_keyboard"]
    # The reel was approved on its own row meanwhile: the list message no longer has it.
    keyboard = pending.keyboard_without(keyboard, {waiting[0].uuid})["inline_keyboard"]
    edits.resolve_preview.return_value = True
    replies.resolve_preview.return_value = False
    api = Mock()
    handler = ApprovalHandler(Mock(), api, OWNER, project_store=items)
    callback(handler, "lstall:0", keyboard)
    items.resolve_preview.assert_not_called()
    edits.resolve_preview.assert_called_once_with(waiting[1].uuid, 50, OWNER, True)
    replies.resolve_preview.assert_called_once_with(waiting[2].uuid, 50, OWNER, True)
    assert api.send_message.call_args.args[1] == (
        "Схвалено 1: edit/b\nПропущено, вже оброблені або змінені після цього списку: reply/c"
    )
    api.edit_message_reply_markup.assert_called_once_with(
        OWNER, 50, {"inline_keyboard": []}
    )


def test_list_buttons_only_work_in_his_chat(stores):
    items, _, _ = stores
    waiting = [release()]
    keyboard = pending.render(waiting)[1]["inline_keyboard"]
    handler = ApprovalHandler(Mock(), Mock(), OWNER, project_store=items)
    callback(handler, f"lstp:{waiting[0].uuid}", keyboard, chat=OWNER + 1)
    callback(handler, "lstall:0", keyboard, chat=OWNER + 1)
    items.resolve_preview.assert_not_called()


@pytest.mark.parametrize(
    ("action", "kind"), [("papprove", "p"), ("eapprove", "e"), ("rapprove", "r")]
)
def test_a_press_on_a_resent_preview_says_it_was_sent_again(
    monkeypatch, stores, action, kind
):
    items = stores[0]
    for store in stores:
        store.resolve_preview.return_value = False
    calls = []

    def resent(conn, *args):
        calls.append(args)
        return True

    monkeypatch.setattr(pending, "resent", resent)
    api = Mock()
    handler = ApprovalHandler(Mock(), api, OWNER, project_store=items)
    uuid = uuid4()
    callback(handler, f"{action}:{uuid}", [], message_id=10)
    assert calls == [(kind, uuid, 10)]
    assert api.send_message.call_args.args[1] == pending.RESENT
    api.edit_message_reply_markup.assert_not_called()


def test_intake_of_several_previews_sends_one_list(monkeypatch):
    project = Project("history-en", "owner/repo", ("reel",), ("youtube",))
    other = Project("other", "owner/other", ("reel",), ("youtube",))
    projects = Projects((project, other))
    monkeypatch.setattr(
        project_release,
        "_releases",
        lambda p, *args: iter(["r1", "r2", "r3"] if p is project else ["o1"]),
    )
    monkeypatch.setattr(project_release, "_intake", lambda *args: True)
    sent = Mock()
    monkeypatch.setattr(project_release, "send_pending", sent)
    store, notify = Mock(), Mock()
    assert project_release.scan_projects(projects, Mock(), store, notify, NOW)
    sent.assert_called_once_with(notify.api, notify.chat_id, store.conn, projects, None)


def test_intake_of_one_preview_sends_no_list(monkeypatch):
    project = Project("history-en", "owner/repo", ("reel",), ("youtube",))
    monkeypatch.setattr(project_release, "_releases", lambda *args: iter(["r1", "r2"]))
    results = iter([True, False])
    monkeypatch.setattr(project_release, "_intake", lambda *args: next(results))
    sent = Mock()
    monkeypatch.setattr(project_release, "send_pending", sent)
    assert project_release.scan_projects(
        Projects((project,)), Mock(), Mock(), Mock(), NOW
    )
    sent.assert_not_called()

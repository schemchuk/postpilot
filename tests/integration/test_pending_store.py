"""T45: the list of waiting releases against PostgreSQL."""

from datetime import timedelta
from unittest.mock import Mock

import pytest
import test_project_edits
import test_project_replies
import test_store

from postpilot.notify import pending
from postpilot.projects import Project, Projects
from postpilot.store.project_edits import ProjectEditStore
from postpilot.store.project_items import ProjectItem, ProjectItemStore
from postpilot.store.project_replies import ProjectReplyStore

pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn

NOW = test_project_edits.NOW
PROJECT = Project("history-en", "owner/repo", ("reel", "edit", "reply"), ("youtube",))
AUTO = Project("auto", "owner/auto", ("reel",), ("youtube",), "auto")
PROJECTS = Projects((PROJECT, AUTO))


@pytest.fixture(autouse=True)
def nothing_waits_before(conn):
    """The schema is shared by the module: earlier tests' releases are dropped."""
    with conn.transaction():
        conn.execute(
            "UPDATE items SET state = 'SKIPPED' WHERE state = 'AWAITING_APPROVAL'"
        )
        for table in ("project_edits", "project_replies"):
            conn.execute(
                f"UPDATE {table} SET state = 'SKIPPED' WHERE state = 'AWAITING_APPROVAL'"
            )


def save_reel(conn, project, reel_id, hours, **changes):
    item = ProjectItem(
        reel_id,
        NOW + timedelta(hours=hours),
        True,
        f"Caption of {reel_id}.\nSecond line.",
        None,
        {},
        12.0,
        project.key,
        approval=project.approval,
        **changes,
    )
    store = ProjectItemStore(conn)
    store.save_item(PROJECTS, item)
    with conn.transaction():
        return store.preview_item_id(item)


def test_lists_only_waiting_releases_oldest_first_and_takes_over_previews(conn):
    items = ProjectItemStore(conn)
    late = save_reel(conn, PROJECT, "ep003", 48, title_de="The third")
    early = save_reel(conn, PROJECT, "ep001", 1, channels=("youtube", "tiktok"))
    approved = save_reel(conn, PROJECT, "ep002", 2)
    save_reel(conn, AUTO, "a1", 0)
    for message, item_id in enumerate((late, early, approved), 10):
        items.set_preview_message(item_id, message)
    assert items.resolve_preview(approved, 12, 11, True)

    target = test_project_edits.reel(conn, AUTO, "ep000", ("youtube", "abc"))
    edits = ProjectEditStore(conn)
    _, edit_uuid = edits.save(
        test_project_edits.edit(
            target, project="history-en", release_at=NOW + timedelta(hours=24)
        )
    )
    replies = ProjectReplyStore(conn)
    _, reply_uuid = replies.save(
        test_project_replies.reply(
            target, project="history-en", release_at=NOW + timedelta(hours=30)
        )
    )
    assert edit_uuid is not None and reply_uuid is not None

    listed = pending.list_pending(conn, PROJECTS, lambda item_id: item_id == early)
    assert [(r.kind, r.tag) for r in listed] == [
        ("p", "reel/ep001"),
        ("e", "edit/005-1"),
        ("r", "reply/005-c1"),
        ("p", "reel/ep003"),
    ]
    assert listed[0].title == "Caption of ep001."
    assert listed[0].channels == ("youtube", "tiktok")
    assert listed[0].needs_tiktok
    assert listed[3].title == "The third" and listed[3].channels == ("youtube",)

    api = Mock(**{"send_message.return_value": 99})
    assert pending.send_pending(api, 11, conn, PROJECTS) == 4
    # Without a TikTok source nothing waits on TikTok: every release gets a button.
    assert len(api.send_message.call_args.args[2]["inline_keyboard"]) == 5

    # The old previews are refused as resent; the list approves.
    assert not items.resolve_preview(late, 10, 11, True)
    assert pending.resent(conn, "p", late, 10)
    assert not pending.resent(conn, "p", late, 99)
    assert pending.resent(conn, "e", edit_uuid, 40)
    assert pending.resent(conn, "r", reply_uuid, 40)
    assert items.resolve_preview(late, 99, 11, True)
    assert edits.resolve_preview(edit_uuid, 99, 11, True)
    assert replies.resolve_preview(reply_uuid, 99, 11, True)
    # Схвалено since: no longer resent, no longer listed.
    assert not pending.resent(conn, "p", late, 10)
    assert [r.tag for r in pending.list_pending(conn, PROJECTS)] == ["reel/ep001"]


def test_a_tiktok_release_without_privacy_keeps_its_preview(conn):
    items = ProjectItemStore(conn)
    item_id = save_reel(conn, PROJECT, "ep010", 1, channels=("tiktok",))
    other = save_reel(conn, PROJECT, "ep011", 2)
    items.set_preview_message(item_id, 20)
    items.set_preview_message(other, 21)
    api = Mock(**{"send_message.return_value": 30})
    pending.send_pending(api, 11, conn, PROJECTS, lambda id: id == item_id)
    text, markup = api.send_message.call_args.args[1:]
    assert "choose who sees it on TikTok on its preview first" in text
    assert markup == {
        "inline_keyboard": [
            [
                {"text": "Схвалити reel/ep011", "callback_data": f"lstp:{other}"},
                {"text": "Відхилити", "callback_data": f"lsxp:{other}"},
            ]
        ]
    }
    assert items.resolve_preview(item_id, 20, 11, True)
    assert not pending.resent(conn, "p", other, 30)
    assert pending.resent(conn, "p", other, 21)


def test_nothing_waiting(conn):
    api = Mock(**{"send_message.return_value": 1})
    assert pending.send_pending(api, 11, conn, PROJECTS) == 0
    api.send_message.assert_called_once_with(11, pending.NOTHING_WAITS, None)

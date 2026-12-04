"""ADR 030: the reply store against PostgreSQL (T36a)."""

from datetime import timedelta

import psycopg
import pytest
import test_project_edits
import test_store

from postpilot.projects import Project
from postpilot.store.project_replies import ProjectReply, ProjectReplyStore

pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn

NOW = test_project_edits.NOW
reel = test_project_edits.reel
PROJECT = Project("example", "owner/repo", ("reel", "reply"), ("youtube",), "tap")


def reply(target_item, **changes):
    values = {
        "id": "005-c1",
        "project": "example",
        "target": "005",
        "target_item": target_item,
        "comment": "UgzDE2tasfmrYLyNkGt4AaABAg",
        "approval": "tap",
        "release_at": NOW,
        "reply": "Дякую!",
        "assets": {"reply.txt": {"sha256": "a", "size": 12}},
        "channels": ("youtube",),
        "fingerprint": "f1",
    }
    return ProjectReply(**(values | changes))


def test_target_is_the_projects_reel_with_youtube_videos(conn):
    item_id = reel(conn, PROJECT, "005", ("youtube", "abc"))
    store = ProjectReplyStore(conn)
    target = store.target("example", "005")
    assert target is not None
    assert (target.item_id, target.videos) == (item_id, {"youtube": "abc"})
    assert store.target("other", "005") is None


def test_save_replace_and_preview(conn):
    store = ProjectReplyStore(conn)
    item_id = reel(conn, PROJECT, "105", ("youtube", "abc"))
    status, reply_uuid = store.save(reply(item_id, id="105-c1", target="105"))
    assert status == "new" and reply_uuid is not None
    assert store.seen("example", "reply/105-c1", "f1")
    assert not store.seen("example", "reply/105-c1", "f2")
    assert store.save(reply(item_id, id="105-c1", target="105", fingerprint="f2")) == (
        "unchanged",
        reply_uuid,
    )
    assert store.seen("example", "reply/105-c1", "f2")
    store.set_preview_message(reply_uuid, 40)
    changed = reply(
        item_id,
        id="105-c1",
        target="105",
        reply="Дякую, друже!",
        fingerprint="f3",
        release_at=NOW + timedelta(hours=1),
    )
    assert store.save(changed) == ("replaced", reply_uuid)
    # A replaced reply needs a new preview: the old message no longer approves it.
    assert not store.resolve_preview(reply_uuid, 40, 11, True)
    store.set_preview_message(reply_uuid, 41)
    assert store.resolve_preview(reply_uuid, 41, 11, True)
    assert not store.resolve_preview(reply_uuid, 41, 11, True)
    with conn.transaction():
        row = conn.execute(
            "SELECT state, approved_by, reply, comment FROM project_replies "
            "WHERE reply_uuid = %s",
            (reply_uuid,),
        ).fetchone()
    assert row == ("APPROVED", 11, "Дякую, друже!", "UgzDE2tasfmrYLyNkGt4AaABAg")


def test_auto_reply_is_approved_and_rejected_reply_is_not_replaced(conn):
    store = ProjectReplyStore(conn)
    item_id = reel(conn, PROJECT, "205", ("youtube", "abc"))
    _, auto_uuid = store.save(
        reply(item_id, id="205-c1", target="205", approval="auto")
    )
    with conn.transaction():
        state = conn.execute(
            "SELECT state FROM project_replies WHERE reply_uuid = %s", (auto_uuid,)
        ).fetchone()
    assert state == ("APPROVED",)
    # An auto reply has no preview to approve.
    assert not store.resolve_preview(auto_uuid, 0, 11, True)
    _, tap_uuid = store.save(reply(item_id, id="205-c2", target="205"))
    store.set_preview_message(tap_uuid, 50)
    assert store.resolve_preview(tap_uuid, 50, 11, False)
    assert store.save(
        reply(item_id, id="205-c2", target="205", reply="Інше", fingerprint="f9")
    ) == ("refused", None)


def test_table_refuses_an_empty_or_oversize_reply(conn):
    store = ProjectReplyStore(conn)
    item_id = reel(conn, PROJECT, "305", ("youtube", "abc"))
    for text in ("", "x" * 10_001):
        with pytest.raises(psycopg.errors.CheckViolation):
            store.save(reply(item_id, id="305-c1", target="305", reply=text))

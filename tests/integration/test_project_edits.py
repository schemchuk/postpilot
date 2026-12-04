"""ADR 029: the edit store against PostgreSQL (T35a)."""

from datetime import UTC, datetime, timedelta

import test_store

from postpilot.projects import Project, Projects
from postpilot.store.project_edits import ProjectEdit, ProjectEditStore
from postpilot.store.project_items import ProjectItem, ProjectItemStore

pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)


def reel(conn, project, reel_id, youtube=None, status="PUBLISHED"):
    projects = Projects((project,))
    item = ProjectItem(
        reel_id,
        NOW,
        True,
        "Text.",
        None,
        {},
        12.0,
        project.key,
        approval=project.approval,
    )
    ProjectItemStore(conn).save_item(projects, item)
    with conn.transaction():
        item_id = ProjectItemStore(conn).preview_item_id(item)
    if youtube is not None:
        with conn.transaction():
            conn.execute(
                "INSERT INTO video_publications (item_id, channel, status, remote_id, updated_at) "
                "VALUES (%s, %s, %s, %s, now())",
                (item_id, youtube[0], status, youtube[1]),
            )
    return item_id


def edit(target_item, **changes):
    values = {
        "id": "005-1",
        "project": "example",
        "target": "005",
        "target_item": target_item,
        "ai": True,
        "approval": "tap",
        "release_at": NOW,
        "title": "Neu",
        "description": None,
        "assets": {"title.txt": {"sha256": "a", "size": 3}},
        "channels": ("youtube",),
        "fingerprint": "f1",
    }
    return ProjectEdit(**(values | changes))


def test_target_finds_published_youtube_videos_of_the_projects_reel(conn):
    project = Project("example", "owner/repo", ("reel", "edit"), ("youtube",), "tap")
    other = Project("other", "owner/other", ("reel",), ("youtube",), "tap")
    store = ProjectEditStore(conn)
    item_id = reel(conn, project, "005", ("youtube", "abc"))
    reel(conn, project, "006", ("youtube", "def"), status="FAILED")
    reel(conn, other, "007", ("youtube", "ghi"))
    target = store.target("example", "005")
    assert target is not None
    assert (target.item_id, target.ai, target.videos) == (
        item_id,
        True,
        {"youtube": "abc"},
    )
    assert store.target("example", "006").videos == {}
    assert store.target("example", "007") is None
    assert store.target("other", "007").videos == {"youtube": "ghi"}


def test_save_replace_and_preview(conn):
    project = Project("example", "owner/repo", ("reel", "edit"), ("youtube",), "tap")
    store = ProjectEditStore(conn)
    item_id = reel(conn, project, "105", ("youtube", "abc"))
    status, edit_uuid = store.save(edit(item_id, id="105-1", target="105"))
    assert status == "new" and edit_uuid is not None
    assert store.seen("example", "edit/105-1", "f1")
    assert store.save(edit(item_id, id="105-1", target="105", fingerprint="f2")) == (
        "unchanged",
        edit_uuid,
    )
    assert store.seen("example", "edit/105-1", "f2")
    store.set_preview_message(edit_uuid, 40)
    changed = edit(
        item_id,
        id="105-1",
        target="105",
        title="Neuer",
        fingerprint="f3",
        release_at=NOW + timedelta(hours=1),
    )
    assert store.save(changed) == ("replaced", edit_uuid)
    # A replaced edit needs a new preview: the old message no longer approves it.
    assert not store.resolve_preview(edit_uuid, 40, 11, True)
    store.set_preview_message(edit_uuid, 41)
    assert store.resolve_preview(edit_uuid, 41, 11, True)
    assert not store.resolve_preview(edit_uuid, 41, 11, True)
    with conn.transaction():
        row = conn.execute(
            "SELECT state, approved_by, title FROM project_edits WHERE edit_uuid = %s",
            (edit_uuid,),
        ).fetchone()
    assert row == ("APPROVED", 11, "Neuer")


def test_auto_edit_is_approved_and_skipped_edit_is_not_replaced(conn):
    project = Project("example", "owner/repo", ("reel", "edit"), ("youtube",), "tap")
    store = ProjectEditStore(conn)
    item_id = reel(conn, project, "205", ("youtube", "abc"))
    _, auto_uuid = store.save(edit(item_id, id="205-1", target="205", approval="auto"))
    with conn.transaction():
        state = conn.execute(
            "SELECT state FROM project_edits WHERE edit_uuid = %s", (auto_uuid,)
        ).fetchone()
    assert state == ("APPROVED",)
    _, tap_uuid = store.save(edit(item_id, id="205-2", target="205"))
    store.set_preview_message(tap_uuid, 50)
    assert store.resolve_preview(tap_uuid, 50, 11, False)
    assert store.save(
        edit(item_id, id="205-2", target="205", title="Anders", fingerprint="f9")
    ) == ("refused", None)


def test_saved_edit_is_committed_after_a_target_lookup(conn, database_schema):
    from postpilot.store.db import connect

    project = Project("example", "owner/repo", ("reel", "edit"), ("youtube",), "tap")
    store = ProjectEditStore(conn)
    item_id = reel(conn, project, "305", ("youtube", "abc"))
    assert store.target("example", "305") is not None
    _, edit_uuid = store.save(edit(item_id, id="305-1", target="305"))
    with connect(test_store.DATABASE_URL, schema=database_schema) as other:
        assert other.execute(
            "SELECT 1 FROM project_edits WHERE edit_uuid = %s", (edit_uuid,)
        ).fetchone()

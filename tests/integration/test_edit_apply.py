"""ADR 029 decisions 4, 6 and ADR 022 (T35b): applying stored edits against PostgreSQL."""

import json
from dataclasses import replace
from datetime import timedelta
from itertools import count
from unittest.mock import Mock

import httpx
import pytest
import test_store
from test_project_edits import NOW, edit, reel

from postpilot.channels.base import ChannelError
from postpilot.channels.youtube import YouTubeChannel, YouTubeQuota
from postpilot.jobs.edits import apply_due_edits
from postpilot.projects import Account, Project, Projects
from postpilot.store.project_edits import ProjectEditStore
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL

pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn

ACCOUNT = Account(
    "youtube-plitkivtsi", "youtube", "@plitkivtsi", ai_label="Відео ШІ / AI video"
)
PROJECT = Project(
    "example",
    "owner/repo",
    ("reel", "edit"),
    ("youtube", "youtube-plitkivtsi"),
    "auto",
)
PROJECTS = Projects((PROJECT,), (ACCOUNT,))
OLD = {"title": "Alt", "description": "Alt.", "categoryId": "22"}
# The schema is shared by the module's tests: each test gets its own reel.
_REELS = count(500)


class YouTube:
    def __init__(self):
        self.videos = {"abc": dict(OLD), "def": dict(OLD)}
        self.updates: list[dict] = []
        self.thumbnails: list[str] = []
        self.fail: dict[str, httpx.Response] = {}

    def __call__(self, request):
        video = request.url.params.get("id") or request.url.params.get("videoId")
        if request.method == "PUT":
            video = json.loads(request.content)["id"]
        if (failure := self.fail.get(video)) is not None:
            return failure
        if request.method == "GET":
            snippet = self.videos.get(video)
            items = [{"id": video, "snippet": snippet}] if snippet else []
            return httpx.Response(200, json={"items": items})
        if request.method == "PUT":
            body = json.loads(request.content)
            self.updates.append(body)
            self.videos[video] |= body["snippet"]
            return httpx.Response(200, json=body)
        self.thumbnails.append(video)
        return httpx.Response(200, json={})


def setup(conn, server, **changes):
    store = ProjectEditStore(conn)
    with conn.transaction():
        conn.execute("DELETE FROM project_edits")  # due() sees every edit in the schema
    reel_id = str(next(_REELS))
    item_id = reel(conn, PROJECT, reel_id, ("youtube", "abc"))
    with conn.transaction():
        conn.execute(
            "INSERT INTO video_publications (item_id, channel, status, remote_id, updated_at) "
            "VALUES (%s, 'youtube-plitkivtsi', 'PUBLISHED', 'def', now())",
            (item_id,),
        )
    values = {
        "id": f"{reel_id}-1",
        "target": reel_id,
        "approval": "auto",
        "description": "Neu.",
        "channels": ("youtube", "youtube-plitkivtsi"),
    } | changes
    _, edit_uuid = store.save(edit(item_id, **values))
    client = httpx.Client(transport=httpx.MockTransport(server))
    quota = YouTubeQuota()
    channels = {
        "youtube": YouTubeChannel(client, quota=quota),
        ACCOUNT.name: YouTubeChannel(client, account=ACCOUNT, quota=quota),
    }
    return store, edit_uuid, channels


def run(store, channels, notifier, cover=None, now=NOW, token="token"):
    apply_due_edits(
        store,
        PROJECTS,
        channels,
        lambda _: token,
        cover or Mock(side_effect=AssertionError("no cover")),
        notifier,
        now,
    )


def row(conn, edit_uuid):
    with conn.transaction():
        return conn.execute(
            "SELECT state, old_values, error, preview_message_id FROM project_edits "
            "WHERE edit_uuid = %s",
            (edit_uuid,),
        ).fetchone()


def test_auto_edit_is_applied_on_both_accounts_with_old_values_kept(conn):
    server = YouTube()
    store, edit_uuid, channels = setup(conn, server)
    notifier = Mock()
    run(store, channels, notifier, now=NOW - timedelta(minutes=1))
    assert server.updates == []  # not yet due

    run(store, channels, notifier)
    state, old, error, _ = row(conn, edit_uuid)
    assert (state, error) == ("APPLIED", None)
    assert old == {
        "youtube": {
            "title": "Alt",
            "description": "Alt.",
            "applied": True,
            "new_title": "Neu",
            "new_description": f"Neu.\n\n{AI_VIDEO_CAPTION_LABEL}",
        },
        ACCOUNT.name: {
            "title": "Alt",
            "description": "Alt.",
            "applied": True,
            "new_title": "Neu",
            "new_description": "Neu.\n\nВідео ШІ / AI video",
        },
    }
    (text, failed), _ = notifier.send_edit_result.call_args
    assert failed is None
    assert "-1 · правка reel/5" in text and "· застосовано" in text
    assert "youtube: https://www.youtube.com/shorts/abc" in text
    assert "@plitkivtsi" in text and "https://www.youtube.com/shorts/def" in text
    assert "Title was:\nAlt\nTitle now:\nNeu" in text
    assert "Description was:\nAlt.\nDescription now:\nNeu." in text

    run(store, channels, notifier)
    assert len(server.updates) == 2  # applied edits are not applied again


def test_deleted_video_fails_with_retry_and_retry_skips_the_done_channel(conn):
    server = YouTube()
    del server.videos["def"]
    store, edit_uuid, channels = setup(conn, server)
    notifier = Mock(**{"send_edit_result.return_value": 70})
    run(store, channels, notifier)
    state, old, error, message_id = row(conn, edit_uuid)
    assert state == "FAILED" and message_id == 70
    assert error.startswith("youtube-plitkivtsi: Video not found on YouTube")
    assert old["youtube"]["applied"] is True
    (text, failed), _ = notifier.send_edit_result.call_args
    assert failed == edit_uuid
    assert "· failed" in text and "Video not found" in text

    assert not store.resolve_failed(edit_uuid, 69, True)  # another message
    assert store.resolve_failed(edit_uuid, 70, True)
    assert not store.resolve_failed(edit_uuid, 70, True)
    server.videos["def"] = dict(OLD, title="Schon geändert")
    run(store, channels, notifier)
    assert row(conn, edit_uuid)[0] == "APPLIED"
    assert [update["id"] for update in server.updates] == ["abc", "def"]
    # Old values are those read before this edit's own change, kept across the retry.
    assert row(conn, edit_uuid)[1][ACCOUNT.name]["title"] == "Schon geändert"
    assert row(conn, edit_uuid)[1]["youtube"]["title"] == "Alt"


def test_skip_ends_a_failed_edit(conn):
    server = YouTube()
    server.fail["abc"] = httpx.Response(
        403, json={"error": {"errors": [{"reason": "insufficientPermissions"}]}}
    )
    store, edit_uuid, channels = setup(conn, server, channels=("youtube",))
    notifier = Mock(**{"send_edit_result.return_value": 80})
    run(store, channels, notifier)
    assert row(conn, edit_uuid)[2].startswith(
        "youtube: youtube token lacks the youtube.force-ssl"
    )
    assert store.resolve_failed(edit_uuid, 80, False)
    assert row(conn, edit_uuid)[0] == "SKIPPED"
    run(store, channels, notifier)
    assert notifier.send_edit_result.call_count == 1


def test_quota_holds_the_edit_for_the_next_run(conn):
    server = YouTube()
    server.fail["abc"] = httpx.Response(
        403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}}
    )
    store, edit_uuid, channels = setup(conn, server)
    notifier = Mock()
    run(store, channels, notifier)
    assert row(conn, edit_uuid)[0] == "APPROVED"
    notifier.send_edit_result.assert_not_called()
    # The next run has a fresh quota.
    del server.fail["abc"]
    client = httpx.Client(transport=httpx.MockTransport(server))
    fresh = {
        "youtube": YouTubeChannel(client),
        ACCOUNT.name: YouTubeChannel(client, account=ACCOUNT),
    }
    run(store, fresh, notifier)
    assert row(conn, edit_uuid)[0] == "APPLIED"


@pytest.mark.parametrize("held", ["token", "channel", "tap"])
def test_missing_token_channel_or_approval_holds_without_a_call(conn, held):
    server = YouTube()
    store, edit_uuid, channels = setup(
        conn, server, approval="tap" if held == "tap" else "auto"
    )
    if held == "channel":
        del channels[ACCOUNT.name]
    run(store, channels, Mock(), token="" if held == "token" else "token")
    expected = "AWAITING_APPROVAL" if held == "tap" else "APPROVED"
    assert row(conn, edit_uuid)[0] == expected
    assert server.updates == []


def test_cover_is_loaded_and_set_and_a_cover_failure_fails_the_edit(conn):
    server = YouTube()
    asset = {"cover.png": {"sha256": "x", "size": 9}}
    store, edit_uuid, channels = setup(
        conn, server, description=None, title=None, assets=asset
    )
    loaded = Mock(return_value=b"\x89PNG\r\n\x1a\nx")
    run(store, channels, Mock(), cover=loaded)
    assert row(conn, edit_uuid)[0] == "APPLIED"
    assert server.thumbnails == ["abc", "def"]
    assert server.updates == []  # title and description unchanged
    loaded.assert_called_once()

    second = setup_second(conn, store, edit_uuid, asset)
    notifier = Mock(**{"send_edit_result.return_value": 90})
    run(
        store,
        channels,
        notifier,
        cover=Mock(
            side_effect=ChannelError("Edit asset cover.png changed since intake")
        ),
    )
    state, _, error, _ = row(conn, second)
    assert state == "FAILED" and "changed since intake" in error


def setup_second(conn, store, first, asset):
    stored = store.get(first)
    _, edit_uuid = store.save(
        edit(
            stored.edit.target_item,
            id=f"{stored.edit.target}-2",
            target=stored.edit.target,
            approval="auto",
            title=None,
            assets=asset,
            channels=("youtube",),
        )
    )
    return edit_uuid


def test_replaced_failed_edit_goes_to_every_channel_with_the_first_old_values(conn):
    server = YouTube()
    del server.videos["def"]
    store, edit_uuid, channels = setup(conn, server)
    run(store, channels, Mock(**{"send_edit_result.return_value": 1}))
    stored = store.get(edit_uuid)
    assert stored.state == "FAILED" and stored.old_values["youtube"]["applied"]
    server.videos["def"] = dict(OLD)
    replaced = replace(stored.edit, title="Neuer", fingerprint="f2")
    assert store.save(replaced) == ("replaced", edit_uuid)
    run(store, channels, Mock())
    state, old, *_ = row(conn, edit_uuid)
    assert state == "APPLIED"
    assert [update["snippet"]["title"] for update in server.updates] == [
        "Neu",
        "Neuer",
        "Neuer",
    ]
    assert old["youtube"]["title"] == "Alt"  # read before the first attempt
    assert old["youtube"]["new_title"] == "Neuer"

"""ADR 030 decisions 3-5 and ADR 022 (T36b): posting stored replies against PostgreSQL."""

import json
from dataclasses import replace
from datetime import timedelta
from itertools import count
from unittest.mock import Mock

import httpx
import test_store
from test_project_edits import NOW, reel
from test_project_replies import reply

from postpilot.channels.youtube import YouTubeChannel, YouTubeQuota
from postpilot.jobs.replies import DAILY_REPLIES, post_due_replies
from postpilot.projects import Account, Project, Projects
from postpilot.store.project_replies import ProjectReplyStore

pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn

ACCOUNT = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi")
PROJECT = Project(
    "example",
    "owner/repo",
    ("reel", "reply"),
    ("youtube", "youtube-plitkivtsi"),
    "auto",
)
PROJECTS = Projects((PROJECT,), (ACCOUNT,))
THREAD = "UgzDE2tasfmrYLyNkGt4AaABAg"
OWN = "UCownchannel"
TEXT = "Дякую, друже! <3\n\nБджоли вже сплять."
_REELS = count(700)


class YouTube:
    """Recorded commentThreads / comments answers for one thread."""

    def __init__(self, video="def", channel=OWN):
        self.threads = {
            THREAD: {
                "videoId": video,
                "channelId": channel,
                "replies": [],
            }
        }
        self.posted: list[dict] = []
        self.deleted: list[str] = []
        self.requests: list[httpx.Request] = []
        self._ids = count(1)

    def __call__(self, request):
        self.requests.append(request)
        path = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        if path == "commentThreads":
            thread = self.threads.get(params["id"])
            items = []
            if thread is not None:
                items = [
                    {
                        "id": params["id"],
                        "snippet": {
                            "videoId": thread["videoId"],
                            "channelId": thread["channelId"],
                            "totalReplyCount": len(thread["replies"]),
                            "topLevelComment": {
                                "snippet": {
                                    "authorDisplayName": "@viewer",
                                    "textDisplay": "Скільки меду дає вулик?",
                                }
                            },
                        },
                    }
                ]
            return httpx.Response(200, json={"items": items})
        if request.method == "GET":
            replies = self.threads[params["parentId"]]["replies"]
            return httpx.Response(
                200, json={"items": [{"snippet": r} for r in replies]}
            )
        if request.method == "POST":
            body = json.loads(request.content)
            self.posted.append(body)
            parent = body["snippet"]["parentId"]
            reply_id = f"{parent}.AbCdEfGhIj{next(self._ids)}"
            self.threads[parent]["replies"].append(
                {
                    "authorChannelId": {"value": OWN},
                    "publishedAt": (NOW + timedelta(minutes=1)).isoformat(),
                }
            )
            return httpx.Response(
                200, json={"id": reply_id, "snippet": body["snippet"]}
            )
        self.deleted.append(params["id"])
        return httpx.Response(204)


def setup(conn, server, **changes):
    store = ProjectReplyStore(conn)
    with conn.transaction():
        conn.execute(
            "DELETE FROM project_replies"
        )  # due() sees every reply in the schema
    reel_id = str(next(_REELS))
    item_id = reel(conn, PROJECT, reel_id, ("youtube", "abc"))
    with conn.transaction():
        conn.execute(
            "INSERT INTO video_publications (item_id, channel, status, remote_id, updated_at) "
            "VALUES (%s, 'youtube-plitkivtsi', 'PUBLISHED', 'def', now())",
            (item_id,),
        )
    values = {
        "id": f"{reel_id}-c1",
        "target": reel_id,
        "approval": "auto",
        "comment": THREAD,
        "reply": TEXT,
        "channels": ("youtube", "youtube-plitkivtsi"),
    } | changes
    _, reply_uuid = store.save(reply(item_id, **values))
    with conn.transaction():
        # "Since the release": answers from NOW on count (ADR 030 decision 3).
        conn.execute(
            "UPDATE project_replies SET created_at = %s WHERE reply_uuid = %s",
            (NOW, reply_uuid),
        )
    client = httpx.Client(transport=httpx.MockTransport(server))
    quota = YouTubeQuota()
    channels = {
        "youtube": YouTubeChannel(client, quota=quota),
        ACCOUNT.name: YouTubeChannel(client, account=ACCOUNT, quota=quota),
    }
    return store, reply_uuid, channels


def run(store, channels, notifier, now=NOW, token="token", projects=PROJECTS):
    if not isinstance(notifier.send_reply_result.return_value, int):
        notifier.send_reply_result.return_value = 1
    post_due_replies(store, projects, channels, lambda _: token, notifier, now)


def row(conn, reply_uuid):
    with conn.transaction():
        return conn.execute(
            "SELECT state, channel, video, reply_id, error, preview_message_id "
            "FROM project_replies WHERE reply_uuid = %s",
            (reply_uuid,),
        ).fetchone()


def test_auto_reply_is_posted_as_written_on_the_threads_channel(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    notifier = Mock()
    notifier.send_reply_result.return_value = 77
    run(store, channels, notifier)
    # The payload is the reply text as written: no AI label, no escaping.
    assert server.posted == [{"snippet": {"parentId": THREAD, "textOriginal": TEXT}}]
    state, channel, video, reply_id, error, message = row(conn, reply_uuid)
    assert (state, channel, video, error, message) == (
        "POSTED",
        "youtube-plitkivtsi",
        "def",
        None,
        77,
    )
    assert reply_id == f"{THREAD}.AbCdEfGhIj1"
    text, uuid, buttons = notifier.send_reply_result.call_args.args
    assert (uuid, buttons) == (reply_uuid, "posted")
    assert f"https://www.youtube.com/watch?v=def&lc={reply_id}" in text
    assert "Comment by @viewer:\nСкільки меду дає вулик?" in text
    assert f"Reply:\n{TEXT}" in text
    # Posted once: the next run has nothing due.
    run(store, channels, notifier)
    assert len(server.posted) == 1


def test_tap_reply_waits_for_approve(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server, approval="tap")
    run(store, channels, Mock())
    assert server.requests == [] and row(conn, reply_uuid)[0] == "AWAITING_APPROVAL"


def test_reply_waits_for_release_at(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(
        conn, server, release_at=NOW + timedelta(hours=1)
    )
    run(store, channels, Mock())
    assert server.requests == [] and row(conn, reply_uuid)[0] == "APPROVED"


def failed(conn, server, **changes):
    store, reply_uuid, channels = setup(conn, server, **changes)
    notifier = Mock()
    notifier.send_reply_result.return_value = 88
    run(store, channels, notifier)
    assert server.posted == []
    state, *_, error, message = row(conn, reply_uuid)
    assert (state, message) == ("FAILED", 88)
    text, uuid, buttons = notifier.send_reply_result.call_args.args
    assert (uuid, buttons) == (reply_uuid, "failed")
    assert "Nothing was posted" in text
    return store, reply_uuid, channels, error


def test_thread_of_another_video_fails_and_posts_nothing(conn):
    *_, error = failed(conn, YouTube(video="other"))
    assert "another video" in error


def test_deleted_comment_fails_and_posts_nothing(conn):
    server = YouTube()
    server.threads.clear()
    *_, error = failed(conn, server, comment="UgxGoneGoneGone1234")
    assert "Comment not found" in error


def test_already_answered_thread_fails_and_posts_nothing(conn):
    server = YouTube()
    server.threads[THREAD]["replies"] = [
        {"authorChannelId": {"value": "UCsomeone"}, "publishedAt": NOW.isoformat()},
        {"authorChannelId": {"value": OWN}, "publishedAt": NOW.isoformat()},
    ]
    *_, error = failed(conn, server)
    assert "already answered" in error


def test_an_older_answer_or_another_authors_reply_does_not_block(conn):
    server = YouTube()
    server.threads[THREAD]["replies"] = [
        {"authorChannelId": {"value": "UCsomeone"}, "publishedAt": NOW.isoformat()},
        {
            "authorChannelId": {"value": OWN},
            "publishedAt": "2020-01-01T00:00:00Z",
        },
    ]
    store, reply_uuid, channels = setup(conn, server)
    run(store, channels, Mock())
    assert len(server.posted) == 1 and row(conn, reply_uuid)[0] == "POSTED"


def test_retry_posts_again_and_skip_drops_it(conn):
    server = YouTube(video="other")
    store, reply_uuid, channels, _ = failed(conn, server)
    assert not store.resolve_failed(reply_uuid, 1, True)  # another message
    assert store.resolve_failed(reply_uuid, 88, True)
    server.threads[THREAD]["videoId"] = "def"
    run(store, channels, Mock())
    assert len(server.posted) == 1 and row(conn, reply_uuid)[0] == "POSTED"

    server = YouTube(video="other")
    store, reply_uuid, channels, _ = failed(conn, server)
    assert store.resolve_failed(reply_uuid, 88, False)
    assert not store.resolve_failed(reply_uuid, 88, True)
    run(store, channels, Mock())
    assert server.posted == [] and row(conn, reply_uuid)[0] == "SKIPPED"


def test_interrupted_post_is_not_repeated(conn):
    # A run posted the reply and stopped before saving it: the thread shows the answer.
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    with conn.transaction():
        conn.execute(
            "UPDATE project_replies SET state = 'POSTING' WHERE reply_uuid = %s",
            (reply_uuid,),
        )
    server.threads[THREAD]["replies"] = [
        {
            "authorChannelId": {"value": OWN},
            "publishedAt": (NOW + timedelta(seconds=5)).isoformat(),
        }
    ]
    run(store, channels, Mock())
    assert server.posted == [] and row(conn, reply_uuid)[0] == "FAILED"


def test_twenty_first_reply_of_a_day_waits(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    with conn.transaction():
        target_item = conn.execute(
            "SELECT target_item FROM project_replies WHERE reply_uuid = %s",
            (reply_uuid,),
        ).fetchone()[0]
        for n in range(DAILY_REPLIES):
            conn.execute(
                """
                INSERT INTO project_replies (reply_uuid, project, id, tag, target,
                    target_item, comment, approval, release_at, reply, assets, channels,
                    state, fingerprint, channel, video, reply_id, posted_at)
                VALUES (gen_random_uuid(), 'example', %s, %s, 't', %s, %s, 'auto', %s,
                    'x', '{}', ARRAY['youtube'], %s, 'f', 'youtube', 'abc', %s, %s)
                """,
                (
                    f"old-{n}",
                    f"reply/old-{n}",
                    target_item,
                    THREAD,
                    NOW,
                    "DELETED" if n == 0 else "POSTED",
                    f"{THREAD}.Old{n:08d}",
                    NOW - timedelta(hours=1),
                ),
            )
    run(store, channels, Mock())
    assert server.requests == [] and row(conn, reply_uuid)[0] == "APPROVED"
    # The next Berlin day (01:00 Berlin = 00:00 UTC) the reply goes out.
    run(store, channels, Mock(), now=NOW.replace(hour=23, minute=30))
    assert len(server.posted) == 1 and row(conn, reply_uuid)[0] == "POSTED"


def test_quota_holds_the_reply(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    channels["youtube"]._quota.exceeded = True
    run(store, channels, Mock())
    assert server.requests == [] and row(conn, reply_uuid)[0] == "APPROVED"


def test_missing_token_or_disabled_project_holds_the_reply(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    run(store, channels, Mock(), token=None)
    disabled = Projects((replace(PROJECT, enabled=False),), (ACCOUNT,))
    run(store, channels, Mock(), projects=disabled)
    assert server.requests == [] and row(conn, reply_uuid)[0] == "APPROVED"


def test_delete_removes_only_a_reply_postpilot_posted(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    notifier = Mock()
    notifier.send_reply_result.return_value = 77
    run(store, channels, notifier)
    reply_id = row(conn, reply_uuid)[3]
    assert not store.request_delete(reply_uuid, 1)  # another message
    assert store.request_delete(reply_uuid, 77)
    assert not store.request_delete(reply_uuid, 77)  # already queued
    run(store, channels, notifier)
    assert server.deleted == [reply_id]
    assert row(conn, reply_uuid)[0] == "DELETED"
    text, _, buttons = notifier.send_reply_result.call_args.args
    assert "deleted" in text and buttons is None
    # A failed or skipped reply has nothing on YouTube to delete.
    _, other_uuid, _, _ = failed(conn, YouTube(video="other"))
    assert not store.request_delete(other_uuid, 88)


def test_failed_delete_keeps_the_reply_and_offers_delete_again(conn):
    server = YouTube()
    store, reply_uuid, channels = setup(conn, server)
    notifier = Mock()
    notifier.send_reply_result.side_effect = [77, 78]
    run(store, channels, notifier)
    assert store.request_delete(reply_uuid, 77)

    def forbidden(request):
        if request.method == "DELETE":
            return httpx.Response(
                403, json={"error": {"errors": [{"reason": "forbidden"}]}}
            )
        return server(request)

    client = httpx.Client(transport=httpx.MockTransport(forbidden))
    channels = {
        "youtube": YouTubeChannel(client),
        ACCOUNT.name: YouTubeChannel(client, account=ACCOUNT),
    }
    run(store, channels, notifier)
    state, *_, error, message = row(conn, reply_uuid)
    assert (state, message) == ("POSTED", 78) and "rejected" in error
    assert notifier.send_reply_result.call_args.args[2] == "posted"
    assert store.request_delete(reply_uuid, 78)

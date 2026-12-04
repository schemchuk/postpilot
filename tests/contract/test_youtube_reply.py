"""ADR 030 decisions 2, 3, 5 (T36b): comment threads and replies on recorded YouTube answers."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from postpilot.channels.base import ChannelError, ChannelHeld, UncertainPublication
from postpilot.channels.youtube import YouTubeChannel, YouTubeQuota

THREAD = "UgzDE2tasfmrYLyNkGt4AaABAg"
REPLY = f"{THREAD}.AbCdEfGhIj1"
SINCE = datetime(2026, 12, 4, 12, tzinfo=UTC)


def channel(handler, quota=None):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return YouTubeChannel(client, quota=quota or YouTubeQuota())


def thread_answer(**snippet):
    return {
        "items": [
            {
                "id": THREAD,
                "snippet": {
                    "videoId": "abc",
                    "channelId": "UCown",
                    "totalReplyCount": 2,
                    "topLevelComment": {
                        "snippet": {"authorDisplayName": "@v", "textDisplay": "Hi?"}
                    },
                }
                | snippet,
            }
        ]
    }


def test_read_thread():
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(200, json=thread_answer())

    thread = channel(handle).read_thread(THREAD, "token")
    assert (thread.video_id, thread.channel_id, thread.author, thread.text) == (
        "abc",
        "UCown",
        "@v",
        "Hi?",
    )
    assert thread.reply_count == 2
    (request,) = seen
    assert request.url.path == "/youtube/v3/commentThreads"
    assert request.url.params["id"] == THREAD
    assert request.headers["Authorization"] == "Bearer token"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"items": []}),
        httpx.Response(
            404, json={"error": {"errors": [{"reason": "commentThreadNotFound"}]}}
        ),
    ],
    ids=["empty", "404"],
)
def test_deleted_comment(response):
    with pytest.raises(ChannelError, match="Comment not found"):
        channel(lambda _: response).read_thread(THREAD, "token")


def test_bad_ids_are_refused_before_any_request():
    def handle(request):
        raise AssertionError("no request")

    youtube = channel(handle)
    with pytest.raises(ChannelError, match="comment ID"):
        youtube.read_thread("a/b", "token")
    with pytest.raises(ChannelError, match="comment ID"):
        youtube.post_reply(REPLY, "x", "token")  # a reply's ID, not a thread's
    with pytest.raises(ChannelError, match="reply ID"):
        youtube.delete_reply(THREAD, "token")  # a thread, never deleted


def replies_answer(*replies, page=None):
    body = {
        "items": [
            {"snippet": {"authorChannelId": {"value": a}, "publishedAt": t}}
            for a, t in replies
        ]
    }
    if page:
        body["nextPageToken"] = page
    return body


@pytest.mark.parametrize(
    ("replies", "answered"),
    [
        ((("UCother", "2026-12-04T13:00:00Z"),), False),
        ((("UCown", "2026-12-04T11:59:59Z"),), False),
        ((("UCown", "2026-12-04T12:00:00Z"),), True),
    ],
)
def test_answered_since(replies, answered):
    def handle(request):
        assert request.url.params["parentId"] == THREAD
        return httpx.Response(200, json=replies_answer(*replies))

    assert channel(handle).answered_since(THREAD, "UCown", SINCE, "t") is answered


def test_answered_since_reads_every_page():
    pages = {
        None: replies_answer(("UCother", "2026-12-04T13:00:00Z"), page="p2"),
        "p2": replies_answer(("UCown", "2026-12-04T13:00:00Z")),
    }

    def handle(request):
        return httpx.Response(200, json=pages[request.url.params.get("pageToken")])

    assert channel(handle).answered_since(THREAD, "UCown", SINCE, "t")


def test_post_reply_sends_the_text_as_written():
    text = "Дякую! <3 https://example.com\n\nДо зустрічі."
    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(200, json={"id": REPLY})

    assert channel(handle).post_reply(THREAD, text, "token") == REPLY
    (request,) = sent
    assert request.method == "POST" and request.url.path == "/youtube/v3/comments"
    assert dict(request.url.params) == {"part": "snippet"}
    assert json.loads(request.content) == {
        "snippet": {"parentId": THREAD, "textOriginal": text}
    }


def test_post_without_an_id_is_uncertain():
    with pytest.raises(UncertainPublication):
        channel(lambda _: httpx.Response(200, json={})).post_reply(THREAD, "x", "t")


@pytest.mark.parametrize(
    ("reason", "error"),
    [
        ("insufficientPermissions", "force-ssl"),
        ("commentsDisabled", "disabled"),
    ],
)
def test_post_errors(reason, error):
    response = httpx.Response(403, json={"error": {"errors": [{"reason": reason}]}})
    with pytest.raises(ChannelError, match=error):
        channel(lambda _: response).post_reply(THREAD, "x", "t")


def test_quota_holds_before_and_after_a_request():
    quota = YouTubeQuota()
    response = httpx.Response(
        403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}}
    )
    with pytest.raises(ChannelHeld):
        channel(lambda _: response, quota).post_reply(THREAD, "x", "t")
    assert quota.exceeded
    with pytest.raises(ChannelHeld):
        channel(lambda _: response, quota).read_thread(THREAD, "t")


@pytest.mark.parametrize("status", [204, 404])
def test_delete_reply(status):
    sent = []

    def handle(request):
        sent.append(request)
        return httpx.Response(status)

    channel(handle).delete_reply(REPLY, "token")
    (request,) = sent
    assert request.method == "DELETE" and request.url.params["id"] == REPLY

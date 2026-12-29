"""T49: a TikTok account posted by Buffer (ADR 031)."""

import json
from base64 import b64decode
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import httpx
import pytest

from postpilot.channels.base import (
    ChannelError,
    ChannelHeld,
    ChannelSkipped,
    UncertainPublication,
)
from postpilot.channels.buffer_tiktok import BufferTikTokChannel
from postpilot.projects import Account
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL
from postpilot.video.reel import ReelVideo

NOW = datetime(2026, 12, 29, 17, tzinfo=UTC)
LABEL = "Відео створено ШІ / AI-generated video"
ACCOUNT = Account("tiktok-plitkivtsi", "tiktok", "@plitkivtsi", ai_label=LABEL)
LINK = "https://www.tiktok.com/@plitkivtsi/video/7"
VIDEO = b"video bytes"
CAPTION = "Бочка на дієті"
REEL = ReelVideo(VIDEO, f"{CAPTION}\n\n{AI_VIDEO_CAPTION_LABEL}", 20, True)
CONNECTED = {
    "organizationId": "org",
    "service": "tiktok",
    "isDisconnected": False,
    "isLocked": False,
}


class Buffer:
    """Buffer's two hosts; keeps the posts it created, like the real one."""

    def __init__(self, *, channel=None, create=None, statuses=("sent",), link=LINK):
        self.channel = CONNECTED | (channel or {})
        self.create = create
        self.statuses = list(statuses)
        self.link = link
        self.uploads: list[httpx.Request] = []
        self.created: list[dict] = []
        self.posts: list[dict] = []
        self.lookups: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer key"
        if request.url.host == "uploads.buffer.com":
            self.uploads.append(request)
            asset = f"asset{len(self.uploads)}"
            return httpx.Response(201, json={"id": asset, "status": "ready"})
        assert str(request.url) == "https://api.buffer.com"
        body = json.loads(request.content)
        query, variables = body["query"], body["variables"]
        if query.startswith("query Channel"):
            assert variables == {"id": "channel"}
            return self.data(channel=self.channel)
        if query.startswith("query Posts"):
            self.lookups.append(variables["input"])
            return self.data(posts={"edges": [{"node": post} for post in self.posts]})
        if query.startswith("query Post("):
            status = self.statuses.pop(0) if len(self.statuses) > 1 else None
            return self.data(
                post={"status": status or self.statuses[0], "externalLink": self.link}
            )
        assert query.startswith("mutation CreatePost")
        self.created.append(variables["input"])
        if self.create is not None:
            answer = self.create(self, variables["input"])
            if answer is not None:
                return answer
        return self.store(variables["input"])

    def store(self, body) -> httpx.Response:
        post = f"post{len(self.posts) + 1}"
        asset = body["assets"][0]["video"]["id"]
        self.posts.append({"id": post, "assets": [{"id": asset}]})
        return self.data(
            createPost={"__typename": "PostActionSuccess", "post": {"id": post}}
        )

    @staticmethod
    def data(**data) -> httpx.Response:
        return httpx.Response(200, json={"data": data})


class Row:
    """The publication row: the saved ref survives between runs."""

    def __init__(self, ref: str | None = None) -> None:
        self.ref = ref
        self.history: list[str] = []

    def save(self, ref: str) -> None:
        self.ref = ref
        self.history.append(ref)


def run(buffer, row, reel=REEL, *, now=NOW, claimed_at=NOW, sleep=None):
    channel = BufferTikTokChannel(
        httpx.Client(transport=httpx.MockTransport(buffer)),
        ACCOUNT,
        "channel",
        sleep=sleep or Mock(),
        clock=lambda: now,
    )
    return channel.publish_with_ref(
        reel, "key", row.ref, row.save, claimed_at=claimed_at
    )


def refusal(kind):
    return lambda *_: Buffer.data(createPost={"__typename": kind, "message": "private"})


def test_uploads_posts_and_returns_the_public_link():
    buffer, row, sleep = Buffer(statuses=["sending", "sent"]), Row(), Mock()

    assert run(buffer, row, sleep=sleep) == LINK

    (upload,) = buffer.uploads
    assert upload.content == VIDEO
    assert upload.headers["Upload-Length"] == str(len(VIDEO))
    assert upload.headers["Tus-Resumable"] == "1.0.0"
    metadata = dict(
        pair.split(" ") for pair in upload.headers["Upload-Metadata"].split(",")
    )
    assert {key: b64decode(value).decode() for key, value in metadata.items()} == {
        "filename": "video.mp4",
        "organizationId": "org",
    }
    assert buffer.created == [
        {
            "channelId": "channel",
            "schedulingType": "automatic",
            "mode": "shareNow",
            "assets": [{"video": {"id": "asset1", "metadata": {"thumbnailOffset": 0}}}],
            "metadata": {"tiktok": {"isAiGenerated": True}},
            "text": f"{CAPTION}\n\n{LABEL}",
        }
    ]
    assert row.history == ["buffer-asset:asset1", "buffer:post1"]
    assert buffer.lookups == []
    sleep.assert_called_once()


def test_own_video_without_description_has_no_text_and_no_ai_flag():
    buffer = Buffer()
    run(buffer, Row(), ReelVideo(VIDEO, "", 20, False))
    assert "text" not in buffer.created[0]
    assert buffer.created[0]["metadata"] == {"tiktok": {"isAiGenerated": False}}


def test_keeps_the_link_buffer_writes_without_www():
    link = "https://tiktok.com/@plitkivtsi/video/7"

    assert run(Buffer(link=link), Row()) == LINK


@pytest.mark.parametrize(
    "link", [None, "https://example.test/7", "https://tiktok.com.example.test/7", 7]
)
def test_sent_without_a_tiktok_link_keeps_the_buffer_id(link):
    assert run(Buffer(link=link), Row()) == "buffer:post1"


def test_permalink_is_the_link_or_empty():
    channel = BufferTikTokChannel(Mock(), ACCOUNT, "channel")
    assert channel.permalink(LINK) == LINK
    assert channel.permalink("buffer:post1") == ""


def test_lost_answer_finds_the_post_and_never_posts_twice():
    def lose_answer(buffer, body):
        buffer.store(body)
        raise httpx.ReadTimeout("private")

    buffer, row = Buffer(create=lose_answer), Row()
    with pytest.raises(UncertainPublication, match="Buffer is unreachable"):
        run(buffer, row)
    assert row.ref == "buffer-asset:asset1"

    assert run(buffer, row, now=NOW + timedelta(hours=1)) == LINK
    assert len(buffer.uploads) == len(buffer.created) == 1
    assert buffer.lookups == [
        {
            "organizationId": "org",
            "filter": {
                "channelIds": ["channel"],
                "createdAt": {"start": "2026-12-29T16:00:00+00:00"},
            },
        }
    ]
    assert row.ref == "buffer:post1"


def test_unreadable_answer_fails_but_a_retry_still_looks_first():
    def garble(buffer, body):
        buffer.store(body)
        return httpx.Response(200, text="<html>")

    buffer, row = Buffer(create=garble), Row()
    with pytest.raises(ChannelError):
        run(buffer, row)
    assert run(buffer, row) == LINK
    assert len(buffer.created) == 1


def test_post_that_never_arrived_is_created_from_the_same_upload():
    buffer, row = Buffer(), Row("buffer-asset:asset9")
    buffer.posts.append({"id": "other", "assets": [{"id": "asset8"}, {"id": None}]})
    assert run(buffer, row) == LINK
    assert buffer.uploads == []
    assert buffer.created[0]["assets"][0]["video"]["id"] == "asset9"


def test_unconfirmed_post_fails_after_a_day_and_retry_uploads_afresh():
    buffer, row = Buffer(), Row("buffer-asset:asset9")
    late = NOW + timedelta(hours=25)
    with pytest.raises(ChannelError, match="within 24 h; Retry"):
        run(buffer, row, now=late)
    assert buffer.created == []
    assert run(buffer, row, now=late) == LINK
    assert len(buffer.uploads) == 1


@pytest.mark.parametrize(
    "kind", ["UnexpectedError", "RestProxyError", "LimitReachedError"]
)
def test_unclear_answers_wait_for_the_next_run(kind):
    row = Row()
    with pytest.raises(UncertainPublication, match=kind):
        run(Buffer(create=refusal(kind)), row)
    assert row.ref == "buffer-asset:asset1"


def test_refusal_fails_without_the_message_and_retry_starts_afresh():
    buffer, row = Buffer(create=refusal("InvalidInputError")), Row()
    with pytest.raises(ChannelError, match="InvalidInputError") as error:
        run(buffer, row)
    assert "private" not in str(error.value)
    assert not isinstance(error.value, UncertainPublication)
    buffer.create = None
    assert run(buffer, row) == LINK
    assert len(buffer.uploads) == 2


def test_known_post_is_only_checked_again():
    buffer, row = Buffer(statuses=["sending"]), Row("buffer:post1")
    assert run(buffer, row) is None
    assert buffer.uploads == buffer.created == []
    with pytest.raises(ChannelError, match="still publishing"):
        run(buffer, row, now=NOW + timedelta(hours=2))
    assert row.ref == "buffer:post1"
    buffer.statuses = ["sent"]
    assert run(buffer, row, now=NOW + timedelta(hours=2)) == LINK


def test_failed_post_is_sent_again_only_by_his_retry():
    buffer, row = Buffer(statuses=["error"]), Row()
    with pytest.raises(ChannelError, match="look at TikTok first"):
        run(buffer, row)
    assert len(buffer.created) == 1
    buffer.statuses = ["sent"]
    assert run(buffer, row) == LINK
    assert len(buffer.created) == 2


def test_inbox_draft_from_before_the_switch_is_not_posted_again():
    buffer = Buffer()
    with pytest.raises(ChannelError, match="inbox draft"):
        run(buffer, Row("v_inbox_file~v2.1"))
    assert buffer.uploads == buffer.created == []


def test_upload_that_tiktok_never_finished_starts_afresh():
    assert run(Buffer(), Row("tiktok-upload-stuck")) == LINK


@pytest.mark.parametrize(
    ("channel", "message"),
    [
        ({"service": "instagram"}, "not a TikTok channel"),
        ({"isDisconnected": True}, "reconnect it"),
        ({"isLocked": True}, "reconnect it"),
    ],
)
def test_unusable_channel_fails_before_the_upload(channel, message):
    buffer = Buffer(channel=channel)
    with pytest.raises(ChannelError, match=message):
        run(buffer, Row())
    assert buffer.uploads == []


@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        (httpx.Response(401), ChannelError, "make a new key"),
        (
            httpx.Response(
                200, json={"errors": [{"extensions": {"code": "UNAUTHORIZED"}}]}
            ),
            ChannelError,
            "make a new key",
        ),
        (httpx.Response(429), UncertainPublication, "HTTP 429"),
        (httpx.Response(503), UncertainPublication, "HTTP 503"),
        (
            httpx.Response(
                200, json={"errors": [{"extensions": {"code": "UNEXPECTED"}}]}
            ),
            UncertainPublication,
            "UNEXPECTED",
        ),
        (
            httpx.Response(
                200, json={"errors": [{"message": "x", "extensions": {"code": "a b"}}]}
            ),
            ChannelError,
            r"\(HTTP 200, -\)",
        ),
    ],
)
def test_api_errors(answer, error, message):
    with pytest.raises(error, match=message) as caught:
        run(lambda _: answer, Row())
    assert isinstance(caught.value, UncertainPublication) == (
        error is UncertainPublication
    )


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(403), "assets:write"),
        (httpx.Response(415), "HTTP 415"),
        (httpx.Response(201, json={"id": "a", "status": "failed"}), "HTTP 201"),
        (httpx.Response(201, json={"id": "a b", "status": "ready"}), "malformed ID"),
    ],
)
def test_upload_errors(answer, message):
    buffer = Buffer()
    row = Row()

    def route(request):
        return answer if request.url.host == "uploads.buffer.com" else buffer(request)

    with pytest.raises(ChannelError, match=message):
        run(route, row)
    assert buffer.created == [] and row.ref is None


def test_long_caption_is_skipped_and_emoji_count_twice():
    fits = "😀" * 1100
    assert run(Buffer(), Row(), ReelVideo(VIDEO, fits, 20, False)) == LINK
    buffer = Buffer()
    with pytest.raises(ChannelSkipped, match="2200-character"):
        run(buffer, Row(), ReelVideo(VIDEO, fits + "a", 20, False))
    assert buffer.uploads == []


def test_one_item_per_run():
    buffer = Buffer()
    channel = BufferTikTokChannel(
        httpx.Client(transport=httpx.MockTransport(buffer)),
        ACCOUNT,
        "channel",
        sleep=Mock(),
        clock=lambda: NOW,
    )

    def publish(ref):
        return channel.publish_with_ref(REEL, "key", ref, Mock(), claimed_at=NOW)

    assert publish(None) == LINK
    with pytest.raises(ChannelHeld):
        publish(None)
    assert publish("buffer:post1") is None
    assert len(buffer.created) == 1


def test_only_a_tiktok_account():
    with pytest.raises(ValueError, match="not a TikTok account"):
        BufferTikTokChannel(Mock(), Account("youtube", "youtube"), "channel")

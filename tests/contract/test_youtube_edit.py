"""ADR 029 decisions 4, 6 (T35b): editing a published video on recorded YouTube answers."""

import json

import httpx
import pytest

from postpilot.channels.base import ChannelError, ChannelHeld, UncertainPublication
from postpilot.channels.youtube import (
    Snippet,
    VideoGone,
    YouTubeChannel,
    YouTubeQuota,
)
from postpilot.projects import Account
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL

PNG = b"\x89PNG\r\n\x1a\ncover"
OLD = {
    "title": "Alter Titel",
    "description": "Alte Beschreibung.\n\n" + AI_VIDEO_CAPTION_LABEL,
    "categoryId": "22",
    "tags": ["bienen"],
    "defaultLanguage": "de",
    "channelId": "UC123",
    "thumbnails": {"default": {"url": "https://i.ytimg.com/vi/abc/default.jpg"}},
}
LABEL = "Відео створено ШІ / AI-generated video"
ACCOUNT = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi", ai_label=LABEL)


def answer(status, reason=None, items=None):
    if reason is not None:
        body = {"error": {"code": status, "errors": [{"reason": reason}]}}
        return httpx.Response(status, json=body)
    return httpx.Response(status, json={"items": items} if items is not None else {})


class YouTube:
    """Records requests; answers videos.list with OLD unless told otherwise."""

    def __init__(self, *, listed=None, update=None, thumbnail=None):
        self.listed = [{"id": "abc", "snippet": OLD}] if listed is None else listed
        self.update = update or httpx.Response(200, json={"id": "abc"})
        self.thumbnail = thumbnail or httpx.Response(200, json={})
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        assert request.headers["Authorization"] == "Bearer token"
        if request.method == "GET":
            return (
                self.listed
                if isinstance(self.listed, httpx.Response)
                else answer(200, items=self.listed)
            )
        if request.method == "PUT":
            return self.update
        return self.thumbnail

    def calls(self):
        return [(r.method, r.url.path, dict(r.url.params)) for r in self.requests]


def apply(server, account=None, quota=None, kept=None, **changes):
    values = {"title": None, "description": None, "ai": True, "cover": None} | changes
    with httpx.Client(transport=httpx.MockTransport(server)) as client:
        options = {"account": account} if account is not None else {}
        channel = YouTubeChannel(client, quota=quota, **options)
        return channel.apply_edit(
            "abc",
            "token",
            keep_old=(kept if kept is not None else []).append,
            **values,
        )


@pytest.mark.parametrize(
    ("account", "ai", "label"),
    [
        (None, True, AI_VIDEO_CAPTION_LABEL),
        (None, False, None),
        (ACCOUNT, True, LABEL),
        (ACCOUNT, False, None),
    ],
)
def test_update_sends_only_the_snippet_with_the_label_line(account, ai, label):
    server = YouTube()
    kept = []
    new = apply(
        server,
        account=account,
        kept=kept,
        title="<Neu>",
        description="Neue Beschreibung.",
        ai=ai,
    )
    assert server.calls() == [
        ("GET", "/youtube/v3/videos", {"part": "snippet", "id": "abc"}),
        ("PUT", "/youtube/v3/videos", {"part": "snippet"}),
    ]
    body = json.loads(server.requests[1].content)
    # ADR 029 decision 4: no status part, so containsSyntheticMedia is never touched.
    assert body.keys() == {"id", "snippet"}
    description = "Neue Beschreibung." + (f"\n\n{label}" if label else "")
    assert body == {
        "id": "abc",
        "snippet": {
            "title": "‹Neu›",
            "description": description,
            "categoryId": "22",
            "tags": ["bienen"],
            "defaultLanguage": "de",
        },
    }
    assert kept == [Snippet(OLD["title"], OLD["description"])]
    assert new == Snippet("‹Neu›", description)


def test_title_only_keeps_the_description_as_it_is():
    server = YouTube()
    new = apply(server, title="Neu")
    snippet = json.loads(server.requests[1].content)["snippet"]
    assert snippet["description"] == OLD["description"]
    assert snippet["description"].count(AI_VIDEO_CAPTION_LABEL) == 1
    assert new == Snippet("Neu", OLD["description"])


def test_cover_only_sets_the_thumbnail_without_an_update():
    server = YouTube()
    new = apply(server, cover=PNG)
    assert server.calls() == [
        ("GET", "/youtube/v3/videos", {"part": "snippet", "id": "abc"}),
        (
            "POST",
            "/upload/youtube/v3/thumbnails/set",
            {"videoId": "abc", "uploadType": "media"},
        ),
    ]
    assert server.requests[1].content == PNG
    assert server.requests[1].headers["Content-Type"] == "image/png"
    assert new == Snippet(OLD["title"], OLD["description"])


def test_deleted_video_is_gone_before_anything_is_kept():
    kept = []
    with pytest.raises(VideoGone, match="not found"):
        apply(YouTube(listed=[]), kept=kept, title="Neu")
    assert kept == []


def test_video_deleted_between_read_and_update_is_gone():
    server = YouTube(update=answer(404, "videoNotFound"))
    with pytest.raises(VideoGone):
        apply(server, title="Neu")


@pytest.mark.parametrize(
    "reason", ["insufficientPermissions", "ACCESS_TOKEN_SCOPE_INSUFFICIENT"]
)
def test_missing_force_ssl_scope_gives_a_clear_error(reason):
    server = YouTube(listed=answer(403, reason))
    with pytest.raises(ChannelError, match=r"youtube\.force-ssl.*\(runbook\)"):
        apply(server, title="Neu")


def test_other_rejection_is_a_channel_error():
    server = YouTube(thumbnail=answer(403, "forbidden"))
    with pytest.raises(ChannelError, match="HTTP 403"):
        apply(server, cover=PNG)


def test_quota_holds_this_and_later_edits():
    quota = YouTubeQuota()
    server = YouTube(update=answer(403, "quotaExceeded"))
    with pytest.raises(ChannelHeld):
        apply(server, quota=quota, title="Neu")
    assert quota.exceeded
    later = YouTube()
    with pytest.raises(ChannelHeld):
        apply(later, quota=quota, title="Neu")
    assert later.requests == []


def test_server_error_is_uncertain():
    with pytest.raises(UncertainPublication):
        apply(YouTube(update=httpx.Response(503)), title="Neu")


def test_unchanged_values_send_no_update():
    server = YouTube()
    apply(server, title=OLD["title"])
    assert [method for method, *_ in server.calls()] == ["GET"]


def test_description_over_5000_bytes_is_refused_before_the_update():
    server = YouTube()
    with pytest.raises(ChannelError, match="5000"):
        apply(server, description="ä" * 2500)
    assert [method for method, *_ in server.calls()] == ["GET"]

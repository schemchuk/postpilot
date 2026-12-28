"""ADR 030 decisions 1, 2, 4, 6: reply releases at intake (T36a)."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from postpilot.notify.telegram import Notifier, TelegramApi
from postpilot.projects import Project, Projects
from postpilot.sources.project_release import parse_manifest, scan_projects
from postpilot.sources.project_reply import read_reply
from postpilot.sources.release_assets import ProjectRelease, Rejected
from postpilot.store.project_edits import EditTarget

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
TAG = "reply/005-c1"
COMMENT = "UgzDE2tasfmrYLyNkGt4AaABAg"
PROJECT = Project(
    "example", "owner/repo", ("reel", "reply"), ("youtube", "threads"), "auto"
)
MANIFEST = {
    "v": 2,
    "kind": "reply",
    "id": "005-c1",
    "release_at": NOW.isoformat(),
    "ai": False,
    "target": "reel/005",
    "comment": COMMENT,
}
TARGET = EditTarget(uuid4(), True, {"youtube": "abc_123"})
REPLY = "Дякую, друже! <3\nБджоли вже сплять."


def files(manifest=None, **assets):
    content = {
        "manifest.json": json.dumps(
            MANIFEST if manifest is None else manifest
        ).encode(),
        "reply.txt": f"\n{REPLY}  \n".encode(),
    }
    content.update(assets)
    return {name: data for name, data in content.items() if data is not None}


def metadata(content):
    return [
        {
            "name": name,
            "size": len(data),
            "id": index,
            "updated_at": NOW.isoformat(),
            "browser_download_url": f"https://github.com/owner/repo/releases/download/{TAG}/{name}",
        }
        for index, (name, data) in enumerate(content.items(), start=1)
    ]


def serve(content):
    def handle(request):
        return httpx.Response(200, content=content[request.url.path.split("/")[-1]])

    return handle


def store(target=TARGET):
    replies = Mock()
    replies.target.return_value = target
    return replies


def read(content, project=PROJECT, replies=None):
    replies = replies or store()
    with httpx.Client(transport=httpx.MockTransport(serve(content))) as client:
        release = ProjectRelease(client, project.repo, TAG, assets=metadata(content))
        data, _, reply_id = parse_manifest(release, project)
        return read_reply(release, project, data, reply_id, NOW, "fingerprint", replies)


def test_valid_reply_is_read_as_written():
    reply = read(files())
    assert (reply.reply, reply.comment, reply.target) == (REPLY, COMMENT, "005")
    assert reply.target_item == TARGET.item_id
    assert reply.channels == ("youtube",)
    assert reply.approval == "auto" and reply.tag == TAG
    assert set(reply.assets) == {"reply.txt"}


def test_ai_flag_does_not_add_a_label():
    # ADR 030 decision 2: the reply is his speech; no AI label line, whatever `ai` says.
    assert read(files(MANIFEST | {"ai": True})).reply == REPLY


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"target": "reel/Bad"}, "target must be the tag of a reel"),
        ({"target": "edit/005"}, "target must be the tag of a reel"),
        ({"target": None}, "target must be the tag of a reel"),
        ({"comment": "abc"}, "id of a top-level YouTube comment"),
        ({"comment": f"{COMMENT}.AbCdEfGhIjK"}, "id of a top-level YouTube comment"),
        ({"comment": "Ug x/../y-1234567"}, "id of a top-level YouTube comment"),
        ({"comment": 12345678901}, "id of a top-level YouTube comment"),
        ({"ai": "no"}, "ai must be a boolean"),
        ({"extra": 1}, "unknown: ['extra']"),
        ({"title": "x"}, "unknown: ['title']"),
        ({"v": 1}, "integer 2"),
        ({"kind": "edit"}, "tag prefix"),
        ({"id": "005-c2"}, "tag suffix"),
        ({"release_at": "2026-12-04T12:00:00"}, "explicit offset"),
    ],
)
def test_manifest_rejections(change, error):
    with pytest.raises(Rejected, match=error.replace("[", r"\[").replace("]", r"\]")):
        read(files(MANIFEST | change))


@pytest.mark.parametrize("key", ["target", "comment"])
def test_target_and_comment_are_required(key):
    manifest = {k: value for k, value in MANIFEST.items() if k != key}
    with pytest.raises(Rejected, match=f"missing: \\['{key}'\\]"):
        read(files(manifest))


def test_unknown_target_or_target_of_another_project():
    # The store looks the reel up by (project, id): another project's reel is not found.
    with pytest.raises(Rejected, match="is not a reel of project example"):
        read(files(), replies=store(None))


@pytest.mark.parametrize(
    "videos", [{}, {"youtube-other": "abc"}], ids=["unpublished", "other-channel"]
)
def test_target_without_youtube_video_on_project_channels(videos):
    with pytest.raises(Rejected, match="no published YouTube video"):
        read(files(), replies=store(replace(TARGET, videos=videos)))


def test_reply_kind_must_be_allowed_for_the_project():
    with pytest.raises(Rejected, match="kind reply is not allowed"):
        read(files(), project=replace(PROJECT, kinds=("reel", "edit")))


@pytest.mark.parametrize(
    ("assets", "error"),
    [
        ({"reply.txt": None}, "reply.txt is required"),
        ({"reply.txt": b" \n "}, "non-empty"),
        ({"reply.txt": b"\xff"}, "UTF-8"),
        ({"reply.txt": b"x" * 10_001}, "1-10000 characters"),
        ({"reply.txt": b"x" * 40_001}, "exceeds 40000 bytes"),
    ],
)
def test_reply_text_rejections(assets, error):
    with pytest.raises(Rejected, match=error):
        read(files(**assets))


def test_reply_limit_counts_characters_after_trimming():
    text = "ї" * 10_000
    assert read(files(**{"reply.txt": f"  {text}\n".encode()})).reply == text


def scan(project, content, save_status="new"):
    reply_uuid = uuid4()
    replies = Mock()
    replies.conn.transaction.side_effect = nullcontext
    replies.seen.return_value = False
    replies.target.return_value = TARGET
    replies.save.return_value = (
        save_status,
        reply_uuid if save_status != "refused" else None,
    )
    items = Mock()
    items.conn = replies.conn
    items.record_rejection.return_value = True

    def http(request):
        if request.url.host == "api.github.com":
            return httpx.Response(
                200,
                json=[
                    {
                        "tag_name": TAG,
                        "created_at": NOW.isoformat(),
                        "assets": metadata(content),
                    }
                ]
                if request.url.params["page"] == "1"
                else [],
            )
        return serve(content)(request)

    api = Mock(spec=TelegramApi)
    api.send_message.return_value = 31
    import postpilot.sources.project_release as source

    original = source.ProjectReplyStore
    source.ProjectReplyStore = lambda conn: replies
    try:
        with httpx.Client(transport=httpx.MockTransport(http)) as client:
            ok = scan_projects(
                Projects((project,)), client, items, Notifier(api, 7), NOW
            )
    finally:
        source.ProjectReplyStore = original
    return ok, replies, items, api, reply_uuid


def test_auto_reply_sends_a_notice_without_buttons():
    ok, replies, items, api, _ = scan(PROJECT, files())
    assert ok
    replies.save.assert_called_once()
    text, *rest = api.send_message.call_args.args[1:]
    assert (
        "Проєкт example reply/005-c1 · відповідь під reel/005 · Пт 04.12 13:00 за Берліном · новий"
        in text
    )
    assert f"Коментар: {COMMENT}" in text
    assert f"youtube: https://www.youtube.com/watch?v=abc_123&lc={COMMENT}" in text
    assert f"Відповідь (як написано, без позначки ШІ):\n{REPLY}\n" in text
    assert not rest or rest[0] is None
    items.save_item.assert_not_called()
    replies.set_preview_message.assert_not_called()


def test_tap_reply_sends_a_preview_with_reply_buttons():
    ok, replies, _, api, reply_uuid = scan(replace(PROJECT, approval="tap"), files())
    assert ok
    text, markup = api.send_message.call_args.args[1:]
    assert f"Коментар: {COMMENT}" in text and REPLY in text
    assert markup["inline_keyboard"] == [
        [
            {"text": "Схвалити", "callback_data": f"rapprove:{reply_uuid}"},
            {"text": "Відхилити", "callback_data": f"rreject:{reply_uuid}"},
        ]
    ]
    replies.set_preview_message.assert_called_once_with(reply_uuid, 31)


def test_unchanged_reply_sends_nothing():
    ok, _, _, api, _ = scan(PROJECT, files(), "unchanged")
    assert ok
    api.send_message.assert_not_called()


@pytest.mark.parametrize("status", ["refused", "rejected"])
def test_rejection_is_recorded_and_notified_once(status):
    content = files() if status == "refused" else files(**{"reply.txt": None})
    ok, _, items, api, _ = scan(
        PROJECT, content, status if status == "refused" else "new"
    )
    assert ok
    items.record_rejection.assert_called_once()
    assert api.send_message.call_count == 1
    message = api.send_message.call_args.args[1]
    assert message.startswith("Проєкт example reply/005-c1 відхилено:")


def test_seen_reply_is_not_read_again():
    import postpilot.sources.project_release as source

    replies = Mock()
    replies.seen.return_value = True
    original = source.ProjectReplyStore
    source.ProjectReplyStore = lambda conn: replies
    release = Mock(tag=TAG, metadata={})
    try:
        source._intake(
            release, PROJECT, Projects((PROJECT,)), Mock(), Mock(), NOW, None
        )
    finally:
        source.ProjectReplyStore = original
    replies.save.assert_not_called()
    release.download.assert_not_called()


def test_reply_tags_are_ignored_without_the_kind():
    ok, replies, _, api, _ = scan(replace(PROJECT, kinds=("reel", "edit")), files())
    assert ok
    replies.seen.assert_not_called()
    api.send_message.assert_not_called()

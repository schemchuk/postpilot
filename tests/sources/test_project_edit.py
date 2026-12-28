"""ADR 029 decisions 1-3, 5, 7: edit releases at intake (T35a)."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from postpilot.notify.telegram import Notifier, TelegramApi
from postpilot.projects import Account, Project, Projects
from postpilot.sources.project_edit import read_edit, youtube_description
from postpilot.sources.project_release import parse_manifest, scan_projects
from postpilot.sources.release_assets import ProjectRelease, Rejected
from postpilot.store.project_edits import EditTarget
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL

NOW = datetime(2026, 12, 4, 12, tzinfo=UTC)
TAG = "edit/005-1"
PNG = b"\x89PNG\r\n\x1a\n"
PROJECT = Project(
    "example", "owner/repo", ("reel", "edit"), ("youtube", "threads"), "auto"
)
PLITKIVTSI = Account(
    "youtube-plitkivtsi", "youtube", "@plitkivtsi", ai_label="Відео створено ШІ"
)
MANIFEST = {
    "v": 2,
    "kind": "edit",
    "id": "005-1",
    "release_at": NOW.isoformat(),
    "ai": True,
    "target": "reel/005",
}
TARGET = EditTarget(uuid4(), True, {"youtube": "abc_123"})


def files(manifest=None, **assets):
    content = {
        "manifest.json": json.dumps(
            MANIFEST if manifest is None else manifest
        ).encode(),
        "title.txt": b" Neuer Titel \n",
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
    edits = Mock()
    edits.target.return_value = target
    return edits


def read(content, project=PROJECT, edits=None, projects=None):
    edits = edits or store()
    with httpx.Client(transport=httpx.MockTransport(serve(content))) as client:
        release = ProjectRelease(client, project.repo, TAG, assets=metadata(content))
        data, _, edit_id = parse_manifest(release, project)
        return read_edit(
            release,
            project,
            projects or Projects((project,)),
            data,
            edit_id,
            NOW,
            "fingerprint",
            edits,
        )


def test_valid_edit_is_read():
    edit, cover = read(files(**{"description.txt": b"Neu.", "cover.png": PNG + b"x"}))
    assert (edit.title, edit.description, edit.target) == ("Neuer Titel", "Neu.", "005")
    assert edit.target_item == TARGET.item_id
    assert edit.channels == ("youtube",)
    assert edit.approval == "auto" and edit.tag == TAG
    assert set(edit.assets) == {"title.txt", "description.txt", "cover.png"}
    assert cover == PNG + b"x"


def test_missing_assets_stay_unchanged():
    edit, cover = read(files(**{"title.txt": None, "cover.png": PNG}))
    assert (edit.title, edit.description, cover) == (None, None, PNG)


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"target": "reel/Bad"}, "target must be the tag of a reel"),
        ({"target": "post/005"}, "target must be the tag of a reel"),
        ({"target": None}, "target must be the tag of a reel"),
        ({"ai": False}, "ai must match the target reel"),
        ({"ai": "yes"}, "ai must be a boolean"),
        ({"extra": 1}, "unknown: ['extra']"),
        ({"v": 1}, "integer 2"),
        ({"kind": "reel"}, "tag prefix"),
        ({"id": "005-2"}, "tag suffix"),
        ({"release_at": "2026-12-04T12:00:00"}, "explicit offset"),
    ],
)
def test_manifest_rejections(change, error):
    with pytest.raises(Rejected, match=error.replace("[", r"\[").replace("]", r"\]")):
        read(files(MANIFEST | change))


def test_target_key_is_required():
    manifest = {key: value for key, value in MANIFEST.items() if key != "target"}
    with pytest.raises(Rejected, match="missing: \\['target'\\]"):
        read(files(manifest))


def test_unknown_target_or_target_of_another_project():
    # The store looks the reel up by (project, id): another project's reel is not found.
    with pytest.raises(Rejected, match="is not a reel of project example"):
        read(files(), edits=store(None))


@pytest.mark.parametrize(
    "videos", [{}, {"youtube-other": "abc"}], ids=["unpublished", "other-channel"]
)
def test_target_without_youtube_video_on_project_channels(videos):
    with pytest.raises(Rejected, match="no published YouTube video"):
        read(files(), edits=store(replace(TARGET, videos=videos)))


def test_edit_kind_must_be_allowed_for_the_project():
    with pytest.raises(Rejected, match="kind edit is not allowed"):
        read(files(), project=replace(PROJECT, kinds=("reel",)))


@pytest.mark.parametrize(
    ("assets", "error"),
    [
        ({"title.txt": None}, "at least one of"),
        ({"title.txt": b"x" * 101}, "1-100 characters"),
        ({"title.txt": b"   "}, "non-empty"),
        ({"title.txt": b"\xff"}, "UTF-8"),
        ({"title.txt": b"x" * 401}, "exceeds 400 bytes"),
        ({"cover.png": b"GIF89a"}, "PNG signature"),
        ({"cover.png": PNG + b"x" * 2_097_145}, "2097152 bytes"),
        ({"description.txt": b"x" * 5001}, "exceeds 5000 bytes"),
        ({"description.txt": b"x" * 4980}, "including any AI label"),
    ],
)
def test_asset_rejections(assets, error):
    with pytest.raises(Rejected, match=error):
        read(files(**assets))


def test_description_limit_uses_each_accounts_label():
    project = replace(PROJECT, channels=("youtube-plitkivtsi",))
    projects = Projects((project,), (PLITKIVTSI,))
    edits = store(replace(TARGET, videos={"youtube-plitkivtsi": "v1"}))
    text = "x" * (5000 - len("\n\nВідео створено ШІ".encode()))
    edit, _ = read(
        files(**{"description.txt": text.encode()}), project, edits, projects
    )
    assert edit.channels == ("youtube-plitkivtsi",)
    with pytest.raises(Rejected, match="including any AI label"):
        read(
            files(**{"description.txt": (text + "x").encode()}),
            project,
            edits,
            projects,
        )


def test_youtube_description_keeps_the_label_and_escapes_angles():
    assert youtube_description("a <b>", True, None) == (
        f"a ‹b›\n\n{AI_VIDEO_CAPTION_LABEL}"
    )
    assert (
        youtube_description("a", True, "Відео створено ШІ") == "a\n\nВідео створено ШІ"
    )
    assert youtube_description("a", False, "label") == "a"


def scan(project, content, save_status="new"):
    edit_uuid = uuid4()
    edits = Mock()
    edits.conn.transaction.side_effect = nullcontext
    edits.seen.return_value = False
    edits.target.return_value = TARGET
    edits.save.return_value = (
        save_status,
        edit_uuid if save_status != "refused" else None,
    )
    items = Mock()
    items.conn = edits.conn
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

    original = source.ProjectEditStore
    source.ProjectEditStore = lambda conn: edits
    try:
        with httpx.Client(transport=httpx.MockTransport(http)) as client:
            ok = scan_projects(
                Projects((project,)), client, items, Notifier(api, 7), NOW
            )
    finally:
        source.ProjectEditStore = original
    return ok, edits, items, api, edit_uuid


def test_auto_edit_sends_a_notice_without_buttons():
    ok, edits, items, api, _ = scan(PROJECT, files(**{"cover.png": PNG}))
    assert ok
    edits.save.assert_called_once()
    api.send_photo.assert_called_once_with(7, PNG)
    text, *rest = api.send_message.call_args.args[1:]
    assert (
        "Проєкт example edit/005-1 · правка reel/005 · Пт 04.12 13:00 за Берліном · новий"
        in text
    )
    assert "youtube: https://www.youtube.com/shorts/abc_123" in text
    assert "Новий заголовок: Neuer Titel" in text and "Нова обкладинка: так" in text
    assert "Опис: без змін" in text
    assert not rest or rest[0] is None
    items.save_item.assert_not_called()
    edits.set_preview_message.assert_not_called()


def test_tap_edit_sends_a_preview_with_edit_buttons():
    ok, edits, _, api, edit_uuid = scan(replace(PROJECT, approval="tap"), files())
    assert ok
    markup = api.send_message.call_args.args[2]
    assert markup["inline_keyboard"] == [
        [
            {"text": "Схвалити", "callback_data": f"eapprove:{edit_uuid}"},
            {"text": "Відхилити", "callback_data": f"ereject:{edit_uuid}"},
        ]
    ]
    edits.set_preview_message.assert_called_once_with(edit_uuid, 31)


def test_unchanged_edit_sends_nothing():
    ok, _, _, api, _ = scan(PROJECT, files(), "unchanged")
    assert ok
    api.send_message.assert_not_called()


@pytest.mark.parametrize("status", ["refused", "rejected"])
def test_rejection_is_recorded_and_notified(status):
    content = files() if status == "refused" else files(**{"title.txt": None})
    ok, _, items, api, _ = scan(
        PROJECT, content, status if status == "refused" else "new"
    )
    assert ok
    items.record_rejection.assert_called_once()
    message = api.send_message.call_args.args[1]
    assert message.startswith("Проєкт example edit/005-1 відхилено:")


def test_edit_tags_are_ignored_without_the_kind():
    ok, edits, _, api, _ = scan(replace(PROJECT, kinds=("reel",)), files())
    assert ok
    edits.seen.assert_not_called()
    api.send_message.assert_not_called()

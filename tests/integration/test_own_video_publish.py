import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest
import test_store

from postpilot.channels.linkedin_video import LinkedInVideoChannel
from postpilot.config import (
    FacebookSettings,
    InstagramSettings,
    LinkedInSettings,
    Settings,
    ThreadsSettings,
    TikTokSettings,
    YouTubeSettings,
)
from postpilot.core.models import PublicationStatus
from postpilot.core.states import ItemState
from postpilot.jobs import tasks
from postpilot.store.own_videos import OwnVideoStore
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL


@pytest.fixture(autouse=True)
def disable_project_scan(monkeypatch):
    monkeypatch.setattr(tasks, "scan_projects", lambda *args, **kwargs: True)


pytestmark = test_store.pytestmark
database_schema = test_store.database_schema
conn = test_store.conn
repo = test_store.repo


@pytest.mark.parametrize("first", ["text", "reels"])
@pytest.mark.parametrize(
    "duration, described, ai_generated",
    [
        (30, True, False),
        (2, True, False),
        (91, True, False),
        (30, False, False),
        (30, False, True),
    ],
)
def test_own_video_jobs_share_targets_and_resume_saved_ref(
    repo, conn, monkeypatch, first, duration, described, ai_generated
):
    # The payload is not a real MP4; ffmpeg normalisation is covered elsewhere.
    monkeypatch.setattr(
        "postpilot.channels.own_video_reels._fit_video", lambda video, scale: video
    )
    item = repo.create_item("own_video")
    text = "Ein Satz. " + "Wort " * 550 if described else ""
    repo.add_variant(item.id, "ua", "Український текст." if described else "")
    repo.add_variant(item.id, "de", text)
    repo.transition(item.id, ItemState.AWAITING_APPROVAL)
    repo.transition(item.id, ItemState.APPROVED, approved_by=1)
    store = OwnVideoStore(conn)
    with conn.transaction():
        video_id = store.add(
            1,
            {
                "file_id": "file",
                "file_unique_id": str(uuid4()),
                "duration": duration,
                "width": 1080,
                "height": 1920,
            },
            ai_generated,
            "interview" if described else "",
        )
        store.finish(video_id, item.id)
    assert (video := store.get_by_item(item.id)).width == 1080
    assert video.height == 1920

    settings = Settings(
        "db",
        "bot",
        1,
        "key",
        linkedin=LinkedInSettings("id", "secret", "uri", ()),
        threads=ThreadsSettings("id", "secret", "uri"),
        facebook=FacebookSettings("fb"),
        instagram=InstagramSettings("ig"),
        youtube=YouTubeSettings("id", "secret"),
        tiktok=TikTokSettings("sandbox", "id", "secret", "uri"),
    )
    linkedin_validate = Mock()
    monkeypatch.setattr(LinkedInVideoChannel, "validate", linkedin_validate)
    monkeypatch.setattr(
        LinkedInVideoChannel, "publish_with_ref", lambda *args, **kwargs: "linkedin"
    )
    token = SimpleNamespace(
        access_token="token",
        refresh_token="refresh",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    monkeypatch.setattr(
        tasks, "TokenStore", Mock(**{"return_value.get.return_value": token})
    )
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(
        tasks,
        "TikTokTokenManager",
        Mock(**{"return_value.access_token.return_value": "tiktok-token"}),
    )
    alerts = Mock()
    drafts = Mock()
    monkeypatch.setattr(
        tasks,
        "Notifier",
        Mock(
            **{
                "return_value.send_alert": alerts,
                "return_value.send_tiktok_draft": drafts,
            }
        ),
    )
    tiktok_caption = (
        text if described else AI_VIDEO_CAPTION_LABEL if ai_generated else ""
    )
    reel_calls = []
    threads_calls = []

    def route(request):
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "youtube-token"})
        if request.url.host == "www.googleapis.com":
            assert duration == 30
            assert request.headers["authorization"] == "Bearer youtube-token"
            if request.method == "POST":
                snippet = json.loads(request.content)["snippet"]
                assert snippet["description"] == (
                    text
                    if described
                    else AI_VIDEO_CAPTION_LABEL
                    if ai_generated
                    else ""
                )
                return httpx.Response(
                    200,
                    headers={
                        "Location": str(
                            request.url.copy_merge_params({"upload_id": "test"})
                        )
                    },
                )
            with conn.transaction():
                assert conn.execute(
                    "SELECT remote_ref FROM video_publications WHERE item_id = %s AND channel = 'youtube'",
                    (item.id,),
                ).fetchone() == (str(request.url),)
            assert request.content == b"test"
            return httpx.Response(201, json={"id": "youtube-id"})
        if request.url.host == "open.tiktokapis.com":
            assert duration == 30
            assert request.headers["authorization"] == "Bearer tiktok-token"
            body = json.loads(request.content)
            if path.endswith("/init/"):
                assert body["source_info"]["source"] == "FILE_UPLOAD"
                data = {
                    "publish_id": "tiktok-id",
                    "upload_url": "https://upload.example.test/video?signature=mock",
                }
            else:
                assert path.endswith("/status/fetch/")
                assert body == {"publish_id": "tiktok-id"}
                data = {"status": "SEND_TO_USER_INBOX"}
            return httpx.Response(200, json={"data": data, "error": {"code": "ok"}})
        if request.url.host == "upload.example.test":
            with conn.transaction():
                assert conn.execute(
                    "SELECT remote_ref FROM video_publications WHERE item_id = %s AND channel = 'tiktok'",
                    (item.id,),
                ).fetchone() == ("tiktok-id",)
            assert request.content == b"test"
            return httpx.Response(201)
        form = parse_qs(request.content.decode())
        if request.url.host == "graph.threads.com":
            threads_calls.append(path)
            if path.endswith("/threads"):
                assert form == {"media_type": ["TEXT"], "text": ["Ein Satz.…"]}
                return httpx.Response(200, json={"id": "thread-container"})
            assert form == {"creation_id": ["thread-container"]}
            return httpx.Response(200, json={"id": "thread"})
        reel_calls.append(path)
        assert duration == 30
        if path.endswith("/getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "clip.mp4"}}
            )
        if path.endswith("/clip.mp4"):
            return httpx.Response(200, content=b"test")
        if path.endswith("/saved-fb"):
            assert request.method == "GET"
            return httpx.Response(
                200, json={"status": {"publishing_phase": {"status": "complete"}}}
            )
        if path.endswith("/ig/media"):
            if described:
                assert len(form["caption"][0]) <= 2200
            else:
                assert form.get("caption") == (
                    [AI_VIDEO_CAPTION_LABEL] if ai_generated else None
                )
            return httpx.Response(200, json={"id": "ig-container"})
        if path.endswith("/fb/video_reels"):
            if form == {"upload_phase": ["start"]}:
                return httpx.Response(200, json={"video_id": "new-fb"})
            assert form["upload_phase"] == ["finish"]
            assert form.get("description") == (
                [AI_VIDEO_CAPTION_LABEL] if ai_generated else None
            )
            return httpx.Response(200, json={"success": True})
        if request.url.host == "rupload.facebook.com":
            return httpx.Response(200, json={"success": True})
        if path.endswith("/ig-container"):
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": "ig-post"})
        assert path.endswith("/ig-post")
        return httpx.Response(
            200, json={"permalink": "https://www.instagram.com/reel/test"}
        )

    client = httpx.Client
    transport = httpx.MockTransport(route)
    monkeypatch.setattr(tasks.httpx, "Client", lambda: client(transport=transport))

    def run_text_job():
        with client(transport=transport) as session:
            publisher = tasks._publisher(settings, repo, session)
            tasks._publish_items(publisher, [item.id])

    def run_reels_job():
        tasks.publish_reels(settings, conn)

    steps = (
        (run_text_job, run_reels_job)
        if first == "text"
        else (run_reels_job, run_text_job)
    )
    if duration == 30 and described:
        repo.transition(item.id, ItemState.PUBLISHING)
        claim = repo.claim_publication(item.id, "facebook-reels")
        repo.save_publication_ref(claim, "saved-fb")
        with conn.transaction():
            conn.execute(
                "UPDATE publications SET updated_at = now() - interval '16 minutes' WHERE item_id = %s",
                (item.id,),
            )
    steps[0]()
    expected = (
        ItemState.PUBLISHED
        if (first == "text" and duration != 30) or (first == "reels" and not described)
        else ItemState.PUBLISHING
    )
    assert repo.get_item(item.id).state == expected

    steps[1]()
    assert repo.get_item(item.id).state == ItemState.PUBLISHED
    rows = repo.list_publications(item.id)
    targets = {"linkedin", "threads"} if described else set()
    if duration == 30:
        targets.update(("instagram-reels", "facebook-reels", "youtube", "tiktok"))
        drafts.assert_called_once_with(tiktok_caption)
        alerts.assert_any_call(
            "youtube: опубліковано https://www.youtube.com/shorts/youtube-id"
        )
        alerts.assert_any_call(
            "instagram-reels: опубліковано https://www.instagram.com/reel/test"
        )
        alerts.assert_any_call(
            "facebook-reels: опубліковано https://www.facebook.com/reel/"
            + ("saved-fb" if described else "new-fb")
        )
    else:
        assert not reel_calls
        alerts.assert_not_called()
        drafts.assert_not_called()
    assert {row.channel for row in rows} == targets
    assert all(row.status == PublicationStatus.PUBLISHED for row in rows)
    expected_threads = ["/v1.0/me/threads", "/v1.0/me/threads_publish"]
    assert threads_calls == (expected_threads if described else [])
    if not described:
        linkedin_validate.assert_not_called()

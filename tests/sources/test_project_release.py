import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from unittest.mock import Mock

import httpx
import pytest

from postpilot.core.tiktok import TikTokSelection
from postpilot.notify.telegram import Notifier, TelegramApi
from postpilot.notify.words import status_label
from postpilot.projects import Account, Project, Projects
from postpilot.sources.project_release import (
    _channels,
    _english,
    _notice,
    _releases,
    read_manifest,
    scan_projects,
)
from postpilot.sources.release_assets import (
    _LIMITS,
    DownloadFailed,
    ProjectRelease,
    Rejected,
)
from postpilot.video.label import (
    AI_IMAGE_CAPTION_LABEL,
    AI_VIDEO_CAPTION_LABEL,
    AI_VIDEO_CAPTION_LABEL_UA,
)
from postpilot.video.tiktok import CreatorInfo

NOW = datetime(2026, 11, 27, 8, tzinfo=UTC)
PROJECT = Project("example", "owner/repo", ("reel",), ("linkedin-de", "threads"))
TAG = "reel/sample-1"
VIDEO_LABEL = "\n\n" + AI_VIDEO_CAPTION_LABEL
PNG = b"\x89PNG\r\n\x1a\n"
MANIFEST = {
    "v": 2,
    "kind": "reel",
    "id": "sample-1",
    "release_at": NOW.isoformat(),
    "ai": True,
}


UA_FILES = {"video_ua.mp4": b"video-ua", "post_ua.txt": "Точний текст.".encode()}
UA_LABEL = "\n\n" + AI_VIDEO_CAPTION_LABEL_UA


def release_files(manifest=None):
    return {
        "manifest.json": json.dumps(
            MANIFEST if manifest is None else manifest
        ).encode(),
        "video.mp4": b"video",
        "cover.png": PNG,
        "post_de.txt": b"  Exact text.\n",
    }


def metadata(files, tag=TAG):
    return [
        {
            "name": name,
            "size": len(content),
            "id": index,
            "updated_at": NOW.isoformat(),
            "browser_download_url": f"https://github.com/owner/repo/releases/download/{tag}/{name}",
        }
        for index, (name, content) in enumerate(files.items(), start=1)
    ]


def scan_page(request, rows):
    assert request.url.params["per_page"] == "100"
    page = int(request.url.params["page"])
    return httpx.Response(
        200,
        json=[{"created_at": NOW.isoformat(), **row} for row in rows]
        if page == 1
        else [],
    )


def download(files):
    def handle(request):
        assert request.headers.get("Authorization") is None
        return httpx.Response(200, content=files[request.url.path.split("/")[-1]])

    return handle


def load(files, project=PROJECT, duration=12):
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        return read_manifest(
            ProjectRelease(client, project.repo, TAG, assets=metadata(files)),
            project,
            NOW,
            "fingerprint",
            lambda _: duration,
        )


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        ({"extra": 0}, "unknown"),
        ({"v": True}, "integer 2"),
        ({"v": 1}, "integer 2"),
        ({"v": 2.0}, "integer 2"),
        ({"kind": "post"}, "tag prefix"),
        ({"id": "other"}, "tag suffix"),
        ({"id": "Bad--slug"}, "lowercase slug"),
        ({"id": "a" * 81}, "at most 80"),
        ({"ai": 1}, "boolean"),
        ({"release_at": "soon"}, "explicit offset"),
        ({"release_at": "2026-11-27T08:00:00"}, "explicit offset"),
        ({"release_at": "2026-11-27T08:00:00+01:99"}, "explicit offset"),
        ({"release_at": "2026-11-27T01:59:59Z"}, "within 6 hours"),
        ({"release_at": "2027-02-01T08:00:00Z"}, "60 days"),
        ({"channels": []}, "non-empty list"),
        ({"channels": None}, "non-empty list"),
        ({"channels": ["unknown"]}, "unknown channel"),
        ({"channels": ["linkedin-ua"]}, "paused"),
        ({"channels": ["youtube"]}, "outside the project's allowlist"),
        ({"channels": ["threads", "threads"]}, "duplicate channel"),
    ],
)
def test_manifest_rejects_invalid_fields(fields, error):
    with pytest.raises(Rejected, match=error):
        load(release_files(MANIFEST | fields))


def test_manifest_accepts_release_up_to_six_hours_late():
    item, _ = load(release_files(MANIFEST | {"release_at": "2026-11-27T02:00:00Z"}))
    assert item.release_at == datetime(2026, 11, 27, 2, tzinfo=UTC)


@pytest.mark.parametrize("key", MANIFEST.keys())
def test_manifest_requires_each_field(key):
    with pytest.raises(Rejected, match=f"missing:.*{key}"):
        load(release_files({k: v for k, v in MANIFEST.items() if k != key}))


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"{", "valid JSON"),
        (b"[]", "JSON object"),
        (b"\xff", "UTF-8"),
        (b'{"v":2,"v":2}', "duplicate keys"),
        (b" " * 16_001, "exceeds 16000 bytes"),
    ],
)
def test_manifest_rejects_invalid_encoding_and_shape(raw, error):
    with pytest.raises(Rejected, match=error):
        load(release_files() | {"manifest.json": raw})


def test_manifest_cannot_select_unallowed_kind():
    with pytest.raises(Rejected, match="kind reel is not allowed for project example"):
        load(release_files(), replace(PROJECT, kinds=("post",)))


@pytest.mark.parametrize("name", release_files().keys())
def test_manifest_requires_assets(name):
    files = release_files()
    del files[name]
    with pytest.raises(Rejected, match=f"missing {name}"):
        load(files)


@pytest.mark.parametrize(
    ("name", "content", "error"),
    [
        ("cover.png", b"image", "PNG signature"),
        ("post_de.txt", b"\xff", "UTF-8"),
        ("post_de.txt", b"  \n ", "non-empty"),
        ("post_de.txt", b"a\0b", "without NUL"),
        ("post_de.txt", b"x" * 3001, "exceeds 3000 characters"),
        ("post_threads.txt", b"x" * 501, "exceeds 500 characters"),
        ("post_threads.txt", b"\xff", "UTF-8"),
        ("post_threads.txt", b"", "non-empty"),
    ],
)
def test_reel_rejects_invalid_content(name, content, error):
    with pytest.raises(Rejected, match=error):
        load(release_files() | {name: content})


@pytest.mark.parametrize("duration", [2.99, 90.01, float("nan")])
def test_reel_duration_limit(duration):
    with pytest.raises(Rejected, match="video.mp4 must be 3-90 seconds"):
        load(release_files(), duration=duration)


@pytest.mark.parametrize("error", [ValueError, OSError])
def test_reel_probe_error(error):
    def probe(_):
        raise error("not a video")

    files = release_files()
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        release = ProjectRelease(client, PROJECT.repo, TAG, assets=metadata(files))
        with pytest.raises(Rejected, match="could not probe video.mp4 duration"):
            read_manifest(release, PROJECT, NOW, "fingerprint", probe)


def test_project_text_is_verbatim(monkeypatch):
    from postpilot.ai import client, humanizer

    forbidden = Mock(side_effect=AssertionError("Проєкт text must remain verbatim"))
    monkeypatch.setattr(client.anthropic, "Anthropic", forbidden)
    monkeypatch.setattr(humanizer, "humanize_pair", forbidden)
    files = release_files(MANIFEST | {"channels": ["threads"]}) | {
        "post_de.txt": "  Grüße\r\n".encode(),
        "post_threads.txt": b" Threads!\n",
    }
    reel, cover = load(files)
    assert reel.post_de == "  Grüße\r\n"
    assert reel.post_threads == " Threads!\n"
    assert reel.channels == ("threads",)
    assert reel.approval == "tap"
    assert reel.assets == {
        name: {"size": len(data), "sha256": sha256(data).hexdigest()}
        for name, data in files.items()
        if name != "manifest.json"
    }
    assert cover == PNG
    forbidden.assert_not_called()


@pytest.mark.parametrize("filename", ["post_threads.txt", "post_de.txt"])
def test_reel_threads_label_counts_toward_limit(filename):
    raw = "x" * (500 - len(VIDEO_LABEL))
    files = release_files() | {filename: raw.encode()}
    reel, _ = load(files)
    assert reel.post_threads == raw
    assert reel.threads_text == raw + VIDEO_LABEL

    files[filename] += b"x"
    if filename == "post_threads.txt":
        with pytest.raises(
            Rejected,
            match="post_threads.txt exceeds 500 characters including the AI video label",
        ):
            load(files)
    else:
        reel, _ = load(files)
        assert reel.post_threads is None
        assert reel.threads_text is None
        assert f"{len(raw) + 1 + len(VIDEO_LABEL)} знаків з позначкою ШІ" in _notice(
            PROJECT, reel, "new"
        )


@pytest.mark.parametrize("filename", ["post_threads.txt", "post_de.txt"])
def test_non_ai_reel_threads_uses_full_limit(filename):
    files = release_files(MANIFEST | {"ai": False}) | {filename: b"x" * 500}
    reel, _ = load(files)
    assert reel.threads_text == "x" * 500


@pytest.mark.parametrize(
    ("allowlist", "selected", "limit", "platform"),
    [
        (("threads",), None, 3000, "LinkedIn"),
        (("instagram", "threads"), ["threads"], 3000, "LinkedIn"),
        # ADR 028: Instagram stays only with the UA pair and then takes post_ua.txt.
        (("instagram", "threads"), None, 3000, "LinkedIn"),
        (("instagram", "tiktok"), None, 2200, "TikTok"),
        (("tiktok", "threads"), ["tiktok"], 2200, "TikTok"),
    ],
)
def test_reel_caption_limit_uses_effective_channels(
    allowlist, selected, limit, platform
):
    project = replace(PROJECT, channels=allowlist)
    manifest = MANIFEST if selected is None else MANIFEST | {"channels": selected}
    raw = b"x" * (limit - len(VIDEO_LABEL))
    files = release_files(manifest) | {"post_de.txt": raw}
    if "instagram" in allowlist:
        files |= UA_FILES
    reel, _ = load(files, project)
    assert reel.post_de.encode() == raw
    files["post_de.txt"] += b"x"
    with pytest.raises(Rejected, match=f"{limit}-character {platform} caption limit"):
        load(files, project)


@pytest.fixture
def reel_downloads():
    files = release_files()
    assets = metadata(files)
    requested = []
    redirects = {}

    def read(project=PROJECT):
        content_by_url = {
            asset["browser_download_url"]: files[asset["name"]] for asset in assets
        }
        content_by_url.update(
            {target: content_by_url[url] for url, target in redirects.items()}
        )

        def respond(request):
            assert "authorization" not in request.headers
            url = str(request.url)
            requested.append(url)
            if url in redirects:
                return httpx.Response(302, headers={"Location": redirects[url]})
            return httpx.Response(200, content=content_by_url[url])

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            release = ProjectRelease(client, project.repo, TAG, assets=assets)
            return read_manifest(release, project, NOW, "fingerprint", lambda _: 12)

    return files, assets, requested, redirects, read


@pytest.mark.parametrize(
    "name",
    ["manifest.json", "video.mp4", "cover.png", "post_de.txt", "post_threads.txt"],
)
def test_oversized_metadata_rejects_before_asset_downloads(name, reel_downloads):
    files, assets, requested, _, read = reel_downloads
    if name not in files:
        files[name] = b"Threads"
        assets[:] = metadata(files)
    limit = _LIMITS[name]
    next(asset for asset in assets if asset["name"] == name)["size"] = limit + 1

    with pytest.raises(Rejected, match=rf"{name} exceeds {limit} bytes"):
        read()
    expected = [] if name == "manifest.json" else [assets[0]["browser_download_url"]]
    assert requested == expected


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/owner/repo/releases/download/asset",
        "https://github.com.evil.example/owner/repo/releases/download/asset",
        "https://github.com/other/repo/releases/download/asset",
        "https://github.com/owner/repo/releases/tag/asset",
        "https://github.com/owner/repo/releases/download/%2e%2e/asset",
        "https://objects.githubusercontent.com:8443/asset",
        "https://release-assets.githubusercontent.com/asset",
    ],
)
def test_disallowed_asset_url_rejects_before_reel_downloads(url, reel_downloads):
    _, assets, requested, _, read = reel_downloads
    next(asset for asset in assets if asset["name"] == "video.mp4")[
        "browser_download_url"
    ] = url

    with pytest.raises(Rejected, match=r"video\.mp4 has a disallowed download URL"):
        read()
    assert requested == [assets[0]["browser_download_url"]]


def test_uses_asset_url_and_follows_github_cdn_redirect(reel_downloads):
    files, assets, requested, redirects, read = reel_downloads
    object_url = "https://objects.githubusercontent.com/opaque?asset=cover"
    cdn_url = "https://release-assets.githubusercontent.com/opaque?asset=video"
    next(asset for asset in assets if asset["name"] == "cover.png")[
        "browser_download_url"
    ] = object_url
    video_url = next(asset for asset in assets if asset["name"] == "video.mp4")[
        "browser_download_url"
    ]
    redirects[video_url] = cdn_url

    reel, cover = read()
    assert requested[-3:] == [object_url, video_url, cdn_url]
    assert cover == files["cover.png"]
    assert reel.assets["video.mp4"]["sha256"] == sha256(files["video.mp4"]).hexdigest()


def test_disallowed_download_redirect_is_not_followed(reel_downloads):
    _, assets, requested, redirects, read = reel_downloads
    caption_url = next(asset for asset in assets if asset["name"] == "post_de.txt")[
        "browser_download_url"
    ]
    redirects[caption_url] = "https://other.example/asset"

    with pytest.raises(
        Rejected, match=r"post_de\.txt has a disallowed download redirect"
    ):
        read()
    assert requested == [assets[0]["browser_download_url"], caption_url]


@pytest.mark.parametrize("name", ["video.mp4", "cover.png"])
def test_oversized_asset_body(name, monkeypatch, reel_downloads):
    files, assets, requested, _, read = reel_downloads
    monkeypatch.setitem(_LIMITS, name, 10)
    asset = next(asset for asset in assets if asset["name"] == name)
    asset["size"] = 10
    files[name] = b"x" * 11

    with pytest.raises(Rejected, match=rf"{name} exceeds 10 bytes"):
        read()
    assert requested[-1] == asset["browser_download_url"]


@pytest.mark.parametrize(
    ("raw_title", "title", "notice"),
    [
        (b"  Override \n", "Override", "YouTube, заголовок: Override"),
        (b"a" * 101, "", "YouTube: буде заголовок за замовчуванням."),
    ],
)
def test_youtube_title_asset(raw_title, title, notice):
    project = replace(PROJECT, channels=(*PROJECT.channels, "youtube"))
    reel, _ = load(release_files() | {"title_de.txt": raw_title}, project)
    assert reel.title_de == title
    assert reel.assets["title_de.txt"] == {
        "sha256": sha256(raw_title).hexdigest(),
        "size": len(raw_title),
    }
    assert notice in _notice(project, reel, "new")


def test_notice_names_each_youtube_account_by_network():
    # T32d: an extra YouTube account gets its own title line and its handle shows.
    plitkivtsi = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi")
    projects = Projects(accounts=(plitkivtsi,))
    project = replace(PROJECT, channels=("youtube", "youtube-plitkivtsi"))
    reel, _ = load(release_files() | {"title_de.txt": b"Titel"}, project)

    notice = _notice(project, reel, "new", projects)

    assert "Канали: youtube, youtube-plitkivtsi (youtube.com/@plitkivtsi)" in notice
    assert "YouTube, заголовок: Titel" in notice
    assert (
        "YouTube youtube-plitkivtsi (youtube.com/@plitkivtsi), заголовок: Titel"
        in notice
    )
    assert "channel omitted" not in notice


def test_notice_with_only_an_extra_youtube_account_is_not_omitted():
    plitkivtsi = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi")
    project = replace(PROJECT, channels=("youtube-plitkivtsi",))
    reel, _ = load(release_files() | {"title_de.txt": b"a" * 101}, project)

    notice = _notice(project, reel, "new", Projects(accounts=(plitkivtsi,)))

    assert (
        "YouTube youtube-plitkivtsi (youtube.com/@plitkivtsi): буде заголовок за замовчуванням."
        in notice
    )
    assert "YouTube, заголовок: channel omitted." not in notice


def test_oversized_youtube_title_asset_keeps_reel_intake(reel_downloads):
    files, assets, requested, _, read = reel_downloads
    name = "title_de.txt"
    files[name] = b"large title"
    assets[:] = metadata(files)
    title_asset = next(asset for asset in assets if asset["name"] == name)
    title_asset["size"] = _LIMITS[name] + 1
    project = replace(PROJECT, channels=(*PROJECT.channels, "youtube"))

    reel, _ = read(project)
    assert reel.title_de == ""
    assert name not in reel.assets
    assert title_asset["browser_download_url"] not in requested
    assert "YouTube: буде заголовок за замовчуванням." in _notice(project, reel, "new")


def test_missing_release_lookup_raises_download_failed():
    url = f"https://api.github.com/repos/{PROJECT.repo}/releases/tags/reel%2Fsample-1"

    def respond(request):
        assert str(request.url) == url
        return httpx.Response(404)

    with (
        httpx.Client(transport=httpx.MockTransport(respond)) as client,
        pytest.raises(DownloadFailed, match=f"could not read release {TAG}"),
    ):
        ProjectRelease(client, PROJECT.repo, TAG)


def test_threads_skip_or_use_explicit_text():
    project = replace(PROJECT, channels=(*PROJECT.channels, "instagram", "youtube"))
    files = release_files(MANIFEST | {"ai": False}) | {"post_de.txt": b"x" * 2200}
    reel, _ = load(files, project)
    assert reel.threads_text is None
    assert "Threads пропущено: post_de.txt має 2200 знаків (до 500)" in _notice(
        project, reel, "new"
    )
    reel, _ = load(files | {"post_threads.txt": b"b" * 500}, project)
    assert reel.threads_text == "b" * 500


@pytest.mark.parametrize(("stop", "pages"), [("age", 2), ("empty", 2), ("cap", 10)])
def test_release_scan_pagination(stop, pages, caplog):
    requested = []
    cutoff = NOW - timedelta(days=61)

    def release(tag, created):
        return {
            "tag_name": tag,
            "created_at": created.isoformat(),
            "assets": metadata(release_files(), tag),
        }

    def http(request):
        page = len(requested) + 1
        requested.append(page)
        assert dict(request.url.params) == {"per_page": "100", "page": str(page)}
        assert request.headers["Authorization"] == "Bearer test-token"
        if page == 2 and stop == "empty":
            return httpx.Response(200, json=[])
        rows = [release(f"reel/item-{page}", cutoff)]
        if page == 2 and stop == "age":
            rows.extend(
                [
                    release("unrelated/old", cutoff - timedelta(seconds=1)),
                    release("reel/after-cutoff", cutoff - timedelta(seconds=2)),
                ]
            )
        return httpx.Response(200, json=rows)

    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        releases = list(_releases(PROJECT, client, "test-token", NOW))
    assert requested == list(range(1, pages + 1))
    count = 1 if stop == "empty" else pages
    assert [release.tag for release in releases] == [
        f"reel/item-{page}" for page in range(1, count + 1)
    ]
    assert ("10-page cap" in caplog.text) == (stop == "cap")


def test_scan_filters_and_isolates_projects():
    files = release_files()
    drafts = [
        {"tag_name": TAG, "draft": True, "assets": metadata(files)},
        {"tag_name": TAG, "prerelease": True, "assets": metadata(files)},
        {
            "tag_name": "reel/legacy",
            "assets": metadata(
                {
                    "reel_de.mp4": b"video",
                    "cover_de.png": PNG,
                    "post_de.txt": b"Legacy caption",
                },
                "reel/legacy",
            ),
        },
        {"tag_name": "post/example", "assets": metadata(files)},
    ]
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = True
    notify = Mock()
    requests = []

    def http(request):
        requests.append(request)
        if request.url.path == "/repos/owner/failed/releases":
            return httpx.Response(503)
        if request.url.path == "/repos/owner/bad-json/releases":
            return httpx.Response(200, content=b"invalid")
        assert request.url.path == "/repos/owner/repo/releases"
        return scan_page(
            request, [*drafts, {"tag_name": TAG, "assets": metadata(files)}]
        )

    projects = Projects(
        (
            replace(PROJECT, key="failed", repo="owner/failed"),
            replace(PROJECT, key="bad-json", repo="owner/bad-json"),
            replace(PROJECT, key="disabled", repo="owner/disabled", enabled=False),
            PROJECT,
        )
    )
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        assert not scan_projects(
            projects, client, store, notify, NOW, token="test-token"
        )
        assert scan_projects(projects, client, store, notify, NOW, only=PROJECT.key)
    assert len(requests) == 6
    assert all(
        request.headers["Authorization"] == "Bearer test-token"
        for request in requests[:4]
    )
    assert all("Authorization" not in request.headers for request in requests[4:])
    assert store.seen.call_count == 2
    assert store.seen.call_args_list[0] == store.seen.call_args_list[1]
    assert store.seen.call_args.args[:2] == (PROJECT.key, TAG)
    assert not notify.mock_calls


def test_scan_rejection_fingerprint_is_saved_and_notified_once():
    files = release_files() | {"manifest.json": b"{}"}
    seen = set()
    downloads = []

    def http(request):
        if request.url.host == "api.github.com":
            return scan_page(request, [{"tag_name": TAG, "assets": metadata(files)}])
        downloads.append(request.url.path)
        return download(files)(request)

    def reject(project, tag, fingerprint, reason):
        seen.add((project, tag, fingerprint))
        return True

    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.side_effect = lambda *key: key in seen
    store.record_rejection.side_effect = reject
    notify = Mock()
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        for _ in range(2):
            assert scan_projects(Projects((PROJECT,)), client, store, notify, NOW)
    assert len(downloads) == 1
    store.record_rejection.assert_called_once()
    notify.send_alert.assert_called_once()
    assert notify.send_alert.call_args.args[0].startswith(
        f"Проєкт {PROJECT.key} {TAG} відхилено:"
    )
    # T44: the notice says plainly that nothing waits for his approval.
    notice = notify.send_alert.call_args.args[0]
    assert "нічого не чекає на твоє схвалення" in notice


@pytest.mark.parametrize(
    ("already_labelled", "status"), [(False, "new"), (True, "replaced")]
)
@pytest.mark.parametrize("approval", ["auto", "tap"])
@pytest.mark.parametrize("mode", ["draft", "direct"])
@pytest.mark.parametrize("target", [True, False])
def test_scan_sends_notice_or_preview(
    monkeypatch, approval, mode, target, already_labelled, status
):
    from uuid import uuid4

    files = release_files()
    if already_labelled:
        files["post_threads.txt"] = b"  Exact text.\n" + VIDEO_LABEL.encode()
    project = replace(
        PROJECT,
        approval=approval,
        channels=(
            *PROJECT.channels,
            *(("tiktok",) if target else ()),
        ),
    )
    creator = Mock(
        return_value=CreatorInfo(["SELF_ONLY"], False, False, False, 90, "Creator")
    )
    monkeypatch.setattr(
        "postpilot.store.tiktok_settings.TikTokSettingsStore.get_partial",
        lambda *_: TikTokSelection(),
    )

    def http(request):
        if request.url.host == "api.github.com":
            return scan_page(request, [{"tag_name": TAG, "assets": metadata(files)}])
        return download(files)(request)

    import postpilot.sources.project_release as source

    actual = source.read_manifest
    monkeypatch.setattr(
        source,
        "read_manifest",
        lambda *args, **kw: actual(*args, **kw, probe=lambda _: 9),
    )
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = (status, None)
    api = Mock(spec=TelegramApi)
    api.send_message.return_value = 17
    store.preview_item_id.return_value = uuid4()
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        assert scan_projects(
            Projects((project,)),
            client,
            store,
            Notifier(api, 7),
            NOW,
            tiktok_creator=creator if mode == "direct" else None,
        )
    assert store.save_item.call_args.args[1].approval == approval
    message = api.send_message.call_args.args
    assert f"Пт 27.11 09:00 за Берліном · {status_label(status)}" in message[1]
    assert "позначка ШІ: так" in message[1]
    assert f"Threads\n  Exact text.\n{VIDEO_LABEL}" in message[1]
    assert message[1].count(AI_VIDEO_CAPTION_LABEL) == 1
    has_row = mode == "direct" and target
    assert ("Акаунт TikTok: Creator" in message[1]) == has_row
    assert creator.call_count == int(has_row)
    if has_row:
        buttons = message[2]["inline_keyboard"]
        assert buttons[-2] == [
            {
                "text": "Лише я",
                "callback_data": f"ttp:me:{store.preview_item_id.return_value}",
            }
        ]
        assert len(buttons) == (2 if approval == "auto" else 3)
    if approval == "auto":
        assert len(message) == (3 if has_row else 2)
        api.send_photo.assert_not_called()
    else:
        api.send_photo.assert_called_once_with(7, PNG)
        assert "  Exact text.\n" in message[1]
        buttons = message[2]["inline_keyboard"][0]
        assert [button["text"] for button in buttons] == ["Схвалити", "Відхилити"]
        store.set_preview_message.assert_called_once_with(
            store.preview_item_id.return_value, 17
        )


def test_publishing_reads_and_verifies_v2_asset_names():
    from hashlib import sha256
    from uuid import uuid4

    from postpilot.channels.base import ChannelError
    from postpilot.channels.factory import FactoryAssets
    from postpilot.store.project_items import ProjectItem

    files = release_files()
    downloaded = []

    def http(request):
        if request.url.host == "api.github.com":
            return httpx.Response(200, json={"assets": metadata(files)})
        downloaded.append(request.url.path.split("/")[-1])
        return download(files)(request)

    assets = {
        name: {"size": len(files[name]), "sha256": sha256(files[name]).hexdigest()}
        for name in ("video.mp4", "cover.png")
    }
    item = ProjectItem("sample-1", NOW, True, "Text", "Thread", assets, 10, PROJECT.key)
    store = Mock()
    store.get_by_item.return_value = item
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        reader = FactoryAssets(store, client, Projects((PROJECT,)))
        item_id = uuid4()
        reader.check_release(item_id)
        assert reader.video(item_id) == files["video.mp4"]
        assert reader.cover(item_id) == PNG
        assert reader.cover_url(item_id).endswith("/cover.png")
        assert downloaded == ["video.mp4", "cover.png"]
        files["video.mp4"] = b"changed"
        with pytest.raises(ChannelError, match="video.mp4 changed since intake"):
            reader.video(uuid4())


@pytest.mark.parametrize("failure", ["404", "503", "timeout"])
def test_scan_retries_failed_download_with_same_fingerprint(
    monkeypatch, caplog, failure
):
    import postpilot.sources.project_release as source

    files = release_files()
    fail_download = True
    in_transaction = False

    @contextmanager
    def transaction():
        nonlocal in_transaction
        assert not in_transaction
        in_transaction = True
        try:
            yield
        finally:
            in_transaction = False

    def http(request):
        if request.url.host == "api.github.com":
            return scan_page(request, [{"tag_name": TAG, "assets": metadata(files)}])
        assert not in_transaction
        if fail_download and request.url.path.endswith("/video.mp4"):
            if failure == "timeout":
                raise httpx.ReadTimeout("asset unavailable", request=request)
            return httpx.Response(int(failure))
        return download(files)(request)

    def probe(_):
        assert not in_transaction
        return 9

    def save(*_):
        assert in_transaction
        return "new", None

    actual = source.read_manifest
    monkeypatch.setattr(
        source, "read_manifest", lambda *args, **kw: actual(*args, **kw, probe=probe)
    )
    store = Mock()
    store.conn.transaction.side_effect = transaction
    store.seen.return_value = False
    store.save_item.side_effect = save
    notify = Mock()
    projects = Projects((PROJECT,))
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        assert not scan_projects(projects, client, store, notify, NOW)
        store.save_item.assert_not_called()
        store.record_rejection.assert_not_called()
        assert not notify.mock_calls
        assert "could not download asset video.mp4" in caplog.text
        fail_download = False
        assert scan_projects(projects, client, store, notify, NOW)

    assert store.seen.call_args_list[0] == store.seen.call_args_list[1]
    store.save_item.assert_called_once()
    notify.send_project_preview.assert_called_once()
    store.record_rejection.assert_not_called()


POST_TAG = "post/sample-1"
POST_PROJECT = replace(
    PROJECT, kinds=("reel", "post"), channels=("linkedin-de", "threads", "instagram")
)


def post_files(**manifest_fields):
    return {
        "manifest.json": json.dumps(
            MANIFEST | {"kind": "post"} | manifest_fields
        ).encode(),
        "post_de.txt": b"  Exact [text].\n",
    }


def load_post(files, project=POST_PROJECT):
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        return read_manifest(
            ProjectRelease(
                client, project.repo, POST_TAG, assets=metadata(files, POST_TAG)
            ),
            project,
            NOW,
            "fingerprint",
            Mock(side_effect=AssertionError("a post has no video")),
        )


@pytest.mark.parametrize(
    ("text", "explicit_thread", "expected"),
    [
        (b" " + b"x" * 498 + b"\n", None, " " + "x" * 498 + "\n"),
        (b"x" * 501, None, None),
        (b"x" * 3000, b"  A thread.\n", "  A thread.\n"),
    ],
)
def test_post_manifest_preserves_text_and_applies_threads_fallback(
    text, explicit_thread, expected
):
    from hashlib import sha256

    files = post_files() | {"post_de.txt": text}
    if explicit_thread is not None:
        files["post_threads.txt"] = explicit_thread
    item, cover = load_post(files)
    assert item.kind == "post"
    assert item.ai
    assert item.channels == ("linkedin-de", "threads")
    assert item.post_de == text.decode()
    assert item.post_threads == expected
    assert item.threads_skipped == (expected is None)
    assert item.duration is item.title_de is cover is None
    assert item.assets == {
        name: {"sha256": sha256(data).hexdigest(), "size": len(data)}
        for name, data in files.items()
        if name != "manifest.json"
    }


@pytest.mark.parametrize(
    ("fields", "project", "error"),
    [
        ({}, PROJECT, "kind post is not allowed"),
        ({"channels": ["instagram"]}, POST_PROJECT, "not supported for post"),
        ({"channels": ["youtube"]}, POST_PROJECT, "not supported for post"),
        (
            {"channels": ["threads"]},
            replace(POST_PROJECT, channels=("linkedin-de",)),
            "outside the project's allowlist",
        ),
        (
            {},
            replace(POST_PROJECT, channels=("instagram",)),
            "no allowed channels for post",
        ),
    ],
)
def test_post_rejects_disallowed_kind_or_targets(fields, project, error):
    with pytest.raises(Rejected, match=error):
        load_post(post_files(**fields), project)


@pytest.mark.parametrize(
    ("name", "data", "error"),
    [
        ("post_de.txt", None, "missing post_de.txt"),
        ("post_de.txt", b" \n", "non-empty"),
        ("post_de.txt", b"\xff", "UTF-8"),
        ("post_de.txt", b"x" * 3001, "exceeds 3000 characters"),
        ("post_threads.txt", b"", "non-empty"),
        ("post_threads.txt", b"x" * 501, "exceeds 500 characters"),
    ],
)
def test_post_rejects_invalid_text(name, data, error):
    files = post_files()
    if data is None:
        del files[name]
    else:
        files[name] = data
    with pytest.raises(Rejected, match=error):
        load_post(files)


def scan_post(files, project, store, notify):
    def http(request):
        if request.url.host == "api.github.com":
            return scan_page(
                request, [{"tag_name": POST_TAG, "assets": metadata(files, POST_TAG)}]
            )
        return download(files)(request)

    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        return scan_projects(Projects((project,)), client, store, notify, NOW)


@pytest.mark.parametrize("approval", ["auto", "tap"])
def test_post_scan_sends_text_only_notice_or_split_preview(approval):
    post_de = "😀" * 2300
    files = post_files() | {"post_de.txt": post_de.encode()}
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = ("new", None)
    api = Mock(spec=TelegramApi)
    api.send_message.side_effect = [17, 18]
    project = replace(POST_PROJECT, approval=approval)
    assert scan_post(files, project, store, Notifier(api, 7))
    stored = store.save_item.call_args.args[1]
    assert stored.kind == "post" and stored.approval == approval
    assert stored.post_threads is None
    api.send_photo.assert_not_called()
    store.record_rejection.assert_not_called()
    messages = [call.args for call in api.send_message.call_args_list]
    heading = messages[0][1]
    assert "Threads пропущено: post_de.txt має 2300 знаків" in heading
    assert "позначка ШІ: ні" in heading
    assert "YouTube" not in heading
    if approval == "auto":
        assert len(messages) == 1 and len(messages[0]) == 2
        store.set_preview_message.assert_not_called()
    else:
        assert len(messages) == 2 and messages[0][2] is None
        assert "".join(message[1] for message in messages).endswith(
            post_de + "\n\nСхвалити цей випуск чи відхилити?"
        )
        buttons = messages[1][2]["inline_keyboard"][0]
        item_id = store.preview_item_id.return_value
        assert [button["callback_data"] for button in buttons] == [
            f"papprove:{item_id}",
            f"preject:{item_id}",
        ]
        store.set_preview_message.assert_called_once_with(item_id, 18)


@pytest.mark.parametrize(
    ("name", "photo"), [("image.png", PNG), ("image.jpg", b"\xff\xd8\xff")]
)
@pytest.mark.parametrize("ai", [True, False])
def test_image_post_intake_and_preview(name, photo, ai):
    files = post_files(ai=ai) | {name: photo}
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = ("new", None)
    api = Mock(spec=TelegramApi)
    assert scan_post(files, POST_PROJECT, store, Notifier(api, 7))
    stored = store.save_item.call_args.args[1]
    assert stored.image_name == name
    assert stored.assets[name] == {
        "sha256": sha256(photo).hexdigest(),
        "size": len(photo),
    }
    assert stored.post_de == files["post_de.txt"].decode()
    assert stored.post_threads == stored.post_de
    api.send_photo.assert_called_once_with(7, photo)
    message = api.send_message.call_args.args[1]
    assert "Зображення: так" in message
    assert f"позначка ШІ: {'так' if ai else 'ні'}" in message
    suffix = "\n\n" + AI_IMAGE_CAPTION_LABEL if ai else ""
    assert f"LinkedIn DE\n{stored.post_de}{suffix}" in message
    assert message.endswith(
        f"Threads\n{stored.post_threads}{suffix}\n\nСхвалити цей випуск чи відхилити?"
    )


@pytest.mark.parametrize(
    ("images", "reason"),
    [
        ({"image.png": PNG, "image.jpg": b"\xff\xd8\xff"}, "only one"),
        ({"image.png": PNG + b"x" * 8_000_000}, "exceeds 8000000 bytes"),
        ({"image.png": b"\xff\xd8\xff"}, "invalid image signature"),
        ({"image.jpg": PNG}, "invalid image signature"),
    ],
)
def test_image_post_rejects_invalid_assets(images, reason):
    with pytest.raises(Rejected, match=reason):
        load_post(post_files() | images)


@pytest.mark.parametrize(
    ("name", "limit"), [("post_de.txt", 3000), ("post_threads.txt", 500)]
)
def test_image_label_counts_toward_text_limit(name, limit):
    limit_with_label = limit - len(AI_IMAGE_CAPTION_LABEL) - 2
    files = post_files() | {"image.png": PNG, name: b"x" * limit_with_label}
    load_post(files)
    files[name] += b"x"
    with pytest.raises(
        Rejected,
        match=rf"{name} exceeds {limit} characters including the AI image label",
    ):
        load_post(files)
    load_post(files | post_files(ai=False) | {name: files[name]})


def test_image_label_counts_toward_threads_fallback_limit():
    limit = 500 - len(AI_IMAGE_CAPTION_LABEL) - 2
    files = post_files() | {"image.png": PNG, "post_de.txt": b"x" * limit}
    assert load_post(files)[0].post_threads == "x" * limit
    files["post_de.txt"] += b"x"
    assert load_post(files)[0].post_threads is None


def test_post_preview_shows_only_selected_channel():
    files = post_files(channels=["threads"]) | {"post_threads.txt": b"Thread only.\n"}
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = ("new", None)
    api = Mock(spec=TelegramApi)
    assert scan_post(files, POST_PROJECT, store, Notifier(api, 7))
    message = api.send_message.call_args.args[1]
    assert "\n\nThreads\nThread only.\n" in message
    assert "LinkedIn DE" not in message
    assert "Exact [text]" not in message


def test_auto_image_post_sends_notice_with_photo_and_no_approval_buttons():
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = ("new", None)
    api = Mock(spec=TelegramApi)
    project = replace(POST_PROJECT, approval="auto")
    assert scan_post(
        post_files() | {"image.png": PNG}, project, store, Notifier(api, 7)
    )
    api.send_photo.assert_called_once_with(7, PNG)
    chat_id, notice = api.send_message.call_args.args
    assert chat_id == 7 and "Зображення: так" in notice
    store.set_preview_message.assert_not_called()


META_PROJECT = replace(
    PROJECT, channels=("facebook", "instagram", "linkedin-de", "threads")
)


def test_ua_pair_is_taken_in_for_meta_channels():
    files = release_files() | UA_FILES | {"cover_ua.png": PNG + b"ua"}
    reel, _ = load(files, META_PROJECT)
    assert reel.post_ua == "Точний текст."
    assert reel.channels is None
    assert not reel.meta_skipped
    for name in ("video_ua.mp4", "post_ua.txt", "cover_ua.png"):
        assert reel.assets[name]["sha256"] == sha256(files[name]).hexdigest()
    assert "Facebook, Instagram: українське відео й підпис." in _notice(
        META_PROJECT, reel, "new"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"video_ua.mp4": b"video-ua"},
        {"post_ua.txt": b"text"},
        {"cover_ua.png": PNG},
        {"cover_ua.png": PNG, "post_ua.txt": b"text"},
    ],
)
def test_ua_file_without_its_pair_rejects(extra):
    with pytest.raises(Rejected, match="both video_ua.mp4 and post_ua.txt"):
        load(release_files() | extra, META_PROJECT)


def test_without_ua_drops_only_meta_channels():
    reel, _ = load(release_files(), META_PROJECT)
    assert reel.channels == ("linkedin-de", "threads")
    assert reel.post_ua is None
    assert (
        "Facebook, Instagram пропущено: у випуску немає video_ua.mp4 + post_ua.txt"
        in _notice(META_PROJECT, reel, "new")
    )


def test_without_ua_keeps_manifest_channels_minus_meta():
    manifest = MANIFEST | {"channels": ["instagram", "threads"]}
    reel, _ = load(release_files(manifest), META_PROJECT)
    assert reel.channels == ("threads",)


def test_without_ua_and_only_meta_channels_rejects():
    manifest = MANIFEST | {"channels": ["facebook", "instagram"]}
    with pytest.raises(Rejected, match="need video_ua.mp4 and post_ua.txt"):
        load(release_files(manifest), META_PROJECT)


def test_project_without_meta_channels_is_unchanged():
    reel, _ = load(release_files())
    assert reel.channels is None
    assert not reel.meta_skipped
    assert "Facebook" not in _notice(PROJECT, reel, "new")


@pytest.mark.parametrize(("ai", "limit"), [(True, 2200 - len(UA_LABEL)), (False, 2200)])
def test_post_ua_limit_counts_the_ua_label(ai, limit):
    manifest = MANIFEST | {"ai": ai}
    files = release_files(manifest) | UA_FILES | {"post_ua.txt": "ж".encode() * limit}
    reel, _ = load(files, META_PROJECT)
    assert reel.post_ua == "ж" * limit
    files["post_ua.txt"] += "ж".encode()
    with pytest.raises(Rejected, match="post_ua.txt exceeds 2200 characters"):
        load(files, META_PROJECT)


@pytest.mark.parametrize(
    ("name", "content", "error"),
    [
        ("post_ua.txt", b"  \n", "non-empty"),
        ("post_ua.txt", b"\xff", "UTF-8"),
        ("post_ua.txt", b"x" * (4 * 2200 + 1), "exceeds 8800 bytes"),
        ("cover_ua.png", b"GIF89a", "cover_ua.png must have a PNG signature"),
    ],
)
def test_invalid_ua_assets_reject(name, content, error):
    files = release_files() | UA_FILES | {name: content}
    with pytest.raises(Rejected, match=error):
        load(files, META_PROJECT)


def test_ua_video_duration_is_checked():
    files = release_files() | UA_FILES
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        release = ProjectRelease(client, PROJECT.repo, TAG, assets=metadata(files))
        with pytest.raises(Rejected, match="video_ua.mp4 must be"):
            read_manifest(
                release,
                META_PROJECT,
                NOW,
                "fingerprint",
                lambda video: 12 if video == b"video" else 200,
            )


def test_ua_text_is_kept_verbatim():
    raw = "  Пилип іде.\n\n#бджоли  \n"
    files = release_files() | UA_FILES | {"post_ua.txt": raw.encode()}
    reel, _ = load(files, META_PROJECT)
    assert reel.post_ua == raw


@pytest.mark.parametrize("ua", [True, False])
def test_auto_notice_shows_ua_caption_with_ua_label(monkeypatch, ua):
    from uuid import uuid4

    files = release_files() | (UA_FILES if ua else {})
    project = replace(META_PROJECT, approval="auto")

    def http(request):
        if request.url.host == "api.github.com":
            return scan_page(request, [{"tag_name": TAG, "assets": metadata(files)}])
        return download(files)(request)

    import postpilot.sources.project_release as source

    actual = source.read_manifest
    monkeypatch.setattr(
        source,
        "read_manifest",
        lambda *args, **kw: actual(*args, **kw, probe=lambda _: 9),
    )
    store = Mock()
    store.conn.transaction.side_effect = nullcontext
    store.seen.return_value = False
    store.save_item.return_value = ("new", None)
    store.preview_item_id.return_value = uuid4()
    api = Mock(spec=TelegramApi)
    with httpx.Client(transport=httpx.MockTransport(http)) as client:
        assert scan_projects(Projects((project,)), client, store, Notifier(api, 7), NOW)
    message = api.send_message.call_args.args[1]
    saved = store.save_item.call_args.args[1]
    if ua:
        assert message.endswith(f"Facebook/Instagram\nТочний текст.{UA_LABEL}")
        assert "Канали: facebook, instagram, linkedin-de, threads" in message
    else:
        assert "Facebook/Instagram\n" not in message
        assert saved.channels == ("linkedin-de", "threads")
        assert "Канали: linkedin-de, threads" in message
        assert "Facebook, Instagram пропущено" in message


UA_YOUTUBE = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi", lang="ua")
UA_TIKTOK = Account("tiktok-plitkivtsi", "tiktok", "@plitkivtsi", lang="ua")
UA_PROJECTS_CHANNELS = ("linkedin-de", "youtube-plitkivtsi", "tiktok-plitkivtsi")


def load_ua(files, project):
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        return read_manifest(
            ProjectRelease(client, project.repo, TAG, assets=metadata(files)),
            project,
            NOW,
            "fingerprint",
            lambda _: 12,
            projects=Projects((project,), (UA_YOUTUBE, UA_TIKTOK)),
        )


def test_ua_accounts_take_the_ua_pair_like_meta():
    project = replace(PROJECT, channels=UA_PROJECTS_CHANNELS)
    reel, _ = load_ua(release_files() | UA_FILES, project)
    assert reel.channels is None
    assert reel.post_ua == "Точний текст."
    notice = _notice(
        project, reel, "new", Projects((project,), (UA_YOUTUBE, UA_TIKTOK))
    )
    assert "українське відео й підпис." in notice


def test_without_ua_the_ua_accounts_are_dropped_too():
    project = replace(PROJECT, channels=UA_PROJECTS_CHANNELS)
    reel, _ = load_ua(release_files(), project)
    assert reel.channels == ("linkedin-de",)
    assert reel.meta_skipped


def test_without_ua_and_only_ua_accounts_rejects():
    project = replace(PROJECT, channels=("youtube-plitkivtsi", "tiktok-plitkivtsi"))
    with pytest.raises(Rejected, match="need video_ua.mp4 and post_ua.txt"):
        load_ua(release_files(), project)


def test_ua_youtube_account_title_line_comes_from_post_ua():
    project = replace(PROJECT, channels=UA_PROJECTS_CHANNELS)
    reel, _ = load_ua(release_files() | UA_FILES, project)
    notice = _notice(
        project, reel, "new", Projects((project,), (UA_YOUTUBE, UA_TIKTOK))
    )
    assert ", заголовок: Точний текст." in notice


# T40: `format: long`, a YouTube video of over 3 and up to 15 minutes, YouTube only.
LONG_CHANNELS = ("youtube-plitkivtsi", "tiktok-plitkivtsi", "instagram", "facebook")
LONG_PROJECT = replace(PROJECT, channels=LONG_CHANNELS)
LONG_PROJECTS = Projects((LONG_PROJECT,), (UA_YOUTUBE, UA_TIKTOK))
LONG = MANIFEST | {"format": "long"}


def load_long(files, duration=300, project=LONG_PROJECT, projects=LONG_PROJECTS):
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        return read_manifest(
            ProjectRelease(client, project.repo, TAG, assets=metadata(files)),
            project,
            NOW,
            "fingerprint",
            lambda _: duration,
            projects=projects,
        )


def test_long_release_of_five_minutes_goes_to_youtube_only():
    reel, _ = load_long(release_files(LONG) | UA_FILES)
    assert reel.long
    assert reel.duration == 300
    assert reel.channels == ("youtube-plitkivtsi",)
    assert reel.long_skipped == ("tiktok-plitkivtsi", "instagram", "facebook")
    notice = _notice(LONG_PROJECT, reel, "new", LONG_PROJECTS)
    assert "Канали: youtube-plitkivtsi" in notice
    assert "Формат: довгий, відео YouTube (не Short)." in notice
    assert (
        "tiktok-plitkivtsi (tiktok.com/@plitkivtsi), instagram, facebook пропущено: "
        "довгий формат іде лише на YouTube." in notice
    )
    assert "Facebook, Instagram пропущено" not in notice


@pytest.mark.parametrize("duration", [180.01, 900])
def test_long_release_bounds(duration):
    reel, _ = load_long(release_files(LONG) | UA_FILES, duration)
    assert reel.duration == duration


@pytest.mark.parametrize("duration", [120, 180, 60, 900.01, float("nan")])
def test_long_release_of_three_minutes_or_less_or_over_fifteen_is_refused(duration):
    with pytest.raises(
        Rejected,
        match=r"video.mp4 with format long must be over 180 and at most 900 seconds "
        r"\(up to 180 s YouTube makes a vertical video a Short\)",
    ):
        load_long(release_files(LONG) | UA_FILES, duration)


def test_long_ua_video_is_checked_too():
    files = release_files(LONG) | UA_FILES
    with (
        httpx.Client(transport=httpx.MockTransport(download(files))) as client,
        pytest.raises(Rejected, match="video_ua.mp4 with format long"),
    ):
        read_manifest(
            ProjectRelease(client, PROJECT.repo, TAG, assets=metadata(files)),
            LONG_PROJECT,
            NOW,
            "fingerprint",
            lambda video: 300 if video == b"video" else 120,
            projects=LONG_PROJECTS,
        )


def test_default_release_over_90_seconds_is_still_refused():
    with pytest.raises(Rejected, match="video.mp4 must be 3-90 seconds"):
        load_long(release_files() | UA_FILES, 300)
    reel, _ = load_long(release_files(MANIFEST | {"format": "short"}) | UA_FILES, 12)
    assert not reel.long and reel.long_skipped == ()


def test_long_release_without_a_youtube_channel_is_refused():
    manifest = LONG | {"channels": ["instagram", "facebook"]}
    with pytest.raises(Rejected, match="YouTube only, and no YouTube channel"):
        load_long(release_files(manifest) | UA_FILES)


def test_long_release_on_a_german_youtube_channel_keeps_other_channels_out():
    project = replace(PROJECT, channels=("linkedin-de", "threads", "youtube", "tiktok"))
    reel, _ = load_long(
        release_files(LONG), project=project, projects=Projects((project,))
    )
    assert reel.channels == ("youtube",)
    notice = _notice(project, reel, "new", Projects((project,)))
    assert "linkedin-de, threads, tiktok пропущено: довгий формат" in notice
    assert "Threads skipped" not in notice


@pytest.mark.parametrize(
    ("value", "error"),
    [("Long", "format must be"), (True, "format must be"), ("reel", "format must be")],
)
def test_format_value_is_checked(value, error):
    with pytest.raises(Rejected, match=error):
        load_long(release_files(MANIFEST | {"format": value}) | UA_FILES)


def test_long_video_may_be_larger_than_a_reel():
    files = release_files(LONG) | UA_FILES
    assets = metadata(files)
    for asset in assets:
        if asset["name"] in {"video.mp4", "video_ua.mp4"}:
            asset["size"] = 150_000_000
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        reel, _ = read_manifest(
            ProjectRelease(client, PROJECT.repo, TAG, assets=assets),
            LONG_PROJECT,
            NOW,
            "fingerprint",
            lambda _: 300,
            projects=LONG_PROJECTS,
        )
    assert reel.long
    files = release_files() | UA_FILES
    short = [
        a | {"size": 150_000_000} if a["name"] == "video.mp4" else a
        for a in metadata(files)
    ]
    with (
        httpx.Client(transport=httpx.MockTransport(download(files))) as client,
        pytest.raises(Rejected, match="video.mp4 exceeds 100000000 bytes"),
    ):
        read_manifest(
            ProjectRelease(client, PROJECT.repo, TAG, assets=short),
            LONG_PROJECT,
            NOW,
            "fingerprint",
            lambda _: 12,
            projects=LONG_PROJECTS,
        )


# T43 (history-en N1): accounts with lang "en" publish post_en.txt with an English label.
EN_YOUTUBE = Account(
    "youtube-hearsay",
    "youtube",
    None,
    "Hearsay & Stone · {date}",
    27,
    "AI-generated video",
    "en",
)
EN_TIKTOK = Account(
    "tiktok-hearsay",
    "tiktok",
    "@volodymyr.shemchuk",
    ai_label="AI-generated video",
    lang="en",
)
EN_ONLY = replace(PROJECT, channels=("youtube-hearsay", "tiktok-hearsay"))
EN_MIXED = replace(
    PROJECT, channels=("linkedin-de", "youtube", "youtube-hearsay", "tiktok-hearsay")
)
EN_TEXT = "The stone that heard everything."


def english_files(manifest=None, *, de=False):
    files = release_files(manifest) | {"post_en.txt": EN_TEXT.encode()}
    if not de:
        del files["post_de.txt"]
    return files


def en_projects(project):
    return Projects((project,), (EN_YOUTUBE, EN_TIKTOK, UA_YOUTUBE, UA_TIKTOK))


def load_en(files, project, duration=12):
    with httpx.Client(transport=httpx.MockTransport(download(files))) as client:
        return read_manifest(
            ProjectRelease(client, project.repo, TAG, assets=metadata(files)),
            project,
            NOW,
            "fingerprint",
            lambda _: duration,
            projects=en_projects(project),
        )


def test_english_release_goes_to_the_english_accounts_with_english_label():
    reel, _ = load_en(english_files(), EN_ONLY)
    assert reel.channels is None and reel.post_en == EN_TEXT and reel.post_de == ""
    assert reel.post_threads is None and "post_de.txt" not in reel.assets
    assert reel.assets["post_en.txt"]["sha256"] == sha256(EN_TEXT.encode()).hexdigest()
    notice = _notice(EN_ONLY, reel, "new", en_projects(EN_ONLY))
    assert "англійський підпис і позначка ШІ." in notice
    assert (
        "YouTube youtube-hearsay, заголовок: The stone that heard everything." in notice
    )
    english = _english(reel, EN_ONLY.channels, en_projects(EN_ONLY))
    assert english.count(f"{EN_TEXT}\n\nAI-generated video") == 2
    assert AI_VIDEO_CAPTION_LABEL not in english


def test_english_only_release_drops_the_german_channels_with_the_reason():
    reel, _ = load_en(english_files(), EN_MIXED)
    assert reel.channels == ("youtube-hearsay", "tiktok-hearsay")
    assert reel.de_skipped == ("linkedin-de", "youtube")
    notice = _notice(EN_MIXED, reel, "new", en_projects(EN_MIXED))
    assert "linkedin-de, youtube пропущено: у випуску немає post_de.txt." in notice


def test_release_without_post_en_drops_the_english_accounts_with_the_reason():
    reel, _ = load_en(release_files(), EN_MIXED)
    assert reel.channels == ("linkedin-de", "youtube")
    assert reel.en_skipped == ("youtube-hearsay", "tiktok-hearsay")
    notice = _notice(EN_MIXED, reel, "new", en_projects(EN_MIXED))
    assert "пропущено: у випуску немає post_en.txt." in notice
    assert "youtube-hearsay, " in notice and "tiktok.com/@volodymyr.shemchuk" in notice


def test_release_without_post_en_and_only_english_accounts_rejects():
    with pytest.raises(Rejected, match="need post_en.txt"):
        load_en(release_files(), EN_ONLY)


def test_release_without_any_caption_rejects():
    files = release_files()
    del files["post_de.txt"]
    with pytest.raises(Rejected, match="missing post_de.txt or post_en.txt"):
        load_en(files, EN_ONLY)


def test_both_captions_keep_every_channel():
    reel, _ = load_en(english_files(de=True), EN_MIXED)
    assert reel.channels is None and reel.post_de == "  Exact text.\n"
    assert reel.post_en == EN_TEXT


def test_ua_accounts_never_take_the_english_caption():
    project = replace(PROJECT, channels=("youtube-plitkivtsi", "youtube-hearsay"))
    reel, _ = load_en(english_files(), project)
    # No post_de.txt and no Ukrainian pair: the Ukrainian account goes without it.
    assert reel.channels == ("youtube-hearsay",)


@pytest.mark.parametrize(
    ("ai", "limit"), [(True, 2200 - len(VIDEO_LABEL)), (False, 2200)]
)
def test_post_en_limit_with_tiktok_counts_the_label(ai, limit):
    manifest = MANIFEST | {"ai": ai}
    files = english_files(manifest) | {"post_en.txt": b"a" * limit}
    assert load_en(files, EN_ONLY)[0].post_en == "a" * limit
    files["post_en.txt"] = b"a" * (limit + 1)
    with pytest.raises(Rejected, match="post_en.txt exceeds 2200"):
        load_en(files, EN_ONLY)


def test_title_en_is_the_english_youtube_title():
    files = english_files() | {"title_en.txt": b"Why the stone remembers\n"}
    reel, _ = load_en(files, EN_ONLY)
    assert reel.title_en == "Why the stone remembers"
    assert ", заголовок: Why the stone remembers" in _notice(
        EN_ONLY, reel, "new", en_projects(EN_ONLY)
    )


def test_long_english_video_goes_to_youtube_hearsay_only():
    reel, _ = load_en(english_files(LONG), EN_ONLY, duration=600)
    assert reel.long and reel.channels == ("youtube-hearsay",)
    assert reel.long_skipped == ("tiktok-hearsay",)


# T44 (found by history-en T10): a project whose allowlist holds accounts may name them.
def test_an_account_key_takes_that_account_only():
    reel, _ = load_en(
        english_files(MANIFEST | {"channels": ["youtube-hearsay"]}), EN_ONLY
    )
    assert reel.channels == ("youtube-hearsay",)


def test_a_logical_name_takes_every_account_of_its_network():
    project = replace(
        EN_ONLY, channels=("youtube-hearsay", "youtube-plitkivtsi", "tiktok-hearsay")
    )
    assert _channels(["youtube"], project, "reel") == (
        "youtube-hearsay",
        "youtube-plitkivtsi",
    )
    reel, _ = load_en(english_files(MANIFEST | {"channels": ["youtube"]}), EN_ONLY)
    assert reel.channels == ("youtube-hearsay",)


def test_a_logical_name_in_the_allowlist_stays_that_channel():
    reel, _ = load_en(
        english_files(MANIFEST | {"channels": ["youtube"]}, de=True), EN_MIXED
    )
    assert reel.channels == ("youtube",)


@pytest.mark.parametrize(
    ("channels", "error"),
    [
        (["tiktok-other"], "channel tiktok-other is outside the project's allowlist"),
        (["instagram"], "channel instagram is outside the project's allowlist"),
        (["hearsay"], "unknown channel hearsay"),
        (["youtube", "youtube-hearsay"], "duplicate channel youtube-hearsay"),
        (["youtube-hearsay", "youtube-hearsay"], "duplicate channel youtube-hearsay"),
    ],
)
def test_account_channels_reject_with_the_reason(channels, error):
    with pytest.raises(Rejected, match=error):
        load_en(english_files(MANIFEST | {"channels": channels}), EN_ONLY)


def test_a_project_without_accounts_behaves_as_before():
    reel, _ = load(release_files(MANIFEST | {"channels": ["threads"]}))
    assert reel.channels == ("threads",)
    with pytest.raises(Rejected, match="outside the project's allowlist"):
        load(release_files(MANIFEST | {"channels": ["youtube-hearsay"]}))

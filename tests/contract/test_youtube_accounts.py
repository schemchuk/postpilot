"""T32b: YouTube per account (ADR 027 decisions 4-7)."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest

from postpilot.channels.base import ChannelHeld, UncertainPublication
from postpilot.channels.youtube import YouTubeChannel, YouTubeQuota
from postpilot.config import ConfigError, FacebookSettings, Settings, YouTubeSettings
from postpilot.jobs import tasks
from postpilot.projects import Account, Project, Projects
from postpilot.tokens.store import StoredToken
from postpilot.tokens.youtube import REFRESH_TOKEN_STORAGE_EXPIRY
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL
from postpilot.video.reel import ReelVideo

NOW = datetime(2026, 11, 26, 23, 5, tzinfo=UTC)
SESSION = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=session"
VIDEO = b"123456"
LABEL = "Відео створено ШІ / AI-generated video"
ACCOUNT = Account(
    "youtube-plitkivtsi", "youtube", "@plitkivtsi", "Плітківці · {date}", 23, LABEL
)
CONFIG = YouTubeSettings("client", "secret")


class Upload:
    def __init__(self, *, quota: bool = False) -> None:
        self.inits: list[tuple[str, dict]] = []
        self.quota = quota

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        if request.method == "POST":
            if self.quota:
                return httpx.Response(
                    403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}}
                )
            self.inits.append((token, json.loads(request.content)))
            return httpx.Response(200, headers={"Location": SESSION})
        return httpx.Response(201, json={"id": f"id-{token}"})


def publish(channel: YouTubeChannel, token: str, caption: str, ai: bool = True):
    reel = ReelVideo(VIDEO, caption, 20, ai)
    return channel.publish_with_ref(reel, token, None, Mock(), claimed_at=NOW)


def test_two_accounts_publish_with_own_tokens_titles_category_and_label():
    upload = Upload()
    quota = YouTubeQuota()
    with httpx.Client(transport=httpx.MockTransport(upload)) as client:
        own = YouTubeChannel(client, quota=quota, clock=lambda: NOW)
        extra = YouTubeChannel(client, account=ACCOUNT, quota=quota, clock=lambda: NOW)
        assert (own.name, own.token_provider) == ("youtube", "youtube")
        assert (extra.name, extra.token_provider) == (ACCOUNT.name, ACCOUNT.name)
        caption = f"{'x' * 101}.\n\n{AI_VIDEO_CAPTION_LABEL}"
        assert publish(own, "own-token", caption) == "id-own-token"
        assert publish(extra, "extra-token", caption) == "id-extra-token"
    (own_token, own_body), (extra_token, extra_body) = upload.inits
    assert own_token == "own-token"
    assert own_body["snippet"] == {
        "title": "Volodymyr Shemchuk · 27.11.2026",
        "description": caption,
        "categoryId": "28",
    }
    assert extra_token == "extra-token"
    assert extra_body["snippet"] == {
        "title": "Плітківці · 27.11.2026",
        "description": f"{'x' * 101}.\n\n{LABEL}",
        "categoryId": "23",
    }
    # The platform flag stays as in ADR 026 for every account.
    assert extra_body["status"]["containsSyntheticMedia"] is True


@pytest.mark.parametrize(
    ("caption", "ai", "description"),
    [
        (AI_VIDEO_CAPTION_LABEL, True, LABEL),
        ("Текст.", False, "Текст."),
    ],
)
def test_account_label_only_replaces_the_label_line(caption, ai, description):
    upload = Upload()
    with httpx.Client(transport=httpx.MockTransport(upload)) as client:
        channel = YouTubeChannel(client, account=ACCOUNT, clock=lambda: NOW)
        publish(channel, "t", caption, ai)
    assert upload.inits[0][1]["snippet"]["description"] == description


def test_account_without_own_values_uses_the_defaults():
    upload = Upload()
    bare = Account("youtube-bare", "youtube", "@bare")
    with httpx.Client(transport=httpx.MockTransport(upload)) as client:
        channel = YouTubeChannel(client, account=bare, clock=lambda: NOW)
        caption = f"\n\n{AI_VIDEO_CAPTION_LABEL}".lstrip()
        publish(channel, "t", caption)
    snippet = upload.inits[0][1]["snippet"]
    assert snippet == {
        "title": "Volodymyr Shemchuk · 27.11.2026",
        "description": AI_VIDEO_CAPTION_LABEL,
        "categoryId": "28",
    }


def test_adapter_refuses_a_tiktok_account():
    with pytest.raises(ValueError, match="not a YouTube account"):
        YouTubeChannel(Mock(), account=Account("tiktok-x", "tiktok", "@x"))


def test_quota_on_one_account_holds_every_youtube_account():
    quota = YouTubeQuota()
    with httpx.Client(transport=httpx.MockTransport(Upload(quota=True))) as client:
        own = YouTubeChannel(client, quota=quota)
        extra = YouTubeChannel(client, account=ACCOUNT, quota=quota)
        with pytest.raises(UncertainPublication, match="quota"):
            publish(own, "t", "Text", False)
    assert quota.exceeded
    route = Mock(side_effect=AssertionError("held account must not call YouTube"))
    with httpx.Client(transport=httpx.MockTransport(route)) as client:
        extra = YouTubeChannel(client, account=ACCOUNT, quota=quota)
        with pytest.raises(ChannelHeld):
            publish(extra, "t", "Text", False)
        # A finished upload is still recognised by its saved video ID.
        reel = ReelVideo(VIDEO, "Text", 20, False)
        assert (
            extra.publish_with_ref(reel, "t", "video-id", Mock(), claimed_at=NOW)
            == "video-id"
        )


def test_separate_runs_do_not_share_the_quota_hold():
    first, second = YouTubeQuota(), YouTubeQuota()
    first.exceeded = True
    assert not second.exceeded


# --- Import with --account (ADR 027 decision 4) ---


def import_env(monkeypatch, handle, *, projects=None, channels=None):
    monkeypatch.setenv("YOUTUBE_REFRESH_TOKEN", "refresh")
    monkeypatch.setattr(
        tasks.Projects, "load", lambda: projects or Projects((), (ACCOUNT,))
    )
    store = Mock()
    monkeypatch.setattr(tasks, "TokenStore", Mock(return_value=store))
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    requests = []

    def route(request):
        requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "access"})
        assert request.url.path == "/youtube/v3/channels"
        assert dict(request.url.params) == {"part": "snippet", "mine": "true"}
        assert request.headers["Authorization"] == "Bearer access"
        if channels is not None:
            return channels
        items = [] if handle is None else [{"snippet": {"customUrl": handle}}]
        return httpx.Response(200, json={"items": items})

    client = httpx.Client(transport=httpx.MockTransport(route))
    monkeypatch.setattr(tasks.httpx, "Client", lambda: client)
    return store, requests


@pytest.mark.parametrize("handle", ["@plitkivtsi", "@Plitkivtsi", "plitkivtsi"])
def test_import_saves_the_token_under_the_account(monkeypatch, handle):
    store, requests = import_env(monkeypatch, handle)
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    tasks.youtube_import_token(settings, Mock(), account=ACCOUNT.name)
    store.save.assert_called_once_with(
        ACCOUNT.name, "", REFRESH_TOKEN_STORAGE_EXPIRY, "refresh"
    )
    assert len(requests) == 2


@pytest.mark.parametrize("handle", ["@shemchuk", None])
def test_import_refuses_a_foreign_handle(monkeypatch, handle):
    store, _ = import_env(monkeypatch, handle)
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    with pytest.raises(ValueError, match="not @plitkivtsi"):
        tasks.youtube_import_token(settings, Mock(), account=ACCOUNT.name)
    store.save.assert_not_called()


SCOPE_403 = {
    "error": {
        "code": 403,
        "message": "Request had insufficient authentication scopes.",
        "errors": [{"reason": "insufficientPermissions"}],
        "status": "PERMISSION_DENIED",
        "details": [{"reason": "ACCESS_TOKEN_SCOPE_INSUFFICIENT"}],
    }
}


def test_import_stores_with_a_warning_when_the_scope_cannot_read_the_channel(
    monkeypatch, capsys
):
    store, requests = import_env(
        monkeypatch, None, channels=httpx.Response(403, json=SCOPE_403)
    )
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    tasks.youtube_import_token(settings, Mock(), account=ACCOUNT.name)
    store.save.assert_called_once_with(
        ACCOUNT.name, "", REFRESH_TOKEN_STORAGE_EXPIRY, "refresh"
    )
    assert len(requests) == 2
    out = capsys.readouterr().out
    assert "handle NOT checked" in out and "@plitkivtsi" in out


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}}),
        httpx.Response(403, text="not json"),
        httpx.Response(500, json=SCOPE_403),
    ],
)
def test_import_refuses_other_lookup_failures(monkeypatch, response):
    store, _ = import_env(monkeypatch, None, channels=response)
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    with pytest.raises(tasks.YouTubeRefreshError, match="channel lookup failed"):
        tasks.youtube_import_token(settings, Mock(), account=ACCOUNT.name)
    store.save.assert_not_called()


def test_import_refuses_a_dead_token_before_the_lookup(monkeypatch):
    real_client = httpx.Client
    store, requests = import_env(monkeypatch, "@plitkivtsi")

    def route(request):
        requests.append(request)
        return httpx.Response(400, json={"error": "invalid_grant"})

    client = real_client(transport=httpx.MockTransport(route))
    monkeypatch.setattr(tasks.httpx, "Client", lambda: client)
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    with pytest.raises(tasks.YouTubeRefreshError, match="refresh failed"):
        tasks.youtube_import_token(settings, Mock(), account=ACCOUNT.name)
    store.save.assert_not_called()
    assert len(requests) == 1


@pytest.mark.parametrize("account", ["youtube-unknown", "tiktok-plitkivtsi", "youtube"])
def test_import_refuses_an_undeclared_account(monkeypatch, account):
    tiktok = Account("tiktok-plitkivtsi", "tiktok", "@plitkivtsi")
    store, requests = import_env(
        monkeypatch, "@plitkivtsi", projects=Projects((), (ACCOUNT, tiktok))
    )
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    with pytest.raises(ConfigError, match="not a YouTube account"):
        tasks.youtube_import_token(settings, Mock(), account=account)
    store.save.assert_not_called()
    assert not requests


def test_cli_passes_the_account(monkeypatch):
    from postpilot import cli

    job = Mock()
    monkeypatch.setattr(cli.tasks, "youtube_import_token", job)
    monkeypatch.setattr(cli, "_with_database", lambda job, settings: job(settings, "c"))
    monkeypatch.setattr(cli.Settings, "from_env", Mock(return_value="settings"))
    monkeypatch.setattr(cli, "run_job", lambda name, operation, settings: operation())
    cli.main(["youtube-import-token", "--account", ACCOUNT.name])
    job.assert_called_once_with("settings", "c", account=ACCOUNT.name)


# --- check-tokens per account ---


def test_check_tokens_checks_every_youtube_account(monkeypatch):
    settings = Settings("db", "bot", 1, "key", youtube=CONFIG)
    paused = Account("youtube-paused", "youtube", "@paused")
    monkeypatch.setattr(tasks.Projects, "load", lambda: Projects((), (ACCOUNT, paused)))
    monkeypatch.setattr(tasks, "is_paused", lambda name: name == paused.name)
    store = Mock()
    store.get.side_effect = lambda provider: (
        StoredToken(provider, "", REFRESH_TOKEN_STORAGE_EXPIRY, "refresh")
        if provider == "youtube"
        else None
    )
    state = Mock()
    state.send_token_alert_once.side_effect = lambda provider, day, send: send()
    notifier = Mock()
    monkeypatch.setattr(tasks, "TokenStore", Mock(return_value=store))
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(tasks, "ItemRepo", Mock(return_value=Mock(bot_state=state)))
    monkeypatch.setattr(tasks, "Notifier", Mock(return_value=notifier))
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, json={"access_token": "a"})
        )
    )
    monkeypatch.setattr(tasks.httpx, "Client", lambda: client)

    tasks.check_tokens(settings, Mock())

    assert [call.args[0] for call in store.get.call_args_list] == [
        "youtube",
        ACCOUNT.name,
    ]
    assert [call.args[0] for call in state.send_token_alert_once.call_args_list] == [
        ACCOUNT.name
    ]
    message = notifier.send_alert.call_args.args[0]
    assert message.startswith(
        "youtube-plitkivtsi (youtube.com/@plitkivtsi): token missing"
    )
    assert message.endswith(
        "postpilot youtube-import-token --account youtube-plitkivtsi"
    )


# --- Routing in publish-reels (ADR 027 decisions 3 and 6) ---


@pytest.fixture
def settings():
    return Settings("db", "bot", 1, "key", facebook=FacebookSettings("123"))


def test_extra_account_serves_only_projects_and_reads_its_own_token(
    monkeypatch, settings
):
    settings = replace(settings, youtube=CONFIG)
    conn = Mock()
    conn.transaction.side_effect = nullcontext
    conn.execute.return_value.fetchall.return_value = [(uuid4(),)]
    project = Project("hivewood", "o/hivewood", ("reel",), (ACCOUNT.name,), "auto")
    monkeypatch.setattr(
        tasks.Projects, "load", lambda: Projects((project,), (ACCOUNT,))
    )
    monkeypatch.setattr(tasks, "TokenStore", Mock())
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(tasks, "publish_one", Mock())
    monkeypatch.setattr(tasks, "_publish_items", Mock())
    manager = Mock()
    manager.return_value.access_token.side_effect = lambda: (
        f"access-{manager.call_args.args[3]}"
    )
    monkeypatch.setattr(tasks, "YouTubeTokenManager", manager)

    tasks.publish_reels(settings, conn)

    own, factory = [call.args[0] for call in tasks._publish_items.call_args_list]
    # S3 (own videos from /work) never gets an extra account.
    assert all(ch.name != ACCOUNT.name for ch in own.own_video_channels)
    assert ACCOUNT.name not in own.own_video_held_channels
    youtube = next(ch for ch in factory.project_channels if ch.name == "youtube")
    extra = next(ch for ch in factory.project_channels if ch.name == ACCOUNT.name)
    assert extra.token_provider == ACCOUNT.name
    assert extra._use_release_video
    assert extra._channel is not youtube._channel
    assert extra._channel._quota is youtube._channel._quota
    assert extra._read_token(ACCOUNT.name) == f"access-{ACCOUNT.name}"
    assert youtube._read_token("youtube") == "access-youtube"
    assert factory.token_guard(ACCOUNT.name)


def test_paused_extra_account_gets_no_adapter(monkeypatch, settings):
    settings = replace(settings, youtube=CONFIG)
    conn = Mock()
    conn.transaction.side_effect = nullcontext
    conn.execute.return_value.fetchall.return_value = [(uuid4(),)]
    monkeypatch.setattr(tasks.Projects, "load", lambda: Projects((), (ACCOUNT,)))
    monkeypatch.setattr(tasks, "is_paused", lambda name: name == ACCOUNT.name)
    monkeypatch.setattr(tasks, "TokenStore", Mock())
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(tasks, "publish_one", Mock())
    monkeypatch.setattr(tasks, "_publish_items", Mock())
    monkeypatch.setattr(tasks, "YouTubeTokenManager", Mock())

    tasks.publish_reels(settings, conn)

    _, factory = [call.args[0] for call in tasks._publish_items.call_args_list]
    assert all(ch.name != ACCOUNT.name for ch in factory.project_channels)


@pytest.mark.parametrize(
    ("channel", "table"),
    [
        ("youtube", "video_publications"),
        ("youtube-plitkivtsi", "video_publications"),
        ("tiktok-plitkivtsi", "video_publications"),
        ("instagram-reels", "publications"),
        ("linkedin-de", "publications"),
    ],
)
def test_account_publications_keep_resumable_refs_with_their_network(channel, table):
    from postpilot.store.repo import _publication_table

    assert _publication_table(channel) == table

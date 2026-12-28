"""T32c: TikTok per account (ADR 027 decisions 4-6)."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import parse_qs
from uuid import uuid4

import httpx
import pytest

from postpilot.channels.tiktok import TikTokChannel
from postpilot.config import ConfigError, Settings, TikTokSettings
from postpilot.core.tiktok import TikTokChoice
from postpilot.jobs import tasks
from postpilot.notify.renewal import RenewalHandler
from postpilot.notify.telegram import Notifier
from postpilot.projects import Account, Project, Projects
from postpilot.tokens.store import StoredToken
from postpilot.tokens.tiktok import TikTokTokenManager
from postpilot.video.label import AI_VIDEO_CAPTION_LABEL
from postpilot.video.reel import ReelVideo

NOW = datetime(2026, 11, 30, tzinfo=UTC)
EXPIRES = NOW + timedelta(days=365)
LABEL = "Відео створено ШІ / AI-generated video"
ACCOUNT = Account("tiktok-plitkivtsi", "tiktok", "@plitkivtsi", ai_label=LABEL)
CONFIG = TikTokSettings(
    "production", "key", "secret", "https://example.test/callback/", "import-refresh"
)


class MemoryStore:
    def __init__(self, **tokens: str) -> None:
        self.tokens = {
            provider: StoredToken(provider, "", EXPIRES, refresh)
            for provider, refresh in tokens.items()
        }
        self.saved: list[tuple[str, str]] = []

    def lock_provider(self, provider: str):
        return nullcontext()

    def get(self, provider: str) -> StoredToken | None:
        return self.tokens.get(provider)

    def save(self, provider, access, expires_at, refresh) -> None:
        self.saved.append((provider, refresh))
        self.tokens[provider] = StoredToken(provider, access, expires_at, refresh)


class TikTokApi:
    """Rotates every refresh token and answers user/info for the token's owner."""

    def __init__(self, username: str | None = "plitkivtsi") -> None:
        self.username = username
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == "/v2/oauth/token/":
            form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
            source = form.get("refresh_token") or form["code"]
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{source}",
                    "refresh_token": f"rotated-{source}",
                    "refresh_expires_in": 31536000,
                    "open_id": f"open-{source}",
                    "scope": "user.info.basic,user.info.profile,video.upload,video.publish",
                },
            )
        assert request.url.path == "/v2/user/info/"
        fields = request.url.params["fields"]
        if "username" in fields and self.username is None:
            return httpx.Response(
                401, json={"error": {"code": "scope_not_authorized", "message": ""}}
            )
        user = {"open_id": "open", "display_name": "Плітківці"}
        if "username" in fields:
            user["username"] = self.username
        return httpx.Response(
            200, json={"data": {"user": user}, "error": {"code": "ok"}}
        )


def manager(store, client, account: Account | None = None) -> TikTokTokenManager:
    if account is None:
        return TikTokTokenManager(CONFIG, store, client, lambda: NOW)
    return TikTokTokenManager(
        CONFIG, store, client, lambda: NOW, account.name, account.handle
    )


# --- Tokens per account (decision 4) ---


def test_two_accounts_refresh_and_rotate_independently():
    store = MemoryStore(**{"tiktok": "own", ACCOUNT.name: "extra"})
    api = TikTokApi()
    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        assert manager(store, client).access_token() == "access-own"
        assert manager(store, client, ACCOUNT).access_token() == "access-extra"
        assert manager(store, client, ACCOUNT).access_token() == "access-rotated-extra"
    assert store.saved == [
        ("tiktok", "rotated-own"),
        (ACCOUNT.name, "rotated-extra"),
        (ACCOUNT.name, "rotated-rotated-extra"),
    ]
    assert store.tokens["tiktok"].refresh_token == "rotated-own"
    # Refreshing a token never asks who owns it; only consent and import do.
    assert all(r.url.path == "/v2/oauth/token/" for r in api.requests)


def renewal_handler(store, client, api):
    nonces, active = Mock(), set()
    nonces.save_oauth_nonce.side_effect = active.add
    nonces.consume_oauth_nonce.side_effect = lambda nonce: (
        nonce in active and active.remove(nonce) is None
    )
    renewed = Mock()
    handler = RenewalHandler(
        {
            "tiktok": manager(store, client),
            ACCOUNT.name: manager(store, client, ACCOUNT),
        },
        b"key",
        api,
        renewed,
        state_store=nonces,
        clock=lambda: NOW,
    )
    return handler, renewed


def renew(handler, api) -> str:
    assert handler.handle_message(1, 2, f"/renew {ACCOUNT.name}")
    button = api.send_message.call_args.args[2]["inline_keyboard"][0][0]
    assert button["text"] == "Оновити токен TikTok @plitkivtsi"
    (state,) = parse_qs(httpx.URL(button["url"]).query.decode())["state"]
    assert state.startswith(f"{ACCOUNT.name}.")
    return state


def test_renew_for_an_account_writes_only_its_token():
    store = MemoryStore(tiktok="own")
    telegram = Mock()
    with httpx.Client(transport=httpx.MockTransport(TikTokApi())) as client:
        handler, renewed = renewal_handler(store, client, telegram)
        state = renew(handler, telegram)
        assert handler.handle_message(1, 3, f"/renew code-1 {state}")
    assert store.saved == [(ACCOUNT.name, "rotated-code-1")]
    assert store.tokens["tiktok"].refresh_token == "own"
    assert telegram.send_message.call_args.args[1] == (
        "Токен TikTok @plitkivtsi оновлено до 2027-11-30"
    )
    renewed.assert_called_once_with(ACCOUNT.name)


def test_renew_refuses_a_consent_of_another_tiktok_user():
    store = MemoryStore()
    telegram = Mock()
    with httpx.Client(transport=httpx.MockTransport(TikTokApi("shemchuk"))) as client:
        handler, renewed = renewal_handler(store, client, telegram)
        state = renew(handler, telegram)
        assert handler.handle_message(1, 3, f"/renew code-1 {state}")
    assert store.saved == []
    assert telegram.send_message.call_args.args[1] == (
        "Токен не оновився. Візьми нове посилання для оновлення."
    )
    renewed.assert_not_called()


# --- Import with --account ---


def import_env(monkeypatch, api: TikTokApi, projects: Projects | None = None):
    store = MemoryStore()
    monkeypatch.setattr(tasks, "TokenStore", Mock(return_value=store))
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(
        tasks.Projects, "load", lambda: projects or Projects((), (ACCOUNT,))
    )
    client = httpx.Client(transport=httpx.MockTransport(api))
    monkeypatch.setattr(tasks.httpx, "Client", lambda: client)
    return store


@pytest.mark.parametrize("username", ["plitkivtsi", "Plitkivtsi"])
def test_import_saves_the_token_under_the_account(monkeypatch, capsys, username):
    store = import_env(monkeypatch, TikTokApi(username))
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    tasks.tiktok_import_token(settings, Mock(), account=ACCOUNT.name)
    assert store.saved == [(ACCOUNT.name, "rotated-import-refresh")]
    assert capsys.readouterr().out.startswith(
        f"{ACCOUNT.name}: open_id=open-import-refresh, name=Плітківці, "
    )


def test_import_refuses_another_tiktok_user(monkeypatch):
    store = import_env(monkeypatch, TikTokApi("shemchuk"))
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    with pytest.raises(Exception, match="belongs to @shemchuk, not @plitkivtsi"):
        tasks.tiktok_import_token(settings, Mock(), account=ACCOUNT.name)
    assert store.saved == []


def test_import_without_username_scope_shows_the_display_name(monkeypatch, capsys):
    # user.info.basic has no username; the import then prints the name to check by eye.
    store = import_env(monkeypatch, TikTokApi(None))
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    tasks.tiktok_import_token(settings, Mock(), account=ACCOUNT.name)
    assert store.saved == [(ACCOUNT.name, "rotated-import-refresh")]
    assert "name=Плітківці" in capsys.readouterr().out


@pytest.mark.parametrize("account", ["tiktok-unknown", "youtube-plitkivtsi", "tiktok"])
def test_import_refuses_an_undeclared_account(monkeypatch, account):
    youtube = Account("youtube-plitkivtsi", "youtube", "@plitkivtsi")
    api = TikTokApi()
    store = import_env(monkeypatch, api, Projects((), (ACCOUNT, youtube)))
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    with pytest.raises(ConfigError, match="not a TikTok account"):
        tasks.tiktok_import_token(settings, Mock(), account=account)
    assert store.saved == []
    assert not api.requests


def test_import_without_account_keeps_its_meaning(monkeypatch):
    api = TikTokApi()
    store = import_env(monkeypatch, api)
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    tasks.tiktok_import_token(settings, Mock())
    assert store.saved == [("tiktok", "rotated-import-refresh")]
    assert [r.url.path for r in api.requests] == ["/v2/oauth/token/"]


def test_cli_passes_the_account(monkeypatch):
    from postpilot import cli

    job = Mock()
    monkeypatch.setattr(cli.tasks, "tiktok_import_token", job)
    monkeypatch.setattr(cli, "_with_database", lambda job, settings: job(settings, "c"))
    monkeypatch.setattr(cli.Settings, "from_env", Mock(return_value="settings"))
    monkeypatch.setattr(cli, "run_job", lambda name, operation, settings: operation())
    cli.main(["tiktok-import-token", "--account", ACCOUNT.name])
    job.assert_called_once_with("settings", "c", account=ACCOUNT.name)


# --- Adapter per account (decisions 5 and 6) ---


class Upload:
    def __init__(self) -> None:
        self.inits: list[tuple[str, str, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/creator_info/query/"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "privacy_level_options": ["SELF_ONLY"],
                        "comment_disabled": False,
                        "duet_disabled": False,
                        "stitch_disabled": False,
                        "max_video_post_duration_sec": 600,
                        "creator_nickname": "Плітківці",
                    },
                    "error": {"code": "ok"},
                },
            )
        if path.endswith("/init/"):
            token = request.headers["Authorization"].removeprefix("Bearer ")
            self.inits.append((token, path, json.loads(request.content)))
            return httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": f"id-{token}",
                        "upload_url": "https://open-upload.tiktokapis.com/upload",
                    },
                    "error": {"code": "ok"},
                },
            )
        if path.endswith("/status/fetch/"):
            status = "PUBLISH_COMPLETE" if "direct" in str(self.inits) else None
            status = status or "SEND_TO_USER_INBOX"
            return httpx.Response(
                200, json={"data": {"status": status}, "error": {"code": "ok"}}
            )
        return httpx.Response(201)


CAPTION = f"Плітківці, серія 1\n\n{AI_VIDEO_CAPTION_LABEL}"


def reel(choice: TikTokChoice | None = None) -> ReelVideo:
    return ReelVideo(b"123456", CAPTION, 20, True, tiktok=choice)


def test_inbox_drafts_use_each_accounts_token_and_label():
    upload = Upload()
    with httpx.Client(transport=httpx.MockTransport(upload)) as client:
        own = TikTokChannel(client, clock=lambda: NOW)
        extra = TikTokChannel(client, account=ACCOUNT, clock=lambda: NOW)
        assert (own.name, own.token_provider, own.handle) == ("tiktok", "tiktok", None)
        assert (extra.name, extra.token_provider) == (ACCOUNT.name, ACCOUNT.name)
        assert extra.handle == "@plitkivtsi"
        save = Mock()
        assert (
            own.publish_with_ref(reel(), "own", None, save, claimed_at=NOW) == "id-own"
        )
        assert (
            extra.publish_with_ref(reel(), "extra", None, save, claimed_at=NOW)
            == "id-extra"
        )
    assert [token for token, _, _ in upload.inits] == ["own", "extra"]
    # Volodymyr's own TikTok keeps the caption byte for byte.
    assert own.caption("id-own") == CAPTION
    assert extra.caption("id-extra") == f"Плітківці, серія 1\n\n{LABEL}"


def test_direct_post_title_carries_the_account_label_and_is_aigc():
    upload = Upload()
    with httpx.Client(transport=httpx.MockTransport(upload)) as client:
        extra = TikTokChannel(client, account=ACCOUNT, mode="direct", clock=lambda: NOW)
        extra.publish_with_ref(
            reel(TikTokChoice("SELF_ONLY")), "extra", None, Mock(), claimed_at=NOW
        )
    ((_, path, body),) = upload.inits
    assert path.endswith("/video/init/")
    assert body["post_info"]["title"] == f"Плітківці, серія 1\n\n{LABEL}"
    assert body["post_info"]["is_aigc"] is True


def test_adapter_refuses_a_youtube_account():
    with pytest.raises(ValueError, match="not a TikTok account"):
        TikTokChannel(Mock(), account=Account("youtube-x", "youtube", "@x"))


def test_draft_notice_names_the_account():
    api = Mock()
    Notifier(api, 1).send_tiktok_draft(
        "text", channel="tiktok-plitkivtsi (tiktok.com/@plitkivtsi)"
    )
    assert api.send_message.call_args.args[1].startswith(
        "tiktok-plitkivtsi (tiktok.com/@plitkivtsi): відео у вхідних TikTok"
    )
    Notifier(api, 1).send_tiktok_draft("text")
    assert api.send_message.call_args.args[1].startswith(
        "tiktok: відео у вхідних TikTok"
    )


def test_draft_button_opens_the_account_profile():
    # A bare @handle in Telegram text links to a Telegram user that does not exist.
    api = Mock()
    Notifier(api, 1).send_tiktok_draft("text", channel="x", handle="@plitkivtsi")
    button = api.send_message.call_args.args[2]["inline_keyboard"][0][0]
    assert button["url"] == "https://www.tiktok.com/@plitkivtsi"
    Notifier(api, 1).send_tiktok_draft("text")
    button = api.send_message.call_args.args[2]["inline_keyboard"][0][0]
    assert button["url"] == "https://www.tiktok.com/"


# --- Routing in publish-reels and check-tokens ---


def test_extra_account_serves_only_projects_and_reads_its_own_token(monkeypatch):
    settings = Settings("db", "bot", 1, "key", tiktok=replace(CONFIG, mode="direct"))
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
    monkeypatch.setattr(tasks, "scan_projects", Mock())
    settings_store = Mock()
    monkeypatch.setattr(tasks, "TikTokSettingsStore", Mock(return_value=settings_store))
    token_manager = Mock()
    token_manager.return_value.access_token.side_effect = lambda: (
        f"access-{token_manager.call_args.args[4]}"
    )
    monkeypatch.setattr(tasks, "TikTokTokenManager", token_manager)

    tasks.publish_reels(settings, conn)

    own, factory = [call.args[0] for call in tasks._publish_items.call_args_list]
    # S3 (own videos from /work) never gets an extra account.
    assert all(ch.name != ACCOUNT.name for ch in own.own_video_channels)
    tiktok = next(ch for ch in factory.project_channels if ch.name == "tiktok")
    extra = next(ch for ch in factory.project_channels if ch.name == ACCOUNT.name)
    assert extra.token_provider == ACCOUNT.name
    assert extra._use_release_video
    assert extra._channel.mode == "direct"
    assert extra._read_token(ACCOUNT.name) == f"access-{ACCOUNT.name}"
    assert tiktok._read_token("tiktok") == "access-tiktok"
    # TikTok choices are read per (item, channel).
    item_id = uuid4()
    extra._tiktok_choice(item_id, NOW)
    settings_store.get.assert_called_with(item_id, NOW, channel=ACCOUNT.name)
    tiktok._tiktok_choice(item_id, NOW)
    settings_store.get.assert_called_with(item_id, NOW, channel="tiktok")


def test_paused_extra_account_gets_no_adapter(monkeypatch):
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    conn = Mock()
    conn.transaction.side_effect = nullcontext
    conn.execute.return_value.fetchall.return_value = [(uuid4(),)]
    monkeypatch.setattr(tasks.Projects, "load", lambda: Projects((), (ACCOUNT,)))
    monkeypatch.setattr(tasks, "is_paused", lambda name: name == ACCOUNT.name)
    monkeypatch.setattr(tasks, "TokenStore", Mock())
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(tasks, "publish_one", Mock())
    monkeypatch.setattr(tasks, "_publish_items", Mock())
    monkeypatch.setattr(tasks, "scan_projects", Mock())
    monkeypatch.setattr(tasks, "TikTokTokenManager", Mock())

    tasks.publish_reels(settings, conn)

    _, factory = [call.args[0] for call in tasks._publish_items.call_args_list]
    assert all(ch.name != ACCOUNT.name for ch in factory.project_channels)


def test_check_tokens_prompts_renewal_for_a_missing_account_token(monkeypatch):
    settings = Settings("db", "bot", 1, "key", tiktok=CONFIG)
    monkeypatch.setattr(tasks.Projects, "load", lambda: Projects((), (ACCOUNT,)))
    store = MemoryStore()  # Neither TikTok account has a token yet.
    state = Mock()
    state.send_token_alert_once.side_effect = lambda provider, day, send: send()
    state.send_renewal_prompt_once.side_effect = lambda provider, day, send: send()
    api = Mock()
    monkeypatch.setattr(tasks, "TokenStore", Mock(return_value=store))
    monkeypatch.setattr(tasks, "TokenCipher", Mock())
    monkeypatch.setattr(tasks, "ItemRepo", Mock(return_value=Mock(bot_state=state)))
    monkeypatch.setattr(tasks, "TelegramApi", Mock(return_value=api))
    monkeypatch.setattr(tasks, "_now", lambda: NOW)

    tasks.check_tokens(settings, Mock())

    # Volodymyr's own TikTok stays optional; the declared account is named with its handle.
    assert [c.args[0] for c in state.send_token_alert_once.call_args_list] == [
        ACCOUNT.name
    ]
    assert [c.args[0] for c in state.send_renewal_prompt_once.call_args_list] == [
        ACCOUNT.name
    ]
    alert, prompt = [c.args for c in api.send_message.call_args_list]
    assert alert[1] == "tiktok-plitkivtsi (tiktok.com/@plitkivtsi): токена немає"
    assert prompt[1].startswith("Оновити токен TikTok @plitkivtsi.")

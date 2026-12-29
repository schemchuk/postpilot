import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from functools import cache, partial
from math import ceil
from pathlib import Path
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
from psycopg import Connection, Error
from psycopg.rows import TupleRow

from postpilot.ai.advisor import AdvisorModel, generate_advice
from postpilot.ai.client import ClaudeClient, TextModel
from postpilot.ai.humanizer import humanize_post
from postpilot.ai.prompts import (
    POST_SYSTEM_PROMPT,
    SERIES_SYSTEM_PROMPT,
    generation_message,
)
from postpilot.channels.base import (
    ChannelError,
    TransientChannelError,
)
from postpilot.channels.buffer_tiktok import BUFFER_PROVIDER, BufferTikTokChannel
from postpilot.channels.facebook_reels import FacebookReelsChannel
from postpilot.channels.factory import (
    FactoryAssets,
    FactoryLinkedInChannel,
    FactoryReelsChannel,
    FactoryThreadsChannel,
)
from postpilot.channels.instagram_reels import InstagramReelsChannel
from postpilot.channels.linkedin import LINKEDIN_TEXT_CHANNELS, LinkedInChannel
from postpilot.channels.linkedin_video import LinkedInRenderChannel
from postpilot.channels.own_video_reels import OwnVideoReelsChannel
from postpilot.channels.paused import is_paused
from postpilot.channels.registry import build_channels, build_own_video_channels
from postpilot.channels.threads import ThreadsChannel
from postpilot.channels.tiktok import TikTokChannel
from postpilot.channels.youtube import YouTubeChannel, YouTubeQuota
from postpilot.config import ConfigError, HeyGenSettings, Settings
from postpilot.core.approval import (
    ProjectApprovalError,
    ProjectDailyLimitError,
    ProjectDisabledError,
)
from postpilot.core.limits import LINKEDIN_TEXT_LIMIT
from postpilot.core.models import Item, PublicationStatus
from postpilot.core.networks import network_of
from postpilot.core.publisher import ChannelResult, Publisher
from postpilot.core.repo_safety import check_repo, finalize_links
from postpilot.core.states import IllegalTransition, ItemState
from postpilot.engagement.drafts import ReplyDrafter
from postpilot.engagement.job import (
    collect_github,
    collect_linkedin,
    collect_threads,
    poll_engagement_sources,
)
from postpilot.engagement.store import EngagementStore
from postpilot.engagement.threads import ThreadsEngagementClient, ThreadsReplyClient
from postpilot.jobs.edits import apply_due_edits, release_cover
from postpilot.jobs.replies import post_due_replies
from postpilot.links.shortio import ShortioClient, tracked_link
from postpilot.links.store import LinkStore
from postpilot.notify.approval import ApprovalHandler
from postpilot.notify.handles import account_label
from postpilot.notify.poller import drain_inbox
from postpilot.notify.renewal import RenewalHandler
from postpilot.notify.summary import Release, all_done, publish_summary
from postpilot.notify.telegram import Notifier, TelegramApi, TelegramError
from postpilot.projects import Projects, ProjectsConfigError
from postpilot.sources.github import (
    PROMPT_COMMIT_LIMIT,
    GitHubClient,
    GitHubError,
    pick_project,
)
from postpilot.sources.own_video import OwnVideoInbox
from postpilot.sources.project_release import scan_projects
from postpilot.sources.series import SeriesStore
from postpilot.sources.telegram import TelegramInbox
from postpilot.stats import StatsStore
from postpilot.store.bot_state import BotState
from postpilot.store.own_videos import OwnVideo, OwnVideoStore
from postpilot.store.project_edits import ProjectEditStore
from postpilot.store.project_items import ProjectItemStore
from postpilot.store.project_replies import ProjectReplyStore
from postpilot.store.repo import ItemRepo
from postpilot.store.tiktok_settings import TikTokSettingsStore
from postpilot.store.update_inbox import UpdateInbox
from postpilot.store.weekly import WeeklyDraft, WeeklyStore
from postpilot.tokens import service
from postpilot.tokens.base import TokenManager, days_left
from postpilot.tokens.crypto import TokenCipher
from postpilot.tokens.facebook import PAGE_TOKEN_STORAGE_LIFETIME, token_is_valid
from postpilot.tokens.instagram import token_expiry
from postpilot.tokens.linkedin import LinkedInTokenManager
from postpilot.tokens.store import TokenStore
from postpilot.tokens.threads import TOKEN_LIFETIME, ThreadsTokenManager
from postpilot.tokens.tiktok import TikTokTokenError, TikTokTokenManager
from postpilot.tokens.youtube import (
    REFRESH_TOKEN_STORAGE_EXPIRY,
    YouTubeRefreshError,
    YouTubeScopeError,
    YouTubeTokenManager,
)
from postpilot.trace import error_fields, trace
from postpilot.video.buffer import BufferAPIError, BufferClient
from postpilot.video.heygen import HeyGenClient
from postpilot.video.pipeline import render_one
from postpilot.video.publications import LINKEDIN_VIDEO_CHANNELS, VideoPublicationStore
from postpilot.video.publisher import RenderChannel, VideoChannel, alert, publish_one
from postpilot.video.store import VideoStore
from postpilot.video.tiktok import CreatorInfo, TikTokAPIError, TikTokClient, UploadPlan

logger = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(UTC)


def _managers(
    settings: Settings, store: TokenStore, client: httpx.Client
) -> dict[str, TokenManager]:
    managers: dict[str, TokenManager] = {}
    if (linkedin := settings.linkedin) is not None:
        managers["linkedin"] = LinkedInTokenManager(
            linkedin.client_id,
            linkedin.client_secret,
            linkedin.redirect_uri,
            list(linkedin.scopes),
            store,
            client,
            _now,
        )
    if (threads := settings.threads) is not None:
        managers["threads"] = ThreadsTokenManager(
            threads.app_id,
            threads.app_secret,
            threads.redirect_uri,
            store,
            client,
            _now,
        )
    if settings.tiktok is not None:
        managers["tiktok"] = TikTokTokenManager(settings.tiktok, store, client, _now)
        # ADR 027 decision 4: /renew and check-tokens reach every declared TikTok account.
        for account in _load_projects().extra_accounts():
            if account.network == "tiktok" and not is_paused(account.name):
                managers[account.name] = TikTokTokenManager(
                    settings.tiktok, store, client, _now, account.name, account.handle
                )
    return managers


def _load_projects() -> Projects:
    try:
        return Projects.load()
    except ProjectsConfigError as error:
        logger.warning("Project configuration invalid: %s", error)
        return Projects()


def _read_token(
    settings: Settings, conn: Connection[TupleRow], provider: str
) -> str | None:
    token = TokenStore(conn, TokenCipher(settings.token_encryption_key)).get(provider)
    if token is None or days_left(token.expires_at, _now()) <= 0:
        return None
    return token.access_token


def tiktok_creator_source(
    settings: Settings,
    conn: Connection[TupleRow],
    client: httpx.Client,
    read_access: Callable[[], str | None] | None = None,
) -> Callable[[], CreatorInfo | None] | None:
    config = settings.tiktok
    if config is None or config.mode != "direct" or is_paused("tiktok"):
        return None

    @cache
    def creator() -> CreatorInfo | None:
        try:
            if read_access is not None:
                access = read_access()
            elif settings.token_encryption_key:
                store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
                access = TikTokTokenManager(config, store, client, _now).access_token()
            else:
                access = None
            if access:
                return TikTokClient(client, access).creator_info()
        except (TikTokTokenError, TikTokAPIError):
            pass
        logger.warning("TikTok creator settings unavailable")
        return None

    return creator


_TEXT_TARGETS = tuple(
    name
    for name in (*LINKEDIN_TEXT_CHANNELS, ThreadsChannel.name)
    if not is_paused(name)
)
_INSTAGRAM_TARGET = InstagramReelsChannel.name
_REELS_TARGETS = tuple(
    name
    for name in (
        _INSTAGRAM_TARGET,
        FacebookReelsChannel.name,
        YouTubeChannel.name,
        TikTokChannel.name,
    )
    if not is_paused(name)
)


def _excluded_own_video_channels(store: OwnVideoStore, item_id: UUID) -> set[str]:
    video = store.get_by_item(item_id)
    if video is None:
        return set()
    if not video.has_description:
        return {*LINKEDIN_TEXT_CHANNELS, ThreadsChannel.name}
    return set() if video.reels_eligible else set(_REELS_TARGETS)


def _publisher(
    settings: Settings, repo: ItemRepo, client: httpx.Client
) -> Publisher | None:
    read_token = partial(_read_token, settings, repo.conn)

    channels = build_channels(settings, read_token, client)
    if not channels:
        logger.warning("no channels configured")
        return None
    store = OwnVideoStore(repo.conn)
    api = TelegramApi(settings.telegram_bot_token, client=client)

    def get_video(item_id: UUID) -> OwnVideo:
        video = store.get_by_item(item_id)
        if video is None:
            raise ChannelError("Own video is unavailable")
        return video

    def fetch_video(item_id: UUID) -> bytes:
        return api.download_file(api.get_file(get_video(item_id).file_id))

    own_video_channels = build_own_video_channels(
        channels,
        fetch_video=fetch_video,
        ai_generated=lambda item_id: get_video(item_id).ai_generated,
    )
    configured = {channel.name for channel in own_video_channels}
    missing_text_targets = tuple(
        name for name in _TEXT_TARGETS if name not in configured
    )
    return Publisher(
        repo,
        channels,
        token_guard=lambda provider: bool(read_token(provider)),
        own_video_channels=own_video_channels,
        own_video_held_channels=(*missing_text_targets, *_REELS_TARGETS),
        own_video_excluded_channels=partial(_excluded_own_video_channels, store),
    )


class _ChannelPublishingFailed(RuntimeError):
    pass


def _publish_items(
    publisher: Publisher,
    item_ids: Iterable[UUID],
    *,
    on_result: Callable[[UUID, str, ChannelResult], None] | None = None,
    notifier: Notifier | None = None,
    on_project_hold: Callable[[UUID, ProjectApprovalError], None] | None = None,
    on_item_done: Callable[[UUID], None] | None = None,
) -> None:
    failed = False
    for item_id in item_ids:
        try:
            report = publisher.publish_item(item_id)
        except ProjectApprovalError as error:
            logger.warning("Project item %s held: %s", item_id, error)
            if on_project_hold is not None:
                on_project_hold(item_id, error)
        except IllegalTransition:
            item = publisher.repo.get_item(item_id)
            if item is None or item.state != ItemState.PUBLISHED:
                raise
        else:
            if notifier is not None and report.transitioned_to_failed:
                item = publisher.repo.get_item(item_id)
                if item is not None:
                    notifier.send_publish_failure(
                        item, publisher.repo.list_publications(item_id)
                    )
            for name, result in report.channels.items():
                failed |= result.outcome == "failed"
                if on_result is not None:
                    on_result(item_id, name, result)
            if on_item_done is not None:
                on_item_done(item_id)
    if failed:
        raise _ChannelPublishingFailed("Channel publishing failed")


def poll_engagement(settings: Settings, conn: Connection[TupleRow]) -> None:
    store = EngagementStore(conn)
    purge_failed = False
    try:
        purged = store.purge_personal_data(_now())
    except Exception:  # noqa: BLE001 - isolate purge failures and keep event data private
        purge_failed = True
        logger.warning("Engagement data purge failed")
    else:
        logger.info("Engagement rows purged: %s", purged)

    token_lookup_failed = False
    try:
        token = _read_token(settings, conn, "threads")
    except Exception:  # noqa: BLE001 - isolate token lookup from LinkedIn and Telegram
        token = None
        token_lookup_failed = True

    if (
        not settings.github_owner
        and settings.imap is None
        and not token
        and not token_lookup_failed
    ):
        logger.warning("No engagement sources configured")
        if purge_failed:
            raise RuntimeError("Engagement data purge failed")
        return
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        sources: dict[str, Callable[[], int]] = {}
        drafts_unavailable = False
        if (settings.imap is not None or token) and not settings.anthropic_api_key:
            if not settings.github_owner:
                raise ConfigError("ANTHROPIC_API_KEY is required for engagement")
            drafts_unavailable = True
            logger.warning("ANTHROPIC_API_KEY is required for comment monitoring")
        if (settings.imap is not None or token) and settings.anthropic_api_key:
            drafter = ReplyDrafter(ClaudeClient(settings.anthropic_api_key))
            if settings.imap is not None:
                sources["linkedin"] = partial(
                    collect_linkedin, settings.imap, BotState(conn), store, drafter
                )
            if token:
                sources["threads"] = partial(
                    collect_threads,
                    ThreadsEngagementClient(client, token),
                    store,
                    drafter,
                )

        if settings.github_owner:
            sources["github"] = partial(
                collect_github,
                GitHubClient(
                    settings.github_owner, settings.github_token, client=client
                ),
                settings.github_owner,
                BotState(conn),
                store,
            )
        api = TelegramApi(settings.telegram_bot_token, client=client)
        poll_engagement_sources(
            sources,
            store,
            api,
            settings.telegram_chat_id,
            source_failed=token_lookup_failed or purge_failed or drafts_unavailable,
        )


PUBLISH_PROJECTS_WORKFLOW = "publish-projects.yml"


def _dispatch_publish_projects(client: httpx.Client, token: str | None) -> None:
    """Start publish-projects now (T38) with the workflow's own token. Without it or
    GITHUB_REPOSITORY (local runs) or on any GitHub error the item stays PUBLISHING and
    the next scheduled run publishes it."""
    repository = os.environ.get("GITHUB_REPOSITORY")
    if not token or not repository:
        logger.info("publish-projects not dispatched: no workflow token")
        return
    try:
        response = client.post(
            f"https://api.github.com/repos/{repository}/actions/workflows/"
            f"{PUBLISH_PROJECTS_WORKFLOW}/dispatches",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={"ref": "main"},
            timeout=10,
        )
        response.raise_for_status()
    except httpx.HTTPError as error:
        logger.warning(
            "publish-projects dispatch failed (%s); the next run publishes",
            type(error).__name__,
        )


def poll_telegram(settings: Settings, conn: Connection[TupleRow]) -> None:
    repo = ItemRepo(conn)
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    api = TelegramApi(settings.telegram_bot_token)

    notifier = Notifier(api, settings.telegram_chat_id)

    def publish(item_ids: Iterable[UUID]) -> None:
        publisher = _publisher(settings, repo, client)
        if publisher is not None:
            _publish_items(publisher, item_ids, notifier=notifier)

    def release_held_items(provider: str) -> None:
        publish(repo.list_unfinished_item_ids())

    def retry_item(item_id: UUID) -> None:
        item = repo.get_item(item_id)
        if item is not None and item.source == "project":
            # Project reels publish in publish-projects (ffmpeg); start it now, not at :00 (T38).
            _dispatch_publish_projects(client, settings.github_token)
            return
        try:
            publish([item_id])
        except _ChannelPublishingFailed:
            logger.warning(
                "Channel publishing failed after Telegram retry (item %s)", item_id
            )

    with httpx.Client() as client:
        renewal = RenewalHandler(
            _managers(settings, store, client),
            settings.token_encryption_key.encode(),
            api,
            release_held_items,
            state_store=repo.bot_state,
        )
        model = (
            ClaudeClient(settings.anthropic_api_key)
            if settings.anthropic_api_key
            else None
        )
        read_threads_token = partial(_read_token, settings, conn, "threads")

        def threads_reply_client() -> ThreadsReplyClient | None:
            token = read_threads_token()
            return ThreadsReplyClient(client, token) if token else None

        weekly = WeeklyStore(conn)
        recovered = set()
        for interrupted in weekly.list_interrupted():
            assert interrupted.item_id is not None
            try:
                item = repo.transition(
                    interrupted.item_id,
                    ItemState.AWAITING_APPROVAL,
                    expected_state=ItemState.DRAFT,
                )
                recovered.add(item.id)
                try:
                    notifier.send_alert(
                        "Переписування перервано, залишено попередню чернетку"
                    )
                finally:
                    _weekly_preview(notifier, repo, item, interrupted)
            except Exception as error:  # noqa: BLE001 - continue processing updates
                logger.warning(
                    "Regeneration recovery failed (%s)", type(error).__name__
                )

        tiktok_creator = tiktok_creator_source(settings, conn, client)
        handler = ApprovalHandler(
            repo,
            api,
            settings.telegram_chat_id,
            on_regenerate=partial(
                _regenerate_weekly, settings, repo, weekly, notifier, model
            ),
            on_retry=retry_item,
            recovered_regenerations=recovered,
            series=SeriesStore(conn),
            github_factory=partial(
                GitHubClient,
                settings.github_owner,
                settings.github_token,
                client=client,
            ),
            github_owner=settings.github_owner,
            renewal=renewal,
            inbox=TelegramInbox(repo, api, model),
            own_video=OwnVideoInbox(repo, api, model, tiktok_creator=tiktok_creator),
            tiktok_settings=TikTokSettingsStore(conn)
            if tiktok_creator is not None
            else None,
            video_store=VideoStore(conn),
            project_store=ProjectItemStore(conn),
            engagement=EngagementStore(conn),
            stats=StatsStore(conn),
            threads_reply_client=threads_reply_client,
            drafter=ReplyDrafter(model) if model is not None else None,
            projects=_load_projects,
        )
        drain_inbox(UpdateInbox(conn), handler, raise_errors=True)

        try:
            item_ids = repo.list_approved_item_ids(source="telegram")
            if settings.linkedin is not None:
                item_ids += repo.list_approved_item_ids(source="own_video")
                item_ids += repo.list_unfinished_item_ids(source="own_video")
            if (
                item_ids
                and (publisher := _publisher(settings, repo, client)) is not None
            ):
                _publish_items(publisher, item_ids, notifier=notifier)
        finally:
            if handler.advice_chat_id is not None:
                _send_profile_advice(
                    settings, repo.bot_state, api, handler.advice_chat_id, model, client
                )


def _send_profile_advice(
    settings: Settings,
    state: BotState,
    api: TelegramApi,
    chat_id: int,
    model: AdvisorModel | None,
    client: httpx.Client,
) -> None:
    try:
        profile = state.get_linkedin_profile()
        if not profile:
            api.send_message(
                chat_id, "Профіль не збережено. Спершу надішли /profile <текст>."
            )
        elif model is None:
            api.send_message(chat_id, "Для порад щодо профілю потрібен ключ ШІ.")
        else:
            github = GitHubClient(
                settings.github_owner, settings.github_token, client=client
            )
            advice = generate_advice(model, github, settings.github_owner, profile)
            api.send_document(
                chat_id,
                f"profile-advice-{_now().date().isoformat()}.md",
                advice.encode("utf-8"),
                caption="Поради щодо профілю",
            )
    except Exception as error:  # noqa: BLE001 - advisory failures must not fail the poll
        logger.warning("Profile advisor failed (%s)", type(error).__name__)
        try:
            api.send_message(chat_id, "Порад не вийшло")
        except Exception as reply_error:  # noqa: BLE001 - best-effort failure reply
            logger.warning(
                "Profile advisor reply failed (%s)", type(reply_error).__name__
            )


def validate_video_settings(settings: Settings) -> tuple[HeyGenSettings, str]:
    if settings.heygen is None:
        raise ConfigError(
            "HEYGEN_API_KEY, HEYGEN_AVATAR_ID and HEYGEN_VOICE_ID are required"
        )
    if not settings.anthropic_api_key:
        raise ConfigError("ANTHROPIC_API_KEY is required")
    return settings.heygen, settings.anthropic_api_key


def render_video(
    settings: Settings, conn: Connection[TupleRow], *, retry: bool
) -> None:
    heygen_settings, api_key = validate_video_settings(settings)
    heygen = HeyGenClient(heygen_settings)
    try:
        render_one(
            VideoStore(conn),
            ItemRepo(conn),
            heygen,
            ClaudeClient(api_key),
            Notifier(
                TelegramApi(settings.telegram_bot_token), settings.telegram_chat_id
            ),
            _now,
            cap=settings.video_monthly_cap,
            min_balance=settings.video_min_balance_usd,
            retry=retry,
        )
    finally:
        heygen.close()


def _reel_channels(settings: Settings, client: httpx.Client) -> list[VideoChannel]:
    channels: list[VideoChannel] = []
    if settings.facebook is not None:
        channels.append(FacebookReelsChannel(settings.facebook, client))
    if settings.instagram is not None:
        channels.append(InstagramReelsChannel(settings.instagram, client))
    return channels


def _own_video_reel_publisher(
    repo: ItemRepo,
    channels: list[VideoChannel],
    api: TelegramApi,
    read_token: Callable[[str], str | None],
    *,
    tiktok_settings: TikTokSettingsStore | None = None,
) -> Publisher:
    store = OwnVideoStore(repo.conn)
    return Publisher(
        repo,
        [],
        own_video_channels=[
            OwnVideoReelsChannel(
                channel,
                store.get_by_item,
                api,
                read_token,
                caption_limit=2200 if channel.name == _INSTAGRAM_TARGET else None,
                tiktok_choice=tiktok_settings.get
                if tiktok_settings is not None and channel.name == TikTokChannel.name
                else None,
            )
            for channel in channels
        ],
        own_video_held_channels=(*_TEXT_TARGETS, *_REELS_TARGETS),
        own_video_excluded_channels=partial(_excluded_own_video_channels, store),
    )


def publish_reels(
    settings: Settings, conn: Connection[TupleRow], *, retry: bool = False
) -> None:
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))

    with httpx.Client() as client:
        repo = ItemRepo(conn)
        api = TelegramApi(settings.telegram_bot_token, client=client)
        notifier = Notifier(api, settings.telegram_chat_id)
        notify = notifier.send_alert
        now = _now()

        def daily_notice(key: str, message: str) -> None:
            day = _now().astimezone(ZoneInfo("Europe/Berlin")).date()
            try:
                repo.bot_state.send_daily_once(key, day, partial(notify, message))
            except TelegramError:
                logger.warning("Telegram project notice failed")

        def project_hold(item_id: UUID, error: ProjectApprovalError) -> None:
            if isinstance(error, ProjectDisabledError):
                return  # Disabled projects already have a project-wide notice.
            if isinstance(error, ProjectDailyLimitError):
                daily_notice(f"projects:daily_limit:{item_id}", str(error))
            else:
                daily_notice(
                    f"projects:held:{item_id}",
                    f"Допис проєкту {item_id.hex[:8]} чекає: {error}",
                )

        project_items = ProjectItemStore(conn)
        config_invalid = False
        try:
            projects = Projects.load()
        except ProjectsConfigError as error:
            config_invalid = True
            logger.warning("Project configuration invalid: %s", error)
            daily_notice(
                "projects:config",
                "Публікацію проєктів зупинено: config/projects.toml хибний.",
            )
            projects = Projects()
        for project in projects:
            if not project.enabled:
                daily_notice(
                    f"projects:disabled:{project.key}",
                    f"Проєкт {project.key} вимкнено",
                )
        youtube_tokens: dict[str, str | None] = {}
        tiktok_tokens: dict[str, str | None] = {}

        def read_token(provider: str) -> str | None:
            if provider == BUFFER_PROVIDER:
                return settings.buffer.api_key if settings.buffer else None
            account = projects.account(provider)
            if account is not None and account.network == "youtube":
                if provider not in youtube_tokens and settings.youtube is not None:
                    youtube_tokens[provider] = None
                    try:
                        youtube_tokens[provider] = YouTubeTokenManager(
                            settings.youtube, store, client, provider
                        ).access_token()
                    except YouTubeRefreshError as error:
                        logger.warning("%s", error)
                return youtube_tokens.get(provider)
            if account is not None and account.network == "tiktok":
                if provider not in tiktok_tokens and settings.tiktok is not None:
                    tiktok_tokens[provider] = None
                    try:
                        tiktok_tokens[provider] = TikTokTokenManager(
                            settings.tiktok, store, client, _now, provider
                        ).access_token()
                    except TikTokTokenError as error:
                        logger.warning("%s", error)
                return tiktok_tokens.get(provider)
            token = store.get(provider)
            return token.access_token if token and token.expires_at > _now() else None

        scan_projects(
            projects,
            client,
            project_items,
            notifier,
            now,
            token=settings.github_token,
            tiktok_creator=tiktok_creator_source(
                settings, conn, client, partial(read_token, "tiktok")
            ),
        )

        reel_channels = _reel_channels(settings, client)
        channels: list[VideoChannel | RenderChannel] = list(reel_channels)
        if settings.linkedin is not None:
            token_source = partial(read_token, LinkedInChannel.token_provider)
            channels.extend(
                LinkedInRenderChannel(
                    LinkedInChannel(
                        name,
                        lang,
                        token_source,
                        client,
                        settings.linkedin.version,
                        video_marker=True,
                    ),
                    repo,
                )
                for name, lang in LINKEDIN_VIDEO_CHANNELS.items()
                if not is_paused(name)
            )
        publish_one(
            VideoPublicationStore(conn),
            VideoStore(conn),
            channels,
            read_token,
            notify,
            retry=retry,
        )

        youtube_quota = YouTubeQuota()
        if settings.youtube is not None and not is_paused(YouTubeChannel.name):
            reel_channels.append(
                YouTubeChannel(client, quota=youtube_quota, clock=_now)
            )
        # ADR 027 decision 3: extra accounts serve only projects that list them.
        account_channels: list[VideoChannel] = [
            YouTubeChannel(client, account=account, quota=youtube_quota, clock=_now)
            for account in projects.extra_accounts()
            if account.network == "youtube"
            and settings.youtube is not None
            and not is_paused(account.name)
        ]
        tiktoks: dict[str, TikTokChannel] = {}
        tiktok_settings = None
        if settings.tiktok is not None and settings.tiktok.mode == "direct":
            tiktok_settings = TikTokSettingsStore(conn)
        # ADR 031: an account with a Buffer channel is posted by Buffer, else a draft.
        buffered = settings.buffer.tiktok_channels if settings.buffer else {}
        for account in projects.accounts("tiktok"):
            if is_paused(account.name):
                continue
            destination = (
                reel_channels
                if account.name == TikTokChannel.name
                else account_channels
            )
            if account.name in buffered:
                destination.append(
                    BufferTikTokChannel(
                        client, account, buffered[account.name], clock=_now
                    )
                )
            elif settings.tiktok is not None:
                tiktoks[account.name] = TikTokChannel(
                    client, account=account, mode=settings.tiktok.mode, clock=_now
                )
                destination.append(tiktoks[account.name])
        permalinks = {
            channel.name: channel.permalink
            for channel in (*reel_channels, *account_channels)
        }

        def notify_result(
            item_id: UUID, name: str, result: ChannelResult, *, links: bool = True
        ) -> None:
            if result.outcome == "skipped" and result.error is not None:
                alert(notify, f"{name}: пропущено, {result.error}.")
            if result.outcome == "published":
                for publication in repo.list_publications(item_id):
                    if (
                        publication.channel == name
                        and publication.remote_id is not None
                    ):
                        if (tiktok := tiktoks.get(name)) is not None:
                            # ADR 027 decision 5: result lines name the account handle.
                            label = account_label(name, "tiktok", tiktok.handle)
                            caption = tiktok.caption(publication.remote_id)
                            if caption is None:
                                alert(notify, f"{label}: опубліковано")
                            else:
                                # The tiktok channel keeps its notice unchanged.
                                options: dict[str, Any] = (
                                    {} if label == "tiktok" else {"channel": label}
                                )
                                if tiktok.handle:
                                    options["handle"] = tiktok.handle
                                if tiktok.mode == "direct":
                                    options["fallback"] = True
                                alert(
                                    partial(notifier.send_tiktok_draft, **options),
                                    caption,
                                )
                        elif links:
                            link = permalinks[name](publication.remote_id)
                            alert(notify, f"{name}: опубліковано {link}".rstrip())
                        break

        own_video_failed = False
        if reel_channels:
            publisher = _own_video_reel_publisher(
                repo, reel_channels, api, read_token, tiktok_settings=tiktok_settings
            )
            item_ids = repo.list_approved_item_ids(source="own_video")
            item_ids += repo.list_unfinished_item_ids(source="own_video")
            try:
                _publish_items(
                    publisher,
                    dict.fromkeys(item_ids),
                    on_result=notify_result,
                    notifier=notifier,
                )
            except _ChannelPublishingFailed:
                own_video_failed = True

        edits_failed = False
        if not config_invalid:
            # ADR 029 decisions 4, 6: edits share the YouTube channels and their quota.
            try:
                apply_due_edits(
                    ProjectEditStore(conn),
                    projects,
                    {
                        channel.name: channel
                        for channel in (*reel_channels, *account_channels)
                        if isinstance(channel, YouTubeChannel)
                    },
                    read_token,
                    partial(release_cover, client, projects),
                    notifier,
                    _now(),
                )
            # Reels still publish; the job fails at the end so the run shows red.
            except Exception as error:  # noqa: BLE001
                edits_failed = True
                logger.warning("Applying edits failed (%s)", type(error).__name__)

        replies_failed = False
        if not config_invalid:
            # ADR 030 decisions 3-5: replies share the YouTube channels and their quota.
            try:
                post_due_replies(
                    ProjectReplyStore(conn),
                    projects,
                    {
                        channel.name: channel
                        for channel in (*reel_channels, *account_channels)
                        if isinstance(channel, YouTubeChannel)
                    },
                    read_token,
                    notifier,
                    _now(),
                )
            # Reels still publish; the job fails at the end so the run shows red.
            except Exception as error:  # noqa: BLE001
                replies_failed = True
                logger.warning("Posting replies failed (%s)", type(error).__name__)

        due = [] if config_invalid else project_items.list_due_item_ids(_now())
        if due:
            assets = FactoryAssets(project_items, client, projects)
            targets: list[
                FactoryLinkedInChannel | FactoryThreadsChannel | FactoryReelsChannel
            ] = [
                FactoryReelsChannel(
                    channel,
                    read_token,
                    assets,
                    caption_limit=2200 if channel.name == _INSTAGRAM_TARGET else None,
                    use_release_video=network_of(channel.name) in {"youtube", "tiktok"},
                    tiktok_choice=partial(tiktok_settings.get, channel=channel.name)
                    if tiktok_settings is not None
                    and network_of(channel.name) == "tiktok"
                    else None,
                    ua_account=channel.name in projects.ua_channels(),
                    en_account=channel.name in projects.en_channels(),
                )
                for channel in (*reel_channels, *account_channels)
            ]
            if settings.linkedin is not None:
                targets.extend(
                    FactoryLinkedInChannel(
                        LinkedInChannel(
                            name, lang, token_source, client, settings.linkedin.version
                        ),
                        assets,
                    )
                    for name, lang in LINKEDIN_VIDEO_CHANNELS.items()
                    if lang == "de" and not is_paused(name)
                )
            targets.append(
                FactoryThreadsChannel(partial(read_token, "threads"), client, assets)
            )
            permalinks.update({channel.name: channel.permalink for channel in targets})

            def handle(channel: str) -> str | None:
                account = projects.account(channel)
                return account.handle if account is not None else None

            def send_summary(item_id: UUID) -> None:
                # T47: one Ukrainian message once every channel of the release is done.
                publications = repo.list_publications(item_id)
                reel = project_items.get_by_item(item_id)
                published = sum(
                    row.status == PublicationStatus.PUBLISHED for row in publications
                )
                # Nothing out: the failure notice with Retry / Skip says it all.
                if reel is None or not published or not all_done(publications):
                    return
                release = Release(
                    reel.title_de or reel.title_en or reel.id, reel.project, reel.id
                )
                text = publish_summary(
                    release,
                    publications,
                    lambda channel, remote_id: (
                        permalinks[channel](remote_id) if channel in permalinks else ""
                    ),
                    handle,
                )
                try:
                    repo.bot_state.send_once(
                        # A retry that brings out more channels sends it again.
                        f"summary:{item_id}:{published}",
                        partial(notify, text),
                    )
                except Exception as error:  # noqa: BLE001 - isolate Telegram failures
                    logger.warning("Release summary failed (%s)", type(error).__name__)

            _publish_items(
                Publisher(
                    repo,
                    [],
                    project_channels=list(targets),
                    project_item=project_items.get_by_item,
                    projects=projects,
                    project_exclusions=lambda reel: (
                        {"threads"} if reel.threads_skipped else set()
                    ),
                    project_lock=project_items.lock_item,
                    now=_now,
                    token_guard=lambda provider: bool(read_token(provider)),
                ),
                due,
                on_result=partial(notify_result, links=False),
                notifier=notifier,
                on_project_hold=project_hold,
                on_item_done=send_summary,
            )
        if own_video_failed:
            raise _ChannelPublishingFailed("Channel publishing failed")
        if edits_failed:
            raise _ChannelPublishingFailed("Applying edits failed")
        if replies_failed:
            raise _ChannelPublishingFailed("Posting replies failed")


def check_tokens(settings: Settings, conn: Connection[TupleRow]) -> None:
    if (
        settings.linkedin is None
        and settings.threads is None
        and settings.facebook is None
        and settings.instagram is None
        and settings.youtube is None
        and settings.tiktok is None
        and settings.buffer is None
    ):
        return
    state = ItemRepo(conn).bot_state
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    notifier = Notifier(
        TelegramApi(settings.telegram_bot_token), settings.telegram_chat_id
    )
    now = _now()
    with httpx.Client() as client:
        for provider, config in (
            ("facebook", settings.facebook),
            ("instagram", settings.instagram),
        ):
            if config is None:
                continue
            token = store.get(provider)
            message = None
            if token is not None and provider == "instagram":
                remaining = days_left(token.expires_at, now)
                if remaining <= 0:
                    message = "токена немає або він недійсний"
                elif remaining <= 14:
                    message = f"токен спливає за {ceil(remaining)} дн.; імпортуй його заново вручну"
            try:
                if token is None or not token_is_valid(
                    config, client, token.access_token
                ):
                    message = (
                        "токена сторінки немає або він недійсний"
                        if provider == "facebook"
                        else "токена немає або він недійсний"
                    )
            except TransientChannelError:
                logger.warning("%s token validation unavailable", provider)
            if message is not None:
                state.send_token_alert_once(
                    provider,
                    now.date(),
                    partial(notifier.send_alert, f"{provider}: {message}"),
                )
        if settings.youtube is not None:
            try:
                projects = Projects.load()
            except ProjectsConfigError as error:
                logger.warning("Project configuration invalid: %s", error)
                projects = Projects()
            extra = projects.extra_accounts()
            for account in projects.accounts("youtube"):
                if account.name != "youtube" and is_paused(account.name):
                    continue
                if account in extra and account.handle is None:
                    # T43: a channel not opened yet; its handle and token come later.
                    continue
                try:
                    YouTubeTokenManager(
                        settings.youtube, store, client, account.name
                    ).access_token()
                except YouTubeRefreshError:
                    label = account.name
                    command = "postpilot youtube-import-token"
                    if account.handle is not None:
                        label = account_label(account.name, "youtube", account.handle)
                        command += f" --account {account.name}"
                    state.send_token_alert_once(
                        account.name,
                        now.date(),
                        partial(
                            notifier.send_alert,
                            f"{label}: токена немає або він не оновився; повтори локальну "
                            'згоду з docs/runbook.md ("YouTube Shorts setup"), '
                            f"потім запусти {command}",
                        ),
                    )
        if settings.buffer is not None:
            api = BufferClient(client, settings.buffer.api_key)
            # Two accounts may share one Buffer channel: one check, one alert.
            channels = {
                channel_id: name
                for name, channel_id in settings.buffer.tiktok_channels.items()
            }
            for channel_id, name in channels.items():
                try:
                    if api.channel(channel_id).connected:
                        continue
                    problem = (
                        "Buffer втратив доступ до акаунта TikTok; під'єднай його знову: "
                        "https://publish.buffer.com/settings/channels"
                    )
                except BufferAPIError as error:
                    if error.uncertain:
                        logger.warning("Buffer check unavailable")
                        continue
                    problem = str(error)
                state.send_token_alert_once(
                    f"{BUFFER_PROVIDER}:{name}",
                    now.date(),
                    partial(notifier.send_alert, f"{name}: {problem}"),
                )
        managers = _managers(settings, store, client)
        report = service.check_tokens(
            managers.values(), notifier.send_alert, state, now
        )
        for provider, status in report.statuses.items():
            # A declared extra account without a token holds its projects: prompt for it.
            if provider == "tiktok" and status == "missing":
                continue
            if status in {"expiring", "expired", "refresh_failed", "missing"}:
                state.send_renewal_prompt_once(
                    provider,
                    now.date(),
                    partial(
                        service.issue_renewal_prompt,
                        managers[provider],
                        settings.token_encryption_key.encode(),
                        state,
                        notifier,
                        now,
                    ),
                )


_DRAFT_FIELDS = ("decision", "repo", "post_de", "post_uk", "reason")
_DRAFT_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        **{field: {"type": "string"} for field in _DRAFT_FIELDS},
        "decision": {"type": "string", "enum": ["post", "skip"]},
    },
    "required": list(_DRAFT_FIELDS),
    "additionalProperties": False,
}


class _WeeklyGenerationError(RuntimeError):
    """A fixed, safe label for the generation step that failed."""


def _generate_weekly(
    model: TextModel,
    system: str,
    payload: dict[str, object],
    name: str,
    url: str,
    allowed: bool,
    warnings: list[str] | None = None,
) -> tuple[str, str] | str:
    try:
        response = model.complete(system, generation_message(payload), _DRAFT_SCHEMA)
    except Exception:  # noqa: BLE001 - keep model errors out of job alerts
        raise _WeeklyGenerationError("generation (AI request)") from None
    try:
        draft = json.loads(response)
    except (TypeError, ValueError, RecursionError):
        raise _WeeklyGenerationError("generation (invalid JSON)") from None
    if (
        not isinstance(draft, dict)
        or draft.keys() != set(_DRAFT_FIELDS)
        or not all(isinstance(value, str) for value in draft.values())
        or draft["decision"] not in ("post", "skip")
    ):
        raise _WeeklyGenerationError("generation (invalid response)")
    if draft["repo"] != name:
        raise _WeeklyGenerationError("generation (wrong repo)")
    if draft["decision"] == "skip":
        if reason := str(draft["reason"]).strip():
            return reason
        raise _WeeklyGenerationError("generation (missing skip reason)")

    texts = _finalize_weekly_texts((draft["post_de"], draft["post_uk"]), url, allowed)
    trace("draft-weekly", "generated", de_chars=len(texts[0]), ua_chars=len(texts[1]))
    for index, (lang, model_lang) in enumerate((("de", "de"), ("ua", "uk"))):
        try:
            # ADR 021 amendment 2026-12-02: the reviewer is a soft gate for S1 too.
            humanized = humanize_post(
                model, texts[index], model_lang, payload, soft=True
            )
        except Exception:  # noqa: BLE001 - keep model errors out of job alerts
            raise _WeeklyGenerationError(f"humanizer ({lang})") from None
        texts[index] = humanized.text
        if humanized.soft_score is not None and warnings is not None:
            warnings.append(
                f"Humanizer {lang.upper()}: не пройдено "
                f"(оцінка {humanized.soft_score}), перевір текст"
            )
        trace(
            "draft-weekly",
            "humanized",
            lang=lang,
            chars=len(texts[index]),
            soft_score=humanized.soft_score,
        )
    _check_weekly_lengths(texts)
    return texts[0], texts[1]


def _finalize_weekly_texts(
    variants: tuple[str, str], url: str, allowed: bool
) -> list[str]:
    texts = []
    for lang, text in zip(("de", "ua"), variants, strict=True):
        try:
            texts.append(finalize_links(text, url, allowed).strip())
        except ValueError:
            raise _WeeklyGenerationError(f"link validation ({lang})") from None
    _check_weekly_lengths(texts)
    return texts


def _check_weekly_lengths(texts: list[str]) -> None:
    for lang, text in zip(("de", "ua"), texts, strict=True):
        if not text or len(text) > LINKEDIN_TEXT_LIMIT:
            raise _WeeklyGenerationError(f"length ({lang})")


def _weekly_links(
    settings: Settings,
    conn: Connection[TupleRow],
    repo: ItemRepo,
    item: Item,
    name: str,
    url: str,
    allowed: bool,
) -> None:
    if not allowed or settings.shortio is None:
        return
    exact_url = re.compile(r"(?<![\w/])" + re.escape(url) + r"(?![\w./?#%&=~-])")
    shortio = ShortioClient(settings.shortio)
    try:
        for variant in repo.get_variants(item.id):
            if exact_url.search(variant.text):
                short = tracked_link(
                    shortio,
                    LinkStore(conn),
                    url,
                    name,
                    variant.lang,
                    item_id=item.id,
                    strict_storage=item.state == ItemState.DRAFT,
                )
                repo.update_variant_text(
                    item.id,
                    variant.lang,
                    exact_url.sub(short.replace("\\", "\\\\"), variant.text),
                    expected_state=item.state,
                )
                trace(
                    "draft-weekly",
                    "short-link",
                    item=item.id,
                    lang=variant.lang,
                    link=short,
                )
            else:
                trace("draft-weekly", "no-repo-url", item=item.id, lang=variant.lang)
    finally:
        shortio.close()


def _weekly_preview(
    notifier: Notifier,
    repo: ItemRepo,
    item: Item,
    row: WeeklyDraft,
    warnings: list[str] | None = None,
) -> None:
    source = row.facts.get("source_details")
    if warnings is None:
        stored = row.facts.get("humanizer_warnings")
        warnings = [str(line) for line in stored] if isinstance(stored, list) else []
    notifier.send_preview(
        item,
        repo.get_variants(item.id),
        source_details="\n".join(
            (source if isinstance(source, str) else "", *warnings)
        ).strip(),
    )


def _regenerate_weekly(
    settings: Settings,
    repo: ItemRepo,
    weekly: WeeklyStore,
    notifier: Notifier,
    model: TextModel | None,
    item_id: UUID,
) -> None:
    row = None
    warnings: list[str] | None = None
    awaiting, draft = ItemState.AWAITING_APPROVAL, ItemState.DRAFT
    step = "stored facts"
    alert = None
    try:
        try:
            row = weekly.get_by_item(item_id)
            if row is None:
                repo.transition(item_id, awaiting, expected_state=draft)
                notifier.send_alert("Цей допис переписати не можна")
                return
            assert row.repo is not None
            facts = row.facts
            if facts.get("prompt") == "planned" or model is None:
                alert = (
                    "Заплановану частину переписати не можна"
                    if facts.get("prompt") == "planned"
                    else "Переписати не можна"
                )
                item = repo.transition(item_id, awaiting, expected_state=draft)
            else:
                payload = facts.get("payload")
                if not isinstance(payload, dict):
                    metadata = {
                        "prompt",
                        "repo_url",
                        "link_allowed",
                        "link_reasons",
                        "source_details",
                    }
                    payload = {
                        key: value
                        for key, value in facts.items()
                        if key not in metadata
                    }
                inferred = (
                    "series" if {"part", "previous_parts"} & payload.keys() else "post"
                )
                prompt = facts.get("prompt", inferred)
                system = {"series": SERIES_SYSTEM_PROMPT, "post": POST_SYSTEM_PROMPT}[
                    str(prompt)
                ]
                url = facts.get("repo_url")
                if not isinstance(url, str):
                    url = f"https://github.com/{settings.github_owner}/{row.repo}"
                allowed = facts["link_allowed"] is True
                step = "generation"
                warnings = []
                result = _generate_weekly(
                    model, system, payload, row.repo, url, allowed, warnings
                )
                if isinstance(result, str):
                    raise _WeeklyGenerationError("model skip")
                step = "storage"
                with weekly.conn.transaction():
                    repo.update_variant_text(
                        item_id, "de", result[0], expected_state=draft
                    )
                    repo.update_variant_text(
                        item_id, "ua", result[1], expected_state=draft
                    )
                    current = repo.get_item(item_id)
                    assert current is not None
                    step = "short links"
                    _weekly_links(
                        settings, weekly.conn, repo, current, row.repo, url, allowed
                    )
                    step = "storage"
                    item = repo.transition(item_id, awaiting, expected_state=draft)
        except Exception as error:  # noqa: BLE001 - restore the previous draft
            logger.warning("Regeneration failed (%s)", type(error).__name__)
            item = repo.transition(item_id, awaiting, expected_state=draft)
            if isinstance(error, _WeeklyGenerationError):
                step = str(error)
            alert = f"Переписати не вдалося, залишено попередню чернетку ({step})"

        if alert:
            try:
                notifier.send_alert(alert)
            except TelegramError:
                logger.warning("Regeneration alert failed (TelegramError)")
        if row is not None:
            _weekly_preview(notifier, repo, item, row, warnings)
        else:
            notifier.send_preview(item, repo.get_variants(item.id))
    except Exception as error:  # noqa: BLE001 - allow the poll to handle other updates
        logger.warning("Regeneration follow-up failed (%s)", type(error).__name__)


def draft_weekly(settings: Settings, conn: Connection[TupleRow]) -> None:
    now = _now().astimezone(ZoneInfo("Europe/Berlin"))
    week = now.date() - timedelta(days=now.weekday())
    weekly = WeeklyStore(conn)
    existing = weekly.get(week)
    trace(
        "draft-weekly",
        "week",
        week=week,
        berlin_now=now.isoformat(timespec="minutes"),
        existing=existing.outcome if existing else None,
        item=existing.item_id if existing else None,
    )
    if existing is not None:
        if existing.outcome == "drafted" and existing.item_id is not None:
            repo = ItemRepo(conn)
            item = repo.get_item(existing.item_id)
            if item is not None and item.state == ItemState.AWAITING_APPROVAL:
                with httpx.Client(timeout=30) as client:
                    notifier = Notifier(
                        TelegramApi(settings.telegram_bot_token, client=client),
                        settings.telegram_chat_id,
                    )
                    _weekly_preview(notifier, repo, item, existing)
                print(f"draft-weekly: week {week} preview resent")
                return
        print(f"draft-weekly: week {week} already handled ({existing.outcome})")
        return
    series_store = SeriesStore(conn)
    series = series_store.get_active()
    planned = series_store.planned_part(series) if series is not None else None
    trace(
        "draft-weekly",
        "series",
        active=series.repo if series else None,
        series_id=series.id if series else None,
        part=series.part if series else None,
        total=series.total_parts if series else None,
        planned=planned is not None,
        planned_de_chars=len(planned[0]) if planned else None,
        planned_ua_chars=len(planned[1]) if planned else None,
    )
    api_key = settings.anthropic_api_key
    if planned is None and not api_key:
        raise ConfigError("ANTHROPIC_API_KEY is required for draft-weekly")

    since = now.astimezone(UTC) - timedelta(days=7)
    with httpx.Client(timeout=30) as client:
        github = GitHubClient(
            settings.github_owner, settings.github_token, client=client
        )
        notifier = Notifier(
            TelegramApi(settings.telegram_bot_token, client=client),
            settings.telegram_chat_id,
        )
        if series is not None:
            name = series.repo
            meta = github.get_repo(name)
            if meta is None:
                raise GitHubError("Active series repository was not found.")
            commits = github.recent_commits(name, since, allow_empty_repo=True)
            trace(
                "draft-weekly", "source", mode="series", repo=name, commits=len(commits)
            )
        else:
            active = github.list_active_repos(since, public_only=True)
            posted = sorted(series_store.posted_repos())
            chosen = pick_project(active, posted, None)
            trace(
                "draft-weekly",
                "pick",
                active=[project.meta.name for project in active],
                posted=len(posted),
                chosen=chosen,
            )
            if chosen is None:
                excluded = sorted(project.meta.name for project in active)
                weekly.record_outcome(
                    week, "no_activity", None, {"excluded_repos": excluded}
                )
                message = "Цього тижня допису немає: немає нового публічного проєкту з комітами."
                if excluded:
                    message += f"\nАктивні, про них уже був допис: {', '.join(excluded)}. Продовжити один можна через /series."
                notifier.send_alert(message)
                return
            name = chosen
            project = next(project for project in active if project.meta.name == name)
            meta, commits = project.meta, project.commits

        safety = check_repo(github, name)
        trace(
            "draft-weekly",
            "link-check",
            repo=name,
            allowed=safety.allowed,
            reasons=list(safety.reasons),
        )
        url = f"https://github.com/{settings.github_owner}/{name}"
        source = f"Джерело: {name}"
        if series is not None:
            source += f" · частина {series.part}"
            if series.total_parts is not None:
                source += f"/{series.total_parts}"
        payload: dict[str, object]
        warnings: list[str] = []
        try:
            if planned is not None:
                assert series is not None
                prompt = "planned"
                source += " · запланований текст"
                payload = {
                    "repo": name,
                    "part": series.part,
                    "total_parts": series.total_parts,
                }
                de, ua = _finalize_weekly_texts(planned, url, safety.allowed)
                result: tuple[str, str] | str = (de, ua)
            else:
                prompt = "series" if series else "post"
                repo_facts: dict[str, object] = {
                    "name": name,
                    "description": meta.description,
                    "language": meta.language,
                    "visibility": meta.visibility,
                    "readme_excerpt": github.get_readme_excerpt(name, 1500),
                }
                if safety.allowed:
                    repo_facts["url"] = url
                if series is not None:
                    system = SERIES_SYSTEM_PROMPT
                    payload = {
                        "repo": repo_facts,
                        "part": series.part,
                        "total_parts": series.total_parts,
                        "recent_commits": commits[:PROMPT_COMMIT_LIMIT],
                        "commit_count": len(commits),
                        "previous_parts": [
                            {
                                "part": part.part,
                                "post_de": part.text_de,
                                "post_uk": part.text_ua,
                            }
                            for part in series_store.history(series)
                        ],
                    }
                else:
                    system = POST_SYSTEM_PROMPT
                    payload = {
                        "projects": [
                            {
                                **repo_facts,
                                "commits": commits[:PROMPT_COMMIT_LIMIT],
                                "commit_count": len(commits),
                            }
                        ],
                        "week": week.isoformat(),
                        "recently_posted": posted,
                    }

                assert api_key
                model = ClaudeClient(api_key)
                result = _generate_weekly(
                    model, system, payload, name, url, safety.allowed, warnings
                )
        except _WeeklyGenerationError as error:
            trace("draft-weekly", "generation-failed", step=str(error))
            raise RuntimeError(f"Weekly draft failed: {error}") from None
        facts: dict[str, object] = {
            "payload": payload,
            "prompt": prompt,
            "repo_url": url,
            "link_allowed": safety.allowed,
            "link_reasons": safety.reasons,
        }
        if isinstance(result, str):
            reason = result
            trace("draft-weekly", "model-skip", repo=name, reason_chars=len(reason))
            message = f"Цього тижня допису немає ({name}): {reason}"
            with conn.transaction():
                weekly.record_outcome(
                    week, "skipped", name, {**facts, "reason": reason}
                )
                if series is not None and series_store.complete(series_id=series.id):
                    message += f"\nСерію про {name} завершено."
                    if (following := series_store.get_active()) is not None:
                        message += f"\nПочато наступну серію: {following.repo}."
            notifier.send_alert(message)
            return

        link_status = (
            "посилання дозволено"
            if safety.allowed
            else f"посилання заблоковано: {', '.join(safety.reasons)}"
        )
        source_details = f"{source} · комітів: {len(commits)} · {link_status}"
        facts["source_details"] = source_details
        if warnings:
            facts["humanizer_warnings"] = warnings
        repo = ItemRepo(conn)
        with conn.transaction():
            item = weekly.create_drafted(
                week,
                name,
                series.id if series else None,
                series.part if series else None,
                facts,
                *result,
            )
            weekly.expire_older(item.id)
            _weekly_links(settings, conn, repo, item, name, url, safety.allowed)
        trace(
            "draft-weekly",
            "drafted",
            item=item.id,
            prompt=prompt,
            **{
                f"{variant.lang}_chars": len(variant.text)
                for variant in repo.get_variants(item.id)
            },
        )
        notifier.send_preview(
            item,
            repo.get_variants(item.id),
            source_details="\n".join((source_details, *warnings)),
        )
        trace("draft-weekly", "preview-sent", item=item.id)
        print(f"draft-weekly: drafted {name} for week {week}")


def _record_weekly_publications(conn: Connection[TupleRow], repo: ItemRepo) -> None:
    weekly = WeeklyStore(conn)
    series = SeriesStore(conn)
    unrecorded = weekly.list_unrecorded_published()
    trace("record-weekly", "pending", count=len(unrecorded))
    for pending in unrecorded:
        with conn.transaction():
            row = weekly.get(pending.week, lock=True)
            if (
                row is None
                or row.recorded_at is not None
                or row.item_id != pending.item_id
            ):
                continue
            assert row.item_id is not None and row.repo is not None
            if row.series_id is not None:
                assert row.part is not None
                texts = {
                    variant.lang: variant.text
                    for variant in repo.get_variants(row.item_id)
                }
                updated = series.record_part(
                    row.repo,
                    row.part,
                    texts["de"],
                    texts["ua"],
                    series_id=row.series_id,
                )
                following = series.get_active()
                trace(
                    "record-weekly",
                    "series-part",
                    week=row.week,
                    item=row.item_id,
                    repo=row.repo,
                    part=row.part,
                    recorded=updated is not None,
                    status=updated.status if updated else None,
                    next_part=updated.part if updated else None,
                    active=following.repo if following else None,
                    active_part=following.part if following else None,
                )
            else:
                series.mark_posted(row.repo)
                trace("record-weekly", "posted-repo", week=row.week, repo=row.repo)
            weekly.mark_recorded(row.week)


def publish_due(settings: Settings, conn: Connection[TupleRow]) -> None:
    repo = ItemRepo(conn)
    try:
        with httpx.Client() as client:
            publisher = _publisher(settings, repo, client)
            if publisher is not None:
                _publish_items(
                    publisher,
                    repo.list_unfinished_item_ids() + repo.list_approved_item_ids(),
                    notifier=Notifier(
                        TelegramApi(settings.telegram_bot_token, client=client),
                        settings.telegram_chat_id,
                    ),
                )
    finally:
        _record_weekly_publications(conn, repo)


def youtube_import_token(
    settings: Settings, conn: Connection[TupleRow], *, account: str | None = None
) -> None:
    token = os.getenv("YOUTUBE_REFRESH_TOKEN")
    if not token or not token.strip():
        raise ValueError("YOUTUBE_REFRESH_TOKEN is required")
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    if account is None:
        store.save("youtube", "", REFRESH_TOKEN_STORAGE_EXPIRY, token)
        return
    # ADR 027 decision 4: an extra account's token must belong to its declared handle.
    declared = next(
        (
            entry
            for entry in Projects.load().extra_accounts()
            if entry.name == account and entry.network == "youtube"
        ),
        None,
    )
    if declared is None:
        raise ConfigError(f"{account} is not a YouTube account in config/projects.toml")
    if declared.handle is None:
        raise ConfigError(
            f"{account} has no handle in config/projects.toml yet: set it first"
        )
    if settings.youtube is None:
        raise ConfigError("YouTube client credentials are required")
    with httpx.Client() as client:
        manager = YouTubeTokenManager(settings.youtube, store, client, account)
        access = manager.refresh(token)
        try:
            handle = manager.channel_handle(access)
        except YouTubeScopeError:
            # Volodymyr 2026-11-30: youtube.upload cannot read the channel; store the
            # token and say so, the channel shows on the first upload.
            store.save(account, "", REFRESH_TOKEN_STORAGE_EXPIRY, token)
            print(
                f"{account}: token imported; handle NOT checked (scope youtube.upload "
                f"cannot read the channel). Make sure you picked {declared.handle} on the "
                "consent screen; the channel shows on the first upload."
            )
            return
    if handle is None or handle.lower() != declared.handle.lower():
        raise ValueError(
            f"{account}: the token belongs to {handle or 'an unknown channel'}, "
            f"not {declared.handle}; pick {declared.handle} on the consent screen"
        )
    store.save(account, "", REFRESH_TOKEN_STORAGE_EXPIRY, token)
    print(f"{account}: token for {handle} imported")


def tiktok_import_token(
    settings: Settings, conn: Connection[TupleRow], *, account: str | None = None
) -> None:
    config = settings.tiktok
    if config is None or not config.refresh_token:
        raise ConfigError(
            "TikTok client credentials and refresh token are required for TIKTOK_ENV"
        )
    provider, handle = "tiktok", None
    if account is not None:
        # ADR 027 decision 4: an extra account's consent must belong to its handle.
        declared = next(
            (
                entry
                for entry in Projects.load().extra_accounts()
                if entry.name == account and entry.network == "tiktok"
            ),
            None,
        )
        if declared is None:
            raise ConfigError(
                f"{account} is not a TikTok account in config/projects.toml"
            )
        if declared.handle is None:
            raise ConfigError(
                f"{account} has no handle in config/projects.toml yet: set it first"
            )
        provider, handle = account, declared.handle
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    with httpx.Client() as client:
        manager = TikTokTokenManager(config, store, client, _now, provider, handle)
        grant = manager.import_token(config.refresh_token)
    prefix = "" if account is None else f"{account}: "
    name = "" if manager.display_name is None else f", name={manager.display_name}"
    print(
        f"{prefix}open_id={grant.open_id}{name}, scope={grant.scope}, "
        f"refresh expiry={grant.refresh_expires_at.date().isoformat()}"
    )


def tiktok_sandbox_check(
    settings: Settings, conn: Connection[TupleRow], *, path: Path
) -> None:
    config = settings.tiktok
    if config is None or config.environment != "sandbox":
        raise ConfigError(
            "TikTok sandbox credentials and TIKTOK_ENV=sandbox are required"
        )
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    with path.open("rb") as video, httpx.Client() as client:
        plan = UploadPlan(os.fstat(video.fileno()).st_size)
        access = TikTokTokenManager(config, store, client, _now).access_token()
        api = TikTokClient(client, access)
        upload = api.init_inbox(plan)
        api.upload(upload, plan, video)
        status = api.status(upload.publish_id)
        for _ in range(9):
            if status.finished:
                break
            time.sleep(6)
            status = api.status(upload.publish_id)
    print(
        f"publish_id={upload.publish_id}, status={status.status}, "
        f"fail_reason={status.fail_reason or '-'}"
    )


def threads_import_token(settings: Settings, conn: Connection[TupleRow]) -> None:
    token = os.getenv("THREADS_ACCESS_TOKEN")
    if not token or not token.strip():
        raise ValueError("THREADS_ACCESS_TOKEN is required")
    store = TokenStore(conn, TokenCipher(settings.token_encryption_key))
    store.save("threads", token, _now() + TOKEN_LIFETIME)


def facebook_import_token(settings: Settings, conn: Connection[TupleRow]) -> None:
    token = os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN")
    if not token or not token.strip():
        raise ValueError("FACEBOOK_PAGE_ACCESS_TOKEN is required")
    TokenStore(conn, TokenCipher(settings.token_encryption_key)).save(
        "facebook", token, _now() + PAGE_TOKEN_STORAGE_LIFETIME
    )


def instagram_import_token(settings: Settings, conn: Connection[TupleRow]) -> None:
    token = os.getenv("INSTAGRAM_ACCESS_TOKEN")
    if not token or not token.strip():
        raise ValueError("INSTAGRAM_ACCESS_TOKEN is required")
    if settings.instagram is None:
        raise ConfigError("INSTAGRAM_BUSINESS_ACCOUNT_ID is required")
    now = _now()
    with httpx.Client() as client:
        expires_at = token_expiry(settings.instagram, client, token, now)
    if expires_at <= now:
        raise ValueError("Instagram token has expired")
    TokenStore(conn, TokenCipher(settings.token_encryption_key)).save(
        "instagram", token, expires_at
    )


def snapshot_traffic(settings: Settings, conn: Connection[TupleRow]) -> None:
    store = LinkStore(conn)
    repos = SeriesStore(conn).posted_repos()
    links = store.list_links()
    if not repos and not links:
        return

    day = _now().date()
    succeeded = failed = False
    with httpx.Client() as client:
        github = GitHubClient(
            settings.github_owner, settings.github_token, client=client
        )
        for repo in sorted(repos):
            try:
                traffic = github.traffic(repo, day=day)
            except (GitHubError, Error) as error:
                failed = True
                trace(
                    "snapshot-traffic", "repo-failed", repo=repo, **error_fields(error)
                )
                logger.warning("Traffic snapshot failed for %s", repo)
                continue
            if traffic is None:
                # Private, archived, deleted or outside the token's scope: not an error.
                trace("snapshot-traffic", "repo-not-accessible", repo=repo)
                continue
            try:
                store.upsert_traffic(repo, day, traffic)
            except Error as error:
                failed = True
                trace(
                    "snapshot-traffic", "repo-failed", repo=repo, **error_fields(error)
                )
                logger.warning("Traffic snapshot failed for %s", repo)
                continue
            succeeded = True
            trace("snapshot-traffic", "repo-saved", repo=repo)

    shortio = ShortioClient(settings.shortio) if links and settings.shortio else None
    try:
        for link in links:
            try:
                clicks = shortio.total_clicks(link.link_id) if shortio else None
                if clicks is not None:
                    store.upsert_clicks(link.link_id, day, clicks)
                    succeeded = True
                    continue
            except Error:
                pass
            failed = True
            logger.warning("Click snapshot failed for %s", link.link_id)
    finally:
        if shortio is not None:
            shortio.close()

    trace(
        "snapshot-traffic",
        "summary",
        repos=len(repos),
        links=len(links),
        saved=succeeded,
    )
    if failed and not succeeded:
        raise RuntimeError("All traffic and click snapshots failed")

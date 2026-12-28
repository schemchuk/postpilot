import hashlib
import json
import logging
import re
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from urllib.parse import quote
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

from postpilot.channels.paused import is_paused
from postpilot.channels.youtube import fitting_title
from postpilot.core.limits import (
    LINKEDIN_TEXT_LIMIT,
    LONG_MAX_DURATION,
    REELS_MAX_DURATION,
    REELS_MIN_DURATION,
    SHORTS_MAX_DURATION,
)
from postpilot.core.networks import ACCOUNT_NETWORKS, network_of
from postpilot.notify.handles import account_label
from postpilot.notify.pending import send_pending
from postpilot.notify.telegram import Notifier, TelegramError, tiktok_preview
from postpilot.notify.words import WEEKDAYS, status_label, yes_no
from postpilot.projects import (
    ACCOUNT_KEY,
    CHANNEL_NAMES,
    POST_CHANNELS,
    Project,
    Projects,
)
from postpilot.sources.project_edit import intake_edit, is_edit
from postpilot.sources.project_reply import intake_reply, is_reply
from postpilot.sources.release_assets import (
    _LIMITS,
    DownloadFailed,
    ProjectRelease,
    Rejected,
    _asset_hash,
    _payload,
    _probe_duration,
    _release_time,
    _text,
    _threads_text,
    asset_limit,
)
from postpilot.store.project_edits import ProjectEditStore
from postpilot.store.project_items import (
    POST_IMAGE_SIGNATURES,
    Asset,
    IntakeStatus,
    ProjectItem,
    ProjectItemStore,
)
from postpilot.store.project_replies import ProjectReplyStore
from postpilot.store.tiktok_settings import TikTokSettingsStore
from postpilot.video.label import (
    AI_IMAGE_CAPTION_LABEL,
    AI_VIDEO_CAPTION_LABEL,
    AI_VIDEO_CAPTION_SUFFIX,
    AI_VIDEO_CAPTION_SUFFIX_UA,
    label_video_thread,
)
from postpilot.video.tiktok import CreatorInfo

logger = logging.getLogger(__name__)
_REQUIRED = {"v", "kind", "id", "release_at", "ai"}
_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_KINDS = {"reel", "post", "edit", "reply"}  # edit: ADR 029, reply: ADR 030
# ADR 028: Facebook and Instagram publish the Ukrainian version of a reel.
META_CHANNELS = ("facebook", "instagram")
_UA_PAIR = ("video_ua.mp4", "post_ua.txt")
_UA_COVER = "cover_ua.png"
_PNG = b"\x89PNG\r\n\x1a\n"
_FORMATS = ("short", "long")  # T40: a long release is a YouTube video, not a Short


def _check_duration(name: str, duration: float, long: bool) -> None:
    if long:
        if not SHORTS_MAX_DURATION < duration <= LONG_MAX_DURATION:
            raise Rejected(
                f"{name} with format long must be over {SHORTS_MAX_DURATION} and at most "
                f"{LONG_MAX_DURATION} seconds (up to {SHORTS_MAX_DURATION} s YouTube "
                "makes a vertical video a Short)"
            )
    elif not REELS_MIN_DURATION <= duration <= REELS_MAX_DURATION:
        raise Rejected(
            f"{name} must be {REELS_MIN_DURATION}-{REELS_MAX_DURATION} seconds"
        )


def _channels(value: object, project: Project, kind: str) -> tuple[str, ...]:
    """The channels a manifest names (T44): a logical name (``youtube``) or an account
    key of the project's allowlist (``youtube-hearsay``). A logical name the allowlist
    does not hold takes every account of its network the allowlist holds."""
    if not isinstance(value, list) or not value:
        raise Rejected("channels must be a non-empty list")
    named: set[str] = set()
    picked: set[str] = set()
    for name in value:
        if isinstance(name, str) and (
            is_paused(name) or any(map(is_paused, CHANNEL_NAMES.get(name, ())))
        ):
            raise Rejected(f"channel {name} is paused")
        if not isinstance(name, str):
            raise Rejected("channels contains an unknown channel")
        if name not in CHANNEL_NAMES and not ACCOUNT_KEY.fullmatch(name):
            raise Rejected(f"channels contains an unknown channel {name[:40]}")
        if kind == "post" and name not in POST_CHANNELS:
            raise Rejected(f"channel {name} is not supported for post releases")
        if name in named:
            raise Rejected(f"duplicate channel {name}")
        named.add(name)
        if name in project.channels:
            names: tuple[str, ...] = (name,)
        elif name in ACCOUNT_NETWORKS:
            names = tuple(c for c in project.channels if network_of(c) == name)
        else:
            names = ()
        if not names:
            raise Rejected(f"channel {name} is outside the project's allowlist")
        for channel in names:
            if channel in picked:
                raise Rejected(f"duplicate channel {channel}")
            picked.add(channel)
    return tuple(sorted(picked))


def _read_reel(
    release: ProjectRelease,
    episode: str,
    release_at: datetime,
    ai: bool,
    probe: Callable[[bytes], float],
    *,
    project_channels: tuple[str, ...],
    project: str,
    approval: str,
    channels: tuple[str, ...] | None,
    fingerprint: str,
    ua_channels: frozenset[str] = frozenset(META_CHANNELS),
    en_channels: frozenset[str] = frozenset(),
    long: bool = False,
) -> tuple[ProjectItem, bytes]:
    video_name, cover_name = "video.mp4", "cover.png"
    # T43: an English release may come without post_de.txt; one of the two is required.
    has_de = "post_de.txt" in release.metadata
    has_en = "post_en.txt" in release.metadata
    if not has_de and not has_en:
        raise Rejected("missing post_de.txt or post_en.txt")
    names = [video_name, cover_name]
    names += [
        name for name in ("post_de.txt", "post_en.txt") if name in release.metadata
    ]
    if "post_threads.txt" in release.metadata and has_de:
        names.append("post_threads.txt")
    ua_names = [name for name in (*_UA_PAIR, _UA_COVER) if name in release.metadata]
    if ua_names and not all(name in ua_names for name in _UA_PAIR):
        raise Rejected("provide both video_ua.mp4 and post_ua.txt, or neither")
    names += ua_names
    urls = {name: release.asset_url(name, asset_limit(name, long)) for name in names}
    assets: dict[str, Asset] = {}

    def download(name: str) -> bytes:
        data = release.download(name, urls[name], asset_limit(name, long))
        assets[name] = _asset_hash(data)
        return data

    post_de = (
        _text(download("post_de.txt"), "post_de.txt", LINKEDIN_TEXT_LIMIT)
        if has_de
        else ""
    )
    label = AI_VIDEO_CAPTION_SUFFIX if ai else ""
    targets = channels if channels is not None else project_channels
    # T40: a long video goes to YouTube only; the notice names the channels it skips.
    long_skipped: tuple[str, ...] = ()
    if long:
        long_skipped = tuple(n for n in targets if network_of(n) != "youtube")
        if long_skipped:
            channels = targets = tuple(n for n in targets if n not in long_skipped)
            if not channels:
                raise Rejected(
                    "format long goes to YouTube only, and no YouTube channel is selected"
                )
    # Channels that publish the Ukrainian files go without them when the release has none.
    meta_skipped = not ua_names and any(name in targets for name in ua_channels)
    if meta_skipped:
        channels = tuple(name for name in targets if name not in ua_channels)
        if not channels:
            raise Rejected(
                f"{', '.join(sorted(n for n in targets if n in ua_channels))} need "
                "video_ua.mp4 and post_ua.txt"
            )
        targets = channels
    # T43: the lang "en" accounts publish post_en.txt; without it they go without this
    # reel, and without post_de.txt every channel that reads it goes too.
    en_skipped: tuple[str, ...] = ()
    de_skipped: tuple[str, ...] = ()
    if not has_en:
        en_skipped = tuple(name for name in targets if name in en_channels)
    if not has_de:
        de_skipped = tuple(
            name
            for name in targets
            if name not in en_channels and not (ua_names and name in ua_channels)
        )
    if en_skipped or de_skipped:
        channels = tuple(
            name for name in targets if name not in (*en_skipped, *de_skipped)
        )
        if not channels:
            need = "post_en.txt" if en_skipped else "post_de.txt"
            raise Rejected(
                f"{', '.join(sorted((*en_skipped, *de_skipped)))} need {need}"
                if not (en_skipped and de_skipped)
                else f"{', '.join(en_skipped)} need post_en.txt and "
                f"{', '.join(de_skipped)} need post_de.txt"
            )
        targets = channels
    german_targets = [
        name
        for name in targets
        if name not in en_channels and not (ua_names and name in ua_channels)
    ]
    # With the UA pair Instagram publishes post_ua.txt (ADR 028), checked below.
    short_caption_platforms = [
        name for name in ("Instagram", "TikTok") if name.lower() in german_targets
    ]
    if short_caption_platforms:
        caption_limit, platform = 2200, "/".join(short_caption_platforms)
    else:
        caption_limit, platform = LINKEDIN_TEXT_LIMIT, "LinkedIn"
    if len(post_de + label) > caption_limit:
        raise Rejected(
            f"post_de.txt exceeds the {caption_limit}-character {platform} caption limit (including any AI label)"
        )
    threads = _threads_text(post_de, urls, download, video_label=ai) if has_de else None
    post_en = None
    if has_en:
        # TikTok captions are 2,200 characters; YouTube's 5,000-byte limit is the asset's.
        en_tiktok = any(
            network_of(name) == "tiktok" for name in targets if name in en_channels
        )
        en_limit = 2200 if en_tiktok else _LIMITS["post_en.txt"]
        post_en = _text(download("post_en.txt"), "post_en.txt", en_limit)
        if len(post_en + label) > en_limit:
            raise Rejected(
                f"post_en.txt exceeds {en_limit} characters including the AI video label"
            )
    cover = download(cover_name)
    if not cover.startswith(_PNG):
        raise Rejected(f"{cover_name} must have a PNG signature")
    video = download(video_name)
    try:
        duration = probe(video)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise Rejected(f"could not probe {video_name} duration") from None
    _check_duration(video_name, duration, long)
    post_ua = None
    if ua_names:
        post_ua = _text(download("post_ua.txt"), "post_ua.txt", 2200)
        if ai and len(post_ua + AI_VIDEO_CAPTION_SUFFIX_UA) > 2200:
            raise Rejected(
                "post_ua.txt exceeds 2200 characters including the AI video label"
            )
        if _UA_COVER in ua_names and not download(_UA_COVER).startswith(_PNG):
            raise Rejected(f"{_UA_COVER} must have a PNG signature")
        try:
            ua_duration = probe(download("video_ua.mp4"))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise Rejected("could not probe video_ua.mp4 duration") from None
        _check_duration("video_ua.mp4", ua_duration, long)

    def read_title(name: str) -> str | None:
        if (title_asset := release.metadata.get(name)) is None:
            return None
        size = title_asset.get("size")
        title = ""
        if not (type(size) is int and size > _LIMITS[name]):
            urls[name] = release.asset_url(name)
            try:
                raw_title = download(name).decode("utf-8")
            except UnicodeDecodeError:
                raw_title = ""
            if "\0" not in raw_title:
                title = fitting_title("", raw_title)
        return title

    title = read_title("title_de.txt")
    title_en = read_title("title_en.txt") if has_en else None
    return ProjectItem(
        episode,
        release_at,
        ai,
        post_de,
        threads,
        assets,
        duration,
        project,
        title_de=title,
        approval=approval,
        channels=channels,
        fingerprint=fingerprint,
        post_ua=post_ua,
        meta_skipped=meta_skipped,
        long=long,
        long_skipped=long_skipped,
        post_en=post_en,
        title_en=title_en,
        en_skipped=en_skipped,
        de_skipped=de_skipped,
    ), cover


def parse_manifest(
    release: ProjectRelease, project: Project
) -> tuple[dict[str, object], str, str]:
    """manifest.json as an object, with v, kind and id checked against the tag."""
    raw = release.download("manifest.json", release.asset_url("manifest.json"))
    try:
        data = _payload(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise Rejected("manifest.json must be UTF-8") from None
    except Rejected as error:
        raise Rejected(str(error).replace("payload", "manifest.json")) from None
    prefix, _, suffix = release.tag.partition("/")
    if prefix not in {"edit", "reply"}:  # their own keys: read_edit, read_reply
        missing = _REQUIRED - data.keys()
        unknown = data.keys() - _REQUIRED - {"channels", "format"}
        if missing or unknown:
            raise Rejected(
                f"manifest.json keys are invalid (missing: {sorted(missing)}, unknown: {sorted(unknown)})"
            )
    if type(data.get("v")) is not int or data["v"] != 2:
        raise Rejected("v must be the integer 2")
    if data.get("kind") != prefix:
        raise Rejected("kind must match the release tag prefix")
    if prefix not in _KINDS or prefix not in project.kinds:
        raise Rejected(f"kind {prefix} is not allowed for project {project.key}")
    item_id = data.get("id")
    if (
        not isinstance(item_id, str)
        or len(item_id) > 80
        or not _SLUG.fullmatch(item_id)
    ):
        raise Rejected("id must be a lowercase slug of at most 80 characters")
    if item_id != suffix:
        raise Rejected("id must match the release tag suffix")
    return data, prefix, item_id


def read_manifest(
    release: ProjectRelease,
    project: Project,
    now: datetime,
    fingerprint: str,
    probe: Callable[[bytes], float] = _probe_duration,
    projects: Projects | None = None,
) -> tuple[ProjectItem, bytes | None]:
    data, prefix, item_id = parse_manifest(release, project)
    if prefix in {"edit", "reply"}:
        raise Rejected(f"{prefix} releases are read by read_{prefix}")
    ai = data["ai"]
    if not isinstance(ai, bool):
        raise Rejected("ai must be a boolean")
    release_at = _release_time(data["release_at"], now)
    format_ = data.get("format", "short")
    if format_ not in _FORMATS:
        raise Rejected('format must be "short" or "long"')
    if format_ == "long" and prefix != "reel":
        raise Rejected("format long is only for reels")
    channels = (
        _channels(data["channels"], project, prefix) if "channels" in data else None
    )
    if prefix == "post":
        if channels is None:
            channels = tuple(name for name in project.channels if name in POST_CHANNELS)
        if not channels:
            raise Rejected("project has no allowed channels for post releases")
        assets: dict[str, Asset] = {}

        def download(name: str) -> bytes:
            content = release.download(name, release.asset_url(name))
            assets[name] = _asset_hash(content)
            return content

        images = POST_IMAGE_SIGNATURES.keys() & release.metadata.keys()
        if len(images) > 1:
            raise Rejected("provide only one of image.png and image.jpg")
        photo = None
        if images:
            name = images.pop()
            photo = download(name)
            if not photo.startswith(POST_IMAGE_SIGNATURES[name]):
                raise Rejected(f"{name} has an invalid image signature")

        label_length = len(AI_IMAGE_CAPTION_LABEL) + 2 if photo and ai else 0
        post_de = _text(
            download("post_de.txt"),
            "post_de.txt",
            LINKEDIN_TEXT_LIMIT,
            label_length=label_length,
        )
        threads = _threads_text(
            post_de, release.metadata, download, label_length=label_length
        )
        return ProjectItem(
            item_id,
            release_at,
            ai,
            post_de,
            threads,
            assets,
            None,
            project.key,
            approval=project.approval,
            kind=prefix,
            threads_skipped=threads is None,
            channels=channels,
            fingerprint=fingerprint,
        ), photo
    return _read_reel(
        release,
        item_id,
        release_at,
        ai,
        probe,
        project_channels=project.channels,
        project=project.key,
        approval=project.approval,
        channels=channels,
        fingerprint=fingerprint,
        ua_channels=(projects or Projects()).ua_channels(),
        en_channels=(projects or Projects()).en_channels(),
        long=format_ == "long",
    )


def _fingerprint(release: ProjectRelease) -> str:
    metadata = [
        (name, asset.get("id"), asset.get("size"), asset.get("updated_at"))
        for name, asset in sorted(release.metadata.items())
    ]
    return hashlib.sha256(json.dumps(metadata, sort_keys=True).encode()).hexdigest()


def _releases(
    project: Project, client: httpx.Client, token: str | None, now: datetime
) -> Iterator[ProjectRelease]:
    cutoff = now - timedelta(days=61)
    for page in range(1, 11):
        response = client.get(
            f"https://api.github.com/repos/{project.repo}/releases",
            params={"per_page": 100, "page": page},
            headers={"Authorization": f"Bearer {token}"} if token else None,
            follow_redirects=False,
        )
        response.raise_for_status()
        releases = response.json()
        if not isinstance(releases, list):
            raise TypeError("expected a list of releases")
        if not releases:
            return
        for data in releases:
            if not isinstance(data, dict) or not isinstance(
                tag := data.get("tag_name"), str
            ):
                logger.warning("Project %s has invalid release metadata", project.key)
                continue
            created_at = data.get("created_at")
            try:
                created = datetime.fromisoformat(
                    created_at if isinstance(created_at, str) else ""
                )
                if created.utcoffset() is None:
                    raise ValueError
            except ValueError:
                logger.warning("Project %s %s has invalid created_at", project.key, tag)
                continue
            if created < cutoff:
                return
            if data.get("draft") or data.get("prerelease"):
                continue
            prefix = tag.partition("/")[0]
            if prefix not in _KINDS or prefix not in project.kinds:
                logger.info("Project %s ignored tag %s", project.key, tag)
                continue
            assets = data.get("assets")
            if not isinstance(assets, list):
                logger.warning(
                    "Project %s %s has invalid asset metadata", project.key, tag
                )
                continue
            try:
                release = ProjectRelease(client, project.repo, tag, assets=assets)
            except Rejected:
                logger.warning(
                    "Project %s %s has invalid asset metadata", project.key, tag
                )
                continue
            if "manifest.json" in release.metadata:
                yield release
    logger.warning("Project %s release scan reached the 10-page cap", project.key)


def _channel_label(channel: str, projects: Projects) -> str:
    account = projects.account(channel)
    if account is None or account.handle is None:
        return channel
    return account_label(channel, account.network, account.handle)


def _notice(
    project: Project,
    item: ProjectItem,
    status: IntakeStatus,
    projects: Projects | None = None,
) -> str:
    projects = projects or Projects()
    local = item.release_at.astimezone(ZoneInfo("Europe/Berlin"))
    channels = item.channels if item.channels is not None else project.channels
    lines = [
        (
            f"Проєкт {project.key} {item.tag} · вийде {WEEKDAYS[local.weekday()]} "
            f"{local:%d.%m %H:%M} за Берліном · {status_label(status)}"
        ),
        f"Канали: {', '.join(_channel_label(c, projects) for c in channels)} · позначка ШІ: {yes_no(bool(item.ai and (item.kind == 'reel' or item.image_name)))}",
    ]
    if item.image_name:
        lines.append("Зображення: так")
    if item.long:
        lines.append("Формат: довгий, відео YouTube (не Short).")
    if item.long_skipped:
        lines.append(
            f"{', '.join(_channel_label(c, projects) for c in item.long_skipped)} "
            "пропущено: довгий формат іде лише на YouTube."
        )
    if "threads" not in channels:
        if "threads" not in item.long_skipped:  # else named in the line above
            lines.append(
                f"Threads пропущено: каналу немає серед цілей цього {item.kind}."
            )
    elif item.post_threads is None:
        video_label = item.kind == "reel" and item.ai
        image_label = item.image_caption_suffix
        fallback = (
            label_video_thread(item.post_de)
            if video_label
            else item.post_de + image_label
        )
        lines.append(
            f"Threads пропущено: post_de.txt має {len(fallback)} знаків"
            f"{' з позначкою ШІ' if video_label or image_label else ''} (до 500), post_threads.txt немає"
        )
    ua_channels = projects.ua_channels()

    def ua_label(channel: str) -> str:
        meta = {"facebook": "Facebook", "instagram": "Instagram"}
        return meta.get(channel) or _channel_label(channel, projects)

    if item.meta_skipped:
        skipped = [
            ua_label(c)
            for c in project.channels
            if c in ua_channels and c not in item.long_skipped
        ]
        lines.append(
            f"{', '.join(skipped)} пропущено: у випуску немає video_ua.mp4 + post_ua.txt."
        )
    elif item.post_ua is not None and (
        ua := [ua_label(c) for c in channels if c in ua_channels]
    ):
        lines.append(f"{', '.join(ua)}: українське відео й підпис.")
    # T43: English accounts and the channels an English-only release goes without.
    en_channels = projects.en_channels()
    if item.en_skipped:
        lines.append(
            f"{', '.join(_channel_label(c, projects) for c in item.en_skipped)} "
            "пропущено: у випуску немає post_en.txt."
        )
    if item.de_skipped:
        lines.append(
            f"{', '.join(_channel_label(c, projects) for c in item.de_skipped)} "
            "пропущено: у випуску немає post_de.txt."
        )
    if item.post_en is not None and (
        en := [_channel_label(c, projects) for c in channels if c in en_channels]
    ):
        lines.append(f"{', '.join(en)}: англійський підпис і позначка ШІ.")
    # ADR 027 decision 6: every YouTube account gets its own title line, by network.
    youtube = [c for c in channels if network_of(c) == "youtube"]
    if item.kind == "reel" and youtube:
        for channel in youtube:
            if channel in en_channels and item.post_en is not None:
                title = fitting_title(item.post_en, item.title_en)
            elif channel in ua_channels and item.post_ua is not None:
                title = fitting_title(item.post_ua, None)
            else:
                title = fitting_title(item.post_de, item.title_de)
            name = (
                "YouTube"
                if channel == "youtube"
                else f"YouTube {_channel_label(channel, projects)}"
            )
            lines.append(
                f"{name}, заголовок: {title}"
                if title
                else f"{name}: буде заголовок за замовчуванням."
            )
    elif item.kind == "reel":
        lines.append("YouTube, заголовок: канал пропущено.")
    lines.append(f"https://github.com/{project.repo}/releases/tag/{quote(item.tag)}")
    return "\n".join(lines)


def _english(item: ProjectItem, targets: tuple[str, ...], projects: Projects) -> str:
    """The English caption as the lang "en" accounts post it, label included (T43)."""
    english = [c for c in targets if c in projects.en_channels()]
    if item.post_en is None or not english:
        return ""
    sections = []
    for channel in english:
        account = projects.account(channel)
        label = account.ai_label if account is not None else None
        suffix = f"\n\n{label or AI_VIDEO_CAPTION_LABEL}" if item.ai else ""
        sections.append(
            f"\n\n{_channel_label(channel, projects)}\n{item.post_en}{suffix}"
        )
    return "".join(sections)


def _intake(
    release: ProjectRelease,
    project: Project,
    projects: Projects,
    store: ProjectItemStore,
    notify: Notifier,
    now: datetime,
    tiktok_creator: Callable[[], CreatorInfo | None] | None,
) -> bool:
    """Take in one release; True when a preview now waits for his Approve."""
    fingerprint = _fingerprint(release)
    if is_edit(release.tag):
        edits = ProjectEditStore(store.conn)
        if edits.seen(project.key, release.tag, fingerprint):
            return False
        try:
            data, _, edit_id = parse_manifest(release, project)
            return intake_edit(
                release,
                project,
                projects,
                data,
                edit_id,
                now,
                fingerprint,
                edits,
                notify,
            )
        except Rejected as error:
            _reject(store, notify, project, release.tag, fingerprint, error)
        return False
    if is_reply(release.tag):
        replies = ProjectReplyStore(store.conn)
        if replies.seen(project.key, release.tag, fingerprint):
            return False
        try:
            data, _, reply_id = parse_manifest(release, project)
            return intake_reply(
                release,
                project,
                projects,
                data,
                reply_id,
                now,
                fingerprint,
                replies,
                notify,
            )
        except Rejected as error:
            _reject(store, notify, project, release.tag, fingerprint, error)
        return False
    if store.seen(project.key, release.tag, fingerprint):
        return False
    try:
        item, photo = read_manifest(
            release, project, now, fingerprint, projects=projects
        )
        with store.conn.transaction():
            status, reason = store.save_item(projects, item)
            if status == "refused":
                raise Rejected(f"replacement refused: {reason}")
            if project.approval != "auto" and status not in {"new", "replaced"}:
                return False
            targets = item.channels or project.channels
            item_id = store.preview_item_id(item)
            # The TikTok choice buttons serve only Volodymyr's own `tiktok` (T32c notes);
            # extra TikTok accounts go to their inbox.
            tiktok_details, rows = tiktok_preview(
                item_id,
                tiktok_creator if item.kind == "reel" and "tiktok" in targets else None,
                TikTokSettingsStore(store.conn).get_partial,
                inbox_fallback=True,
            )
            if project.approval == "auto":
                notice = _notice(project, item, status, projects) + tiktok_details
                if (
                    item.kind == "reel"
                    and "threads" in (item.channels or project.channels)
                    and (threads := item.threads_text) is not None
                ):
                    notice += f"\n\nThreads\n{threads}"
                if item.post_ua is not None and any(
                    name in targets for name in META_CHANNELS
                ):
                    suffix = AI_VIDEO_CAPTION_SUFFIX_UA if item.ai else ""
                    notice += f"\n\nFacebook/Instagram\n{item.post_ua}{suffix}"
                if item.post_en is not None and (
                    english := _english(item, targets, projects)
                ):
                    notice += english
                if rows:
                    notify.send_alert(
                        notice
                        + "\n\nЯкщо до часу випуску не вибереш, відео піде у вхідні TikTok.",
                        photo=photo if item.image_name else None,
                        extra_rows=rows,
                        question="Хто бачитиме його в TikTok?",
                    )
                elif item.image_name:
                    notify.send_alert(notice, photo=photo)
                else:
                    notify.send_alert(notice)
            else:
                label = item.image_caption_suffix
                message_id = notify.send_project_preview(
                    item_id,
                    photo,
                    _notice(project, item, status, projects)
                    + _english(item, targets, projects),
                    item.post_de + label
                    if item.post_de
                    and (item.kind == "reel" or "linkedin-de" in targets)
                    else None,
                    item.threads_text if "threads" in targets else None,
                    extra_rows=rows,
                    tiktok_details=tiktok_details,
                )
                store.set_preview_message(item_id, message_id)
                return True
    except DownloadFailed:
        raise
    except Rejected as error:
        _reject(store, notify, project, release.tag, fingerprint, error)
    return False


def rejection_notice(project: Project, tag: str, error: Rejected) -> str:
    """T44: plain to him that the release was not taken in and nothing waits for him."""
    return (
        f"Проєкт {project.key} {tag} відхилено: {error}\n"
        "Не прийнято: перегляду немає, нічого не чекає на твоє схвалення. "
        "Проєкт виправить випуск і опублікує його знову."
    )


def _reject(
    store: ProjectItemStore,
    notify: Notifier,
    project: Project,
    tag: str,
    fingerprint: str,
    error: Rejected,
) -> None:
    with store.conn.transaction():
        if store.record_rejection(project.key, tag, fingerprint, str(error)):
            notify.send_alert(rejection_notice(project, tag, error))


def scan_projects(
    projects: Projects,
    client: httpx.Client,
    store: ProjectItemStore,
    notify: Notifier,
    now: datetime,
    only: str | None = None,
    *,
    token: str | None = None,
    tiktok_creator: Callable[[], CreatorInfo | None] | None = None,
) -> bool:
    ok = True
    for project in projects:
        if not project.enabled or (only is not None and project.key != only):
            continue
        previews = 0
        try:
            for release in _releases(project, client, token, now):
                try:
                    previews += _intake(
                        release, project, projects, store, notify, now, tiktok_creator
                    )
                except DownloadFailed as error:
                    logger.warning(
                        "Project %s %s: %s (%s)",
                        project.key,
                        release.tag,
                        error,
                        error.detail,
                    )
                    ok = False
                except TelegramError:
                    logger.warning(
                        "Project %s %s Telegram notice failed", project.key, release.tag
                    )
                    ok = False
        except (httpx.HTTPError, ValueError, TypeError, RecursionError) as error:
            logger.warning(
                "Project %s scan failed (%s)", project.key, type(error).__name__
            )
            ok = False
        if previews >= 2:
            # T45: a batch of previews ends with one list of everything waiting for him.
            try:
                send_pending(
                    notify.api,
                    notify.chat_id,
                    store.conn,
                    projects,
                    _tiktok_unchosen(store, tiktok_creator),
                )
            except TelegramError:
                logger.warning("Project %s pending list failed", project.key)
                ok = False
    return ok


def _tiktok_unchosen(
    store: ProjectItemStore,
    tiktok_creator: Callable[[], CreatorInfo | None] | None,
) -> Callable[[UUID], bool] | None:
    if tiktok_creator is None:
        return None
    settings = TikTokSettingsStore(store.conn)
    return lambda item_id: settings.get(item_id) is None

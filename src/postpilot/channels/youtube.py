import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx

from postpilot.channels.base import ChannelError, ChannelHeld, UncertainPublication
from postpilot.core.limits import (
    LONG_MAX_DURATION,
    REELS_MAX_DURATION,
    first_sentence,
)
from postpilot.projects import IMPLICIT_ACCOUNTS, Account
from postpilot.trace import describe_error
from postpilot.video.label import (
    AI_VIDEO_CAPTION_LABEL,
    AI_VIDEO_CAPTION_SUFFIX,
    account_caption,
)
from postpilot.video.reel import ReelVideo

_logger = logging.getLogger(__name__)
_PROCESSING_POLLS = 8
_PROCESSING_INTERVAL = 15
_MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024
_VIDEOS = httpx.URL("https://www.googleapis.com/youtube/v3/videos")
_THUMBNAILS = httpx.URL("https://www.googleapis.com/upload/youtube/v3/thumbnails/set")
# ADR 030: replies under comments.
_THREADS = httpx.URL("https://www.googleapis.com/youtube/v3/commentThreads")
_COMMENTS = httpx.URL("https://www.googleapis.com/youtube/v3/comments")
_THREAD_ID = re.compile(r"[A-Za-z0-9_-]{10,100}")
_REPLY_ID = re.compile(r"[A-Za-z0-9_-]{10,100}\.[A-Za-z0-9_-]{10,100}")
_REPLY_PAGES = 20  # comments.list pages read for the "already answered" check
_UPLOAD = httpx.URL("https://www.googleapis.com/upload/youtube/v3/videos")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]+")
_QUOTA_REASONS = ("quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded")
_ANGLES = str.maketrans("<>", "‹›")
# Snippet fields kept as read: videos.update replaces the whole snippet part.
_KEPT_SNIPPET = ("tags", "defaultLanguage", "defaultAudioLanguage")


_DEFAULT_ACCOUNT = IMPLICIT_ACCOUNTS[0]


def youtube_description(text: str, ai: bool, label: str | None) -> str:
    """The description as YouTube gets it: AI label line kept (ADR 029 decision 4)."""
    caption = text + AI_VIDEO_CAPTION_SUFFIX if ai else text
    return account_caption(caption, ai, label).translate(_ANGLES)


@dataclass(frozen=True)
class Snippet:
    title: str
    description: str


class VideoGone(ChannelError):
    """The video is no longer on YouTube (ADR 029 decision 7)."""


@dataclass(frozen=True)
class CommentThread:
    """A top-level comment as YouTube reports it (ADR 030 decision 3)."""

    video_id: str
    # The channel the video belongs to; its own replies count as answers.
    channel_id: str
    author: str
    text: str
    reply_count: int


class YouTubeQuota:
    """Shared by every YouTube account: one Google Cloud project, one quota (ADR 027 decision 7)."""

    def __init__(self) -> None:
        self.exceeded = False


def fitting_title(text: str, override: str | None = None) -> str:
    if override is not None:
        title = override.strip()
        return title if len(title) <= 100 else ""
    text = text.strip()
    line = text.splitlines()[0].strip() if text else ""
    title = line if len(line) <= 100 else first_sentence(text)
    return title if len(title) <= 100 else ""


class YouTubeChannel:
    name = "youtube"
    token_provider = "youtube"

    def __init__(
        self,
        client: httpx.Client,
        *,
        account: Account = _DEFAULT_ACCOUNT,
        quota: YouTubeQuota | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if account.network != "youtube":
            raise ValueError(f"{account.name} is not a YouTube account")
        # ADR 027 decision 1: the account name is the channel and the token provider.
        self.name = account.name
        self.token_provider = account.name
        self._account = account
        self._quota = quota if quota is not None else YouTubeQuota()
        self._client = client
        self._clock = clock
        self._sleep = sleep
        self._attempted = False
        # T40: videos published from a long release this run link as watch pages.
        self._long_videos: set[str] = set()

    def permalink(self, remote_id: str) -> str:
        video = quote(remote_id, safe="")
        if remote_id in self._long_videos:
            return f"https://www.youtube.com/watch?v={video}"
        return f"https://www.youtube.com/shorts/{video}"

    def publish_with_ref(
        self,
        reel: ReelVideo,
        token: str,
        ref: str | None,
        save_ref: Callable[[str], None],
        *,
        claimed_at: datetime,
    ) -> str | None:
        video_id = self._publish(reel, token, ref, save_ref)
        if video_id is not None and reel.long:
            self._long_videos.add(video_id)
        return video_id

    def _publish(
        self,
        reel: ReelVideo,
        token: str,
        ref: str | None,
        save_ref: Callable[[str], None],
    ) -> str | None:
        if ref is not None and _VIDEO_ID.fullmatch(ref):
            return ref
        if self._attempted or self._quota.exceeded:
            raise ChannelHeld
        self._attempted = True
        reel.validate("YouTube", LONG_MAX_DURATION if reel.long else REELS_MAX_DURATION)
        description = self._labelled(reel).translate(_ANGLES)
        if len(description.encode("utf-8")) > 5000:
            raise ChannelError("YouTube description exceeds 5000 UTF-8 bytes")

        video = reel.video_bytes()
        size = len(video)
        offset = 0
        if ref is not None:
            response = self._request(
                "PUT",
                self._session(ref),
                token,
                headers={"Content-Range": f"bytes */{size}", "Content-Length": "0"},
            )
            if response.status_code in (200, 201):
                return self._complete(response, save_ref, token, reel)
            if response.status_code == 308:
                received = response.headers.get("Range")
                if received is not None:
                    match = re.fullmatch(r"bytes=0-(\d{1,20})", received)
                    if match is None or not 0 < (offset := int(match[1]) + 1) <= size:
                        raise ChannelError("Invalid YouTube upload range")
            elif response.status_code == 404:
                ref = None
            else:
                self._check_error(response)
        if ref is None:
            text = reel.caption
            if reel.ai_generated:
                text = text.removesuffix(AI_VIDEO_CAPTION_LABEL).removesuffix("\n\n")
            date = self._clock().astimezone(ZoneInfo("Europe/Berlin"))
            default_title = (
                self._account.default_title or _DEFAULT_ACCOUNT.default_title
            )
            assert default_title is not None
            title = fitting_title(text, reel.title) or default_title.replace(
                "{date}", f"{date:%d.%m.%Y}"
            )
            response = self._request(
                "POST",
                _UPLOAD,
                token,
                params={"uploadType": "resumable", "part": "snippet,status"},
                headers={
                    "X-Upload-Content-Length": str(size),
                    "X-Upload-Content-Type": "video/mp4",
                },
                json={
                    "snippet": {
                        "title": title.translate(_ANGLES),
                        "description": description,
                        "categoryId": str(
                            self._account.category or _DEFAULT_ACCOUNT.category
                        ),
                    },
                    "status": {
                        "privacyStatus": "public",
                        "selfDeclaredMadeForKids": False,
                        "containsSyntheticMedia": reel.ai_generated,
                    },
                },
            )
            if not response.is_success:
                self._check_error(response)
            ref = str(self._session(response.headers.get("Location", "")))
        if offset == size:
            return None
        session = self._session(ref)
        save_ref(ref)
        response = self._request(
            "PUT",
            session,
            token,
            headers={
                "Content-Range": f"bytes {offset}-{size - 1}/{size}",
                "Content-Type": "video/mp4",
            },
            content=video[offset:],
        )
        if response.status_code == 308:
            return None
        if response.status_code in (200, 201):
            return self._complete(response, save_ref, token, reel)
        self._check_error(response)
        return None

    def apply_edit(
        self,
        video_id: str,
        token: str,
        *,
        title: str | None,
        description: str | None,
        ai: bool,
        cover: bytes | None,
        keep_old: Callable[[Snippet], None],
    ) -> Snippet:
        """New packaging for a published video (ADR 029 decisions 4, 6); returns the new values.

        Only the snippet part is written, so status.containsSyntheticMedia stays as uploaded.
        keep_old receives the current title and description before anything changes.
        """
        if self._quota.exceeded:
            raise ChannelHeld
        if not _VIDEO_ID.fullmatch(video_id):
            raise ChannelError("Invalid YouTube video ID")
        response = self._edit_request(
            "GET", _VIDEOS, token, params={"part": "snippet", "id": video_id}
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise UncertainPublication("YouTube did not return the video")
        if not items:
            raise VideoGone(
                "Video not found on YouTube (deleted or private to another account)"
            )
        current = items[0].get("snippet") if isinstance(items[0], dict) else None
        if not isinstance(current, dict) or not all(
            isinstance(current.get(key), str)
            for key in ("title", "description", "categoryId")
        ):
            raise UncertainPublication("YouTube returned an incomplete snippet")
        old = Snippet(current["title"], current["description"])
        keep_old(old)
        new = Snippet(
            old.title if title is None else title.translate(_ANGLES),
            old.description
            if description is None
            else youtube_description(description, ai, self._account.ai_label),
        )
        if len(new.description.encode("utf-8")) > 5000:
            raise ChannelError("YouTube description exceeds 5000 UTF-8 bytes")
        if new != old:
            snippet: dict[str, object] = {
                "title": new.title,
                "description": new.description,
                "categoryId": current["categoryId"],
            }
            snippet.update(
                (key, current[key]) for key in _KEPT_SNIPPET if key in current
            )
            self._edit_request(
                "PUT",
                _VIDEOS,
                token,
                params={"part": "snippet"},
                json={"id": video_id, "snippet": snippet},
            )
        if cover is not None:
            if len(cover) > _MAX_THUMBNAIL_BYTES:
                raise ChannelError("YouTube thumbnail exceeds 2 MB")
            self._edit_request(
                "POST",
                _THUMBNAILS,
                token,
                headers={"Content-Type": "image/png"},
                params={"videoId": video_id, "uploadType": "media"},
                content=cover,
            )
        return new

    def read_thread(self, thread_id: str, token: str) -> CommentThread:
        """commentThreads.list for one thread (1 unit); a deleted comment raises."""
        if self._quota.exceeded:
            raise ChannelHeld
        if not _THREAD_ID.fullmatch(thread_id):
            raise ChannelError("Invalid YouTube comment ID")
        response = self._edit_request(
            "GET",
            _THREADS,
            token,
            params={"part": "snippet", "id": thread_id, "textFormat": "plainText"},
        )
        items = _items(response)
        if not items:
            raise ChannelError("Comment not found on YouTube (deleted?)")
        snippet = items[0].get("snippet") if isinstance(items[0], dict) else None
        top = snippet.get("topLevelComment") if isinstance(snippet, dict) else None
        top_snippet = top.get("snippet") if isinstance(top, dict) else None
        if (
            not isinstance(snippet, dict)
            or not isinstance(top_snippet, dict)
            or not isinstance(snippet.get("videoId"), str)
            or not isinstance(snippet.get("channelId"), str)
        ):
            raise UncertainPublication("YouTube returned an incomplete comment thread")
        count = snippet.get("totalReplyCount")
        return CommentThread(
            snippet["videoId"],
            snippet["channelId"],
            str(top_snippet.get("authorDisplayName") or ""),
            str(
                top_snippet.get("textDisplay") or top_snippet.get("textOriginal") or ""
            ),
            count if type(count) is int else 0,
        )

    def answered_since(
        self, thread_id: str, channel_id: str, since: datetime, token: str
    ) -> bool:
        """Whether the video's channel replied in the thread at or after `since`.

        comments.list by parentId, 1 unit a page; more than the pages read counts as
        answered, so a long thread never gets a reply that may repeat one.
        """
        page: str | None = None
        for _ in range(_REPLY_PAGES):
            params = {
                "part": "snippet",
                "parentId": thread_id,
                "maxResults": "100",
                "textFormat": "plainText",
            }
            if page is not None:
                params["pageToken"] = page
            response = self._edit_request("GET", _COMMENTS, token, params=params)
            for item in _items(response):
                snippet = item.get("snippet") if isinstance(item, dict) else None
                if not isinstance(snippet, dict):
                    raise UncertainPublication("YouTube returned an incomplete reply")
                author = snippet.get("authorChannelId")
                author_id = author.get("value") if isinstance(author, dict) else None
                try:
                    published = datetime.fromisoformat(str(snippet.get("publishedAt")))
                except ValueError:
                    raise UncertainPublication(
                        "YouTube returned a reply without a time"
                    ) from None
                if author_id == channel_id and published >= since:
                    return True
            payload = response.json()
            page = payload.get("nextPageToken") if isinstance(payload, dict) else None
            if not isinstance(page, str):
                return False
        return True

    def post_reply(self, thread_id: str, text: str, token: str) -> str:
        """comments.insert under the thread (50 units); returns the reply's comment ID.

        The text goes as written: no AI label line (ADR 030 decision 2).
        """
        if self._quota.exceeded:
            raise ChannelHeld
        if not _THREAD_ID.fullmatch(thread_id):
            raise ChannelError("Invalid YouTube comment ID")
        response = self._edit_request(
            "POST",
            _COMMENTS,
            token,
            params={"part": "snippet"},
            json={"snippet": {"parentId": thread_id, "textOriginal": text}},
        )
        try:
            payload = response.json()
        except ValueError:
            payload = None
        reply_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(reply_id, str) or not _REPLY_ID.fullmatch(reply_id):
            raise UncertainPublication("YouTube did not return the reply ID")
        return reply_id

    def delete_reply(self, reply_id: str, token: str) -> None:
        """comments.delete (50 units) of a reply postpilot posted; already gone is fine."""
        if self._quota.exceeded:
            raise ChannelHeld
        if not _REPLY_ID.fullmatch(reply_id):
            raise ChannelError("Invalid YouTube reply ID")
        try:
            self._edit_request("DELETE", _COMMENTS, token, params={"id": reply_id})
        except VideoGone:
            return

    def _edit_request(
        self,
        method: str,
        url: httpx.URL,
        token: str,
        *,
        params: dict[str, str],
        headers: dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        response = self._request(
            method,
            url,
            token,
            headers=headers or {},
            params=params,
            json=json,
            content=content,
        )
        if response.is_success:
            return response
        reasons = _reasons(response)
        if response.status_code == 404 and url in (_THREADS, _COMMENTS):
            raise VideoGone("Comment not found on YouTube (deleted?)")
        if response.status_code == 404 or "videoNotFound" in reasons:
            raise VideoGone("Video not found on YouTube (deleted?)")
        if "commentsDisabled" in reasons:
            raise ChannelError("Comments are disabled on this video")
        if response.status_code == 403 and (
            "insufficientPermissions" in reasons
            or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in reasons
        ):
            raise ChannelError(
                f"{self.name} token lacks the youtube.force-ssl scope: "
                "consent again with youtube.upload + youtube.force-ssl (runbook)"
            )
        try:
            self._check_error(response)
        except UncertainPublication:
            if self._quota.exceeded:
                raise ChannelHeld from None
            raise
        raise AssertionError("unreachable")

    def _labelled(self, reel: ReelVideo) -> str:
        """Swap the default AI label line for the account's own (ADR 027 decision 2)."""
        try:
            return account_caption(
                reel.caption, reel.ai_generated, self._account.ai_label
            )
        except ValueError:
            raise ChannelError("An AI-generated video label is required") from None

    @staticmethod
    def _session(ref: str) -> httpx.URL:
        try:
            url = httpx.URL(ref)
        except httpx.InvalidURL:
            raise ChannelError("Invalid YouTube upload session") from None
        if (
            url.scheme != "https"
            or url.host not in {"www.googleapis.com", "youtube.googleapis.com"}
            or url.port not in {None, 443}
            or url.userinfo
            or url.path != _UPLOAD.path
            or not url.params.get("upload_id")
        ):
            raise ChannelError("Invalid YouTube upload session")
        return url

    def _request(
        self,
        method: str,
        url: httpx.URL,
        token: str,
        *,
        headers: dict[str, str],
        params: dict[str, str] | None = None,
        json: dict[str, object] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        try:
            return self._client.request(
                method,
                url,
                headers={"Authorization": f"Bearer {token}", **headers},
                params=params,
                json=json,
                content=content,
                timeout=120,
                follow_redirects=False,
            )
        except (httpx.RequestError, httpx.InvalidURL):
            raise UncertainPublication("YouTube request failed") from None

    def _complete(
        self,
        response: httpx.Response,
        save_ref: Callable[[str], None],
        token: str,
        reel: ReelVideo,
    ) -> str:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        video_id = payload.get("id") if isinstance(payload, dict) else None
        if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
            raise UncertainPublication("YouTube did not return a video ID")
        save_ref(video_id)
        if reel.cover is not None:
            self._set_thumbnail(video_id, token, reel.cover)
        return video_id

    def _set_thumbnail(
        self, video_id: str, token: str, load_cover: Callable[[], bytes]
    ) -> None:
        try:
            cover = load_cover()
            if len(cover) > _MAX_THUMBNAIL_BYTES:
                _logger.warning("YouTube thumbnail exceeds 2 MB")
                return
            for attempt in range(_PROCESSING_POLLS):
                if attempt:
                    self._sleep(_PROCESSING_INTERVAL)
                response = self._request(
                    "GET",
                    _VIDEOS,
                    token,
                    headers={},
                    params={"part": "processingDetails", "id": video_id},
                )
                if not response.is_success:
                    self._check_error(response)
                items = response.json().get("items", [])
                status = (
                    items[0].get("processingDetails", {}).get("processingStatus")
                    if items
                    else None
                )
                if status == "succeeded":
                    break
                if status in ("failed", "terminated"):
                    _logger.warning("YouTube thumbnail processing %s", status)
                    return
            else:
                _logger.warning("YouTube thumbnail processing not finished")
                return
            response = self._request(
                "POST",
                _THUMBNAILS,
                token,
                headers={"Content-Type": "image/png"},
                params={"videoId": video_id, "uploadType": "media"},
                content=cover,
            )
            if not response.is_success:
                self._check_error(response)
        # A cover loader can raise any exception; the video is already published.
        except Exception as error:  # noqa: BLE001
            _logger.warning("YouTube thumbnail failed: %s", describe_error(error))

    def _check_error(self, response: httpx.Response) -> None:
        try:
            payload = response.json()
        except ValueError:
            payload = None
        error = payload.get("error") if isinstance(payload, dict) else None
        details = error.get("errors") if isinstance(error, dict) else None
        if response.status_code == 429 or (
            isinstance(details, list)
            and any(
                isinstance(entry, dict) and entry.get("reason") in _QUOTA_REASONS
                for entry in details
            )
        ):
            self._quota.exceeded = True
            raise UncertainPublication("YouTube quota or rate limit reached")
        if response.status_code >= 500:
            raise UncertainPublication("YouTube service unavailable")
        raise ChannelError(f"YouTube request rejected (HTTP {response.status_code})")


def _items(response: httpx.Response) -> list[object]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise UncertainPublication("YouTube did not return the list")
    return items


def _reasons(response: httpx.Response) -> set[str]:
    """Google error reasons, from errors[].reason and details[].reason."""
    try:
        payload = response.json()
    except ValueError:
        return set()
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return set()
    entries = [
        *(error.get("errors") or []),
        *(error.get("details") or []),
    ]
    return {
        entry["reason"]
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("reason"), str)
    }

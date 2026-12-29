import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx

from postpilot.channels.base import (
    ChannelError,
    ChannelHeld,
    ChannelSkipped,
    UncertainPublication,
)
from postpilot.channels.tiktok import UPLOAD_STUCK
from postpilot.core.limits import REELS_MAX_DURATION
from postpilot.core.tiktok import BUFFER_POST, TIKTOK_CAPTION_LIMIT
from postpilot.projects import Account
from postpilot.video.buffer import BufferAPIError, BufferClient, BufferRefused
from postpilot.video.label import account_caption
from postpilot.video.reel import ReelVideo

BUFFER_PROVIDER = "buffer"
# The video is in Buffer, the post is not confirmed yet: a rerun looks for it first.
_ASSET = "buffer-asset:"
# Buffer gave up on the post; a Retry by hand uploads it afresh.
_RESTART = "buffer-restart"
_WAITING = {"scheduled", "sending"}
_CREATE_LIFETIME = timedelta(hours=24)
_SEND_LIFETIME = timedelta(hours=1)
_CLOCK_MARGIN = timedelta(hours=1)
# The first live post took 2 min 14 s to go out.
_POLLS = 14
_POLL_INTERVAL = 15


class BufferTikTokChannel:
    """A TikTok account posted by Buffer: public at once, nothing to finish by hand.

    ADR 031: our own TikTok app may only leave inbox drafts (ADR 026 amendment), Buffer's
    app is approved. Never twice: the uploaded video's ID is saved before the post is
    created and the post's ID right after, and a rerun looks both up before it sends.
    """

    token_provider = BUFFER_PROVIDER

    def __init__(
        self,
        client: httpx.Client,
        account: Account,
        channel_id: str,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if account.network != "tiktok":
            raise ValueError(f"{account.name} is not a TikTok account")
        self.name = account.name
        self._account = account
        self._client = client
        self._channel_id = channel_id
        self._sleep = sleep
        self._clock = clock
        self._attempted = False

    def permalink(self, remote_id: str) -> str:
        # Buffer may learn the TikTok link later than the "sent" status.
        return "" if remote_id.startswith(BUFFER_POST) else remote_id

    def publish_with_ref(
        self,
        reel: ReelVideo,
        token: str,
        ref: str | None,
        save_ref: Callable[[str], None],
        *,
        claimed_at: datetime,
    ) -> str | None:
        # One item per run, like every video channel (ADR 026 decision 8).
        if self._attempted:
            if ref is not None:
                return None
            raise ChannelHeld
        if ref in {_RESTART, UPLOAD_STUCK}:
            ref = None
        if ref is not None and not ref.startswith((_ASSET, BUFFER_POST)):
            raise ChannelError(
                "TikTok already holds this video as an inbox draft; "
                "post it in the app, then Skip"
            )
        api = BufferClient(self._client, token)
        try:
            if ref is None or ref.startswith(_ASSET):
                ref = self._create(api, reel, ref, save_ref, claimed_at)
            self._attempted = True
            return self._wait(api, ref, save_ref, claimed_at)
        except BufferAPIError as error:
            if error.uncertain:
                raise UncertainPublication(str(error)) from None
            raise ChannelError(str(error)) from None

    def _create(
        self,
        api: BufferClient,
        reel: ReelVideo,
        ref: str | None,
        save_ref: Callable[[str], None],
        claimed_at: datetime,
    ) -> str:
        try:
            caption = account_caption(
                reel.caption, reel.ai_generated, self._account.ai_label
            )
        except ValueError:
            raise ChannelError("An AI-generated video label is required") from None
        reel.validate("TikTok", REELS_MAX_DURATION)
        # Buffer counts UTF-16 units, so an emoji takes two.
        if len(caption.encode("utf-16-le")) // 2 > TIKTOK_CAPTION_LIMIT:
            raise ChannelSkipped(
                f"caption exceeds TikTok's {TIKTOK_CAPTION_LIMIT}-character limit"
            )
        video = reel.video_bytes() if ref is None else b""
        self._attempted = True
        channel = api.channel(self._channel_id)
        if channel.service != "tiktok":
            raise ChannelError(f"{self.name} is not a TikTok channel in Buffer")
        if not channel.connected:
            raise ChannelError(
                "Buffer lost the TikTok account; reconnect it at "
                "https://publish.buffer.com/settings/channels, then Retry"
            )
        post = None
        if ref is None:
            asset = api.upload(channel.organization_id, video)
            save_ref(_ASSET + asset)
        else:
            asset = ref.removeprefix(_ASSET)
            post = api.find_post(
                channel.organization_id,
                self._channel_id,
                asset,
                claimed_at - _CLOCK_MARGIN,
            )
            if post is None and self._clock() - claimed_at > _CREATE_LIFETIME:
                save_ref(_RESTART)
                raise ChannelError(
                    "Buffer did not take the post within 24 h; Retry uploads it again"
                )
        if post is None:
            try:
                post = api.create_post(
                    self._channel_id, asset, caption, ai_generated=reel.ai_generated
                )
            except BufferRefused:
                save_ref(_RESTART)
                raise
        save_ref(BUFFER_POST + post)
        return BUFFER_POST + post

    def _wait(
        self,
        api: BufferClient,
        ref: str,
        save_ref: Callable[[str], None],
        claimed_at: datetime,
    ) -> str | None:
        for attempt in range(_POLLS):
            if attempt:
                self._sleep(_POLL_INTERVAL)
            post = api.post(ref.removeprefix(BUFFER_POST))
            if post.status == "sent":
                return post.link or ref
            if post.status not in _WAITING:
                # Buffer has called published posts failed, so only he may send it again.
                save_ref(_RESTART)
                raise ChannelError(
                    f"Buffer reports the post as {post.status}; look at TikTok first: "
                    "Skip if the video is there, Retry if it is not"
                )
        if self._clock() - claimed_at > _SEND_LIFETIME:
            raise ChannelError(
                "Buffer is still publishing the video after 1 h; Retry checks it again"
            )
        return None

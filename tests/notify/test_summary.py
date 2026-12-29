from datetime import UTC, datetime
from uuid import uuid4

from postpilot.core.models import Publication, PublicationStatus
from postpilot.notify.summary import (
    Release,
    all_done,
    channel_title,
    publish_summary,
)

ITEM = uuid4()
NOW = datetime(2026, 12, 28, 18, tzinfo=UTC)
RELEASE = Release("Бочка на дієті", "hivewood", "031-20261228")
HANDLES = {"youtube-plitkivtsi": "@plitkivtsi", "tiktok-plitkivtsi": "@plitkivtsi"}


def row(channel: str, status: PublicationStatus, remote: str | None = None):
    return Publication(ITEM, channel, status, remote, None, NOW)


def link(channel: str, remote_id: str) -> str:
    return {
        "facebook-reels": f"https://www.facebook.com/reel/{remote_id}",
        "youtube-plitkivtsi": f"https://youtube.com/shorts/{remote_id}",
    }.get(channel, "")


def test_channel_title_names_network_and_handle():
    assert channel_title("facebook-reels", None) == "Facebook"
    assert channel_title("youtube-plitkivtsi", "@plitkivtsi") == "YouTube @plitkivtsi"
    assert channel_title("unknown", None) == "unknown"


def test_all_done_waits_for_publishing_channels():
    assert not all_done([])
    assert not all_done(
        [
            row("facebook-reels", PublicationStatus.PUBLISHED, "1"),
            row("instagram-reels", PublicationStatus.PUBLISHING),
        ]
    )
    assert all_done(
        [
            row("facebook-reels", PublicationStatus.PUBLISHED, "1"),
            row("instagram-reels", PublicationStatus.FAILED),
            row("threads", PublicationStatus.SKIPPED),
        ]
    )


def test_summary_is_one_ukrainian_message_with_links():
    text = publish_summary(
        RELEASE,
        [
            row("youtube-plitkivtsi", PublicationStatus.PUBLISHED, "dBHk"),
            row("facebook-reels", PublicationStatus.PUBLISHED, "149"),
            row("tiktok-plitkivtsi", PublicationStatus.PUBLISHED, "v_inbox_file~1"),
            row("instagram-reels", PublicationStatus.FAILED),
            row("threads", PublicationStatus.SKIPPED),
        ],
        link,
        HANDLES.get,
    )
    assert text.splitlines() == [
        "«Бочка на дієті» (hivewood, 031-20261228)",
        "✅ Facebook: https://www.facebook.com/reel/149",
        "❌ Instagram: не вийшло, причина й кнопки в повідомленні вище",
        "⏭ Threads: пропущено",
        "📥 TikTok @plitkivtsi: чернетка у вхідних TikTok, виклади її в застосунку",
        "✅ YouTube @plitkivtsi: https://youtube.com/shorts/dBHk",
    ]


def test_buffer_post_is_out_even_before_its_link_is_known():
    # ADR 031: Buffer publishes for real, so nothing waits in the inbox.
    url = "https://www.tiktok.com/@plitkivtsi/video/7"
    lines = publish_summary(
        RELEASE,
        [
            row("tiktok", PublicationStatus.PUBLISHED, "buffer:post1"),
            row("tiktok-plitkivtsi", PublicationStatus.PUBLISHED, url),
        ],
        lambda _, remote_id: remote_id if remote_id.startswith("https://") else "",
        HANDLES.get,
    ).splitlines()
    assert lines[1:] == ["✅ TikTok: вийшло", f"✅ TikTok @plitkivtsi: {url}"]


def test_published_without_link_still_says_it_went_out():
    text = publish_summary(
        RELEASE,
        [row("linkedin-video", PublicationStatus.PUBLISHED, "urn")],
        link,
        HANDLES.get,
    )
    assert text.splitlines()[1] == "✅ LinkedIn: вийшло"

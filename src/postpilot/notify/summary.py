"""T47: one Ukrainian message per project release, sent once every channel is done.

Volodymyr reads the bot in Ukrainian; the per-channel English "published" lines left him
unable to tell where a release went. This text replaces them for project releases.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from postpilot.core.models import Publication, PublicationStatus
from postpilot.core.tiktok import BUFFER_POST

_NETWORKS = {
    "facebook": "Facebook",
    "instagram": "Instagram",
    "youtube": "YouTube",
    "tiktok": "TikTok",
    "linkedin": "LinkedIn",
    "threads": "Threads",
}

DONE = frozenset(
    {PublicationStatus.PUBLISHED, PublicationStatus.FAILED, PublicationStatus.SKIPPED}
)


@dataclass(frozen=True)
class Release:
    title: str
    project: str
    tag: str


def channel_title(channel: str, handle: str | None) -> str:
    """`youtube-plitkivtsi` -> `YouTube @plitkivtsi`, `facebook-reels` -> `Facebook`."""
    name = _NETWORKS.get(channel.partition("-")[0], channel)
    return f"{name} {handle}" if handle else name


def all_done(publications: Iterable[Publication]) -> bool:
    rows = list(publications)
    return bool(rows) and all(row.status in DONE for row in rows)


def publish_summary(
    release: Release,
    publications: Iterable[Publication],
    link: Callable[[str, str], str],
    handle: Callable[[str], str | None],
) -> str:
    """The message; `link(channel, remote_id)` is empty when the network gives no URL."""
    lines = [f"«{release.title}» ({release.project}, {release.tag})"]
    for row in sorted(publications, key=lambda row: row.channel):
        name = channel_title(row.channel, handle(row.channel))
        if row.status == PublicationStatus.PUBLISHED:
            url = link(row.channel, row.remote_id) if row.remote_id else ""
            if url:
                lines.append(f"✅ {name}: {url}")
            elif row.channel.startswith("tiktok") and not (
                row.remote_id or ""
            ).startswith(BUFFER_POST):
                lines.append(
                    f"📥 {name}: чернетка у вхідних TikTok, виклади її в застосунку"
                )
            else:
                lines.append(f"✅ {name}: вийшло")
        elif row.status == PublicationStatus.FAILED:
            lines.append(f"❌ {name}: не вийшло, причина й кнопки в повідомленні вище")
        else:
            lines.append(f"⏭ {name}: пропущено")
    return "\n".join(lines)

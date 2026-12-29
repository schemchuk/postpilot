from dataclasses import dataclass
from typing import Literal

type TikTokMode = Literal["draft", "direct"]
type TikTokToggle = Literal["comment", "duet", "stitch"]

TIKTOK_CAPTION_LIMIT = 2200
# ADR 031: the remote ref, and until TikTok's link is known the remote ID, of a post that
# Buffer published. Any other TikTok remote ID without a link is an inbox draft.
BUFFER_POST = "buffer:"


@dataclass(frozen=True)
class TikTokSelection:
    privacy_level: str | None = None
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False


@dataclass(frozen=True)
class TikTokChoice:
    privacy_level: str
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False

import re

LINKEDIN_TEXT_LIMIT = 3000
REELS_MIN_DURATION = 3
REELS_MAX_DURATION = 90
# T40: a `format: long` release goes to YouTube only. Up to 3 minutes YouTube makes a
# vertical video a Short, so a long one must be longer than that.
SHORTS_MAX_DURATION = 180
LONG_MAX_DURATION = 15 * 60
LONG_VIDEO_BYTES = 500_000_000

_SENTENCE_END = re.compile(r"""[.!?…]+["'”’»“‘)\]]*(?=\s|$)""")


def first_sentence(text: str) -> str:
    end = _SENTENCE_END.search(text)
    return text[: end.end()] if end else text


def shorten_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    budget = limit - 1
    sentence_end = max(
        (m.end() for m in _SENTENCE_END.finditer(text) if m.end() <= budget),
        default=0,
    )
    word_end = max(
        (m.end() for m in re.finditer(r"\S+(?=\s)", text) if m.end() <= budget),
        default=budget,
    )
    return text[: sentence_end or word_end] + "…"

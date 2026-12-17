"""T42: a message that waits for Volodymyr asks one clear question.

His word, 2026-12-17: "коли боту будь-якому з суміжних проектів потребується дія від мене,
нехай він чітко визначає питання і дає варіанти відповідей, які його влаштують".

Every Telegram message with buttons waits for him. Its last line is the question, ending
with "?", and its buttons are the answers that work. An answer that only closes the
question ("Keep", "Done", "Not now") is an ``ack`` button: it clears the buttons and
changes nothing else.
"""

import logging
from collections.abc import Iterable
from typing import Any
from uuid import UUID, uuid4

_LOG = logging.getLogger(__name__)

type Button = dict[str, str]


def ask(context: str, question: str) -> str:
    """Context lines first, the question as the last line."""
    if not is_question(question):
        raise ValueError("A question is one line ending with '?'")
    return f"{context.rstrip()}\n\n{question}" if context.strip() else question


def is_question(line: str) -> bool:
    return "\n" not in line.strip() and line.strip().endswith("?")


def either(*answers: str) -> str:
    """'a, b or c' for a question that names its answers."""
    if len(answers) < 2:
        return "".join(answers)
    return f"{', '.join(answers[:-1])} or {answers[-1]}"


def ack_button(label: str, token: UUID | None = None) -> Button:
    """An answer that only closes the question (handled in approval.py)."""
    return {"text": label, "callback_data": f"ack:{token or uuid4()}"}


def has_buttons(markup: dict[str, Any] | None) -> bool:
    rows = (markup or {}).get("inline_keyboard") or []
    return any(row for row in rows)


def asks_clearly(text: str, markup: dict[str, Any] | None) -> bool:
    """A message with buttons ends with a question; one without buttons may not."""
    if not has_buttons(markup):
        return True
    lines = [line for line in text.splitlines() if line.strip()]
    return bool(lines) and is_question(lines[-1])


def warn_unclear(text: str, markup: dict[str, Any] | None) -> None:
    # Never block delivery: a missing question is a bug to fix, not a reason to stay silent.
    if not asks_clearly(text, markup):
        _LOG.warning("Telegram message with buttons has no question as its last line")


def button_texts(markup: dict[str, Any] | None) -> list[str]:
    rows: Iterable[list[Button]] = (markup or {}).get("inline_keyboard") or []
    return [button["text"] for row in rows for button in row]

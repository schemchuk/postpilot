"""T45: every release still waiting for his Approve, in one list at the bottom of the chat.

His word, 2026-12-20: "зайобує шукати кнопку апрув по історії бота". A project like
history-en sends a week of releases at once and other notices come between the previews,
so `/pending` (and intake, after two or more new previews of one project) sends them again
as one message: a line and an Approve button per release, then "Approve all N".

The list takes over each listed release's `preview_message_id`, so the store's own check
(`resolve_preview` matches the message) refuses a press on the old preview, and the bot
says it was sent again below.
"""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from psycopg import Connection
from psycopg.rows import TupleRow

from postpilot.notify.ask import ask
from postpilot.projects import Projects

type Kind = Literal["p", "e", "r"]

KYIV = ZoneInfo("Europe/Kyiv")
# Telegram caps a message at 4096 characters and a keyboard at 100 buttons.
MAX_LISTED = 20
TITLE_LIMIT = 60
ROW_PREFIX = "lst"
REJECT_PREFIX = "lsx"
ALL_ACTION = "lstall"
NOTHING_WAITS = "Нічого не чекає на твоє схвалення."
RESENT = "Цей перегляд надіслано знову нижче: користуйся списком там"
_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")

# The approval state of each kind of release and the column that holds its preview.
_TABLES: dict[Kind, tuple[str, str]] = {
    "p": ("project_items", "item_id"),
    "e": ("project_edits", "edit_uuid"),
    "r": ("project_replies", "reply_uuid"),
}


@dataclass(frozen=True)
class PendingRelease:
    kind: Kind
    uuid: UUID
    project: str
    tag: str
    title: str
    release_at: datetime
    channels: tuple[str, ...]
    # A reel for his own TikTok whose privacy is not chosen yet: approved on its preview.
    needs_tiktok: bool = False


def _short(text: str | None) -> str:
    line = next(
        (line.strip() for line in (text or "").splitlines() if line.strip()), ""
    )
    return line if len(line) <= TITLE_LIMIT else line[: TITLE_LIMIT - 1] + "…"


def list_pending(
    conn: Connection[TupleRow],
    projects: Projects,
    tiktok_unchosen: Callable[[UUID], bool] | None = None,
) -> list[PendingRelease]:
    """Every tap release in its approval state, oldest release time first."""
    found: list[PendingRelease] = []
    with conn.transaction():
        for row in conn.execute(
            """
            SELECT f.item_id, f.project, f.tag, coalesce(f.title_de, f.title_en),
                coalesce(nullif(f.post_de, ''), f.post_en), f.release_at, f.channels, f.kind
            FROM project_items f JOIN items i ON i.id = f.item_id
            WHERE f.approval = 'tap' AND i.state = 'AWAITING_APPROVAL'
            """
        ).fetchall():
            item_id, project, tag, title, post, release_at, channels, kind = row
            config = projects.get(project)
            targets = (
                tuple(channels)
                if channels is not None
                else (config.channels if config is not None else ())
            )
            uuid = UUID(str(item_id))
            found.append(
                PendingRelease(
                    "p",
                    uuid,
                    project,
                    tag,
                    _short(title or post),
                    release_at,
                    targets,
                    needs_tiktok=kind == "reel"
                    and "tiktok" in targets
                    and tiktok_unchosen is not None
                    and tiktok_unchosen(uuid),
                )
            )
        for row in conn.execute(
            "SELECT edit_uuid, project, tag, title, target, release_at, channels "
            "FROM project_edits WHERE approval = 'tap' AND state = 'AWAITING_APPROVAL'"
        ).fetchall():
            uuid, project, tag, title, target, release_at, channels = row
            found.append(
                PendingRelease(
                    "e",
                    UUID(str(uuid)),
                    project,
                    tag,
                    _short(title) or f"правка reel/{target}",
                    release_at,
                    tuple(channels),
                )
            )
        for row in conn.execute(
            "SELECT reply_uuid, project, tag, reply, target, release_at, channels "
            "FROM project_replies WHERE approval = 'tap' AND state = 'AWAITING_APPROVAL'"
        ).fetchall():
            uuid, project, tag, reply, target, release_at, channels = row
            found.append(
                PendingRelease(
                    "r",
                    UUID(str(uuid)),
                    project,
                    tag,
                    f"відповідь під reel/{target}: {_short(reply)}",
                    release_at,
                    tuple(channels),
                )
            )
    return sorted(found, key=lambda release: (release.release_at, release.tag))


def _when(moment: datetime) -> str:
    local = moment.astimezone(KYIV)
    return f"{_WEEKDAYS[local.weekday()]} {local:%d.%m %H:%M} за Києвом"


def button_label(release: PendingRelease) -> str:
    return f"Схвалити {release.tag}"


def _row(kind: str, uuid: UUID, label: str) -> list[dict[str, str]]:
    """Approve and Reject: the list replaces the preview, so it carries both answers."""
    return [
        {"text": label, "callback_data": f"{ROW_PREFIX}{kind}:{uuid}"},
        {"text": "Відхилити", "callback_data": f"{REJECT_PREFIX}{kind}:{uuid}"},
    ]


def _with_all(rows: list[list[dict[str, str]]]) -> list[list[dict[str, str]]]:
    if len(rows) >= 2:
        rows.append(
            [{"text": f"Схвалити всі {len(rows)}", "callback_data": f"{ALL_ACTION}:0"}]
        )
    return rows


def render(releases: Sequence[PendingRelease]) -> tuple[str, dict[str, Any] | None]:
    """The list message and its keyboard; no keyboard when nothing waits."""
    if not releases:
        return NOTHING_WAITS, None
    shown = releases[:MAX_LISTED]
    lines = [f"Чекають на твоє схвалення: {len(releases)}"]
    rows: list[list[dict[str, str]]] = []
    for number, release in enumerate(shown, 1):
        line = (
            f"{number}. {release.project} {release.tag} · {release.title} · "
            f"{_when(release.release_at)} · {', '.join(release.channels) or '-'}"
        )
        if release.needs_tiktok:
            line += " · спершу вибери в його перегляді, хто бачитиме в TikTok"
        else:
            rows.append(_row(release.kind, release.uuid, button_label(release)))
        lines.append(line)
    if len(releases) > len(shown):
        lines.append(
            f"…і ще {len(releases) - len(shown)}: після цих знову надішли /pending."
        )
    if not rows:
        return "\n".join(lines), None
    return ask("\n".join(lines), "Схвалити чи відхилити?"), {
        "inline_keyboard": _with_all(rows)
    }


def take_over(
    conn: Connection[TupleRow], releases: Iterable[PendingRelease], message_id: int
) -> None:
    """The list becomes the preview of every release it carries a button for."""
    with conn.transaction():
        for release in releases:
            if release.needs_tiktok:
                continue
            table, key = _TABLES[release.kind]
            conn.execute(
                f"UPDATE {table} SET preview_message_id = %s WHERE {key} = %s",
                (message_id, release.uuid),
            )


def send_pending(
    api: Any,
    chat_id: int,
    conn: Connection[TupleRow],
    projects: Projects,
    tiktok_unchosen: Callable[[UUID], bool] | None = None,
) -> int:
    """Send the list at the bottom of the chat; returns how many releases wait."""
    releases = list_pending(conn, projects, tiktok_unchosen)
    text, markup = render(releases)
    message_id = api.send_message(chat_id, text, markup)
    if markup is not None:
        take_over(conn, releases[:MAX_LISTED], message_id)
    return len(releases)


def resent(conn: Connection[TupleRow], kind: Kind, uuid: UUID, message_id: int) -> bool:
    """Still waiting, but its preview is now a later message: the press was on the old one."""
    if kind == "p":
        query = (
            "SELECT 1 FROM project_items f JOIN items i ON i.id = f.item_id "
            "WHERE f.item_id = %s AND f.preview_message_id <> %s "
            "AND f.approval = 'tap' AND i.state = 'AWAITING_APPROVAL'"
        )
    else:
        table, key = _TABLES[kind]
        query = (
            f"SELECT 1 FROM {table} WHERE {key} = %s AND preview_message_id <> %s "
            "AND approval = 'tap' AND state = 'AWAITING_APPROVAL'"
        )
    with conn.transaction():
        return conn.execute(query, (uuid, message_id)).fetchone() is not None


def listed(
    keyboard: Iterable[Iterable[dict[str, Any]]],
) -> list[tuple[Kind, UUID, str]]:
    """The releases a list message still carries a button for: (kind, uuid, label)."""
    found: list[tuple[Kind, UUID, str]] = []
    for row in keyboard:
        for button in row:
            data = button.get("callback_data", "")
            action, _, raw = data.partition(":")
            kind = action.removeprefix(ROW_PREFIX)
            if action.startswith(ROW_PREFIX) and kind in _TABLES:
                try:
                    found.append((kind, UUID(raw), str(button.get("text", ""))))
                except ValueError:
                    continue
    return found


def keyboard_without(
    keyboard: Iterable[Iterable[dict[str, Any]]], gone: set[UUID]
) -> dict[str, Any]:
    """The list's keyboard after some releases were handled; "Approve all" recounted."""
    rows = [
        _row(kind, uuid, label)
        for kind, uuid, label in listed(keyboard)
        if uuid not in gone
    ]
    return {"inline_keyboard": _with_all(rows)}

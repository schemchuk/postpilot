"""Ukrainian words the bot's notices share (T48)."""

WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд")
_STATUS = {"new": "новий", "replaced": "замінено"}


def status_label(status: str) -> str:
    """An intake status as the bot shows it."""
    return _STATUS.get(status, status)


def yes_no(value: bool) -> str:
    return "так" if value else "ні"

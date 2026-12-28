"""Account handles in Telegram text.

Telegram turns a bare ``@name`` into a link to the Telegram user ``name``, which does not
exist for a TikTok or YouTube account. A profile URL keeps the handle readable and links
to the right network instead.
"""

_PROFILE_HOSTS = {"tiktok": "tiktok.com", "youtube": "youtube.com"}


def profile_link(network: str, handle: str) -> str:
    host = _PROFILE_HOSTS.get(network)
    return f"{host}/{handle}" if host else handle


def account_label(name: str, network: str, handle: str | None) -> str:
    return f"{name} ({profile_link(network, handle)})" if handle else name


def tiktok_open(handle: str | None = None) -> list[list[dict[str, str]]]:
    """T34: TikTok gives no URL for one inbox draft; this opens the app on a phone."""
    url = (
        f"https://www.{profile_link('tiktok', handle)}"
        if handle
        else "https://www.tiktok.com/"
    )
    return [[{"text": "Відкрити TikTok", "url": url}]]

from datetime import UTC, datetime

import httpx

from postpilot.config import YouTubeSettings
from postpilot.tokens.store import TokenStore

# Google refresh tokens have no fixed expiry. The schema requires an expiry date.
# Leave room for PostgreSQL to return the date in the session time zone.
REFRESH_TOKEN_STORAGE_EXPIRY = datetime(9000, 1, 1, tzinfo=UTC)


class YouTubeRefreshError(RuntimeError):
    pass


class YouTubeTokenManager:
    def __init__(
        self,
        settings: YouTubeSettings,
        store: TokenStore,
        client: httpx.Client,
        provider: str = "youtube",
    ) -> None:
        # ADR 027 decision 4: every account shares the client, only the refresh token differs.
        self.provider = provider
        self._settings = settings
        self._store = store
        self._client = client

    def access_token(self) -> str:
        token = self._store.get(self.provider)
        if token is None or not token.refresh_token:
            raise YouTubeRefreshError(f"{self.provider}: YouTube refresh token missing")
        return self.refresh(token.refresh_token)

    def refresh(self, refresh_token: str) -> str:
        try:
            response = self._client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": self._settings.client_id,
                    "client_secret": self._settings.client_secret,
                    "refresh_token": refresh_token,
                },
                timeout=30,
                follow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, ValueError):
            pass
        else:
            if isinstance(payload, dict):
                access = payload.get("access_token")
                if isinstance(access, str) and access.strip():
                    return access
        raise YouTubeRefreshError(f"{self.provider}: YouTube token refresh failed")

    def channel_handle(self, access_token: str) -> str | None:
        """Return the handle of the channel the token belongs to."""
        try:
            response = self._client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=30,
                follow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, ValueError):
            raise YouTubeRefreshError(
                f"{self.provider}: YouTube channel lookup failed"
            ) from None
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list) or len(items) != 1:
            return None
        snippet = items[0].get("snippet") if isinstance(items[0], dict) else None
        handle = snippet.get("customUrl") if isinstance(snippet, dict) else None
        if not isinstance(handle, str) or not handle:
            return None
        return handle if handle.startswith("@") else f"@{handle}"

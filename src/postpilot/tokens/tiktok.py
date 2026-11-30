from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

import httpx

from postpilot.config import TikTokSettings
from postpilot.tokens.base import days_left, utc_datetime
from postpilot.tokens.store import TokenStore

# user.info.profile gives user/info the username for the handle check (ADR 027 decision 4).
_SCOPES = "user.info.basic,user.info.profile,video.upload,video.publish"


class TikTokTokenError(RuntimeError):
    pass


class TikTokTokenUnavailable(TikTokTokenError):
    """Consent is missing, expired or revoked. Publishing should be held."""


class TikTokWrongAccount(TikTokTokenError):
    """The consent belongs to another TikTok user than the declared handle."""


@dataclass(frozen=True)
class TikTokGrant:
    open_id: str
    scope: str
    refresh_expires_at: datetime


class TikTokTokenManager:
    refresh_under_days = 30

    def __init__(
        self,
        settings: TikTokSettings,
        store: TokenStore,
        client: httpx.Client,
        clock: Callable[[], datetime],
        provider: str = "tiktok",
        handle: str | None = None,
    ) -> None:
        # ADR 027 decision 4: every account shares the app, only the refresh token differs.
        self.provider = provider
        self.handle = handle
        self.label = f"TikTok {handle}" if handle else "TikTok"
        self.display_name: str | None = None
        self._settings = settings
        self._store = store
        self._client = client
        self._clock = clock

    def days_left(self, now: datetime) -> float | None:
        token = self._store.get(self.provider)
        return days_left(token.expires_at, now) if token else None

    def renewal_url(self, state: str) -> str:
        query = urlencode(
            {
                "client_key": self._settings.client_key,
                "scope": _SCOPES,
                "response_type": "code",
                "redirect_uri": self._settings.redirect_uri,
                "state": state,
            }
        )
        return f"https://www.tiktok.com/v2/auth/authorize/?{query}"

    def complete_renewal(self, code: str) -> datetime:
        with self._store.lock_provider(self.provider):
            access, refresh, grant = self._exchange(
                grant_type="authorization_code",
                code=code,
                redirect_uri=self._settings.redirect_uri,
            )
            self._check_account(access)
            self._save(refresh, grant)
        return grant.refresh_expires_at

    def import_token(self, refresh_token: str) -> TikTokGrant:
        with self._store.lock_provider(self.provider):
            access, refresh, grant = self._exchange(
                grant_type="refresh_token", refresh_token=refresh_token
            )
            self._check_account(access)
            self._save(refresh, grant)
        return grant

    def access_token(self) -> str:
        with self._store.lock_provider(self.provider):
            token = self._store.get(self.provider)
            if (
                not token
                or not token.refresh_token
                or token.expires_at <= self._clock()
            ):
                raise TikTokTokenUnavailable(
                    f"{self.provider}: TikTok refresh token missing or expired"
                )
            access, refresh, grant = self._exchange(
                grant_type="refresh_token", refresh_token=token.refresh_token
            )
            self._save(refresh, grant)
            return access

    def try_refresh(self) -> bool:
        self.access_token()
        return True

    def user_info(self, access_token: str) -> tuple[str, str | None]:
        """Return the display name and, when the consent allows it, the username."""
        for fields in ("open_id,display_name,username", "open_id,display_name"):
            try:
                response = self._client.get(
                    "https://open.tiktokapis.com/v2/user/info/",
                    params={"fields": fields},
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=30,
                    follow_redirects=False,
                )
                payload = response.json()
            except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, ValueError):
                break
            if not isinstance(payload, dict):
                break
            error = payload.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if code == "scope_not_authorized" and "username" in fields:
                continue  # user.info.basic has no username; fall back to the name.
            data = payload.get("data")
            user = data.get("user") if isinstance(data, dict) else None
            if code not in (None, "ok") or not isinstance(user, dict):
                break
            name, username = user.get("display_name"), user.get("username")
            if not isinstance(name, str):
                break
            return name, username if isinstance(username, str) and username else None
        raise TikTokTokenError(f"{self.provider}: TikTok user lookup failed")

    def _check_account(self, access_token: str) -> None:
        # ADR 027 decision 4: an extra account's consent must belong to its handle.
        if self.handle is None:
            return
        name, username = self.user_info(access_token)
        if username is not None and f"@{username}".lower() != self.handle.lower():
            raise TikTokWrongAccount(
                f"{self.provider}: the consent belongs to @{username}, not "
                f"{self.handle}; log in as {self.handle} before giving consent"
            )
        self.display_name = name

    def _save(self, refresh: str, grant: TikTokGrant) -> None:
        # expires_at tracks refresh expiry. The access token is used only in this run.
        self._store.save(self.provider, "", grant.refresh_expires_at, refresh)

    def _exchange(self, **form: str) -> tuple[str, str, TikTokGrant]:
        try:
            response = self._client.post(
                "https://open.tiktokapis.com/v2/oauth/token/",
                data={
                    **form,
                    "client_key": self._settings.client_key,
                    "client_secret": self._settings.client_secret,
                },
                timeout=30,
                follow_redirects=False,
            )
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError
            if payload.get("error") in ("invalid_grant", "revoked", "token_revoked"):
                raise TikTokTokenUnavailable(
                    f"{self.provider}: TikTok consent revoked or invalid"
                )
            response.raise_for_status()
            if payload.get("error"):
                raise ValueError
            access, refresh = payload.get("access_token"), payload.get("refresh_token")
            open_id, scope = payload.get("open_id"), payload.get("scope")
            seconds = payload.get("refresh_expires_in")
            if not (
                isinstance(access, str)
                and isinstance(refresh, str)
                and isinstance(open_id, str)
                and isinstance(scope, str)
                and all(value.strip() for value in (access, refresh, open_id, scope))
            ):
                raise ValueError
            if type(seconds) is not int or seconds <= 0:
                raise ValueError
            expiry = utc_datetime(self._clock()) + timedelta(seconds=seconds)
        except (
            httpx.HTTPError,
            httpx.InvalidURL,
            httpx.StreamError,
            ValueError,
            OverflowError,
            TypeError,
        ):
            raise TikTokTokenError(
                f"{self.provider}: TikTok token exchange failed"
            ) from None
        return access, refresh, TikTokGrant(open_id, scope, expiry)

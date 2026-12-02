"""A narrow Spotify boundary: authorized GET requests and token refresh only."""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import httpx

from .auth import TOKEN_URL
from .config import CLEAN_RUN_SCOPES, PRIVATE_COPY_SCOPES, SCOPES, Settings
from .store import Store, TokenRecord

API_BASE = "https://api.spotify.com/v1"
SPOTIFY_ID = re.compile(r"^[A-Za-z0-9]{22}$")


class SpotifyError(RuntimeError):
    status_code = 502
    code = "spotify_error"


class LoginRequired(SpotifyError):
    status_code = 401
    code = "login_required"


class SpotifyForbidden(SpotifyError):
    status_code = 403
    code = "spotify_forbidden"


class SpotifyNotFound(SpotifyError):
    status_code = 404
    code = "spotify_not_found"


class SpotifyRateLimited(SpotifyError):
    status_code = 503
    code = "spotify_rate_limited"

    def __init__(self, retry_after: float | None):
        self.retry_after = retry_after
        suffix = f" Try again in about {int(retry_after)} seconds." if retry_after is not None else " Try again later."
        super().__init__("Spotify's rate or quota limit was reached." + suffix)


class InvalidSpotifyResponse(SpotifyError):
    code = "invalid_spotify_response"


@dataclass(frozen=True, slots=True)
class PlaylistPage:
    items: list[dict[str, Any] | None]
    total: int


class SpotifyClient:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.settings = settings
        self.store = store
        self.transport = transport
        self.clock = clock
        self.sleep = sleep
        # The current web shell runs in one process. These per-user locks prevent
        # concurrent requests from racing a rotated refresh token. A multi-worker
        # deployment must replace this with a database/distributed refresh lease.
        self._refresh_locks: dict[str, asyncio.Lock] = {}

    @staticmethod
    def _validate_scope(scope: str) -> None:
        if not isinstance(scope, str) or not set(SCOPES).issubset(scope.split()):
            raise LoginRequired("Spotify authorization is missing the required playlist scope. Reconnect Spotify.")

    @staticmethod
    def validate_playlist_id(playlist_id: str) -> str:
        if not SPOTIFY_ID.fullmatch(playlist_id):
            raise SpotifyNotFound("That playlist identifier is invalid.")
        return playlist_id

    async def _refresh(self, session_id: str, token: TokenRecord) -> TokenRecord:
        self._validate_scope(token.scope)
        if not token.refresh_token:
            raise LoginRequired("Spotify must be reconnected because the login cannot be refreshed.")
        try:
            async with httpx.AsyncClient(
                transport=self.transport,
                timeout=self.settings.request_timeout_seconds,
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    TOKEN_URL,
                    data={
                        "client_id": self.settings.client_id,
                        "grant_type": "refresh_token",
                        "refresh_token": token.refresh_token,
                    },
                )
        except httpx.HTTPError:
            raise SpotifyError("Spotify login is temporarily unreachable. Try again later.") from None
        if response.status_code != 200:
            raise LoginRequired("Spotify authorization expired or was rejected. Reconnect Spotify.")
        try:
            data = response.json()
            access_token = data.get("access_token") if isinstance(data, dict) else None
            expires_in = int(data.get("expires_in", 0)) if isinstance(data, dict) else 0
            refresh_token = (data.get("refresh_token") or token.refresh_token) if isinstance(data, dict) else token.refresh_token
            response_scope = data.get("scope") if isinstance(data, dict) else None
            scope = response_scope if response_scope is not None else token.scope
            if not isinstance(access_token, str) or not access_token or expires_in <= 0:
                raise ValueError
            if not isinstance(refresh_token, str) or not refresh_token or not isinstance(scope, str):
                raise ValueError
        except (TypeError, ValueError):
            raise LoginRequired("Spotify returned an invalid refresh response. Reconnect Spotify.") from None
        self._validate_scope(scope)
        expires_at = self.clock() + expires_in
        self.store.save_token(token.user_id, access_token, refresh_token, expires_at, scope)
        refreshed = self.store.token_for_session(session_id)
        if not refreshed or refreshed.user_id != token.user_id:
            raise LoginRequired("The Spotify session is no longer connected.")
        return refreshed

    async def _token(
        self,
        session_id: str,
        force_refresh: bool = False,
        stale_access_token: str | None = None,
    ) -> TokenRecord:
        token = self.store.token_for_session(session_id)
        if not token:
            raise LoginRequired("Connect Spotify to continue.")
        self._validate_scope(token.scope)
        if force_refresh or token.expires_at <= self.clock() + 60:
            lock = self._refresh_locks.setdefault(token.user_id, asyncio.Lock())
            async with lock:
                current = self.store.token_for_session(session_id)
                if not current or current.user_id != token.user_id:
                    raise LoginRequired("The Spotify session is no longer connected.")
                self._validate_scope(current.scope)
                already_refreshed = (
                    force_refresh
                    and stale_access_token is not None
                    and current.access_token != stale_access_token
                )
                if already_refreshed or (not force_refresh and current.expires_at > self.clock() + 60):
                    token = current
                else:
                    token = await self._refresh(session_id, current)
        return token

    @staticmethod
    def _retry_after(response: httpx.Response) -> float | None:
        try:
            value = float(response.headers.get("Retry-After", ""))
            return max(0.0, value)
        except ValueError:
            return None

    async def _request(
        self,
        session_id: str,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        required_scopes: tuple[str, ...] = SCOPES,
        empty_ok: bool = False,
    ) -> dict[str, Any]:
        get_allowed = endpoint in {"/me/playlists", "/search"} or bool(
            re.fullmatch(r"/(?:playlists/[A-Za-z0-9]{22}(?:/items)?|tracks/[A-Za-z0-9]{22})", endpoint)
        )
        post_allowed = endpoint == "/me/playlists" or bool(
            re.fullmatch(r"/playlists/[A-Za-z0-9]{22}/items", endpoint)
        )
        delete_allowed = bool(re.fullmatch(r"/playlists/[A-Za-z0-9]{22}/followers", endpoint))
        if (
            (method == "GET" and not get_allowed)
            or (method == "POST" and not post_allowed)
            or (method == "DELETE" and not delete_allowed)
            or method not in {
            "GET",
            "POST",
            "DELETE",
            }
        ):
            raise ValueError("Unsupported Spotify endpoint")
        token = await self._token(session_id)
        if not set(required_scopes).issubset(token.scope.split()):
            raise LoginRequired("Spotify must be reauthorized for private playlist creation.")
        refreshed_after_401 = False
        retried_rate_limit = False
        while True:
            try:
                async with httpx.AsyncClient(
                    transport=self.transport,
                    timeout=self.settings.request_timeout_seconds,
                    follow_redirects=False,
                ) as client:
                    response = await client.request(
                        method,
                        API_BASE + endpoint,
                        params=params,
                        json=json_body,
                        headers={"Authorization": f"Bearer {token.access_token}"},
                    )
            except httpx.HTTPError:
                raise SpotifyError("Spotify is temporarily unreachable. Try again later.") from None
            if response.status_code == 401 and not refreshed_after_401:
                token = await self._token(
                    session_id,
                    force_refresh=True,
                    stale_access_token=token.access_token,
                )
                if not set(required_scopes).issubset(token.scope.split()):
                    raise LoginRequired("Spotify must be reauthorized for private playlist creation.")
                refreshed_after_401 = True
                continue
            if response.status_code == 429:
                retry_after = self._retry_after(response)
                if (
                    not retried_rate_limit
                    and retry_after is not None
                    and retry_after <= self.settings.max_rate_limit_sleep_seconds
                ):
                    retried_rate_limit = True
                    await self.sleep(retry_after)
                    continue
                raise SpotifyRateLimited(retry_after)
            if response.status_code == 401:
                raise LoginRequired("Spotify authorization is no longer valid. Reconnect Spotify.")
            if response.status_code == 403:
                raise SpotifyForbidden(
                    "Spotify denied access. The cause may be scopes, development allowlisting, ownership, or playlist access."
                )
            if response.status_code == 404:
                raise SpotifyNotFound("Spotify could not find an accessible playlist with that identifier.")
            if response.status_code >= 400:
                raise SpotifyError(f"Spotify could not complete the read request (HTTP {response.status_code}).")
            if empty_ok and not response.content:
                return {}
            try:
                data = response.json()
            except ValueError:
                raise InvalidSpotifyResponse("Spotify returned an unreadable response.") from None
            if not isinstance(data, dict):
                raise InvalidSpotifyResponse("Spotify returned an unexpected response shape.")
            return data

    async def _get(self, session_id: str, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request(session_id, "GET", endpoint, params=params)

    def has_scopes(self, session_id: str, scopes: tuple[str, ...]) -> bool:
        token = self.store.token_for_session(session_id)
        return bool(token and set(scopes).issubset(token.scope.split()))

    async def search_tracks(self, session_id: str, query: str, limit: int = 10) -> list[dict[str, Any]]:
        query = query.strip()
        if not query or len(query) > 300 or not 1 <= limit <= 10:
            raise ValueError("Invalid Spotify search request")
        data = await self._get(session_id, "/search", {"q": query, "type": "track", "limit": limit})
        tracks = data.get("tracks")
        items = tracks.get("items") if isinstance(tracks, dict) else None
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise InvalidSpotifyResponse("Spotify returned invalid search results.")
        return items

    async def get_track(self, session_id: str, track_id: str) -> dict[str, Any]:
        if not SPOTIFY_ID.fullmatch(track_id):
            raise ValueError("Invalid Spotify track identifier")
        return await self._get(session_id, f"/tracks/{track_id}")

    async def create_private_playlist(
        self,
        session_id: str,
        name: str,
        description: str,
    ) -> dict[str, Any]:
        if not name or len(name) > 100 or len(description) > 300:
            raise ValueError("Invalid destination playlist metadata")
        data = await self._request(
            session_id,
            "POST",
            "/me/playlists",
            json_body={"name": name, "public": False, "collaborative": False, "description": description},
            required_scopes=PRIVATE_COPY_SCOPES,
        )
        playlist_id = data.get("id")
        if not isinstance(playlist_id, str) or not SPOTIFY_ID.fullmatch(playlist_id):
            raise InvalidSpotifyResponse("Spotify returned an invalid created playlist.")
        return data

    async def add_playlist_items(self, session_id: str, playlist_id: str, uris: list[str]) -> dict[str, Any]:
        playlist_id = self.validate_playlist_id(playlist_id)
        if not 1 <= len(uris) <= 100 or any(
            not isinstance(uri, str) or not re.fullmatch(r"spotify:(?:track|episode):[A-Za-z0-9]{22}", uri)
            for uri in uris
        ):
            raise ValueError("A destination chunk must contain 1 to 100 Spotify URIs.")
        return await self._request(
            session_id,
            "POST",
            f"/playlists/{playlist_id}/items",
            json_body={"uris": uris},
            required_scopes=PRIVATE_COPY_SCOPES,
        )

    async def remove_playlist_from_library(self, session_id: str, playlist_id: str) -> None:
        """Remove an owned source playlist only after the caller's final verification."""
        playlist_id = self.validate_playlist_id(playlist_id)
        await self._request(
            session_id,
            "DELETE",
            f"/playlists/{playlist_id}/followers",
            required_scopes=CLEAN_RUN_SCOPES,
            empty_ok=True,
        )

    @staticmethod
    def _page(data: dict[str, Any], *, offset: int, maximum_items: int) -> PlaylistPage:
        items = data.get("items")
        total = data.get("total")
        if (
            not isinstance(items, list)
            or isinstance(total, bool)
            or not isinstance(total, int)
            or total < 0
            or len(items) > maximum_items
            or offset > total
            or offset + len(items) > total
        ):
            raise InvalidSpotifyResponse("Spotify returned an invalid paginated response.")
        if any(item is not None and not isinstance(item, dict) for item in items):
            raise InvalidSpotifyResponse("Spotify returned invalid playlist items.")
        return PlaylistPage(items, total)

    async def list_playlists(self, session_id: str) -> list[dict[str, Any] | None]:
        results: list[dict[str, Any] | None] = []
        offset = 0
        seen_offsets: set[int] = set()
        expected_total: int | None = None
        for _ in range(self.settings.max_playlist_pages):
            if offset in seen_offsets:
                raise InvalidSpotifyResponse("Spotify playlist pagination repeated an offset.")
            seen_offsets.add(offset)
            page = self._page(
                await self._get(session_id, "/me/playlists", {"limit": 50, "offset": offset}),
                offset=offset,
                maximum_items=50,
            )
            if expected_total is None:
                expected_total = page.total
            elif page.total != expected_total:
                raise InvalidSpotifyResponse("Spotify playlist pagination changed total during traversal.")
            results.extend(page.items)
            if len(results) == page.total:
                return results
            if not page.items:
                raise InvalidSpotifyResponse("Spotify playlist pagination ended before the reported total.")
            offset += len(page.items)
        raise InvalidSpotifyResponse("Spotify playlist pagination exceeded the configured safety bound.")

    async def get_playlist(self, session_id: str, playlist_id: str) -> dict[str, Any]:
        playlist_id = self.validate_playlist_id(playlist_id)
        return await self._get(
            session_id,
            f"/playlists/{playlist_id}",
            {"fields": "id,name,owner,collaborative,public,snapshot_id,external_urls"},
        )

    async def playlist_items(self, session_id: str, playlist_id: str) -> list[dict[str, Any] | None]:
        playlist_id = self.validate_playlist_id(playlist_id)
        results: list[dict[str, Any] | None] = []
        offset = 0
        seen_offsets: set[int] = set()
        expected_total: int | None = None
        for _ in range(self.settings.max_item_pages):
            if offset in seen_offsets:
                raise InvalidSpotifyResponse("Spotify item pagination repeated an offset.")
            seen_offsets.add(offset)
            page = self._page(
                await self._get(
                    session_id,
                    f"/playlists/{playlist_id}/items",
                    {"limit": 50, "offset": offset},
                ),
                offset=offset,
                maximum_items=50,
            )
            if expected_total is None:
                expected_total = page.total
            elif page.total != expected_total:
                raise InvalidSpotifyResponse("Spotify item pagination changed total during traversal.")
            results.extend(page.items)
            if len(results) == page.total:
                return results
            if not page.items:
                raise InvalidSpotifyResponse("Spotify item pagination ended before the reported total.")
            offset += len(page.items)
        raise InvalidSpotifyResponse("Spotify item pagination exceeded the configured safety bound.")

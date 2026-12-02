"""Authorization Code PKCE for a server-side, per-session Spotify login."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from .config import CLEAN_RUN_SCOPES, PRIVATE_COPY_SCOPES, SCOPES, Settings
from .store import Session, Store

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
PROFILE_URL = "https://api.spotify.com/v1/me"


class AuthError(RuntimeError):
    """A user-actionable authentication error that contains no credentials."""


@dataclass(frozen=True, slots=True)
class TokenPayload:
    access_token: str
    refresh_token: str
    expires_at: float
    scope: str


@dataclass(frozen=True, slots=True)
class AuthCompletion:
    session: Session
    continuation: str | None


class AuthService:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=time.time,
    ):
        self.settings = settings
        self.store = store
        self.transport = transport
        self.clock = clock

    def begin(
        self,
        session_id: str,
        requested_scopes: tuple[str, ...] = SCOPES,
        continuation: str | None = None,
    ) -> str:
        if requested_scopes not in {SCOPES, PRIVATE_COPY_SCOPES, CLEAN_RUN_SCOPES}:
            raise AuthError("Unsupported Spotify permission request.")
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        state = secrets.token_urlsafe(32)
        scope_text = " ".join(requested_scopes)
        self.store.create_oauth_attempt(
            session_id,
            state,
            verifier,
            self.settings.oauth_ttl_seconds,
            scope_text,
            continuation,
        )
        query = urlencode(
            {
                "client_id": self.settings.client_id,
                "response_type": "code",
                "redirect_uri": self.settings.redirect_uri,
                "scope": scope_text,
                "state": state,
                "code_challenge_method": "S256",
                "code_challenge": challenge,
            }
        )
        return f"{AUTHORIZE_URL}?{query}"

    def _decode_token(
        self,
        response: httpx.Response,
        requested_scopes: tuple[str, ...] = SCOPES,
    ) -> TokenPayload:
        if response.status_code != 200:
            raise AuthError("Spotify rejected or expired the login. Start the connection again.")
        try:
            data = response.json()
            if not isinstance(data, dict):
                raise ValueError
            access_token = data.get("access_token")
            refresh_token = data.get("refresh_token")
            expires_in = int(data.get("expires_in", 0))
            scope = data.get("scope", "")
            if not isinstance(access_token, str) or not access_token or expires_in <= 0:
                raise ValueError
            if not isinstance(refresh_token, str) or not refresh_token:
                raise ValueError
            if not isinstance(scope, str):
                raise ValueError
            if not scope or not set(requested_scopes).issubset(scope.split()):
                raise AuthError("Spotify did not grant every required playlist permission. Reconnect and approve access.")
            return TokenPayload(access_token, refresh_token, self.clock() + expires_in, scope)
        except AuthError:
            raise
        except (TypeError, ValueError):
            raise AuthError("Spotify returned an invalid login response. Start the connection again.") from None

    async def complete(self, session_id: str, state: str, code: str) -> AuthCompletion:
        if not state or not code:
            raise AuthError("Spotify did not return a complete login response.")
        attempt = self.store.consume_oauth_attempt(session_id, state)
        if not attempt:
            raise AuthError("This login response is invalid, expired, or already used.")
        requested_scopes = tuple(attempt.requested_scopes.split())
        if requested_scopes not in {SCOPES, PRIVATE_COPY_SCOPES, CLEAN_RUN_SCOPES}:
            raise AuthError("This login permission request is invalid.")
        existing = self.store.get_session(session_id)
        expected_user_id = existing.user_id if existing else None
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
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.settings.redirect_uri,
                        "code_verifier": attempt.verifier,
                    },
                )
                token = self._decode_token(response, requested_scopes)
                profile_response = await client.get(
                    PROFILE_URL,
                    headers={"Authorization": f"Bearer {token.access_token}"},
                )
        except httpx.HTTPError:
            raise AuthError("Spotify login is temporarily unreachable. Try again later.") from None
        if profile_response.status_code != 200:
            raise AuthError("Spotify could not verify the connected account. Start the connection again.")
        try:
            profile = profile_response.json()
            user_id = profile.get("id") if isinstance(profile, dict) else None
            if not isinstance(user_id, str) or not user_id or len(user_id) > 200:
                raise ValueError
        except (TypeError, ValueError):
            raise AuthError("Spotify returned an invalid account profile. Start the connection again.") from None
        if expected_user_id is not None and user_id != expected_user_id:
            raise AuthError("Spotify returned a different account. Reauthorize with the connected account.")
        replacement = self.store.save_token_and_rotate_session(
            session_id,
            user_id,
            token.access_token,
            token.refresh_token,
            token.expires_at,
            token.scope,
            self.settings.session_ttl_seconds,
            expected_user_id,
        )
        return AuthCompletion(replacement, attempt.continuation)

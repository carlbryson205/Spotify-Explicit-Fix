"""Environment configuration with fail-closed production validation."""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

DEFAULT_REDIRECT_URI = "http://127.0.0.1:8000/auth/callback"
SCOPES = (
    "playlist-read-private",
)
PRIVATE_COPY_SCOPES = (
    "playlist-read-private",
    "playlist-modify-private",
)
CLEAN_RUN_SCOPES = (
    "playlist-read-private",
    "playlist-modify-private",
    "playlist-modify-public",
)


class ConfigurationError(RuntimeError):
    """A safe, actionable configuration failure."""


def _fernet_key(encryption_key: str, app_secret: str) -> bytes:
    if encryption_key:
        try:
            raw = encryption_key.encode("ascii")
            Fernet(raw)
            return raw
        except (ValueError, TypeError):
            raise ConfigurationError("TOKEN_ENCRYPTION_KEY must be a valid Fernet key.") from None
    if len(app_secret) < 32:
        raise ConfigurationError("Set TOKEN_ENCRYPTION_KEY or an APP_SECRET of at least 32 characters.")
    return base64.urlsafe_b64encode(hashlib.sha256(app_secret.encode()).digest())


@dataclass(frozen=True, slots=True)
class Settings:
    client_id: str
    redirect_uri: str
    database_path: Path
    encryption_key: bytes
    environment: str = "development"
    cookie_secure: bool = False
    session_ttl_seconds: int = 60 * 60 * 24 * 7
    oauth_ttl_seconds: int = 10 * 60
    request_timeout_seconds: float = 15.0
    max_rate_limit_sleep_seconds: float = 1.0
    max_playlist_pages: int = 100
    max_item_pages: int = 200

    @property
    def origin(self) -> str:
        parts = urlsplit(self.redirect_uri)
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme}://{parts.hostname}{port}"

    @classmethod
    def from_env(cls) -> "Settings":
        environment = os.getenv("APP_ENV", "development").strip().lower()
        client_id = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
        if not client_id or client_id == "your_client_id_here":
            raise ConfigurationError("Set SPOTIFY_CLIENT_ID before starting the web app.")

        redirect_uri = os.getenv("SPOTIFY_REDIRECT_URI", DEFAULT_REDIRECT_URI).strip()
        parts = urlsplit(redirect_uri)
        is_exact_loopback = (
            parts.scheme == "http"
            and parts.hostname == "127.0.0.1"
            and parts.port is not None
            and parts.path == "/auth/callback"
            and not parts.query
            and not parts.fragment
        )
        is_https = (
            parts.scheme == "https"
            and bool(parts.hostname)
            and parts.path == "/auth/callback"
            and not parts.query
            and not parts.fragment
        )
        if not (is_exact_loopback or is_https) or parts.hostname == "localhost":
            raise ConfigurationError(
                "SPOTIFY_REDIRECT_URI must be an exact HTTPS /auth/callback URL or an http://127.0.0.1 loopback URL."
            )

        secure_text = os.getenv("COOKIE_SECURE", "true" if environment == "production" else "false").strip().lower()
        if secure_text not in {"true", "false"}:
            raise ConfigurationError("COOKIE_SECURE must be true or false.")
        cookie_secure = secure_text == "true"
        if environment == "production" and (not cookie_secure or not is_https):
            raise ConfigurationError("Production requires an HTTPS redirect and COOKIE_SECURE=true.")

        encryption_key = _fernet_key(
            os.getenv("TOKEN_ENCRYPTION_KEY", "").strip(),
            os.getenv("APP_SECRET", ""),
        )
        database_path = Path(os.getenv("APP_DATABASE", ".spotify-explicit-fix.sqlite3")).resolve()
        return cls(
            client_id=client_id,
            redirect_uri=redirect_uri,
            database_path=database_path,
            encryption_key=encryption_key,
            environment=environment,
            cookie_secure=cookie_secure,
        )

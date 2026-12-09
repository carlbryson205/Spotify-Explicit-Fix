"""SQLite persistence for opaque sessions and encrypted, tenant-bound tokens."""

from __future__ import annotations

import secrets
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken


class StoreError(RuntimeError):
    """Persistence failed without exposing stored credentials."""


@dataclass(frozen=True, slots=True)
class Session:
    id: str
    user_id: str | None
    csrf_token: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class TokenRecord:
    user_id: str
    access_token: str
    refresh_token: str | None
    expires_at: float
    scope: str


@dataclass(frozen=True, slots=True)
class OAuthAttempt:
    state: str
    session_id: str
    verifier: str
    requested_scopes: str
    continuation: str | None


class Store:
    def __init__(self, path: str | Path, encryption_key: bytes, clock=time.time):
        self.path = str(path)
        self._fernet = Fernet(encryption_key)
        self._clock = clock

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT,
                    csrf_token TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
                CREATE TABLE IF NOT EXISTS oauth_attempts (
                    state TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    verifier TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    requested_scopes TEXT NOT NULL DEFAULT 'playlist-read-private',
                    continuation TEXT
                );
                CREATE TABLE IF NOT EXISTS tokens (
                    user_id TEXT PRIMARY KEY,
                    access_token BLOB NOT NULL,
                    refresh_token BLOB,
                    expires_at REAL NOT NULL,
                    scope TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS discovered_playlists (
                    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                    playlist_id TEXT NOT NULL,
                    eligible INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    seen_at REAL NOT NULL,
                    PRIMARY KEY(session_id, playlist_id)
                );
                CREATE TABLE IF NOT EXISTS scans (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, playlist_id TEXT NOT NULL,
                    playlist_name TEXT NOT NULL, snapshot_id TEXT NOT NULL,
                    occurrences_json TEXT NOT NULL, before_uris_json TEXT NOT NULL,
                    occurrences_hash TEXT NOT NULL DEFAULT '', before_hash TEXT NOT NULL, lossless INTEGER NOT NULL,
                    lossless_reason TEXT,
                    created_at REAL NOT NULL, expires_at REAL NOT NULL, invalidated INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS scans_user ON scans(user_id, id);
                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY, scan_id TEXT NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL, position INTEGER NOT NULL, candidate_json TEXT NOT NULL,
                    resolver_version TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS evidence_scan ON evidence(scan_id, position);
                CREATE TABLE IF NOT EXISTS drafts (
                    scan_id TEXT PRIMARY KEY REFERENCES scans(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL, choices_json TEXT NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS plans (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, scan_id TEXT NOT NULL REFERENCES scans(id),
                    source_playlist_id TEXT NOT NULL, source_name TEXT NOT NULL, source_snapshot TEXT NOT NULL,
                    before_uris_json TEXT NOT NULL, before_hash TEXT NOT NULL,
                    after_uris_json TEXT NOT NULL, after_hash TEXT NOT NULL,
                    approvals_json TEXT NOT NULL, omissions_json TEXT NOT NULL DEFAULT '[]',
                    resolver_version TEXT NOT NULL,
                    plan_hash TEXT NOT NULL, sealed_at REAL NOT NULL, expires_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS plans_user ON plans(user_id, id);
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, plan_id TEXT NOT NULL REFERENCES plans(id),
                    plan_hash TEXT NOT NULL, status TEXT NOT NULL, destination_id TEXT,
                    destination_url TEXT, next_chunk INTEGER NOT NULL DEFAULT 0,
                    error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(user_id, plan_hash)
                );
                CREATE TABLE IF NOT EXISTS job_operations (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                    operation_index INTEGER NOT NULL, operation_type TEXT NOT NULL,
                    uris_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
                    expected_before_json TEXT NOT NULL, expected_after_json TEXT NOT NULL,
                    status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(job_id, operation_index)
                );
                CREATE TABLE IF NOT EXISTS clean_runs (
                    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, status TEXT NOT NULL,
                    playlist_total INTEGER NOT NULL DEFAULT 0,
                    explicit_total INTEGER NOT NULL DEFAULT 0,
                    replacement_total INTEGER NOT NULL DEFAULT 0,
                    error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS clean_runs_user ON clean_runs(user_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS clean_run_playlists (
                    id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL REFERENCES clean_runs(id) ON DELETE CASCADE,
                    user_id TEXT NOT NULL, playlist_id TEXT NOT NULL, playlist_name TEXT NOT NULL,
                    status TEXT NOT NULL, scan_id TEXT, plan_id TEXT, job_id TEXT,
                    explicit_count INTEGER NOT NULL DEFAULT 0,
                    replacement_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT, source_removed_at REAL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(run_id, playlist_id)
                );
                CREATE INDEX IF NOT EXISTS clean_run_playlists_run ON clean_run_playlists(run_id, created_at);
                CREATE TABLE IF NOT EXISTS clean_run_operations (
                    id TEXT PRIMARY KEY,
                    run_playlist_id TEXT NOT NULL REFERENCES clean_run_playlists(id) ON DELETE CASCADE,
                    operation_type TEXT NOT NULL, status TEXT NOT NULL, error TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL,
                    UNIQUE(run_playlist_id, operation_type)
                );
                """
            )
            columns = {row["name"] for row in db.execute("PRAGMA table_info(oauth_attempts)")}
            if "requested_scopes" not in columns:
                db.execute(
                    "ALTER TABLE oauth_attempts ADD COLUMN requested_scopes TEXT NOT NULL DEFAULT 'playlist-read-private'"
                )
            if "continuation" not in columns:
                db.execute("ALTER TABLE oauth_attempts ADD COLUMN continuation TEXT")
            scan_columns = {row["name"] for row in db.execute("PRAGMA table_info(scans)")}
            if "occurrences_hash" not in scan_columns:
                db.execute("ALTER TABLE scans ADD COLUMN occurrences_hash TEXT NOT NULL DEFAULT ''")
            if "lossless_reason" not in scan_columns:
                db.execute("ALTER TABLE scans ADD COLUMN lossless_reason TEXT")
                db.execute(
                    """UPDATE scans SET lossless=0,
                       lossless_reason='This scan predates source-availability validation; run a new scan.'"""
                )
            plan_columns = {row["name"] for row in db.execute("PRAGMA table_info(plans)")}
            if "omissions_json" not in plan_columns:
                db.execute("ALTER TABLE plans ADD COLUMN omissions_json TEXT NOT NULL DEFAULT '[]'")

    def create_session(self, ttl_seconds: int) -> Session:
        now = self._clock()
        session = Session(secrets.token_urlsafe(32), None, secrets.token_urlsafe(32), now + ttl_seconds)
        with self._connect() as db:
            db.execute(
                "INSERT INTO sessions(id, user_id, csrf_token, created_at, expires_at) VALUES (?, NULL, ?, ?, ?)",
                (session.id, session.csrf_token, now, session.expires_at),
            )
        return session

    def get_session(self, session_id: str | None) -> Session | None:
        if not session_id:
            return None
        with self._connect() as db:
            row = db.execute(
                "SELECT id, user_id, csrf_token, expires_at FROM sessions WHERE id = ? AND expires_at > ?",
                (session_id, self._clock()),
            ).fetchone()
        return Session(**dict(row)) if row else None

    def bind_session(self, session_id: str, user_id: str) -> None:
        with self._connect() as db:
            result = db.execute(
                "UPDATE sessions SET user_id = ? WHERE id = ? AND expires_at > ?",
                (user_id, session_id, self._clock()),
            )
            if result.rowcount != 1:
                raise StoreError("The login session expired. Start again.")

    def save_token_and_rotate_session(
        self,
        session_id: str,
        user_id: str,
        access_token: str,
        refresh_token: str,
        expires_at: float,
        scope: str,
        ttl_seconds: int,
        expected_user_id: str | None = None,
    ) -> Session:
        """Atomically persist credentials and replace the anonymous login session."""
        now = self._clock()
        replacement = Session(secrets.token_urlsafe(32), user_id, secrets.token_urlsafe(32), now + ttl_seconds)
        encrypted_access = self._fernet.encrypt(access_token.encode())
        encrypted_refresh = self._fernet.encrypt(refresh_token.encode())
        try:
            with self._connect() as db:
                row = db.execute(
                    "SELECT id, user_id FROM sessions WHERE id = ? AND expires_at > ?",
                    (session_id, now),
                ).fetchone()
                if not row:
                    raise StoreError("The login session expired. Start again.")
                if expected_user_id is not None and row["user_id"] != expected_user_id:
                    raise StoreError("The reauthorization account does not match this session.")
                db.execute(
                    "INSERT INTO sessions(id, user_id, csrf_token, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
                    (replacement.id, user_id, replacement.csrf_token, now, replacement.expires_at),
                )
                db.execute(
                    """INSERT INTO tokens(user_id, access_token, refresh_token, expires_at, scope, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?)
                       ON CONFLICT(user_id) DO UPDATE SET access_token=excluded.access_token,
                       refresh_token=excluded.refresh_token, expires_at=excluded.expires_at,
                       scope=excluded.scope, updated_at=excluded.updated_at""",
                    (user_id, encrypted_access, encrypted_refresh, expires_at, scope, now),
                )
                deleted = db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
                if deleted.rowcount != 1:
                    raise StoreError("The login session expired. Start again.")
        except sqlite3.Error:
            raise StoreError("The Spotify login could not be saved. Start again.") from None
        return replacement

    def create_oauth_attempt(
        self,
        session_id: str,
        state: str,
        verifier: str,
        ttl_seconds: int,
        requested_scopes: str = "playlist-read-private",
        continuation: str | None = None,
    ) -> None:
        now = self._clock()
        with self._connect() as db:
            db.execute("DELETE FROM oauth_attempts WHERE expires_at <= ?", (now,))
            db.execute("DELETE FROM oauth_attempts WHERE session_id = ?", (session_id,))
            db.execute(
                """INSERT INTO oauth_attempts(
                       state, session_id, verifier, expires_at, requested_scopes, continuation
                   ) VALUES (?, ?, ?, ?, ?, ?)""",
                (state, session_id, verifier, now + ttl_seconds, requested_scopes, continuation),
            )

    def consume_oauth_attempt(self, session_id: str, state: str) -> OAuthAttempt | None:
        now = self._clock()
        with self._connect() as db:
            row = db.execute(
                "SELECT state, session_id, verifier, requested_scopes, continuation FROM oauth_attempts "
                "WHERE state = ? AND session_id = ? AND expires_at > ?",
                (state, session_id, now),
            ).fetchone()
            if not row:
                return None
            db.execute("DELETE FROM oauth_attempts WHERE state = ?", (state,))
        return OAuthAttempt(**dict(row))

    def save_token(
        self,
        user_id: str,
        access_token: str,
        refresh_token: str | None,
        expires_at: float,
        scope: str,
    ) -> None:
        encrypted_access = self._fernet.encrypt(access_token.encode())
        encrypted_refresh = self._fernet.encrypt(refresh_token.encode()) if refresh_token else None
        with self._connect() as db:
            db.execute(
                """INSERT INTO tokens(user_id, access_token, refresh_token, expires_at, scope, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET access_token=excluded.access_token,
                   refresh_token=COALESCE(excluded.refresh_token, tokens.refresh_token),
                   expires_at=excluded.expires_at, scope=excluded.scope, updated_at=excluded.updated_at""",
                (user_id, encrypted_access, encrypted_refresh, expires_at, scope, self._clock()),
            )

    def token_for_session(self, session_id: str) -> TokenRecord | None:
        with self._connect() as db:
            row = db.execute(
                """SELECT t.user_id, t.access_token, t.refresh_token, t.expires_at, t.scope
                   FROM sessions s JOIN tokens t ON t.user_id = s.user_id
                   WHERE s.id = ? AND s.expires_at > ? AND s.user_id IS NOT NULL""",
                (session_id, self._clock()),
            ).fetchone()
        if not row:
            return None
        try:
            return TokenRecord(
                user_id=row["user_id"],
                access_token=self._fernet.decrypt(row["access_token"]).decode(),
                refresh_token=(self._fernet.decrypt(row["refresh_token"]).decode() if row["refresh_token"] else None),
                expires_at=float(row["expires_at"]),
                scope=row["scope"],
            )
        except (InvalidToken, UnicodeDecodeError):
            raise StoreError("Stored Spotify credentials cannot be decrypted. Reconnect Spotify.") from None

    def remember_playlist(self, session_id: str, playlist_id: str, eligible: bool, reason: str) -> None:
        with self._connect() as db:
            db.execute(
                """INSERT INTO discovered_playlists(session_id, playlist_id, eligible, reason, seen_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(session_id, playlist_id) DO UPDATE SET eligible=excluded.eligible,
                   reason=excluded.reason, seen_at=excluded.seen_at""",
                (session_id, playlist_id, int(eligible), reason, self._clock()),
            )

    def discovered_playlist(self, session_id: str, playlist_id: str) -> tuple[bool, str] | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT eligible, reason FROM discovered_playlists WHERE session_id = ? AND playlist_id = ?",
                (session_id, playlist_id),
            ).fetchone()
        return (bool(row["eligible"]), row["reason"]) if row else None

    def disconnect(self, session_id: str) -> None:
        with self._connect() as db:
            row = db.execute("SELECT user_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
            if row and row["user_id"]:
                db.execute("DELETE FROM tokens WHERE user_id = ?", (row["user_id"],))
                db.execute("DELETE FROM sessions WHERE user_id = ?", (row["user_id"],))
            else:
                db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

    def delete_session(self, session_id: str) -> None:
        with self._connect() as db:
            db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))

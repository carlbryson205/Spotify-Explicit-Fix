"""Lossless, occurrence-oriented normalization for Spotify playlist reads."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .spotify_client import InvalidSpotifyResponse, SpotifyClient, SpotifyForbidden
from .store import Store


@dataclass(frozen=True, slots=True)
class PlaylistSummary:
    id: str
    name: str
    owner_id: str | None
    collaborative: bool
    eligible: bool
    disabled_reason: str | None
    link: str | None


@dataclass(frozen=True, slots=True)
class Occurrence:
    position: int
    raw_uri: str | None
    item_type: str | None
    null_slot: bool
    is_local: bool
    explicit: bool | None
    explicit_status: str
    name: str | None
    artists: tuple[str, ...]
    link: str | None
    source_shape: str
    _raw_wrapper_json: str

    @property
    def raw_wrapper(self) -> dict[str, Any] | None:
        """Return a fresh copy while the stored canonical JSON remains immutable."""
        return json.loads(self._raw_wrapper_json)

    def to_dict(self) -> dict[str, Any]:
        return {
            "position": self.position,
            "raw_uri": self.raw_uri,
            "item_type": self.item_type,
            "null_slot": self.null_slot,
            "is_local": self.is_local,
            "explicit": self.explicit,
            "explicit_status": self.explicit_status,
            "name": self.name,
            "artists": list(self.artists),
            "link": self.link,
            "source_shape": self.source_shape,
            "raw_wrapper": self.raw_wrapper,
        }


@dataclass(frozen=True, slots=True)
class ScanResult:
    playlist_id: str
    playlist_name: str
    snapshot_before: str
    snapshot_after: str
    conflict: bool
    stable: bool
    scanned_count: int
    occurrences: tuple[Occurrence, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "playlist_id": self.playlist_id,
            "playlist_name": self.playlist_name,
            "snapshot_before": self.snapshot_before,
            "snapshot_after": self.snapshot_after,
            "conflict": self.conflict,
            "stable": self.stable,
            "scanned_count": self.scanned_count,
            "occurrences": [item.to_dict() for item in self.occurrences],
        }


def _safe_string(value: Any, maximum: int = 500) -> str | None:
    return value[:maximum] if isinstance(value, str) and value else None


def _canonical_wrapper(wrapper: dict[str, Any] | None) -> str:
    try:
        return json.dumps(wrapper, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        raise InvalidSpotifyResponse("Spotify returned a playlist item that is not valid JSON.") from None


def playlist_eligibility(playlist: dict[str, Any], user_id: str) -> tuple[bool, str | None]:
    owner = playlist.get("owner")
    owner_id = owner.get("id") if isinstance(owner, dict) else None
    if owner_id != user_id:
        return False, "Only playlists owned by the connected account are eligible."
    if playlist.get("collaborative") is True:
        return False, "Collaborative playlists are not supported in this version."
    return True, None


def normalize_occurrence(wrapper: dict[str, Any] | None, position: int) -> Occurrence:
    raw_wrapper_json = _canonical_wrapper(wrapper)
    source_shape = "current"
    item: dict[str, Any] | None
    if wrapper is None:
        item = None
    elif "item" in wrapper:
        item = wrapper.get("item")
    elif "track" in wrapper:
        source_shape = "legacy_track"
        item = wrapper.get("track")
    else:
        raise InvalidSpotifyResponse("Spotify returned a playlist slot without an item field.")
    if item is not None and not isinstance(item, dict):
        raise InvalidSpotifyResponse("Spotify returned an invalid playlist item.")
    if item is None:
        return Occurrence(
            position,
            None,
            None,
            True,
            False,
            None,
            "unknown",
            None,
            (),
            None,
            source_shape,
            raw_wrapper_json,
        )

    explicit_value = item.get("explicit")
    explicit = explicit_value if isinstance(explicit_value, bool) else None
    explicit_status = "explicit" if explicit is True else "not_explicit_or_unknown" if explicit is False else "unknown"
    artists_value = item.get("artists")
    artists: list[str] = []
    if isinstance(artists_value, list):
        for artist in artists_value:
            if isinstance(artist, dict) and (name := _safe_string(artist.get("name"))):
                artists.append(name)
    external = item.get("external_urls")
    link = _safe_string(external.get("spotify"), 1000) if isinstance(external, dict) else None
    return Occurrence(
        position=position,
        raw_uri=_safe_string(item.get("uri"), 1000),
        item_type=_safe_string(item.get("type"), 100),
        null_slot=False,
        is_local=wrapper.get("is_local") is True or item.get("is_local") is True,
        explicit=explicit,
        explicit_status=explicit_status,
        name=_safe_string(item.get("name")),
        artists=tuple(artists),
        link=link,
        source_shape=source_shape,
        _raw_wrapper_json=raw_wrapper_json,
    )


class PlaylistScanner:
    def __init__(self, client: SpotifyClient, store: Store):
        self.client = client
        self.store = store

    async def discover(self, session_id: str, user_id: str) -> list[PlaylistSummary]:
        playlists = await self.client.list_playlists(session_id)
        summaries: list[PlaylistSummary] = []
        for playlist in playlists:
            if playlist is None:
                continue
            playlist_id = playlist.get("id")
            if not isinstance(playlist_id, str):
                continue
            try:
                self.client.validate_playlist_id(playlist_id)
            except Exception:
                continue
            eligible, reason = playlist_eligibility(playlist, user_id)
            owner = playlist.get("owner")
            owner_id = owner.get("id") if isinstance(owner, dict) and isinstance(owner.get("id"), str) else None
            external = playlist.get("external_urls")
            link = _safe_string(external.get("spotify"), 1000) if isinstance(external, dict) else None
            summary = PlaylistSummary(
                id=playlist_id,
                name=_safe_string(playlist.get("name")) or "Untitled playlist",
                owner_id=owner_id,
                collaborative=playlist.get("collaborative") is True,
                eligible=eligible,
                disabled_reason=reason,
                link=link,
            )
            self.store.remember_playlist(session_id, playlist_id, eligible, reason or "")
            summaries.append(summary)
        return summaries

    async def scan(self, session_id: str, user_id: str, playlist_id: str) -> ScanResult:
        self.client.validate_playlist_id(playlist_id)
        discovered = self.store.discovered_playlist(session_id, playlist_id)
        if not discovered:
            raise SpotifyForbidden("List your playlists before scanning this playlist.")
        if not discovered[0]:
            raise SpotifyForbidden(discovered[1] or "This playlist is not eligible for scanning.")

        before = await self.client.get_playlist(session_id, playlist_id)
        eligible, reason = playlist_eligibility(before, user_id)
        if not eligible:
            raise SpotifyForbidden(reason or "This playlist is not eligible for scanning.")
        snapshot_before = before.get("snapshot_id")
        if not isinstance(snapshot_before, str) or not snapshot_before:
            raise InvalidSpotifyResponse("Spotify did not provide a playlist snapshot.")
        wrappers = await self.client.playlist_items(session_id, playlist_id)
        occurrences = tuple(normalize_occurrence(wrapper, position) for position, wrapper in enumerate(wrappers))
        after = await self.client.get_playlist(session_id, playlist_id)
        snapshot_after = after.get("snapshot_id")
        if not isinstance(snapshot_after, str) or not snapshot_after:
            raise InvalidSpotifyResponse("Spotify did not provide a final playlist snapshot.")
        still_eligible, reason = playlist_eligibility(after, user_id)
        if not still_eligible:
            raise SpotifyForbidden(reason or "Playlist eligibility changed during the scan.")
        conflict = snapshot_before != snapshot_after
        return ScanResult(
            playlist_id=playlist_id,
            playlist_name=_safe_string(before.get("name")) or "Untitled playlist",
            snapshot_before=snapshot_before,
            snapshot_after=snapshot_after,
            conflict=conflict,
            stable=not conflict,
            scanned_count=len(occurrences),
            occurrences=() if conflict else occurrences,
        )

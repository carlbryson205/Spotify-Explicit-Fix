"""Conservative catalog evidence for human-reviewed clean candidates."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from .scanner import Occurrence
from .spotify_client import SPOTIFY_ID, SpotifyClient

RESOLVER_VERSION = "spotify-evidence-v1"
QUALIFIERS = (
    "remix",
    "live",
    "acoustic",
    "radio edit",
    "instrumental",
    "demo",
    "karaoke",
    "sped up",
    "slowed",
    "re-recorded",
    "remaster",
)
MAX_SEARCH_QUERY = 300


def _words(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _title_parts(value: str) -> tuple[str, tuple[str, ...]]:
    normalized = _words(value)
    qualifiers = tuple(item for item in QUALIFIERS if _words(item) in normalized)
    base = normalized
    for removable in (*QUALIFIERS, "explicit", "clean", "edited", "version"):
        base = re.sub(rf"\b{re.escape(_words(removable))}\b", " ", base)
    return " ".join(base.split()), qualifiers


def _artist_key(artist: dict[str, Any]) -> str | None:
    identifier = artist.get("id")
    if isinstance(identifier, str) and identifier:
        return f"id:{identifier}"
    name = artist.get("name")
    return f"name:{_words(name)}" if isinstance(name, str) and _words(name) else None


def build_search_query(source: dict[str, Any]) -> str | None:
    """Build a deterministic, codepoint-bounded title + primary-artist query."""
    title = source.get("name")
    artists = source.get("artists")
    primary = artists[0].get("name") if isinstance(artists, list) and artists and isinstance(artists[0], dict) else None
    if not isinstance(title, str) or not isinstance(primary, str):
        return None
    title = " ".join(title.replace('"', " ").split())
    primary = " ".join(primary.replace('"', " ").split())
    if not title or not primary:
        return None
    prefix, middle, suffix = 'track:"', '" artist:"', '"'
    fixed = len(prefix) + len(middle) + len(suffix)
    artist_budget = min(100, max(1, MAX_SEARCH_QUERY - fixed - 1))
    primary = primary[:artist_budget]
    title_budget = MAX_SEARCH_QUERY - fixed - len(primary)
    if title_budget < 1:
        return None
    query = f'{prefix}{title[:title_budget]}{middle}{primary}{suffix}'
    return query if len(query) <= MAX_SEARCH_QUERY else None


@dataclass(frozen=True, slots=True)
class Candidate:
    spotify_id: str
    uri: str
    name: str
    artists: tuple[str, ...]
    link: str | None
    score: int
    reasons: tuple[str, ...]
    explicit_status: str = "not_explicit_or_unknown"

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["artists"] = list(self.artists)
        value["reasons"] = list(self.reasons)
        return value


@dataclass(frozen=True, slots=True)
class MatchResult:
    status: str
    candidates: tuple[Candidate, ...]
    message: str


def qualify_candidate(source: dict[str, Any], candidate: dict[str, Any]) -> Candidate | None:
    if candidate.get("type") != "track" or candidate.get("is_local") is True or candidate.get("explicit") is not False:
        return None
    identifier, uri = candidate.get("id"), candidate.get("uri")
    if not isinstance(identifier, str) or not SPOTIFY_ID.fullmatch(identifier):
        return None
    if uri != f"spotify:track:{identifier}":
        return None
    if candidate.get("is_playable") is False or candidate.get("restrictions"):
        return None
    source_name, candidate_name = source.get("name"), candidate.get("name")
    if not isinstance(source_name, str) or not isinstance(candidate_name, str):
        return None
    source_base, source_qualifiers = _title_parts(source_name)
    candidate_base, candidate_qualifiers = _title_parts(candidate_name)
    if not source_base or source_base != candidate_base or source_qualifiers != candidate_qualifiers:
        return None
    source_artists, candidate_artists = source.get("artists"), candidate.get("artists")
    if not isinstance(source_artists, list) or not source_artists or not isinstance(candidate_artists, list) or not candidate_artists:
        return None
    source_keys = tuple(_artist_key(item) for item in source_artists if isinstance(item, dict))
    candidate_keys = tuple(_artist_key(item) for item in candidate_artists if isinstance(item, dict))
    if (
        not source_keys
        or not candidate_keys
        or any(key is None for key in (*source_keys, *candidate_keys))
        or source_keys[0] != candidate_keys[0]
        or set(source_keys) != set(candidate_keys)
    ):
        return None
    source_duration, candidate_duration = source.get("duration_ms"), candidate.get("duration_ms")
    if not isinstance(source_duration, int) or source_duration <= 0 or not isinstance(candidate_duration, int):
        return None
    tolerance = max(5000, int(source_duration * 0.03))
    if abs(source_duration - candidate_duration) > tolerance:
        return None
    reasons = ["same normalized title", "same artists", "same version qualifiers", "plausible duration"]
    score = 95
    source_isrc = (source.get("external_ids") or {}).get("isrc") if isinstance(source.get("external_ids"), dict) else None
    candidate_isrc = (candidate.get("external_ids") or {}).get("isrc") if isinstance(candidate.get("external_ids"), dict) else None
    if source_isrc and source_isrc == candidate_isrc:
        score += 5
        reasons.append("matching ISRC (supporting evidence only)")
    artists = tuple(
        item["name"] for item in candidate_artists if isinstance(item, dict) and isinstance(item.get("name"), str)
    )
    external = candidate.get("external_urls")
    raw_link = external.get("spotify") if isinstance(external, dict) else None
    parts = urlsplit(raw_link) if isinstance(raw_link, str) else None
    link = raw_link if parts and parts.scheme == "https" and parts.hostname == "open.spotify.com" else None
    return Candidate(identifier, uri, candidate_name, artists, link, score, tuple(reasons))


class Matcher:
    def __init__(self, client: SpotifyClient):
        self.client = client

    async def resolve(self, session_id: str, occurrence: Occurrence) -> MatchResult:
        source = occurrence.raw_wrapper
        item = (source or {}).get("item") or (source or {}).get("track")
        if occurrence.null_slot or occurrence.is_local or occurrence.item_type != "track" or occurrence.explicit is not True:
            return MatchResult("not_applicable", (), "The original item remains unchanged.")
        if not isinstance(item, dict):
            return MatchResult("unresolved", (), "Missing source metadata; the explicit original remains.")
        query = build_search_query(item)
        if query is None:
            return MatchResult("unresolved", (), "Source title or primary artist is not safely searchable.")
        try:
            results = await self.client.search_tracks(session_id, query, limit=10)
        except ValueError:
            return MatchResult("unresolved", (), "Source metadata could not form a bounded Spotify search.")
        candidates = [qualified for raw in results if (qualified := qualify_candidate(item, raw))]
        candidates.sort(key=lambda value: (-value.score, value.spotify_id))
        candidates = candidates[:5]
        if not candidates:
            return MatchResult("unresolved", (), "No sufficiently supported candidate; the explicit original remains.")
        top_tied = len(candidates) > 1 and candidates[0].score == candidates[1].score
        return MatchResult(
            "ambiguous" if top_tied else "review",
            tuple(candidates),
            "Multiple equally supported candidates require review." if top_tied else "Candidate evidence requires audition and approval.",
        )

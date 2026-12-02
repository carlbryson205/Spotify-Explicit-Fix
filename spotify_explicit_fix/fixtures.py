"""Named fictional fixtures for the standalone course prototype.

These records are invented and are not Spotify catalog or account data.
"""

from __future__ import annotations

from .engine import CleanContentPrototype, CleanRelationship, FixtureCatalog, PlaylistOccurrence, Track

CATALOG_REVISION = "fixture-catalog-2026-11-16"


def _track(
    identifier: str,
    name: str,
    artist_id: str,
    artist_name: str,
    album: str,
    duration_ms: int,
    explicit: bool,
    recording_group_id: str | None = None,
    *,
    performance_type: str = "studio",
    available_markets: frozenset[str] = frozenset({"US", "CA"}),
) -> Track:
    return Track(
        id=identifier,
        name=name,
        artist_ids=(artist_id,),
        artist_names=(artist_name,),
        album=album,
        duration_ms=duration_ms,
        explicit=explicit,
        recording_group_id=recording_group_id or identifier,
        performance_type=performance_type,
        available_markets=available_markets,
    )


TRACKS = (
    _track("fixture-track-paper", "Paper Satellites", "fixture-artist-juniper", "Juniper Signals", "Quiet Circuits", 214000, False),
    _track("fixture-track-rain", "Rain on the Library", "fixture-artist-notebooks", "The Midnight Notebooks", "Margins", 186000, False),
    _track("fixture-track-electric", "Electric Weekend", "fixture-artist-neon", "Neon Orchard", "Afterglow Avenue", 203000, False),
    _track("fixture-track-morning", "Slow Morning", "fixture-artist-juniper", "Juniper Signals", "Quiet Circuits", 245000, False),
    _track("fixture-track-midnight-explicit", "Midnight Static", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 201000, True, "recording-midnight-static"),
    _track("fixture-track-midnight-clean", "Midnight Static (Clean)", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 199000, False, "recording-midnight-static"),
    _track("fixture-track-uncut", "Uncut Signal", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 190000, True, "recording-uncut-signal"),
    _track("fixture-track-forked", "Forked Frequency", "fixture-artist-juniper", "Juniper Signals", "Content Policy Lab", 220000, True, "recording-forked-frequency"),
    _track("fixture-track-forked-a", "Forked Frequency (Clean Edit A)", "fixture-artist-juniper", "Juniper Signals", "Content Policy Lab", 218000, False, "recording-forked-frequency"),
    _track("fixture-track-forked-b", "Forked Frequency (Clean Edit B)", "fixture-artist-juniper", "Juniper Signals", "Content Policy Lab", 219000, False, "recording-forked-frequency"),
    _track("fixture-track-northern", "Northern Orbit", "fixture-artist-notebooks", "The Midnight Notebooks", "Content Policy Lab", 207000, True, "recording-northern-orbit"),
    _track("fixture-track-northern-clean", "Northern Orbit (Clean)", "fixture-artist-notebooks", "The Midnight Notebooks", "Content Policy Lab", 205000, False, "recording-northern-orbit", available_markets=frozenset({"CA"})),
    _track("fixture-track-window", "Window Lights", "fixture-artist-notebooks", "The Midnight Notebooks", "Margins", 212000, True, "recording-window-lights"),
    _track("fixture-track-window-live", "Window Lights (Live, Clean)", "fixture-artist-notebooks", "The Midnight Notebooks", "Alternate Takes", 254000, False, "recording-window-lights", performance_type="live"),
    _track("fixture-track-shared-a", "Shared Chorus (Album Explicit)", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 184000, True, "recording-shared-chorus"),
    _track("fixture-track-shared-b", "Shared Chorus (Single Explicit)", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 185000, True, "recording-shared-chorus"),
    _track("fixture-track-shared-clean", "Shared Chorus (Clean)", "fixture-artist-neon", "Neon Orchard", "Content Policy Lab", 183000, False, "recording-shared-chorus"),
)


def _relationship(source: str, candidate: str, recording: str, evidence: str, *, same: bool = True) -> CleanRelationship:
    return CleanRelationship(
        source_track_id=source,
        candidate_track_id=candidate,
        recording_group_id=recording,
        verification_state="VERIFIED",
        evidence_source=evidence,
        catalog_revision=CATALOG_REVISION,
        same_recording=same,
        priority=1,
    )


RELATIONSHIPS = (
    _relationship("fixture-track-midnight-explicit", "fixture-track-midnight-clean", "recording-midnight-static", "reviewed_fixture"),
    _relationship("fixture-track-forked", "fixture-track-forked-a", "recording-forked-frequency", "conflicting_reviewed_fixture"),
    _relationship("fixture-track-forked", "fixture-track-forked-b", "recording-forked-frequency", "conflicting_reviewed_fixture"),
    _relationship("fixture-track-northern", "fixture-track-northern-clean", "recording-northern-orbit", "reviewed_fixture"),
    _relationship("fixture-track-window", "fixture-track-window-live", "recording-window-lights", "hard_negative_fixture", same=False),
    _relationship("fixture-track-shared-a", "fixture-track-shared-clean", "recording-shared-chorus", "reviewed_fixture"),
    _relationship("fixture-track-shared-b", "fixture-track-shared-clean", "recording-shared-chorus", "reviewed_fixture"),
)

# Duplicate source occurrences are intentional. The tuple itself is never mutated.
PLAYLIST_SOURCE_IDS = (
    "fixture-track-midnight-explicit",
    "fixture-track-uncut",
    "fixture-track-midnight-explicit",
    "fixture-track-forked",
    "fixture-track-northern",
    "fixture-track-window",
    "fixture-track-paper",
    "fixture-track-shared-a",
    "fixture-track-shared-b",
)

SEARCH_SOURCE_IDS = (
    "fixture-track-shared-a",
    "fixture-track-uncut",
    "fixture-track-shared-b",
    "fixture-track-shared-clean",
    "fixture-track-midnight-explicit",
)


def build_prototype(*, max_cache_entries: int = 5000) -> CleanContentPrototype:
    catalog = FixtureCatalog(TRACKS, RELATIONSHIPS, CATALOG_REVISION)
    return CleanContentPrototype(catalog, max_cache_entries=max_cache_entries)


def playlist_occurrences() -> list[PlaylistOccurrence]:
    return [
        PlaylistOccurrence(f"fixture-playlist:occurrence:{index:04d}", track_id)
        for index, track_id in enumerate(PLAYLIST_SOURCE_IDS)
    ]

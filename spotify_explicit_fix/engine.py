"""Deterministic engine for a fixture-backed explicit-content course prototype.

Nothing in this module connects to Spotify, changes an account setting, writes a
playlist, or starts playback. It models the domain behavior locally.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Callable, Iterable, Sequence


class ResolutionOutcome(StrEnum):
    ORIGINAL_ALLOWED = "ORIGINAL_ALLOWED"
    REPLACED = "REPLACED"
    NO_VERIFIED_MATCH = "NO_VERIFIED_MATCH"
    AMBIGUOUS = "AMBIGUOUS"
    UNAVAILABLE = "UNAVAILABLE"
    UNRESOLVED = "UNRESOLVED"
    UNSUPPORTED = "UNSUPPORTED"


class ReasonCode(StrEnum):
    POLICY_ALLOWS_ORIGINAL = "policy_allows_original"
    SOURCE_ALREADY_CLEAN = "source_already_clean"
    VERIFIED_SAME_RECORDING = "verified_same_recording"
    NO_RELATIONSHIP = "no_verified_relationship"
    WRONG_PERFORMANCE = "wrong_performance_rejected"
    AMBIGUOUS_CANDIDATES = "ambiguous_verified_candidates"
    TARGET_UNAVAILABLE = "verified_target_unavailable"
    STALE_CATALOG = "stale_catalog_evidence"
    CATALOG_DATA_MISSING = "catalog_data_missing"
    UNSUPPORTED_TRACK = "unsupported_track"
    STALE_ACTION = "stale_action_context"
    TARGET_MISMATCH = "displayed_target_mismatch"
    EXPLICIT_TARGET_BLOCKED = "explicit_target_blocked"
    FEATURE_DISABLED = "substitution_feature_disabled"


@dataclass(frozen=True)
class Track:
    id: str
    name: str
    artist_ids: tuple[str, ...]
    artist_names: tuple[str, ...]
    album: str
    duration_ms: int
    explicit: bool
    recording_group_id: str
    performance_type: str = "studio"
    available_markets: frozenset[str] = frozenset({"US"})
    playable: bool = True
    media_type: str = "track"

    def presentation(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.media_type,
            "artists": list(self.artist_names),
            "album": self.album,
            "duration_ms": self.duration_ms,
            "explicit": self.explicit,
        }


@dataclass(frozen=True)
class CleanRelationship:
    source_track_id: str
    candidate_track_id: str
    recording_group_id: str
    verification_state: str
    evidence_source: str
    catalog_revision: str
    same_recording: bool = True
    priority: int = 100


@dataclass(frozen=True)
class PolicyContext:
    account_id: str
    market: str
    requested_allow_explicit: bool
    restriction_locked: bool
    policy_revision: int
    catalog_revision: str
    feature_enabled: bool = True

    @property
    def allow_explicit(self) -> bool:
        return self.requested_allow_explicit and not self.restriction_locked

    @property
    def stamp(self) -> str:
        values = (
            self.account_id,
            self.market,
            str(self.allow_explicit),
            str(self.policy_revision),
            self.catalog_revision,
            str(self.feature_enabled),
        )
        return hashlib.sha256("\x1f".join(values).encode()).hexdigest()[:20]

    def to_dict(self) -> dict:
        return {
            "account_id": self.account_id,
            "market": self.market,
            "requested_allow_explicit": self.requested_allow_explicit,
            "restriction_locked": self.restriction_locked,
            "allow_explicit": self.allow_explicit,
            "policy_revision": self.policy_revision,
            "catalog_revision": self.catalog_revision,
            "feature_enabled": self.feature_enabled,
        }


@dataclass(frozen=True)
class Resolution:
    source_track_id: str
    outcome: ResolutionOutcome
    resolved_track_id: str | None
    reason_code: ReasonCode
    catalog_revision: str
    policy_revision: int
    resolver_version: str = "fixture-resolver-v1"

    @property
    def playable(self) -> bool:
        return self.resolved_track_id is not None and self.outcome in {
            ResolutionOutcome.ORIGINAL_ALLOWED,
            ResolutionOutcome.REPLACED,
        }

    def to_dict(self) -> dict:
        result = asdict(self)
        result["outcome"] = self.outcome.value
        result["reason_code"] = self.reason_code.value
        result["playable"] = self.playable
        return result


class FixtureCatalog:
    """Reviewed synthetic metadata and relationships, never live catalog truth."""

    def __init__(self, tracks: Iterable[Track], relationships: Iterable[CleanRelationship], revision: str):
        self.tracks = {track.id: track for track in tracks}
        self.relationships = tuple(relationships)
        self.revision = revision

    def candidates(self, source_track_id: str) -> list[CleanRelationship]:
        return sorted(
            (item for item in self.relationships if item.source_track_id == source_track_id),
            key=lambda item: (item.priority, item.candidate_track_id),
        )


class CleanResolver:
    MAX_BATCH_SIZE = 50

    def __init__(self, catalog: FixtureCatalog, max_cache_entries: int = 5000):
        if max_cache_entries < 1:
            raise ValueError("max_cache_entries must be positive")
        self.catalog = catalog
        self.max_cache_entries = max_cache_entries
        self._cache: OrderedDict[tuple, Resolution] = OrderedDict()
        self.cache_hits = 0
        self.cache_misses = 0

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    def invalidate(self) -> None:
        self._cache.clear()

    def resolve(self, track_id: str, context: PolicyContext) -> Resolution:
        key = (
            track_id,
            context.account_id,
            context.market,
            context.allow_explicit,
            context.policy_revision,
            context.catalog_revision,
            context.feature_enabled,
        )
        if key in self._cache:
            self.cache_hits += 1
            self._cache.move_to_end(key)
            return self._cache[key]
        self.cache_misses += 1
        result = self._resolve_uncached(track_id, context)
        self._cache[key] = result
        self._cache.move_to_end(key)
        while len(self._cache) > self.max_cache_entries:
            self._cache.popitem(last=False)
        return result

    def resolve_batch(self, track_ids: Sequence[str], context: PolicyContext) -> list[Resolution]:
        if len(track_ids) > self.MAX_BATCH_SIZE:
            raise ValueError(f"A clean-content batch may contain at most {self.MAX_BATCH_SIZE} track IDs.")
        unique: dict[str, Resolution] = {}
        for track_id in track_ids:
            if track_id not in unique:
                unique[track_id] = self.resolve(track_id, context)
        return [unique[track_id] for track_id in track_ids]

    def _result(
        self,
        source_id: str,
        context: PolicyContext,
        outcome: ResolutionOutcome,
        reason: ReasonCode,
        target_id: str | None = None,
    ) -> Resolution:
        return Resolution(
            source_id,
            outcome,
            target_id,
            reason,
            context.catalog_revision,
            context.policy_revision,
        )

    def _resolve_uncached(self, track_id: str, context: PolicyContext) -> Resolution:
        source = self.catalog.tracks.get(track_id)
        if source is None or source.media_type != "track" or not track_id:
            return self._result(track_id, context, ResolutionOutcome.UNSUPPORTED, ReasonCode.UNSUPPORTED_TRACK)
        if context.catalog_revision != self.catalog.revision:
            return self._result(track_id, context, ResolutionOutcome.UNRESOLVED, ReasonCode.STALE_CATALOG)
        if context.allow_explicit:
            return self._result(
                track_id, context, ResolutionOutcome.ORIGINAL_ALLOWED, ReasonCode.POLICY_ALLOWS_ORIGINAL, track_id
            )
        if not source.explicit:
            return self._result(
                track_id, context, ResolutionOutcome.ORIGINAL_ALLOWED, ReasonCode.SOURCE_ALREADY_CLEAN, track_id
            )
        if not context.feature_enabled:
            return self._result(track_id, context, ResolutionOutcome.NO_VERIFIED_MATCH, ReasonCode.FEATURE_DISABLED)

        relationships = self.catalog.candidates(track_id)
        if not relationships:
            return self._result(track_id, context, ResolutionOutcome.NO_VERIFIED_MATCH, ReasonCode.NO_RELATIONSHIP)

        valid: list[tuple[CleanRelationship, Track]] = []
        unavailable: list[tuple[CleanRelationship, Track]] = []
        wrong_performance = False
        stale_or_missing = False
        for relationship in relationships:
            if relationship.verification_state != "VERIFIED" or relationship.candidate_track_id == track_id:
                continue
            if relationship.catalog_revision != self.catalog.revision:
                stale_or_missing = True
                continue
            target = self.catalog.tracks.get(relationship.candidate_track_id)
            if target is None:
                stale_or_missing = True
                continue
            same_identity = (
                relationship.same_recording
                and relationship.recording_group_id == source.recording_group_id
                and target.recording_group_id == source.recording_group_id
                and target.artist_ids == source.artist_ids
                and target.performance_type == source.performance_type
            )
            if not same_identity:
                wrong_performance = True
                continue
            if target.explicit:
                continue
            pair = (relationship, target)
            if target.playable and context.market in target.available_markets:
                valid.append(pair)
            else:
                unavailable.append(pair)

        if valid:
            best_priority = min(item[0].priority for item in valid)
            best = [item for item in valid if item[0].priority == best_priority]
            if len({item[1].id for item in best}) > 1:
                return self._result(track_id, context, ResolutionOutcome.AMBIGUOUS, ReasonCode.AMBIGUOUS_CANDIDATES)
            return self._result(
                track_id, context, ResolutionOutcome.REPLACED, ReasonCode.VERIFIED_SAME_RECORDING, best[0][1].id
            )
        if unavailable:
            return self._result(track_id, context, ResolutionOutcome.UNAVAILABLE, ReasonCode.TARGET_UNAVAILABLE)
        if stale_or_missing:
            return self._result(track_id, context, ResolutionOutcome.UNRESOLVED, ReasonCode.CATALOG_DATA_MISSING)
        reason = ReasonCode.WRONG_PERFORMANCE if wrong_performance else ReasonCode.NO_RELATIONSHIP
        return self._result(track_id, context, ResolutionOutcome.NO_VERIFIED_MATCH, reason)


@dataclass(frozen=True)
class PlaylistOccurrence:
    occurrence_id: str
    source_track_id: str


def transform_playlist(
    occurrences: Sequence[PlaylistOccurrence], resolver: CleanResolver, context: PolicyContext
) -> list[dict]:
    resolutions = resolver.resolve_batch([item.source_track_id for item in occurrences], context)
    rows = []
    for position, (occurrence, resolution) in enumerate(zip(occurrences, resolutions, strict=True)):
        displayed = resolver.catalog.tracks.get(resolution.resolved_track_id or "")
        source = resolver.catalog.tracks.get(occurrence.source_track_id)
        row = {
            "position": position,
            "occurrence_id": occurrence.occurrence_id,
            "source_track_id": occurrence.source_track_id,
            "displayed_track_id": resolution.resolved_track_id,
            "playable": resolution.playable,
            "placeholder": not resolution.playable,
            "resolution": resolution.to_dict(),
        }
        if displayed:
            row.update(displayed.presentation())
        else:
            row.update(
                {
                    "id": None,
                    "name": source.name if source else "Unavailable item",
                    "artists": list(source.artist_names) if source else [],
                    "explicit": False,
                    "unavailable_reason": resolution.reason_code.value,
                }
            )
        rows.append(row)
    return rows


class SearchTransformer:
    """Filtered search sequence with bounded source scanning and opaque cursors."""

    MAX_SOURCE_PAGES = 3
    MAX_EMITTED_IDS = 2000
    CURSOR_TTL_SECONDS = 900

    def __init__(self, resolver: CleanResolver, clock: Callable[[], float] = time.time):
        self.resolver = resolver
        self.clock = clock

    @staticmethod
    def _query_fingerprint(query: str) -> str:
        return hashlib.sha256(query.strip().casefold().encode()).hexdigest()[:20]

    @staticmethod
    def _encode_cursor(payload: dict) -> str:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    @staticmethod
    def _decode_cursor(cursor: str) -> dict:
        try:
            raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
            value = json.loads(raw)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("Invalid clean-search cursor.") from exc
        if not isinstance(value, dict):
            raise ValueError("Invalid clean-search cursor.")
        return value

    def page(
        self,
        source_track_ids: Sequence[str],
        query: str,
        context: PolicyContext,
        limit: int,
        cursor: str | None = None,
        source_page_size: int = 3,
    ) -> dict:
        if not 1 <= limit <= 10:
            raise ValueError("Choose a clean-search limit between 1 and 10.")
        if source_page_size < 1:
            raise ValueError("source_page_size must be positive")
        offset = 0
        emitted: list[str] = []
        if cursor:
            state = self._decode_cursor(cursor)
            if (state.get("query"), state.get("context")) != (self._query_fingerprint(query), context.stamp):
                raise ValueError("This clean-search cursor belongs to an outdated query or context.")
            if float(state.get("expires_at", 0)) < self.clock():
                raise ValueError("This clean-search cursor has expired.")
            offset = int(state.get("offset", 0))
            emitted = list(state.get("emitted", []))
            if len(emitted) > self.MAX_EMITTED_IDS:
                raise ValueError("This clean-search sequence exceeded its safety bound.")

        emitted_set = set(emitted)
        items: list[dict] = []
        inspected = 0
        source_budget = source_page_size * self.MAX_SOURCE_PAGES
        while offset < len(source_track_ids) and inspected < source_budget and len(items) < limit:
            source_id = source_track_ids[offset]
            offset += 1
            inspected += 1
            resolution = self.resolver.resolve(source_id, context)
            target_id = resolution.resolved_track_id
            if not resolution.playable or target_id is None or target_id in emitted_set:
                continue
            target = self.resolver.catalog.tracks.get(target_id)
            if target is None or (not context.allow_explicit and target.explicit):
                continue
            emitted.append(target_id)
            emitted_set.add(target_id)
            item = target.presentation()
            item.update(
                {
                    "source_track_id": source_id,
                    "displayed_track_id": target_id,
                    "resolution": resolution.to_dict(),
                }
            )
            items.append(item)

        has_more = offset < len(source_track_ids)
        next_cursor = None
        if has_more and len(emitted) < self.MAX_EMITTED_IDS:
            next_cursor = self._encode_cursor(
                {
                    "version": 1,
                    "query": self._query_fingerprint(query),
                    "context": context.stamp,
                    "offset": offset,
                    "emitted": emitted,
                    "expires_at": int(self.clock() + self.CURSOR_TTL_SECONDS),
                }
            )
        elif len(emitted) >= self.MAX_EMITTED_IDS:
            has_more = False
        return {
            "items": items,
            "next_cursor": next_cursor,
            "has_more": has_more,
            "count_kind": "RETURNED_ONLY",
            "returned_count": len(items),
            "underlying_items_inspected": inspected,
            "max_source_pages": self.MAX_SOURCE_PAGES,
        }


class CleanContentPrototype:
    """Stateful local prototype context; state never changes a Spotify account."""

    def __init__(
        self,
        catalog: FixtureCatalog,
        account_id: str = "fixture-account",
        market: str = "US",
        allow_explicit: bool = True,
        restriction_locked: bool = False,
        max_cache_entries: int = 5000,
        clock: Callable[[], float] = time.time,
    ):
        self.catalog = catalog
        self.account_id = account_id
        self.market = market
        self.requested_allow_explicit = allow_explicit
        self.restriction_locked = restriction_locked
        self.policy_revision = 1
        self.feature_enabled = True
        self.resolver = CleanResolver(catalog, max_cache_entries=max_cache_entries)
        self.search = SearchTransformer(self.resolver, clock=clock)

    @property
    def context(self) -> PolicyContext:
        return PolicyContext(
            self.account_id,
            self.market,
            self.requested_allow_explicit,
            self.restriction_locked,
            self.policy_revision,
            self.catalog.revision,
            self.feature_enabled,
        )

    def configure(
        self,
        *,
        allow_explicit: bool | None = None,
        account_id: str | None = None,
        market: str | None = None,
        restriction_locked: bool | None = None,
        feature_enabled: bool | None = None,
    ) -> PolicyContext:
        proposed = (
            self.requested_allow_explicit if allow_explicit is None else allow_explicit,
            self.account_id if account_id is None else account_id.strip(),
            self.market if market is None else market.strip().upper(),
            self.restriction_locked if restriction_locked is None else restriction_locked,
            self.feature_enabled if feature_enabled is None else feature_enabled,
        )
        if not proposed[1] or len(proposed[1]) > 100:
            raise ValueError("Provide a non-empty fixture account ID of at most 100 characters.")
        if len(proposed[2]) != 2 or not proposed[2].isalpha():
            raise ValueError("Provide a two-letter fixture market code.")
        current = (
            self.requested_allow_explicit,
            self.account_id,
            self.market,
            self.restriction_locked,
            self.feature_enabled,
        )
        if proposed != current:
            (
                self.requested_allow_explicit,
                self.account_id,
                self.market,
                self.restriction_locked,
                self.feature_enabled,
            ) = proposed
            self.policy_revision += 1
            self.resolver.invalidate()
        return self.context

    def simulate_playback(
        self,
        source_track_id: str,
        displayed_track_id: str,
        expected_policy_revision: int | None = None,
        expected_catalog_revision: str | None = None,
    ) -> dict:
        context = self.context
        stale_policy = expected_policy_revision is not None and expected_policy_revision != context.policy_revision
        stale_catalog = expected_catalog_revision is not None and expected_catalog_revision != context.catalog_revision
        if stale_policy or stale_catalog:
            return {
                "simulated": True,
                "authorized": False,
                "dispatched_track_id": None,
                "reason_code": ReasonCode.STALE_ACTION.value,
                "policy_revision": context.policy_revision,
                "catalog_revision": context.catalog_revision,
            }
        resolution = self.resolver.resolve(source_track_id, context)
        target = self.catalog.tracks.get(resolution.resolved_track_id or "")
        reason = resolution.reason_code
        authorized = resolution.playable and displayed_track_id == resolution.resolved_track_id
        if authorized and not context.allow_explicit and target and target.explicit:
            authorized = False
            reason = ReasonCode.EXPLICIT_TARGET_BLOCKED
        elif not authorized and resolution.playable:
            reason = ReasonCode.TARGET_MISMATCH
        return {
            "simulated": True,
            "authorized": authorized,
            "dispatched_track_id": resolution.resolved_track_id if authorized else None,
            "starts_at_ms": 0 if authorized else None,
            "reason_code": reason.value,
            "resolution": resolution.to_dict(),
            "policy_revision": context.policy_revision,
            "catalog_revision": context.catalog_revision,
        }

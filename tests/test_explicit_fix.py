"""Acceptance checks for the standalone fixture-backed course prototype."""

import json

import pytest

from spotify_explicit_fix.cli import main
from spotify_explicit_fix.engine import PolicyContext, ResolutionOutcome, SearchTransformer, transform_playlist
from spotify_explicit_fix.fixtures import (
    CATALOG_REVISION,
    PLAYLIST_SOURCE_IDS,
    SEARCH_SOURCE_IDS,
    TRACKS,
    build_prototype,
    playlist_occurrences,
)


@pytest.fixture
def prototype():
    return build_prototype()


def filtered(prototype, **changes):
    prototype.configure(allow_explicit=False, **changes)
    return prototype.context


def test_fixture_catalog_is_named_and_complete():
    assert CATALOG_REVISION == "fixture-catalog-2026-11-16"
    assert len(TRACKS) == 17
    assert PLAYLIST_SOURCE_IDS.count("fixture-track-midnight-explicit") == 2


def test_verified_same_recording_and_wrong_performance_rejection(prototype):
    context = filtered(prototype)
    replaced = prototype.resolver.resolve("fixture-track-midnight-explicit", context)
    assert replaced.outcome is ResolutionOutcome.REPLACED
    assert replaced.resolved_track_id == "fixture-track-midnight-clean"
    assert replaced.reason_code == "verified_same_recording"

    wrong = prototype.resolver.resolve("fixture-track-window", context)
    assert wrong.outcome is ResolutionOutcome.NO_VERIFIED_MATCH
    assert wrong.resolved_track_id is None
    assert wrong.reason_code == "wrong_performance_rejected"


def test_ambiguity_no_match_unavailable_stale_and_unsupported_outcomes(prototype):
    context = filtered(prototype)
    cases = {
        "fixture-track-forked": ResolutionOutcome.AMBIGUOUS,
        "fixture-track-uncut": ResolutionOutcome.NO_VERIFIED_MATCH,
        "fixture-track-northern": ResolutionOutcome.UNAVAILABLE,
        "missing-track": ResolutionOutcome.UNSUPPORTED,
    }
    for track_id, expected in cases.items():
        assert prototype.resolver.resolve(track_id, context).outcome is expected

    stale = PolicyContext(
        account_id=context.account_id,
        market=context.market,
        requested_allow_explicit=False,
        restriction_locked=False,
        policy_revision=context.policy_revision,
        catalog_revision="older-catalog",
    )
    assert prototype.resolver.resolve("fixture-track-midnight-explicit", stale).outcome is ResolutionOutcome.UNRESOLVED


def test_policy_toggle_lock_account_market_and_cache_invalidation(prototype):
    original = prototype.resolver.resolve("fixture-track-midnight-explicit", prototype.context)
    assert original.outcome is ResolutionOutcome.ORIGINAL_ALLOWED
    prototype.resolver.resolve("fixture-track-midnight-explicit", prototype.context)
    assert prototype.resolver.cache_hits == 1

    old_revision = prototype.context.policy_revision
    context = filtered(prototype)
    assert context.policy_revision == old_revision + 1
    assert prototype.resolver.cache_size == 0
    assert prototype.resolver.resolve("fixture-track-midnight-explicit", context).outcome is ResolutionOutcome.REPLACED

    locked = prototype.configure(allow_explicit=True, restriction_locked=True)
    assert not locked.allow_explicit
    assert prototype.resolver.resolve("fixture-track-midnight-explicit", locked).outcome is ResolutionOutcome.REPLACED

    ca = prototype.configure(account_id="second-account", market="CA", allow_explicit=False)
    assert prototype.resolver.resolve("fixture-track-northern", ca).outcome is ResolutionOutcome.REPLACED


def test_feature_kill_switch_does_not_weaken_filter(prototype):
    context = prototype.configure(allow_explicit=False, feature_enabled=False)
    blocked = prototype.resolver.resolve("fixture-track-midnight-explicit", context)
    assert blocked.outcome is ResolutionOutcome.NO_VERIFIED_MATCH
    assert not blocked.playable
    assert prototype.resolver.resolve("fixture-track-paper", context).outcome is ResolutionOutcome.ORIGINAL_ALLOWED


def test_playlist_preserves_order_duplicates_occurrences_and_source_ids(prototype):
    context = filtered(prototype)
    source_ids = tuple(PLAYLIST_SOURCE_IDS)
    rows = transform_playlist(playlist_occurrences(), prototype.resolver, context)

    assert [row["position"] for row in rows] == list(range(len(source_ids)))
    assert [row["source_track_id"] for row in rows] == list(source_ids)
    assert rows[0]["displayed_track_id"] == rows[2]["displayed_track_id"] == "fixture-track-midnight-clean"
    assert rows[0]["occurrence_id"] != rows[2]["occurrence_id"]
    assert rows[1]["placeholder"] and rows[1]["displayed_track_id"] is None
    assert PLAYLIST_SOURCE_IDS == source_ids


def test_search_substitutes_deduplicates_and_never_leaks_explicit_tracks(prototype):
    context = filtered(prototype)
    first = prototype.search.page(SEARCH_SOURCE_IDS, "sequence", context, limit=1, source_page_size=2)
    assert [item["id"] for item in first["items"]] == ["fixture-track-shared-clean"]
    assert first["next_cursor"] and first["has_more"]
    second = prototype.search.page(
        SEARCH_SOURCE_IDS, "sequence", context, limit=2, cursor=first["next_cursor"], source_page_size=2
    )
    assert [item["id"] for item in second["items"]] == ["fixture-track-midnight-clean"]
    assert all(not item["explicit"] for item in first["items"] + second["items"])
    assert not second["has_more"]


def test_search_scan_is_bounded_cursor_context_is_invalidated_and_expiry_is_checked(prototype):
    now = [1000.0]
    search = SearchTransformer(prototype.resolver, clock=lambda: now[0])
    context = filtered(prototype)
    blocked_ids = ["fixture-track-uncut"] * 10
    page = search.page(blocked_ids, "bounded", context, limit=5, source_page_size=2)
    assert page["items"] == []
    assert page["underlying_items_inspected"] == 6
    assert page["next_cursor"]

    changed = prototype.configure(account_id="new-account")
    with pytest.raises(ValueError, match="outdated"):
        search.page(blocked_ids, "bounded", changed, limit=5, cursor=page["next_cursor"])
    now[0] += 901
    with pytest.raises(ValueError, match="expired"):
        search.page(blocked_ids, "bounded", context, limit=5, cursor=page["next_cursor"])


def test_playback_guard_revalidates_policy_and_never_falls_back_to_explicit(prototype):
    context = filtered(prototype)
    accepted = prototype.simulate_playback(
        "fixture-track-midnight-explicit",
        "fixture-track-midnight-clean",
        expected_policy_revision=context.policy_revision,
        expected_catalog_revision=context.catalog_revision,
    )
    assert accepted["simulated"] and accepted["authorized"]
    assert accepted["dispatched_track_id"] == "fixture-track-midnight-clean"
    assert accepted["starts_at_ms"] == 0

    fallback = prototype.simulate_playback("fixture-track-midnight-explicit", "fixture-track-midnight-explicit")
    assert not fallback["authorized"] and fallback["dispatched_track_id"] is None

    old_revision = context.policy_revision
    prototype.configure(account_id="changed-account")
    stale = prototype.simulate_playback(
        "fixture-track-midnight-explicit", "fixture-track-midnight-clean", expected_policy_revision=old_revision
    )
    assert not stale["authorized"] and stale["reason_code"] == "stale_action_context"


def test_batch_deduplication_limit_and_lru_bound(prototype):
    context = filtered(prototype)
    before = prototype.resolver.cache_misses
    results = prototype.resolver.resolve_batch(
        ["fixture-track-midnight-explicit", "fixture-track-midnight-explicit", "fixture-track-paper"], context
    )
    assert len(results) == 3 and results[0] == results[1]
    assert prototype.resolver.cache_misses - before == 2
    with pytest.raises(ValueError, match="at most 50"):
        prototype.resolver.resolve_batch(["fixture-track-paper"] * 51, context)

    bounded = build_prototype(max_cache_entries=2)
    context = filtered(bounded)
    for track_id in ("fixture-track-paper", "fixture-track-rain", "fixture-track-electric"):
        bounded.resolver.resolve(track_id, context)
    assert bounded.resolver.cache_size == 2


def test_cli_is_labeled_simulated_and_does_not_claim_a_playlist_write(capsys):
    original_ids = tuple(PLAYLIST_SOURCE_IDS)
    assert main(["--compact"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "Fixture-backed course prototype" in payload["notice"]
    assert payload["source_playlist_unchanged"] is True
    assert payload["simulated_playback_guard"]["simulated"] is True
    assert payload["simulated_playback_guard"]["authorized"] is True
    assert PLAYLIST_SOURCE_IDS == original_ids

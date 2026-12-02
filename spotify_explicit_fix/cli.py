"""Command-line demonstration of the local fixture-backed prototype."""

from __future__ import annotations

import argparse
import json

from .engine import transform_playlist
from .fixtures import SEARCH_SOURCE_IDS, build_prototype, playlist_occurrences

DISCLAIMER = (
    "Fixture-backed course prototype only: no Spotify account, playlist, search result, "
    "setting, or playback is read or modified."
)


def demo_payload(market: str = "US") -> dict:
    prototype = build_prototype()
    context = prototype.configure(allow_explicit=False, market=market)
    playlist = transform_playlist(playlist_occurrences(), prototype.resolver, context)
    search = prototype.search.page(SEARCH_SOURCE_IDS, "fixture sequence", context, limit=5, source_page_size=2)
    playback = prototype.simulate_playback(
        "fixture-track-midnight-explicit",
        "fixture-track-midnight-clean",
        expected_policy_revision=context.policy_revision,
        expected_catalog_revision=context.catalog_revision,
    )
    return {
        "notice": DISCLAIMER,
        "policy": context.to_dict(),
        "playlist_transformation": playlist,
        "search_transformation": search,
        "simulated_playback_guard": playback,
        "source_playlist_unchanged": True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=DISCLAIMER)
    parser.add_argument("--market", default="US", help="Two-letter fixture market (default: US)")
    parser.add_argument("--compact", action="store_true", help="Print compact JSON")
    args = parser.parse_args(argv)
    try:
        payload = demo_payload(args.market)
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(payload, indent=None if args.compact else 2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Focused mocked checks for auth, tenancy, the GET boundary, and lossless scans."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from spotify_explicit_fix.web import Settings, create_app
from spotify_explicit_fix.web.auth import AuthService
from spotify_explicit_fix.web.config import CLEAN_RUN_SCOPES, SCOPES
from spotify_explicit_fix.web.matching import Candidate
from spotify_explicit_fix.web.plans import canonical_json
from spotify_explicit_fix.web.scanner import PlaylistScanner, ScanResult, normalize_occurrence
from spotify_explicit_fix.web.spotify_client import (
    InvalidSpotifyResponse,
    LoginRequired,
    SpotifyClient,
    SpotifyForbidden,
    SpotifyRateLimited,
)
from spotify_explicit_fix.web.store import Store

PLAYLIST_ID = "A" * 22
OTHER_PLAYLIST_ID = "B" * 22


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        client_id="test-client",
        redirect_uri="http://127.0.0.1:8000/auth/callback",
        database_path=tmp_path / "web.sqlite3",
        encryption_key=Fernet.generate_key(),
        environment="test",
        cookie_secure=False,
        max_rate_limit_sleep_seconds=0,
    )


def initialized_store(settings: Settings) -> Store:
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    return store


def bound_session(store: Store, *, user_id: str = "spotify-user", access: str = "access-secret"):
    session = store.create_session(3600)
    store.bind_session(session.id, user_id)
    store.save_token(user_id, access, "refresh-secret", time.time() + 3600, " ".join(SCOPES))
    return store.get_session(session.id)


def test_homepage_serves_static_navigation_without_credentials(settings: Settings):
    app = create_app(settings, transport=httpx.MockTransport(lambda _request: httpx.Response(500)))
    with TestClient(app) as browser:
        response = browser.get("/")
        styles = browser.get("/companion.css")
        library = browser.get("/playlists")

    assert response.status_code == 200
    assert "Account status" in response.text
    assert 'href="/login"' in response.text
    assert 'href="/playlists"' in response.text
    assert 'href="/clean-all"' in response.text
    assert 'href="./companion.css"' in response.text
    assert styles.status_code == 200 and styles.headers["content-type"].startswith("text/css")
    assert library.status_code == 401
    assert "href='/companion.css'" in library.text and "href='/login'>Connect Spotify" in library.text
    assert "python -m spotify_explicit_fix.web" in response.text
    assert "Spotify API" in response.text
    assert "csrf_token" not in response.text
    assert "client_secret" not in response.text
    assert "code_verifier" not in response.text
    assert "password" not in response.text
    assert "<input" not in response.text


def test_authorize_url_uses_pkce_exact_redirect_and_canonical_scopes(settings: Settings):
    app = create_app(settings, transport=httpx.MockTransport(lambda _request: httpx.Response(500)))
    with TestClient(app, follow_redirects=False) as browser:
        browser.get("/")
        response = browser.get("/login")
    assert response.status_code == 303
    parts = urlsplit(response.headers["location"])
    query = parse_qs(parts.query)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "accounts.spotify.com", "/authorize")
    assert query["redirect_uri"] == [settings.redirect_uri]
    assert query["scope"] == ["playlist-read-private"]
    assert "playlist-modify-private" not in query["scope"][0]
    assert "playlist-modify-public" not in query["scope"][0]
    assert "user-library-read" not in query["scope"][0]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"][0] and query["code_challenge"][0]


def test_state_mismatch_and_replay_are_rejected(settings: Settings):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(
                200,
                json={
                    "access_token": "very-secret-access",
                    "refresh_token": "very-secret-refresh",
                    "expires_in": 3600,
                    "scope": " ".join(SCOPES),
                },
            )
        return httpx.Response(200, json={"id": "spotify-user"})

    app = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(app, follow_redirects=False) as browser:
        browser.get("/")
        old_session_id = browser.cookies.get("spotify_explicit_fix_session")
        old_session = app.state.store.get_session(old_session_id)
        state = parse_qs(urlsplit(browser.get("/login").headers["location"]).query)["state"][0]
        mismatch = browser.get("/auth/callback", params={"state": "wrong", "code": "code"})
        accepted = browser.get("/auth/callback", params={"state": state, "code": "code"})
        new_session_id = browser.cookies.get("spotify_explicit_fix_session")
        new_session = app.state.store.get_session(new_session_id)
        replay = browser.get("/auth/callback", params={"state": state, "code": "code"})
    assert mismatch.status_code == 400
    assert accepted.status_code == 303
    assert replay.status_code == 400
    assert len([request for request in requests if request.url.host == "accounts.spotify.com"]) == 1
    assert old_session and new_session
    assert old_session_id != new_session_id
    assert old_session.csrf_token != new_session.csrf_token
    assert app.state.store.get_session(old_session_id) is None
    assert new_session.user_id == "spotify-user"


def test_oauth_token_response_requires_explicit_read_scope(settings: Settings):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "accounts.spotify.com"
        return httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "scope": "",
            },
        )

    app = create_app(settings, transport=httpx.MockTransport(handler))
    with TestClient(app, follow_redirects=False) as browser:
        browser.get("/")
        state = parse_qs(urlsplit(browser.get("/login").headers["location"]).query)["state"][0]
        response = browser.get("/auth/callback", params={"state": state, "code": "code"})
    assert response.status_code == 400
    assert "required playlist permission" in response.text


def test_oauth_expiry_uses_injected_clock(settings: Settings):
    store = initialized_store(settings)
    service = AuthService(settings, store, clock=lambda: 1000.0)
    token = service._decode_token(
        httpx.Response(
            200,
            json={
                "access_token": "access",
                "refresh_token": "refresh",
                "expires_in": 3600,
                "scope": "playlist-read-private",
            },
        )
    )
    assert token.expires_at == 4600.0


def test_tokens_are_encrypted_and_sessions_are_tenant_bound(settings: Settings):
    store = initialized_store(settings)
    alpha = bound_session(store, user_id="alpha", access="alpha-access")
    beta = bound_session(store, user_id="beta", access="beta-access")
    assert alpha and beta
    assert store.token_for_session(alpha.id).user_id == "alpha"
    assert store.token_for_session(beta.id).user_id == "beta"
    assert store.token_for_session(alpha.id).access_token != store.token_for_session(beta.id).access_token
    contents = settings.database_path.read_bytes()
    assert b"alpha-access" not in contents
    assert b"beta-access" not in contents
    assert b"refresh-secret" not in contents


def test_refresh_preserves_refresh_token_and_retries_one_401(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(200, json={"access_token": "new-access", "expires_in": 3600})
        api_calls = [call for call in calls if call[1] == "/v1/me/playlists"]
        if len(api_calls) == 1:
            return httpx.Response(401, json={"error": "must not leak"})
        return httpx.Response(200, json={"items": [], "total": 0})

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    assert asyncio.run(client.list_playlists(session.id)) == []
    token = store.token_for_session(session.id)
    assert token.access_token == "new-access"
    assert token.refresh_token == "refresh-secret"
    assert calls.count(("POST", "/api/token")) == 1
    assert calls.count(("GET", "/v1/me/playlists")) == 2


def test_concurrent_expiry_refreshes_once_and_keeps_rotated_refresh_token(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store, access="expired-access")
    store.save_token("spotify-user", "expired-access", "refresh-v1", 0, " ".join(SCOPES))
    refresh_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.host == "accounts.spotify.com":
            refresh_calls += 1
            await asyncio.sleep(0.01)
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh-access",
                    "refresh_token": "refresh-v2",
                    "expires_in": 3600,
                    "scope": " ".join(SCOPES),
                },
            )
        assert request.headers["authorization"] == "Bearer fresh-access"
        return httpx.Response(200, json={"items": [], "total": 0})

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))

    async def two_reads():
        return await asyncio.gather(client.list_playlists(session.id), client.list_playlists(session.id))

    assert asyncio.run(two_reads()) == [[], []]
    token = store.token_for_session(session.id)
    assert refresh_calls == 1
    assert token.access_token == "fresh-access"
    assert token.refresh_token == "refresh-v2"


def test_stored_and_refreshed_scopes_must_remain_sufficient(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    store.save_token("spotify-user", "access", "refresh", time.time() + 3600, "user-library-read")
    client = SpotifyClient(settings, store, transport=httpx.MockTransport(lambda _request: httpx.Response(500)))
    with pytest.raises(LoginRequired, match="scope"):
        asyncio.run(client.list_playlists(session.id))

    store.save_token("spotify-user", "expired", "refresh", 0, " ".join(SCOPES))

    def insufficient_refresh(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"access_token": "new", "expires_in": 3600, "scope": "user-library-read"},
        )

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(insufficient_refresh))
    with pytest.raises(LoginRequired, match="scope"):
        asyncio.run(client.list_playlists(session.id))


def test_current_and_legacy_shapes_preserve_every_occurrence():
    wrappers = [
        {
            "added_at": "2026-01-02T03:04:05Z",
            "added_by": {"id": "owner"},
            "unknown_wrapper_key": {"keep": [1, 2]},
            "item": {
                "uri": "spotify:track:1",
                "type": "track",
                "name": "One",
                "explicit": True,
                "artists": [{"name": "Artist"}],
                "restrictions": {"reason": "market"},
                "unknown_item_key": "retained",
            },
        },
        {"item": None},
        {"item": {"uri": "spotify:track:1", "type": "track", "name": "One", "explicit": False}},
        {"item": {"uri": "spotify:episode:2", "type": "episode", "name": "Episode"}},
        {"item": {"uri": "spotify:local:x", "type": "track", "name": "Local"}, "is_local": True},
        {"track": {"uri": "spotify:track:legacy", "type": "track", "name": "Legacy"}},
        None,
    ]
    rows = [normalize_occurrence(value, position) for position, value in enumerate(wrappers)]
    assert [row.position for row in rows] == list(range(7))
    assert rows[0].raw_uri == rows[2].raw_uri
    assert rows[1].null_slot and rows[1].explicit is None
    assert rows[2].explicit_status == "not_explicit_or_unknown"
    assert rows[3].item_type == "episode" and rows[3].explicit_status == "unknown"
    assert rows[4].is_local
    assert rows[5].source_shape == "legacy_track"
    assert rows[6].null_slot and rows[6].raw_wrapper is None
    raw = rows[0].to_dict()["raw_wrapper"]
    assert raw["added_at"] == "2026-01-02T03:04:05Z"
    assert raw["added_by"] == {"id": "owner"}
    assert raw["unknown_wrapper_key"] == {"keep": [1, 2]}
    assert raw["item"]["restrictions"] == {"reason": "market"}
    assert raw["item"]["unknown_item_key"] == "retained"
    raw["item"]["name"] = "mutated copy"
    assert rows[0].raw_wrapper["item"]["name"] == "One"


@pytest.mark.parametrize(
    "payload",
    [
        {"items": [None] * 51, "total": 51},
        {"items": [], "total": -1},
        {"items": [], "total": "0"},
        {"items": [None], "total": 0},
        {"items": [], "total": 2},
    ],
)
def test_playlist_pages_reject_unsafe_counts_and_totals(settings: Settings, payload: dict):
    store = initialized_store(settings)
    session = bound_session(store)
    client = SpotifyClient(
        settings,
        store,
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=payload)),
    )
    with pytest.raises(InvalidSpotifyResponse):
        asyncio.run(client.list_playlists(session.id))


def test_playlist_pages_reject_total_changes_mid_traversal(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)

    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        if offset == 0:
            return httpx.Response(200, json={"items": [None] * 50, "total": 51})
        return httpx.Response(200, json={"items": [None], "total": 52})

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    with pytest.raises(InvalidSpotifyResponse, match="changed total"):
        asyncio.run(client.list_playlists(session.id))


def test_pagination_stable_scan_and_snapshot_drift(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    store.remember_playlist(session.id, PLAYLIST_ID, True, "")
    item_offsets: list[int] = []
    metadata_calls = 0
    drift = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal metadata_calls
        if request.url.path.endswith("/items"):
            offset = int(request.url.params["offset"])
            item_offsets.append(offset)
            if offset == 0:
                items = [{"item": {"uri": f"spotify:track:{index}", "type": "track", "name": str(index)}} for index in range(50)]
            else:
                items = [{"item": None}, {"item": {"uri": "spotify:episode:last", "type": "episode"}}]
            return httpx.Response(200, json={"items": items, "total": 52})
        metadata_calls += 1
        snapshot = "after-change" if drift and metadata_calls % 2 == 0 else "same"
        return httpx.Response(
            200,
            json={"id": PLAYLIST_ID, "name": "Private", "owner": {"id": "spotify-user"}, "collaborative": False, "snapshot_id": snapshot},
        )

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    scanner = PlaylistScanner(client, store)
    stable = asyncio.run(scanner.scan(session.id, "spotify-user", PLAYLIST_ID))
    assert stable.stable and len(stable.occurrences) == stable.scanned_count == 52
    assert item_offsets == [0, 50]
    drift = True
    changed = asyncio.run(scanner.scan(session.id, "spotify-user", PLAYLIST_ID))
    assert changed.conflict and not changed.stable and changed.scanned_count == 52
    assert changed.occurrences == ()


def test_discovery_and_scan_enforce_owned_noncollaborative_gate(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/me/playlists":
            return httpx.Response(
                200,
                json={
                    "total": 2,
                    "items": [
                        {"id": PLAYLIST_ID, "name": "Mine", "owner": {"id": "spotify-user"}, "collaborative": False},
                        {"id": OTHER_PLAYLIST_ID, "name": "Other", "owner": {"id": "someone-else"}, "collaborative": False},
                    ],
                },
            )
        raise AssertionError("ineligible playlist must not be fetched")

    scanner = PlaylistScanner(SpotifyClient(settings, store, transport=httpx.MockTransport(handler)), store)
    summaries = asyncio.run(scanner.discover(session.id, "spotify-user"))
    assert [value.eligible for value in summaries] == [True, False]
    with pytest.raises(SpotifyForbidden, match="owned"):
        asyncio.run(scanner.scan(session.id, "spotify-user", OTHER_PLAYLIST_ID))


def test_disconnect_requires_origin_and_csrf_then_deletes_credentials(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    app = create_app(settings, store=store, transport=httpx.MockTransport(lambda _request: httpx.Response(500)))
    with TestClient(app) as browser:
        browser.cookies.set("spotify_explicit_fix_session", session.id)
        rejected_origin = browser.post(
            "/disconnect?format=json",
            headers={"Origin": "https://attacker.example", "X-CSRF-Token": session.csrf_token},
        )
        rejected_csrf = browser.post(
            "/disconnect?format=json",
            headers={"Origin": settings.origin, "X-CSRF-Token": "wrong"},
        )
        accepted = browser.post(
            "/disconnect?format=json",
            headers={"Origin": settings.origin, "X-CSRF-Token": session.csrf_token},
        )
    assert rejected_origin.status_code == rejected_csrf.status_code == 403
    assert accepted.status_code == 200 and accepted.json() == {"disconnected": True}
    assert store.get_session(session.id) is None
    with sqlite3.connect(settings.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM tokens").fetchone()[0] == 0


def test_long_429_is_actionable_does_not_sleep_or_leak(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store, access="do-not-leak")
    slept: list[float] = []

    async def record_sleep(delay: float) -> None:
        slept.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(429, headers={"Retry-After": "120"}, json={"token": "do-not-leak", "reason": "private"})

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler), sleep=record_sleep)
    with pytest.raises(SpotifyRateLimited) as captured:
        asyncio.run(client.list_playlists(session.id))
    assert captured.value.retry_after == 120
    assert "do-not-leak" not in str(captured.value) and "private" not in str(captured.value)
    assert slept == []


def test_web_flow_never_uses_spotify_api_write_methods(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"items": [], "total": 0})
        raise AssertionError("unexpected endpoint")

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    asyncio.run(client.list_playlists(session.id))
    assert requests and all(request.method == "GET" for request in requests)
    assert all(request.url.host == "api.spotify.com" for request in requests)


def test_confirmed_source_removal_uses_playlist_follower_delete_endpoint(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    assert session
    store.save_token("spotify-user", "access", "refresh", time.time() + 3600, " ".join(CLEAN_RUN_SCOPES))
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"")

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    asyncio.run(client.remove_playlist_from_library(session.id, PLAYLIST_ID))
    assert len(requests) == 1
    assert requests[0].method == "DELETE"
    assert requests[0].url.path == f"/v1/playlists/{PLAYLIST_ID}/followers"
    assert not requests[0].url.params


def _browser_review_fixture(settings: Settings):
    """Persist one offered candidate so review rendering never needs a live search."""
    store = initialized_store(settings)
    session = bound_session(store)
    source_id, candidate_id = "A" * 22, "B" * 22
    occurrence = normalize_occurrence(
        {
            "item": {
                "id": source_id,
                "uri": f"spotify:track:{source_id}",
                "type": "track",
                "name": "<script>source</script>",
                "explicit": True,
                "artists": [{"name": "Artist"}],
                "duration_ms": 100,
            }
        },
        0,
    )

    def source_preflight(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            raise AssertionError(f"unexpected Spotify method: {request.method}")
        if request.url.path == f"/v1/playlists/{source_id}":
            return httpx.Response(
                200,
                json={
                    "id": source_id,
                    "name": "<b>Source</b>",
                    "owner": {"id": "spotify-user"},
                    "collaborative": False,
                    "snapshot_id": "snap",
                    "external_urls": {"spotify": f"https://open.spotify.com/playlist/{source_id}"},
                },
            )
        if request.url.path == f"/v1/playlists/{source_id}/items":
            assert dict(request.url.params) == {"limit": "50", "offset": "0"}
            return httpx.Response(200, json={"items": [occurrence.raw_wrapper], "total": 1})
        if request.url.path == f"/v1/tracks/{candidate_id}":
            return httpx.Response(
                200,
                json={
                    "id": candidate_id,
                    "uri": f"spotify:track:{candidate_id}",
                    "type": "track",
                    "name": "<script>source</script>",
                    "artists": [{"name": "Artist"}],
                    "duration_ms": 100,
                    "explicit": False,
                    "is_playable": True,
                    "is_local": False,
                    "external_urls": {"spotify": f"https://open.spotify.com/track/{candidate_id}"},
                },
            )
        raise AssertionError(f"unexpected Spotify endpoint: {request.url.path}")

    app = create_app(settings, store=store, transport=httpx.MockTransport(source_preflight))
    scan = app.state.plans.persist_scan(
        "spotify-user",
        ScanResult("A" * 22, "<b>Source</b>", "snap", "snap", False, True, 1, (occurrence,)),
    )
    evidence_id = "evidence-offered"
    candidate = Candidate(
        candidate_id,
        f"spotify:track:{candidate_id}",
        "<script>source</script>",
        ("Artist",),
        f"https://open.spotify.com/track/{candidate_id}",
        100,
        ("same artist",),
    )
    with store._connect() as db:
        db.execute(
            "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)",
            (
                evidence_id,
                scan.id,
                "spotify-user",
                0,
                canonical_json(candidate.to_dict() | {"selectable": True}),
                "test",
                time.time(),
                time.time() + 600,
            ),
        )
    return app, session, scan, evidence_id


def test_review_browser_form_escapes_content_and_accepts_only_offered_evidence(settings: Settings):
    app, session, scan, evidence_id = _browser_review_fixture(settings)
    later_evidence_id = "aaaa-later-offered"
    later_candidate_id = "C" * 22
    with app.state.store._connect() as db:
        db.execute(
            "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)",
            (
                later_evidence_id,
                scan.id,
                "spotify-user",
                0,
                canonical_json(
                    Candidate(
                        later_candidate_id,
                        f"spotify:track:{later_candidate_id}",
                        "<script>source</script>",
                        ("Artist",),
                        None,
                        90,
                        ("later supported option",),
                    ).to_dict()
                    | {"selectable": True}
                ),
                "test",
                time.time(),
                time.time() + 600,
            ),
        )
    with TestClient(app, follow_redirects=False) as browser:
        browser.cookies.set("spotify_explicit_fix_session", session.id)
        review = browser.get(f"/scans/{scan.id}/review")
        rejected_origin = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": session.csrf_token, "choice_0": evidence_id},
            headers={"Origin": "https://attacker.example"},
        )
        rejected_csrf = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": "wrong", "choice_0": evidence_id},
            headers={"Origin": settings.origin},
        )
        rejected_evidence = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": session.csrf_token, "choice_0": "browser-supplied-uri"},
            headers={"Origin": settings.origin},
        )
        saved = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": session.csrf_token, "choice_0": evidence_id},
            headers={"Origin": settings.origin},
        )
    assert review.status_code == 200
    assert "name='choice_0'" in review.text
    assert f"<option value='{evidence_id}' selected>" in review.text
    assert f"<option value='{later_evidence_id}'>" in review.text
    songs_start = review.text.index("<table")
    assert review.text.index("Save choices") < songs_start
    assert review.text.index("Seal private-copy plan") < songs_start
    assert "&lt;script&gt;source&lt;/script&gt;" in review.text
    assert "<script>source</script>" not in review.text
    assert f"https://open.spotify.com/track/{'B' * 22}" in review.text
    assert rejected_origin.status_code == rejected_csrf.status_code == 403
    assert rejected_evidence.status_code == 400
    assert saved.status_code == 303 and saved.headers["location"] == f"/scans/{scan.id}/review?saved=1"


def test_review_browser_preserves_manual_keep_choice_after_saving(settings: Settings):
    app, session, scan, _evidence_id = _browser_review_fixture(settings)
    with TestClient(app, follow_redirects=False) as browser:
        browser.cookies.set("spotify_explicit_fix_session", session.id)
        saved = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": session.csrf_token, "choice_0": ""},
            headers={"Origin": settings.origin},
        )
        review = browser.get(saved.headers["location"])

    assert saved.status_code == 303
    assert "<option value='' selected>Keep this original occurrence</option>" in review.text


def test_review_form_seal_and_plan_reauthorization_are_browser_operable(settings: Settings):
    app, session, scan, evidence_id = _browser_review_fixture(settings)
    with TestClient(app, follow_redirects=False) as browser:
        browser.cookies.set("spotify_explicit_fix_session", session.id)
        review = browser.get(f"/scans/{scan.id}/review")
        sealed = browser.post(
            f"/scans/{scan.id}/seal",
            data={"csrf_token": session.csrf_token, "choice_0": evidence_id},
            headers={"Origin": settings.origin},
        )
        plan = browser.get(sealed.headers["location"])
    sealed_plan = app.state.plans.get_plan("spotify-user", sealed.headers["location"].rsplit("/", 1)[-1])
    assert f"<option value='{evidence_id}' selected>" in review.text
    assert sealed.status_code == 303, sealed.text
    assert sealed_plan.approvals == [
        {"position": 0, "evidence_id": evidence_id, "uri": f"spotify:track:{'B' * 22}"}
    ]
    assert "Authorize private-copy permission" in plan.text
    assert "/reauthorize" in plan.text


def test_review_and_plan_pages_surface_unavailable_source_omission(settings: Settings):
    store = initialized_store(settings)
    session = bound_session(store)
    source_id = "A" * 22
    wrapper = {"item": None}

    def source_preflight(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/playlists/{source_id}":
            return httpx.Response(
                200,
                json={
                    "id": source_id,
                    "name": "Source",
                    "owner": {"id": "spotify-user"},
                    "collaborative": False,
                    "snapshot_id": "snap",
                },
            )
        if request.url.path == f"/v1/playlists/{source_id}/items":
            return httpx.Response(200, json={"items": [wrapper], "total": 1})
        raise AssertionError(f"unexpected Spotify endpoint: {request.url.path}")

    app = create_app(settings, store=store, transport=httpx.MockTransport(source_preflight))
    occurrence = normalize_occurrence(wrapper, 0)
    scan = app.state.plans.persist_scan(
        "spotify-user",
        ScanResult(source_id, "Source", "snap", "snap", False, True, 1, (occurrence,)),
    )

    with TestClient(app, follow_redirects=False) as browser:
        browser.cookies.set("spotify_explicit_fix_session", session.id)
        review = browser.get(f"/scans/{scan.id}/review")
        saved = browser.post(
            f"/scans/{scan.id}/choices",
            data={"csrf_token": session.csrf_token, "choice_0": ""},
            headers={"Origin": settings.origin},
        )
        saved_review = browser.get(saved.headers["location"])
        sealed = browser.post(
            f"/scans/{scan.id}/seal",
            data={"csrf_token": session.csrf_token},
            headers={"Origin": settings.origin},
        )
        plan = browser.get(sealed.headers["location"])

    assert review.status_code == 200
    assert "1 source occurrence(s) will be omitted" in review.text
    assert "Omit this unavailable source occurrence" in review.text
    assert "null or unavailable slot" in review.text
    assert saved.status_code == 303
    assert "<option value='' selected>Omit this unavailable source occurrence</option>" in saved_review.text
    assert sealed.status_code == 303
    assert "1 unavailable source occurrence(s) will be omitted" in plan.text
    assert "the source remains untouched" in plan.text

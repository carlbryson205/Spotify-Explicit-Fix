"""Mock-only checks for candidate evidence, sealed plans, and private-copy jobs."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from spotify_explicit_fix.web.auth import AuthError, AuthService
from spotify_explicit_fix.web.config import PRIVATE_COPY_SCOPES, Settings
from spotify_explicit_fix.web.jobs import JobService
from spotify_explicit_fix.web.matching import Candidate, Matcher, build_search_query, qualify_candidate
from spotify_explicit_fix.web.plans import PlanService, canonical_json, value_hash
from spotify_explicit_fix.web.scanner import PlaylistScanner, ScanResult, normalize_occurrence
from spotify_explicit_fix.web.spotify_client import SpotifyClient, SpotifyError
from spotify_explicit_fix.web.store import Store, StoreError

SOURCE_ID = "A" * 22
CANDIDATE_ID = "B" * 22
DESTINATION_ID = "D" * 22


def settings_for(path: Path) -> Settings:
    return Settings(
        client_id="test-client",
        redirect_uri="http://127.0.0.1:8000/auth/callback",
        database_path=path,
        encryption_key=Fernet.generate_key(),
        environment="test",
        cookie_secure=False,
        max_rate_limit_sleep_seconds=0,
    )


def source_item(uri: str = f"spotify:track:{SOURCE_ID}") -> dict:
    return {
        "id": SOURCE_ID,
        "uri": uri,
        "type": "track",
        "name": "Signal Fire",
        "explicit": True,
        "duration_ms": 200_000,
        "artists": [{"id": "artist-1", "name": "North Star"}],
        "external_ids": {"isrc": "TEST123"},
    }


def clean_candidate(identifier: str = CANDIDATE_ID, **changes) -> dict:
    value = {
        "id": identifier,
        "uri": f"spotify:track:{identifier}",
        "type": "track",
        "name": "Signal Fire (Clean)",
        "explicit": False,
        "duration_ms": 201_000,
        "artists": [{"id": "artist-1", "name": "North Star"}],
        "external_ids": {"isrc": "TEST123"},
        "external_urls": {"spotify": f"https://open.spotify.com/track/{identifier}"},
        "is_playable": True,
    }
    value.update(changes)
    return value


def test_matching_requires_clean_same_artist_version_duration_and_availability():
    accepted = qualify_candidate(source_item(), clean_candidate())
    assert accepted and accepted.uri == f"spotify:track:{CANDIDATE_ID}" and accepted.score == 100
    assert qualify_candidate(source_item(), clean_candidate(explicit=True)) is None
    assert qualify_candidate(source_item(), clean_candidate(name="Signal Fire (Live)")) is None
    assert qualify_candidate(source_item(), clean_candidate(duration_ms=240_000)) is None
    assert qualify_candidate(source_item(), clean_candidate(restrictions={"reason": "market"})) is None
    assert qualify_candidate(source_item(), clean_candidate(artists=[{"id": "different", "name": "Other"}])) is None


def test_matcher_reports_equal_supported_results_as_ambiguous():
    class SearchClient:
        async def search_tracks(self, _session_id, _query, limit=10):
            assert limit == 10
            return [clean_candidate("B" * 22), clean_candidate("C" * 22)]

    occurrence = normalize_occurrence({"item": source_item()}, 0)
    result = asyncio.run(Matcher(SearchClient()).resolve("session", occurrence))
    assert result.status == "ambiguous" and len(result.candidates) == 2


def test_matching_query_caps_long_unicode_metadata_without_raising():
    captured: list[str] = []

    class SearchClient:
        async def search_tracks(self, _session_id, query, limit=10):
            captured.append(query)
            return []

    item = source_item() | {
        "name": "🔥" * 500,
        "artists": [{"id": "artist-1", "name": "Årtist" * 100}],
    }
    query = build_search_query(item)
    assert query is not None and len(query) <= 300
    result = asyncio.run(Matcher(SearchClient()).resolve("session", normalize_occurrence({"item": item}, 0)))
    assert result.status == "unresolved" and captured == [query]


def test_client_private_copy_uses_exact_post_endpoints_and_private_body(tmp_path: Path):
    settings = settings_for(tmp_path / "client.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    session = store.create_session(3600)
    store.bind_session(session.id, "spotify-user")
    store.save_token("spotify-user", "access", "refresh", time.time() + 3600, " ".join(PRIVATE_COPY_SCOPES))
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/me/playlists":
            return httpx.Response(200, json={"id": DESTINATION_ID, "external_urls": {"spotify": "https://example"}})
        if request.url.path == f"/v1/playlists/{DESTINATION_ID}/items":
            return httpx.Response(201, json={"snapshot_id": "new"})
        raise AssertionError(request.url.path)

    client = SpotifyClient(settings, store, transport=httpx.MockTransport(handler))
    asyncio.run(client.create_private_playlist(session.id, "Cleaned", "Description"))
    asyncio.run(client.add_playlist_items(session.id, DESTINATION_ID, [f"spotify:track:{CANDIDATE_ID}"]))
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/v1/me/playlists"),
        ("POST", f"/v1/playlists/{DESTINATION_ID}/items"),
    ]
    assert json.loads(requests[0].content) == {
        "name": "Cleaned",
        "public": False,
        "collaborative": False,
        "description": "Description",
    }


def test_private_reauthorization_scope_and_identity_are_bound(tmp_path: Path):
    settings = settings_for(tmp_path / "reauth.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    session = store.create_session(3600)
    store.bind_session(session.id, "original-user")
    store.save_token("original-user", "old-access", "old-refresh", time.time() + 3600, "playlist-read-private")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "accounts.spotify.com":
            return httpx.Response(
                200,
                json={
                    "access_token": "new-access",
                    "refresh_token": "new-refresh",
                    "expires_in": 3600,
                    "scope": " ".join(PRIVATE_COPY_SCOPES),
                },
            )
        return httpx.Response(200, json={"id": "different-user"})

    service = AuthService(settings, store, transport=httpx.MockTransport(handler))
    url = service.begin(session.id, PRIVATE_COPY_SCOPES, "/plans/safe_plan_identifier_123")
    query = httpx.QueryParams(httpx.URL(url).query)
    assert query["scope"] == "playlist-read-private playlist-modify-private"
    with pytest.raises(AuthError, match="different account"):
        asyncio.run(service.complete(session.id, query["state"], "code"))
    assert store.get_session(session.id).user_id == "original-user"
    assert store.token_for_session(session.id).access_token == "old-access"


class PlanClient:
    def __init__(self, wrappers: list[dict]):
        self.wrappers = wrappers

    async def get_playlist(self, _session_id, playlist_id):
        return {
            "id": playlist_id,
            "name": "Source",
            "owner": {"id": "user"},
            "collaborative": False,
            "snapshot_id": "snap",
        }

    async def playlist_items(self, _session_id, _playlist_id):
        return self.wrappers

    async def get_track(self, _session_id, _track_id):
        return clean_candidate()


def test_choices_reject_arbitrary_ids_and_sealed_plan_preserves_duplicate_order(tmp_path: Path):
    settings = settings_for(tmp_path / "plan.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    wrappers = [{"item": source_item()}, {"item": source_item()}]
    occurrences = tuple(normalize_occurrence(value, index) for index, value in enumerate(wrappers))
    result = ScanResult(SOURCE_ID, "Source", "snap", "snap", False, True, 2, occurrences)
    client = PlanClient(wrappers)
    service = PlanService(store, client, PlaylistScanner(client, store))
    scan = service.persist_scan("user", result)
    with pytest.raises(StoreError, match="not offered"):
        service.set_choices("user", scan.id, {0: "browser-supplied-uri"})
    now = time.time()
    evidence_id = "evidence-one"
    with store._connect() as db:
        db.execute(
            "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)",
            (
                evidence_id,
                scan.id,
                "user",
                0,
                canonical_json(Candidate(CANDIDATE_ID, f"spotify:track:{CANDIDATE_ID}", "Signal Fire", ("North Star",), None, 100, ("supported",)).to_dict() | {"selectable": True}),
                "spotify-evidence-v1",
                now,
                now + 1000,
            ),
        )
    service.set_choices("user", scan.id, {0: evidence_id})
    plan = asyncio.run(service.seal("session", "user", scan.id))
    assert plan.before_uris == [f"spotify:track:{SOURCE_ID}"] * 2
    assert plan.after_uris == [f"spotify:track:{CANDIDATE_ID}", f"spotify:track:{SOURCE_ID}"]
    assert plan.before_hash == value_hash(plan.before_uris)
    assert plan.plan_hash and plan.before_uris != plan.after_uris


def test_null_scan_seals_an_omission_only_private_copy(tmp_path: Path):
    settings = settings_for(tmp_path / "lossless.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    occurrences = (normalize_occurrence({"item": None}, 0),)
    result = ScanResult(SOURCE_ID, "Source", "snap", "snap", False, True, 1, occurrences)
    service = PlanService(store, PlanClient([{"item": None}]), PlaylistScanner(PlanClient([]), store))
    scan = service.persist_scan("user", result)
    assert not scan.lossless
    plan = asyncio.run(service.seal("session", "user", scan.id))
    assert plan.after_uris == []
    assert plan.omissions == [
        {
            "position": 0,
            "name": None,
            "uri": None,
            "reason": "Position 0 is a null or unavailable slot and cannot be copied losslessly.",
        }
    ]


@pytest.mark.parametrize(
    ("availability", "expected_text"),
    [
        ({"is_playable": False}, "known unavailable or unplayable"),
        ({"restrictions": {"reason": "market"}}, "restricted"),
        ({"restriction_reason": "product"}, "restricted"),
    ],
)
def test_known_unavailable_source_is_omitted_but_unknown_is_retained(
    tmp_path: Path, availability: dict, expected_text: str
):
    settings = settings_for(tmp_path / f"availability-{expected_text[:3]}.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    blocked_wrapper = {"item": source_item() | availability}
    blocked_result = ScanResult(
        SOURCE_ID,
        "Source",
        "snap",
        "snap",
        False,
        True,
        1,
        (normalize_occurrence(blocked_wrapper, 0),),
    )
    service = PlanService(store, PlanClient([blocked_wrapper]), PlaylistScanner(PlanClient([]), store))
    blocked = service.persist_scan("user", blocked_result)
    assert not blocked.lossless and "Position 0" in blocked.lossless_reason
    plan = asyncio.run(service.seal("session", "user", blocked.id))
    assert plan.after_uris == []
    assert len(plan.omissions) == 1 and expected_text in plan.omissions[0]["reason"]

    unknown_wrapper = {"item": source_item() | {"restrictions": {}, "is_playable": None}}
    unknown_result = ScanResult(
        SOURCE_ID,
        "Source",
        "snap",
        "snap",
        False,
        True,
        1,
        (normalize_occurrence(unknown_wrapper, 0),),
    )
    assert service.persist_scan("user", unknown_result).lossless


def test_sealed_plan_omits_unplayable_occurrence_without_reordering_retained_items(tmp_path: Path):
    settings = settings_for(tmp_path / "omission-order.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    third_id = "D" * 22
    unavailable_id = "C" * 22
    wrappers = [
        {"item": source_item()},
        {"item": source_item(f"spotify:track:{unavailable_id}") | {"is_playable": False}},
        {"item": source_item(f"spotify:track:{third_id}") | {"explicit": False}},
    ]
    occurrences = tuple(normalize_occurrence(value, index) for index, value in enumerate(wrappers))
    result = ScanResult(SOURCE_ID, "Source", "snap", "snap", False, True, len(wrappers), occurrences)
    client = PlanClient(wrappers)
    service = PlanService(store, client, PlaylistScanner(client, store))
    scan = service.persist_scan("user", result)
    now = time.time()
    evidence_id = "evidence-order"
    with store._connect() as db:
        db.execute(
            "INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)",
            (
                evidence_id,
                scan.id,
                "user",
                0,
                canonical_json(
                    Candidate(
                        CANDIDATE_ID,
                        f"spotify:track:{CANDIDATE_ID}",
                        "Signal Fire",
                        ("North Star",),
                        None,
                        100,
                        ("supported",),
                    ).to_dict()
                    | {"selectable": True}
                ),
                "spotify-evidence-v1",
                now,
                now + 1000,
            ),
        )
    service.set_choices("user", scan.id, {0: evidence_id})

    plan = asyncio.run(service.seal("session", "user", scan.id))

    assert plan.after_uris == [f"spotify:track:{CANDIDATE_ID}", f"spotify:track:{third_id}"]
    assert [item["position"] for item in plan.omissions] == [1]
    assert f"spotify:track:{unavailable_id}" not in plan.after_uris


def test_existing_scan_schema_migrates_conservatively_and_new_scan_persists(tmp_path: Path):
    database = tmp_path / "legacy.sqlite3"
    with sqlite3.connect(database) as db:
        db.executescript(
            """
            CREATE TABLE scans (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, playlist_id TEXT NOT NULL,
                playlist_name TEXT NOT NULL, snapshot_id TEXT NOT NULL,
                occurrences_json TEXT NOT NULL, before_uris_json TEXT NOT NULL,
                occurrences_hash TEXT NOT NULL DEFAULT '', before_hash TEXT NOT NULL,
                lossless INTEGER NOT NULL, created_at REAL NOT NULL,
                expires_at REAL NOT NULL, invalidated INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO scans VALUES (
                'legacy','user','AAAAAAAAAAAAAAAAAAAAAA','Legacy','snap','[]','[]','','hash',1,0,9999999999,0
            );
            """
        )
    settings = settings_for(database)
    store = Store(database, settings.encryption_key)
    store.initialize()
    with store._connect() as db:
        columns = {row["name"] for row in db.execute("PRAGMA table_info(scans)")}
        legacy = db.execute("SELECT lossless,lossless_reason FROM scans WHERE id='legacy'").fetchone()
    assert "lossless_reason" in columns
    assert legacy["lossless"] == 0 and "run a new scan" in legacy["lossless_reason"]

    wrapper = {"item": source_item() | {"is_playable": None, "restrictions": {}}}
    result = ScanResult(
        SOURCE_ID,
        "Source",
        "snap",
        "snap",
        False,
        True,
        1,
        (normalize_occurrence(wrapper, 0),),
    )
    service = PlanService(store, PlanClient([wrapper]), PlaylistScanner(PlanClient([]), store))
    current = service.persist_scan("user", result)
    assert current.lossless and current.lossless_reason is None
    store.initialize()
    assert service.get_scan("user", current.id).lossless


def test_job_chunks_101_items_and_persists_intent_before_each_post(tmp_path: Path):
    settings = settings_for(tmp_path / "job.sqlite3")
    store = Store(settings.database_path, settings.encryption_key)
    store.initialize()
    uris = [f"spotify:track:{index:022d}" for index in range(101)]
    occurrences = tuple(
        normalize_occurrence({"item": {"uri": uri, "type": "track", "name": str(index), "explicit": False}}, index)
        for index, uri in enumerate(uris)
    )
    result = ScanResult(SOURCE_ID, "Source", "snap", "snap", False, True, 101, occurrences)

    class JobClient:
        def __init__(self):
            self.destination: list[str] = []
            self.chunks: list[list[str]] = []
            self.job_id: str | None = None
            self.timeout_first_append = True
            self.fail_next_readback = False

        async def create_private_playlist(self, *_args):
            with store._connect() as db:
                assert db.execute(
                    "SELECT status FROM job_operations WHERE job_id=? AND operation_index=-1", (self.job_id,)
                ).fetchone()["status"] == "in_flight"
            return {"id": DESTINATION_ID, "external_urls": {"spotify": "https://example/destination"}}

        async def playlist_items(self, _session, _playlist):
            if self.fail_next_readback:
                self.fail_next_readback = False
                raise SpotifyError("simulated readback timeout")
            return [{"item": {"uri": uri, "type": "track"}} for uri in self.destination]

        async def add_playlist_items(self, _session, _playlist, chunk):
            with store._connect() as db:
                assert db.execute(
                    "SELECT status FROM job_operations WHERE job_id=? AND operation_index=?",
                    (self.job_id, len(self.chunks)),
                ).fetchone()["status"] == "in_flight"
            self.chunks.append(list(chunk))
            self.destination.extend(chunk)
            if self.timeout_first_append:
                self.timeout_first_append = False
                self.fail_next_readback = True
                raise SpotifyError("simulated append timeout")
            return {"snapshot_id": "next"}

        async def get_playlist(self, _session, playlist_id):
            return {
                "id": playlist_id,
                "owner": {"id": "user"},
                "collaborative": False,
                "public": False,
                "snapshot_id": "snap",
            }

    client = JobClient()
    plans = PlanService(store, client, PlaylistScanner(client, store))
    scan = plans.persist_scan("user", result)
    now = time.time()
    plan_id = "plan-id"
    with store._connect() as db:
        db.execute(
            """INSERT INTO plans(
                   id,user_id,scan_id,source_playlist_id,source_name,source_snapshot,
                   before_uris_json,before_hash,after_uris_json,after_hash,approvals_json,
                   omissions_json,resolver_version,plan_hash,sealed_at,expires_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                plan_id,"user",scan.id,SOURCE_ID,"Source","snap",canonical_json(uris),value_hash(uris),
                canonical_json(uris),value_hash(uris),canonical_json([{"position": 0}]),canonical_json([]),
                "spotify-evidence-v1",value_hash({"uris": uris}),now,now + 1000,
            ),
        )

    async def preflight(*_args, **_kwargs):
        return None

    plans.preflight_plan = preflight
    jobs = JobService(store, client, plans)
    job = asyncio.run(jobs.create("session", "user", plan_id))
    client.job_id = job.id

    async def finish_steps(current):
        current = await jobs.resume("session", "user", current.id)  # create destination
        current = await jobs.resume("session", "user", current.id)  # timeout, readback also unavailable
        assert current.status == "retryable"
        with store._connect() as db:
            assert db.execute(
                "SELECT status FROM job_operations WHERE job_id=? AND operation_index=0", (current.id,)
            ).fetchone()["status"] == "uncertain"
        current = await jobs.resume("session", "user", current.id)  # reconcile accepted first chunk
        current = await jobs.resume("session", "user", current.id)  # append final item
        return await jobs.resume("session", "user", current.id)  # final verification

    job = asyncio.run(finish_steps(job))
    assert job.status == "completed"
    assert [len(chunk) for chunk in client.chunks] == [100, 1]
    assert client.destination == uris

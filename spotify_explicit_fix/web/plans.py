"""Tenant-bound stable scans, review evidence, drafts, and immutable plans."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

from .matching import RESOLVER_VERSION, Matcher, qualify_candidate
from .scanner import PlaylistScanner, ScanResult, normalize_occurrence, playlist_eligibility
from .spotify_client import SpotifyClient, SpotifyForbidden
from .store import Store, StoreError

SCAN_TTL = 3600
EVIDENCE_TTL = 1800
PLAN_TTL = 1800
MAX_OCCURRENCES = 5000
MAX_SEARCHES = 200


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def value_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class StoredScan:
    id: str
    user_id: str
    playlist_id: str
    playlist_name: str
    snapshot_id: str
    occurrences: list[dict[str, Any]]
    occurrences_hash: str
    before_uris: list[str | None]
    before_hash: str
    lossless: bool
    lossless_reason: str | None
    expires_at: float


@dataclass(frozen=True, slots=True)
class SealedPlan:
    id: str
    user_id: str
    scan_id: str
    source_playlist_id: str
    source_name: str
    source_snapshot: str
    before_uris: list[str]
    before_hash: str
    after_uris: list[str]
    after_hash: str
    approvals: list[dict[str, Any]]
    omissions: list[dict[str, Any]]
    resolver_version: str
    plan_hash: str
    expires_at: float


class PlanService:
    def __init__(self, store: Store, client: SpotifyClient, scanner: PlaylistScanner, clock=time.time):
        self.store = store
        self.client = client
        self.scanner = scanner
        self.matcher = Matcher(client)
        self.clock = clock

    def persist_scan(self, user_id: str, result: ScanResult) -> StoredScan:
        if not result.stable or result.conflict or len(result.occurrences) > MAX_OCCURRENCES:
            raise StoreError("Only a stable, bounded scan can be reviewed.")
        occurrences = [item.to_dict() for item in result.occurrences]
        before_uris = [item.raw_uri for item in result.occurrences]
        lossless_reason = next(
            (reason for item in result.occurrences if (reason := self._copy_blocker(item)) is not None),
            None,
        )
        lossless = lossless_reason is None
        scan_id = secrets.token_urlsafe(24)
        now = self.clock()
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO scans(
                       id,user_id,playlist_id,playlist_name,snapshot_id,occurrences_json,before_uris_json,
                       occurrences_hash,before_hash,lossless,created_at,expires_at,invalidated,
                       lossless_reason
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                (
                    scan_id,
                    user_id,
                    result.playlist_id,
                    result.playlist_name,
                    result.snapshot_after,
                    canonical_json(occurrences),
                    canonical_json(before_uris),
                    value_hash(occurrences),
                    value_hash(before_uris),
                    int(lossless),
                    now,
                    now + SCAN_TTL,
                    lossless_reason,
                ),
            )
        return self.get_scan(user_id, scan_id)

    def get_scan(self, user_id: str, scan_id: str, *, allow_expired: bool = False) -> StoredScan:
        with self.store._connect() as db:
            if allow_expired:
                row = db.execute(
                    "SELECT * FROM scans WHERE id=? AND user_id=? AND invalidated=0", (scan_id, user_id)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM scans WHERE id=? AND user_id=? AND expires_at>? AND invalidated=0",
                    (scan_id, user_id, self.clock()),
                ).fetchone()
        if not row:
            raise SpotifyForbidden("That scan is unavailable, expired, or belongs to another account.")
        return StoredScan(
            row["id"], row["user_id"], row["playlist_id"], row["playlist_name"], row["snapshot_id"],
            json.loads(row["occurrences_json"]), row["occurrences_hash"],
            json.loads(row["before_uris_json"]), row["before_hash"],
            bool(row["lossless"]), row["lossless_reason"], float(row["expires_at"]),
        )

    @staticmethod
    def _copy_blocker(item) -> str | None:
        position = item.position
        if item.null_slot:
            return f"Position {position} is a null or unavailable slot and cannot be copied losslessly."
        if item.is_local:
            return f"Position {position} is a local item and cannot be added through Spotify's API."
        if not isinstance(item.raw_uri, str) or not re.fullmatch(
            r"spotify:(?:track|episode):[A-Za-z0-9]{22}", item.raw_uri
        ):
            return f"Position {position} has no representable Spotify track or episode URI."
        if item.item_type not in {"track", "episode"}:
            return f"Position {position} has unsupported item type {item.item_type or 'unknown'}."
        wrapper = item.raw_wrapper or {}
        raw_item = wrapper.get("item") if "item" in wrapper else wrapper.get("track")
        if not isinstance(raw_item, dict):
            return f"Position {position} has no representable source item."
        if raw_item.get("is_playable") is False or raw_item.get("available") is False:
            return f"Position {position} is known unavailable or unplayable in the current user context."
        restrictions = raw_item.get("restrictions")
        if restrictions or raw_item.get("restriction_reason"):
            return f"Position {position} is restricted in the current user context and cannot be copied safely."
        return None

    @classmethod
    def _copy_omissions(cls, scan: StoredScan) -> list[dict[str, Any]]:
        omissions: list[dict[str, Any]] = []
        for occurrence_data in scan.occurrences:
            position = int(occurrence_data["position"])
            item = normalize_occurrence(occurrence_data.get("raw_wrapper"), position)
            reason = cls._copy_blocker(item)
            if reason:
                omissions.append(
                    {"position": position, "name": item.name, "uri": item.raw_uri, "reason": reason}
                )
        return omissions

    async def review(self, session_id: str, user_id: str, scan_id: str) -> dict[str, Any]:
        scan = self.get_scan(user_id, scan_id)
        now = self.clock()
        with self.store._connect() as db:
            existing = db.execute(
                "SELECT id,position,candidate_json,expires_at FROM evidence WHERE scan_id=? AND user_id=? AND expires_at>? "
                "ORDER BY position,rowid",
                (scan_id, user_id, now),
            ).fetchall()
        if existing:
            return self._review_payload(scan, existing, self._draft_choices(user_id, scan_id))
        evidence_rows: list[tuple[str, int, str, float]] = []
        searches = 0
        for occurrence_data in scan.occurrences:
            if occurrence_data.get("explicit") is not True:
                continue
            if searches >= MAX_SEARCHES:
                break
            occurrence = normalize_occurrence(occurrence_data.get("raw_wrapper"), int(occurrence_data["position"]))
            result = await self.matcher.resolve(session_id, occurrence)
            searches += 1
            candidates = result.candidates or (None,)
            for candidate in candidates:
                evidence_id = secrets.token_urlsafe(24)
                payload = (
                    candidate.to_dict() | {"selectable": True, "match_status": result.status, "message": result.message}
                    if candidate
                    else {"selectable": False, "match_status": result.status, "message": result.message}
                )
                evidence_rows.append((evidence_id, occurrence.position, canonical_json(payload), now + EVIDENCE_TTL))
        with self.store._connect() as db:
            for evidence_id, position, payload, expires_at in evidence_rows:
                db.execute(
                    """INSERT INTO evidence(
                           id,scan_id,user_id,position,candidate_json,resolver_version,created_at,expires_at
                       ) VALUES (?,?,?,?,?,?,?,?)""",
                    (evidence_id, scan_id, user_id, position, payload, RESOLVER_VERSION, now, expires_at),
                )
            rows = db.execute(
                """SELECT id,position,candidate_json,expires_at FROM evidence
                   WHERE scan_id=? AND user_id=? AND expires_at>? ORDER BY position,rowid""",
                (scan_id, user_id, now),
            ).fetchall()
        return self._review_payload(scan, rows, self._draft_choices(user_id, scan_id))

    @staticmethod
    def _review_payload(scan: StoredScan, rows, draft_choices: dict[str, str | None]) -> dict[str, Any]:
        offered: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            candidate = json.loads(row["candidate_json"])
            if candidate.get("selectable"):
                offered.setdefault(int(row["position"]), []).append(
                    {"evidence_id": row["id"], **candidate, "expires_at": row["expires_at"]}
                )
        return {
            "scan_id": scan.id,
            "playlist_id": scan.playlist_id,
            "playlist_name": scan.playlist_name,
            "lossless_private_copy": scan.lossless,
            "lossless_reason": scan.lossless_reason,
            "copy_omissions": PlanService._copy_omissions(scan),
            "omission_policy": "Blocked source occurrences are omitted unless an approved replacement is selected.",
            "occurrences": scan.occurrences,
            "offered_candidates": offered,
            "draft_choices": draft_choices,
            "default": "first_offered_clean_candidate_else_keep_or_omit",
        }

    def _draft_choices(self, user_id: str, scan_id: str) -> dict[str, str | None]:
        with self.store._connect() as db:
            draft = db.execute(
                "SELECT choices_json FROM drafts WHERE scan_id=? AND user_id=?", (scan_id, user_id)
            ).fetchone()
        choices = json.loads(draft["choices_json"]) if draft else {}
        return choices if isinstance(choices, dict) else {}

    def set_choices(self, user_id: str, scan_id: str, choices: dict[int, str | None]) -> dict[int, str | None]:
        scan = self.get_scan(user_id, scan_id)
        if len(choices) > len(scan.occurrences):
            raise StoreError("Too many draft selections.")
        normalized: dict[str, str | None] = {}
        now = self.clock()
        with self.store._connect() as db:
            for position, evidence_id in choices.items():
                if position < 0 or position >= len(scan.occurrences):
                    raise StoreError("A draft position is invalid.")
                if evidence_id:
                    row = db.execute(
                        """SELECT id,candidate_json FROM evidence WHERE id=? AND scan_id=? AND user_id=?
                           AND position=? AND expires_at>?""",
                        (evidence_id, scan_id, user_id, position, now),
                    ).fetchone()
                    if not row:
                        raise StoreError("A selected candidate was not offered or has expired.")
                    if not json.loads(row["candidate_json"]).get("selectable"):
                        raise StoreError("An unresolved result cannot be selected.")
                normalized[str(position)] = evidence_id
            db.execute(
                """INSERT INTO drafts(scan_id,user_id,choices_json,updated_at) VALUES (?,?,?,?)
                   ON CONFLICT(scan_id) DO UPDATE SET choices_json=excluded.choices_json,updated_at=excluded.updated_at""",
                (scan_id, user_id, canonical_json(normalized), now),
            )
        return {int(position): evidence_id for position, evidence_id in normalized.items()}

    async def _preflight(self, session_id: str, user_id: str, scan: StoredScan) -> None:
        metadata = await self.client.get_playlist(session_id, scan.playlist_id)
        eligible, reason = playlist_eligibility(metadata, user_id)
        wrappers = await self.client.playlist_items(session_id, scan.playlist_id)
        normalized = [normalize_occurrence(value, index) for index, value in enumerate(wrappers)]
        current = [item.raw_uri for item in normalized]
        current_occurrences = [item.to_dict() for item in normalized]
        if (
            not eligible
            or metadata.get("snapshot_id") != scan.snapshot_id
            or value_hash(current) != scan.before_hash
            or value_hash(current_occurrences) != scan.occurrences_hash
        ):
            with self.store._connect() as db:
                db.execute("UPDATE scans SET invalidated=1 WHERE id=?", (scan.id,))
            raise SpotifyForbidden(reason or "The source playlist changed. Run a new scan.")

    async def seal(
        self, session_id: str, user_id: str, scan_id: str, *, choices: dict[int, str | None] | None = None
    ) -> SealedPlan:
        scan = self.get_scan(user_id, scan_id)
        # Capture choices before preflight awaits network I/O so another tab cannot alter this seal.
        choice_snapshot = dict(choices) if choices is not None else {
            int(position): evidence_id for position, evidence_id in self._draft_choices(user_id, scan_id).items()
        }
        await self._preflight(session_id, user_id, scan)
        with self.store._connect() as db:
            approvals: list[dict[str, Any]] = []
            approved_by_position: dict[int, str] = {}
            evidence_expiries: list[float] = []
            for position, evidence_id in choice_snapshot.items():
                if not evidence_id:
                    continue
                row = db.execute(
                    """SELECT candidate_json,expires_at FROM evidence WHERE id=? AND scan_id=? AND user_id=?
                       AND position=? AND expires_at>?""",
                    (evidence_id, scan_id, user_id, position, self.clock()),
                ).fetchone()
                if not row:
                    raise StoreError("Candidate evidence expired; review the scan again.")
                candidate = json.loads(row["candidate_json"])
                approvals.append({"position": position, "evidence_id": evidence_id, "uri": candidate["uri"]})
                approved_by_position[position] = candidate["uri"]
                evidence_expiries.append(float(row["expires_at"]))
        for approval in approvals:
            position = approval["position"]
            wrapper = scan.occurrences[position].get("raw_wrapper") or {}
            source_item = wrapper.get("item") or wrapper.get("track")
            fresh = await self.client.get_track(session_id, approval["uri"].rsplit(":", 1)[-1])
            qualified = qualify_candidate(source_item, fresh) if isinstance(source_item, dict) else None
            if not qualified or qualified.uri != approval["uri"]:
                raise StoreError("A selected candidate is no longer eligible; review the scan again.")

        after_strings: list[str] = []
        omissions: list[dict[str, Any]] = []
        for occurrence_data in scan.occurrences:
            position = int(occurrence_data["position"])
            if position in approved_by_position:
                after_strings.append(approved_by_position[position])
                continue
            item = normalize_occurrence(occurrence_data.get("raw_wrapper"), position)
            reason = self._copy_blocker(item)
            if reason:
                omissions.append(
                    {"position": position, "name": item.name, "uri": item.raw_uri, "reason": reason}
                )
                continue
            if not isinstance(item.raw_uri, str) or not re.fullmatch(
                r"spotify:(?:track|episode):[A-Za-z0-9]{22}", item.raw_uri
            ):
                raise StoreError(f"Position {position} cannot be represented safely in a private copy.")
            after_strings.append(item.raw_uri)

        if not approvals and not omissions:
            raise StoreError("Approve at least one offered replacement before sealing a plan.")
        before = [value for value in scan.before_uris if isinstance(value, str)]
        sealed_at = self.clock()
        context_expires_at = min([sealed_at + PLAN_TTL, *evidence_expiries])
        core = {
            "user_id": user_id, "scan_id": scan.id, "source_playlist_id": scan.playlist_id,
            "source_name": scan.playlist_name, "source_snapshot": scan.snapshot_id,
            "before_uris": before, "before_hash": scan.before_hash, "after_uris": after_strings,
            "after_hash": value_hash(after_strings), "approvals": approvals, "omissions": omissions,
            "resolver_version": RESOLVER_VERSION, "context_expires_at": context_expires_at,
        }
        plan_id, plan_hash = secrets.token_urlsafe(24), value_hash(core)
        with self.store._connect() as db:
            db.execute(
                """INSERT INTO plans(
                       id,user_id,scan_id,source_playlist_id,source_name,source_snapshot,
                       before_uris_json,before_hash,after_uris_json,after_hash,approvals_json,
                       omissions_json,resolver_version,plan_hash,sealed_at,expires_at
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    plan_id,user_id,scan.id,scan.playlist_id,scan.playlist_name,scan.snapshot_id,
                    canonical_json(before),scan.before_hash,canonical_json(after_strings),core["after_hash"],
                    canonical_json(approvals),canonical_json(omissions),RESOLVER_VERSION,plan_hash,
                    sealed_at,context_expires_at,
                ),
            )
        return self.get_plan(user_id, plan_id)

    def get_plan(self, user_id: str, plan_id: str, *, allow_expired: bool = False) -> SealedPlan:
        with self.store._connect() as db:
            if allow_expired:
                row = db.execute("SELECT * FROM plans WHERE id=? AND user_id=?", (plan_id, user_id)).fetchone()
            else:
                row = db.execute(
                    "SELECT * FROM plans WHERE id=? AND user_id=? AND expires_at>?",
                    (plan_id, user_id, self.clock()),
                ).fetchone()
        if not row:
            raise SpotifyForbidden("That plan is unavailable, expired, or belongs to another account.")
        return SealedPlan(
            row["id"],row["user_id"],row["scan_id"],row["source_playlist_id"],row["source_name"],
            row["source_snapshot"],json.loads(row["before_uris_json"]),row["before_hash"],
            json.loads(row["after_uris_json"]),row["after_hash"],json.loads(row["approvals_json"]),
            json.loads(row["omissions_json"]),row["resolver_version"],row["plan_hash"],float(row["expires_at"]),
        )

    async def preflight_plan(
        self,
        session_id: str,
        user_id: str,
        plan: SealedPlan,
        *,
        allow_expired: bool = False,
    ) -> None:
        scan = self.get_scan(user_id, plan.scan_id, allow_expired=allow_expired)
        await self._preflight(session_id, user_id, scan)

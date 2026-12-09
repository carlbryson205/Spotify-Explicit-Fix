"""Durable, explicitly resumed private-copy jobs; source playlists are never written."""

from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .plans import PlanService, canonical_json, value_hash
from .scanner import normalize_occurrence
from .spotify_client import LoginRequired, SpotifyClient, SpotifyError, SpotifyForbidden, SpotifyRateLimited
from .store import Store


@dataclass(frozen=True, slots=True)
class Job:
    id: str
    user_id: str
    plan_id: str
    status: str
    destination_id: str | None
    destination_url: str | None
    next_chunk: int
    error: str | None


class JobService:
    def __init__(self, store: Store, client: SpotifyClient, plans: PlanService, clock=time.time):
        self.store = store
        self.client = client
        self.plans = plans
        self.clock = clock
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, user_id: str, job_id: str) -> Job:
        with self.store._connect() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=? AND user_id=?", (job_id, user_id)).fetchone()
        if not row:
            raise SpotifyForbidden("That job is unavailable or belongs to another account.")
        return Job(
            row["id"], row["user_id"], row["plan_id"], row["status"], row["destination_id"],
            row["destination_url"], int(row["next_chunk"]), row["error"],
        )

    async def create(self, session_id: str, user_id: str, plan_id: str) -> Job:
        plan = self.plans.get_plan(user_id, plan_id)
        await self.plans.preflight_plan(session_id, user_id, plan)
        now = self.clock()
        with self.store._connect() as db:
            existing = db.execute(
                "SELECT id FROM jobs WHERE user_id=? AND plan_hash=?", (user_id, plan.plan_hash)
            ).fetchone()
            if existing:
                return self.get(user_id, existing["id"])
            job_id = secrets.token_urlsafe(24)
            db.execute(
                """INSERT INTO jobs(
                       id,user_id,plan_id,plan_hash,status,next_chunk,created_at,updated_at
                   ) VALUES (?,?,?,?,?,0,?,?)""",
                (job_id, user_id, plan.id, plan.plan_hash, "queued", now, now),
            )
            self._intent(db, job_id, -1, "create_private_playlist", [], [], [])
        return self.get(user_id, job_id)

    def _intent(
        self,
        db,
        job_id: str,
        index: int,
        operation_type: str,
        uris: list[str],
        before: list[str],
        after: list[str],
    ) -> None:
        now = self.clock()
        db.execute(
            """INSERT OR IGNORE INTO job_operations(
                   id,job_id,operation_index,operation_type,uris_json,payload_hash,
                   expected_before_json,expected_after_json,status,created_at,updated_at
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (
                secrets.token_urlsafe(24),job_id,index,operation_type,canonical_json(uris),value_hash(uris),
                canonical_json(before),canonical_json(after),"intent",now,now,
            ),
        )

    def _set_status(self, job_id: str, status: str, error: str | None = None) -> None:
        with self.store._connect() as db:
            db.execute(
                "UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?",
                (status, error, self.clock(), job_id),
            )

    def _set_operation_status(self, job_id: str, index: int, status: str) -> None:
        with self.store._connect() as db:
            result = db.execute(
                """UPDATE job_operations SET status=?,updated_at=?
                   WHERE job_id=? AND operation_index=? AND status!='completed'""",
                (status, self.clock(), job_id, index),
            )
            if result.rowcount != 1:
                raise RuntimeError("Durable job operation is missing or already completed.")

    async def _destination_uris(self, session_id: str, playlist_id: str) -> list[str | None]:
        wrappers = await self.client.playlist_items(session_id, playlist_id)
        return [normalize_occurrence(value, index).raw_uri for index, value in enumerate(wrappers)]

    async def resume(self, session_id: str, user_id: str, job_id: str) -> Job:
        lock = self._locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            return await self._resume_locked(session_id, user_id, job_id)

    async def _resume_locked(self, session_id: str, user_id: str, job_id: str) -> Job:
        job = self.get(user_id, job_id)
        if job.status in {"completed", "cancelled", "partial", "failed"}:
            return job
        plan = self.plans.get_plan(user_id, job.plan_id, allow_expired=True)
        if job.destination_id is None:
            self._set_operation_status(job.id, -1, "in_flight")
            try:
                created = await self.client.create_private_playlist(
                    session_id,
                    f"{plan.source_name} — cleaned copy"[:100],
                    "Private cleaned copy created by Spotify Explicit Fix; source playlist unchanged.",
                )
            except SpotifyRateLimited as exc:
                self._set_operation_status(job.id, -1, "retryable")
                self._set_status(job.id, "waiting_rate_limit", str(exc))
                return self.get(user_id, job.id)
            except (LoginRequired, SpotifyForbidden) as exc:
                self._set_operation_status(job.id, -1, "retryable")
                self._set_status(job.id, "needs_reauth", str(exc))
                return self.get(user_id, job.id)
            except SpotifyError as exc:
                self._set_operation_status(job.id, -1, "uncertain")
                self._set_status(job.id, "failed", f"Destination creation outcome is unknown: {exc}")
                return self.get(user_id, job.id)
            external = created.get("external_urls")
            raw_url = external.get("spotify") if isinstance(external, dict) else None
            parts = urlsplit(raw_url) if isinstance(raw_url, str) else None
            destination_url = (
                raw_url if parts and parts.scheme == "https" and parts.hostname == "open.spotify.com" else None
            )
            with self.store._connect() as db:
                db.execute(
                    "UPDATE job_operations SET status='completed',updated_at=? WHERE job_id=? AND operation_index=-1",
                    (self.clock(), job.id),
                )
                db.execute(
                    """UPDATE jobs SET destination_id=?,destination_url=?,status='running',error=NULL,updated_at=?
                       WHERE id=?""",
                    (created["id"], destination_url, self.clock(), job.id),
                )
            return self.get(user_id, job.id)

        chunks = [plan.after_uris[index : index + 100] for index in range(0, len(plan.after_uris), 100)]
        if job.next_chunk < len(chunks):
            index = job.next_chunk
            before = plan.after_uris[: index * 100]
            after = plan.after_uris[: (index + 1) * 100]
            chunk = chunks[index]
            with self.store._connect() as db:
                self._intent(db, job.id, index, "append_items", chunk, before, after)
            try:
                current = await self._destination_uris(session_id, job.destination_id)
            except SpotifyRateLimited as exc:
                self._set_operation_status(job.id, index, "uncertain")
                self._set_status(job.id, "waiting_rate_limit", str(exc))
                return self.get(user_id, job.id)
            except (LoginRequired, SpotifyForbidden) as exc:
                self._set_operation_status(job.id, index, "uncertain")
                self._set_status(job.id, "needs_reauth", str(exc))
                return self.get(user_id, job.id)
            except SpotifyError as exc:
                self._set_operation_status(job.id, index, "uncertain")
                self._set_status(job.id, "retryable", f"Destination readback failed before any write: {exc}")
                return self.get(user_id, job.id)
            if current == after:
                with self.store._connect() as db:
                    db.execute(
                        "UPDATE job_operations SET status='completed',updated_at=? WHERE job_id=? AND operation_index=?",
                        (self.clock(), job.id, index),
                    )
                    db.execute(
                        "UPDATE jobs SET next_chunk=?,status='running',error=NULL,updated_at=? WHERE id=?",
                        (index + 1, self.clock(), job.id),
                    )
                return self.get(user_id, job.id)
            if current != before:
                self._set_operation_status(job.id, index, "uncertain")
                self._set_status(job.id, "partial", "Destination content diverged from the durable checkpoint.")
                return self.get(user_id, job.id)
            self._set_operation_status(job.id, index, "in_flight")
            try:
                await self.client.add_playlist_items(session_id, job.destination_id, chunk)
            except SpotifyRateLimited as exc:
                self._set_operation_status(job.id, index, "retryable")
                self._set_status(job.id, "waiting_rate_limit", str(exc))
                return self.get(user_id, job.id)
            except (LoginRequired, SpotifyForbidden) as exc:
                self._set_operation_status(job.id, index, "retryable")
                self._set_status(job.id, "needs_reauth", str(exc))
                return self.get(user_id, job.id)
            except SpotifyError as exc:
                self._set_operation_status(job.id, index, "uncertain")
                try:
                    reconciled = await self._destination_uris(session_id, job.destination_id)
                except SpotifyError:
                    self._set_status(job.id, "retryable", f"Append outcome needs a later readback: {exc}")
                    return self.get(user_id, job.id)
                if reconciled != after:
                    status = "retryable" if reconciled == before else "partial"
                    self._set_operation_status(job.id, index, "retryable" if reconciled == before else "uncertain")
                    self._set_status(job.id, status, f"Append was not confirmed after readback: {exc}")
                    return self.get(user_id, job.id)
            verified = await self._destination_uris(session_id, job.destination_id)
            if verified != after:
                self._set_operation_status(job.id, index, "uncertain")
                self._set_status(job.id, "partial", "Destination readback did not match the expected prefix.")
                return self.get(user_id, job.id)
            with self.store._connect() as db:
                db.execute(
                    "UPDATE job_operations SET status='completed',updated_at=? WHERE job_id=? AND operation_index=?",
                    (self.clock(), job.id, index),
                )
                db.execute(
                    "UPDATE jobs SET next_chunk=?,status='running',error=NULL,updated_at=? WHERE id=?",
                    (index + 1, self.clock(), job.id),
                )
            return self.get(user_id, job.id)

        await self.plans.preflight_plan(session_id, user_id, plan, allow_expired=True)
        metadata = await self.client.get_playlist(session_id, job.destination_id)
        final_uris = await self._destination_uris(session_id, job.destination_id)
        owner = metadata.get("owner")
        valid_destination = (
            isinstance(owner, dict)
            and owner.get("id") == user_id
            and metadata.get("collaborative") is False
            and metadata.get("public") is False
            and final_uris == plan.after_uris
        )
        self._set_status(
            job.id,
            "completed" if valid_destination else "partial",
            None if valid_destination else "Final destination verification failed; the private playlist was preserved.",
        )
        return self.get(user_id, job.id)

    async def cancel(self, user_id: str, job_id: str) -> Job:
        lock = self._locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            return self._cancel_locked(user_id, job_id)

    def _cancel_locked(self, user_id: str, job_id: str) -> Job:
        job = self.get(user_id, job_id)
        if job.status not in {"completed", "partial"}:
            self._set_status(job.id, "cancelled", "Cancelled before the next remote operation; no rollback was attempted.")
        return self.get(user_id, job.id)

    def payload(self, job: Job) -> dict[str, Any]:
        plan = self.plans.get_plan(job.user_id, job.plan_id, allow_expired=True)
        return {
            "id": job.id,
            "plan_id": job.plan_id,
            "status": job.status,
            "destination_id": job.destination_id,
            "destination_url": job.destination_url,
            "next_chunk": job.next_chunk,
            "error": job.error,
            "approved_replacements": len(plan.approvals),
            "omitted_occurrences": len(plan.omissions),
            "omissions": plan.omissions,
        }

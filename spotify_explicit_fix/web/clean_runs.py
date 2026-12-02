"""Durable one-button cleaning runs built from the immutable plan/job workflow."""

from __future__ import annotations

import secrets
import time
from typing import Any

from .jobs import JobService
from .plans import PlanService
from .scanner import PlaylistScanner
from .spotify_client import SpotifyClient, SpotifyError, SpotifyForbidden
from .store import Store


class CleanRunService:
    def __init__(self, store: Store, client: SpotifyClient, scanner: PlaylistScanner, plans: PlanService, jobs: JobService, clock=time.time):
        self.store, self.client, self.scanner, self.plans, self.jobs, self.clock = store, client, scanner, plans, jobs, clock

    def _update_run(self, run_id: str) -> None:
        with self.store._connect() as db:
            rows = db.execute("SELECT status,explicit_count,replacement_count FROM clean_run_playlists WHERE run_id=?", (run_id,)).fetchall()
            statuses = [row["status"] for row in rows]
            status = "completed" if statuses and all(value in {"completed", "no_replacements", "source_removed"} for value in statuses) else "partial" if any(value in {"failed", "partial"} for value in statuses) else "running"
            db.execute("UPDATE clean_runs SET status=?,playlist_total=?,explicit_total=?,replacement_total=?,updated_at=? WHERE id=?", (status, len(rows), sum(int(row["explicit_count"]) for row in rows), sum(int(row["replacement_count"]) for row in rows), self.clock(), run_id))

    def get(self, user_id: str, run_id: str) -> dict[str, Any]:
        with self.store._connect() as db:
            run = db.execute("SELECT * FROM clean_runs WHERE id=? AND user_id=?", (run_id, user_id)).fetchone()
            rows = db.execute("SELECT * FROM clean_run_playlists WHERE run_id=? AND user_id=? ORDER BY created_at", (run_id, user_id)).fetchall()
        if not run:
            raise SpotifyForbidden("That cleaning run is unavailable or belongs to another account.")
        return {"id": run["id"], "status": run["status"], "playlist_total": run["playlist_total"], "explicit_total": run["explicit_total"], "replacement_total": run["replacement_total"], "error": run["error"], "playlists": [dict(row) for row in rows]}

    async def create_and_resume(self, session_id: str, user_id: str) -> dict[str, Any]:
        now, run_id = self.clock(), secrets.token_urlsafe(24)
        with self.store._connect() as db:
            db.execute("INSERT INTO clean_runs(id,user_id,status,created_at,updated_at) VALUES (?,?,?,?,?)", (run_id, user_id, "running", now, now))
        for summary in await self.scanner.discover(session_id, user_id):
            if not summary.eligible:
                continue
            row_id = secrets.token_urlsafe(24)
            with self.store._connect() as db:
                db.execute("INSERT INTO clean_run_playlists(id,run_id,user_id,playlist_id,playlist_name,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)", (row_id, run_id, user_id, summary.id, summary.name, "scanning", now, now))
            try:
                scan_result = await self.scanner.scan(session_id, user_id, summary.id)
                explicit_count = sum(item.explicit is True for item in scan_result.occurrences)
                if not scan_result.stable:
                    raise SpotifyForbidden("The source playlist changed during scanning.")
                scan = self.plans.persist_scan(user_id, scan_result)
                review = await self.plans.review(session_id, user_id, scan.id)
                choices = {position: values[0]["evidence_id"] for position, values in review["offered_candidates"].items() if len(values) == 1}
                if not choices:
                    with self.store._connect() as db:
                        db.execute("UPDATE clean_run_playlists SET status='no_replacements',scan_id=?,explicit_count=?,updated_at=? WHERE id=?", (scan.id, explicit_count, self.clock(), row_id))
                    continue
                self.plans.set_choices(user_id, scan.id, choices)
                plan = await self.plans.seal(session_id, user_id, scan.id)
                job = await self.jobs.create(session_id, user_id, plan.id)
                job = await self.jobs.resume(session_id, user_id, job.id)
                status = "completed" if job.status == "completed" else "partial" if job.status in {"partial", "failed"} else "running"
                with self.store._connect() as db:
                    db.execute("UPDATE clean_run_playlists SET status=?,scan_id=?,plan_id=?,job_id=?,explicit_count=?,replacement_count=?,error=?,updated_at=? WHERE id=?", (status, scan.id, plan.id, job.id, explicit_count, len(choices), job.error, self.clock(), row_id))
            except SpotifyError as exc:
                with self.store._connect() as db:
                    db.execute("UPDATE clean_run_playlists SET status='failed',error=?,updated_at=? WHERE id=?", (str(exc), self.clock(), row_id))
        self._update_run(run_id)
        return self.get(user_id, run_id)

    async def resume(self, session_id: str, user_id: str, run_id: str) -> dict[str, Any]:
        payload = self.get(user_id, run_id)
        for row in payload["playlists"]:
            if row["job_id"] and row["status"] == "running":
                job = await self.jobs.resume(session_id, user_id, row["job_id"])
                status = "completed" if job.status == "completed" else "partial" if job.status in {"partial", "failed"} else "running"
                with self.store._connect() as db:
                    db.execute("UPDATE clean_run_playlists SET status=?,error=?,updated_at=? WHERE id=?", (status, job.error, self.clock(), row["id"]))
        self._update_run(run_id)
        return self.get(user_id, run_id)

    async def remove_source(self, session_id: str, user_id: str, run_id: str, row_id: str) -> dict[str, Any]:
        payload = self.get(user_id, run_id)
        row = next((item for item in payload["playlists"] if item["id"] == row_id), None)
        if not row or row["status"] != "completed" or not row["job_id"] or not row["plan_id"]:
            raise SpotifyForbidden("Only a verified completed replacement can remove its source playlist.")
        job = self.jobs.get(user_id, row["job_id"])
        if job.status != "completed":
            raise SpotifyForbidden("The replacement has not passed final verification.")
        plan = self.plans.get_plan(user_id, row["plan_id"], allow_expired=True)
        await self.plans.preflight_plan(session_id, user_id, plan, allow_expired=True)
        await self.client.remove_playlist_from_library(session_id, row["playlist_id"])
        with self.store._connect() as db:
            db.execute("UPDATE clean_run_playlists SET status='source_removed',source_removed_at=?,updated_at=? WHERE id=?", (self.clock(), self.clock(), row_id))
        self._update_run(run_id)
        return self.get(user_id, run_id)

"""FastAPI application factory for the read-only playlist-scanning slice."""

from __future__ import annotations

import html
import json
import re
import secrets
from dataclasses import asdict
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from .auth import AuthError, AuthService
from .clean_runs import CleanRunService
from .config import CLEAN_RUN_SCOPES, PRIVATE_COPY_SCOPES, SCOPES, Settings
from .jobs import JobService
from .plans import PlanService
from .scanner import PlaylistScanner
from .spotify_client import SpotifyClient, SpotifyError, SpotifyForbidden
from .store import Session, Store, StoreError

SESSION_COOKIE = "spotify_explicit_fix_session"
HOMEPAGE_PATH = Path(__file__).with_name("static") / "index.html"
STYLES_PATH = HOMEPAGE_PATH.with_name("companion.css")


def _page(title: str, body: str, status_code: int = 200) -> HTMLResponse:
    active = "batch" if title in {"Authorize cleaning", "Clean all owned playlists", "Cleaning progress"} else "library"
    library_current = " aria-current='page'" if active == "library" and title == "Playlists" else ""
    batch_current = " aria-current='page'" if active == "batch" and title != "Cleaning progress" else ""
    return HTMLResponse(
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>{html.escape(title)} · Spotify Explicit Fix</title>"
        "<link rel='stylesheet' href='/companion.css'></head><body>"
        "<a class='skip-link' href='#workspace'>Skip to content</a><div class='app-shell'>"
        "<aside class='sidebar'><a class='brand' href='/'><span class='brand-icon' aria-hidden='true'>♫</span>"
        "<span>Explicit Fix<small>Spotify playlist companion</small></span></a>"
        "<nav aria-label='Workspace'><a href='/'>Overview</a>"
        f"<a href='/playlists'{library_current}>Playlist library</a>"
        f"<a href='/clean-all'{batch_current}>Batch cleaning</a></nav></aside>"
        "<main id='workspace' tabindex='-1' class='workspace'>"
        f"<div class='workbar'>{html.escape(title)}</div><div class='content'>{body}</div>"
        "</main></div></body></html>",
        status_code=status_code,
    )


def _wants_json(request: Request) -> bool:
    return request.query_params.get("format") == "json" or "application/json" in request.headers.get("accept", "")


def _omission_list(items: list[dict]) -> str:
    return "".join(
        f"<li><strong>{html.escape(str(item.get('name') or 'Unavailable item'))}</strong>"
        f" — {html.escape(str(item['reason']))}</li>"
        for item in items
    )


def _spotify_link(value: object) -> str | None:
    """Return only Spotify web links that are safe to put in an href."""
    if not isinstance(value, str):
        return None
    parts = urlsplit(value)
    if parts.scheme != "https" or parts.hostname != "open.spotify.com" or parts.username or parts.password:
        return None
    return value


def _set_session_cookie(response: Response, session: Session, settings: Settings) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        session.id,
        max_age=settings.session_ttl_seconds,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


def _same_origin_navigation(request: Request, settings: Settings) -> bool:
    if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
        return False
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if not value:
            continue
        parts = urlsplit(value)
        port = f":{parts.port}" if parts.port else ""
        if f"{parts.scheme}://{parts.hostname}{port}" != settings.origin:
            return False
    return True


def create_app(
    settings: Settings | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    store: Store | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or Store(settings.database_path, settings.encryption_key)
    store.initialize()
    auth = AuthService(settings, store, transport=transport)
    spotify = SpotifyClient(settings, store, transport=transport)
    scanner = PlaylistScanner(spotify, store)
    plans = PlanService(store, spotify, scanner)
    jobs = JobService(store, spotify, plans)
    clean_runs = CleanRunService(store, spotify, scanner, plans, jobs)

    app = FastAPI(title="Spotify Explicit Fix", version="0.2.0", docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.store = store
    app.state.auth = auth
    app.state.spotify = spotify
    app.state.scanner = scanner
    app.state.plans = plans
    app.state.jobs = jobs
    app.state.clean_runs = clean_runs

    def current_session(request: Request, *, create: bool = False) -> tuple[Session | None, bool]:
        session = store.get_session(request.cookies.get(SESSION_COOKIE))
        if not session and create:
            return store.create_session(settings.session_ttl_seconds), True
        return session, False

    def error_response(request: Request, message: str, status_code: int) -> Response:
        if _wants_json(request):
            return JSONResponse({"ok": False, "error": message}, status_code=status_code)
        next_action = "<a class='button' href='/login'>Connect Spotify</a>" if status_code == 401 else (
            "<a class='button secondary' href='/playlists'>Back to playlist library</a>"
        )
        return _page(
            "Request could not be completed",
            f"<h1>Request could not be completed</h1><p class='error'>{html.escape(message)}</p>"
            f"<div class='actions'>{next_action}<a href='/'>Return home</a></div>",
            status_code,
        )

    def authenticated_session(request: Request, message: str, status_code: int = 401) -> Session | Response:
        session, _ = current_session(request)
        if not session or not session.user_id:
            return error_response(request, message, status_code)
        return session

    async def mutation(request: Request, session: Session) -> dict:
        if request.headers.get("origin", "") != settings.origin:
            raise SpotifyForbidden("The mutation request did not come from this application.")
        body = await request.body()
        if len(body) > 65536:
            raise StoreError("The mutation request is too large.")
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type == "application/x-www-form-urlencoded":
            form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
            data = {key: values[-1] if values else "" for key, values in form.items()}
        else:
            try:
                data = json.loads(body) if body else {}
            except json.JSONDecodeError:
                data = {}
        if not isinstance(data, dict):
            raise StoreError("The mutation request is invalid.")
        supplied = request.headers.get("x-csrf-token") or data.get("csrf_token", "")
        if not isinstance(supplied, str) or not secrets.compare_digest(supplied, session.csrf_token):
            raise SpotifyForbidden("The CSRF token is missing or invalid.")
        return data

    def choice_submission(data: dict) -> tuple[bool, dict[int, str | None]]:
        """Parse only an explicit choice submission; an old empty seal keeps its draft."""
        choices: dict[int, str | None] = {}
        if "choices" in data:
            raw = data["choices"]
            if not isinstance(raw, dict):
                raise StoreError("Choices must be an object keyed by occurrence position.")
            entries = raw.items()
            submitted = True
        else:
            entries = ((key.removeprefix("choice_"), value) for key, value in data.items() if key.startswith("choice_"))
            submitted = any(key.startswith("choice_") for key in data)
        for key, value in entries:
            if not isinstance(value, (str, type(None))):
                raise StoreError("A choice must be an offered evidence ID or null.")
            try:
                position = int(key)
            except (TypeError, ValueError):
                raise StoreError("A choice position is invalid.") from None
            choices[position] = value or None
        return submitted, choices

    @app.exception_handler(SpotifyError)
    async def spotify_error(request: Request, exc: SpotifyError) -> Response:
        return error_response(request, str(exc), exc.status_code)

    @app.exception_handler(StoreError)
    async def store_error(request: Request, exc: StoreError) -> Response:
        return error_response(request, str(exc), 400)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/companion.css", include_in_schema=False)
    async def companion_styles() -> FileResponse:
        return FileResponse(STYLES_PATH, media_type="text/css")

    @app.get("/")
    async def landing(request: Request) -> Response:
        session, created = current_session(request, create=True)
        assert session is not None
        if _wants_json(request):
            response: Response = JSONResponse(
                {
                    "connected": bool(session.user_id),
                    "spotify_user_id": session.user_id,
                    "csrf_token": session.csrf_token,
                    "requested_scopes": list(SCOPES),
                }
            )
        else:
            home = HOMEPAGE_PATH.read_text(encoding="utf-8").replace('href="http://127.0.0.1:8000/', 'href="/')
            if session.user_id:
                home = home.replace('href="/login">Connect Spotify', 'href="/playlists">Browse your playlists')
                home = home.replace('class="button secondary" href="/playlists">Open playlist library',
                                    'class="button secondary" href="/clean-all">Batch cleaning')
            response = HTMLResponse(home)
        if created:
            _set_session_cookie(response, session, settings)
        return response

    @app.get("/login")
    async def login(request: Request) -> Response:
        if not _same_origin_navigation(request, settings):
            return error_response(request, "Cross-site login initiation was rejected.", 403)
        session, created = current_session(request, create=True)
        assert session is not None
        response = RedirectResponse(auth.begin(session.id), status_code=303)
        if created:
            _set_session_cookie(response, session, settings)
        return response

    @app.get("/auth/callback")
    async def callback(request: Request) -> Response:
        session, _ = current_session(request)
        if not session:
            return error_response(request, "The login session is missing or expired. Start again.", 400)
        state = request.query_params.get("state", "")
        if request.query_params.get("error"):
            attempt = store.consume_oauth_attempt(session.id, state)
            message = "Spotify permission was declined. No account was connected."
            if not attempt:
                message = "This login response is invalid, expired, or already used."
            return error_response(request, message, 400)
        try:
            completion = await auth.complete(session.id, state, request.query_params.get("code", ""))
        except AuthError as exc:
            return error_response(request, str(exc), 400)
        continuation = completion.continuation
        target = continuation if continuation and re.fullmatch(r"/plans/[A-Za-z0-9_-]{20,80}", continuation) else "/playlists"
        response = RedirectResponse(target, status_code=303)
        _set_session_cookie(response, completion.session, settings)
        return response

    @app.get("/playlists")
    async def playlists(request: Request) -> Response:
        session = authenticated_session(request, "Connect Spotify to list playlists.")
        if isinstance(session, Response):
            return session
        summaries = await scanner.discover(session.id, session.user_id)
        if _wants_json(request):
            return JSONResponse({"playlists": [asdict(item) for item in summaries]})
        rows = []
        for item in summaries:
            name = html.escape(item.name)
            if item.eligible:
                action = f"<a class='button compact' href='/playlists/{item.id}/scan'>Scan</a>"
            else:
                action = f"<span class='disabled'>{html.escape(item.disabled_reason or 'Not eligible')}</span>"
            rows.append(f"<tr><td>{name}</td><td>{action}</td></tr>")
        table = "".join(rows) or "<tr><td colspan='2'>No accessible playlists were returned.</td></tr>"
        return _page(
            "Playlists",
            "<h1>Your playlists</h1><p>Owned, non-collaborative playlists can be scanned. Other playlists remain visible with a reason.</p>"
            "<div class='table-scroll' role='region' aria-label='Playlist library' tabindex='0'>"
            f"<table><thead><tr><th>Playlist</th><th>Read-only scan</th></tr></thead><tbody>{table}</tbody></table></div>",
        )

    @app.get("/clean-all")
    async def clean_all(request: Request) -> Response:
        session = authenticated_session(request, "Connect Spotify to clean playlists.")
        if isinstance(session, Response):
            return session
        if not spotify.has_scopes(session.id, CLEAN_RUN_SCOPES):
            return _page("Authorize cleaning", "<h1>Authorize one-button cleaning</h1><p>This requests playlist modify permission to create cleaner copies and, only after your final confirmation, remove an old playlist.</p><p><a href='/clean-all/reauthorize'>Authorize and continue</a></p>")
        return _page("Clean all owned playlists", "<h1>Clean all owned playlists</h1><p>The app scans every owned, non-collaborative playlist. It replaces an explicit occurrence only when exactly one candidate passes the conservative matcher. Sources remain untouched.</p>" f"<form method='post' action='/clean-all'><input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'><button type='submit'>Start cleaning</button></form>")

    @app.get("/clean-all/reauthorize")
    async def reauthorize_clean_all(request: Request) -> Response:
        session = authenticated_session(request, "A connected same-origin session is required.", 403)
        if isinstance(session, Response):
            return session
        if not _same_origin_navigation(request, settings):
            return error_response(request, "A connected same-origin session is required.", 403)
        return RedirectResponse(auth.begin(session.id, CLEAN_RUN_SCOPES, "/clean-all"), status_code=303)

    @app.post("/clean-all")
    async def start_clean_all(request: Request) -> Response:
        session = authenticated_session(request, "Connect Spotify to clean playlists.")
        if isinstance(session, Response):
            return session
        await mutation(request, session)
        if not spotify.has_scopes(session.id, CLEAN_RUN_SCOPES):
            return RedirectResponse("/clean-all/reauthorize", status_code=303)
        run = await clean_runs.create_and_resume(session.id, session.user_id)
        return JSONResponse(run, status_code=202) if _wants_json(request) else RedirectResponse(f"/clean-runs/{run['id']}", status_code=303)

    @app.get("/clean-runs/{run_id}")
    async def clean_run_status(request: Request, run_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to view cleaning progress.")
        if isinstance(session, Response):
            return session
        run = clean_runs.get(session.user_id, run_id)
        if _wants_json(request):
            return JSONResponse(run)
        rows = []
        for item in run["playlists"]:
            remove = ""
            if item["status"] == "completed":
                remove = f"<form method='post' action='/clean-runs/{html.escape(run_id, quote=True)}/playlists/{html.escape(item['id'], quote=True)}/remove-source'><input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'><label><input type='checkbox' name='confirm_replace' value='yes'> I understand this removes the old source playlist</label><button type='submit'>Replace old playlist: remove source</button></form>"
            rows.append(f"<tr><td>{html.escape(item['playlist_name'])}</td><td>{html.escape(item['status'])}</td><td>{item['explicit_count']}</td><td>{item['replacement_count']}</td><td>{remove}</td></tr>")
        resume = f"<form method='post' action='/clean-runs/{html.escape(run_id, quote=True)}/resume'><input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'><button type='submit'>Resume incomplete copies</button></form>" if run['status'] == 'running' else ''
        return _page("Cleaning progress", f"<h1>Cleaning progress</h1><p class='status'>Status: {html.escape(run['status'])}</p><p>Explicit tracks found: {run['explicit_total']}; qualifying clean replacements: {run['replacement_total']}.</p><p class='muted'>Removing a source is irreversible in Spotify. Each button appears only after its replacement completed verification; the source is preflighted again immediately before removal.</p><table><thead><tr><th>Playlist</th><th>Status</th><th>Explicit</th><th>Qualifying replacements</th><th>Final action</th></tr></thead><tbody>{''.join(rows)}</tbody></table>{resume}")

    @app.post("/clean-runs/{run_id}/resume")
    async def resume_clean_run(request: Request, run_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to resume cleaning.")
        if isinstance(session, Response):
            return session
        await mutation(request, session)
        run = await clean_runs.resume(session.id, session.user_id, run_id)
        return JSONResponse(run) if _wants_json(request) else RedirectResponse(f"/clean-runs/{run_id}", status_code=303)

    @app.post("/clean-runs/{run_id}/playlists/{row_id}/remove-source")
    async def remove_clean_run_source(request: Request, run_id: str, row_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to replace a source playlist.")
        if isinstance(session, Response):
            return session
        data = await mutation(request, session)
        if data.get("confirm_replace") not in ("yes", True):
            return error_response(request, "Confirm source removal by submitting confirm_replace=yes.", 400)
        run = await clean_runs.remove_source(session.id, session.user_id, run_id, row_id)
        return JSONResponse(run) if _wants_json(request) else RedirectResponse(f"/clean-runs/{run_id}", status_code=303)

    @app.get("/playlists/{playlist_id}/scan")
    async def scan_playlist(request: Request, playlist_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to scan a playlist.")
        if isinstance(session, Response):
            return session
        result = await scanner.scan(session.id, session.user_id, playlist_id)
        stored_scan = plans.persist_scan(session.user_id, result) if result.stable else None
        payload = result.to_dict()
        if stored_scan:
            payload.update({"scan_id": stored_scan.id, "review_url": f"/scans/{stored_scan.id}/review"})
        if _wants_json(request):
            return JSONResponse(payload, status_code=409 if result.conflict else 200)
        if result.conflict:
            return _page(
                "Playlist changed",
                "<h1>Playlist changed during the scan</h1><p class='error'>No stable scan is being shown. Return to the playlist list and scan again.</p>"
                "<p><a href='/playlists'>Back to playlists</a></p>",
                409,
            )
        rows = []
        for occurrence in result.occurrences:
            artists = ", ".join(html.escape(value) for value in occurrence.artists)
            label = "Unavailable/null slot" if occurrence.null_slot else html.escape(occurrence.name or "Unnamed item")
            rows.append(
                f"<tr><td>{occurrence.position}</td><td>{label}</td><td>{artists}</td>"
                f"<td>{html.escape(occurrence.item_type or 'unknown')}</td><td>{html.escape(occurrence.explicit_status)}</td>"
                f"<td>{'yes' if occurrence.is_local else 'no'}</td></tr>"
            )
        return _page(
            "Stable scan",
            f"<h1>{html.escape(result.playlist_name)}</h1><p>Stable snapshot: <code>{html.escape(result.snapshot_after)}</code>. "
            "Every returned slot is preserved in order, including duplicates and null/local/episode items.</p>"
            "<div class='table-scroll' role='region' aria-label='Scanned tracks' tabindex='0'>"
            "<table><thead><tr><th>Position</th><th>Name</th><th>Artists</th><th>Type</th><th>Explicit flag</th><th>Local</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
            f"<p><a class='button' href='/scans/{stored_scan.id}/review'>Review clean-candidate evidence</a></p>"
            "<p><a href='/playlists'>Back to playlists</a></p>",
        )

    @app.get("/scans/{scan_id}/review")
    async def review_scan(request: Request, scan_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to review a scan.")
        if isinstance(session, Response):
            return session
        payload = await plans.review(session.id, session.user_id, scan_id)
        if _wants_json(request):
            return JSONResponse(payload)
        rows = []
        offered = payload["offered_candidates"]
        saved_choices = payload["draft_choices"]
        omissions = {item["position"]: item for item in payload["copy_omissions"]}
        for occurrence in payload["occurrences"]:
            position = occurrence["position"]
            options = offered.get(position, [])
            original_name = html.escape(occurrence.get("name") or "Unavailable")
            original_artists = html.escape(", ".join(occurrence.get("artists") or []) or "Unknown artist")
            explicit_status = html.escape((occurrence.get("explicit_status") or "unknown").replace("_", " "))
            saved_choice = saved_choices.get(str(position)) if str(position) in saved_choices else None
            choice_was_saved = str(position) in saved_choices
            selected_evidence = saved_choice if choice_was_saved else (str(options[0]["evidence_id"]) if options else None)
            selected_found = any(str(item["evidence_id"]) == selected_evidence for item in options)
            blank_selected = selected_evidence is None or not selected_found
            blank_label = "Omit this unavailable source occurrence" if position in omissions else "Keep this original occurrence"
            choices = [f"<option value=''{' selected' if blank_selected else ''}>{blank_label}</option>"]
            candidates = []
            for item in options:
                evidence_id = html.escape(str(item["evidence_id"]), quote=True)
                name = html.escape(str(item.get("name") or "Unnamed candidate"))
                artists = html.escape(", ".join(item.get("artists") or []) or "Unknown artist")
                reasons = html.escape(", ".join(item.get("reasons") or []) or "No additional reasons supplied")
                audition = _spotify_link(item.get("link"))
                link = f" <a href='{html.escape(audition, quote=True)}'>Audition on Spotify</a>" if audition else ""
                selected = " selected" if str(item["evidence_id"]) == selected_evidence else ""
                choices.append(f"<option value='{evidence_id}'{selected}>{name} — {artists}</option>")
                candidates.append(f"<li><strong>{name}</strong> — {artists}; evidence reasons: {reasons}.{link}</li>")
            if candidates:
                candidate_detail = "".join(candidates)
            elif position in omissions:
                candidate_detail = "<li>No supported candidate; this unavailable source occurrence will be omitted.</li>"
            else:
                candidate_detail = "<li>No supported candidate; original remains.</li>"
            rows.append(
                f"<tr><td>{position}</td><td><strong>{original_name}</strong><br><span class='muted'>{original_artists}; "
                f"explicit status: {explicit_status}</span></td><td><ul>{candidate_detail}</ul>"
                f"<label for='choice-{position}'>Replacement for occurrence {position}</label>"
                f"<select id='choice-{position}' name='choice_{position}'>{''.join(choices)}</select></td></tr>"
            )
        saved = "<p class='notice' role='status'>Choices saved. You may now seal the plan.</p>" if request.query_params.get("saved") == "1" else ""
        if omissions:
            omission_items = _omission_list(payload["copy_omissions"])
            omission_notice = (
                f"<div class='notice' role='status'><strong>{len(omissions)} source occurrence(s) will be omitted "
                "from the private copy unless replaced.</strong><ul>"
                f"{omission_items}</ul><p>The source playlist will not be changed.</p></div>"
            )
        else:
            omission_notice = ""
        return _page(
            "Candidate review",
            f"<h1>{html.escape(payload['playlist_name'])}</h1>"
            "<p>Playable originals are kept by default. Unavailable originals are omitted unless replaced. "
            "Candidate evidence is not catalog truth; audition before approval.</p>"
            f"{omission_notice}{saved}<form class='review-form' method='post' action='/scans/{html.escape(scan_id, quote=True)}/choices'>"
            f"<input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'>"
            f"<div class='review-toolbar'><div><strong>Candidate choices</strong><span>Review and save before creating the private-copy plan.</span></div>"
            f"<div class='review-actions'><button type='submit' class='secondary'>Save choices</button>"
            f"<button type='submit' formaction='/scans/{html.escape(scan_id, quote=True)}/seal'>Seal private-copy plan</button></div></div>"
            "<div class='table-scroll choices-table' role='region' aria-label='Track choices' tabindex='0'>"
            f"<table><thead><tr><th>#</th><th>Original track</th><th>Clean version</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
            "</form>"
            "<p class='muted'>Sealing requires at least one approved replacement or one surfaced omission; it never writes to the source.</p>",
        )

    @app.post("/scans/{scan_id}/choices")
    async def save_choices(request: Request, scan_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to edit a draft.")
        if isinstance(session, Response):
            return session
        data = await mutation(request, session)
        _, choices = choice_submission(data)
        plans.set_choices(session.user_id, scan_id, choices)
        if not _wants_json(request):
            return RedirectResponse(f"/scans/{scan_id}/review?saved=1", status_code=303)
        return JSONResponse({"saved": True, "scan_id": scan_id})

    @app.post("/scans/{scan_id}/seal")
    async def seal_plan(request: Request, scan_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to seal a plan.")
        if isinstance(session, Response):
            return session
        data = await mutation(request, session)
        submitted, choices = choice_submission(data)
        choice_snapshot = plans.set_choices(session.user_id, scan_id, choices) if submitted else None
        plan = await plans.seal(session.id, session.user_id, scan_id, choices=choice_snapshot)
        if not _wants_json(request):
            return RedirectResponse(f"/plans/{plan.id}", status_code=303)
        return JSONResponse({"plan_id": plan.id, "plan_hash": plan.plan_hash, "url": f"/plans/{plan.id}"})

    @app.get("/plans/{plan_id}")
    async def plan_status(request: Request, plan_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to view a plan.")
        if isinstance(session, Response):
            return session
        plan = plans.get_plan(session.user_id, plan_id)
        payload = asdict(plan)
        payload["has_private_write_scope"] = spotify.has_scopes(session.id, PRIVATE_COPY_SCOPES)
        payload["reauthorize_url"] = f"/plans/{plan.id}/reauthorize"
        if _wants_json(request):
            return JSONResponse(payload)
        if payload["has_private_write_scope"]:
            action = (
                f"<form method='post' action='/plans/{html.escape(plan.id, quote=True)}/apply-private-copy'>"
                f"<input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'>"
                "<button type='submit'>Apply private copy</button></form>"
            )
        else:
            action = (
                f"<p><a href='/plans/{html.escape(plan.id, quote=True)}/reauthorize'>"
                "Authorize private-copy permission</a> to apply this plan.</p>"
            )
        omission_items = _omission_list(plan.omissions)
        omission_summary = (
            f"<p>{len(plan.omissions)} unavailable source occurrence(s) will be omitted.</p><ul>{omission_items}</ul>"
            if plan.omissions else "<p>No source occurrences will be omitted.</p>"
        )
        return _page(
            "Sealed plan",
            f"<h1>Sealed private-copy plan</h1><p>Plan hash: <code>{plan.plan_hash}</code></p>"
            f"<p>{len(plan.approvals)} approved occurrence replacement(s); the source remains untouched.</p>"
            + omission_summary + action,
        )

    @app.get("/plans/{plan_id}/reauthorize")
    async def reauthorize_plan(request: Request, plan_id: str) -> Response:
        session = authenticated_session(request, "A connected same-origin session is required.", 403)
        if isinstance(session, Response):
            return session
        if not _same_origin_navigation(request, settings):
            return error_response(request, "A connected same-origin session is required.", 403)
        plans.get_plan(session.user_id, plan_id)
        url = auth.begin(session.id, PRIVATE_COPY_SCOPES, f"/plans/{plan_id}")
        return RedirectResponse(url, status_code=303)

    @app.post("/plans/{plan_id}/apply-private-copy")
    async def apply_private_copy(request: Request, plan_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to create a private copy.")
        if isinstance(session, Response):
            return session
        await mutation(request, session)
        if not spotify.has_scopes(session.id, PRIVATE_COPY_SCOPES):
            if not _wants_json(request):
                return RedirectResponse(f"/plans/{plan_id}/reauthorize", status_code=303)
            return JSONResponse(
                {"needs_reauth": True, "reauthorize_url": f"/plans/{plan_id}/reauthorize"}, status_code=409
            )
        job = await jobs.create(session.id, session.user_id, plan_id)
        job = await jobs.resume(session.id, session.user_id, job.id)
        if not _wants_json(request):
            return RedirectResponse(f"/jobs/{job.id}", status_code=303)
        return JSONResponse(jobs.payload(job), status_code=202)

    @app.get("/jobs/{job_id}")
    async def job_status(request: Request, job_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to view a job.")
        if isinstance(session, Response):
            return session
        payload = jobs.payload(jobs.get(session.user_id, job_id))
        if _wants_json(request):
            return JSONResponse(payload)
        status = html.escape(str(payload["status"]))
        error_html = f"<p class='error'>{html.escape(str(payload['error']))}</p>" if payload.get("error") else ""
        destination = _spotify_link(payload.get("destination_url"))
        destination_html = (
            f"<p><a href='{html.escape(destination, quote=True)}'>Open the private destination playlist</a></p>"
            if destination else "<p class='muted'>No destination playlist link is available yet.</p>"
        )
        terminal = {"completed", "cancelled", "partial", "failed"}
        is_terminal = payload["status"] in terminal
        plan_id = html.escape(str(payload["plan_id"]), quote=True)
        if payload["status"] == "needs_reauth":
            controls = f"<p><a href='/plans/{plan_id}/reauthorize'>Reauthorize private-copy permission</a>, then return here.</p>"
        elif not is_terminal:
            controls = (
                f"<form method='post' action='/jobs/{html.escape(job_id, quote=True)}/resume'>"
                f"<input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'>"
                "<button type='submit'>Resume one step</button></form>"
            )
        else:
            controls = ""
        if not is_terminal:
            controls += (
                f"<form method='post' action='/jobs/{html.escape(job_id, quote=True)}/cancel'>"
                f"<input type='hidden' name='csrf_token' value='{html.escape(session.csrf_token, quote=True)}'>"
                "<button type='submit' class='secondary'>Cancel job</button></form>"
            )
        partial_warning = (
            "<p class='error'>A partial destination may have been retained. Inspect it before taking any further action.</p>"
            if payload["status"] == "partial" else ""
        )
        omission_items = _omission_list(payload["omissions"])
        omission_summary = (
            f"<p>Omitted unavailable source occurrences: {payload['omitted_occurrences']}.</p>"
            f"<ul>{omission_items}</ul>"
        )
        return _page(
            "Private-copy job",
            f"<h1>Private-copy job</h1><p class='status' role='status'>Status: {status}</p>"
            f"<p>Approved replacements: {payload['approved_replacements']}; completed chunks: {payload['next_chunk']}.</p>"
            f"{omission_summary}{destination_html}{error_html}{partial_warning}{controls}",
        )

    @app.post("/jobs/{job_id}/resume")
    async def resume_job(request: Request, job_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to resume a job.")
        if isinstance(session, Response):
            return session
        await mutation(request, session)
        job = await jobs.resume(session.id, session.user_id, job_id)
        if not _wants_json(request):
            return RedirectResponse(f"/jobs/{job.id}", status_code=303)
        return JSONResponse(jobs.payload(job), status_code=202 if job.status != "completed" else 200)

    @app.post("/jobs/{job_id}/cancel")
    async def cancel_job(request: Request, job_id: str) -> Response:
        session = authenticated_session(request, "Connect Spotify to cancel a job.")
        if isinstance(session, Response):
            return session
        await mutation(request, session)
        job = await jobs.cancel(session.user_id, job_id)
        if not _wants_json(request):
            return RedirectResponse(f"/jobs/{job.id}", status_code=303)
        return JSONResponse(jobs.payload(job))

    @app.post("/disconnect")
    async def disconnect(request: Request) -> Response:
        session, _ = current_session(request)
        if not session:
            return error_response(request, "The session is missing or expired.", 401)
        origin = request.headers.get("origin", "")
        if origin != settings.origin:
            return error_response(request, "The disconnect request did not come from this application.", 403)
        body = await request.body()
        form: dict[str, list[str]] = {}
        if request.headers.get("content-type", "").split(";", 1)[0].strip() == "application/x-www-form-urlencoded":
            form = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        supplied = request.headers.get("x-csrf-token") or (form.get("csrf_token", [""])[0])
        if not supplied or not secrets.compare_digest(supplied, session.csrf_token):
            return error_response(request, "The CSRF token is missing or invalid.", 403)
        store.disconnect(session.id)
        if _wants_json(request):
            response = JSONResponse({"disconnected": True})
        else:
            response = RedirectResponse("/", status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="lax")
        return response

    return app

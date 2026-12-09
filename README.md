# Spotify Explicit Fix

This project contains two deliberately separate slices:

- The original deterministic teaching engine uses only invented fixtures. It never connects to Spotify.
- A FastAPI app implements milestones 0–3 plus a one-button cleaner workflow: Spotify PKCE login, stable lossless scans, deterministic candidate evidence, cleaner private copies, per-playlist final confirmation, and verified source removal. It has no Gemini, MCP, voice, or live-test code.

The canonical scope, safety constraints, and future milestones remain in the sibling [design and implementation roadmap](../Spotify%20Chat%20agent/PROJECT_EXPLANATION.md#ordered-implementation-roadmap). No live Spotify capability probe is claimed; use [SANDBOX_PROBE.md](SANDBOX_PROBE.md) for an opt-in disposable-private-playlist checklist.

## What it demonstrates

- Verified source-to-clean relationships that require the same recording, artist identity, and performance type.
- Fail-closed outcomes for no match, conflicting matches, wrong performances, unavailable markets, missing data, and stale catalog context.
- Policy revisioning, account/market context, a restriction lock, a feature kill switch, and a bounded context-keyed LRU cache.
- Playlist transformation that retains source IDs, order, duplicate occurrences, stable occurrence IDs, and disabled placeholders. The source tuple is never written.
- Search substitution before deduplication, bounded source scanning, and context-bound expiring cursors.
- A simulated playback guard that re-resolves against current policy and catalog revisions and never falls back to a known explicit target.

The 17 named fictional tracks live in `spotify_explicit_fix/fixtures.py`. The catalog revision is `fixture-catalog-2026-11-16`.

## Run the demonstration

Python 3.11 or newer is required. From this directory:

```powershell
python -m spotify_explicit_fix
```

The JSON output contains a transformed playlist view, transformed search results, and a simulated playback decision. It also states that no source playlist was changed. Try `--market CA` to make the fictional Northern Orbit clean edition available, or `--compact` for one-line JSON.

## Develop and verify

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
python -m ruff check .
python -m spotify_explicit_fix --compact
```

Installing the package is optional. If installed with `python -m pip install -e .`, the `spotify-explicit-fix-demo` command runs the same demonstration.

## Run the web app

Python 3.11 or newer is required. Install the package and development tools:

```powershell
python -m pip install -e .
python -m pip install -r requirements-dev.txt
```

Copy `.env.example` to an ignored `.env` only if your shell loads it; the app itself reads process environment variables rather than parsing dotenv files. Set:

- `SPOTIFY_CLIENT_ID` to the registered app's client ID. A client secret is neither needed nor accepted.
- `SPOTIFY_REDIRECT_URI` to the exact dashboard-registered callback. Local development defaults to `http://127.0.0.1:8000/auth/callback`; `localhost` is rejected.
- `TOKEN_ENCRYPTION_KEY` to a generated Fernet key. The example contains a safe generation command. `APP_SECRET` of at least 32 characters is an alternative, but a dedicated encryption key is preferred.
- `APP_ENV=production`, an HTTPS callback, and `COOKIE_SECURE=true` outside local development.

Then export those variables in the current shell and run:

```powershell
python -m spotify_explicit_fix.web
```

Open `http://127.0.0.1:8000/`. Initial Spotify PKCE login requests only `playlist-read-private`. The `/clean-all` flow uses a separate PKCE reauthorization requesting `playlist-read-private`, `playlist-modify-private`, and `playlist-modify-public`, so it can create a cleaner copy with the appropriate visibility and, only after the user's final confirmation, remove an owned source playlist. It does not request `user-library-read`, and it rejects a reauthorization response for a different Spotify account.

The browser receives only a random `HttpOnly`, `SameSite=Lax` session cookie. OAuth state and PKCE verifier are short-lived, server-side, session-bound, and one-use. Access and refresh tokens are encrypted in SQLite and never returned to the browser. Disconnect requires same-origin CSRF validation, deletes local sessions/credentials, and explains that Spotify account settings are required for remote revocation.

Playlist discovery pages through `GET /me/playlists`; owned, non-collaborative playlists are eligible and other entries show a disabled reason. A scan re-fetches ownership, pages through every `GET /playlists/{id}/items` page at a maximum of 50, retains each complete raw wrapper plus normalized order/duplicate/null/local/episode/unknown fields per occurrence, and compares `snapshot_id` before and after. Snapshot drift returns a conflict and no stable occurrence list. The app performs real Spotify writes only with the user's configured Spotify app, the write-scoped reauthorization, and the required final confirmation.

Token refresh is serialized per Spotify user and job steps are serialized per job inside the current single-process development server. **Multi-worker job deployment is unsupported** until these in-process locks are replaced by database or distributed leases.

## Review, cleaner-copy, and replacement flow

1. Scan an owned, non-collaborative playlist. The app persists an expiring tenant-bound stable scan containing every canonical occurrence and hash.
2. Open the review URL. Only explicit track occurrences trigger bounded `GET /search?type=track` calls. Conservative deterministic evidence rejects known explicit, local, restricted/unplayable, different-artist/version, and duration-outlier results. ISRC is supporting evidence only. Every occurrence defaults to its original URI; the browser may select only server-persisted evidence IDs.
3. Review choices and seal. This flow is fully browser-operable: the first offered clean candidate is preselected when one is available, and manual keep or omit choices remain selected after saving. The Save choices and Seal private-copy plan controls appear before the song list; sealing directly submits the visible selections, so saving first is optional. Null, local, restricted, unavailable/unplayable, missing-URI, or otherwise unrepresentable source occurrences are clearly listed and omitted from the private copy unless an approved replacement is selected for that position. Sealing re-fetches the source metadata and full order, revalidates chosen tracks, validates every retained URI, and records replacements plus omission positions/reasons in the immutable plan hash. A plan requires at least one approved replacement or one surfaced omission; sealing and exporting never modify the source playlist.
4. Use `/clean-all` for the one-button workflow. It scans every owned, non-collaborative playlist, reports total explicit occurrences and qualifying clean replacements, and creates a cleaner copy when the conservative matcher finds exactly one acceptable replacement for an explicit occurrence. The job persists intent, creates the destination playlist, and appends chunks of at most 100 using Spotify writes. Each `/resume` performs one durable step, reads back the expected prefix, and checkpoints it.
5. Before completion, the app performs final destination ownership/visibility/non-collaborative/order verification and another source preflight. The review, sealed-plan, and job status views report how many source occurrences are omitted and why. Rate limits pause, authorization errors request reauthorization, divergence stops as partial, and cancellation stops before the next operation. A partially created destination is retained and displayed; the app never silently deletes or rolls it back.
6. The original remains in Spotify until the user explicitly confirms replacement for that specific completed playlist. The confirmation checkbox is required, the source is preflighted again immediately before removal, and the app then calls `DELETE /playlists/{id}/followers` to remove the owned source playlist. This action is irreversible in Spotify.

Candidate data is processed locally and never sent to an LLM. The app does not replace or edit source playlist items in place; it creates and verifies a cleaner copy first, and removes the original only after the explicit per-playlist confirmation above.

## Important limits

Passing fixture and mocked web tests do not prove live Spotify access, native Spotify enforcement, catalog matching, account-policy changes, audio playback control, quota eligibility, production latency, accessibility, or cross-platform support. Live Spotify writes occur only when a user runs the app with their configured Spotify app, grants the required write scopes, and completes final per-playlist confirmation; mocked tests do not establish that those writes succeed against a live account. Current Spotify behavior must be recorded through the manual probe before relying on it.

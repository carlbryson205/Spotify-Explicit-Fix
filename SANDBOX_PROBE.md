# Milestone 0: disposable-playlist capability probe

This is a manual checklist, not a claim that a live Spotify check has been run. Use an allowlisted test account and a new disposable **private** playlist containing non-sensitive tracks. Never paste a client ID, authorization code, token, encryption key, or cookie into this document, an issue, a chat, or a test log.

## Preparation

1. Confirm current Spotify development-mode and account eligibility in the official developer documentation.
2. Register the exact redirect `http://127.0.0.1:8000/auth/callback` (not `localhost`).
3. Configure secrets only in an ignored local `.env` or process environment.
4. Create a disposable private playlist owned by the allowlisted account. Include a duplicate track and, if safely available, an episode/local/unavailable item to observe schema behavior.
5. Keep the source playlist disposable. Complete the read-only observations first. If explicitly opting into the milestone-3 check, approve one replacement and create only a new private copy; never edit the source.

## Observations to record after an opt-in run

- Date, account/app quota mode, and whether the account was allowlisted (no identifiers).
- Consent screen scope: only `playlist-read-private`. Confirm that neither playlist-modify scope nor `user-library-read` appears. A later write milestone requires a separate fresh authorization for the scope it actually needs.
- Whether `GET /me`, every page of `GET /me/playlists`, `GET /playlists/{id}`, and every page of `GET /playlists/{id}/items?limit=50` succeeded.
- Whether the response uses current `item`, legacy `track`, or another shape.
- Observed handling for duplicates, null slots, local files, episodes, unavailable items, `explicit`, and `snapshot_id`.
- Whether a followed, collaborative, or non-owned playlist is absent/inaccessible/disabled and the returned status class (do not record names or IDs).
- Whether development allowlisting, scope, ownership, or quota behavior blocks the next milestone.
- During the read-only phase, confirm that no request other than OAuth token exchange/refresh used POST. During the optional private-copy phase, confirm the only additional POSTs are destination creation and destination item appends. No Spotify API request should use PUT or DELETE.

## Optional milestone-3 private-copy observations

- Confirm normal login requests only `playlist-read-private`, then the separate plan-bound reauthorization requests exactly `playlist-read-private playlist-modify-private`.
- Record that the destination create body explicitly used `public:false` and `collaborative:false` (do not record playlist IDs).
- Use a disposable source with a duplicate occurrence and verify only the approved occurrence changes in the new copy; source snapshot and full URI order remain unchanged.
- For more than 100 representable items, confirm POST append chunks are exactly 100 then the remainder, with readback after every step.
- Exercise cancellation or a mocked failure rather than deliberately breaking a live account. Confirm any partial private destination remains visible and no rollback/delete occurs.
- Revoke the test app in Spotify account settings after the probe if continued authorization is not needed.

No live milestone-3 probe has been run or is claimed by this repository.

## Stop conditions

Stop without retry loops if Spotify returns 403 or a long/quota-related 429. Do not broaden scopes, test another person's playlist, or modify the disposable playlist to work around an access failure. Record the limitation and reassess feasibility against the canonical roadmap.

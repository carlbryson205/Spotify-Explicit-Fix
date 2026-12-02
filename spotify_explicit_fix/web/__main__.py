"""Run the local web app with ``python -m spotify_explicit_fix.web``."""

from __future__ import annotations

import uvicorn


def main() -> None:
    # OAuth callbacks contain a short-lived authorization code in the query string.
    # Disable access logs so it is never copied into a terminal or log collector.
    uvicorn.run(
        "spotify_explicit_fix.web.app:create_app",
        host="127.0.0.1",
        port=8000,
        factory=True,
        access_log=False,
    )


if __name__ == "__main__":
    main()

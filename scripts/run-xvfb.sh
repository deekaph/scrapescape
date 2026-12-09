#!/bin/sh
# Launch ScrapeScape under a virtual X display (Xvfb) so the Playwright browser
# fallback runs HEADFUL Chromium — headless is detected and blocked by Cloudflare
# Turnstile on sites like spankbang. xvfb-run keeps Xvfb and Chromium in the same
# process tree, so the X socket is always visible (unlike a separate Xvfb service).
#
# Point the systemd ExecStart at this script (see CLAUDE.md) instead of retyping the
# uvicorn command in a drop-in — that is how a dropped `--port 8888` silently ran the
# app on :8000 → 502. The command lives here, in version control, correct once.
#
# Needs: xvfb + xauth installed. Port overridable via SCRAPESCAPE_PORT.
set -e
cd "$(dirname "$0")/.."
exec xvfb-run -a venv/bin/python -m uvicorn app.main:app \
    --host 0.0.0.0 --port "${SCRAPESCAPE_PORT:-8888}"

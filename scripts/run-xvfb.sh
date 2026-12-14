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
# Needs: xvfb + xauth installed. Host/port via SCRAPESCAPE_HOST / SCRAPESCAPE_PORT
# (read by scrapescape.py — the single place the server is configured). xvfb-run
# returns the app's exit status, so a failed startup reaches systemd as non-zero.
set -e
cd "$(dirname "$0")/.."
exec xvfb-run -a venv/bin/python scrapescape.py

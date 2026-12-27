# CLAUDE.md — ScrapeScape

Single-user, local-only video/music downloader. FastAPI + WebSocket backend, a
hand-written vanilla-JS frontend (no build step, no `package.json`). Paste a URL,
it finds the media, downloads it, and dedups against a SQLite history.

## Architecture

- `app/main.py` — FastAPI app, REST + WebSocket, serves `app/static/`.
- `app/downloader.py` — video engine + `DownloadManager` (queue/workers).
- `app/music.py` — music tab (separate queue/manager).
- `app/database.py` — SQLite (`scrapescape.db`), source of truth for dedup/history.
- `app/bookmarks.py` — Chrome bookmark import.
- `app/static/` — `app.js`, `index.html`, `style.css`. Edit directly.
- `browser-extension/` — MV3 companion; POSTs to `/api/queue` with an
  `X-Scrapescape-Extension` header guard.

Run: `python scrapescape.py` → Uvicorn on `:8888` (single process, no reloader,
`lifespan="on"` so a failed startup exits 3). Dev hot-reload: `uvicorn app.main:app --reload`.
Production layout/systemd/Caddy: `docs/DEPLOYMENT.md`.

### Video download flow (`_do_download`)

1. **yt-dlp primary** — handles thousands of sites. `outtmpl =
   [%(extractor)s] %(title).100s [%(id)s].%(ext)s`. Chrome impersonation via
   curl_cffi (needs the backend installed or it 403s Cloudflare sites).
2. **`Unsupported URL` / `No video formats`** → `_fallback_scrape`: fetch page,
   regex for `.m3u8`/`.mp4`, score, download. Direct m3u8 → `_download_m3u8_via_ytdlp`.
   **An embedded magnet wins first** (`_extract_magnet`, even behind a keepshare.org
   wrapper) → straight to aria2c: no Cloudflare/HLS dance. This is how missav resolves.
3. **`403`/Cloudflare** (or fallback page-fetch fails, or scrape grabs a <1 MB
   decoy) → `_download_via_browser`: headless Chromium.
4. **magnet:/.torrent** → aria2c (`_download_torrent`). Reports success only on
   aria2 exit 0.

### Headless browser fallback (`_download_via_browser`) — how it works now

The browser exists for one reason: **clear Cloudflare / let a JS player reveal its
stream**, on *this* machine so `cf_clearance` is bound to the server's own IP.

1. Launch a **persistent** Chromium context (`_launch_chromium`): **headful** when a
   display is present (`DISPLAY` set — the service runs under `xvfb-run`), else
   headless. Real/headful Chrome passes Cloudflare's "verify you are human" Turnstile
   that headless trips. Profile dir (`_chromium_profile_dir`, override
   `SCRAPESCAPE_CHROMIUM_PROFILE`) persists `cf_clearance` so later downloads skip the
   challenge. Sandbox **on**, `--disable-dev-shm-usage` (the real container fix); falls
   back to `--no-sandbox` only if the sandbox can't start.
2. Navigate, let Cloudflare settle, best-effort click the Turnstile checkbox
   (`_click_cloudflare_turnstile`, cross-origin iframe) + known play/age-gate selectors.
3. Intercept responses and classify media URLs (`_classify_media_url`): HLS/DASH
   **manifest** (`.m3u8`/`.mpd`) preferred, else progressive (`.mp4`/…).
4. Export the browser's cookies (`_write_netscape_cookies`) and hand the manifest
   URL **to yt-dlp** (`_download_m3u8_via_ytdlp`, `allow_browser_fallback=False`).
   yt-dlp does playlist parsing, relative-URL resolution, fragment completeness,
   atomic finalise and `.part` continuation — we do **not** hand-roll segments.
5. No media captured → `_diagnose_no_media` saves a screenshot to the temp dir and
   returns a specific reason (see below).

Failure results carry a `reason` code for logs/tests: `browser_unavailable`,
`browser_launch_failed`, `navigation_timeout`, `navigation_failed`,
`cloudflare_challenge`, `no_media`, `access_denied`, `expired_media`,
`download_interrupted`, `integrity_error`, `cancelled`, `browser_error`.

### Queue / resume

`DownloadManager._process_loop` pulls `queued` items, honours
`max_concurrent`/`max_per_site`, retries transient network errors with backoff
(`_fail_or_retry`). **Resume is a re-run, not a byte-resume**: `resume_all`/
`resume_one` just flip `paused → queued`; the worker re-runs `_do_download` from
the original page URL. True byte-level continuation only happens inside yt-dlp
(`continuedl`, `.part`). There is no separate "resume discovery" path — a fresh
download and a resumed one are identical.

**Threads vs tasks.** `_do_download` runs in `asyncio.to_thread`; cancelling the
wrapper task does NOT stop the thread. The thread's future is kept in
`DownloadManager._workers` (behind `asyncio.shield`), and threads stop
cooperatively when `_cancel_flag[url]` is set (yt-dlp progress hooks raise). A re-run
of the same download waits for any previous thread and clears the stale flag first.
`stop()` (app shutdown) marks in-flight rows `paused`, flags their threads, waits up to
30 s. `MusicManager.stop()` requeues interrupted tracks.

**Destinations.** Work happens in `<app>/downloads`; on success the file moves to
`dest_dir` (Location 1/2, per download) else `move_to_dir` (UI "Default destination")
else stays put. `_move_to_destination` never overwrites (`name (1).ext`); a failed move
leaves the file in place and sets `error_message` on the *completed* row.

## Deployment (production: host `mfvs`, Proxmox VM on Sirius)

- App dir `/srv/scrapescape`, venv `/srv/scrapescape/venv`, media on `/mnt/heat`
  (VirtioFS). Service `scrapescape.service`, user/group `deekaph`, Uvicorn `:8888`.
- Playwright Chromium must be installed **in the venv**:
  `/srv/scrapescape/venv/bin/playwright install chromium` (plus OS deps). This
  was the original "no Chromium executable" failure.
- **Headful under Xvfb (needed for Cloudflare Turnstile sites, e.g. spankbang).**
  Headless Chromium is detected and forced into the interactive "verify you are
  human" checkbox, which never passes on a server. `_launch_chromium` goes headful
  whenever `DISPLAY` is set. Run the service under **`xvfb-run`** via the committed
  launcher `scripts/run-xvfb.sh` — `xvfb-run` keeps Xvfb and Chromium in the same
  process tree so the X socket is always reachable (a *separate* `Xvfb` service fails
  with "Missing X server or $DISPLAY" because Chromium can't reach the other service's
  socket). The launch command lives in the script, in git — do NOT retype the uvicorn
  line into a drop-in, that is how a dropped `--port 8888` silently ran the app on
  :8000 → 502.

  ```bash
  sudo apt install -y xvfb xauth           # xauth is required; xvfb-run needs it
  # ExecStart → the committed launcher (short, stable — no port to mangle):
  printf '%s\n' '[Service]' 'ExecStart=' 'ExecStart=/srv/scrapescape/scripts/run-xvfb.sh' \
    | sudo tee /etc/systemd/system/scrapescape.service.d/zz-xvfb.conf
  # remove any earlier split-Xvfb / hand-edited attempts:
  sudo systemctl disable --now xvfb.service 2>/dev/null || true
  sudo rm -f /etc/systemd/system/xvfb.service \
             /etc/systemd/system/scrapescape.service.d/zz-display.conf \
             /etc/systemd/system/scrapescape.service.d/override.conf
  sudo systemctl daemon-reload && sudo systemctl restart scrapescape
  ```
  Verify: `systemctl show scrapescape -p ExecStart` points at `run-xvfb.sh`, the tree
  shows `xvfb-run → Xvfb → python …` (`systemctl status`), and a fallback download logs
  `Browser: launching headful (Xvfb) Chromium`. Persistent profile:
  `~deekaph/.cache/scrapescape/chromium` — delete to force a fresh challenge.
  NOTE: headful alone does NOT beat Turnstile here. mfvs egresses via a residential
  ISP (shared NAT with the user's laptop, which loads these sites fine), so IP
  reputation is not the wall — an automated Playwright/Chromium still trips Turnstile
  even headful. The working path is cookies from the user's own browser: see "Cloudflare
  Turnstile" under Outstanding.
- SQLite lives on a slow mount — `database.py` uses WAL + `timeout=30` +
  `synchronous=NORMAL`. Keep concurrency modest.

### Deploy a change

```bash
# on mfvs, as deekaph
cd /srv/scrapescape && git fetch && git checkout <branch> && git pull
/srv/scrapescape/venv/bin/pip install -r requirements.txt   # if deps changed
sudo systemctl restart scrapescape
journalctl -u scrapescape -f
```

### Rollback

```bash
cd /srv/scrapescape && git checkout main && git pull
sudo systemctl restart scrapescape
```

Partial downloads (`*.part`) are preserved across restarts; yt-dlp continues them.

## Debugging the browser fallback

- Watch logs: `journalctl -u scrapescape --since "1 hour ago" --no-pager`.
- "no media" failures drop a screenshot at `${TMPDIR:-/tmp}/scrapescape_headless_<hash>.png`
  — open it to see Cloudflare wall vs. a play button vs. a login.
- The error message now states the cause (Cloudflare challenge, needs login/play,
  nav timeout, etc.). You should not need to read source to know why it failed.
- Secrets: never logged. We log a cookie **count**, never cookie values; never the
  (possibly signed) captured media URL — only its extension.

## Confirmed findings (2026-12, `fix/browser-fallback-reliability`)

Diagnosed by reading the code; the specific failing production site could **not**
be reproduced from the dev box (no prod access, no journal, dev DB empty).

- The old browser fallback fetched HLS segments with a **cookieless urllib** —
  throwing away the Cloudflare cookies the browser just earned, so segments 403'd
  on exactly the sites the browser was launched for. **This is the most likely
  cause of the reported "no video stream" on resume.** Fixed by handing the
  manifest + browser cookies to yt-dlp.
- Other real defects fixed: `.m3u8`/`.ts` substring matching (now path-extension
  classification), master-vs-media playlist confusion and string-concat relative
  URLs (now yt-dlp's job), **duplicate segments** (captured from the playlist body
  *and* each `.ts` response), `wb` truncation of partials, silently-skipped
  segments, 10 KB "success" threshold, unused `m3u8_url` arg (now the seed URL for
  the redirect path), `--no-sandbox` under an unprivileged user, swallowed
  exceptions, `browser.close()` not in a `finally`.

## Outstanding / site-specific limitations

- Cloudflare Turnstile: headful-under-Xvfb + the persistent profile is best-effort.
  Headful usually makes Turnstile invisible/auto-pass; if a site still demands the
  interactive checkbox and `_click_cloudflare_turnstile` can't solve it, it reports
  `cloudflare_challenge`.
  **Live finding (2026-12-26, mfvs): spankbang AND missav still `cloudflare_challenge`
  with the fallback confirmed launching `headful (Xvfb)`.** The earlier "flagged
  datacenter IP" theory is WRONG: mfvs egresses via residential Telus, shared NAT with
  the user's laptop (Brave on Debian) which loads these sites fine. Same IP — so the
  wall is the **automated-browser fingerprint** (Playwright drives Chromium with
  `navigator.webdriver` + CDP; Turnstile is built to catch exactly that). Chasing it
  with stealth patches is an arms race, and shades into evading bot-detection — don't.
  **Working path = use the user's own browser session (cookies.txt), two ways:**
  1. In the browser that already loads the site (same egress IP), open the video page
     so `cf_clearance` is set, then export `cookies.txt` (a "Get cookies.txt" extension,
     "all sites" — third-party CDN cookies matter, see missav below). Upload via the UI.
  2. `_USER_AGENT` MUST equal that browser's UA (`cf_clearance` is UA-bound). It defaults
     to the user's Brave-on-Debian UA; override `SCRAPESCAPE_USER_AGENT` after a browser
     update. A mismatch 403s every CF site despite a valid cookie.
  3. The **primary** yt-dlp path (curl_cffi impersonate = real Chrome TLS/JA3, + matching
     UA + same-IP cf_clearance) then clears Cloudflare without any browser — confirmed
     live for the missav *page*. Where the stream URL is in/derivable from the HTML, this
     is the whole fix.
  4. Where the stream URL is only built by the player's JS (missav, below), the **browser
     fallback** now injects cookies.txt (`_load_cookies_for_browser` → `context.add_cookies`
     before `goto`) so Turnstile never runs, lets the real player fetch the stream, and
     intercepts that exact request + the browser's cookies for yt-dlp.
- **missav (2026-12-27): stream is JS-built, not in the HTML.** The page carries a video
  UUID (visible in the `surrit.com/<uuid>/seek/_N.jpg` preview-thumbnail paths — the other
  page UUIDs are unrelated). The HLS lives on `surrit.com`, itself Cloudflare-fronted and
  an S3/R2 bucket (403 `AccessDenied` + `content-type: application/xml`, which it also
  returns for a *missing* object). Confirmed: `seek/_0.jpg` is public (200 with UA+Referer),
  but `<uuid>/playlist.m3u8` (and video/master/index, all 3 UUIDs) 403s even with
  Referer=`https://missav.ws/`, `Origin`, and the `__cf_bm` cookie. So the real manifest
  path/token is generated by the player JS and can't be reconstructed offline → the
  cookie-injecting browser fallback is the only path. surrit sets `__cf_bm`, NOT a
  `cf_clearance`, so it must be cleared per-session by the browser, not reused.
- If a site binds its stream to more than cookies (per-request signed headers, or
  a manifest URL only valid from the page's JS context), yt-dlp may still 403 even
  with the browser cookies. That is a genuine site limitation, now reported as
  `access_denied` / `expired_media` rather than a generic failure.
- Play/age-gate clicking uses a fixed selector list; a site with a different play
  control won't auto-start. Add its selector in `_download_via_browser`.
- DASH (`.mpd`) is detected and passed to yt-dlp but hasn't been verified against a
  live DASH site.
- Cancellation of an in-flight yt-dlp download is cooperative (checked in the
  progress hook via `_cancel_flag`), not a hard kill — same as the primary path.

## Tests

No pytest in the venv. Offline self-checks, run directly:

```bash
.venv/bin/python -m app.downloader            # in-module _demo* checks
.venv/bin/python tests/test_browser_fallback.py
.venv/bin/python tests/test_lifecycle.py      # shutdown, exit status, destinations
```

## Conventions

- `cookies.txt` / `bookmarks.txt` are secrets: git-ignored, never logged. Tests use
  `$SCRAPESCAPE_COOKIES_FILE`, never a file in the repo.
- Remote: `github.com/deekaph/scrapescape`. Work on feature branches; PRs are small
  and issue-scoped.

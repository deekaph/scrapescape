# Deploying ScrapeScape

ScrapeScape is a single-process, single-user app: one Uvicorn process serves the
UI, REST API and WebSocket, and runs both download queues. There is **no
authentication**, so only expose it on a trusted network or behind a proxy that
adds auth.

All paths below are **examples from the reference deployment** (Debian 13,
Python 3.13, host `mfvs`), not app defaults. Substitute your own.

| What | Example | Configured by |
|---|---|---|
| Application checkout | `/srv/scrapescape` | where you clone |
| Virtualenv | `/srv/scrapescape/venv` | `python3 -m venv` |
| Working (in-progress) downloads | `/srv/scrapescape/downloads` → symlink to `/mnt/heat/scrapescape-working` | fixed at `<app>/downloads`; relocate with a symlink |
| Completed videos | `/mnt/heat/imports` | UI → **Default destination** |
| Music library | `/mnt/heat/music` | UI → Music tab → base folder (empty = `<app>/music`) |
| Database | `/srv/scrapescape/scrapescape.db` (+ `-wal`, `-shm`) | fixed at `<app>/` |
| Cookies | `/srv/scrapescape/cookies.txt` | or `$SCRAPESCAPE_COOKIES_FILE` |
| Chromium profile (`cf_clearance`) | `~deekaph/.cache/scrapescape/chromium` | `$SCRAPESCAPE_CHROMIUM_PROFILE` |
| Listen address | `0.0.0.0:8888` | `$SCRAPESCAPE_HOST` / `$SCRAPESCAPE_PORT` |
| Reverse proxy | Caddy, internal TLS | see below |

## 1. System packages

```bash
sudo apt install -y python3 python3-venv ffmpeg xvfb xauth git
# optional, for magnet:/.torrent downloads
sudo apt install -y aria2
```

`ffmpeg` is required (stream merging, audio extraction). `xvfb` + `xauth` are
needed for the headful Chromium fallback (Cloudflare sites).

## 2. Application + virtualenv

```bash
sudo mkdir -p /srv/scrapescape && sudo chown deekaph: /srv/scrapescape
# as deekaph:
git clone https://github.com/deekaph/scrapescape /srv/scrapescape
cd /srv/scrapescape
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/playwright install chromium            # browser, into the service user's cache
sudo venv/bin/playwright install-deps chromium  # its OS libraries (root)
```

`requirements.txt` is the complete Python dependency list; a clean install from
it must work. (`mutagen` embeds music thumbnails/tags; `python-multipart` is
required by the cookies upload endpoint.)

## 3. Persistent storage

Everything stateful lives outside git and survives redeploys:

- **Database** — `scrapescape.db` in the app dir, the source of truth for history
  and dedup. Back it up with the app stopped (or `sqlite3 scrapescape.db ".backup x.db"`).
  Schema migrations are additive and run on startup; old DBs keep working.
- **Working folder** — `<app>/downloads` holds in-progress files (`*.part`,
  `*.ytdl`). Keep it on the same filesystem as the Default destination when you
  can: the final move is then an instant rename, not a copy. To put it on big
  storage, symlink it:
  ```bash
  mkdir -p /mnt/heat/scrapescape-working
  ln -sfn /mnt/heat/scrapescape-working /srv/scrapescape/downloads
  ```
- **Completed files** go to the **Default destination** set in the UI (stored
  as the `move_to_dir` setting). *Location 1 / Location 2* are explicit per-download
  overrides (the `→ Loc` buttons). If no destination applies, files stay in the
  working folder. If a move fails (destination unmounted, permissions), the file
  stays in the working folder and the completed row shows the reason. Existing
  files are never overwritten: a clash is saved as `name (1).ext`.
- The service user (`deekaph`) needs write access to all of the above.

## 4. systemd service

`/etc/systemd/system/scrapescape.service`:

```ini
[Unit]
Description=ScrapeScape downloader
After=network-online.target remote-fs.target
Wants=network-online.target
# If media lives on a mount, wait for it, e.g.:
# RequiresMountsFor=/mnt/heat

[Service]
Type=exec
User=deekaph
Group=deekaph
WorkingDirectory=/srv/scrapescape
Environment=SCRAPESCAPE_HOST=0.0.0.0
Environment=SCRAPESCAPE_PORT=8888
# Headful Chromium under Xvfb (needed for Cloudflare Turnstile sites).
# Without Xvfb use: ExecStart=/srv/scrapescape/venv/bin/python scrapescape.py
ExecStart=/srv/scrapescape/scripts/run-xvfb.sh
Restart=on-failure
RestartSec=5
# Shutdown waits up to ~30 s for in-flight download threads, then exits.
TimeoutStopSec=90
KillMode=control-group

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now scrapescape
```

Why it is set up this way:

- **One process, no reloader.** `scrapescape.py` runs Uvicorn without `--reload`
  or extra workers. A reload supervisor stays alive when its worker crashes, so
  systemd showed "active" with nothing listening. Don't add `--reload` in production.
- **Startup failures are fatal.** `lifespan="on"`: if startup fails (DB, imports,
  etc.) Uvicorn exits with status 3. `xvfb-run` passes the status through, so
  systemd marks the unit failed and `Restart=on-failure` applies.
- **Graceful stop.** On SIGTERM Uvicorn runs the app shutdown: the queues stop
  taking work, in-flight video downloads are marked `paused` and their threads
  told to stop, interrupted music tracks go back to `queued`, and partial files
  are kept. On the next start, paused downloads re-run from the original URL and
  yt-dlp continues the `.part` file. Uvicorn exits with SIGTERM, which systemd
  counts as a clean stop.
- `KillMode=control-group` (the default) makes SIGTERM reach the Python process
  even though `xvfb-run` is the main PID.

Verify:

```bash
systemctl status scrapescape          # tree: xvfb-run → Xvfb + python scrapescape.py
ss -ltnp | grep 8888                  # something is actually listening
journalctl -u scrapescape -f          # "ScrapeScape started"; on stop: "ScrapeScape shut down"
```

## 5. Reverse proxy (Caddy, internal TLS)

The UI builds its WebSocket URL from the page (`wss:` under HTTPS) and uses only
relative paths, so it works behind a proxy on any hostname, at the root path.
Caddy proxies WebSockets with no extra config:

```caddyfile
scrapescape.lan {
    tls internal
    reverse_proxy 127.0.0.1:8888
    # (or the VM's address if Caddy runs on another host)
}
```

- Serve it at the site root. A sub-path (`/scrapescape/`) is **not** supported:
  the frontend uses absolute `/api`, `/static` and `/ws` paths.
- If Caddy runs on the same host, set `SCRAPESCAPE_HOST=127.0.0.1` so the
  unauthenticated port isn't reachable from the LAN directly.
- Clients must trust Caddy's internal CA (`caddy trust`, or import its root cert).
- The browser extension POSTs to the address you configure in it. Point it at
  the proxied HTTPS URL.

## 6. Updating / rollback

```bash
cd /srv/scrapescape && git fetch && git checkout <branch-or-main> && git pull
venv/bin/pip install -r requirements.txt
sudo systemctl restart scrapescape
```

Restarting is safe mid-download: active items come back as `paused`, and their
partial files are preserved.

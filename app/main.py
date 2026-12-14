import asyncio
import collections
import os
import logging

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, UploadFile, File, Request, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import database as db
from .downloader import DownloadManager, check_playlist, COOKIES_FILE, valid_cookies_file
from .music import MusicManager, extract_artist_discography, extract_mix_playlist
from .bookmarks import parse_chrome_bookmarks, get_domain_summary, filter_bookmarks

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(message)s")
logger = logging.getLogger("scrapescape")

# --- Log capture ---
# Ring buffer of recent log lines, broadcast to UI via WebSocket
log_buffer: collections.deque[str] = collections.deque(maxlen=500)
_ws_manager_ref = None  # set after ConnectionManager is created
_event_loop = None  # set on startup


class WebSocketLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            log_buffer.append(msg)
            if _ws_manager_ref and _event_loop and _event_loop.is_running():
                _event_loop.call_soon_threadsafe(
                    lambda m=msg: _event_loop.create_task(
                        _ws_manager_ref.broadcast({"type": "log", "message": m})
                    ),
                )
        except Exception:
            pass


ws_log_handler = WebSocketLogHandler()
ws_log_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%H:%M:%S"))

# Attach to root logger + specific loggers that might not propagate
logging.getLogger().addHandler(ws_log_handler)
for _logger_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
    logging.getLogger(_logger_name).addHandler(ws_log_handler)

app = FastAPI(title="ScrapeScape")

# --- WebSocket connection manager ---

class ConnectionManager:
    def __init__(self):
        self.connections: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.connections.append(ws)

    def disconnect(self, ws: WebSocket):
        self.connections.remove(ws)

    async def broadcast(self, message: dict):
        dead = []
        for conn in self.connections:
            try:
                await conn.send_json(message)
            except Exception:
                dead.append(conn)
        for conn in dead:
            if conn in self.connections:
                self.connections.remove(conn)


ws_manager = ConnectionManager()
_ws_manager_ref = ws_manager
dl_manager: DownloadManager | None = None
music_manager: MusicManager | None = None


# --- App lifecycle ---

async def _janitor_loop():
    """Periodic cleanup: auto-clear old completed downloads to keep the UI lean."""
    while True:
        await asyncio.sleep(60)
        try:
            cleared = db.auto_clear_completed(keep=50)
            music_cleared = db.music_auto_clear_completed(keep=50)
            if cleared or music_cleared:
                logger.info(f"Janitor: auto-cleared {cleared} video, {music_cleared} music completed downloads")
                await ws_manager.broadcast({"type": "queue_update"})
                await ws_manager.broadcast({"type": "music_queue_update"})
        except Exception as e:
            logger.error(f"Janitor error: {e}")


@app.on_event("startup")
async def startup():
    global dl_manager, music_manager, _event_loop
    _event_loop = asyncio.get_running_loop()
    db.init_db()
    dl_manager = DownloadManager(ws_manager.broadcast)
    await dl_manager.start()
    music_manager = MusicManager(ws_manager.broadcast)
    await music_manager.start()
    global _janitor_task
    _janitor_task = asyncio.create_task(_janitor_loop())  # keep a ref: bare tasks can be GC'd
    logger.info("ScrapeScape started")


_janitor_task: asyncio.Task | None = None


@app.on_event("shutdown")
async def shutdown():
    if _janitor_task:
        _janitor_task.cancel()
        await asyncio.gather(_janitor_task, return_exceptions=True)
    # Both managers wind down their threads in parallel — one shared stop budget,
    # well inside systemd's default TimeoutStopSec=90.
    results = await asyncio.gather(
        *(m.stop() for m in (dl_manager, music_manager) if m),
        return_exceptions=True,  # one manager failing must not skip the other's stop
    )
    for r in results:
        if isinstance(r, BaseException):
            logger.error("Shutdown error: %r", r)
    logger.info("ScrapeScape shut down")


# --- Static files ---

static_dir = os.path.join(os.path.dirname(__file__), "static")
app.mount("/static", StaticFiles(directory=static_dir), name="static")


@app.get("/")
async def index():
    return FileResponse(os.path.join(static_dir, "index.html"))


@app.get("/api/logs")
async def get_logs():
    return {"logs": list(log_buffer)}


# --- WebSocket ---

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws_manager.connect(ws)
    try:
        while True:
            await ws.receive_text()  # keep alive
    except WebSocketDisconnect:
        ws_manager.disconnect(ws)


# --- Request models ---

class AddUrlRequest(BaseModel):
    url: str
    location: int = 0  # 0 = default ./downloads, 1 or 2 = configured location dir

class ConcurrencyRequest(BaseModel):
    max: int

class PerSiteRequest(BaseModel):
    max: int

class ImportConfirmRequest(BaseModel):
    urls: list[str]

class QueueSubmitRequest(BaseModel):
    urls: list[str]
    source: str = "browser-extension"

class RenameRequest(BaseModel):
    title: str

class MoveToRequest(BaseModel):
    directory: str

class LocationRequest(BaseModel):
    slot: int  # 1 or 2
    directory: str

class OwnFolderRequest(BaseModel):
    enabled: bool

class CancelRequest(BaseModel):
    delete_partial: bool = False

class QueueAllRequest(BaseModel):
    min_duration: int = 0  # minimum duration in seconds

class ReleaseRequest(BaseModel):
    count: int = 0  # 0 means release all

class StartNowRequest(BaseModel):
    location: int = 0  # 0 = keep default, 1 or 2 = route to that Location dir

class MusicAddRequest(BaseModel):
    url: str
    artist: str = ""
    album: str = ""
    track_number: int = 0
    title: str = ""
    one_hit_wonder: bool = False

class MusicSettingsRequest(BaseModel):
    music_base_dir: str = ""
    audio_format: str = "mp3"
    max_concurrent: int = 3

class ArtistQueueRequest(BaseModel):
    urls: list[str]



# --- Download API routes ---

@app.get("/api/downloads")
async def get_downloads():
    return db.get_all()


@app.get("/api/downloads/{status}")
async def get_downloads_by_status(status: str):
    if status not in ("queued", "downloading", "completed", "failed", "pending", "paused"):
        return {"error": "Invalid status"}
    return db.get_by_status(status)


@app.post("/api/add")
async def add_url(req: AddUrlRequest):
    url = req.url.strip()
    if not url:
        return {"error": "URL is required"}

    # Check if this is a playlist — if so, extract and send to playlists panel
    loop = asyncio.get_event_loop()
    try:
        pl_result = await loop.run_in_executor(None, check_playlist, url)
    except Exception:
        pl_result = None

    if pl_result and pl_result.get("is_playlist"):
        entries = pl_result.get("entries", [])
        title = pl_result.get("title", "")
        db.add_playlist(url, title, entries)
        await ws_manager.broadcast({"type": "playlist_update"})
        return {
            "added": False,
            "is_playlist": True,
            "title": title,
            "entry_count": len(entries),
        }

    dest_dir = ""
    if req.location in (1, 2):
        dest_dir = db.get_setting(f"location_{req.location}_dir") or ""
    result = db.add_url(url, status="queued", dest_dir=dest_dir)
    if result["added"] and dl_manager:
        dl_manager.notify_queue()
    await ws_manager.broadcast({"type": "queue_update"})
    return result


@app.post("/api/queue")
async def queue_submit(req: QueueSubmitRequest, request: Request):
    """Batch URL submission for the browser extension. Reuses the existing bulk
    dedup/insert path. Non-web URLs are filtered server-side.

    Security: requires the static X-Scrapescape-Extension header. A web page can't
    set a custom header on a cross-origin request without a preflight that this
    server never answers, so arbitrary sites can't reach this endpoint; the
    extension (privileged host access) sets it freely. Keeps the local no-auth model.
    """
    if request.headers.get("x-scrapescape-extension") != "1":
        raise HTTPException(status_code=403, detail="Extension header required")

    seen = set()
    web_urls: list[str] = []
    invalid = 0
    for u in req.urls:
        u = (u or "").strip()
        if u.lower().startswith(("http://", "https://")):
            if u not in seen:
                seen.add(u)
                web_urls.append(u)
        else:
            invalid += 1

    result = {"added": 0, "skipped": 0}
    if web_urls:
        result = db.add_urls_bulk(web_urls, source=req.source or "browser-extension", status="queued")
        if result["added"] > 0 and dl_manager:
            dl_manager.notify_queue()
        await ws_manager.broadcast({"type": "queue_update"})

    return {
        "added": result["added"],
        "already_queued": result["skipped"],
        "invalid": invalid,
        "total_received": len(req.urls),
    }


@app.post("/api/import-bookmarks")
async def import_bookmarks_preview():
    bookmarks_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "bookmarks.txt"
    )
    if not os.path.exists(bookmarks_path):
        return {"error": "bookmarks.txt not found"}

    try:
        bookmarks = parse_chrome_bookmarks(bookmarks_path)
    except ValueError as e:
        return {"error": str(e)}

    summary = get_domain_summary(bookmarks)

    domain_counts = {domain: len(urls) for domain, urls in summary.items()}
    return {
        "total": len(bookmarks),
        "domains": domain_counts,
    }


@app.post("/api/import-bookmarks/confirm")
async def import_bookmarks_confirm(req: ImportConfirmRequest):
    if req.urls:
        result = db.add_urls_bulk(req.urls)
    else:
        result = {"added": 0, "skipped": 0}
    if result["added"] > 0 and dl_manager:
        dl_manager.notify_queue()
    await ws_manager.broadcast({"type": "queue_update"})
    return result


@app.post("/api/import-bookmarks/filter")
async def import_bookmarks_filter(req: ImportConfirmRequest):
    """Get filtered bookmark URLs by domain list. req.urls contains domain names."""
    bookmarks_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "bookmarks.txt"
    )
    bookmarks = parse_chrome_bookmarks(bookmarks_path)
    filtered = filter_bookmarks(bookmarks, req.urls)
    return {"urls": [b["url"] for b in filtered], "count": len(filtered)}


@app.post("/api/concurrency")
async def set_concurrency(req: ConcurrencyRequest):
    if dl_manager:
        dl_manager.set_concurrency(req.max)
    return {"max": dl_manager.max_concurrent if dl_manager else req.max}


@app.post("/api/per-site")
async def set_per_site(req: PerSiteRequest):
    if dl_manager:
        dl_manager.set_per_site(req.max)
    return {"max": dl_manager.max_per_site if dl_manager else req.max}


@app.post("/api/retry/{download_id}")
async def retry_download(download_id: int):
    db.reset_to_queued(download_id)
    if dl_manager:
        dl_manager.notify_queue()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True}


@app.delete("/api/queue/{download_id}")
async def delete_from_queue(download_id: int):
    db.delete_download(download_id)
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True}


@app.post("/api/start-now/{download_id}")
async def start_now(download_id: int, req: StartNowRequest = StartNowRequest()):
    if dl_manager:
        await dl_manager.start_now(download_id, location=req.location)
    return {"ok": True}


@app.post("/api/rename/{download_id}")
async def rename_download(download_id: int, req: RenameRequest):
    title = req.title.strip()
    if not title:
        return {"error": "Title is required"}
    db.update_status(download_id, "downloading", title=title)
    return {"ok": True}


@app.post("/api/clear-completed")
async def clear_completed():
    count = db.clear_completed()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True, "cleared": count}


@app.post("/api/clear-failed")
async def clear_failed():
    count = db.clear_failed()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True, "cleared": count}


@app.post("/api/retry-all-failed")
async def retry_all_failed():
    count = db.retry_all_failed()
    if count > 0 and dl_manager:
        dl_manager.notify_queue()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True, "retried": count}


@app.get("/api/pending-count")
async def pending_count():
    return {"count": db.get_pending_count()}


@app.post("/api/release")
async def release_downloads(req: ReleaseRequest):
    if req.count <= 0:
        released = db.release_all()
    else:
        released = db.release_next(req.count)
    if released > 0 and dl_manager:
        dl_manager.notify_queue()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True, "released": released}


@app.post("/api/hold-queue")
async def hold_queue():
    """Move all queued items back to pending."""
    with db.get_db() as conn:
        cursor = conn.execute(
            "UPDATE downloads SET status = 'pending' WHERE status = 'queued'"
        )
        count = cursor.rowcount
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True, "held": count}


@app.get("/api/downloads-folder-count")
async def downloads_folder_count():
    """Count files in the downloads folder for reference."""
    download_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "downloads")
    if not os.path.isdir(download_dir):
        return {"count": 0}
    count = 0
    for root, dirs, files in os.walk(download_dir):
        for f in files:
            if not f.endswith((".part", ".ytdl", ".temp")):
                count += 1
    return {"count": count}


@app.post("/api/start")
async def start_downloads():
    if dl_manager:
        await dl_manager.start()
    return {"ok": True}


@app.post("/api/pause")
async def pause_downloads():
    if dl_manager:
        await dl_manager.pause()
    await ws_manager.broadcast({"type": "queue_update"})
    return {"ok": True}


@app.post("/api/pause/{download_id}")
async def pause_one_download(download_id: int):
    if dl_manager:
        await dl_manager.pause_one(download_id)
    return {"ok": True}


@app.post("/api/resume-all")
async def resume_all():
    if dl_manager:
        await dl_manager.resume_all()
    return {"ok": True}


@app.post("/api/resume/{download_id}")
async def resume_one(download_id: int):
    if dl_manager:
        await dl_manager.resume_one(download_id)
    return {"ok": True}


@app.post("/api/cancel-all")
async def cancel_all(req: CancelRequest):
    if dl_manager:
        await dl_manager.cancel_all(delete_partial=req.delete_partial)
    return {"ok": True}


@app.post("/api/cancel/{download_id}")
async def cancel_one(download_id: int, req: CancelRequest):
    if dl_manager:
        await dl_manager.cancel_one(download_id, delete_partial=req.delete_partial)
    return {"ok": True}


# --- Playlist API routes ---

@app.get("/api/playlists")
async def get_playlists():
    return db.get_playlists()


@app.delete("/api/playlists/{playlist_id}")
async def delete_playlist(playlist_id: int):
    db.delete_playlist(playlist_id)
    await ws_manager.broadcast({"type": "playlist_update"})
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/own-folder")
async def set_playlist_own_folder(playlist_id: int, req: OwnFolderRequest):
    db.set_playlist_own_folder(playlist_id, req.enabled)
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/queue-all")
async def queue_all_playlist(playlist_id: int, req: QueueAllRequest = QueueAllRequest()):
    """Queue videos in a playlist for download, optionally filtered by minimum duration."""
    pl = db.get_playlist_by_id(playlist_id)
    if not pl:
        return {"error": "Playlist not found"}
    entries = pl["entries"]
    if req.min_duration > 0:
        entries = [e for e in entries if (e.get("duration") or 0) >= req.min_duration]
    urls = [e["url"] for e in entries if e.get("url")]
    subfolder = ""
    if pl.get("own_folder") and pl.get("title"):
        subfolder = "".join(c if c.isalnum() or c in " _-" else "_" for c in pl["title"]).strip()
    result = db.add_urls_bulk(urls, subfolder=subfolder)
    if result["added"] > 0 and dl_manager:
        dl_manager.notify_queue()
    # Remove playlist from list after queueing
    db.delete_playlist(playlist_id)
    await ws_manager.broadcast({"type": "queue_update"})
    await ws_manager.broadcast({"type": "playlist_update"})
    return {**result, "filtered": len(urls), "total": len(pl["entries"])}


# --- Settings API routes ---

@app.get("/api/settings")
async def get_settings():
    return {
        "move_to_dir": db.get_setting("move_to_dir"),
        "location_1_dir": db.get_setting("location_1_dir") or "",
        "location_2_dir": db.get_setting("location_2_dir") or "",
        "max_concurrent": int(db.get_setting("max_concurrent") or 3),
        "max_per_site": int(db.get_setting("max_per_site") or 2),
    }


@app.post("/api/settings/move-to")
async def set_move_to(req: MoveToRequest):
    directory = req.directory.strip()
    if directory and not os.path.isdir(directory):
        return {"error": f"Directory does not exist: {directory}"}
    db.set_setting("move_to_dir", directory)
    return {"ok": True, "move_to_dir": directory}


@app.post("/api/settings/location")
async def set_location(req: LocationRequest):
    if req.slot not in (1, 2):
        return {"error": "slot must be 1 or 2"}
    directory = req.directory.strip()
    if directory and not os.path.isdir(directory):
        return {"error": f"Directory does not exist: {directory}"}
    db.set_setting(f"location_{req.slot}_dir", directory)
    return {"ok": True, "slot": req.slot, "directory": directory}


@app.get("/api/disk-usage")
async def disk_usage():
    """Return disk usage for the downloads directory or move-to directory."""
    import shutil
    target = db.get_setting("move_to_dir")
    if not target or not os.path.isdir(target):
        target = os.path.join(os.path.dirname(os.path.dirname(__file__)), "downloads")
        os.makedirs(target, exist_ok=True)
    try:
        usage = shutil.disk_usage(target)
        pct = (usage.used / usage.total) * 100
        return {
            "total_gb": round(usage.total / (1024**3), 1),
            "used_gb": round(usage.used / (1024**3), 1),
            "free_gb": round(usage.free / (1024**3), 1),
            "percent": round(pct, 1),
            "path": target,
        }
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/stats")
async def system_stats():
    """CPU / memory / disk pressure so the UI can show when the box is overrun.
    Stdlib only (load average + /proc/meminfo + shutil.disk_usage); degrades on non-Linux."""
    import shutil
    stats = {"cpu_percent": None, "mem_percent": None, "disk_percent": None,
             "mem_used_gb": None, "mem_total_gb": None, "disk_free_gb": None}
    # CPU: 1-min load average normalized by core count (can exceed 100% = overloaded)
    try:
        cores = os.cpu_count() or 1
        stats["cpu_percent"] = round(os.getloadavg()[0] / cores * 100)
    except (OSError, AttributeError):
        pass
    # Memory: parse /proc/meminfo (Linux)
    try:
        info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                info[k] = int(v.strip().split()[0]) * 1024  # kB -> bytes
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        if total:
            stats["mem_percent"] = round((total - avail) / total * 100)
            stats["mem_used_gb"] = round((total - avail) / (1024**3), 1)
            stats["mem_total_gb"] = round(total / (1024**3), 1)
    except (OSError, ValueError):
        pass
    # Disk: usage of the move-to target, else ./downloads
    try:
        target = db.get_setting("move_to_dir")
        if not target or not os.path.isdir(target):
            target = os.path.join(os.path.dirname(os.path.dirname(__file__)), "downloads")
        usage = shutil.disk_usage(target)
        stats["disk_percent"] = round(usage.used / usage.total * 100)
        stats["disk_free_gb"] = round(usage.free / (1024**3), 1)
    except OSError:
        pass
    return stats


@app.get("/api/browse-dirs")
async def browse_dirs(path: str = ""):
    """Browse directories for folder picker. Returns subdirectories at the given path."""
    if not path:
        # On Windows, list drive letters; on Linux, start at /
        if os.name == "nt":
            import string
            drives = []
            for letter in string.ascii_uppercase:
                drive = f"{letter}:\\"
                if os.path.isdir(drive):
                    drives.append({"name": f"{letter}:", "path": drive})
            return {"parent": "", "current": "", "dirs": drives}
        else:
            path = "/"

    path = os.path.abspath(path)
    if not os.path.isdir(path):
        return {"error": "Not a valid directory", "parent": "", "current": path, "dirs": []}

    parent = os.path.dirname(path)
    if parent == path:
        parent = ""

    dirs = []
    try:
        for entry in sorted(os.scandir(path), key=lambda e: e.name.lower()):
            if entry.is_dir() and not entry.name.startswith("."):
                dirs.append({"name": entry.name, "path": entry.path})
    except PermissionError:
        pass

    return {"parent": parent, "current": path, "dirs": dirs}


@app.post("/api/upload-cookies")
async def upload_cookies(file: UploadFile = File(...)):
    """Replace the cookies file with an uploaded one, but only if it's a valid
    Netscape cookies.txt — a bad upload must not clobber working cookies."""
    try:
        content = await file.read()
        # Write to a temp file and validate before replacing, so an invalid upload
        # leaves the existing cookies untouched.
        tmp = COOKIES_FILE + ".tmp"
        with open(tmp, "wb") as f:
            f.write(content)
        if not valid_cookies_file(tmp):
            os.remove(tmp)
            return {"error": "Not a valid Netscape cookies.txt — existing cookies left unchanged"}
        os.replace(tmp, COOKIES_FILE)
        lines = sum(
            1 for l in content.decode("utf-8", errors="replace").splitlines()
            if l.strip() and (not l.startswith("#") or l.startswith("#HttpOnly_"))
        )
        logger.info("cookies.txt replaced (%d bytes, %d cookie lines)", len(content), lines)
        return {"ok": True, "size": len(content), "lines": lines}
    except Exception as e:
        return {"error": f"Failed to save cookies: {e}"}


@app.get("/api/cookies-status")
async def cookies_status():
    """Check if the cookies file exists, its basic info, and whether it's valid."""
    if os.path.isfile(COOKIES_FILE):
        size = os.path.getsize(COOKIES_FILE)
        mtime = os.path.getmtime(COOKIES_FILE)
        from datetime import datetime
        modified = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")
        return {"exists": True, "size": size, "modified": modified, "valid": valid_cookies_file(COOKIES_FILE)}
    return {"exists": False}


# --- Music API routes ---

@app.get("/api/music/downloads")
async def get_music_downloads():
    return db.music_get_all()


@app.post("/api/music/add")
async def add_music_url(req: MusicAddRequest):
    url = req.url.strip()
    if not url:
        return {"error": "URL is required"}
    audio_format = db.get_setting("music_audio_format") or "mp3"
    result = db.music_add_url(
        url, artist=req.artist, album=req.album,
        track_number=req.track_number, title=req.title,
        audio_format=audio_format, one_hit_wonder=req.one_hit_wonder,
    )
    if result["added"] and music_manager:
        music_manager.notify_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return result


@app.post("/api/music/retry/{download_id}")
async def retry_music_download(download_id: int):
    db.music_reset_to_queued(download_id)
    if music_manager:
        music_manager.notify_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True}


@app.delete("/api/music/{download_id}")
async def delete_music_download(download_id: int):
    db.music_delete(download_id)
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True}


@app.post("/api/music/cancel/{download_id}")
async def cancel_music_download(download_id: int):
    if music_manager:
        await music_manager.cancel_one(download_id)
    return {"ok": True}


@app.post("/api/music/clear-completed")
async def clear_music_completed():
    count = db.music_clear_completed()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True, "cleared": count}


@app.post("/api/music/pause")
async def pause_music():
    if music_manager:
        await music_manager.pause()
    return {"ok": True}


@app.post("/api/music/resume")
async def resume_music():
    if music_manager:
        await music_manager.resume()
    return {"ok": True}


@app.post("/api/music/clear-queue")
async def clear_music_queue():
    count = db.music_clear_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True, "cleared": count}


@app.post("/api/music/clear-failed")
async def clear_music_failed():
    count = db.music_clear_failed()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True, "cleared": count}


@app.post("/api/music/retry-all-failed")
async def retry_all_music_failed():
    count = db.music_retry_all_failed()
    if count > 0 and music_manager:
        music_manager.notify_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True, "retried": count}


@app.get("/api/music/settings")
async def get_music_settings():
    return {
        "music_base_dir": db.get_setting("music_base_dir"),
        "audio_format": db.get_setting("music_audio_format") or "mp3",
        "max_concurrent": int(db.get_setting("music_concurrent") or 3),
    }


@app.post("/api/music/settings")
async def set_music_settings(req: MusicSettingsRequest):
    if req.music_base_dir and not os.path.isdir(req.music_base_dir):
        return {"error": f"Directory does not exist: {req.music_base_dir}"}
    db.set_setting("music_base_dir", req.music_base_dir)
    if req.audio_format in ("mp3", "opus", "m4a", "flac", "wav"):
        db.set_setting("music_audio_format", req.audio_format)
    if music_manager:
        music_manager.set_concurrency(req.max_concurrent)
    return {"ok": True}



# --- Music Artist API routes ---

@app.post("/api/music/artist-extract")
async def extract_artist(req: AddUrlRequest):
    """Extract discography from a YouTube Music artist page."""
    url = req.url.strip()
    if not url:
        return {"error": "URL is required"}
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, extract_artist_discography, url)
        # Save to DB
        artist = db.music_artist_save(result["url"], result["name"], result["releases"])
        await ws_manager.broadcast({"type": "music_artist_update"})
        return artist
    except Exception as e:
        logger.error(f"Artist extraction failed: {e}")
        return {"error": str(e)}


@app.get("/api/music/artists")
async def get_music_artists():
    return db.music_artist_get_all()


@app.delete("/api/music/artists/{artist_id}")
async def delete_music_artist(artist_id: int):
    db.music_artist_delete(artist_id)
    await ws_manager.broadcast({"type": "music_artist_update"})
    return {"ok": True}


@app.post("/api/music/artists/{artist_id}/queue")
async def queue_artist_releases(artist_id: int, req: ArtistQueueRequest):
    """Queue selected album/release URLs from an artist for download."""
    # Look up artist name to pass as album_artist for directory placement
    artists = db.music_artist_get_all()
    artist_record = next((a for a in artists if a["id"] == artist_id), None)
    artist_name = artist_record["name"] if artist_record else ""

    added = 0
    skipped = 0
    audio_format = db.get_setting("music_audio_format") or "mp3"
    for url in req.urls:
        result = db.music_add_url(url, artist=artist_name, audio_format=audio_format)
        if result["added"]:
            added += 1
        else:
            skipped += 1
    if added > 0 and music_manager:
        music_manager.notify_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    return {"ok": True, "added": added, "skipped": skipped}


# --- Mix Playlist API routes ---

@app.post("/api/music/mix-extract")
async def extract_mix(req: AddUrlRequest):
    """Extract a YouTube playlist of mixes."""
    url = req.url.strip()
    if not url:
        return {"error": "URL is required"}
    try:
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, extract_mix_playlist, url)
        mix = db.music_mix_save(result["url"], result["title"], result["mixes"])
        await ws_manager.broadcast({"type": "music_mix_update"})
        return mix
    except Exception as e:
        logger.error(f"Mix playlist extraction failed: {e}")
        return {"error": str(e)}


@app.get("/api/music/mixes")
async def get_music_mixes():
    return db.music_mix_get_all()


@app.delete("/api/music/mixes/{mix_id}")
async def delete_music_mix(mix_id: int):
    db.music_mix_delete(mix_id)
    await ws_manager.broadcast({"type": "music_mix_update"})
    return {"ok": True}


@app.post("/api/music/mixes/{mix_id}/queue")
async def queue_mix_videos(mix_id: int, req: ArtistQueueRequest):
    """Queue selected mix video URLs for download."""
    added = 0
    skipped = 0
    audio_format = db.get_setting("music_audio_format") or "opus"
    for url in req.urls:
        result = db.music_add_url(url, audio_format=audio_format)
        if result["added"]:
            added += 1
        else:
            skipped += 1
    if added > 0 and music_manager:
        music_manager.notify_queue()
    await ws_manager.broadcast({"type": "music_queue_update"})
    # Remove the mix playlist after queueing
    db.music_mix_delete(mix_id)
    await ws_manager.broadcast({"type": "music_mix_update"})
    return {"ok": True, "added": added, "skipped": skipped}

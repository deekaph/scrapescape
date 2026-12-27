import asyncio
import glob
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
import logging
import urllib.request
from datetime import datetime, timezone
from urllib.parse import urlparse, urljoin

import yt_dlp

from . import database as db

logger = logging.getLogger("scrapescape.downloader")

import time as _time

PROJECT_ROOT = os.path.dirname(os.path.dirname(__file__))
# cookies.txt lives in the repo by default (git-ignored). Override with
# SCRAPESCAPE_COOKIES_FILE to keep it out of the repo entirely (e.g. for testing).
COOKIES_FILE = os.environ.get("SCRAPESCAPE_COOKIES_FILE") or os.path.join(PROJECT_ROOT, "cookies.txt")
DOWNLOAD_DIR = os.path.join(PROJECT_ROOT, "downloads")

_cookies_warned = ""  # last path we warned about, to avoid per-download log spam


def valid_cookies_file(path: str | None) -> bool:
    """True if `path` looks like a usable Netscape cookies file.

    yt-dlp aborts a download outright with 'invalid Netscape format cookies file'
    if the file is empty or malformed — one bad cookies.txt then fails EVERY
    download. We check first and degrade to no-cookies instead."""
    if not path or not os.path.isfile(path):
        return False
    try:
        if os.path.getsize(path) == 0:
            return False
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                # Comments start with '#', except the '#HttpOnly_' data prefix.
                if s.startswith("#") and not s.startswith("#HttpOnly_"):
                    continue
                # A real cookie row is tab-separated with 7 Netscape fields.
                if len(line.rstrip("\n").split("\t")) >= 7:
                    return True
        return False
    except OSError:
        return False


def _cookies_opt():
    """Return {'cookiefile': ...} when the cookies file is usable, else {}."""
    global _cookies_warned
    if valid_cookies_file(COOKIES_FILE):
        _cookies_warned = ""
        return {"cookiefile": COOKIES_FILE}
    if os.path.isfile(COOKIES_FILE) and _cookies_warned != COOKIES_FILE:
        _cookies_warned = COOKIES_FILE
        logger.warning(
            "cookies.txt at %s is empty or not a valid Netscape cookie file — "
            "downloading without cookies. Re-upload it via the Update Cookies button.",
            COOKIES_FILE,
        )
    return {}

# Cancellation flags for long-running downloads (keyed by URL)
_cancel_flag: dict[str, bool] = {}

# Only one headless/headful browser session at a time: the shared persistent Chromium
# profile can't be opened twice (Chromium locks the user-data-dir). The browser path is
# the slow last resort anyway. ponytail: add a profile pool if it ever needs concurrency.
_browser_lock = threading.Lock()


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)


# Transient network failures that recover on their own (DNS resolver overload,
# dropped connections, a fragment that briefly went missing). These are retried
# with backoff instead of being marked failed immediately.
_MAX_RETRIES = 3
_RETRY_BACKOFF = (30, 90, 180)  # seconds per successive attempt
# Parallel HLS fragment connections per download. Kept low: many concurrent
# connections is what exhausts sockets / floods the DNS resolver under load
# (the "Could not resolve host" bursts). Reliability over raw speed.
_FRAGMENT_CONCURRENCY = 2
_TRANSIENT_SIGNS = (
    "could not resolve host",
    "temporary failure in name resolution",
    "failed to perform",
    "curl: (6)",   # couldn't resolve host
    "curl: (7)",   # couldn't connect
    "curl: (28)",  # timeout
    "curl: (35)",  # TLS handshake
    "curl: (56)",  # recv failure
    "transporterror",
    "connection reset",
    "connection aborted",
    "connection timed out",
    "timed out",
    "temporary failure",
    "[errno -3]",  # name resolution
    "[errno -2]",
    "[errno 2] no such file or directory",  # a fragment vanished mid-HLS
    "unable to download video data",
    "read timed out",
    "remote end closed connection",
)


def _is_transient(error: str) -> bool:
    e = (error or "").lower()
    return any(sign in e for sign in _TRANSIENT_SIGNS)


class _YtdlpLogger:
    """Routes yt-dlp output through Python logging so it appears in the UI."""
    def debug(self, msg):
        msg = _strip_ansi(msg)
        if msg.startswith("[download]") or msg.startswith("[info]"):
            logger.info(msg)

    def info(self, msg):
        logger.info(_strip_ansi(msg))

    def warning(self, msg):
        logger.warning(_strip_ansi(msg))

    def error(self, msg):
        logger.error(_strip_ansi(msg))


# Cloudflare-protected sites (e.g. spankbang) bind cf_clearance to a real browser's
# TLS/UA fingerprint, so yt-dlp's default fingerprint returns 403 even with fresh
# cookies. Impersonate Chrome via curl_cffi when the backend is installed; degrade to
# the default fingerprint if it isn't (setup issue, not a crash).
try:
    from yt_dlp.networking.impersonate import ImpersonateTarget
    import curl_cffi  # noqa: F401 — required backend for impersonation
    _IMPERSONATE = ImpersonateTarget("chrome")
except Exception:
    _IMPERSONATE = None
    logger.warning(
        "curl_cffi unavailable — browser impersonation off; Cloudflare sites may 403 "
        "even with valid cookies. Install it: pip install -r requirements.txt"
    )


def _base_ydl_opts():
    opts = {
        "quiet": False,
        "no_warnings": False,
        "continuedl": True,
        "logger": _YtdlpLogger(),
        "noprogress": True,
        # Without this, a network read on an overloaded/slow server hangs forever and the
        # item is stuck in "downloading" (never completes, never fails). Fail after 60s idle.
        "socket_timeout": 60,
        "js_runtimes": {"node": {}, "deno": {}},
        "remote_components": {"ejs:github": {}},
    }
    if _IMPERSONATE is not None:
        opts["impersonate"] = _IMPERSONATE
    opts.update(_cookies_opt())
    return opts


_GENERIC_TITLES = {"videos", "playlist", "uploads", "all videos", "featured", "newest", "most viewed", ""}


def _clean_title(title: str, url: str) -> str:
    """If yt-dlp set the title to a URL-derived string, try to extract something readable.
    Returns the cleaned title, or the original if it already looks like a real title."""
    if not title:
        return "Untitled"
    # Detect URL-as-title: contains :// or looks like a URL path (lots of slashes, no spaces)
    stripped = title.strip()
    is_url_like = (
        "://" in stripped
        or (stripped.count("/") >= 2 and " " not in stripped)
        or stripped.startswith("http")
    )
    if not is_url_like:
        return title
    # Try to extract a meaningful name from the URL path
    try:
        from urllib.parse import urlparse, unquote
        path = unquote(urlparse(url).path).strip("/")
        parts = [p for p in path.split("/") if p]
        # Filter out generic segments
        meaningful = [p for p in parts if p.lower() not in _GENERIC_TITLES
                      and not p.isdigit() and len(p) > 2]
        if meaningful:
            # Use the last meaningful segment, replace separators with spaces
            name = meaningful[-1]
            name = re.sub(r'[-_]+', ' ', name)
            name = re.sub(r'\.[a-zA-Z0-9]{2,4}$', '', name)  # strip file extensions
            return name.strip().title() or title
    except Exception:
        pass
    return title


def _title_from_page(url: str, cookies_file: str | None = None) -> str | None:
    """Recover the real video title from the page HTML (og:title, then <title>).
    Used when yt-dlp returns id-as-title. Returns None on any failure — the caller
    must degrade to the existing title."""
    import html as _html
    try:
        page, _ = _fetch_page(url, cookies_file)
        m = re.search(
            r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
            page, re.I,
        )
        title = m.group(1) if m else None
        if not title:
            m = re.search(r"<title[^>]*>([^<]+)</title>", page, re.I)
            if m:
                title = m.group(1)
                # Drop a trailing " - Site" / " | Site" suffix, keep the rest
                for sep in (" - ", " | "):
                    if sep in title:
                        parts = title.split(sep)
                        if len(parts) > 1:
                            title = sep.join(parts[:-1])
                        break
        if not title:
            return None
        title = _html.unescape(title).strip()
        return title or None
    except Exception:
        return None


def _best_playlist_title(info: dict, url: str) -> str:
    """Pick the best human-readable title for a playlist, falling back to URL parsing."""
    # Try metadata fields, skip generic ones
    for key in ("title", "playlist_title", "uploader", "channel"):
        val = (info.get(key) or "").strip()
        if val and val.lower() not in _GENERIC_TITLES:
            return val

    # Extract a meaningful name from the URL path
    # Handles patterns like /channels/foo, /users/baz, /artist/somename/videos
    try:
        path = urlparse(url).path.strip("/")
        parts = [p for p in path.split("/") if p]
        # Walk the path segments, skip generic trailing ones like "videos"
        meaningful = [p for p in parts if p.lower() not in _GENERIC_TITLES]
        if meaningful:
            # Prefer the last meaningful segment (usually the username/channel)
            return meaningful[-1]
    except Exception:
        pass

    return url


# cf_clearance is bound to the exact UA that earned it, so the server must send the SAME
# UA as the browser that produced cookies.txt, or Cloudflare sites 403 despite a valid
# cookie. ponytail: single-user tool — the default just *is* the user's browser (Brave on
# Debian). Override with SCRAPESCAPE_USER_AGENT when it changes (e.g. after a Brave update,
# copy the string from brave://version).
_USER_AGENT = os.environ.get("SCRAPESCAPE_USER_AGENT") or \
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"

# Patterns to find video URLs in page source — ordered by specificity
_VIDEO_PATTERNS = [
    # HLS manifests in JS: often assigned as strings in player config
    re.compile(r'["\']([^"\']*\.m3u8(?:\?[^"\']*)?)["\']', re.IGNORECASE),
    # Direct video URLs in attributes
    re.compile(r'(?:src|href|file|url|source)\s*[:=]\s*["\']([^"\']+\.(?:mp4|webm|mkv)(?:\?[^"\']*)?)["\']', re.IGNORECASE),
    # Bare URLs ending in video extensions
    re.compile(r'(https?://[^\s"\'<>]+\.(?:mp4|m3u8|webm|mkv)(?:\?[^\s"\'<>]*)?)', re.IGNORECASE),
]


def _fetch_page(url: str, cookies_file: str | None = None) -> tuple[str, any]:
    """Fetch a page and return (html, opener_or_None)."""
    headers = {"User-Agent": _USER_AGENT}
    req = urllib.request.Request(url, headers=headers)
    opener = None

    if valid_cookies_file(cookies_file):
        import http.cookiejar
        cj = http.cookiejar.MozillaCookieJar(cookies_file)
        cj.load(ignore_discard=True, ignore_expires=True)
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
        html = opener.open(req, timeout=30).read().decode("utf-8", errors="replace")
    else:
        html = urllib.request.urlopen(req, timeout=30).read().decode("utf-8", errors="replace")

    return html, opener


def _try_player_api(url: str, page_content: str, cookies_file: str | None = None) -> str | None:
    """Try to find and call JS player APIs that return video stream URLs."""
    import base64, json as _json

    # Pattern: page has film_id and a player endpoint (common on video sites)
    film_id_match = re.search(r'(?:film_id|video_id|content_id)\s*[:=]\s*["\']?(\d+)', page_content)
    player_url_match = re.search(r'(https?://[^"\']+)/ajax/player', page_content)

    # Also check external script URLs referenced in the page
    if not player_url_match:
        asset_match = re.search(r'var\s+web_link_player\s*=\s*["\']([^"\']+)["\']', page_content)
        if asset_match:
            player_url_match = type('Match', (), {'group': lambda self, n=1: asset_match.group(1)})()

    if film_id_match and player_url_match:
        fid = film_id_match.group(1)
        base_url = player_url_match.group(1)
        api_url = f"{base_url}/ajax/player"
        logger.info("Fallback: found player API at %s with film_id=%s", api_url, fid)

        try:
            data = f"player=1&id={fid}".encode()
            parsed = urlparse(url)
            req = urllib.request.Request(api_url, data=data, headers={
                "User-Agent": _USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Referer": url,
                "Origin": f"{parsed.scheme}://{parsed.hostname}",
            })
            resp = urllib.request.urlopen(req, timeout=15).read().decode()
            j = _json.loads(resp)

            if j.get("msg") == "ok":
                if j.get("url_m3u8"):
                    logger.info("Fallback: player API returned m3u8 URL")
                    return j["url_m3u8"]
                elif j.get("source_m3u8"):
                    # base64-encoded m3u8 content — decode and find URLs inside
                    decoded = base64.b64decode(j["source_m3u8"]).decode("utf-8", errors="replace")
                    m3u8_urls = re.findall(r"(https?://[^\s]+)", decoded)
                    if m3u8_urls:
                        logger.info("Fallback: player API returned base64 m3u8 with %d URLs", len(m3u8_urls))
                        return m3u8_urls[0]
                elif j.get("url"):
                    return j["url"]
        except Exception as e:
            logger.warning("Fallback: player API call failed — %s", str(e))

    return None


# Well-known public BitTorrent trackers, appended to every magnet so links that
# carry few/no trackers can still discover peers.
_PUBLIC_TRACKERS = ",".join([
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.tracker.cf:6969/announce",
    "udp://tracker.openbittorrent.com:6969/announce",
    "udp://exodus.desync.com:6969/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.stealth.si:80/announce",
])


def _download_torrent(url: str, output_dir: str, progress_callback=None) -> dict:
    """Download a magnet: / .torrent link via aria2c (yt-dlp/urllib can't do BitTorrent).

    Requires the aria2c binary on PATH; degrades with a clear message if missing.
    --seed-time=0 so it stops seeding once complete."""
    aria2 = shutil.which("aria2c")
    if not aria2:
        return {"success": False,
                "error": "Magnet/torrent support needs aria2c — install it (e.g. `sudo apt install aria2`)"}
    os.makedirs(output_dir, exist_ok=True)
    before = set(os.listdir(output_dir))
    cmd = [
        aria2, "--dir", output_dir,
        "--seed-time=0",              # don't seed after finishing
        "--bt-stop-timeout=600",      # give up if no data for 10 min
        "--summary-interval=1",
        "--console-log-level=warn",
        "--file-allocation=none",
        # Peer discovery: DHT + local discovery + a set of public trackers, so
        # magnets that carry few/no trackers can still find seeders.
        "--enable-dht=true",
        "--bt-enable-lpd=true",
        "--bt-tracker=" + _PUBLIC_TRACKERS,
        url,
    ]
    logger.info("Torrent: starting aria2c for %s", url[:80])
    prog_re = re.compile(r"\((\d+)%\)")
    speed_re = re.compile(r"DL:\s*([0-9.]+\s*[KMG]?i?B)", re.I)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    cancelled = False
    try:
        for line in proc.stdout:
            if _cancel_flag.get(url):
                cancelled = True
                proc.terminate()
                break
            line = line.strip()
            m = prog_re.search(line)
            if m and progress_callback:
                sp = speed_re.search(line)
                progress_callback(float(m.group(1)), sp.group(1) if sp else "", "")
    finally:
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
    _cancel_flag.pop(url, None)
    if cancelled:
        return {"success": False, "error": "Cancelled"}

    # aria2c exits 0 ONLY when the download actually completed. A nonzero exit
    # means it couldn't reach peers/metadata or timed out — any stray partial it
    # left behind must NOT be treated as a finished video (that produced the
    # "moov atom not found" from a truncated file).
    if proc.returncode != 0:
        return {"success": False,
                "error": f"Torrent didn't complete (aria2 exit {proc.returncode}) — "
                         "couldn't reach peers/metadata, or the magnet is dead"}

    def _size(p):
        if os.path.isdir(p):
            return sum(os.path.getsize(os.path.join(r, f))
                       for r, _, fs in os.walk(p) for f in fs)
        return os.path.getsize(p) if os.path.isfile(p) else 0

    new = [n for n in set(os.listdir(output_dir)) - before if not n.endswith(".aria2")]
    if not new:
        return {"success": False, "error": "Torrent finished but produced no files"}

    paths = [os.path.join(output_dir, n) for n in new]
    best = max(paths, key=_size)
    size = _size(best)
    if size < 1_000_000:  # a real video is never a few KB — guard against metadata-only artifacts
        return {"success": False,
                "error": f"Torrent result is only {size} bytes — metadata only, not the media"}
    name = os.path.basename(best)
    logger.info("Torrent: completed -> %s (%d bytes)", name, size)
    return {"success": True, "title": name, "filename": name, "filepath": best, "filesize": ""}


# A page may advertise a BitTorrent magnet, often wrapped inside another URL
# (e.g. keepshare.org/<id>/magnet:?...). aria2c fetches it directly — no Cloudflare,
# no signed HLS, and it's the whole file — so when one is present it's the easiest,
# most reliable path (this is how missav links actually resolve). btih = 40 hex (v1)
# or 32 base32 chars.
_MAGNET_RE = re.compile(
    r"magnet:\?xt=urn:btih:(?:[0-9A-Fa-f]{40}|[A-Za-z2-7]{32})[^\"'\s<>\\]*")


def _extract_magnet(text: str) -> str | None:
    """Return the first embedded magnet link in page HTML/JS (entity-decoded), or None.
    Starts at `magnet:?`, so a wrapper prefix like keepshare.org/<id>/ is dropped."""
    import html
    m = _MAGNET_RE.search(html.unescape(text))
    return m.group(0) if m else None


def _fallback_scrape(url: str, output_dir: str, cookies_file: str | None = None, progress_callback=None) -> dict:
    """Scrape a page for video URLs and download the best one found."""
    logger.info("yt-dlp unsupported — trying fallback scrape for %s", url)

    try:
        logger.info("Fallback: fetching page...")
        page_content, opener = _fetch_page(url, cookies_file)
        logger.info("Fallback: got %d bytes of HTML", len(page_content))
    except Exception as e:
        # Plain urllib has no browser impersonation, so Cloudflare sites (missav
        # etc.) often 403 here. Don't give up — the headless browser loads the
        # page itself and clears Cloudflare.
        logger.info("Fallback: page fetch failed (%s) — trying headless browser", _strip_ansi(str(e)))
        slug = urlparse(url).path.strip("/").split("/")[-1] or (urlparse(url).hostname or "video")
        return _download_via_browser(None, url, slug, output_dir, progress_callback=progress_callback)

    # Extract page title
    title_match = re.search(r"<title[^>]*>([^<]+)</title>", page_content, re.IGNORECASE)
    page_title = title_match.group(1).strip() if title_match else "Unknown"
    page_title = re.sub(r'[<>:"/\\|?*]', '_', page_title)[:100]
    logger.info("Fallback: page title = %s", page_title)

    # A magnet in the page beats everything else: aria2c pulls the whole file with no
    # Cloudflare/HLS dance. (missav etc. embed one, sometimes behind a keepshare wrapper.)
    magnet = _extract_magnet(page_content)
    if magnet:
        logger.info("Fallback: page has a magnet — downloading via aria2c (torrent)")
        return _download_torrent(magnet, output_dir, progress_callback=progress_callback)

    # Find all video URLs in the full page source (HTML + inline JS)
    video_urls = set()
    for pattern in _VIDEO_PATTERNS:
        for match in pattern.finditer(page_content):
            found_url = match.group(1)
            # Skip blob URLs, data URIs, and obvious non-video
            if found_url.startswith("blob:") or found_url.startswith("data:"):
                continue
            if found_url.startswith("//"):
                found_url = "https:" + found_url
            elif found_url.startswith("/"):
                found_url = urljoin(url, found_url)
            elif not found_url.startswith("http"):
                found_url = urljoin(url, found_url)
            video_urls.add(found_url)

    # Secondary: check for JS player API patterns (ajax/player endpoints)
    if not video_urls:
        api_result = _try_player_api(url, page_content, cookies_file)
        if api_result:
            video_urls.add(api_result)

    # Only real HTTP(S) media is downloadable here; drop magnet:/blob:/etc so a
    # stray link on the page never derails the download ("unknown url type: magnet").
    video_urls = {u for u in video_urls if u.lower().startswith(("http://", "https://"))}

    logger.info("Fallback: found %d video URLs", len(video_urls))
    for vu in video_urls:
        logger.info("  -> %s", vu[:150])

    if not video_urls:
        # The stream is likely built by JavaScript (e.g. missav and similar HLS
        # sites) so it isn't in the raw HTML. Load the page in a headless browser
        # and intercept the actual .m3u8/.ts requests.
        logger.info("Fallback: no stream in page source — trying headless browser")
        return _download_via_browser(None, url, page_title, output_dir, progress_callback=progress_callback)

    # Prefer m3u8 (full video stream), then mp4, skip thumbnails/previews
    def score_url(u):
        s = 0
        ul = u.lower()
        if ".m3u8" in ul:
            s += 200  # HLS streams are usually the full video
        elif ".mp4" in ul:
            s += 100
        if "preview" in ul or "thumb" in ul or "trailer" in ul or "poster" in ul:
            s -= 500
        if "master" in ul:
            s += 50  # master.m3u8 is the multi-quality manifest
        if "1080" in u:
            s += 30
        elif "720" in u:
            s += 20
        elif "480" in u:
            s += 10
        return s

    best_url = max(video_urls, key=score_url)
    logger.info("Fallback found %d video URLs, best: %s", len(video_urls), best_url[:150])

    # If we found an m3u8, hand it back to yt-dlp — it can download HLS streams directly
    if ".m3u8" in best_url.lower():
        logger.info("Fallback: found HLS stream, downloading via yt-dlp")
        return _download_m3u8_via_ytdlp(best_url, url, page_title, output_dir, cookies_file, progress_callback=progress_callback)

    # Direct download for mp4/webm
    site = urlparse(url).hostname or "unknown"
    site = site.replace("www.", "").split(".")[0]
    url_hash = hashlib.md5(url.encode()).hexdigest()[:8]
    filename = f"[{site}] {page_title} [{url_hash}].mp4"
    filepath = os.path.join(output_dir, filename)

    try:
        logger.info("Fallback: starting direct download of %s", best_url[:120])
        headers = {"User-Agent": _USER_AGENT, "Referer": url}
        dl_req = urllib.request.Request(best_url, headers=headers)
        if opener:
            response = opener.open(dl_req, timeout=300)
        else:
            response = urllib.request.urlopen(dl_req, timeout=300)

        total_size = int(response.headers.get("Content-Length", 0))
        logger.info("Fallback: Content-Length = %s", f"{total_size // (1024*1024)}MB" if total_size else "unknown")
        downloaded = 0
        last_log_mb = 0

        with open(filepath, "wb") as f:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                downloaded += len(chunk)
                dl_mb = downloaded // (1024 * 1024)

                if progress_callback and total_size > 0:
                    pct = (downloaded / total_size) * 100
                    progress_callback(pct, "", f"{dl_mb}MB / {total_size // (1024*1024)}MB")
                elif progress_callback:
                    progress_callback(0, "", f"{dl_mb}MB downloaded")

                # Log every 10MB
                if dl_mb >= last_log_mb + 10:
                    last_log_mb = dl_mb
                    if total_size:
                        logger.info("Fallback: %dMB / %dMB (%.1f%%)", dl_mb, total_size // (1024*1024), (downloaded / total_size) * 100)
                    else:
                        logger.info("Fallback: %dMB downloaded...", dl_mb)
    except Exception as e:
        logger.info("Fallback: direct download failed (%s) — trying headless browser", _strip_ansi(str(e)))
        return _download_via_browser(None, url, page_title, output_dir, progress_callback=progress_callback)

    filesize = os.path.getsize(filepath)
    if filesize < 1_000_000:
        # The page-source scrape often grabs a decoy (preview/poster) or an error
        # page instead of the real stream (e.g. missav). A real video is far larger
        # than 1 MB — discard it and let the headless browser capture the actual stream.
        logger.info("Fallback: scraped file only %d bytes (likely a decoy) — trying headless browser", filesize)
        try:
            os.remove(filepath)
        except OSError:
            pass
        return _download_via_browser(None, url, page_title, output_dir, progress_callback=progress_callback)

    return {
        "success": True,
        "title": page_title,
        "filename": os.path.basename(filepath),
        "filepath": filepath,
        "filesize": "",
    }


def _download_m3u8_via_ytdlp(m3u8_url: str, page_url: str, title: str, output_dir: str,
                             cookies_file: str | None, progress_callback=None,
                             allow_browser_fallback: bool = True) -> dict:
    """Download an HLS/DASH manifest (or direct media URL) via yt-dlp.

    yt-dlp — not our own loop — parses master/media playlists, resolves relative
    segment URLs, fetches every fragment, finalises atomically and continues a
    `.part` on a re-run (continuedl). `allow_browser_fallback=False` when the caller
    IS the browser path, so a redirect loop can't bounce back into it forever."""
    site = urlparse(page_url).hostname or "unknown"
    site = site.replace("www.", "").split(".")[0]
    url_hash = hashlib.md5(page_url.encode()).hexdigest()[:8]

    parsed = urlparse(page_url)
    origin = f"{parsed.scheme}://{parsed.hostname}"

    def _hook(d):
        if _cancel_flag.get(page_url):
            raise Exception("Download cancelled")
        if d.get("status") == "downloading" and progress_callback:
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            downloaded = d.get("downloaded_bytes", 0)
            pct = (downloaded / total) * 100 if total else 0
            speed = _strip_ansi((d.get("_speed_str") or "").strip())
            size = _strip_ansi((d.get("_total_bytes_str") or d.get("_total_bytes_estimate_str") or "").strip())
            progress_callback(pct, speed, size)

    outtmpl = os.path.join(output_dir, f"[{site}] {title} [{url_hash}].%(ext)s")
    # Inherit impersonation / socket_timeout from the base opts — this HLS path
    # handles hostile (Cloudflare) sites where those matter most.
    opts = {
        **_base_ydl_opts(),
        "outtmpl": outtmpl,
        "merge_output_format": "mp4",
        "http_headers": {
            "Referer": page_url,
            "Origin": origin,
            "User-Agent": _USER_AGENT,
        },
        "referer": page_url,
        "concurrent_fragment_downloads": _FRAGMENT_CONCURRENCY,
        "progress_hooks": [_hook],
    }
    if valid_cookies_file(cookies_file):
        opts["cookiefile"] = cookies_file

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(m3u8_url, download=True)
            if not info:
                return {"success": False, "reason": "no_media",
                        "error": "Stream manifest produced no downloadable media"}
            filename = ydl.prepare_filename(info)
        base, _ = os.path.splitext(filename)
        for ext in (".mp4", ".mkv", ".webm", ".ts"):
            if os.path.exists(base + ext):
                filename = base + ext
                break
        return {
            "success": True,
            "title": title,
            "filename": os.path.basename(filename),
            "filepath": filename,
            "filesize": "",
        }
    except Exception as e:
        err = _strip_ansi(str(e))
        low = err.lower()
        if "cancel" in low:
            _cancel_flag.pop(page_url, None)
            return {"success": False, "reason": "cancelled", "error": "Download cancelled"}
        if allow_browser_fallback and ("redirect" in low or "302" in err):
            logger.info("HLS redirect loop — trying headless browser fallback")
            return _download_via_browser(m3u8_url, page_url, title, output_dir, progress_callback=progress_callback)
        reason = "integrity_error"
        if "403" in err or "forbidden" in low:
            reason = "access_denied"
        elif "410" in err or "expired" in low or "token" in low:
            reason = "expired_media"
        elif _is_transient(err):
            reason = "download_interrupted"
        return {"success": False, "reason": reason, "error": f"Fallback HLS download failed — {err}"}


def _classify_media_url(url: str) -> str | None:
    """Classify an intercepted response URL as a manifest, a progressive media file,
    or None — matching on the path extension (query ignored), not a bare substring, so
    '.../master.m3u8?token=' is a manifest but '/sprites.png' or '/analytics' is not."""
    low = url.lower()
    path = urlparse(url).path.lower()
    if path.endswith((".m3u8", ".mpd")) or ".m3u8" in low or ".mpd" in low:
        return "manifest"
    if path.endswith((".mp4", ".webm", ".mkv", ".m4v")):
        return "progressive"
    return None


def _write_netscape_cookies(cookies: list, tag: str) -> str:
    """Write Playwright context cookies to a temp Netscape cookies.txt for yt-dlp.

    Letting the browser clear Cloudflare and then handing yt-dlp those cookies is the
    whole point — fetching segments with a cookieless urllib (the old code) 403s on
    exactly the sites the browser was launched for. Returns the path; the caller MUST
    delete it, it holds cf_clearance / session secrets."""
    lines = ["# Netscape HTTP Cookie File"]
    for c in cookies:
        domain = c.get("domain", "")
        if not domain or not c.get("name"):
            continue
        subdomain_flag = "TRUE" if domain.startswith(".") else "FALSE"
        if c.get("httpOnly"):
            domain = "#HttpOnly_" + domain
        expires = int(c.get("expires", 0) or 0)
        if expires < 0:  # Playwright uses -1 for session cookies
            expires = 0
        lines.append("\t".join([
            domain, subdomain_flag, c.get("path", "/") or "/",
            "TRUE" if c.get("secure") else "FALSE", str(expires),
            c.get("name", ""), c.get("value", ""),
        ]))
    # mkstemp: unpredictable name + 0600, so a planted symlink can't redirect the
    # write of these secrets (vs a predictable /tmp/<hash> path).
    fd, path = tempfile.mkstemp(prefix=f"scrapescape_cookies_{tag}_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _load_cookies_for_browser(path: str) -> list:
    """Parse the user's Netscape cookies.txt into Playwright add_cookies() dicts, so the
    browser starts already carrying the Cloudflare clearance. Automated Chromium can't pass
    Turnstile itself, but a valid cf_clearance (same UA + same egress IP) means no challenge
    runs. Best-effort: returns [] on any problem. Caller passes these before navigating."""
    if not valid_cookies_file(path):
        return []
    import http.cookiejar
    jar = http.cookiejar.MozillaCookieJar(path)
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except Exception as e:
        logger.debug("Browser: could not parse cookies.txt for injection (%s)", _strip_ansi(str(e)))
        return []
    out = []
    for c in jar:
        if not c.name or c.domain is None:
            continue
        ck = {"name": c.name, "value": c.value or "", "domain": c.domain,
              "path": c.path or "/", "secure": bool(c.secure)}
        if c.expires:
            ck["expires"] = int(c.expires)
        out.append(ck)
    return out


def _chromium_profile_dir() -> str:
    """Persistent Chromium profile. Once Cloudflare clears (a human/Turnstile pass),
    cf_clearance lives here so later downloads skip the challenge. Override with
    SCRAPESCAPE_CHROMIUM_PROFILE."""
    return os.environ.get("SCRAPESCAPE_CHROMIUM_PROFILE") or os.path.join(
        os.path.expanduser("~"), ".cache", "scrapescape", "chromium")


def _launch_chromium(p):
    """Launch a persistent Chromium context.

    Headful when a display is present (DISPLAY set — e.g. the service started under
    `xvfb-run`): real Chrome passes Cloudflare's "verify you are human" Turnstile that
    headless trips. No display → headless (still works for non-Cloudflare sites).
    --disable-dev-shm-usage is the container fix (/dev/shm ~64 MB overruns → crash).
    Sandbox stays ON (unprivileged service); drop to --no-sandbox only if it can't
    start. Persistent profile keeps the earned clearance across runs."""
    headful = bool(os.environ.get("DISPLAY"))
    profile = _chromium_profile_dir()
    os.makedirs(profile, exist_ok=True)
    base = ["--disable-dev-shm-usage", "--disable-gpu"]
    logger.info("Browser: launching %s Chromium", "headful (Xvfb)" if headful else "headless")
    try:
        return p.chromium.launch_persistent_context(
            profile, headless=not headful, user_agent=_USER_AGENT, args=base)
    except Exception as e:
        logger.warning("Chromium sandboxed launch failed (%s) — retrying with --no-sandbox "
                       "(reduced isolation)", _strip_ansi(str(e)))
        return p.chromium.launch_persistent_context(
            profile, headless=not headful, user_agent=_USER_AGENT, args=base + ["--no-sandbox"])


def _click_cloudflare_turnstile(page) -> None:
    """Best-effort click of Cloudflare's interactive "verify you are human" Turnstile
    checkbox. It lives in a cross-origin iframe, so query_selector can't reach it —
    use frame_locator. Headful Chrome usually makes Turnstile invisible (no click
    needed); this only helps when it still demands the checkbox. Never raises."""
    try:
        frame = page.frame_locator(
            "iframe[src*='challenges.cloudflare.com'], iframe[title*='Cloudflare'], "
            "iframe[title*='human']")
        frame.locator("input[type=checkbox], label").first.click(timeout=4000)
        logger.info("Browser: clicked Cloudflare Turnstile checkbox")
        page.wait_for_timeout(4000)
    except Exception as e:
        logger.debug("Browser: no Turnstile checkbox to click (%s)", _strip_ansi(str(e)))


def _diagnose_no_media(page, url_hash: str) -> tuple[str, str]:
    """Record WHY nothing was intercepted, while the page is still open, as an
    actionable (reason, hint). Screenshot kept for manual inspection. We never log the
    captured media URL (it may be signed) — only the page title/URL the user gave us."""
    try:
        ftitle, furl = page.title(), page.url
        shot = os.path.join(tempfile.gettempdir(), f"scrapescape_headless_{url_hash}.png")
        page.screenshot(path=shot)
        cf = any(k in (ftitle or "").lower() for k in (
            "just a moment", "attention required", "cloudflare", "checking your browser"))
        logger.warning("Browser: no media — title=%r url=%s cloudflare_wall=%s (screenshot: %s)",
                       ftitle, furl, cf, shot)
        if cf:
            mode = "headful Chrome (Xvfb)" if os.environ.get("DISPLAY") else "headless Chromium"
            return "cloudflare_challenge", (
                f"Cloudflare challenge was not passed — {mode} is still blocked. "
                + ("An automated browser trips Turnstile even headful. Easiest fix: load the "
                   "page in your own browser (same egress IP), export its cookies.txt and set "
                   "SCRAPESCAPE_USER_AGENT to that browser's UA so the cf_clearance cookie "
                   "validates — then the primary yt-dlp path pulls it directly (see CLAUDE.md)."
                   if os.environ.get("DISPLAY")
                   else "Run the browser headful under Xvfb (see CLAUDE.md) — headless is detected."))
        return "no_media", ("page loaded but no HLS/DASH/progressive stream was requested — the player "
                            f"likely needs a login or a manual play interaction (screenshot: {shot})")
    except Exception as e:
        return "no_media", f"page state could not be read ({_strip_ansi(str(e))})"


def _download_via_browser(m3u8_url: str, page_url: str, title: str, output_dir: str, progress_callback=None) -> dict:
    """Last resort: drive a headless browser to the page so it clears Cloudflare and
    the player reveals its stream, then hand the captured manifest + the browser's
    cookies to yt-dlp (which does playlist parsing, URL resolution, completeness,
    atomic finalise and `.part` resume properly). m3u8_url, when supplied by the HLS
    redirect path, is the seed URL to retry with the freshly-cleared session."""
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import TimeoutError as PlaywrightTimeout
    except ImportError:
        return {"success": False, "reason": "browser_unavailable",
                "error": "Headless browser fallback needs playwright — "
                         "install it: pip install playwright && playwright install chromium"}

    url_hash = hashlib.md5(page_url.encode()).hexdigest()[:8]
    logger.info("Browser fallback: launching browser for %s", page_url)

    # First-seen, de-duplicated media URLs (no per-segment capture — yt-dlp fetches
    # segments itself from the manifest, so capturing .ts here only caused double-writes).
    media = {"manifests": [], "progressive": [], "seen": set()}

    def handle_response(response):
        u = response.url
        if u in media["seen"]:
            return
        kind = _classify_media_url(u)
        if not kind:
            return
        media["seen"].add(u)
        if kind == "manifest":
            media["manifests"].append(u)
            logger.info("Browser: intercepted manifest (.%s)", urlparse(u).path.rsplit(".", 1)[-1][:5])
        else:
            media["progressive"].append(u)
            logger.info("Browser: intercepted progressive media")

    captured = None
    browser_cookies = None
    fail = None  # (reason, error) when nothing usable was captured

    # Hold the lock only for the browser session (launch → capture → close); the long
    # yt-dlp download below runs unserialised.
    _browser_lock.acquire()
    try:
        with sync_playwright() as p:
            try:
                context = _launch_chromium(p)
            except Exception as e:
                return {"success": False, "reason": "browser_launch_failed",
                        "error": f"Headless browser failed to launch — {_strip_ansi(str(e))}"}
            try:
                # Seed the user's Cloudflare clearance so Turnstile never runs (automated
                # Chromium can't pass it; a valid cf_clearance on the same UA+IP skips it).
                inject = _load_cookies_for_browser(COOKIES_FILE)
                if inject:
                    try:
                        context.add_cookies(inject)
                        logger.info("Browser: injected %d cookies from cookies.txt", len(inject))
                    except Exception as e:
                        logger.warning("Browser: cookie injection failed (%s) — continuing without",
                                       _strip_ansi(str(e)))

                page = context.new_page()
                page.on("response", handle_response)

                logger.info("Browser: navigating to %s", page_url)
                try:
                    page.goto(page_url, wait_until="domcontentloaded", timeout=30000)
                except PlaywrightTimeout:
                    fail = ("navigation_timeout", "Browser fallback: page did not load within 30s")
                except Exception as e:
                    fail = ("navigation_failed", f"Browser fallback: navigation failed — {_strip_ansi(str(e))}")

                if fail is None:
                    page.wait_for_timeout(5000)  # let Cloudflare settle
                    _click_cloudflare_turnstile(page)
                    for selector in ["button.cf_18y", ".playaction", ".vjs-big-play-button", "[onclick*='cf18y']"]:
                        try:
                            el = page.query_selector(selector)
                            if el:
                                logger.info("Browser: clicking %s", selector)
                                el.click()
                                page.wait_for_timeout(2000)
                        except Exception as e:
                            logger.debug("Browser: click %s failed: %s", selector, _strip_ansi(str(e)))

                    logger.info("Browser: waiting for a media request...")
                    for i in range(12):  # up to 60s
                        page.wait_for_timeout(5000)
                        if media["manifests"] or media["progressive"]:
                            logger.info("Browser: media captured after %ds", (i + 1) * 5)
                            break

                    captured = (media["manifests"][0] if media["manifests"]
                                else m3u8_url if m3u8_url
                                else media["progressive"][0] if media["progressive"] else None)
                    if captured:
                        browser_cookies = context.cookies()
                    else:
                        fail = _diagnose_no_media(page, url_hash)
            finally:
                context.close()
    except Exception as e:
        return {"success": False, "reason": "browser_error",
                "error": f"Headless browser fallback crashed — {_strip_ansi(str(e))}"}
    finally:
        _browser_lock.release()

    if not captured:
        reason, err = fail or ("no_media", "Browser fallback: no media stream detected")
        return {"success": False, "reason": reason, "error": err}

    # Hand off to yt-dlp with the browser's Cloudflare-cleared cookies. The temp cookie
    # file holds secrets — delete it no matter how the download ends.
    tmp_cookie = None
    try:
        if browser_cookies:
            tmp_cookie = _write_netscape_cookies(browser_cookies, url_hash)
        logger.info("Browser: handing captured stream to yt-dlp (%d cookies)",
                    len(browser_cookies or []))
        return _download_m3u8_via_ytdlp(captured, page_url, title, output_dir, tmp_cookie,
                                        progress_callback=progress_callback,
                                        allow_browser_fallback=False)
    finally:
        if tmp_cookie:
            try:
                os.remove(tmp_cookie)
            except OSError:
                pass


def _get_domain(url: str) -> str:
    try:
        host = urlparse(url).hostname or "unknown"
        return host.replace("www.", "")
    except Exception:
        return "unknown"


def _unique_path(path: str) -> str:
    """`path`, or `name (1).ext`, `name (2).ext`… — never an existing file."""
    if not os.path.exists(path):
        return path
    base, ext = os.path.splitext(path)
    n = 1
    while os.path.exists(f"{base} ({n}){ext}"):
        n += 1
    return f"{base} ({n}){ext}"


def _move_to_destination(src: str, dest_root: str, subfolder: str = "") -> tuple[str, str]:
    """Move a finished file into dest_root[/subfolder] without overwriting anything.
    Returns (actual_path, error); on failure the file stays at `src` and error says why."""
    if not dest_root or not src:
        return src, ""
    if not os.path.isdir(dest_root):
        return src, f"Destination not available ({dest_root}) — file left in working folder"
    dest = None
    try:
        dest_dir = os.path.join(dest_root, subfolder) if subfolder else dest_root
        os.makedirs(dest_dir, exist_ok=True)
        dest = _unique_path(os.path.join(dest_dir, os.path.basename(src)))
        shutil.move(src, dest)
        logger.info("Moved %s -> %s", src, dest)
        return dest, ""
    except Exception as e:
        # Cross-device move = copy+delete; a failed copy leaves a partial at dest.
        if dest and os.path.exists(src) and os.path.exists(dest):
            try:
                os.remove(dest)
            except OSError:
                pass
        logger.warning("Failed to move %s to %s: %s", src, dest_root, e)
        return src, f"Move to {dest_root} failed ({e}) — file left in working folder"


def check_playlist(url: str) -> dict | None:
    """Check if a URL is a playlist without downloading. Returns playlist info or None."""
    try:
        check_opts = {**_base_ydl_opts(), "extract_flat": "in_playlist"}
        with yt_dlp.YoutubeDL(check_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if info and info.get("_type") == "playlist":
                entries = []
                for entry in info.get("entries", []):
                    if entry:
                        video_url = entry.get("url", "")
                        if video_url and not video_url.startswith("http"):
                            video_url = entry.get("webpage_url", video_url)
                        entries.append({
                            "url": video_url,
                            "title": entry.get("title", "Unknown"),
                            "duration": entry.get("duration") or 0,
                        })
                playlist_title = _best_playlist_title(info, url)

                # Check for pagination
                page_num = 2
                base_url = url.rstrip("/")
                base_url = re.sub(r'/\d+/?$', '', base_url)
                while True:
                    page_url = f"{base_url}/{page_num}/"
                    try:
                        page_info = ydl.extract_info(page_url, download=False)
                        if not page_info or page_info.get("_type") != "playlist":
                            break
                        page_entries = list(page_info.get("entries", []))
                        if not page_entries:
                            break
                        seen_urls = {e["url"] for e in entries}
                        new_count = 0
                        for entry in page_entries:
                            if entry:
                                video_url = entry.get("url", "")
                                if video_url and not video_url.startswith("http"):
                                    video_url = entry.get("webpage_url", video_url)
                                if video_url not in seen_urls:
                                    entries.append({
                                        "url": video_url,
                                        "title": entry.get("title", "Unknown"),
                                        "duration": entry.get("duration") or 0,
                                    })
                                    seen_urls.add(video_url)
                                    new_count += 1
                        if new_count == 0:
                            break
                        page_num += 1
                    except Exception:
                        break

                return {
                    "is_playlist": True,
                    "title": playlist_title,
                    "entries": entries,
                }
    except Exception:
        pass
    return None


class DownloadManager:
    def __init__(self, broadcast_fn):
        self.broadcast = broadcast_fn
        self.max_concurrent = int(db.get_setting("max_concurrent") or 3)
        self.max_per_site = int(db.get_setting("max_per_site") or self.max_concurrent)
        self.semaphore = asyncio.Semaphore(self.max_concurrent)
        self.active_tasks: dict[int, asyncio.Task] = {}
        self.active_domains: dict[str, int] = {}  # domain -> count of active downloads
        self._individually_paused: set[int] = set()  # download IDs paused individually
        self._retry_counts: dict[int, int] = {}        # download ID -> transient-error retries used
        self._retry_not_before: dict[int, float] = {}  # download ID -> monotonic time to retry after
        self._running = False
        self._paused = False
        self._stopping = False
        self._loop = None
        self._loop_task: asyncio.Task | None = None
        # download ID -> future of the to_thread worker. Cancelling the asyncio task
        # does NOT stop its thread, so we keep the thread's future to await it.
        self._workers: dict[int, asyncio.Future] = {}
        self._queue_event = asyncio.Event()

    async def start(self):
        if self._stopping:
            return
        if self._running:
            if self._paused:
                await self.resume_all()
            return
        self._running = True
        self._paused = False
        self._loop = asyncio.get_running_loop()
        # Reset any downloads stuck in 'downloading' from a crash
        for dl in db.get_by_status("downloading"):
            db.update_status(dl["id"], "paused")
        self._loop_task = asyncio.create_task(self._process_loop())
        logger.info("DownloadManager started (max_concurrent=%d)", self.max_concurrent)

    async def stop(self, timeout: float = 30.0):
        """Graceful, idempotent shutdown. Stops the queue loop, marks in-flight
        downloads 'paused' (partials kept; `start()` re-runs them next boot), signals
        their threads to bail out via `_cancel_flag`, and waits up to `timeout`s for
        those threads to exit."""
        self._stopping = True
        self._running = False
        self.notify_queue()
        # Signal worker threads first: yt-dlp hooks raise on the next progress tick.
        for dl in db.get_by_status("downloading"):
            _cancel_flag[dl["url"]] = True
        tasks = list(self.active_tasks.values())
        if self._loop_task and not self._loop_task.done():
            tasks.append(self._loop_task)
        for t in tasks:
            t.cancel()  # wrapper's CancelledError path marks the row paused + frees slots
        await asyncio.gather(*tasks, return_exceptions=True)
        workers = [w for w in self._workers.values() if not w.done()]
        if workers:
            logger.info("Waiting up to %ss for %d download thread(s) to stop", timeout, len(workers))
            _, pending = await asyncio.wait(workers, timeout=timeout)
            if pending:
                # ponytail: threads can't be killed; the rows are already 'paused' and
                # .part files stay, so a hard kill after this only costs a re-run.
                logger.warning("%d download thread(s) still running at shutdown; "
                               "partials kept, they resume on next start", len(pending))
        logger.info("DownloadManager stopped")

    async def pause(self):
        """Pause all active downloads immediately."""
        self._paused = True
        # Signal browser fallback downloads to stop
        for dl in db.get_by_status("downloading"):
            _cancel_flag[dl["url"]] = True
        for task_id, task in list(self.active_tasks.items()):
            task.cancel()
        if self.active_tasks:
            await asyncio.sleep(0.5)
        self.active_tasks.clear()
        logger.info("DownloadManager paused")

    async def resume_all(self):
        """Resume all paused downloads. They go back to queued and the loop picks them up."""
        for dl in db.get_by_status("paused"):
            db.update_status(dl["id"], "queued")
        self._paused = False
        self.notify_queue()
        await self.broadcast({"type": "queue_update"})
        logger.info("DownloadManager resumed all")

    async def resume_one(self, download_id: int):
        """Resume a single paused download, releasing the held semaphore slot."""
        db.update_status(download_id, "queued")
        # Release the semaphore slot that was held during individual pause
        self.semaphore.release()
        if not db.get_by_status("paused"):
            self._paused = False
        self.notify_queue()
        await self.broadcast({"type": "queue_update"})

    async def cancel_all(self, delete_partial: bool):
        """Cancel all paused downloads — delete partials and requeue."""
        paused = db.get_by_status("paused")
        for dl in paused:
            if delete_partial:
                self._delete_partial_files(dl)
            db.reset_to_queued(dl["id"])
        # If nothing paused left, unpause so queue can process
        if not db.get_by_status("paused"):
            self._paused = False
        self.notify_queue()
        await self.broadcast({"type": "queue_update"})
        logger.info("Cancelled all paused (delete_partial=%s)", delete_partial)

    async def cancel_one(self, download_id: int, delete_partial: bool):
        """Cancel a single paused download — delete partial and requeue, release held slot."""
        dl = next((d for d in db.get_by_status("paused") if d["id"] == download_id), None)
        if dl:
            if delete_partial:
                self._delete_partial_files(dl)
            db.reset_to_queued(download_id)
            self.semaphore.release()
        if not db.get_by_status("paused"):
            self._paused = False
        self.notify_queue()
        await self.broadcast({"type": "queue_update"})

    def _delete_partial_files(self, item):
        """Remove .part files and any incomplete downloads for this item."""
        subfolder = item.get("subfolder", "")
        output_dir = os.path.join(DOWNLOAD_DIR, subfolder) if subfolder else DOWNLOAD_DIR
        if not os.path.isdir(output_dir):
            return
        # yt-dlp partial files end in .part, .ytdl, or temp patterns
        for pattern in ("*.part", "*.ytdl", "*.temp"):
            for f in glob.glob(os.path.join(output_dir, pattern)):
                try:
                    os.remove(f)
                    logger.info("Deleted partial file: %s", f)
                except OSError:
                    pass

    def set_concurrency(self, n: int):
        self.max_concurrent = max(1, min(n, 10))
        self.semaphore = asyncio.Semaphore(self.max_concurrent)
        db.set_setting("max_concurrent", str(self.max_concurrent))
        logger.info("Concurrency set to %d", self.max_concurrent)

    def set_per_site(self, n: int):
        self.max_per_site = max(1, min(n, 10))
        db.set_setting("max_per_site", str(self.max_per_site))
        logger.info("Per-site concurrency set to %d", self.max_per_site)

    def notify_queue(self):
        self._queue_event.set()

    @property
    def is_paused(self):
        return self._paused

    async def start_now(self, download_id: int, location: int = 0):
        """Start a specific download immediately, bypassing the concurrency limit.
        location 1/2 routes the finished file to the configured Location dir."""
        if self._stopping:
            return
        # Include paused items — otherwise starting one after "Pause All" is a silent no-op.
        candidates = db.get_by_status("queued") + db.get_by_status("pending") + db.get_by_status("paused")
        items = [d for d in candidates if d["id"] == download_id]
        if not items:
            return
        item = items[0]
        if item["id"] in self.active_tasks:
            return
        if location in (1, 2):
            dest = db.get_setting(f"location_{location}_dir") or ""
            db.set_dest_dir(download_id, dest)
            item["dest_dir"] = dest
        # Launch directly without acquiring the semaphore
        task = asyncio.create_task(self._download_wrapper(item, use_semaphore=False))
        self.active_tasks[item["id"]] = task

    def _check_disk_space(self) -> bool:
        """Return True if disk is below 90% full, False if we should pause."""
        target = db.get_setting("move_to_dir")
        if not target or not os.path.isdir(target):
            target = DOWNLOAD_DIR
        try:
            usage = shutil.disk_usage(target)
            pct = (usage.used / usage.total) * 100
            if pct >= 90:
                logger.warning("Disk %.1f%% full — auto-pausing downloads", pct)
                return False
        except Exception:
            pass
        return True

    async def _process_loop(self):
        while self._running:
            if not self._paused:
                # Check disk space before processing queue
                if not self._check_disk_space():
                    self._paused = True
                    await self.broadcast({"type": "disk_full"})
                    await self.broadcast({"type": "queue_update"})
                    continue

                queued = db.get_by_status("queued")
                # Sort queue to prefer sites with fewer active downloads (diversity)
                queued.sort(key=lambda item: self.active_domains.get(_get_domain(item["url"]), 0))

                now = _time.monotonic()
                for item in queued:
                    if not self._running or self._paused:
                        break
                    if item["id"] in self.active_tasks:
                        continue
                    # Honour transient-error backoff — the 3s loop poll re-checks these.
                    if self._retry_not_before.get(item["id"], 0) > now:
                        continue
                    # Check per-site limit
                    domain = _get_domain(item["url"])
                    if self.active_domains.get(domain, 0) >= self.max_per_site:
                        continue  # Skip this one, try next from a different site
                    await self.semaphore.acquire()
                    if not self._running or self._paused:
                        self.semaphore.release()
                        break
                    self.active_domains[domain] = self.active_domains.get(domain, 0) + 1
                    task = asyncio.create_task(self._download_wrapper(item, domain=domain))
                    self.active_tasks[item["id"]] = task

            self._queue_event.clear()
            try:
                await asyncio.wait_for(self._queue_event.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass

    async def pause_one(self, download_id: int):
        """Pause a single active download without releasing its queue slot."""
        self._individually_paused.add(download_id)
        task = self.active_tasks.get(download_id)
        if task:
            dl = next((d for d in db.get_by_status("downloading") if d["id"] == download_id), None)
            if dl:
                _cancel_flag[dl["url"]] = True
            task.cancel()
        else:
            db.update_status(download_id, "paused")
            await self.broadcast({"type": "queue_update"})

    async def _fail_or_retry(self, download_id, item, error):
        """Requeue with backoff on a transient network error; otherwise mark failed.
        Automates the manual 'wait a few minutes and retry' recovery."""
        attempts = self._retry_counts.get(download_id, 0)
        if _is_transient(error) and attempts < _MAX_RETRIES:
            delay = _RETRY_BACKOFF[min(attempts, len(_RETRY_BACKOFF) - 1)]
            self._retry_counts[download_id] = attempts + 1
            self._retry_not_before[download_id] = _time.monotonic() + delay
            db.update_status(
                download_id, "queued", progress=0.0,
                error_message=f"Network error — retrying in {delay}s (attempt {attempts + 1}/{_MAX_RETRIES})",
            )
            logger.warning(
                "Transient error on %s — retry %d/%d in %ds: %s",
                item["url"], attempts + 1, _MAX_RETRIES, delay, error[:160],
            )
            await self.broadcast({"type": "queue_update"})
        else:
            self._retry_counts.pop(download_id, None)
            self._retry_not_before.pop(download_id, None)
            db.update_status(
                download_id, "failed", error_message=error,
                completed_at=datetime.now(timezone.utc).isoformat(),
            )
            await self.broadcast({
                "type": "status_change", "id": download_id, "status": "failed", "error": error,
            })

    async def _download_wrapper(self, item, use_semaphore=True, domain=None):
        download_id = item["id"]
        _skip_semaphore_release = False
        if domain is None:
            domain = _get_domain(item["url"])
        finished = False  # row reached a terminal state; a late cancel must not re-pause it
        try:
            # A thread from an earlier pause of this same download may still be
            # winding down (it saw _cancel_flag); never run two on one .part file.
            prev = self._workers.get(download_id)
            if prev and not prev.done():
                await asyncio.wait([prev])  # wait() never raises prev's exception
            _cancel_flag.pop(item["url"], None)  # stale flag would kill this fresh run
            start_time = datetime.now(timezone.utc).isoformat()
            db.update_status(download_id, "downloading")
            await self.broadcast({
                "type": "status_change",
                "id": download_id,
                "status": "downloading",
                "started_at": start_time,
            })

            worker = asyncio.ensure_future(asyncio.to_thread(self._do_download, item))
            self._workers[download_id] = worker

            def _reap(f, i=download_id):
                f.cancelled() or f.exception()  # retrieve, so no "never retrieved" noise
                if self._workers.get(i) is f:
                    del self._workers[i]
            worker.add_done_callback(_reap)
            # shield: cancelling this task (pause/stop) leaves `worker` tracking the thread.
            result = await asyncio.shield(worker)
            finished = True

            if result.get("is_playlist"):
                db.update_status(
                    download_id, "failed",
                    error_message="Playlist detected — moved to Playlists panel",
                )
                db.add_playlist(item["url"], result.get("title", ""), result.get("entries", []))
                await self.broadcast({"type": "playlist_update"})
                await self.broadcast({
                    "type": "status_change",
                    "id": download_id,
                    "status": "failed",
                    "error": "Playlist detected — moved to Playlists panel",
                })
            elif result["success"]:
                now = datetime.now(timezone.utc).isoformat()
                saved_path = result.get("filepath", "")

                # Check if user set a custom title while downloading
                current_db = next((d for d in db.get_by_status("downloading") if d["id"] == download_id), None)
                custom_title = None
                if current_db and current_db.get("title") and current_db["title"] != result.get("title", ""):
                    custom_title = current_db["title"]

                # Rename file if custom title was set
                if custom_title and saved_path and os.path.exists(saved_path):
                    safe_title = re.sub(r'[<>:"/\\|?*]', '_', custom_title)[:150]
                    ext = os.path.splitext(saved_path)[1]
                    new_name = f"{safe_title}{ext}"
                    new_path = _unique_path(os.path.join(os.path.dirname(saved_path), new_name))
                    try:
                        os.rename(saved_path, new_path)
                        saved_path = new_path
                        logger.info("Renamed to custom title: %s", new_name)
                    except Exception as e:
                        logger.warning("Failed to rename: %s", e)

                self._retry_counts.pop(download_id, None)
                self._retry_not_before.pop(download_id, None)
                final_title = custom_title or result.get("title", "")
                # Per-download destination (Location 1/2 buttons) wins; else the
                # default destination (move_to_dir); empty = stay in working folder.
                move_dir = item.get("dest_dir") or db.get_setting("move_to_dir")
                saved_path, move_error = _move_to_destination(saved_path, move_dir, item.get("subfolder", ""))
                # Record where the file actually is; a failed move is surfaced in the UI.
                db.update_status(
                    download_id,
                    "completed",
                    title=final_title,
                    filename=saved_path,
                    filesize=result.get("filesize", ""),
                    progress=100.0,
                    completed_at=now,
                    error_message=move_error,
                )

                await self.broadcast({
                    "type": "status_change",
                    "id": download_id,
                    "status": "completed",
                    "title": final_title,
                    "filename": saved_path,
                    "error": move_error,
                })
            else:
                await self._fail_or_retry(download_id, item, result.get("error", "Unknown error"))
        except asyncio.CancelledError:
            was_individual = download_id in self._individually_paused
            self._individually_paused.discard(download_id)
            if not finished:
                db.update_status(download_id, "paused")
                if not self._stopping:  # sockets are closing during shutdown
                    await self.broadcast({
                        "type": "status_change", "id": download_id, "status": "paused"
                    })
            if was_individual and not self._stopping:
                _skip_semaphore_release = True
        except Exception as e:
            clean_err = _strip_ansi(str(e))
            logger.exception("Unexpected error downloading %s", item["url"])
            await self._fail_or_retry(download_id, item, clean_err)
        finally:
            self.active_tasks.pop(download_id, None)
            if domain and domain in self.active_domains:
                self.active_domains[domain] = max(0, self.active_domains[domain] - 1)
                if self.active_domains[domain] == 0:
                    del self.active_domains[domain]
            if use_semaphore and not _skip_semaphore_release:
                self.semaphore.release()

    def _do_download(self, item):
        download_id = item["id"]
        url = item["url"]
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)

        subfolder = item.get("subfolder", "")
        base_output_dir = os.path.join(DOWNLOAD_DIR, subfolder) if subfolder else DOWNLOAD_DIR

        # Torrent / magnet links can't go through yt-dlp — hand them to aria2c.
        if url.startswith("magnet:") or url.lower().split("?")[0].endswith(".torrent"):
            def torrent_progress(pct, speed, size_str):
                db.update_progress(download_id, pct, speed, "", size_str)
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self.broadcast({
                            "type": "progress", "id": download_id,
                            "progress": round(pct, 1), "speed": speed, "eta": "", "filesize": size_str,
                        }),
                        self._loop,
                    )
            return _download_torrent(url, base_output_dir, progress_callback=torrent_progress)

        def _try_headless(reason):
            """Cloudflare 403: let headless Chromium (on THIS machine, so its
            cf_clearance is bound to the server's own IP) load the page and capture
            the stream. No manually-exported cookies needed on a headless box."""
            logger.warning("403 for %s (%s) — falling back to headless browser", url, reason)
            cookies = COOKIES_FILE if valid_cookies_file(COOKIES_FILE) else None
            title = (_title_from_page(url, cookies)
                     or urlparse(url).path.strip("/").split("/")[-1]
                     or _get_domain(url))

            def browser_progress(pct, speed, size_str):
                db.update_progress(download_id, pct, speed, "", size_str)
                if self._loop and self._loop.is_running():
                    asyncio.run_coroutine_threadsafe(
                        self.broadcast({
                            "type": "progress", "id": download_id,
                            "progress": round(pct, 1), "speed": speed, "eta": "", "filesize": size_str,
                        }),
                        self._loop,
                    )
            return _download_via_browser(None, url, title, base_output_dir, progress_callback=browser_progress)

        # First, check if this is a playlist by extracting info without downloading
        try:
            check_opts = {**_base_ydl_opts(), "extract_flat": "in_playlist"}
            with yt_dlp.YoutubeDL(check_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                if info and info.get("_type") == "playlist":
                    entries = []
                    for entry in info.get("entries", []):
                        if entry:
                            video_url = entry.get("url", "")
                            if video_url and not video_url.startswith("http"):
                                video_url = entry.get("webpage_url", video_url)
                            entries.append({
                                "url": video_url,
                                "title": entry.get("title", "Unknown"),
                                "duration": entry.get("duration") or 0,
                            })
                    playlist_title = _best_playlist_title(info, url)

                    # Check for pagination — try fetching additional pages
                    page_num = 2
                    base_url = url.rstrip("/")
                    # Strip existing page number from URL if present
                    base_url = re.sub(r'/\d+/?$', '', base_url)
                    while True:
                        page_url = f"{base_url}/{page_num}/"
                        try:
                            logger.info("Checking playlist page %d: %s", page_num, page_url)
                            page_info = ydl.extract_info(page_url, download=False)
                            if not page_info or page_info.get("_type") != "playlist":
                                break
                            page_entries = list(page_info.get("entries", []))
                            if not page_entries:
                                break
                            new_count = 0
                            seen_urls = {e["url"] for e in entries}
                            for entry in page_entries:
                                if entry:
                                    video_url = entry.get("url", "")
                                    if video_url and not video_url.startswith("http"):
                                        video_url = entry.get("webpage_url", video_url)
                                    if video_url not in seen_urls:
                                        entries.append({
                                            "url": video_url,
                                            "title": entry.get("title", "Unknown"),
                                            "duration": entry.get("duration") or 0,
                                        })
                                        seen_urls.add(video_url)
                                        new_count += 1
                            logger.info("Page %d: %d new entries (total: %d)", page_num, new_count, len(entries))
                            if new_count == 0:
                                break
                            page_num += 1
                        except Exception:
                            break

                    return {
                        "success": False,
                        "is_playlist": True,
                        "title": playlist_title,
                        "entries": entries,
                    }
        except Exception as e:
            err = _strip_ansi(str(e))
            if "403" in err or "Forbidden" in err:
                return _try_headless("playlist pre-check")
            # Otherwise just proceed to normal download attempt

        # Check if this video is already downloaded by extracting info and checking the file
        try:
            subfolder = item.get("subfolder", "")
            check_dir = os.path.join(DOWNLOAD_DIR, subfolder) if subfolder else DOWNLOAD_DIR
            check_template = os.path.join(check_dir, "[%(extractor)s] %(title).100s [%(id)s].%(ext)s")
            check_ydl_opts = {**_base_ydl_opts(), "outtmpl": check_template, "noplaylist": True}
            with yt_dlp.YoutubeDL(check_ydl_opts) as ydl:
                check_info = ydl.extract_info(url, download=False)
                if check_info:
                    expected = ydl.prepare_filename(check_info)
                    base, _ = os.path.splitext(expected)
                    for ext in (".mp4", ".mkv", ".webm"):
                        if os.path.exists(base + ext):
                            logger.info("Already downloaded, skipping: %s", base + ext)
                            return {
                                "success": True,
                                "title": _clean_title(check_info.get("title", "Unknown"), url),
                                "filename": os.path.basename(base + ext),
                                "filepath": base + ext,
                                "filesize": "",
                            }
        except Exception:
            pass  # Couldn't check, proceed with download

        result = {"success": False}
        _title_sent = [False]  # track whether we've sent the title yet

        _last_progress_broadcast = [0.0]  # monotonic time of last WS broadcast

        def progress_hook(d):
            # Pause/shutdown: bail out of this thread; yt-dlp keeps the .part for a re-run.
            if _cancel_flag.get(url):
                raise Exception("Download cancelled")
            if d["status"] == "downloading":
                # Send title on first progress update (extraction is done)
                if not _title_sent[0]:
                    title = _clean_title(d.get("info_dict", {}).get("title", "Downloading..."), url)
                    _title_sent[0] = True
                    db.update_status(download_id, "downloading", title=title)
                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self.broadcast({
                                "type": "status_change",
                                "id": download_id,
                                "status": "downloading",
                                "title": title,
                            }),
                            self._loop,
                        )

                total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                downloaded = d.get("downloaded_bytes", 0)
                pct = (downloaded / total) * 100 if total > 0 else 0
                speed = _strip_ansi(d.get("_speed_str", "").strip())
                eta = _strip_ansi(d.get("_eta_str", "").strip())
                filesize = _strip_ansi(d.get("_total_bytes_str", "").strip() or d.get("_total_bytes_estimate_str", "").strip())

                db.update_progress(download_id, pct, speed, eta, filesize)

                # Throttle WS broadcasts to max 1/sec per download
                import time as _time
                now = _time.monotonic()
                if now - _last_progress_broadcast[0] >= 1.0:
                    _last_progress_broadcast[0] = now
                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self.broadcast({
                                "type": "progress",
                                "id": download_id,
                                "progress": round(pct, 1),
                                "speed": speed,
                                "eta": eta,
                                "filesize": filesize,
                            }),
                            self._loop,
                        )

        subfolder = item.get("subfolder", "")
        if subfolder:
            output_dir = os.path.join(DOWNLOAD_DIR, subfolder)
        else:
            output_dir = DOWNLOAD_DIR
        os.makedirs(output_dir, exist_ok=True)

        ydl_opts = {
            **_base_ydl_opts(),
            "outtmpl": os.path.join(output_dir, "[%(extractor)s] %(title).100s [%(id)s].%(ext)s"),
            "progress_hooks": [progress_hook],
            "concurrent_fragment_downloads": _FRAGMENT_CONCURRENCY,
            "noplaylist": True,
            "merge_output_format": "mp4",
        }

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if info:
                    raw_title = info.get("title", "Unknown")
                    cleaned_title = _clean_title(raw_title, url)
                    # Some extractors return title == id (a URL slug like "7riba") that
                    # _clean_title can't recover from the URL. Recover from the page.
                    degenerate = (
                        not raw_title
                        or raw_title == "Unknown"
                        or raw_title.strip().lower() in _GENERIC_TITLES
                        or raw_title == (info.get("id") or "")
                        or raw_title == (info.get("display_id") or "")
                    )
                    if degenerate and cleaned_title == raw_title:
                        recovered = _title_from_page(
                            url, COOKIES_FILE if os.path.isfile(COOKIES_FILE) else None
                        )
                        if recovered and recovered.strip().lower() not in _GENERIC_TITLES:
                            cleaned_title = recovered
                    filename = ydl.prepare_filename(info)
                    base, _ = os.path.splitext(filename)
                    for ext in (".mp4", ".mkv", ".webm"):
                        if os.path.exists(base + ext):
                            filename = base + ext
                            break

                    # If the title was URL-derived, rename the file with the cleaned title
                    if cleaned_title != raw_title and os.path.exists(filename):
                        extractor = info.get("extractor", "generic")
                        vid_id = info.get("id", "")
                        safe_title = re.sub(r'[<>:"/\\|?*]', '_', cleaned_title)[:100]
                        ext = os.path.splitext(filename)[1]
                        new_name = f"[{extractor}] {safe_title} [{vid_id}]{ext}"
                        new_path = os.path.join(os.path.dirname(filename), new_name)
                        try:
                            os.rename(filename, new_path)
                            filename = new_path
                        except Exception as e:
                            logger.warning("Failed to rename URL-titled file: %s", e)

                    result = {
                        "success": True,
                        "title": cleaned_title,
                        "filename": os.path.basename(filename),
                        "filepath": filename,
                        "filesize": info.get("filesize_approx_str", ""),
                    }
        except Exception as e:
            err = _strip_ansi(str(e))
            if "Unsupported URL" in err or "No video formats found" in err:
                # Fallback: scrape the page directly for video URLs
                cookies = COOKIES_FILE if valid_cookies_file(COOKIES_FILE) else None

                def fallback_progress(pct, speed, size_str):
                    db.update_progress(download_id, pct, speed, "", size_str)
                    if self._loop and self._loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            self.broadcast({
                                "type": "progress",
                                "id": download_id,
                                "progress": round(pct, 1),
                                "speed": speed,
                                "eta": "",
                                "filesize": size_str,
                            }),
                            self._loop,
                        )

                result = _fallback_scrape(url, output_dir, cookies, progress_callback=fallback_progress)
            elif "403" in err or "Forbidden" in err:
                result = _try_headless("download 403")
            else:
                result = {"success": False, "error": err}

        return result


def _demo_cookies():
    """Offline self-check for valid_cookies_file (no network)."""
    import tempfile
    VALID = "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\tk\tv\n"
    HTTPONLY = "#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tk\tv\n"
    cases = [
        ("", False),                        # empty
        ("# just a comment\n", False),      # comments only
        ("<html>not cookies</html>\n", False),
        ("k=v; k2=v2\n", False),            # header-style, not tab-separated
        (VALID, True),
        (HTTPONLY, True),
    ]
    for content, expected in cases:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
            f.write(content)
            path = f.name
        try:
            got = valid_cookies_file(path)
            assert got == expected, f"{content!r} -> {got}, expected {expected}"
        finally:
            os.remove(path)
    assert valid_cookies_file(None) is False
    assert valid_cookies_file("/no/such/file.txt") is False
    print("valid_cookies_file: all cases passed")


def _demo():
    """Offline self-check for _title_from_page parsing (no network)."""
    global _fetch_page
    _orig = _fetch_page
    cases = [
        # (html, expected)
        ('<meta property="og:title" content="Real Title &amp; More">', "Real Title & More"),
        ('<title>Some Video - SpankBang</title>', "Some Video"),
        ('<title>A | B | SiteName</title>', "A | B"),
        ('<title>NoSuffix</title>', "NoSuffix"),
        ('<html>no title tags here</html>', None),
    ]
    try:
        for html_src, expected in cases:
            _fetch_page = lambda url, cf=None, _h=html_src: (_h, None)
            got = _title_from_page("http://x/y")
            assert got == expected, f"{html_src!r} -> {got!r}, expected {expected!r}"
    finally:
        _fetch_page = _orig
    print("_title_from_page: all cases passed")


def _demo_torrent():
    """Offline check for the aria2c-missing path (safe whether or not aria2c exists)."""
    if shutil.which("aria2c") is None:
        r = _download_torrent("magnet:?xt=urn:btih:0000000000000000000000000000000000000000", "/tmp", None)
        assert r["success"] is False and "aria2c" in r["error"], r
        print("_download_torrent: missing-aria2c path ok")
    else:
        print("_download_torrent: aria2c present — offline check skipped")


def _demo_transient():
    """Offline self-check for _is_transient."""
    transient = [
        "ERROR: [XHamster] 9090046: Unable to download webpage: Failed to perform, curl: (6) Could not resolve host: xhamster.com",
        "Unable to download video: [Errno 2] No such file or directory: '/x/foo.mp4.part-Frag123'",
        "caused by TransportError('Failed to perform')",
        "[Errno -3] Temporary failure in name resolution",
        "The read operation timed out",
    ]
    permanent = [
        "ERROR: Unsupported URL: magnet:?xt=urn:btih:abc",
        "HTTP Error 403: Forbidden",
        "No video formats found",
        "Video unavailable",
    ]
    for e in transient:
        assert _is_transient(e), f"should be transient: {e}"
    for e in permanent:
        assert not _is_transient(e), f"should NOT be transient: {e}"
    print("_is_transient: all cases passed")


if __name__ == "__main__":
    _demo()
    _demo_cookies()
    _demo_transient()
    _demo_torrent()

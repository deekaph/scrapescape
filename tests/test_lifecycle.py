"""Offline regression checks: shutdown lifecycle, startup-failure exit status,
and download-destination moves. No network, no pytest — run it directly:

    .venv/bin/python tests/test_lifecycle.py

Uses a throwaway SQLite DB and temp dirs; the real scrapescape.db is never touched.
"""
import asyncio
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import database as db  # noqa: E402
from app import downloader as d  # noqa: E402
from app.music import MusicManager  # noqa: E402

TMP = tempfile.mkdtemp(prefix="scrapescape_test_")
db.DB_PATH = os.path.join(TMP, "test.db")
db.COMPLETED_LOG = os.path.join(TMP, "completed.txt")
d.DOWNLOAD_DIR = os.path.join(TMP, "working")
os.makedirs(d.DOWNLOAD_DIR)
db.init_db()


async def _noop(_msg):
    pass


def _row(download_id):
    return next(r for r in db.get_all() if r["id"] == download_id)


async def _wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("timed out waiting for condition")


def _manager():
    m = d.DownloadManager(_noop)
    m._check_disk_space = lambda: True  # host disk fullness must not affect the test
    return m


# --- destination moves ------------------------------------------------------

def test_move_to_destination():
    work = tempfile.mkdtemp(dir=TMP)
    dest = tempfile.mkdtemp(dir=TMP)
    src = os.path.join(work, "clip.mp4")

    open(src, "w").write("new")
    open(os.path.join(dest, "clip.mp4"), "w").write("existing")
    path, err = d._move_to_destination(src, dest)
    assert err == "" and path == os.path.join(dest, "clip (1).mp4"), (path, err)
    assert open(os.path.join(dest, "clip.mp4")).read() == "existing"  # never overwritten
    assert not os.path.exists(src)

    open(src, "w").write("x")
    path, err = d._move_to_destination(src, dest, "My Playlist")
    assert path == os.path.join(dest, "My Playlist", "clip.mp4") and not err

    open(src, "w").write("x")
    path, err = d._move_to_destination(src, os.path.join(TMP, "unmounted"))
    assert path == src and "not available" in err and os.path.exists(src)

    assert d._move_to_destination(src, "") == (src, "")  # no destination = stay put
    print("move_to_destination: ok")


# --- DownloadManager shutdown -------------------------------------------------

async def test_download_stop_graceful():
    url = "https://example.test/graceful"
    dl_id = db.add_url(url, status="queued")["download"]["id"]
    part = os.path.join(d.DOWNLOAD_DIR, "graceful.mp4.part")
    open(part, "w").write("partial")
    exited = threading.Event()

    def fake_download(item):  # behaves like the yt-dlp hook: polls _cancel_flag
        while not d._cancel_flag.get(item["url"]):
            time.sleep(0.01)
        exited.set()
        return {"success": False, "error": "Download cancelled"}

    m = _manager()
    m._do_download = fake_download
    sem_before = m.semaphore._value
    await m.start()
    await _wait_for(lambda: _row(dl_id)["status"] == "downloading")
    assert m.semaphore._value == sem_before - 1

    await m.stop(timeout=5)
    assert exited.is_set(), "worker thread left running"
    assert _row(dl_id)["status"] == "paused", _row(dl_id)["status"]
    assert os.path.exists(part), "partial download lost"
    assert m.semaphore._value == sem_before, "semaphore slot leaked"
    assert m.active_domains == {} and m.active_tasks == {} and m._workers == {}
    assert m._loop_task.done()

    await m.stop()  # idempotent
    await m.start()  # no restart once stopping
    assert m._loop_task.done()
    await m.start_now(dl_id)
    assert m.active_tasks == {}, "start_now launched a download during shutdown"

    d._cancel_flag.pop(url, None)
    db.delete_download(dl_id)
    print("DownloadManager.stop graceful: ok")


async def test_download_stop_stubborn_thread():
    """A thread that ignores the flag (e.g. mid-extraction) must not hang shutdown."""
    url = "https://example.test/stubborn"
    dl_id = db.add_url(url, status="queued")["download"]["id"]
    release = threading.Event()

    def fake_download(item):
        release.wait(10)
        return {"success": False, "error": "x"}

    m = _manager()
    m._do_download = fake_download
    await m.start()
    await _wait_for(lambda: _row(dl_id)["status"] == "downloading")
    t0 = time.monotonic()
    await m.stop(timeout=0.3)
    assert time.monotonic() - t0 < 3, "stop() ignored its timeout"
    assert _row(dl_id)["status"] == "paused"
    release.set()
    await asyncio.sleep(0.1)
    assert _row(dl_id)["status"] == "paused", "late thread result overwrote paused row"
    d._cancel_flag.pop(url, None)
    db.delete_download(dl_id)
    print("DownloadManager.stop stubborn thread: ok")


async def test_pause_resume_single_thread_and_move():
    """Pause then resume: the old thread exits before the re-run starts, the stale
    cancel flag doesn't kill the re-run, and the finished file is moved without
    overwriting an existing one."""
    url = "https://example.test/resume"
    dest = tempfile.mkdtemp(dir=TMP)
    db.set_setting("move_to_dir", dest)
    open(os.path.join(dest, "resume.mp4"), "w").write("existing")
    dl_id = db.add_url(url, status="queued")["download"]["id"]
    calls, running, peak = [0], [0], [0]
    lock = threading.Lock()

    def fake_download(item):
        with lock:
            calls[0] += 1
            n = calls[0]
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        try:
            if n == 1:
                while not d._cancel_flag.get(item["url"]):
                    time.sleep(0.01)
                time.sleep(0.3)  # slow to wind down
                return {"success": False, "error": "Download cancelled"}
            if d._cancel_flag.get(item["url"]):
                return {"success": False, "error": "killed by stale flag"}
            path = os.path.join(d.DOWNLOAD_DIR, "resume.mp4")
            open(path, "w").write("new")
            return {"success": True, "title": "t", "filepath": path, "filesize": ""}
        finally:
            with lock:
                running[0] -= 1

    m = _manager()
    m._do_download = fake_download
    await m.start()
    await _wait_for(lambda: _row(dl_id)["status"] == "downloading")
    await m.pause()
    await m.resume_all()
    await _wait_for(lambda: _row(dl_id)["status"] == "completed")
    row = _row(dl_id)
    assert peak[0] == 1, "two threads ran the same download"
    assert row["filename"] == os.path.join(dest, "resume (1).mp4"), row["filename"]
    assert os.path.exists(row["filename"]) and not row["error_message"]
    assert open(os.path.join(dest, "resume.mp4")).read() == "existing"
    await m.stop()
    db.set_setting("move_to_dir", "")
    print("pause/resume single thread + collision-safe move: ok")


async def test_failed_move_is_recorded():
    url = "https://example.test/badmove"
    gone = os.path.join(TMP, "not-mounted")
    dl_id = db.add_url(url, status="queued", dest_dir=gone)["download"]["id"]
    path = os.path.join(d.DOWNLOAD_DIR, "badmove.mp4")

    def fake_download(item):
        open(path, "w").write("v")
        return {"success": True, "title": "t", "filepath": path, "filesize": ""}

    m = _manager()
    m._do_download = fake_download
    await m.start()
    await _wait_for(lambda: _row(dl_id)["status"] == "completed")
    row = _row(dl_id)
    assert row["filename"] == path and os.path.exists(path), "recorded path is not where the file is"
    assert "not available" in row["error_message"], row["error_message"]
    await m.stop()
    print("failed move recorded on completed row: ok")


# --- MusicManager shutdown ----------------------------------------------------

async def test_music_stop():
    dl_id = db.music_add_url("https://music.example.test/track")["download"]["id"]
    exited = threading.Event()
    mm = MusicManager(_noop)
    mm._download_delay = 0

    def fake_download(dl):
        while not mm._cancel_flags.get(dl["id"]):
            time.sleep(0.01)
        exited.set()
        raise Exception("Download cancelled")

    mm._do_download = fake_download
    await mm.start()
    await mm.resume()
    status = lambda: next(r for r in db.music_get_all() if r["id"] == dl_id)["status"]  # noqa: E731
    await _wait_for(lambda: status() == "downloading")
    await mm.stop(timeout=5)
    assert exited.is_set(), "music thread left running"
    assert status() == "queued", f"interrupted track should requeue, got {status()}"
    await mm.stop()  # idempotent
    print("MusicManager.stop: ok")


# --- entry point: startup failure + SIGTERM ------------------------------------

_STUB = """
import os, runpy, sys
sys.path.insert(0, {root!r}); os.chdir({root!r})
import app.database as d
d.DB_PATH = {db!r}
if os.environ.get("FAIL_STARTUP"):
    def boom(): raise RuntimeError("simulated startup failure")
    d.init_db = boom
runpy.run_path("scrapescape.py", run_name="__main__")
"""


def _run_entrypoint(extra_env):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "SCRAPESCAPE_HOST": "127.0.0.1", "SCRAPESCAPE_PORT": str(port), **extra_env}
    code = _STUB.format(root=ROOT, db=os.path.join(TMP, "entry.db"))
    proc = subprocess.Popen([sys.executable, "-c", code], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc, port


def test_startup_failure_exits_nonzero():
    proc, _ = _run_entrypoint({"FAIL_STARTUP": "1"})
    out, _ = proc.communicate(timeout=60)
    assert proc.returncode != 0, f"startup failure exited 0:\n{out}"
    print(f"startup failure -> exit {proc.returncode}: ok")


def test_sigterm_graceful():
    proc, port = _run_entrypoint({})
    end = time.monotonic() + 60
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            break
        except OSError:
            assert proc.poll() is None, proc.communicate()[0]
            assert time.monotonic() < end, "server never listened"
            time.sleep(0.2)
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=60)
    # uvicorn >=0.29 re-raises the caught signal after a clean shutdown, so the exit is
    # "killed by SIGTERM" — which systemd counts as success for the main process.
    assert proc.returncode in (0, -signal.SIGTERM), f"exit {proc.returncode}:\n{out}"
    assert "ScrapeScape shut down" in out and "Application shutdown complete" in out, out
    assert "Traceback" not in out and "shutdown failed" not in out, out
    print("SIGTERM graceful shutdown: ok")


async def _async_tests():
    await test_download_stop_graceful()
    await test_download_stop_stubborn_thread()
    await test_pause_resume_single_thread_and_move()
    await test_failed_move_is_recorded()
    await test_music_stop()


if __name__ == "__main__":
    test_move_to_destination()
    asyncio.run(_async_tests())
    test_startup_failure_exits_nonzero()
    test_sigterm_graceful()
    print("all lifecycle checks passed")

"""Offline self-checks for the browser-fallback helpers in app/downloader.py.

No network, no browser, no pytest required — run it directly:

    .venv/bin/python tests/test_browser_fallback.py

Covers the two bits of genuinely new, corruption-prone logic: how intercepted
response URLs are classified, and how Playwright cookies are serialised to the
Netscape file yt-dlp reads. The HLS download itself is delegated to yt-dlp, so
there is no hand-rolled segment/playlist logic left here to test.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import downloader as d  # noqa: E402


def test_classify_media_url():
    # Manifests — including signed query strings and uppercase.
    assert d._classify_media_url("https://h/master.m3u8") == "manifest"
    assert d._classify_media_url("https://h/index.m3u8?token=abc&exp=123") == "manifest"
    assert d._classify_media_url("https://h/MASTER.M3U8") == "manifest"
    assert d._classify_media_url("https://h/stream.mpd") == "manifest"
    # Progressive media.
    assert d._classify_media_url("https://h/video.mp4") == "progressive"
    assert d._classify_media_url("https://h/clip.webm") == "progressive"
    # Segments are NOT captured anymore (yt-dlp fetches them from the manifest);
    # the old `.ts` substring match also swept up junk, so these must be None.
    assert d._classify_media_url("https://h/seg00001.ts") is None
    assert d._classify_media_url("https://h/app.tsx") is None
    assert d._classify_media_url("https://h/sprite.png") is None
    assert d._classify_media_url("https://h/analytics?x=1") is None


def test_write_netscape_cookies(tmp_tag="pytest"):
    cookies = [
        # subdomain cookie, secure, with a real expiry
        {"name": "cf_clearance", "value": "secret1", "domain": ".example.com",
         "path": "/", "secure": True, "httpOnly": False, "expires": 1999999999},
        # host-only, httpOnly, session cookie (expires -1 -> normalised to 0)
        {"name": "sess", "value": "secret2", "domain": "www.example.com",
         "path": "/app", "secure": False, "httpOnly": True, "expires": -1},
        # junk rows that must be skipped, not crash
        {"name": "", "value": "x", "domain": ".example.com"},
        {"name": "noDomain", "value": "x", "domain": ""},
    ]
    path = d._write_netscape_cookies(cookies, tmp_tag)
    try:
        # yt-dlp's own validity gate must accept what we wrote.
        assert d.valid_cookies_file(path), "yt-dlp would reject this cookie file"
        text = open(path, encoding="utf-8").read()
        assert text.startswith("# Netscape HTTP Cookie File")
        rows = [ln for ln in text.splitlines() if ln and not ln.startswith("# N")]
        # Two valid cookies written, two junk rows skipped.
        assert len(rows) == 2, rows
        cf = rows[0].split("\t")
        assert len(cf) == 7, cf
        assert cf == [".example.com", "TRUE", "/", "TRUE", "1999999999", "cf_clearance", "secret1"]
        sess = rows[1].split("\t")
        assert sess[0] == "#HttpOnly_www.example.com"  # httpOnly prefix
        assert sess[1] == "FALSE"                        # host-only (no leading dot)
        assert sess[3] == "FALSE"                        # not secure
        assert sess[4] == "0"                            # session expiry normalised
        # Written 0600 — it holds session secrets.
        assert (os.stat(path).st_mode & 0o777) == 0o600
    finally:
        os.remove(path)


def test_load_cookies_for_browser():
    # Round-trip: serialise cookies to a Netscape file, then parse it back into the
    # Playwright add_cookies() shape the browser fallback injects before navigating.
    cookies = [
        {"name": "cf_clearance", "value": "secret1", "domain": ".surrit.com",
         "path": "/", "secure": True, "httpOnly": True, "expires": 1999999999},
        {"name": "sess", "value": "secret2", "domain": "missav.ws",
         "path": "/app", "secure": False, "httpOnly": False, "expires": -1},
    ]
    path = d._write_netscape_cookies(cookies, "pytest_inject")
    try:
        loaded = d._load_cookies_for_browser(path)
        by_name = {c["name"]: c for c in loaded}
        assert set(by_name) == {"cf_clearance", "sess"}, by_name
        cf = by_name["cf_clearance"]
        assert cf["value"] == "secret1"
        assert cf["domain"] == ".surrit.com"
        assert cf["secure"] is True
        assert cf["expires"] == 1999999999
        # Playwright requires name + (domain,path); every row must carry them.
        for c in loaded:
            assert c["name"] and c["domain"] and c["path"]
    finally:
        os.remove(path)
    # A missing/invalid file degrades to [] (injection is best-effort), never raises.
    assert d._load_cookies_for_browser("/nonexistent/cookies.txt") == []


def test_extract_magnet():
    h = "304DD70534D34EADF1B6F9E35E1F9FAB8AE21F67"  # 40 hex (btih v1)
    # The real case: magnet wrapped in a keepshare URL with HTML-entity &amp; in an href.
    html_blob = (f'<a href="https://keepshare.org/p5uj7smo/magnet:?xt=urn:btih:{h}'
                 f'&amp;dn=_JUQ-394C.mp4">download</a>')
    got = d._extract_magnet(html_blob)
    assert got == f"magnet:?xt=urn:btih:{h}&dn=_JUQ-394C.mp4", got
    # Wrapper prefix dropped, entity decoded to a usable magnet.
    assert got.startswith("magnet:?xt=urn:btih:")
    # base32 btih (32 chars) also recognised.
    b32 = "A" * 32
    assert d._extract_magnet(f"magnet:?xt=urn:btih:{b32}") == f"magnet:?xt=urn:btih:{b32}"
    # No magnet -> None, never raises.
    assert d._extract_magnet("<html>no torrents here .mp4</html>") is None


if __name__ == "__main__":
    test_classify_media_url()
    test_write_netscape_cookies()
    test_load_cookies_for_browser()
    test_extract_magnet()
    print("browser-fallback self-checks passed")

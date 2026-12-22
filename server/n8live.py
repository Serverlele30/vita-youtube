"""
n8live - YouTube-Livestreams (HLS) fuer das Nokia N8 ueber den vita-youtube-Adapter.

YouTube bindet hlsManifestUrl und alle Segment-URLs an die IP, die das Manifest geholt hat.
Darum holt der Server alles selbst und reicht Playlists + TS-Segmente durch (wie der
HLS-Proxy in vita-twitch). Auf dem N8 macht HlsDaemon daraus RTSP fuer den Player.

  GET /n8/live/<videoId>.m3u8          Master-Playlist (Varianten ueber den Adapter)
  GET /n8/live/<videoId>.json          {"ok", "live", "title", "client", "error"}
  GET /n8/hls/<sig>/<blob>.m3u8|.ts    signierter Durchreich-Link (nur googlevideo/youtube)

Einbau (macht install_n8live.py): adapter.py importiert das Modul nach ROUTES:
    try:
        import n8live; n8live.install(ROUTES)
    except Exception as e:
        print("n8live nicht geladen:", e, flush=True)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

N8LIVE_VERSION = "1.1"
MAX_HEIGHT = int(os.environ.get("N8LIVE_MAX_HEIGHT", "480"))   # hoehere Varianten gar nicht anbieten
RESOLVE_TTL = 20 * 60          # Manifest-URL so lange wiederverwenden (gilt bei YouTube ~6 h)
FAIL_TTL = 15
ALLOWED_HOSTS = tuple(os.environ.get("N8LIVE_HOSTS", "googlevideo.com,youtube.com").split(","))
ALLOW_HTTP = os.environ.get("N8LIVE_ALLOW_HTTP") == "1"   # nur fuer Tests
VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
PLAYER_URL = os.environ.get("N8LIVE_PLAYER_URL",
                            "https://www.youtube.com/youtubei/v1/player?prettyPrint=false")

# Client-Werte wie yt-dlp (Nov. 2026): ohne JS-Player; ANDROID_VR braucht fuer HLS kein PO-Token
CLIENTS = [
    # wie innertube_android im Adapter / die N8-App (eigener Host youtubei.googleapis.com)
    {"name": "ANDROID", "id": "3", "version": "21.26.364",
     "url": "https://youtubei.googleapis.com/youtubei/v1/player?prettyPrint=false",
     "ua": "com.google.android.youtube/21.26.364 (Linux; U; Android 11) gzip",
     "extra": {"androidSdkVersion": 30, "osName": "Android", "osVersion": "11"}},
    {"name": "ANDROID_VR", "id": "28", "version": "1.65.10",
     "ua": "com.google.android.apps.youtube.vr.oculus/1.65.10 (Linux; U; Android 12L; "
           "eureka-user Build/SQ3A.220605.009.A1) gzip",
     "extra": {"deviceMake": "Oculus", "deviceModel": "Quest 3", "androidSdkVersion": 32,
               "osName": "Android", "osVersion": "12L"}},
    {"name": "VISIONOS", "id": "101", "version": "1.02",
     "ua": "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
           "(KHTML, like Gecko) Version/26.0 Safari/605.1.15",
     "extra": {"deviceMake": "Apple", "deviceModel": "RealityDevice17,1",
               "osName": "visionOS", "osVersion": "26.5.23O471"}},
    {"name": "IOS", "id": "5", "version": "21.26.4",
     "ua": "com.google.ios.youtube/21.26.4 (iPhone16,2; U; CPU iOS 18_3_2 like Mac OS X;)",
     "extra": {"deviceMake": "Apple", "deviceModel": "iPhone16,2",
               "osName": "iPhone", "osVersion": "18.3.2.22D82"}},
]

_cache = {}        # vid -> {"url", "ua", "title", "live", "client", "t"}
_failed = {}       # vid -> (t, Fehlertext)
_locks = {}
_lock = threading.Lock()
_visitor = {"id": None}


class LiveError(Exception):
    pass


def _log(msg):
    print("[n8live] " + msg, flush=True)


# ---------------------------------------------------------------- Signatur-Schluessel
def _load_key():
    path = os.environ.get("N8LIVE_KEY_FILE",
                          os.path.join(os.path.dirname(os.path.abspath(__file__)), "n8live.key"))
    try:
        with open(path, "rb") as fh:
            k = fh.read()
        if len(k) == 32:
            return k
    except OSError:
        pass
    k = secrets.token_bytes(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(k)
    except OSError as e:
        _log(f"Schluessel nicht speicherbar ({e}) - Links gelten nur bis zum Neustart")
    return k


KEY = _load_key()


def _b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _sig(blob, ua_idx):
    return _b64e(hmac.new(KEY, (blob + ":" + str(ua_idx)).encode(), hashlib.sha256).digest()[:12])


def proxy_link(base, url, kind, ua_idx):
    blob = _b64e(url.encode())
    return f"{base}/n8/hls/{_sig(blob, ua_idx)}{ua_idx}/{blob}.{kind}"


def proxy_target(sigua, blob):
    if len(sigua) < 2 or not sigua[-1].isdigit():
        raise LiveError("bad link")
    sig, ua_idx = sigua[:-1], int(sigua[-1])
    if ua_idx >= len(CLIENTS) or not hmac.compare_digest(_sig(blob, ua_idx), sig):
        raise LiveError("bad signature")
    url = _b64d(blob).decode()
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    if not (url.startswith("https://") or (ALLOW_HTTP and url.startswith("http://"))) or not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise LiveError("host not allowed")
    return url, ua_idx


# ---------------------------------------------------------------- Manifest holen
def _player(vid, c):
    ctx = {"client": dict(c["extra"], clientName=c["name"], clientVersion=c["version"],
                          userAgent=c["ua"], hl="de", gl="DE")}
    body = {"videoId": vid, "contentCheckOk": True, "racyCheckOk": True, "context": ctx}
    hdr = {"Content-Type": "application/json", "User-Agent": c["ua"],
           "X-YouTube-Client-Name": c["id"], "X-YouTube-Client-Version": c["version"]}
    if "url" not in c:
        hdr["Origin"] = "https://www.youtube.com"
    if _visitor["id"]:
        hdr["X-Goog-Visitor-Id"] = _visitor["id"]
    url = os.environ.get("N8LIVE_PLAYER_URL") or c.get("url") or PLAYER_URL
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=hdr)
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.load(r)
    vd = (d.get("responseContext") or {}).get("visitorData")
    if vd:
        _visitor["id"] = vd
    return d


def _ytdlp(vid):
    """Notnagel, falls InnerTube vom Server aus gesperrt ist (yt-dlp ist fuer vita-twitch da)."""
    exe = shutil.which("yt-dlp")
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "-J", "--no-warnings", "--no-playlist",
                              "https://www.youtube.com/watch?v=" + vid],
                             capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        _log(f"yt-dlp {vid}: {out.stderr.strip()[-200:]}")
        return None
    info = json.loads(out.stdout)
    for f in info.get("formats") or []:
        if f.get("manifest_url") and "m3u8" in (f.get("protocol") or ""):
            return {"url": f["manifest_url"], "title": info.get("title") or "",
                    "live": bool(info.get("is_live")), "client": "yt-dlp", "ua": 0}
    return None


def resolve(vid):
    with _lock:
        lk = _locks.setdefault(vid, threading.Lock())
    with lk:
        s = _cache.get(vid)
        if s and time.time() - s["t"] < RESOLVE_TTL:
            return s
        f = _failed.get(vid)
        if f and time.time() - f[0] < FAIL_TTL:
            raise LiveError(f[1])
        last = "kein HLS-Manifest - ist das ein laufender Livestream?"
        for i, c in enumerate(CLIENTS):
            for attempt in (0, 1):     # Bot-Pruefung: einmal mit frischer Visitor-ID wiederholen
                if attempt:
                    time.sleep(2)
                had_visitor = bool(_visitor["id"])
                try:
                    d = _player(vid, c)
                except urllib.error.HTTPError as e:
                    last = f"YouTube HTTP {e.code} ({c['name']})"
                    break
                except (urllib.error.URLError, TimeoutError, ValueError) as e:
                    last = f"YouTube nicht erreichbar: {e}"
                    break
                ps = d.get("playabilityStatus") or {}
                vdt = d.get("videoDetails") or {}
                hls = (d.get("streamingData") or {}).get("hlsManifestUrl")
                if hls:
                    s = {"url": hls, "ua": i, "title": vdt.get("title") or "", "client": c["name"],
                         "live": bool(vdt.get("isLive") or vdt.get("isLiveContent")), "t": time.time()}
                    _log(f"{vid}: HLS ueber {c['name']} ({s['title'][:60]})")
                    _cache[vid] = s
                    _failed.pop(vid, None)
                    return s
                st = ps.get("status") or "?"
                if st != "OK":
                    last = f"YouTube: {st} {ps.get('reason') or ''}".strip()
                _log(f"{vid}: {c['name']} ohne HLS ({st})")
                if not (st == "LOGIN_REQUIRED" and not had_visitor and _visitor["id"]):
                    break
        s = _ytdlp(vid)
        if s:
            s["t"] = time.time()
            _cache[vid] = s
            _log(f"{vid}: HLS ueber yt-dlp")
            return s
        _failed[vid] = (time.time(), last)
        raise LiveError(last)


# ---------------------------------------------------------------- Playlists umschreiben
_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')


def _height(attrs):
    m = re.search(r"RESOLUTION=\d+x(\d+)", attrs)
    return int(m.group(1)) if m else 0


def rewrite(text, src_url, base, ua_idx, master):
    out, pending_inf, skip_next = [], None, False
    for line in text.splitlines():
        t = line.strip()
        if not t:
            continue
        if t.startswith("#EXT-X-STREAM-INF:"):
            if master and _height(t) > MAX_HEIGHT:
                skip_next = True
                continue
            out.append(line)
            continue
        if t.startswith("#EXT-X-MEDIA:") and 'URI="' in t:
            m = re.search(r'URI="([^"]+)"', t)
            absu = urllib.parse.urljoin(src_url, m.group(1))
            out.append(t.replace(m.group(1), proxy_link(base, absu, "m3u8", ua_idx)))
            continue
        if t.startswith("#EXT-X-MAP:") and 'URI="' in t:
            m = re.search(r'URI="([^"]+)"', t)
            absu = urllib.parse.urljoin(src_url, m.group(1))
            out.append(t.replace(m.group(1), proxy_link(base, absu, "ts", ua_idx)))
            continue
        if t.startswith("#"):
            out.append(line)
            continue
        if skip_next:
            skip_next = False
            continue
        absu = urllib.parse.urljoin(src_url, t)
        kind = "m3u8" if (master or ".m3u8" in urllib.parse.urlsplit(absu).path
                          or "/hls_playlist/" in absu or "/playlist/" in absu) else "ts"
        out.append(proxy_link(base, absu, kind, ua_idx))
    return "\n".join(out) + "\n"


def _upstream(url, ua_idx, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": CLIENTS[ua_idx]["ua"]})
    return urllib.request.urlopen(req, timeout=timeout)


def _base(h):
    host = (h.headers.get("X-Forwarded-Host") or h.headers.get("Host") or "ytv.serverlele.de").split(",")[0].strip()
    proto = (h.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
    return f"{proto if proto in ('http', 'https') else 'http'}://{host}"


M3U8 = "application/vnd.apple.mpegurl"
NOCACHE = {"Cache-Control": "no-cache"}


# ---------------------------------------------------------------- Routen
LIVE_RE = re.compile(r"^/n8/live/([A-Za-z0-9_-]{11})\.(m3u8|json)$")
HLS_RE = re.compile(r"^/n8/hls/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)\.(m3u8|ts)$")


def r_live(h, path, query, body):
    vid, ext = LIVE_RE.match(path).groups()
    try:
        s = resolve(vid)
    except LiveError as e:
        h.stream_err = str(e)
        if ext == "json":
            return 200, "application/json", json.dumps({"ok": False, "error": str(e)}).encode(), NOCACHE
        return 404, "text/plain; charset=utf-8", str(e).encode(), NOCACHE
    if ext == "json":
        return 200, "application/json", json.dumps(
            {"ok": True, "live": s["live"], "title": s["title"], "client": s["client"]},
            ensure_ascii=False).encode("utf-8"), NOCACHE
    try:
        with _upstream(s["url"], s["ua"]) as r:
            text = r.read().decode("utf-8", "replace")
            src = r.geturl()
    except urllib.error.HTTPError as e:
        _cache.pop(vid, None)          # abgelaufen/gesperrt -> naechstes Mal neu holen
        h.stream_err = f"manifest HTTP {e.code}"
        return 502, "text/plain", f"Manifest HTTP {e.code}".encode(), NOCACHE
    except (urllib.error.URLError, TimeoutError) as e:
        h.stream_err = f"manifest: {e}"
        return 502, "text/plain", b"Manifest nicht erreichbar", NOCACHE
    return 200, M3U8, rewrite(text, src, _base(h), s["ua"], True).encode(), NOCACHE


def r_hls(h, path, query, body):
    sigua, blob, ext = HLS_RE.match(path).groups()
    try:
        url, ua_idx = proxy_target(sigua, blob)
    except (LiveError, ValueError, UnicodeDecodeError):
        return 403, "text/plain", b"forbidden", {}
    try:
        r = _upstream(url, ua_idx, 15 if ext == "m3u8" else 30)
    except urllib.error.HTTPError as e:
        h.stream_err = f"upstream HTTP {e.code}"
        return (404 if e.code in (403, 404, 410) else 502), "text/plain", b"upstream", NOCACHE
    except (urllib.error.URLError, TimeoutError) as e:
        h.stream_err = f"upstream: {e}"
        return 502, "text/plain", b"upstream", NOCACHE
    with r:
        if ext == "m3u8":
            text = r.read().decode("utf-8", "replace")
            master = "#EXT-X-STREAM-INF" in text
            return 200, M3U8, rewrite(text, r.geturl(), _base(h), ua_idx, master).encode(), NOCACHE
        h.send_response(200)
        h.send_header("Content-Type", "video/mp2t")
        ln = r.headers.get("Content-Length")
        if ln:
            h.send_header("Content-Length", ln)
        else:
            h.close_connection = True
        h.send_header("Cache-Control", "no-cache")
        h.end_headers()
        total = 0
        if h.command != "HEAD":
            try:
                while True:
                    buf = r.read(65536)
                    if not buf:
                        break
                    h.wfile.write(buf)
                    total += len(buf)
            except (BrokenPipeError, ConnectionResetError):
                h.close_connection = True
        h.streamed = (200, total)
        return None


def install(routes):
    routes.insert(0, ("GET", HLS_RE, r_hls))
    routes.insert(0, ("GET", LIVE_RE, r_live))
    _log(f"n8live {N8LIVE_VERSION} aktiv: /n8/live/<id>.m3u8 (max. {MAX_HEIGHT}p)")

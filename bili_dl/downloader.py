"""Bilibili download engine built on yt-dlp."""
from __future__ import annotations

import os
import re
import time
import json
import html
import urllib.request
from urllib.parse import urlsplit, urlunsplit, parse_qs
import threading
import http.cookiejar
import subprocess
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from typing import Callable, Optional

import yt_dlp
from yt_dlp.postprocessor.ffmpeg import FFmpegPostProcessor

from .ffmpeg import ffmpeg_dir_for_ytdlp

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
AV_RE = re.compile(r"av(\d+)", re.I)
BILI_HOSTS = ("bilibili.com", "b23.tv", "bili2233.cn", "acg.tv")


@dataclass
class VideoInfo:
    id: str
    title: str
    uploader: str
    duration: float
    webpage_url: str
    is_playlist: bool = False
    playlist_count: int = 0
    thumbnail: str = ""
    playlist_items: list[dict] = field(default_factory=list)


@dataclass
class DownloadResult:
    files: list[str] = field(default_factory=list)
    webpage_url: str = ""
    playlist_file: Optional[str] = None
    error: Optional[str] = None
    cancelled: bool = False


class DownloadCancelled(Exception):
    """Raised when the user stops a download or FFmpeg merge."""


@contextmanager
def _cancelable_ytdlp_processes(cancel_event):
    if cancel_event is None:
        yield
        return
    from yt_dlp.utils import Popen
    original_run = Popen.__dict__["run"]
    original_wait = Popen.wait

    def run(cls, *args, timeout=None, input=None, **kwargs):
        if cancel_event.is_set():
            raise DownloadCancelled()
        if input is not None and kwargs.get("stdin") is None:
            kwargs["stdin"] = subprocess.PIPE
        started = time.monotonic()
        pending_input = input
        with cls(*args, **kwargs) as proc:
            while True:
                if cancel_event.is_set():
                    proc.kill()
                    proc.communicate()
                    raise DownloadCancelled()
                wait = 0.2
                if timeout is not None:
                    remaining = timeout - (time.monotonic() - started)
                    if remaining <= 0:
                        proc.kill()
                        proc.communicate()
                        raise subprocess.TimeoutExpired(proc.args, timeout)
                    wait = min(wait, remaining)
                try:
                    stdout, stderr = proc.communicate(input=pending_input, timeout=wait)
                    default = "" if kwargs.get("text") or kwargs.get("universal_newlines") else b""
                    return stdout or default, stderr or default, proc.returncode
                except subprocess.TimeoutExpired:
                    pending_input = None
                    if timeout is not None and time.monotonic() - started >= timeout:
                        proc.kill()
                        proc.communicate()
                        raise subprocess.TimeoutExpired(proc.args, timeout)

    Popen.run = classmethod(run)

    # FFmpegFD builds its process via the Popen constructor and blocks in
    # wait(), so patching run() alone can't stop external-downloader jobs.
    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if cancel_event.is_set():
                with suppress(Exception):
                    self.kill()  # timeout=0: does not call wait() again
                raise DownloadCancelled()
            step = 0.2
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(self.args, timeout)
                step = min(step, remaining)
            try:
                return original_wait(self, timeout=step)
            except subprocess.TimeoutExpired:
                continue

    Popen.wait = wait
    try:
        yield
    finally:
        Popen.run = original_run
        Popen.wait = original_wait


ProgressCb = Callable[[str, float, Optional[str]], None]  # (status, percent 0-100, speed)
LogCb = Callable[[str], None]

# Per-tick progress lines from yt-dlp's multiline printer would flood the log.
_PROGRESS_LINE_RE = re.compile(r"^\[(download|hlsnative|dashsegments)\]\s+[\d.]+%")
_FFMPEG_EXIT_RE = re.compile(r"ffmpeg(?:\.exe)? exited with code\s+(-?\d+)")


class _YtdlpLogAdapter:
    """Forward yt-dlp messages to the app log, skipping progress ticks."""

    def __init__(self, log_cb: LogCb):
        self._log = log_cb

    def debug(self, msg):
        text = str(msg)
        if text.startswith("[debug] ") or _PROGRESS_LINE_RE.match(text):
            return
        self._log(text)

    def info(self, msg):
        self._log(str(msg))

    def warning(self, msg):
        self._log(f"[warn] {msg}")

    def error(self, msg):
        self._log(str(msg))


# ffmpeg encodes HTTP failures as Windows exit codes: 0xCCCFCB08 is
# AVERROR_HTTP_FORBIDDEN (FFERRTAG(0xF8, '4', '0', '3')).
_FFMPEG_HTTP_HINTS = {
    403: "the server refused the download (forbidden). The video may be "
         "region-locked or need a Bilibili account, the session cookies may "
         "have expired, or Bilibili blocked your network/VPN.",
    404: "the media file was not found. The video may be deleted, "
         "region-locked, or only partially available.",
    412: "Bilibili's anti-bot check rejected the request.",
    429: "Bilibili is rate-limiting your network; wait a few minutes and retry.",
    567: "Bilibili's CDN/WAF blocked the request.",
}


def _http_status_from_ffmpeg_code(code: int) -> Optional[int]:
    tag = code & 0xFFFFFFFF
    if tag & 0x80000000:
        # AVERROR values reach us as the unsigned two's-complement form.
        tag = (0x100000000 - tag) & 0xFFFFFFFF
    if tag & 0xFF != 0xF8:
        return None
    digits = [(tag >> shift) & 0xFF for shift in (8, 16, 24)]
    if any(not 0x30 <= d <= 0x39 for d in digits):
        return None
    status = ((digits[0] - 0x30) * 100 + (digits[1] - 0x30) * 10
              + (digits[2] - 0x30))
    return status if 100 <= status <= 599 else None


def _friendly_error(message: str) -> str:
    match = _FFMPEG_EXIT_RE.search(message)
    if match:
        code = int(match.group(1))
        status = _http_status_from_ffmpeg_code(code)
        if status:
            hint = _FFMPEG_HTTP_HINTS.get(status, "the server rejected the download.")
            return f"ffmpeg download failed: HTTP {status} from Bilibili's media server — {hint}"
        code &= 0xFFFFFFFF
        if code == 0xC0000005:
            return "ffmpeg crashed (access violation, code 0xC0000005). Reinstall ffmpeg and retry."
        if code == 0xC000013A:
            return "ffmpeg was interrupted (code 0xC000013A)."
        return f"ffmpeg failed with exit code {code} while downloading or merging."
    http = re.search(r"HTTP Error (\d{3})", message)
    if http:
        status = int(http.group(1))
        hint = _FFMPEG_HTTP_HINTS.get(status)
        if hint:
            return f"Bilibili refused the download (HTTP {status}) — {hint}"
    return message


def _looks_forbidden(message: str) -> bool:
    match = _FFMPEG_EXIT_RE.search(message)
    if match and _http_status_from_ffmpeg_code(int(match.group(1))) == 403:
        return True
    return "HTTP Error 403" in message or "HTTP 403" in message


# Bilibili's anti-bot returns HTML/412 to bare requests. Visiting the
# homepage sets buvid3/b_nut cookies that yt-dlp needs too.
_app_dir = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".cache"), "BiliDL")
_COOKIE_FILE = os.path.join(_app_dir, "cookies.txt")
_COOKIE_LOCK = threading.Lock()
_COOKIE_TTL = 12 * 3600  # refresh every 12h


def _ensure_cookies(log_cb: Optional[LogCb] = None, force: bool = False) -> Optional[str]:
    with _COOKIE_LOCK:
        return _refresh_cookies(log_cb, force)

def _refresh_cookies(log_cb: Optional[LogCb] = None, force: bool = False) -> Optional[str]:
    """Return a Netscape cookie file with fresh bilibili.com cookies."""
    warn = log_cb or (lambda _msg: None)
    if not force and os.path.exists(_COOKIE_FILE) and (
        time.time() - os.path.getmtime(_COOKIE_FILE) < _COOKIE_TTL
    ):
        return _COOKIE_FILE
    try:
        os.makedirs(_app_dir, exist_ok=True)
        cj = http.cookiejar.MozillaCookieJar(_COOKIE_FILE)
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cj)
        )
        with opener.open(
            urllib.request.Request(
                "https://www.bilibili.com/",
                headers={
                    "User-Agent": UA,
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            ),
            timeout=20,
        ):
            pass
        names = {cookie.name for cookie in cj}
        if not names:
            # Never replace a previous session file with an empty jar.
            warn("[warn] Bilibili returned no session cookies; reusing the "
                 "previous session if present.")
            return _COOKIE_FILE if os.path.exists(_COOKIE_FILE) else None
        if "buvid3" not in names:
            warn("[warn] Bilibili did not issue a buvid3 session cookie; "
                 "downloads may be rejected.")
        cj.save(ignore_discard=True)
        return _COOKIE_FILE
    except Exception as exc:
        warn(f"[warn] Could not refresh Bilibili session cookies: {exc}")
        return _COOKIE_FILE if os.path.exists(_COOKIE_FILE) else None


def is_bilibili_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = (parsed.hostname or "").lower().rstrip(".")
        return (parsed.scheme in ("http", "https") and not parsed.username
                and not parsed.password and any(host == h or host.endswith("." + h) for h in BILI_HOSTS))
    except ValueError:
        return False


def extract_bvid(url: str) -> Optional[str]:
    m = BV_RE.search(url)
    if m:
        return m.group(0)
    m = AV_RE.search(url)
    if m:
        return "av" + m.group(1)
    return None


def normalize_url(url: str) -> str:
    """Canonicalize bilibili URLs.

    Locale prefixes (/en/, /jp/ ...) make yt-dlp's extractor miss and fall
    back to the generic HTML extractor, so rebuild the canonical URL when
    a BV/av id is present. Short links (b23.tv) are left untouched.
    """
    if not is_bilibili_url(url):
        raise ValueError("Enter a valid Bilibili HTTP(S) URL.")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    match = re.fullmatch(r"/(?:[a-z]{2}(?:-[a-zA-Z]{2})?/)?video/(BV[0-9A-Za-z]{10}|av\d+)/?", parsed.path)
    if match and (host == "bilibili.com" or host.endswith(".bilibili.com")):
        return urlunsplit(("https", "www.bilibili.com", "/video/" + match.group(1), parsed.query, ""))
    return url



def _ydl_opts(
    mode: str,
    out_dir: str,
    progress_cb: ProgressCb,
    ffmpeg_loc: Optional[str],
    cancel_event=None,
    log_cb: Optional[LogCb] = None,
) -> dict:
    is_audio = mode == "audio"
    is_playlist = mode == "playlist"

    if is_playlist:
        # comma-separated fields = fallback chain; | only takes literals
        # Keep Windows paths short enough for VLC and other players.
        outtmpl = os.path.join(
            out_dir,
            "%(playlist_title).40s",
            "%(playlist_index)02d - %(title).70s [%(id)s].%(ext)s",
        )
    else:
        outtmpl = os.path.join(
            out_dir,
            "%(uploader|Unknown)s",
            "%(title)s [%(id)s].%(ext)s",
        )

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": not is_playlist,
        "outtmpl": outtmpl,
        "format": "bestaudio/best" if is_audio else ("bestvideo*+bestaudio/best" if ffmpeg_loc else "best"),
        "merge_output_format": "mp4" if not is_audio else None,
        # NOTE: do not set Referer here — the extractor sets the correct
        # per-request Referer (video page URL); a global one breaks CDN auth (HTTP 567)
        "cookiefile": _ensure_cookies(log_cb),
        "logger": _YtdlpLogAdapter(log_cb) if log_cb else None,
        "retries": 5,
        "fragment_retries": 5,
        "continuedl": True,
        "socket_timeout": 30,
        "windowsfilenames": True,
        "progress_hooks": [
            lambda d: _progress(progress_cb, d, cancel_event)
        ],
    }

    if is_audio:
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "320",
        }]

    if ffmpeg_loc:
        opts["ffmpeg_location"] = ffmpeg_loc
        # Bilibili's CDN/WAF blocks yt-dlp's native downloader (HTTP 567);
        # ffmpeg's HTTP client works fine, so route downloads through it.
        opts["external_downloader"] = {"http": "ffmpeg", "https": "ffmpeg"}
        opts["external_downloader_args"] = {
            "ffmpeg": ["-nostdin", "-loglevel", "error", "-stats_period", "0.5"]
        }

    return opts


def _progress(cb: ProgressCb, d: dict, cancel_event=None):
    if cancel_event is not None and cancel_event.is_set():
        raise DownloadCancelled()
    info = d.get("info_dict") or {}
    index = info.get("playlist_index") or info.get("playlist_autonumber")
    count = info.get("playlist_count") or info.get("n_entries")
    title = (info.get("title") or "").strip()
    current = None
    if index:
        current = f"Video {index}/{count or '?'}"
        if title:
            current += f" — {title[:55]}"
    speed = d.get("_speed_str") or d.get("speed_str") or ""
    detail = " · ".join(part for part in (current, speed) if part) or None
    if d.get("status") == "downloading":
        total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
        downloaded = d.get("downloaded_bytes") or 0
        pct = (downloaded / total * 100) if total else 0.0
        cb("downloading", pct, detail)
    elif d.get("status") == "finished":
        cb("processing", 100.0, detail)


def probe(url: str, log_cb: Optional[LogCb] = None) -> VideoInfo:
    """Fetch metadata for a single video or a playlist (first entry title)."""
    url = normalize_url(url)
    opts = {
        "quiet": True,
        "no_warnings": True,
        "logger": _YtdlpLogAdapter(log_cb) if log_cb else None,
        "noplaylist": False,
        "extract_flat": "in_playlist",
        "socket_timeout": 30,
        "cookiefile": _ensure_cookies(log_cb),
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if not isinstance(info, dict):
        raise RuntimeError("No video information returned.")
    entries = [e for e in (info.get("entries") or []) if isinstance(e, dict)]
    first = entries[0] if entries else info
    is_playlist = bool(entries) or info.get("_type") == "playlist"
    playlist_items = []
    for entry in entries:
        entry_url = entry.get("webpage_url") or entry.get("url") or ""
        entry_id = str(entry.get("id") or "")
        video_id = extract_bvid(entry_url) or extract_bvid(entry_id)
        if not video_id:
            continue
        query = parse_qs(urlsplit(entry_url).query)
        page = int((query.get("p") or ["1"])[0])
        part = re.search(r"_p(\d+)$", entry_id)
        if page == 1 and part:
            page = int(part.group(1))
        playlist_items.append({"id": video_id, "page": page, "title": entry.get("title") or video_id,
                               "url": entry_url or f"https://www.bilibili.com/video/{video_id}"})

    return VideoInfo(
        id=str(info.get("id") or first.get("id") or ""),
        title=info.get("title") or first.get("title") or "Unknown",
        uploader=info.get("uploader") or first.get("uploader") or "",
        duration=float(info.get("duration") or first.get("duration") or 0),
        webpage_url=info.get("webpage_url") or first.get("webpage_url") or url,
        is_playlist=is_playlist,
        playlist_count=len(entries) if entries else 0,
        thumbnail=info.get("thumbnail") or first.get("thumbnail") or "",
        playlist_items=playlist_items,
    )


def download(
    url: str,
    mode: str,
    out_dir: str,
    progress_cb: ProgressCb,
    ffmpeg_loc: Optional[str] = None,
    cancel_event=None,
    log_cb: Optional[LogCb] = None,
) -> DownloadResult:
    """Download video/audio/playlist. mode: 'video' | 'audio' | 'playlist'."""
    result = DownloadResult()
    try:
        if mode not in {"video", "audio", "playlist"}:
            raise ValueError("Unknown download mode.")
        url = normalize_url(url)
        ffmpeg_loc = ffmpeg_loc or ffmpeg_dir_for_ytdlp()
        opts = _ydl_opts(mode, out_dir, progress_cb, ffmpeg_loc, cancel_event, log_cb)
        info = None
        try:
            info = _extract(opts, url, ffmpeg_loc, cancel_event)
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise
            error = str(exc)
            if opts.get("external_downloader") and _FFMPEG_EXIT_RE.search(error):
                # ffmpeg is preferred because Bilibili's CDN rejects yt-dlp's
                # HTTP client; still, retry natively so the user gets
                # yt-dlp's own error when ffmpeg fails.
                if log_cb:
                    log_cb(f"[warn] {_friendly_error(error)}")
                    log_cb("[warn] ffmpeg could not download the stream; "
                           "retrying with yt-dlp's built-in downloader")
                native_opts = {k: v for k, v in opts.items()
                               if k not in ("external_downloader", "external_downloader_args")}
                try:
                    info = _extract(native_opts, url, ffmpeg_loc, cancel_event)
                except Exception as native_exc:
                    if cancel_event is not None and cancel_event.is_set():
                        raise
                    if not (_looks_forbidden(error) or _looks_forbidden(str(native_exc))):
                        raise
            elif not _looks_forbidden(error):
                raise
        if info is None:
            # Both engines were refused by the CDN: the signed media URLs or
            # the anonymous session may have expired. Refresh once.
            if log_cb:
                log_cb("[warn] Bilibili refused the download (HTTP 403); "
                       "refreshing the anonymous session and retrying once")
            _ensure_cookies(log_cb, force=True)
            fresh_opts = _ydl_opts(mode, out_dir, progress_cb, ffmpeg_loc,
                                   cancel_event, log_cb)
            info = _extract(fresh_opts, url, ffmpeg_loc, cancel_event)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelled()
        if not isinstance(info, dict):
            raise RuntimeError("No download result returned.")
        items = _collect_media(info, out_dir, mode)
        if not items:
            raise RuntimeError("No completed media file was reported by yt-dlp.")
        result.files = [item["path"] for item in items]
        result.webpage_url = items[0].get("webpage_url") or info.get("webpage_url") or url
        if mode == "playlist" and len(items) > 1:
            result.playlist_file = _write_m3u(items, info, out_dir)
    except Exception as exc:
        if cancel_event is not None and cancel_event.is_set():
            result.cancelled = True
        else:
            result.error = _friendly_error(str(exc))
    return result


def _extract(opts: dict, url: str, ffmpeg_loc: Optional[str], cancel_event):
    token = None
    if ffmpeg_loc:
        token = FFmpegPostProcessor._ffmpeg_location.set(ffmpeg_loc)
    try:
        with _cancelable_ytdlp_processes(cancel_event):
            with yt_dlp.YoutubeDL(opts) as ydl:
                return ydl.extract_info(url, download=True)
    finally:
        if token is not None:
            FFmpegPostProcessor._ffmpeg_location.reset(token)


def _collect_media(info: dict, out_dir: str, mode: str) -> list[dict]:
    """Use only paths returned for this job; never scan unrelated downloads."""
    items = []
    seen = set()
    root = os.path.realpath(out_dir)
    extensions = {".mp3"} if mode == "audio" else {".mp4", ".mkv", ".webm", ".mov", ".flv"}

    def collect(entry):
        if not isinstance(entry, dict):
            return
        if entry.get("entries") is not None:
            for child in entry["entries"]:
                collect(child)
            return
        downloads = entry.get("requested_downloads") or []
        paths = [d.get("filepath") for d in downloads if isinstance(d, dict)]
        paths += [entry.get("filepath"), entry.get("_filename")]
        if mode == "audio":
            paths = [os.path.splitext(p)[0] + ".mp3" for p in paths if p] + paths
        for path in paths:
            if not path:
                continue
            path = os.path.realpath(path)
            try:
                inside = os.path.normcase(os.path.commonpath([root, path])) == os.path.normcase(root)
            except ValueError:
                inside = False
            if not inside or not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in extensions:
                continue
            if path not in seen:
                seen.add(path)
                items.append({"path": path, "title": entry.get("title") or os.path.basename(path),
                              "duration": entry.get("duration") or 0, "webpage_url": entry.get("webpage_url")})
            break
    collect(info)
    return items


def write_playlist_player_page(info: VideoInfo, out_dir: str) -> Optional[str]:
    """Create a local page that plays playlist entries in Bilibili's embed player."""
    if not info.playlist_items:
        return None
    os.makedirs(out_dir, exist_ok=True)
    page_path = os.path.join(out_dir, f"{_sanitize(info.title, 55)} - browser player.html")
    items_json = json.dumps(info.playlist_items, ensure_ascii=False)
    items_json = items_json.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(info.title)} — BiliDL Playlist</title>
<style>
:root{{color-scheme:dark;font:16px Segoe UI,Arial,sans-serif;background:#0f1115;color:#eee}}
body{{max-width:1100px;margin:32px auto;padding:0 20px}}h1{{font-size:24px}}
.controls{{display:flex;gap:10px;align-items:center;margin:18px 0}}
select,button{{background:#20242d;color:#eee;border:1px solid #383e49;border-radius:8px;padding:10px}}
select{{flex:1;min-width:0}}button{{cursor:pointer}}
#now{{color:#aaa;margin:12px 0}}iframe{{width:100%;aspect-ratio:16/9;border:0;border-radius:12px;background:#000}}
a{{color:#fb7299}}
</style></head><body>
<h1>{html.escape(info.title)}</h1>
<div class="controls"><button id="prev">Previous</button><select id="video"></select><button id="next">Next</button></div>
<div id="now"></div><iframe id="player" allow="autoplay; encrypted-media; picture-in-picture; fullscreen" allowfullscreen></iframe>
<p><a id="original" target="_blank" rel="noopener">Open this video on Bilibili</a></p>
<script>
const items={items_json};
const select=document.getElementById('video');
for(let i=0;i<items.length;i++){{const o=document.createElement('option');o.value=i;o.textContent=String(i+1).padStart(2,'0')+' · '+items[i].title;select.appendChild(o);}}
function play(i){{i=(i+items.length)%items.length;select.value=i;const v=items[i];const q=new URLSearchParams({{p:String(v.page),autoplay:'0',danmaku:'0'}});if(v.id.startsWith('BV'))q.set('bvid',v.id);else q.set('aid',v.id.slice(2));document.getElementById('player').src='https://player.bilibili.com/player.html?'+q.toString();document.getElementById('now').textContent='Video '+(i+1)+' of '+items.length+' — '+v.title;document.getElementById('original').href=v.url;}}
select.addEventListener('change',()=>play(Number(select.value)));document.getElementById('prev').onclick=()=>play(Number(select.value)-1);document.getElementById('next').onclick=()=>play(Number(select.value)+1);play(0);
</script></body></html>"""
    try:
        with open(page_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(page)
        return page_path
    except OSError:
        return None


def _write_m3u(items: list[dict], info: dict, out_dir: str) -> Optional[str]:
    """Write a UTF-8 M3U8 playlist next to the downloaded files."""
    if not items:
        return None
    folder = os.path.dirname(items[0]["path"])
    if any(os.path.dirname(i["path"]) != folder for i in items):
        return None
    title = _sanitize(
        info.get("playlist_title") or info.get("title") or "playlist"
    )
    m3u_path = os.path.join(folder, f"{title}.m3u8")
    try:
        with open(m3u_path, "w", encoding="utf-8-sig", newline="\n") as f:
            f.write("#EXTM3U\n")
            for it in items:
                dur = int(it.get("duration") or -1)
                name = (it.get("title") or "").replace("\n", " ").replace("\r", " ").strip()
                f.write(f"#EXTINF:{dur},{name}\n")
                relative_path = os.path.relpath(it["path"], folder).replace("\\", "/")
                f.write(relative_path + "\n")
        return m3u_path
    except OSError:
        return None


def _sanitize(name: str, max_len: int = 80) -> str:
    name = re.sub(r'[<>:"/\\|?*]', "", name).strip().strip(".")
    return name[:max_len] or "download"

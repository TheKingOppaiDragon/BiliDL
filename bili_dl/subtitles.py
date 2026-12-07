"""Subtitle pipeline for Bilibili videos.

Flow:
1. Try to fetch existing subtitles via the Bilibili player API
   (AI-generated Chinese subs or CC tracks).
2. If none exist (or user asked for it), transcribe the audio locally
   with faster-whisper.
3. Translate Chinese -> English (Google, MyMemory, DeepL or Microsoft
   via deep-translator).
4. Write .srt / .ass files and optionally embed them with ffmpeg.
"""
from __future__ import annotations

import json
import math
import subprocess
import tempfile
import time
import os
import re
import urllib.parse
import urllib.request
import http.cookiejar
from dataclasses import dataclass
from typing import Callable, Optional

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": "https://www.bilibili.com/",
    "Origin": "https://www.bilibili.com",
}

# Bilibili's API rejects bare requests (HTTP 412); visiting the homepage
# first sets the buvid3/b_nut cookies that the API expects.
_CJ = http.cookiejar.CookieJar()
_OPENER = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_CJ))
_warmed = False


def _warmup():
    global _warmed
    if _warmed:
        return
    try:
        with _OPENER.open(
            urllib.request.Request("https://www.bilibili.com/", headers={"User-Agent": UA}),
            timeout=20,
        ):
            pass
    except Exception:
        pass
    _warmed = True

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
AV_RE = re.compile(r"av(\d+)", re.I)


@dataclass
class Cue:
    start: float  # seconds
    end: float
    text: str


# ---------------------------------------------------------------- API helpers

def _get_json(url: str, params: dict | None = None) -> dict:
    _warmup()
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=HEADERS)
    with _OPENER.open(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _extract_ids(url_or_id: str) -> tuple[Optional[str], Optional[str]]:
    """Return (bvid, aid_or_None) from a URL or raw id."""
    m = BV_RE.search(url_or_id)
    if m:
        return m.group(0), None
    m = AV_RE.search(url_or_id)
    if m:
        return None, m.group(1)
    if url_or_id.isdigit():
        return None, url_or_id
    return None, None


def get_cid(bvid: Optional[str], aid: Optional[str], page: int = 1) -> Optional[int]:
    data = get_view_info(bvid, aid)
    if page > 1:
        return next((p.get("cid") for p in data.get("pages", []) if p.get("page") == page), None)
    return data.get("cid")


def get_view_info(bvid: Optional[str], aid: Optional[str]) -> dict:
    if bvid:
        data = _get_json(
            "https://api.bilibili.com/x/web-interface/view", {"bvid": bvid}
        )
    elif aid:
        data = _get_json(
            "https://api.bilibili.com/x/web-interface/view", {"aid": aid}
        )
    else:
        return {}
    if data.get("code") != 0:
        return {}
    return data.get("data") or {}


def fetch_subtitle_list(bvid: Optional[str], aid: Optional[str], cid: int) -> list[dict]:
    """Return list of subtitle tracks: [{lan, lan_doc, url}]."""
    params = {"bvid": bvid, "cid": cid} if bvid else {"aid": aid, "cid": cid}
    url = "https://api.bilibili.com/x/player/v2"
    try:
        data = _get_json(url, params)
    except Exception:
        data = {}
    if data.get("code") != 0 or not (data.get("data") or {}).get("subtitle"):
        # fallback endpoint
        try:
            data = _get_json(
                "https://api.bilibili.com/x/player/wbi/v2", params
            )
        except Exception:
            return []
    sub = ((data.get("data") or {}).get("subtitle") or {})
    return sub.get("subtitles") or []


def download_subtitle_json(sub_url: str) -> list[Cue]:
    """Download a Bilibili subtitle JSON and return cues."""
    if sub_url.startswith("//"):
        sub_url = "https:" + sub_url
    req = urllib.request.Request(sub_url, headers=HEADERS)
    with _OPENER.open(req, timeout=30) as r:
        payload = json.loads(r.read().decode("utf-8"))
    cues = []
    for item in payload.get("body") or []:
        try:
            start, end = float(item["from"]), float(item["to"])
            text = str(item["content"]).strip()
            if math.isfinite(start) and math.isfinite(end) and 0 <= start < end and text:
                cues.append(Cue(start, end, text))
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(cues, key=lambda cue: cue.start)


def pick_chinese_track(tracks: list[dict]) -> Optional[dict]:
    """Prefer AI zh track, then any zh/zh-Hans track."""
    if not tracks:
        return None
    def score(t):
        lan = (t.get("lan") or "").lower()
        doc = (t.get("lan_doc") or "").lower()
        if "ai-zh" in lan or "ai-zh" in doc:
            return 0
        if "zh" in lan or "zh" in doc:
            return 1
        return 2
    tracks = sorted(tracks, key=score)
    return tracks[0] if score(tracks[0]) < 2 else None


# ---------------------------------------------------------------- writers

def _ts(seconds: float) -> str:
    total = max(0, round(seconds * 1000))
    h, rem = divmod(total, 3600000)
    m, rem = divmod(rem, 60000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def cues_to_srt(cues: list[Cue]) -> str:
    lines = []
    for i, c in enumerate(cues, 1):
        lines.append(str(i))
        lines.append(f"{_ts(c.start)} --> {_ts(c.end)}")
        lines.append(c.text.strip())
        lines.append("")
    return "\n".join(lines)


def cues_to_ass(cues: list[Cue], title: str = "English") -> str:
    header = (
        "[Script Info]\n"
        "Title: BiliDL English Subtitles\n"
        "ScriptType: v4.00+\n"
        "PlayResX: 1280\nPlayResY: 720\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Default,Arial,42,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,2,1,2,40,40,30,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    lines = [header]
    for c in cues:
        start = _ass_ts(c.start)
        end = _ass_ts(c.end)
        text = c.text.strip().replace("\n", "\\N")
        lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{text}\n")
    return "".join(lines)


def _ass_ts(seconds: float) -> str:
    total = max(0, round(seconds * 100))
    h, rem = divmod(total, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


# ---------------------------------------------------------------- translate

TRANSLATORS = {
    "google": "Google (free)",
    "mymemory": "MyMemory (free)",
    "deepl": "DeepL (API key)",
    "microsoft": "Microsoft (API key)",
}


def _engine_languages(engine: str, source: str, target: str) -> tuple[str, str]:
    """Map zh/en codes to what each translator expects."""
    if engine == "mymemory":
        src = "zh-CN" if source.lower().startswith("zh") else source
        return (src, "en-GB" if target.lower().startswith("en") else target)
    if engine == "deepl":
        return ("zh" if source.lower().startswith("zh") else source,
                "en" if target.lower().startswith("en") else target)
    if engine == "microsoft":
        return ("zh-hans" if source.lower().startswith("zh") else source, "en")
    return (source, target)


def make_translator(
    engine: str,
    source: str = "zh-CN",
    target: str = "en",
    api_key: Optional[str] = None,
    region: Optional[str] = None,
):
    """Build a deep-translator engine; raises RuntimeError with a friendly message."""
    engine = (engine or "google").lower()
    if engine == "google":
        from deep_translator import GoogleTranslator
        try:
            return GoogleTranslator(source=source, target=target)
        except Exception:
            return GoogleTranslator(source="auto", target=target)
    src, tgt = _engine_languages(engine, source, target)
    try:
        if engine == "mymemory":
            from deep_translator import MyMemoryTranslator
            return MyMemoryTranslator(source=src, target=tgt)
        if engine == "deepl":
            if not api_key:
                raise RuntimeError("DeepL needs a free API key — add it in Settings.")
            from deep_translator import DeeplTranslator
            return DeeplTranslator(source=src, target=tgt, api_key=api_key, use_free_api=True)
        if engine == "microsoft":
            if not api_key:
                raise RuntimeError("Microsoft Translator needs a free API key — add it in Settings.")
            from deep_translator import MicrosoftTranslator
            return MicrosoftTranslator(source=src, target=tgt, api_key=api_key, region=region or None)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"{TRANSLATORS.get(engine, engine)} is unavailable: {exc}") from exc
    raise RuntimeError(f"Unknown translator: {engine}")


def _group_cues(cues: list[Cue], max_chars: int, max_items: int = 25) -> list[list[Cue]]:
    """Pack cues into numbered batches without exceeding a translator's size limit."""
    groups: list[list[Cue]] = []
    current: list[Cue] = []
    size = 0
    for cue in cues:
        step = len(cue.text) + len(str(len(current) + 1)) + 2
        if current and (size + step > max_chars or len(current) >= max_items):
            groups.append(current)
            current, size = [], 0
            step = len(cue.text) + 3
        current.append(cue)
        size += step
    if current:
        groups.append(current)
    return groups


def translate_cues(
    cues: list[Cue],
    source: str = "zh-CN",
    target: str = "en",
    progress_cb: Optional[Callable[[int, int], None]] = None,
    engine: str = "google",
    api_key: Optional[str] = None,
    region: Optional[str] = None,
) -> list[Cue]:
    """Translate cue texts. Batches cues to reduce API calls."""
    if source.lower().split("-")[0] == target.lower().split("-")[0]:
        return cues
    translator = make_translator(engine, source, target, api_key, region)
    name = TRANSLATORS.get(engine, engine)
    max_chars = 450 if engine == "mymemory" else 4500
    # Google's unofficial endpoint allows ~5 requests/second; pace per-line
    # fallbacks so a large batch cannot trigger HTTP 429.
    pause = {"google": 0.3, "mymemory": 0.1}.get(engine, 0)
    try:
        from deep_translator.exceptions import TooManyRequests as _RateLimited
    except Exception:
        _RateLimited = ()

    def call(text: str) -> str:
        delay = 2.0
        for attempt in range(3):
            try:
                return translator.translate(text)
            except _RateLimited:
                if attempt == 2:
                    raise RuntimeError(
                        f"{name} rate limit reached (HTTP 429). "
                        "Wait a minute or choose another translator."
                    )
                time.sleep(delay)
                delay = min(delay * 2, 8)
        raise RuntimeError(f"{name} did not return a translation.")

    out: list[Cue] = []
    total = len(cues)
    seen = 0

    for batch in _group_cues(cues, max_chars):
        texts = [c.text for c in batch]
        # numbered batch keeps line alignment
        numbered = "\n".join(f"{j + 1}. {t}" for j, t in enumerate(texts))
        parts = None
        try:
            parts = _split_numbered(call(numbered), len(texts))
        except RuntimeError:
            raise
        except Exception:
            parts = None

        if parts is None or len(parts) != len(texts):
            # per-line fallback, paced to stay under the request limit
            parts = []
            for idx, t in enumerate(texts):
                try:
                    line = call(t)
                except RuntimeError:
                    raise
                except Exception as exc:
                    raise RuntimeError(
                        f"Translation with {name} failed: {exc}"
                    ) from exc
                if not line:
                    raise RuntimeError("Translation returned an empty subtitle.")
                parts.append(line)
                if pause and idx < len(texts) - 1:
                    time.sleep(pause)

        for c, t in zip(batch, parts):
            out.append(Cue(c.start, c.end, t))
        seen += len(batch)
        if progress_cb:
            progress_cb(seen, total)
    return out


def _split_numbered(translated: str, n: int) -> Optional[list[str]]:
    """Split '1. foo\n2. bar' back into a list, tolerant of formatting."""
    if not isinstance(translated, str):
        return None
    lines = [l for l in translated.split("\n") if l.strip()]
    parts: list[str] = []
    buf: list[str] = []
    expected = 1
    for line in lines:
        m = re.match(r"^\s*(\d+)[.)]\s*(.*)$", line)
        if m and int(m.group(1)) == expected:
            if buf:
                parts.append(" ".join(buf).strip())
                buf = []
            buf.append(m.group(2))
            expected += 1
        elif not buf or m:
            return None
        else:
            buf.append(line)
    if buf:
        parts.append(" ".join(buf).strip())
    if expected != n + 1 or len(parts) != n or not all(parts):
        return None
    return parts


# ---------------------------------------------------------------- whisper

def transcribe_to_cues(
    audio_path: str,
    model_size: str = "small",
    progress_cb: Optional[Callable[[float], None]] = None,
) -> tuple[list[Cue], str]:
    """Transcribe audio with faster-whisper. Returns (cues, detected_language)."""
    from faster_whisper import WhisperModel
    import av
    original_open = av.open

    def compatible_open(*args, **kwargs):
        kwargs.pop("metadata_errors", None)
        return original_open(*args, **kwargs)

    def run(device, compute):
        model = WhisperModel(model_size, device=device, compute_type=compute)
        segments, info = model.transcribe(audio_path, beam_size=5, vad_filter=True)
        cues = []
        for seg in segments:
            if seg.text.strip():
                cues.append(Cue(seg.start, seg.end, seg.text.strip()))
            if progress_cb:
                progress_cb(seg.end)
        return cues, info.language or ""

    av.open = compatible_open
    try:
        try:
            import ctranslate2
            gpu = ctranslate2.get_cuda_device_count() > 0
        except Exception:
            gpu = False
        if gpu:
            try:
                return run("cuda", "float16")
            except (RuntimeError, OSError):
                pass
        return run("cpu", "int8")
    finally:
        av.open = original_open


# ---------------------------------------------------------------- embed

def embed_subtitles(
    video_path: str, sub_path: str, ffmpeg: str
) -> Optional[str]:
    """Create a separate subtitled file, retaining the original media."""
    ext = os.path.splitext(video_path)[1].lower()
    if ext not in (".mp4", ".mkv", ".webm"):
        return None
    output_ext = ".mkv" if ext == ".webm" else ext
    codec = "mov_text" if ext == ".mp4" else "srt"
    out_path = os.path.splitext(video_path)[0] + "_subs" + output_ext
    fd, temp_path = tempfile.mkstemp(suffix=output_ext, dir=os.path.dirname(os.path.abspath(video_path)))
    os.close(fd)
    cmd = [ffmpeg, "-nostdin", "-y", "-i", video_path, "-i", sub_path,
           "-map", "0:v?", "-map", "0:a?", "-map", "1:0", "-c", "copy",
           "-c:s", codec, "-metadata:s:s:0", "language=eng", temp_path]
    try:
        subprocess.run(cmd, check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        os.replace(temp_path, out_path)
        return out_path
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

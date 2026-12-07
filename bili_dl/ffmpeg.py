"""Locate FFmpeg or install the Windows essentials binaries safely."""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

FFMPEG_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
# gyan.dev occasionally resets connections (WinError 10054); BtbN mirrors the
# same binaries on GitHub releases.
FFMPEG_URLS = (
    FFMPEG_URL,
    "https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-win64-gpl.zip",
)


def _base_dir() -> Path:
    return Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]


def _install_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "BiliDL" / "ffmpeg"


def find_ffmpeg() -> str | None:
    exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    for folder in (_install_dir(), _base_dir() / "ffmpeg", _base_dir() / "bin", _base_dir()):
        candidate = folder / exe
        if candidate.is_file():
            return str(candidate)
        if folder != _base_dir() and folder.is_dir():
            for candidate in folder.rglob(exe):
                if candidate.is_file():
                    return str(candidate)
    return shutil.which(exe)


def ffmpeg_dir_for_ytdlp() -> str | None:
    exe = find_ffmpeg()
    return os.path.dirname(exe) if exe else None


def _extract_binaries(archive: Path, destination: Path) -> None:
    """Copy only the expected binaries, never arbitrary archive paths."""
    with zipfile.ZipFile(archive) as zf:
        for name in ("ffmpeg.exe", "ffprobe.exe"):
            matches = [i for i in zf.infolist() if not i.is_dir() and i.filename.endswith("/bin/" + name)]
            if len(matches) != 1:
                raise RuntimeError(f"FFmpeg archive is missing a unique {name}.")
            with zf.open(matches[0]) as src, (destination / name).open("wb") as dst:
                shutil.copyfileobj(src, dst)


def _download_archive(url: str, archive: Path, progress_cb=None) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "BiliDL/1.1"})
    with urllib.request.urlopen(req, timeout=30) as resp, archive.open("wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        while chunk := resp.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if progress_cb:
                progress_cb(done, total)
        if total and done != total:
            raise RuntimeError("Incomplete FFmpeg download.")


def download_ffmpeg(progress_cb=None) -> str:
    if os.name != "nt":
        raise RuntimeError("Automatic FFmpeg installation is available on Windows only.")
    target = _install_dir()
    target.mkdir(parents=True, exist_ok=True)
    errors = []
    with tempfile.TemporaryDirectory(dir=target) as folder:
        staging = Path(folder)
        archive = staging / "ffmpeg.zip"
        for url in FFMPEG_URLS:
            for _attempt in range(2):
                try:
                    _download_archive(url, archive, progress_cb)
                    _extract_binaries(archive, staging)
                    for name in ("ffprobe.exe", "ffmpeg.exe"):
                        os.replace(staging / name, target / name)
                    return str(target / "ffmpeg.exe")
                except Exception as exc:
                    errors.append(f"{url.split('/')[2]}: {exc}")
                    archive.unlink(missing_ok=True)
    raise RuntimeError(
        "Could not download FFmpeg from any mirror: " + "; ".join(errors[-3:])
    )

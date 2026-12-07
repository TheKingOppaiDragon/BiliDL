<p align="center">
  <img src="assets/readme-banner.svg" alt="BiliDL — Bilibili downloader for Windows" width="100%">
</p>

<p align="center">
  <a href="https://github.com/TheKingOppaiDragon/BiliDL/stargazers"><img src="https://img.shields.io/github/stars/TheKingOppaiDragon/BiliDL?style=flat&color=fb7299" alt="GitHub stars"></a>
  <a href="https://github.com/TheKingOppaiDragon/BiliDL/network/members"><img src="https://img.shields.io/github/forks/TheKingOppaiDragon/BiliDL?style=flat&color=fb7299" alt="GitHub forks"></a>
  <img src="https://img.shields.io/badge/platform-Windows-3776AB?logo=windows&logoColor=white" alt="Windows">
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12 or newer">
</p>

<p align="center"><strong>A focused desktop app for Bilibili videos, playlists, audio, and English subtitles.</strong></p>

## What it does

- **Download video** at the best format available to your session; FFmpeg combines separate video and audio streams.
- **Download audio** as MP3.
- **Download playlists** one video at a time, with the current item shown in the app. Completed videos stay available if you stop a playlist.
- **Play a playlist in your browser** using Bilibili’s embedded player, without downloading the playlist.
- **Create VLC playlists** in UTF-8 M3U8 format after playlist downloads.
- **Create English subtitles** for individual videos. BiliDL uses available Chinese subtitles, or transcribes locally with Whisper, then translates to English with Google, MyMemory, DeepL, or Microsoft.
- **Stop an active job** from the main window.
- **Welcome guide and settings** help you get started and reopen the tutorial whenever you need it.

## Getting started

### Build the Windows app

Install 64-bit Python 3.12 or newer, then run `build.bat`. The app is created as a portable folder at `dist\BiliDL\` (run `dist\BiliDL\BiliDL.exe`) and packed into `dist\BiliDL-portable.zip` for sharing. Extract the ZIP and run `BiliDL.exe` from inside the extracted folder; the folder build starts in about a second, unlike a single-file build which extracts itself on every launch.

To run from source instead:

```bat
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe app.py
```

### Download a video or playlist

1. Paste a Bilibili video or playlist URL and select **Check**.
2. Choose **Video**, **Audio only**, or **Playlist**.
3. For a playlist, use **Play in browser** to view it without downloading, or select **Download** to save each video locally.
4. Use **Stop** to cancel the current download or FFmpeg merge. Already completed files are kept.
5. Find saved media with **Open output folder**. Downloaded playlists also include an `.m3u8` file for VLC.

### Add English subtitles

For an individual video, enable **Translate Chinese subtitles → English**. If Bilibili has no usable subtitle track, BiliDL can run Whisper locally. **Embed into video file** creates a separate subtitled copy and keeps the original media. The **Translator** menu offers Google and MyMemory without a key; DeepL and Microsoft use free API keys entered under **Settings**.

## Requirements and notes

- Windows 10 or 11 and Python 3.12+ to build from source.
- FFmpeg is recommended for maximum available video quality, audio/video merging, and MP3 extraction. The app can install its Windows essentials build from gyan.dev, falling back to the BtbN GitHub mirror if the download fails.
- BiliDL’s browser playlist uses Bilibili’s external player. The video owner’s restrictions, region availability, and Bilibili account requirements still apply; playback quality cannot be unlocked by the app.
- Playlist subtitles are not supported. Subtitle translation sends subtitle text to the selected translator (Google, MyMemory, DeepL or Microsoft); DeepL and Microsoft require a free API key entered in Settings. Keys stay in the local settings file. Whisper transcription runs locally; its model is downloaded on first use.
- BiliDL stores its anonymous Bilibili session cookies and app settings under `%LOCALAPPDATA%\BiliDL`.
- Only download content you are authorized to save. BiliDL is not affiliated with Bilibili.

## Development

Install dependencies with `python -m pip install -r requirements.txt`. Run the local regression suite with:

```bat
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## License

No license file is included yet. All rights remain with the author; please ask before reusing or redistributing this project.

## Support

Found a bug or have an idea? [Open an issue](https://github.com/TheKingOppaiDragon/BiliDL/issues).



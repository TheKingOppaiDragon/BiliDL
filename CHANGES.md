# 1.1.4

- Added a translator picker for subtitles: Google (default) and MyMemory need no key; DeepL Free and Microsoft Translator use free API keys entered in Settings. Translation still runs after the media download, so it does not slow the transfer.
- Google Translate rate limits (HTTP 429) no longer fail the job: per-line requests are paced, 429s back off and retry, and if Google stays blocked BiliDL falls back to MyMemory automatically.
- Added the DeepL/Microsoft key and region fields to Settings; keys and the chosen translator are stored locally in `settings.json`.
- Updated the in-app tutorial and README with the translator options and API-key setup.
- Restored the delayed icon application removed during the startup cleanup: the taskbar and titlebar icons show BiliDL again in the portable build. The Windows AppUserModelID is now unique to BiliDL.
- FFmpeg install now retries and falls back to the BtbN GitHub mirror when gyan.dev drops the connection (WinError 10054).
- When Bilibili's media CDN answers HTTP 403 from both downloaders, BiliDL refreshes the anonymous session cookies and retries once; native "HTTP Error 403" messages get the same plain-language explanation as ffmpeg's.
- Switched the Windows build to a portable folder (`dist\BiliDL\BiliDL.exe`) packed as `dist\BiliDL-portable.zip`: startup is no longer dominated by unpacking a 115 MB single-file exe on every launch.
- Trimmed startup work: the window icon is applied once instead of three times, and the windowed build no longer calls `print` where stdout does not exist.
- Decode ffmpeg exit codes into plain-language errors: AVERROR HTTP values (e.g. `3436169992` = HTTP 403) now explain that Bilibili refused the media request and suggest a retry, cookie refresh or different network; common Windows crash codes are named too.
- Forward yt-dlp warnings and errors into the in-app log (progress ticks filtered); warnings are no longer lost in the windowed build where stderr does not exist.
- When the ffmpeg downloader fails, retry once with yt-dlp's built-in downloader and show its error if the retry also fails.
- Log cookie-refresh failures and missing `buvid3`; an empty cookie response no longer overwrites a previously saved session file.
- Stop now also cancels downloads running through the external ffmpeg downloader (previously only yt-dlp's own child processes were killed).

Validation: 22 offline regression tests passed (1 skipped without FFmpeg on PATH); live MyMemory zh->en translation, GUI settings persistence and frozen-exe startup verified manually. No live Bilibili download was performed for this change.

# Source review — 1.1.0

- Replaced the active asset ICO with the exact supplied icon; removed redundant root copy; regenerated the PNG fallback; included both assets in PyInstaller; set Windows AppUserModelID before creating the window.
- Validated actual HTTP(S) hosts rather than accepting arbitrary URLs containing Bilibili text; retained multipart query parameters when normalizing URLs.
- Removed the silent 100-item playlist limit; preserved result order and stopped falling back to an unrestricted scan of the output directory. Empty media results now fail rather than report success.
- Moved anonymous cookie cache and FFmpeg install to a per-user writable directory. FFmpeg extraction copies only expected binaries from the archive; added timeouts and staging.
- Fixed subtitle API dictionary parsing (timestamps already in seconds), multipart CID lookup, timestamp rounding and numbered translation alignment. Failed translations no longer silently substitute untranslated text; API failures fall back to Whisper; CUDA failure falls back to CPU. Restored PyAV compatibility patch after use.
- Soft-subtitle mux now uses explicit stream mapping, a temporary output and a separate output file. WebM input uses an MKV output to support text subtitles.
- Captured job options on the Tk main thread, handled worker exceptions, filtered stale probe results, prevented concurrent install/download actions, clarified unsupported subtitle options, reset controls and progress, and added confirmation before closing an active job.
- Added Windows build script, updated README, and added offline regression tests.

Validation: 10 local regression tests passed (including real FFmpeg MP4 muxing); Python syntax compilation passed. The yt-dlp dependency was absent in the review environment, so pure downloader helpers were tested with a stub rather than the real library. CustomTkinter, faster-whisper, PyInstaller and deep-translator were also absent. No live download, translation, model execution, GUI or Windows build was verified. The original dependency pins are unchanged.

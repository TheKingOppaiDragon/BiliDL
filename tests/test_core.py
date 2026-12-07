"""Offline regression tests. Network requests and yt-dlp results are mocked."""
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

try:
    import yt_dlp
except ImportError:
    # Pure helper tests can run without installing the downloader.
    fake = types.ModuleType('yt_dlp')
    pp = types.ModuleType('yt_dlp.postprocessor')
    ff = types.ModuleType('yt_dlp.postprocessor.ffmpeg')
    from contextvars import ContextVar
    ff.FFmpegPostProcessor = types.SimpleNamespace(_ffmpeg_location=ContextVar('ffmpeg', default=None))
    fake.YoutubeDL = None
    sys.modules.update({'yt_dlp': fake, 'yt_dlp.postprocessor': pp, 'yt_dlp.postprocessor.ffmpeg': ff})

from bili_dl import downloader as d, subtitles as s, ffmpeg as f


class CoreTests(unittest.TestCase):
    def test_url_validation(self):
        for url in ('https://www.bilibili.com/video/BV1234567890', 'https://b23.tv/abc'):
            self.assertTrue(d.is_bilibili_url(url))
        for url in ('https://evil.test/bilibili.com', 'https://bilibili.com.evil.test', 'https://bilibili.com@evil.test', 'file://bilibili.com/a'):
            self.assertFalse(d.is_bilibili_url(url))

    def test_normalize_preserves_part(self):
        self.assertEqual(d.normalize_url('https://www.bilibili.com/en/video/BV1234567890?p=3'), 'https://www.bilibili.com/video/BV1234567890?p=3')

    def test_playlist_not_capped(self):
        with patch.object(d, '_ensure_cookies', return_value=None):
            opts = d._ydl_opts('playlist', '.', lambda *a: None, None)
        self.assertNotIn('playlist_items', opts)

    def test_output_collection(self):
        with tempfile.TemporaryDirectory() as td:
            a = Path(td, 'a.mp4'); b = Path(td, 'b.mp4'); old = Path(td, 'old.mp4')
            for path in (a, b, old): path.touch()
            info = {'entries': [None, {'entries': [{'filepath': str(b)}, {'filepath': str(a)}, {'filepath': str(b)}]}]}
            self.assertEqual([x['path'] for x in d._collect_media(info, td, 'playlist')], [str(b), str(a)])
            self.assertEqual(d._collect_media({'filepath': str(a) + '.missing'}, td, 'video'), [])

    def test_audio_postprocessing(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, 'track.mp3'); path.touch()
            self.assertEqual(d._collect_media({'filepath': str(path.with_suffix('.m4a'))}, td, 'audio')[0]['path'], str(path))

    def test_ffmpeg_exit_code_decoding(self):
        # 3436169992 == 0xCCCFCB08 == AVERROR_HTTP_FORBIDDEN
        self.assertEqual(d._http_status_from_ffmpeg_code(3436169992), 403)
        self.assertEqual(d._http_status_from_ffmpeg_code(-858797304), 403)
        self.assertIsNone(d._http_status_from_ffmpeg_code(1))
        self.assertIsNone(d._http_status_from_ffmpeg_code(0xC0000005))
        message = d._friendly_error('ERROR: ffmpeg exited with code 3436169992')
        self.assertIn('HTTP 403', message)
        self.assertIn('exit code 7', d._friendly_error('ERROR: ffmpeg exited with code 7'))
        self.assertEqual(d._friendly_error('plain error'), 'plain error')

    def test_download_retries_native_after_ffmpeg_failure(self):
        with tempfile.TemporaryDirectory() as td:
            media = Path(td, 'v.mp4'); media.touch()
            attempts = []

            def fake_extract(opts, url, ffmpeg_loc, cancel_event):
                attempts.append('external_downloader' in opts)
                if len(attempts) == 1:
                    raise RuntimeError('ERROR: ffmpeg exited with code 3436169992')
                return {'filepath': str(media)}

            logs = []
            with patch.object(d, 'ffmpeg_dir_for_ytdlp', return_value='ffmpeg'), \
                 patch.object(d, '_ensure_cookies', return_value=None), \
                 patch.object(d, '_extract', side_effect=fake_extract):
                result = d.download('https://www.bilibili.com/video/BV1234567890',
                                    'video', td, lambda *a: None,
                                    log_cb=logs.append)
            self.assertEqual(attempts, [True, False])
            self.assertEqual(result.files, [str(media)])
            self.assertIsNone(result.error)
            self.assertTrue(any('built-in downloader' in line for line in logs))

    def test_looks_forbidden_and_native_http_error(self):
        self.assertTrue(d._looks_forbidden('ERROR: ffmpeg exited with code 3436169992'))
        self.assertTrue(d._looks_forbidden('ERROR: HTTP Error 403: Forbidden'))
        self.assertFalse(d._looks_forbidden('ERROR: ffmpeg exited with code 1'))
        message = d._friendly_error('ERROR: unable to download video data: HTTP Error 403: Forbidden')
        self.assertIn('HTTP 403', message)
        self.assertIn('refused', message)

    def test_download_refreshes_session_on_403(self):
        with tempfile.TemporaryDirectory() as td:
            media = Path(td, 'v.mp4'); media.touch()
            attempts = []

            def fake_extract(opts, url, ffmpeg_loc, cancel_event):
                attempts.append('external_downloader' in opts)
                if len(attempts) == 1:
                    raise RuntimeError('ERROR: ffmpeg exited with code 3436169992')
                if len(attempts) == 2:
                    raise RuntimeError('ERROR: unable to download video data: HTTP Error 403: Forbidden')
                return {'filepath': str(media)}

            logs = []
            with patch.object(d, 'ffmpeg_dir_for_ytdlp', return_value='ffmpeg'), \
                 patch.object(d, '_ensure_cookies', return_value=None) as cookies, \
                 patch.object(d, '_extract', side_effect=fake_extract):
                result = d.download('https://www.bilibili.com/video/BV1234567890',
                                    'video', td, lambda *a: None,
                                    log_cb=logs.append)
            self.assertEqual(attempts, [True, False, True])
            self.assertEqual(result.files, [str(media)])
            self.assertTrue(any(c.kwargs.get('force') for c in cookies.call_args_list))

    def test_ffmpeg_download_uses_fallback_mirror(self):
        with tempfile.TemporaryDirectory() as td:
            calls = []

            def fake_download(url, archive, progress_cb=None):
                calls.append(url)
                if len(calls) <= 2:
                    raise OSError('[WinError 10054] An existing connection was forcibly closed')
                with zipfile.ZipFile(archive, 'w') as z:
                    z.writestr('ffmpeg-master-latest-win64-gpl/bin/ffmpeg.exe', b'ffmpeg')
                    z.writestr('ffmpeg-master-latest-win64-gpl/bin/ffprobe.exe', b'ffprobe')

            with patch.object(f, '_install_dir', return_value=Path(td)), \
                 patch.object(f, '_download_archive', side_effect=fake_download):
                exe = f.download_ffmpeg()
            self.assertEqual(calls, [f.FFMPEG_URLS[0], f.FFMPEG_URLS[0], f.FFMPEG_URLS[1]])
            self.assertTrue(Path(exe).is_file())

    def test_ytdlp_log_adapter_filters_progress(self):
        lines = []
        log = d._YtdlpLogAdapter(lines.append)
        log.debug('[download]  42.0% of   10MiB at 1MiB/s ETA 00:01')
        log.debug('[download] Destination: video.mp4')
        log.debug('[debug] verbose noise')
        log.warning('Falling back to generic extractor')
        log.error('ERROR: boom')
        self.assertEqual(lines, ['[download] Destination: video.mp4',
                                 '[warn] Falling back to generic extractor',
                                 'ERROR: boom'])

    def test_ydl_opts_wires_logger(self):
        with patch.object(d, '_ensure_cookies', return_value=None):
            opts = d._ydl_opts('video', '.', lambda *a: None, None,
                               log_cb=lambda msg: None)
        self.assertIsInstance(opts['logger'], d._YtdlpLogAdapter)

    def test_subtitle_json(self):
        data = {'body': [{'from': 1.25, 'to': 2.5, 'content': '你好'}, {'from': 3, 'to': 2, 'content': 'bad'}]}
        with patch.object(s._OPENER, 'open', return_value=io.BytesIO(json.dumps(data).encode())):
            self.assertEqual(s.download_subtitle_json('//example.com/sub.json'), [s.Cue(1.25, 2.5, '你好')])

    def test_timestamp_rollover(self):
        self.assertEqual(s._ts(59.9999), '00:01:00,000')
        self.assertEqual(s._ass_ts(3599.999), '1:00:00.00')

    def test_translation_alignment(self):
        self.assertEqual(s._split_numbered('1. First\n2. Second', 2), ['First', 'Second'])
        self.assertIsNone(s._split_numbered('1. First\n3. Third', 2))
        self.assertIsNone(s._split_numbered('unexpected\n1. First', 2))
        cues = [s.Cue(0, 1, 'Hello')]
        self.assertEqual(s.translate_cues(cues, 'en'), cues)

    def test_translator_engine_languages(self):
        self.assertEqual(s._engine_languages('deepl', 'zh-CN', 'en'), ('zh', 'en'))
        self.assertEqual(s._engine_languages('microsoft', 'zh-CN', 'en'), ('zh-hans', 'en'))
        self.assertEqual(s._engine_languages('mymemory', 'zh-CN', 'en'), ('zh-CN', 'en-GB'))
        self.assertEqual(s._engine_languages('google', 'zh-CN', 'en'), ('zh-CN', 'en'))
        self.assertEqual(s._engine_languages('deepl', 'ja', 'en'), ('ja', 'en'))

    def test_deepl_requires_key(self):
        with self.assertRaises(RuntimeError) as ctx:
            s.make_translator('deepl', 'zh-CN', 'en', api_key=None)
        self.assertIn('API key', str(ctx.exception))
        with self.assertRaises(RuntimeError):
            s.make_translator('microsoft', 'zh-CN', 'en', api_key='')

    def test_google_translator_factory(self):
        try:
            import deep_translator  # noqa: F401
        except ImportError:
            self.skipTest('deep_translator unavailable')
        tr = s.make_translator('google', 'zh-CN', 'en')
        self.assertEqual((tr.source, tr.target), ('zh-CN', 'en'))

    def test_translate_paces_and_falls_back(self):
        class Fake:
            def __init__(self):
                self.calls = 0

            def translate(self, text):
                self.calls += 1
                if "\n" in text:
                    raise ValueError("alignment lost")
                return f"EN {text}"

        fake = Fake()
        cues = [s.Cue(0, 1, '甲'), s.Cue(1, 2, '乙'), s.Cue(2, 3, '丙')]
        sleeps = []
        with patch.object(s, 'make_translator', return_value=fake), \
             patch.object(s.time, 'sleep', side_effect=sleeps.append):
            out = s.translate_cues(cues, 'zh-CN', 'en', engine='google')
        self.assertEqual([c.text for c in out], ['EN 甲', 'EN 乙', 'EN 丙'])
        self.assertEqual(fake.calls, 4)  # 1 numbered batch + 3 per line
        self.assertEqual(sleeps, [0.3, 0.3])

    def test_group_cues_char_limit(self):
        cues = [s.Cue(0, 1, 'a' * 300), s.Cue(1, 2, 'b' * 300), s.Cue(2, 3, 'c' * 50)]
        groups = s._group_cues(cues, 450)
        self.assertEqual([[c.text[0] for c in g] for g in groups], [['a'], ['b', 'c']])

    def test_safe_ffmpeg_archive(self):
        with tempfile.TemporaryDirectory() as td:
            archive = Path(td, 'test.zip')
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('release/bin/ffmpeg.exe', b'ffmpeg')
                z.writestr('release/bin/ffprobe.exe', b'ffprobe')
                z.writestr('../escape', b'bad')
            dest = Path(td, 'output'); dest.mkdir()
            f._extract_binaries(archive, dest)
            self.assertEqual(sorted(p.name for p in dest.iterdir()), ['ffmpeg.exe', 'ffprobe.exe'])
            self.assertFalse(Path(td, 'escape').exists())

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg unavailable')
    def test_real_mp4_mux(self):
        with tempfile.TemporaryDirectory() as td:
            video = Path(td, 'clip.mp4'); sub = Path(td, 'clip.srt')
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=1', '-c:v', 'mpeg4', str(video)], check=True)
            sub.write_text(s.cues_to_srt([s.Cue(0, .8, 'Hello')]), encoding='utf-8')
            result = s.embed_subtitles(str(video), str(sub), shutil.which('ffmpeg'))
            self.assertTrue(result and Path(result).is_file() and video.is_file())
            streams = json.loads(subprocess.check_output(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', result]))['streams']
            self.assertTrue(any(x['codec_name'] == 'mov_text' for x in streams))

if __name__ == '__main__':
    unittest.main()

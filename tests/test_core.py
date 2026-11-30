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

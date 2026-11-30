import base64
import io
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.response import addinfourl
from PIL import Image
from server.catalog import Catalog, source_id
from server.capture_request import CaptureOptions, snapshot
from server.destination_names import source_key, platform_name
from server.models import CollectRequest, ImageItem, VideoDownloadRequest
from server.config import Settings
from server.storage import Storage
from server.video import VideoDownloads, video_type, audio_type
from server.video_cache import key
from server.media_urls import validate_file_url, supports_cdn

URL = 'https://www.douyin.com/video/6961737553342991651'
MUSIC = 'https://sf1.douyinstatic.com/obj/ies-music/test.mp3'

class DouyinTests(unittest.TestCase):
    def test_source_identity_and_directory_match_across_entry_forms(self):
        for url in [URL, URL.replace('/video/', '/note/'), 'https://www.iesdouyin.com/share/slides/6961737553342991651/',
                    'https://www.douyin.com/?modal_id=6961737553342991651&from=search']:
            self.assertEqual(source_id(url), 'douyin:6961737553342991651')
            self.assertEqual(source_key(url), URL)
            self.assertEqual(platform_name(url), '抖音')
        self.assertNotEqual(source_id(URL + '?modal_id=6961737553342991999'), source_id(URL))
        self.assertNotEqual(source_id(URL.replace('douyin.com', 'douyin.com.evil.example')), source_id(URL))

    def test_audio_origin_survives_snapshot_and_cannot_collide_with_soundtrack_cache(self):
        options=snapshot({}, {'output_format':'audio','audio_source':'music'})
        self.assertEqual(options['audio_source'],'music')
        value=VideoDownloadRequest(url=MUSIC, canonical_url=URL, output_format='audio', save_directory='F:/fixture')
        self.assertNotEqual(key(value),key(value.model_copy(update={'audio_source':'music','music_id':'123'})))
        self.assertEqual(CaptureOptions().audio_source, 'soundtrack')

    def test_audio_formats_are_not_accepted_as_video_and_cdn_checks_still_apply(self):
        for data in [b'ID3'+b'\x00'*100,b'\xff\xfb\x90'+b'\x00'*100]:
            self.assertEqual(audio_type(data),('.mp3','audio/mpeg'))
            with self.assertRaises(ValueError): video_type(data)
        with self.assertRaises(ValueError): audio_type(b'<html>verification</html>')
        with patch('server.media_urls.validate_public_url'):
            self.assertEqual(validate_file_url(MUSIC),MUSIC)
            with self.assertRaises(ValueError): validate_file_url(MUSIC.replace('douyinstatic.com','douyinstatic.com.evil.example'))
        self.assertFalse(supports_cdn('https://127.0.0.1/music.mp3','douyin'))

    def test_original_mp3_uses_bundled_decoder_and_keeps_source_progress_and_cache(self):
        if not shutil.which('ffmpeg') or not shutil.which('ffprobe'): self.skipTest('Full media tools unavailable')
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);music=root/'tone.mp3'
            subprocess.run([shutil.which('ffmpeg'),'-v','error','-f','lavfi','-i','sine=frequency=440','-t','0.5',str(music)],check=True)
            raw=music.read_bytes();catalog=Catalog(root/'state');downloads=VideoDownloads(catalog)
            value=VideoDownloadRequest(url=MUSIC, canonical_url=URL, page_title='抖音测试帖', output_format='audio',
                audio_source='music',music_id='6961737553342991000',music_title='测试配乐',music_author='测试作者',
                directory_schema='function-platform-v3',capture_scope='single',capture_kind='video',save_directory=str(root/'library'))
            opener=Mock();opener.open.return_value=addinfourl(io.BytesIO(raw),{'Content-Length':str(len(raw))},MUSIC,code=200)
            downloads.jobs['test']={'status':'running','control':'running'}
            decoder=Path(__file__).resolve().parents[2]/'build-tools/speech-runtime/audio/speech-audio.exe'
            if not decoder.is_file(): decoder=Path(shutil.which('ffmpeg'))
            with patch('server.media_output.conversion_component',return_value=str(decoder)) as component,patch('server.video.validate_url',return_value=MUSIC),patch('server.video.public_opener',return_value=opener):
                downloads._run('test',root/'library',value)
                component.assert_called_once_with()
            job=downloads.jobs['test'];self.assertEqual(job['status'],'completed',job)
            path=Path(job['result']['path']);self.assertEqual(path.suffix,'.mp3');self.assertEqual(path.read_bytes(),raw);self.assertIn('抖音',str(path));self.assertTrue(path.name.startswith('配乐-测试配乐_'))
            report=json.loads(subprocess.check_output([shutil.which('ffprobe'),'-v','error','-show_entries','stream=codec_type,codec_name','-of','json',str(path)]))
            self.assertEqual([(s['codec_type'],s['codec_name']) for s in report['streams']],[('audio','mp3')])
            meta=json.loads((path.parent/'_来源记录'/path.with_suffix('.json').name).read_text('utf-8'))
            self.assertEqual(meta['audio_source'],'music');self.assertEqual(meta['music_title'],'测试配乐');self.assertEqual(meta['source_url'],URL)
            self.assertEqual(job['transfer']['bytes'],len(raw));self.assertEqual(job['transfer']['total'],len(raw))
            self.assertEqual(len(catalog.search(platform='抖音')),1);self.assertEqual(music.read_bytes(),raw)
            self.assertFalse(list((root/'library').rglob('*.srt')))
            downloads.jobs['cached']={'status':'running','control':'running'}
            with patch('server.media_output.conversion_component',return_value=str(decoder)),patch('server.video.validate_url',side_effect=AssertionError('Cache must stay local')):
                downloads._run('cached',root/'library',value)
            cached=downloads.jobs['cached'];self.assertEqual(cached['status'],'completed',cached)
            self.assertEqual(Path(cached['result']['path']).read_bytes(),raw);self.assertTrue(cached['result']['duplicate'])
            broken=root/'broken.mp3';broken.write_bytes(b'ID3'+b'\x00'*100)
            from server.media_output import validate_original_audio
            with patch('server.media_output.conversion_component',return_value=str(decoder)),self.assertRaises(ValueError):
                validate_original_audio(broken,lambda:None)

    def test_gallery_ocr_keeps_original_images_and_caption_with_douyin_history(self):
        out=io.BytesIO();Image.new('RGB',(100,40),'white').save(out,format='PNG');raw=out.getvalue()
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);storage=Storage(Settings(root/'state',save_directory=root/'library'))
            value=CollectRequest(canonical_url=URL.replace('/video/','/note/'),page_title='图集测试',platform='douyin',
                collection_mode='text',capture_kind='text',capture_scope='single',directory_schema='function-platform-v3',
                body_text='原帖正文',ocr_enabled=True,include_images=True,
                images=[ImageItem(url='https://p1.douyinpic.com/test.png',data_base64=base64.b64encode(raw).decode())])
            with patch('server.storage.recognize',return_value={'status':'completed','text':'识别文字'}) as recognize:
                result=storage.collect(value)
            directory=Path(result['directory']);md=next(directory.glob('*.md')).read_text('utf-8')
            self.assertIn('识别文字',md);self.assertIn('原帖正文',md);self.assertIn('douyin.com',md);recognize.assert_called_once()
            pictures=list(directory.rglob('*.png'));self.assertEqual(len(pictures),1);self.assertEqual(pictures[0].read_bytes(),raw)
            self.assertEqual(len(storage.catalog.search(platform='抖音')),1)

if __name__=='__main__': unittest.main()

"""Media boundaries without cloud credentials or model downloads."""
import base64
import importlib.util
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('support_media_under_test', ROOT / 'support' / 'media.py')
media = importlib.util.module_from_spec(spec)
spec.loader.exec_module(media)


def payload(kind='image', mime='image/png', data=b'fixture'):
    return {'kind': kind, 'mime': mime, 'data': base64.b64encode(data).decode()}


class MediaBoundaryTests(unittest.TestCase):
    def test_invalid_payload_is_rejected_before_decoding_or_loading_models(self):
        for value in (None, {}, dict(payload(), kind='video'), dict(payload(), mime='text/html'),
                      dict(payload(), data='%%%'), dict(payload(), data=''), dict(payload(), extra='ignored')):
            with self.subTest(value=value), self.assertRaises(media.MediaError):
                media.process_media(value)
        with patch.object(media, 'MAX_BYTES', 3), self.assertRaises(media.MediaError):
            media.process_media(payload(data=b'1234'))

    def test_audio_result_uses_local_path_and_never_returns_exception_details(self):
        with patch.object(media, '_decode_audio', return_value=b'pcm'), patch.object(media, '_transcribe_pcm', return_value='YouTube тормозит'):
            self.assertEqual(media.process_media(payload('audio', 'audio/ogg')), {'kind': 'audio', 'text': 'YouTube тормозит'})
        with patch.object(media, '_decode_audio', side_effect=RuntimeError('password=DO_NOT_EXPOSE /private/path')):
            with self.assertRaises(media.MediaError) as error:
                media.process_media(payload('audio', 'audio/ogg'))
            self.assertNotIn('DO_NOT_EXPOSE', str(error.exception))
            self.assertNotIn('/private', str(error.exception))

    def test_audio_transcript_must_be_nonempty_and_bounded(self):
        with patch.object(media, '_decode_audio', return_value=b'pcm'):
            for text in ('', ' ' * 5, 'x' * 6001):
                with self.subTest(length=len(text)), patch.object(media, '_transcribe_pcm', return_value=text), self.assertRaises(media.MediaError):
                    media.process_media(payload('audio', 'audio/ogg'))

    def test_speech_uses_a_fixed_local_binary_bounded_process_and_private_wav(self):
        def recognize(args, **kwargs):
            self.assertEqual(args[:3], ['/opt/hermes-support/speech/bin/whisper-cli', '-m',
                                       '/opt/hermes-support/speech/models/ggml-base-q5_1.bin'])
            self.assertEqual(kwargs['timeout'], 120)
            self.assertNotIn('shell', kwargs)
            wave = Path(args[-1])
            self.assertEqual(wave.read_bytes()[:4], b'RIFF')
            self.assertEqual(wave.parent, Path(kwargs['cwd']))
            output = Path(args[args.index('-of') + 1] + '.json')
            output.write_text(json.dumps({'transcription': [
                {'text': ' Шесть гигабайт памяти.', 'tokens': [{'id': 13, 'p': .9}]}]}), encoding='utf-8')
            self.private_path = wave.parent

        with patch('subprocess.run', side_effect=recognize):
            self.assertEqual(media._transcribe_pcm(b'\x01\x00' * 1600), 'Шесть гигабайт памяти.')
        self.assertFalse(self.private_path.exists())

    def test_speech_rejects_low_confidence_output_and_enforces_process_timeout(self):
        def recognize(args, **kwargs):
            Path(args[args.index('-of') + 1] + '.json').write_text(json.dumps({'transcription': [
                {'text': 'Invented speech', 'tokens': [{'id': 1, 'p': .01}]}]}), encoding='utf-8')

        with patch('subprocess.run', side_effect=recognize):
            self.assertEqual(media._transcribe_pcm(b'\x01\x00' * 1600), '')
        with patch('subprocess.run', side_effect=subprocess.TimeoutExpired('whisper-cli', 120)):
            with self.assertRaises(media.MediaError):
                media._transcribe_pcm(b'\x01\x00' * 1600)

    def test_audio_duration_is_bounded_even_without_trustworthy_container_duration(self):
        class Container:
            format = SimpleNamespace(name='ogg')
            streams = SimpleNamespace(audio=[1], video=[])
            duration = 181

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def decode(self, **kwargs):
                yield object()

        container = Container()
        frame = SimpleNamespace(samples=181 * 16000, planes=[])
        fake_av = SimpleNamespace(time_base=1, open=lambda data: container,
                                  AudioResampler=lambda **kwargs: SimpleNamespace(resample=lambda value: [frame]))
        with patch.dict('sys.modules', {'av': fake_av}):
            with self.assertRaises(media.MediaError):
                media._decode_audio(b'fixture')
            container.duration = None
            with self.assertRaises(media.MediaError):
                media._decode_audio(b'fixture')

    def test_corrupt_image_and_mime_mismatch_are_not_forwarded_as_images(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is installed in the support runtime')
        with self.assertRaises(media.MediaError):
            media.process_media(payload())
        stream = io.BytesIO()
        Image.new('RGB', (20, 20), 'red').save(stream, format='PNG')
        with self.assertRaises(media.MediaError):
            media.process_media(payload(mime='image/jpeg', data=stream.getvalue()))

    def test_real_image_preparation_is_jpeg_bounded_and_metadata_free(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest('Pillow is installed in the support runtime')
        source = io.BytesIO()
        Image.new('RGB', (2000, 1500), 'blue').save(source, format='PNG')
        result = media.process_media(payload(data=source.getvalue()))
        data = base64.b64decode(result['image_url'].split(',', 1)[1], validate=True)
        self.assertLessEqual(len(data), media.MAX_IMAGE_BYTES)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertLessEqual(max(image.size), 1280)
            self.assertFalse(image.getexif())


if __name__ == '__main__':
    unittest.main()

"""Bounded media preparation; no agent tools, cloud credentials or external URLs."""
import base64
import binascii
import io
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time
import warnings
import wave

MAX_BYTES = 8 * 1024 * 1024
MAX_IMAGE_BYTES = 180 * 1024
MAX_SECONDS = 180
IMAGE_MIMES = {'image/jpeg': 'JPEG', 'image/png': 'PNG', 'image/webp': 'WEBP'}
AUDIO_MIMES = {'audio/ogg', 'application/ogg', 'audio/opus', 'audio/mpeg', 'audio/mp3',
               'audio/mp4', 'audio/m4a', 'audio/x-m4a', 'audio/wav', 'audio/x-wav', 'audio/webm'}


class MediaError(ValueError):
    pass


def process_media(payload):
    if not isinstance(payload, dict) or set(payload) != {'kind', 'mime', 'data'}:
        raise MediaError('Invalid media request')
    kind, mime, encoded = payload['kind'], payload['mime'], payload['data']
    allowed = IMAGE_MIMES if kind == 'image' else AUDIO_MIMES if kind == 'audio' else ()
    if not isinstance(mime, str) or mime not in allowed or not isinstance(encoded, str) or not encoded or len(encoded) > ((MAX_BYTES + 2) // 3) * 4:
        raise MediaError('Unsupported or oversized media')
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise MediaError('Invalid media encoding') from None
    if not data or len(data) > MAX_BYTES:
        raise MediaError('Unsupported or oversized media')
    try:
        if kind == 'image':
            return _prepare_image(data, mime)
        transcript = _transcribe_pcm(_decode_audio(data))
        if not isinstance(transcript, str) or not transcript.strip() or len(transcript) > 6000:
            raise MediaError('Audio could not be transcribed')
        return {'kind': 'audio', 'text': transcript.strip()}
    except MediaError:
        raise
    except Exception:
        raise MediaError('Media processing unavailable') from None


def _prepare_image(data, mime):
    from PIL import Image, ImageOps
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data)) as original:
            if original.format != IMAGE_MIMES[mime] or original.width * original.height > 20_000_000:
                raise MediaError('Unsupported image')
            original.load()
            image = ImageOps.exif_transpose(original).convert('RGB')
    image.thumbnail((1280, 1280))
    for unused in range(6):
        for quality in (85, 65, 45):
            output = io.BytesIO()
            image.save(output, format='JPEG', quality=quality, optimize=True)
            if output.tell() <= MAX_IMAGE_BYTES:
                return {'kind': 'image', 'text': '', 'image_url': 'data:image/jpeg;base64,' + base64.b64encode(output.getvalue()).decode('ascii')}
        image.thumbnail((max(1, int(image.width * .75)), max(1, int(image.height * .75))))
    raise MediaError('Image could not be prepared')


def _decode_audio(data):
    import av
    started, pcm = time.monotonic(), bytearray()
    resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)

    def append(frames):
        for frame in frames:
            if len(pcm) + frame.samples * 2 > MAX_SECONDS * 16000 * 2:
                raise MediaError('Audio is longer than 180 seconds')
            pcm.extend(bytes(frame.planes[0])[:frame.samples * 2])

    with av.open(io.BytesIO(data)) as container:
        formats = set(container.format.name.split(','))
        if not formats.intersection({'ogg', 'wav', 'mp3', 'mov', 'mp4', 'm4a', 'matroska', 'webm'}) or not container.streams.audio or container.streams.video:
            raise MediaError('Unsupported audio')
        if container.duration is not None and container.duration / av.time_base > MAX_SECONDS + .05:
            raise MediaError('Audio is longer than 180 seconds')
        for frame in container.decode(audio=0):
            if time.monotonic() - started > 20:
                raise MediaError('Audio decoding timed out')
            append(resampler.resample(frame))
        append(resampler.resample(None))
    if not pcm:
        raise MediaError('Audio has no speech')
    return bytes(pcm)


def _transcribe_pcm(pcm):
    # The VPS has SSE2/SSE3 only; the shared CTranslate2/NumPy wheels require newer instructions.
    with tempfile.TemporaryDirectory(prefix='support-speech-') as folder:
        audio, output = Path(folder) / 'audio.wav', Path(folder) / 'transcript'
        with wave.open(str(audio), 'wb') as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(16000)
            stream.writeframes(pcm)
        try:
            subprocess.run(['/opt/hermes-support/speech/bin/whisper-cli', '-m',
                            '/opt/hermes-support/speech/models/ggml-base-q5_1.bin',
                            '-t', '2', '-l', 'auto', '-ng', '-ojf', '-of', str(output),
                            '-np', '-bs', '1', '-bo', '1', '-nf', str(audio)],
                           cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120, check=True)
            result = output.with_suffix('.json')
            if result.stat().st_size > 1024 * 1024:
                raise MediaError('Audio transcript is too long')
            document = json.loads(result.read_text(encoding='utf-8'))
        except (OSError, subprocess.SubprocessError, ValueError):
            raise MediaError('Speech recognition unavailable') from None
        if not isinstance(document, dict) or not isinstance(document.get('transcription'), list):
            raise MediaError('Invalid speech recognition result')
        text = []
        for segment in document['transcription']:
            if not isinstance(segment, dict) or not isinstance(segment.get('text'), str):
                continue
            tokens = segment.get('tokens', [])
            if not isinstance(tokens, list):
                continue
            probabilities = [t['p'] for t in tokens if isinstance(t, dict) and isinstance(t.get('id'), int)
                             and t['id'] < 50256 and isinstance(t.get('p'), (int, float)) and 0 <= t['p'] <= 1]
            # CLI keeps its no-speech guard but omits that score from JSON; reject unlikely words too.
            if not probabilities or sum(math.log(max(p, 1e-8)) for p in probabilities) / len(probabilities) < -1:
                continue
            text.append(segment['text'].strip())
            if sum(map(len, text)) > 6000:
                raise MediaError('Audio transcript is too long')
        return ' '.join(text).strip()

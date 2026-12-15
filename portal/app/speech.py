import base64
import binascii
import asyncio
import os
import stat
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from . import config, decision, fsroots
from .access import is_admin

SOCKET = '/run/agent-speech/speech.sock'
MAX_BYTES = 5 * 1024 * 1024
GOOGLE_URL = 'https://generativelanguage.googleapis.com/v1beta/models/gemini-transcribe-1:generateContent'
GOOGLE_MIME = {'webm':'audio/webm', 'ogg':'audio/ogg', 'mp4':'audio/m4a', 'mp3':'audio/mp3', 'wav':'audio/wav'}
GOOGLE_LANGUAGE = {'auto':[], 'ru':['ru-RU'], 'en':['en-US']}
GOOGLE_RETRY = (429, 500, 502, 503, 504)
GOOGLE_PAUSE = (0.4, 1.0)
GOOGLE_TIMEOUT = httpx.Timeout(60.0, connect=5.0)
VOCABULARY = (
    'solvePnP', 'rvec', 'tvec', 'ArUco', 'OpenCV', 'ROS 2', 'rclpy', 'FastAPI', 'SQLite', 'unique_ptr', 'shared_ptr', 'RAII', 'C++',
    'ESP32', 'SPI', 'Anki', 'Claude', 'Antigravity', 'Gemini', 'React', 'TypeScript', 'Vite',
)


class AudioIn(BaseModel):
    model_config = ConfigDict(extra='forbid')
    audio: str | None = Field(default=None, min_length=1, max_length=MAX_BYTES * 4 // 3 + 8)
    path: str | None = Field(default=None, min_length=1, max_length=4096)
    format: Literal['mp3', 'webm', 'ogg', 'mp4', 'wav']
    language: Literal['auto', 'ru', 'en'] = 'auto'


def decode_audio(value):
    try:
        data = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise HTTPException(400, 'The audio data is damaged') from None
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(413, 'Audio must be 5 MiB or smaller')
    return data


def read_attachment(value):
    path = Path(value)
    if path.suffix.lower() != '.mp3' or path.parent.name != 'attachments':
        raise HTTPException(400, 'Choose an MP3 among the attachments')
    try:
        parent = fsroots.resolve_dir(str(path.parent), config.PORTAL_ROOTS)
        fd = os.open(parent / path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise HTTPException(403, 'File not allowed')
            data = stream.read(MAX_BYTES + 1)
    except fsroots.FsError as error:
        raise HTTPException(error.status, error.detail) from None
    except (OSError, ValueError):
        raise HTTPException(404, 'MP3 unavailable') from None
    if not data or len(data) > MAX_BYTES:
        raise HTTPException(413, 'Audio must be 5 MiB or smaller')
    return data


async def recognize(data, format, language):
    transport = httpx.AsyncHTTPTransport(uds=SOCKET)
    try:
        async with httpx.AsyncClient(transport=transport, timeout=180) as client:
            response = await client.post('http://speech/transcribe', content=data,
                                         headers={'Content-Type':'application/octet-stream', 'X-Audio-Format':format, 'X-Audio-Language':language})
        result = response.json()
    except httpx.TimeoutException:
        raise HTTPException(504, 'Transcription took too long. Try a shorter recording.') from None
    except (httpx.HTTPError, ValueError):
        raise HTTPException(503, 'Speech recognition is temporarily unavailable') from None
    if response.status_code != 200:
        allowed = {400, 413, 422, 429, 503}
        status = response.status_code if response.status_code in allowed else 503
        detail = result.get('detail') if isinstance(result, dict) else None
        raise HTTPException(status, detail if isinstance(detail, str) else 'Could not transcribe the audio')
    if not isinstance(result, dict) or not isinstance(result.get('text'), str) or len(result['text']) > 60000:
        raise HTTPException(502, 'Invalid transcription response')
    return {'text':result['text'], 'language':result.get('language')}


def vocabulary():
    extra = decision.key_path().with_name('dictation-vocabulary.txt')
    terms = list(VOCABULARY)
    try:
        with open(extra, encoding='utf-8') as stream:
            terms += [line.strip() for line in stream.read(65536).splitlines() if line.strip() and not line.startswith('#')]
    except OSError:
        pass
    return list(dict.fromkeys(term[:80] for term in terms))[:1000]


def google_ready(request):
    return is_admin(request) and decision.read_key() is not None


async def recognize_google(data, format, language):
    key = await asyncio.to_thread(decision.read_key)
    if not key:
        raise HTTPException(503, 'Speech recognition is temporarily unavailable')
    body = {'contents':[{'parts':[{'inlineData':{'mimeType':GOOGLE_MIME[format], 'data':base64.b64encode(data).decode()}}]}],
            'generationConfig':{'audioTranscriptionConfig':{'mode':'SMART', 'languageCodes':GOOGLE_LANGUAGE[language], 'customVocabulary':vocabulary()}}}
    status = 0
    async with httpx.AsyncClient(timeout=GOOGLE_TIMEOUT, trust_env=False, follow_redirects=False) as client:
        for attempt in range(len(GOOGLE_PAUSE) + 1):
            try:
                response = await client.post(GOOGLE_URL, headers={'x-goog-api-key':key}, json=body)
            except httpx.TimeoutException:
                raise HTTPException(504, 'Transcription took too long. Try a shorter recording.') from None
            except httpx.HTTPError:
                status = 0
            else:
                status = response.status_code
                if status == 200:
                    break
                if status not in GOOGLE_RETRY:
                    break
            if attempt < len(GOOGLE_PAUSE):
                await asyncio.sleep(GOOGLE_PAUSE[attempt])
    if status != 200:
        raise HTTPException(429 if status == 429 else 503, 'Google speech limit reached. Try again in a minute.' if status == 429 else 'Speech recognition is temporarily unavailable')
    try:
        part = response.json()['candidates'][0]['content']['parts'][0]
        text = part.get('text') or (part.get('audioTranscription') or {}).get('text') or ''
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise HTTPException(502, 'Invalid transcription response') from None
    if not isinstance(text, str) or len(text) > 60000:
        raise HTTPException(502, 'Invalid transcription response')
    return {'text':text.strip(), 'language':None}


async def transcribe_audio(request, data, format, language):
    if google_ready(request):
        try:
            return {**await recognize_google(data, format, language), 'engine':'google'}
        except HTTPException as error:
            if not Path(SOCKET).is_socket():
                raise error
    return {**await recognize(data, format, language), 'engine':'local'}


def build_router():
    router = APIRouter()

    @router.get('/api/speech')
    async def available(request: Request):
        local = Path(SOCKET).is_socket()
        google = google_ready(request)
        return {'available':local or google, 'engine':'google' if google else 'local' if local else None, 'max_seconds':180, 'max_bytes':MAX_BYTES}

    @router.post('/api/speech')
    async def transcribe(body: AudioIn, request: Request):
        if (body.audio is None) == (body.path is None) or body.path is not None and body.format != 'mp3':
            raise HTTPException(400, 'Send a recording or one MP3 attachment')
        data = await asyncio.to_thread(read_attachment, body.path) if body.path is not None else decode_audio(body.audio)
        result = await transcribe_audio(request, data, body.format, body.language)
        if not request.scope.get('portal_valid', lambda: True)():
            raise HTTPException(403, 'forbidden')
        return result

    return router

"""Talk to a running VoiceStudio: list its engines and turn text into a WAV.

Shared by the web page and the Telegram bot so both pick voices and engines
the same way. Standard library only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

DEFAULT_SERVER = os.environ.get("VOICESTUDIO_URL", "http://127.0.0.1:3900")

# Named Malayalam speakers Indic Parler-TTS knows (docs/engines/indic-parler-tts.md).
VOICES = {
    "anjali": {"name": "Anjali", "gender": "female"},
    "anju": {"name": "Anju", "gender": "female"},
    "harish": {"name": "Harish", "gender": "male"},
}
STYLES = {
    "clear": "a clear, natural and friendly tone at a moderate pace",
    "excited": "an excited, energetic and expressive tone at a moderately fast pace",
    "calm": "a calm, soft and warm tone at a slow pace",
    "news": "a confident, serious newsreader tone at a steady pace",
}
LANGUAGES = {
    "ml": "Malayalam", "en": "English", "hi": "Hindi", "ta": "Tamil",
    "te": "Telugu", "kn": "Kannada", "bn": "Bengali", "mr": "Marathi",
}
# Extensions VoiceStudio's /generate keeps for a reference clip.
SAMPLE_EXTS = {".wav", ".mp3", ".m4a", ".flac", ".ogg", ".oga", ".opus", ".aac", ".webm"}
MAX_SAMPLE_BYTES = 20 * 1024 * 1024
MAX_TEXT_CHARS = 5000

DESCRIBE_ENGINES = ("indic-parler-tts", "mms-tts-mal")  # first available wins
CLONE_ENGINES = ("indicf5", "omnivoice")  # IndicF5 only with a transcript
INDICF5_LANGS = {"ml", "hi", "ta", "te", "kn", "bn", "mr", "gu", "or", "pa", "as"}


class VoiceStudioError(Exception):
    """A message the person can act on."""


@dataclass
class SpeakRequest:
    text: str
    language: str = "ml"
    voice: str = "anjali"
    style: str = "clear"
    sample: bytes | None = None
    sample_name: str = "sample.wav"
    sample_text: str = ""
    engine: str = ""  # "" = choose automatically
    speed: float = 1.0


def describe(voice: str, style: str, language: str) -> str:
    """Indic Parler-TTS voice description. The named speakers are Malayalam
    voices, so other languages get the same gender and style without a name."""
    v = VOICES.get(voice, VOICES["anjali"])
    who = v["name"] if language == "ml" else f"A {v['gender']} speaker"
    lang = LANGUAGES.get(language, "")
    speaks = f"speaks {lang} with" if lang else "speaks with"
    return (f"{who} {speaks} {STYLES.get(style, STYLES['clear'])}, with clear "
            "pronunciation. The recording is very clear, close to the microphone, "
            "with no background noise.")


def sample_filename(name: str) -> str:
    """A name whose extension VoiceStudio keeps (it decodes by extension)."""
    ext = Path(name or "").suffix.lower()
    if ext == ".mp4":  # Safari records audio/mp4
        ext = ".m4a"
    return "sample" + (ext if ext in SAMPLE_EXTS else ".wav")


def pick_engine(req: SpeakRequest, available: set[str]) -> str:
    """The engine for a request, given the engine ids VoiceStudio has ready."""
    if req.engine:
        return req.engine
    if req.sample:
        if req.sample_text and req.language in INDICF5_LANGS and "indicf5" in available:
            return "indicf5"
        return "omnivoice"
    for engine in DESCRIBE_ENGINES:
        if engine in available and (engine != "mms-tts-mal" or req.language == "ml"):
            return engine
    raise VoiceStudioError(
        "No built-in voice engine is installed. In VoiceStudio open Engines and install "
        "Indic Parler-TTS (or MMS-TTS Malayalam), or send a voice sample to clone instead."
    )


def multipart(fields: dict, files: dict) -> tuple[bytes, str]:
    """Encode form fields and in-memory files ({name: (filename, bytes)})."""
    boundary = uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        if value is None or value == "":
            continue
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        out += str(value).encode("utf-8") + b"\r\n"
    for name, (filename, data) in files.items():
        out += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def _detail(exc: urllib.error.HTTPError) -> str:
    raw = exc.read().decode("utf-8", "replace")
    try:
        detail = json.loads(raw).get("detail", raw)
    except (ValueError, AttributeError):
        detail = raw
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("error") or json.dumps(detail)
    elif isinstance(detail, list):  # FastAPI validation errors
        detail = "; ".join(str(d.get("msg", d)) if isinstance(d, dict) else str(d) for d in detail)
    return str(detail).strip()[:500] or f"HTTP {exc.code}"


class VoiceStudio:
    def __init__(self, server: str = DEFAULT_SERVER, api_key: str | None = None,
                 timeout: float = 900):
        self.server = server.rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("OMNIVOICE_API_KEY")
        self.timeout = timeout
        self._engines: tuple[float, list[dict]] | None = None
        self._lock = threading.Lock()

    def _open(self, path: str, data: bytes | None = None, ctype: str | None = None,
              timeout: float | None = None) -> bytes:
        req = urllib.request.Request(self.server + path, data=data,
                                     method="POST" if data is not None else "GET")
        if ctype:
            req.add_header("Content-Type", ctype)
        if self.api_key:
            req.add_header("Authorization", f"Bearer {self.api_key}")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as res:  # nosec B310 - the user's own VoiceStudio
                return res.read()
        except urllib.error.HTTPError as exc:
            detail = _detail(exc)
            # A 403 is also how VoiceStudio says "accept this model's licence";
            # only a missing credential gets the API-key hint.
            if exc.code == 401 or any(w in detail.lower() for w in ("authenticat", "credential", "api key")):
                raise VoiceStudioError(
                    "VoiceStudio refused the request. If it has an API key, set "
                    "OMNIVOICE_API_KEY for this companion too.") from None
            raise VoiceStudioError(f"VoiceStudio could not do that: {detail}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            reason = getattr(exc, "reason", exc)
            raise VoiceStudioError(
                f"Can't reach VoiceStudio at {self.server} ({reason}). Start the app "
                "(or `python backend/main.py`) and try again.") from None

    def engines(self, max_age: float = 60) -> list[dict]:
        """TTS engines VoiceStudio lists, cached for ``max_age`` seconds."""
        with self._lock:
            if self._engines and time.monotonic() - self._engines[0] < max_age:
                return self._engines[1]
        payload = json.loads(self._open("/engines/tts", timeout=30))
        rows = payload.get("backends", payload) if isinstance(payload, dict) else payload
        engines = [r for r in rows if isinstance(r, dict) and r.get("id")]
        with self._lock:
            self._engines = (time.monotonic(), engines)
        return engines

    def available(self) -> set[str]:
        return {e["id"] for e in self.engines() if e.get("available")}

    def speak(self, req: SpeakRequest) -> tuple[bytes, str]:
        """WAV bytes for ``req`` and the engine that spoke it."""
        text = (req.text or "").strip()
        if not text:
            raise VoiceStudioError("Type some text to speak.")
        if len(text) > MAX_TEXT_CHARS:
            raise VoiceStudioError(f"That text is too long ({len(text)} characters; "
                                   f"the limit here is {MAX_TEXT_CHARS}).")
        if req.sample and len(req.sample) > MAX_SAMPLE_BYTES:
            raise VoiceStudioError("That voice sample is too big (20 MB at most). "
                                   "A clean 5–15 second clip works best.")
        engine = pick_engine(req, set() if req.engine else self.available())
        fields = {"text": text, "language": req.language or "ml", "engine": engine,
                  "speed": min(2.0, max(0.5, float(req.speed or 1.0))),
                  "effect_preset": "broadcast"}
        files = {}
        if req.sample:
            files["ref_audio"] = (sample_filename(req.sample_name), req.sample)
            fields["ref_text"] = req.sample_text.strip()
        elif engine == "indic-parler-tts":
            fields["instruct"] = describe(req.voice, req.style, req.language)
        body, ctype = multipart(fields, files)
        return self._open("/generate", body, ctype), engine


def wav_seconds(data: bytes) -> float | None:
    try:
        with wave.open(BytesIO(data)) as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError, ZeroDivisionError):
        return None


def to_ogg_opus(wav: bytes, ffmpeg: str | None = None) -> bytes | None:
    """WAV → OGG/Opus (what Telegram plays as a voice note); None without ffmpeg."""
    ffmpeg = ffmpeg or shutil.which("ffmpeg")
    if not ffmpeg:
        return None
    res = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "wav", "-i", "pipe:0",
         "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "64k", "-f", "ogg", "pipe:1"],
        input=wav, capture_output=True, timeout=120)
    return res.stdout if res.returncode == 0 and res.stdout else None

"""A Telegram bot with the web page's flow: send text, get it spoken; send a
voice message first to have the text spoken in that voice.

Long polling (no public address or webhook needed). Text and audio pass
through Telegram's servers; generation runs on your VoiceStudio.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from vs_client import (LANGUAGES, MAX_SAMPLE_BYTES, SAMPLE_EXTS, STYLES, VOICES, SpeakRequest,
                       VoiceStudio, VoiceStudioError, multipart, to_ogg_opus, wav_seconds)

log = logging.getLogger("voice_companion.telegram")
API = "https://api.telegram.org"
MIME_EXTS = {
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/mpeg": ".mp3", "audio/mp3": ".mp3",
    "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/m4a": ".m4a", "audio/aac": ".aac",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac", "audio/x-flac": ".flac",
    "audio/webm": ".webm",
}
COMMANDS = [
    ("voice", "Choose the voice"), ("style", "Choose how the built-in voice sounds"),
    ("lang", "Choose the language"), ("transcript", "Words spoken in your sample"),
    ("forget", "Delete your voice sample"), ("format", "Voice note or WAV file"),
    ("settings", "Show your settings"), ("say", "Speak text (works in groups)"),
    ("help", "How this bot works"),
]
HELP = (
    "Send me text and I reply with it spoken.\n\n"
    "• Built-in voice: /voice picks Anjali, Anju or Harish; /style picks clear, excited, calm or news.\n"
    "• Your own voice: send a voice message or audio file (5–15 s of one person speaking). "
    "Then any text you send is spoken in that voice. For the most natural Malayalam, add "
    "the exact words of the clip with /transcript <words>, or as the audio's caption.\n"
    "• /lang picks the language (Malayalam by default), /format switches between a voice "
    "note and a WAV file, /forget deletes your sample.\n\n"
    "Only clone voices you have permission to use."
)


class TelegramError(Exception):
    def __init__(self, message: str, code: int = 0, retry_after: float = 0):
        super().__init__(message)
        self.code, self.retry_after = code, retry_after


class Telegram:
    """Just enough of the Bot API, standard library only."""

    def __init__(self, token: str, api: str = API):
        self.base = f"{api}/bot{token}/"
        self.files = f"{api}/file/bot{token}/"

    def _request(self, url: str, data: bytes | None, ctype: str | None, timeout: float) -> bytes:
        req = urllib.request.Request(url, data=data, method="POST" if data is not None else "GET")
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:  # nosec B310 - Telegram Bot API
                return res.read()
        except urllib.error.HTTPError as exc:
            return exc.read()  # the API explains itself in the JSON body
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            # The URL carries the token: never put it in a message.
            raise TelegramError(f"network: {getattr(exc, 'reason', type(exc).__name__)}") from None

    def call(self, method: str, params: dict | None = None, files: dict | None = None,
             timeout: float = 60):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if files:
            form = {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in params.items()}
            body, ctype = multipart(form, files)
        else:
            body, ctype = json.dumps(params).encode(), "application/json"
        for attempt in range(3):
            raw = self._request(self.base + method, body, ctype, timeout)
            try:
                out = json.loads(raw)
            except ValueError:
                raise TelegramError(f"{method}: unreadable reply") from None
            if out.get("ok"):
                return out.get("result")
            retry = (out.get("parameters") or {}).get("retry_after") or 0
            if out.get("error_code") == 429 and attempt < 2:
                time.sleep(min(float(retry) or 1, 30))
                continue
            raise TelegramError(f"{method}: {out.get('description', 'failed')}",
                                out.get("error_code") or 0, retry)

    def download(self, file_id: str) -> bytes:
        info = self.call("getFile", {"file_id": file_id})
        return self._request(self.files + info["file_path"], None, None, 120)


@dataclass
class ChatSettings:
    voice: str = "anjali"
    style: str = "clear"
    language: str = "ml"
    use_sample: bool = False
    sample_file: str = ""
    sample_text: str = ""
    format: str = "voice"  # or "file" (WAV)

    @classmethod
    def from_dict(cls, data: dict) -> "ChatSettings":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in names})


def _keyboard(prefix: str, options: list[tuple[str, str]], selected: str) -> dict:
    rows, row = [], []
    for value, label in options:
        row.append({"text": ("✓ " if value == selected else "") + label,
                    "callback_data": f"{prefix}:{value}"})
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return {"inline_keyboard": rows}


class Bot:
    def __init__(self, tg: Telegram, vs: VoiceStudio, data_dir: Path,
                 allow: set[str] | None = None, start_worker: bool = True):
        self.tg, self.vs, self.data = tg, vs, Path(data_dir)
        self.allow = {a.strip().lower() for a in (allow or set()) if a.strip()}
        (self.data / "samples").mkdir(parents=True, exist_ok=True)
        self._state_file = self.data / "state.json"
        try:
            raw = json.loads(self._state_file.read_text("utf-8"))
        except (OSError, ValueError):
            raw = {}
        self.chats = {k: ChatSettings.from_dict(v) for k, v in raw.items() if isinstance(v, dict)}
        self._lock = threading.Lock()
        self.jobs: queue.Queue = queue.Queue()
        self._busy = 0
        if start_worker:
            threading.Thread(target=self._worker, name="tts-worker", daemon=True).start()

    # ── state ──────────────────────────────────────────────────────────
    def settings(self, chat_id) -> ChatSettings:
        with self._lock:
            return self.chats.setdefault(str(chat_id), ChatSettings())

    def save(self):
        with self._lock:
            data = {k: asdict(v) for k, v in self.chats.items()}
        tmp = self._state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self._state_file)

    def allowed(self, user: dict) -> bool:
        if not self.allow:
            return True
        uid, name = str(user.get("id", "")), (user.get("username") or "").lower()
        return uid in self.allow or (bool(name) and ("@" + name in self.allow or name in self.allow))

    def send(self, chat_id, text: str, **extra):
        try:
            return self.tg.call("sendMessage", {"chat_id": chat_id, "text": text, **extra})
        except TelegramError as exc:
            log.warning("could not reply: %s", exc)

    # ── updates ────────────────────────────────────────────────────────
    def handle(self, update: dict):
        if "callback_query" in update:
            return self._on_button(update["callback_query"])
        msg = update.get("message")
        if not msg or "chat" not in msg:
            return
        chat_id, private = msg["chat"]["id"], msg["chat"].get("type") == "private"
        if not self.allowed(msg.get("from") or {}):
            if private:
                self.send(chat_id, "This bot is private. Your Telegram user ID is "
                          f"{(msg.get('from') or {}).get('id')}; ask its owner to add it.")
            return
        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            cmd, _, arg = text.partition(" ")
            return self._on_command(chat_id, cmd[1:].split("@", 1)[0].lower(), arg.strip(), msg, private)
        if not private:
            return  # in groups only /say speaks, and samples are never collected
        audio = msg.get("voice") or msg.get("audio") or self._audio_document(msg)
        if audio:
            return self._on_sample(chat_id, msg, audio)
        if msg.get("video_note") or msg.get("video"):
            return self.send(chat_id, "Send the voice as a voice message or an audio file, not a video.")
        if text:
            return self.enqueue(chat_id, text, msg.get("message_id"))
        self.send(chat_id, "Send text to speak, or a voice message to use as the voice. /help")

    @staticmethod
    def _audio_document(msg: dict) -> dict | None:
        doc = msg.get("document")
        if not doc:
            return None
        name = (doc.get("file_name") or "").lower()
        if (doc.get("mime_type") or "").startswith("audio/") or Path(name).suffix in SAMPLE_EXTS:
            return doc
        return None

    def _on_command(self, chat_id, cmd: str, arg: str, msg: dict, private: bool):
        s = self.settings(chat_id)
        if cmd in ("start", "help"):
            self.send(chat_id, HELP)
        elif cmd == "say":
            if arg:
                self.enqueue(chat_id, arg, msg.get("message_id"))
            else:
                self.send(chat_id, "Usage: /say <text to speak>")
        elif cmd == "voice":
            options = [(k, v["name"]) for k, v in VOICES.items()]
            if s.sample_file:
                options.append(("sample", "🎤 My sample"))
            self.send(chat_id, "Which voice?", reply_markup=_keyboard(
                "voice", options, "sample" if s.use_sample else s.voice))
        elif cmd == "style":
            self.send(chat_id, "How should the built-in voice sound?", reply_markup=_keyboard(
                "style", [(k, k.capitalize()) for k in STYLES], s.style))
        elif cmd in ("lang", "language"):
            if arg.lower() in LANGUAGES:
                s.language = arg.lower()
                self.save()
                self.send(chat_id, f"Language: {LANGUAGES[s.language]}")
            else:
                self.send(chat_id, "Which language will you type?", reply_markup=_keyboard(
                    "lang", list(LANGUAGES.items()), s.language))
        elif cmd == "transcript":
            if not s.sample_file:
                self.send(chat_id, "Send a voice sample first.")
            else:
                s.sample_text = arg
                self.save()
                self.send(chat_id, "Transcript saved." if arg else
                          "Transcript cleared; VoiceStudio will transcribe the sample itself.")
        elif cmd == "forget":
            self._forget(s)
            self.send(chat_id, "Your voice sample is deleted. Using the built-in voice "
                      f"{VOICES.get(s.voice, VOICES['anjali'])['name']}.")
        elif cmd == "format":
            s.format = "file" if s.format == "voice" else "voice"
            self.save()
            self.send(chat_id, "Replies come as WAV files." if s.format == "file"
                      else "Replies come as voice notes.")
        elif cmd == "settings":
            voice = ("your sample" + (" (with transcript)" if s.sample_text else "")
                     if s.use_sample and s.sample_file
                     else f"{VOICES.get(s.voice, VOICES['anjali'])['name']}, {s.style}")
            self.send(chat_id, f"Voice: {voice}\nLanguage: {LANGUAGES.get(s.language, s.language)}\n"
                      f"Replies: {'WAV file' if s.format == 'file' else 'voice note'}")
        elif private:
            self.send(chat_id, "I don't know that command. /help")

    def _forget(self, s: ChatSettings):
        if s.sample_file:
            (self.data / "samples" / s.sample_file).unlink(missing_ok=True)
        s.sample_file, s.sample_text, s.use_sample = "", "", False
        self.save()

    def _on_sample(self, chat_id, msg: dict, audio: dict):
        if (audio.get("file_size") or 0) > MAX_SAMPLE_BYTES:
            return self.send(chat_id, "That file is too big (20 MB at most). A clean 5–15 second clip works best.")
        try:
            data = self.tg.download(audio["file_id"])
        except TelegramError as exc:
            log.warning("sample download failed: %s", exc)
            return self.send(chat_id, "I couldn't download that audio. Please send it again.")
        ext = ".ogg" if msg.get("voice") else Path(audio.get("file_name") or "").suffix.lower()
        if ext not in SAMPLE_EXTS:
            ext = MIME_EXTS.get((audio.get("mime_type") or "").split(";")[0].lower(), ".wav")
        s = self.settings(chat_id)
        if s.sample_file:
            (self.data / "samples" / s.sample_file).unlink(missing_ok=True)
        s.sample_file = f"{chat_id}{ext}"
        (self.data / "samples" / s.sample_file).write_bytes(data)
        s.use_sample, s.sample_text = True, (msg.get("caption") or "").strip()
        self.save()
        secs = audio.get("duration")
        hint = ("" if s.sample_text else
                "\nFor the most natural Malayalam, also send the exact words of the clip: "
                "/transcript <words>")
        warn = ("\nThat clip is short; 5–15 seconds clones better." if secs and secs < 4 else
                "\nThat clip is long; the engine uses part of it. 5–15 seconds works best."
                if secs and secs > 30 else "")
        self.send(chat_id, "Got your voice sample. Now send any text and I'll speak it in this voice."
                  f"{warn}{hint}\n/voice switches back to a built-in voice; /forget deletes the sample.")

    def _on_button(self, cq: dict):
        data, user = cq.get("data") or "", cq.get("from") or {}
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        if chat_id is None or not self.allowed(user):
            return self._answer(cq, "Not allowed.")
        kind, _, value = data.partition(":")
        s = self.settings(chat_id)
        if kind == "voice" and value == "sample" and s.sample_file:
            s.use_sample, note = True, "Using your voice sample"
        elif kind == "voice" and value in VOICES:
            s.voice, s.use_sample, note = value, False, f"Voice: {VOICES[value]['name']}"
        elif kind == "style" and value in STYLES:
            s.style, s.use_sample, note = value, False, f"Style: {value}"
        elif kind == "lang" and value in LANGUAGES:
            s.language, note = value, f"Language: {LANGUAGES[value]}"
        else:
            return self._answer(cq, "That choice is no longer available.")
        self.save()
        self._answer(cq, note)
        selected = "sample" if kind == "voice" and s.use_sample else value
        markup = msg.get("reply_markup") or {}
        for row in markup.get("inline_keyboard", []):
            for b in row:
                label = b["text"].removeprefix("✓ ")
                b["text"] = ("✓ " if b.get("callback_data") == f"{kind}:{selected}" else "") + label
        try:
            self.tg.call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": msg.get("message_id"),
                                                    "reply_markup": markup})
        except TelegramError:
            pass  # unchanged markup is reported as an error; the choice is saved

    def _answer(self, cq: dict, text: str):
        try:
            self.tg.call("answerCallbackQuery", {"callback_query_id": cq.get("id"), "text": text})
        except TelegramError:
            pass

    # ── generation ─────────────────────────────────────────────────────
    def enqueue(self, chat_id, text: str, reply_to=None):
        s = self.settings(chat_id)
        sample = None
        if s.use_sample and s.sample_file:
            try:
                sample = (self.data / "samples" / s.sample_file).read_bytes()
            except OSError:
                self._forget(s)
                return self.send(chat_id, "Your voice sample is gone; send it again, or use /voice.")
        req = SpeakRequest(text=text, language=s.language, voice=s.voice, style=s.style,
                           sample=sample, sample_name=s.sample_file, sample_text=s.sample_text)
        with self._lock:
            ahead = self._busy + self.jobs.qsize()
        if ahead:
            self.send(chat_id, f"Queued: {ahead} ahead of you.")
        self.jobs.put((chat_id, req, s.format, reply_to))

    def _worker(self):
        while True:
            job = self.jobs.get()
            with self._lock:
                self._busy += 1
            try:
                self.speak(*job)
            except Exception:  # keep the worker alive whatever one job does
                log.exception("generation job failed")
            finally:
                with self._lock:
                    self._busy -= 1

    def speak(self, chat_id, req: SpeakRequest, fmt: str = "voice", reply_to=None):
        done = threading.Event()

        def recording():
            while True:
                try:
                    self.tg.call("sendChatAction", {"chat_id": chat_id, "action": "record_voice"}, timeout=10)
                except TelegramError:
                    pass
                if done.wait(4.5):
                    return

        threading.Thread(target=recording, daemon=True).start()
        reply = {"reply_parameters": {"message_id": reply_to, "allow_sending_without_reply": True}} if reply_to else {}
        try:
            try:
                wav, engine = self.vs.speak(req)
            except VoiceStudioError as exc:
                return self.send(chat_id, f"⚠️ {exc}", **reply)
            ogg = to_ogg_opus(wav) if fmt == "voice" else None
            if ogg:
                secs = wav_seconds(wav)
                self.tg.call("sendVoice", {"chat_id": chat_id, "duration": int(secs) if secs else None,
                                           **reply}, files={"voice": ("voice.ogg", ogg)}, timeout=120)
            else:
                self.tg.call("sendDocument", {"chat_id": chat_id, "caption": f"{engine} · WAV", **reply},
                             files={"document": ("voice.wav", wav)}, timeout=180)
        except TelegramError as exc:
            log.warning("could not send the audio: %s", exc)
            self.send(chat_id, "The audio was made but Telegram would not take it. Try a shorter text.")
        finally:
            done.set()

    # ── main loop ──────────────────────────────────────────────────────
    def run(self):
        try:
            me = self.tg.call("getMe")
        except TelegramError as exc:
            if exc.code in (401, 404):
                raise SystemExit("Telegram rejected the bot token. Create a bot with @BotFather "
                                 "and pass its token (TELEGRAM_BOT_TOKEN).") from None
            raise SystemExit(f"Can't reach Telegram ({exc}).") from None
        try:
            self.tg.call("setMyCommands", {"commands": [{"command": c, "description": d} for c, d in COMMANDS]})
        except TelegramError:
            pass
        log.info("Telegram bot @%s is running%s.", me.get("username"),
                 "" if self.allow else " and answers ANYONE (pass --allow to limit it)")
        offset, backoff = None, 1
        while True:
            try:
                updates = self.tg.call("getUpdates", {"offset": offset, "timeout": 50,
                                                      "allowed_updates": ["message", "callback_query"]},
                                       timeout=65)
                backoff = 1
            except TelegramError as exc:
                if exc.code == 409:
                    log.error("Another copy of this bot is running; stop it first.")
                else:
                    log.warning("Telegram: %s (retrying in %ss)", exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for update in updates or []:
                offset = update["update_id"] + 1
                try:
                    self.handle(update)
                except Exception:
                    log.exception("could not handle an update")

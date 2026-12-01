"""The web page and Telegram bot send text (and a sample to clone) to VoiceStudio."""
import base64
import email.parser
import email.policy
import json
import shutil
import struct
import sys
import threading
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "voice-companion"))

import telegram_bot  # noqa: E402
import vs_client  # noqa: E402
import web_app  # noqa: E402
from vs_client import SpeakRequest, VoiceStudio, VoiceStudioError  # noqa: E402


def tiny_wav(seconds=0.5, rate=16000) -> bytes:
    buf = BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(struct.pack("<h", 0) * int(seconds * rate))
    return buf.getvalue()


class FakeVoiceStudio:
    """Just /engines/tts and /generate, recording what /generate received."""

    def __init__(self, available=("omnivoice", "indic-parler-tts", "indicf5"), fail=None):
        self.requests, outer = [], self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _reply(self, status, body, ctype):
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                rows = [{"id": e, "display_name": e.upper(), "available": e in available,
                         "supports_cloning": e != "indic-parler-tts"}
                        for e in ("omnivoice", "indic-parler-tts", "indicf5", "mms-tts-mal")]
                self._reply(200, json.dumps({"active": "omnivoice", "backends": rows}).encode(),
                            "application/json")

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                got = {}
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    data = part.get_payload(decode=True)
                    got[name] = (part.get_filename(), data) if part.get_filename() else data.decode()
                outer.requests.append(got)
                if fail:
                    return self._reply(fail[0], json.dumps({"detail": fail[1]}).encode(), "application/json")
                self._reply(200, tiny_wav(), "audio/wav")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"


@pytest.fixture
def studio():
    fake = FakeVoiceStudio()
    yield fake
    fake.httpd.shutdown()


@pytest.fixture
def page(studio):
    httpd = web_app.serve(VoiceStudio(studio.url, api_key=""), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def post(url, payload, headers=None):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, dict(res.headers), res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


# ── choosing the voice and engine ────────────────────────────────────────────

def test_named_malayalam_speakers_are_used_only_for_malayalam():
    assert vs_client.describe("harish", "calm", "ml").startswith("Harish speaks Malayalam with a calm")
    assert vs_client.describe("harish", "calm", "ta").startswith("A male speaker speaks Tamil")
    assert vs_client.describe("nobody", "nope", "ml").startswith("Anjali speaks Malayalam with a clear")


@pytest.mark.parametrize("req, available, engine", [
    (SpeakRequest("x"), {"omnivoice", "indic-parler-tts"}, "indic-parler-tts"),
    (SpeakRequest("x"), {"omnivoice", "mms-tts-mal"}, "mms-tts-mal"),
    (SpeakRequest("x", sample=b"a", sample_text="words"), {"indicf5", "omnivoice"}, "indicf5"),
    (SpeakRequest("x", sample=b"a"), {"indicf5", "omnivoice"}, "omnivoice"),
    (SpeakRequest("x", sample=b"a", sample_text="w", language="en"), {"indicf5"}, "omnivoice"),
    (SpeakRequest("x", sample=b"a", sample_text="words"), {"omnivoice"}, "omnivoice"),
    (SpeakRequest("x", engine="omnivoice"), set(), "omnivoice"),
])
def test_engine_follows_the_voice_and_what_is_installed(req, available, engine):
    assert vs_client.pick_engine(req, available) == engine


def test_no_builtin_voice_engine_says_what_to_install():
    with pytest.raises(VoiceStudioError, match="install"):
        vs_client.pick_engine(SpeakRequest("x", language="en"), {"omnivoice", "mms-tts-mal"})


@pytest.mark.parametrize("name, kept", [
    ("rec.webm", "sample.webm"), ("Clip.OGG", "sample.ogg"), ("safari.mp4", "sample.m4a"),
    ("weird.exe", "sample.wav"), ("", "sample.wav"),
])
def test_sample_keeps_an_extension_voicestudio_decodes(name, kept):
    assert vs_client.sample_filename(name) == kept


# ── web page ─────────────────────────────────────────────────────────────────

def test_page_and_options_load(page):
    with urllib.request.urlopen(page + "/", timeout=10) as res:
        assert b"VoiceStudio Speak" in res.read()
        assert "frame-ancestors 'none'" in res.headers["Content-Security-Policy"]
    with urllib.request.urlopen(page + "/api/options", timeout=10) as res:
        opts = json.loads(res.read())
    assert {e["id"] for e in opts["engines"]} == {"omnivoice", "indic-parler-tts", "indicf5"}
    assert opts["error"] is None and opts["languages"]["ml"] == "Malayalam"


def test_builtin_voice_is_described_to_indic_parler(page, studio):
    status, headers, body = post(page + "/api/speak", {
        "text": "  നമസ്കാരം  ", "voice": "harish", "style": "calm", "speed": 1.1})
    assert status == 200 and headers["Content-Type"] == "audio/wav" and body[:4] == b"RIFF"
    assert headers["X-Engine"] == "indic-parler-tts"
    got = studio.requests[-1]
    assert got["text"] == "നമസ്കാരം" and got["language"] == "ml" and got["speed"] == "1.1"
    assert got["instruct"].startswith("Harish speaks Malayalam") and "ref_audio" not in got


def test_sample_is_cloned_with_its_transcript(page, studio):
    clip = b"\x1aE\xdf\xa3 webm bytes"
    status, headers, _ = post(page + "/api/speak", {
        "text": "ഹലോ", "sample": base64.b64encode(clip).decode(), "sample_name": "recording.webm",
        "sample_text": "എന്റെ ശബ്ദം"})
    assert status == 200 and headers["X-Engine"] == "indicf5"
    got = studio.requests[-1]
    assert got["ref_audio"] == ("sample.webm", clip) and got["ref_text"] == "എന്റെ ശബ്ദം"
    assert "instruct" not in got


def test_voicestudio_refusal_reaches_the_page():
    fake = FakeVoiceStudio(fail=(400, "IndicF5 needs the reference transcript"))
    httpd = web_app.serve(VoiceStudio(fake.url, api_key=""), "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        status, _, body = post(f"http://127.0.0.1:{httpd.server_port}/api/speak", {"text": "x"})
        assert status == 502 and "needs the reference transcript" in json.loads(body)["error"]
    finally:
        httpd.shutdown(); fake.httpd.shutdown()


@pytest.mark.parametrize("detail, shown, hidden", [
    ({"code": "model_licence_required",
      "message": "Licence not accepted for k2-fsa/OmniVoice. Review and accept it in Model Catalogue."},
     "Licence not accepted for k2-fsa/OmniVoice", "API key"),
    ("authenticated consumer required", "OMNIVOICE_API_KEY", "consumer required"),
])
def test_a_403_says_why_voicestudio_refused(detail, shown, hidden):
    fake = FakeVoiceStudio(fail=(403, detail))
    try:
        with pytest.raises(VoiceStudioError) as exc:
            VoiceStudio(fake.url, api_key="").speak(SpeakRequest("x", engine="omnivoice"))
        assert shown in str(exc.value) and hidden not in str(exc.value)
    finally:
        fake.httpd.shutdown()


def test_unreachable_voicestudio_is_explained():
    vs = VoiceStudio("http://127.0.0.1:9", api_key="", timeout=5)
    with pytest.raises(VoiceStudioError, match="Can't reach VoiceStudio"):
        vs.speak(SpeakRequest("hello"))


def test_bad_requests_are_refused(page):
    req = urllib.request.Request(page + "/api/speak", data=b"text=hi", method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 415  # cross-site forms can't send JSON
    status, _, body = post(page + "/api/speak", {"text": "x", "sample": "not base64!"})
    assert status == 502 and "did not upload" in json.loads(body)["error"]


def test_password_guards_every_route(studio):
    httpd = web_app.serve(VoiceStudio(studio.url, api_key=""), "127.0.0.1", 0, password="s3cret")
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{httpd.server_port}"
    try:
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(url + "/", timeout=10)
        assert exc.value.code == 401 and "Basic" in exc.value.headers["WWW-Authenticate"]
        assert post(url + "/api/speak", {"text": "x"})[0] == 401
        auth = "Basic " + base64.b64encode(b"anyone:s3cret").decode()
        assert post(url + "/api/speak", {"text": "x"}, {"Authorization": auth})[0] == 200
    finally:
        httpd.shutdown()


def test_sharing_on_the_network_needs_a_password(studio):
    vs = VoiceStudio(studio.url, api_key="")
    with pytest.raises(SystemExit, match="password"):
        web_app.serve(vs, "0.0.0.0", 0)
    for kwargs in ({"password": "pw"}, {"open_network": True}):
        web_app.serve(vs, "0.0.0.0", 0, **kwargs).server_close()


def test_a_busy_port_is_explained_not_a_traceback(studio):
    taken = ThreadingHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    try:
        with pytest.raises(SystemExit, match="already in use.*may already be running"):
            web_app.serve(VoiceStudio(studio.url, api_key=""), "127.0.0.1", taken.server_port)
    finally:
        taken.server_close()


# ── Telegram bot ─────────────────────────────────────────────────────────────

class FakeTelegram:
    def __init__(self, files=None):
        self.calls, self.files = [], files or {}

    def call(self, method, params=None, files=None, timeout=60):
        self.calls.append((method, params or {}, files))
        return {"message_id": len(self.calls)}

    def download(self, file_id):
        return self.files[file_id]

    def sent(self, method):
        return [(p, f) for m, p, f in self.calls if m == method]


class FakeStudio:
    def __init__(self, error=None):
        self.requests, self.error = [], error

    def speak(self, req):
        self.requests.append(req)
        if self.error:
            raise VoiceStudioError(self.error)
        return tiny_wav(2.0), "indic-parler-tts"


def message(text=None, chat=100, user=100, kind="private", **extra):
    return {"update_id": 1, "message": {
        "message_id": 5, "chat": {"id": chat, "type": kind},
        "from": {"id": user, "username": "meera"}, **({"text": text} if text else {}), **extra}}


def make_bot(tmp_path, tg=None, studio=None, allow=None):
    return telegram_bot.Bot(tg or FakeTelegram(), studio or FakeStudio(), tmp_path, allow,
                            start_worker=False)


def run_jobs(bot):
    while not bot.jobs.empty():
        bot.speak(*bot.jobs.get())


def test_text_comes_back_as_a_voice_note(tmp_path, monkeypatch):
    monkeypatch.setattr(telegram_bot, "to_ogg_opus", lambda wav: b"OggS-fake")
    bot = make_bot(tmp_path)
    bot.handle(message("എല്ലാവർക്കും നമസ്കാരം"))
    run_jobs(bot)
    req = bot.vs.requests[0]
    assert req.text == "എല്ലാവർക്കും നമസ്കാരം" and req.voice == "anjali" and req.sample is None
    (params, files), = bot.tg.sent("sendVoice")
    assert files == {"voice": ("voice.ogg", b"OggS-fake")} and params["duration"] == 2
    assert params["reply_parameters"]["message_id"] == 5


def test_wav_file_when_asked_or_without_ffmpeg(tmp_path, monkeypatch):
    monkeypatch.setattr(telegram_bot, "to_ogg_opus", lambda wav: None)
    bot = make_bot(tmp_path)
    bot.handle(message("hello"))
    run_jobs(bot)
    (params, files), = bot.tg.sent("sendDocument")
    assert files["document"][0] == "voice.wav" and files["document"][1][:4] == b"RIFF"


def test_voice_message_becomes_the_voice(tmp_path):
    tg = FakeTelegram({"F1": b"OggS sample"})
    bot = make_bot(tmp_path, tg)
    bot.handle(message(voice={"file_id": "F1", "duration": 9, "mime_type": "audio/ogg"},
                       caption="ഇത് എന്റെ ശബ്ദമാണ്"))
    assert (tmp_path / "samples" / "100.ogg").read_bytes() == b"OggS sample"
    bot.handle(message("പുതിയ വാചകം"))
    run_jobs(bot)
    req = bot.vs.requests[0]
    assert req.sample == b"OggS sample" and req.sample_name == "100.ogg"
    assert req.sample_text == "ഇത് എന്റെ ശബ്ദമാണ്"


def test_audio_file_keeps_its_format_and_transcript_command(tmp_path):
    tg = FakeTelegram({"F2": b"ID3 mp3"})
    bot = make_bot(tmp_path, tg)
    bot.handle(message(audio={"file_id": "F2", "duration": 12, "mime_type": "audio/mpeg"}))
    assert (tmp_path / "samples" / "100.mp3").exists()
    bot.handle(message("/transcript എന്റെ വാക്കുകൾ"))
    assert bot.settings(100).sample_text == "എന്റെ വാക്കുകൾ"


def test_forget_deletes_the_sample(tmp_path):
    bot = make_bot(tmp_path, FakeTelegram({"F1": b"OggS"}))
    bot.handle(message(voice={"file_id": "F1", "duration": 8}))
    bot.handle(message("/forget"))
    assert not list((tmp_path / "samples").iterdir())
    assert bot.settings(100).use_sample is False


def test_private_bot_tells_a_stranger_their_id(tmp_path):
    bot = make_bot(tmp_path, allow={"42", "@Meera"})
    stranger = message("hi", chat=7, user=7)
    stranger["message"]["from"] = {"id": 7}
    bot.handle(stranger)
    (params, _), = bot.tg.sent("sendMessage")
    assert "7" in params["text"] and bot.jobs.empty()
    bot.handle(message("hi"))  # @meera, matched case-insensitively
    assert bot.jobs.qsize() == 1


def test_groups_only_speak_on_say_and_never_collect_samples(tmp_path):
    bot = make_bot(tmp_path, FakeTelegram({"F1": b"x"}))
    bot.handle(message("chatter", chat=-5, kind="group"))
    bot.handle(message(chat=-5, kind="group", voice={"file_id": "F1"}))
    assert bot.jobs.empty() and not list((tmp_path / "samples").iterdir())
    bot.handle(message("/say@VoiceBot ഹലോ", chat=-5, kind="group"))
    assert bot.jobs.get()[1].text == "ഹലോ"


def test_buttons_switch_the_voice_and_tick_the_choice(tmp_path):
    bot = make_bot(tmp_path)
    bot.handle(message("/voice"))
    (params, _), = bot.tg.sent("sendMessage")
    markup = params["reply_markup"]
    assert markup["inline_keyboard"][0][0]["text"] == "✓ Anjali"
    bot.handle({"update_id": 2, "callback_query": {
        "id": "q", "data": "voice:harish", "from": {"id": 100, "username": "meera"},
        "message": {"message_id": 9, "chat": {"id": 100}, "reply_markup": markup}}})
    assert bot.settings(100).voice == "harish"
    (edit, _), = bot.tg.sent("editMessageReplyMarkup")
    labels = [b["text"] for b in edit["reply_markup"]["inline_keyboard"][0]]
    assert labels == ["Anjali", "Anju", "✓ Harish"]
    assert make_bot(tmp_path).settings(100).voice == "harish"  # survives a restart


def test_voicestudio_problems_are_explained_in_the_chat(tmp_path):
    bot = make_bot(tmp_path, studio=FakeStudio(error="Install Indic Parler-TTS"))
    bot.handle(message("hello"))
    run_jobs(bot)
    assert any("Install Indic Parler-TTS" in p["text"] for p, _ in bot.tg.sent("sendMessage"))


def test_network_errors_never_reveal_the_token():
    tg = telegram_bot.Telegram("123:SECRET-TOKEN", api="http://127.0.0.1:9")
    with pytest.raises(telegram_bot.TelegramError) as exc:
        tg.call("getMe", timeout=5)
    assert "SECRET" not in str(exc.value)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_wav_becomes_an_ogg_opus_voice_note():
    assert vs_client.to_ogg_opus(tiny_wav(1.0, 24000))[:4] == b"OggS"


def test_bot_needs_a_token(monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "voice_companion_main", ROOT / "voice-companion/__main__.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setattr(cli.os, "environ", {})
    with pytest.raises(SystemExit) as exc:
        cli.main(["telegram"])
    assert exc.value.code == 2

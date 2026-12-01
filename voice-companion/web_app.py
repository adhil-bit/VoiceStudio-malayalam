"""A one-page web app: type text, optionally give a voice sample, get audio.

The page talks only to this server, which forwards to VoiceStudio. VoiceStudio
can stay on loopback (and keep its API key) while this page is shared.
"""
from __future__ import annotations

import base64
import binascii
import errno
import hmac
import ipaddress
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from vs_client import (LANGUAGES, MAX_SAMPLE_BYTES, STYLES, VOICES, SpeakRequest,
                       VoiceStudio, VoiceStudioError)

log = logging.getLogger("voice_companion.web")
PAGE = Path(__file__).with_name("page.html")
MAX_BODY = MAX_SAMPLE_BYTES * 4 // 3 + 64 * 1024  # base64 sample + text
HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; script-src 'self' 'unsafe-inline'; "
                                "style-src 'self' 'unsafe-inline'; media-src 'self' blob:; "
                                "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_speak(body: dict) -> SpeakRequest:
    sample = None
    if body.get("sample"):
        try:
            sample = base64.b64decode(body["sample"], validate=True)
        except (binascii.Error, ValueError, TypeError):
            raise VoiceStudioError("The voice sample did not upload correctly; try again.") from None
    try:
        speed = float(body.get("speed") or 1.0)
    except (TypeError, ValueError):
        speed = 1.0
    return SpeakRequest(
        text=str(body.get("text") or ""), language=str(body.get("language") or "ml"),
        voice=str(body.get("voice") or "anjali"), style=str(body.get("style") or "clear"),
        sample=sample, sample_name=str(body.get("sample_name") or "sample.wav"),
        sample_text=str(body.get("sample_text") or ""), engine=str(body.get("engine") or ""),
        speed=speed,
    )


def make_handler(vs: VoiceStudio, password: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "VoiceCompanion"

        def log_message(self, fmt, *args):  # no request text in logs
            log.debug("%s %s", self.address_string(), fmt % args)

        def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in {**HEADERS, **(extra or {})}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: dict):
            self._send(status, json.dumps(payload).encode(), "application/json; charset=utf-8")

        def _authorized(self) -> bool:
            if not password:
                return True
            got = self.headers.get("Authorization", "")
            if got.startswith("Basic "):
                try:
                    _, _, given = base64.b64decode(got[6:]).decode("utf-8").partition(":")
                except (binascii.Error, UnicodeDecodeError):
                    given = ""
                if hmac.compare_digest(given.encode(), password.encode()):
                    return True
            self._send(401, b"Password required", "text/plain; charset=utf-8",
                       {"WWW-Authenticate": 'Basic realm="Voice", charset="UTF-8"'})
            return False

        def do_GET(self):
            if not self._authorized():
                return
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif path == "/api/options":
                try:
                    engines = [{"id": e["id"], "name": e.get("display_name") or e["id"],
                                "clone": bool(e.get("supports_cloning"))}
                               for e in vs.engines() if e.get("available")]
                    error = None
                except VoiceStudioError as exc:
                    engines, error = [], str(exc)
                self._json(200, {
                    "engines": engines, "error": error,
                    "voices": [{"id": k, **v} for k, v in VOICES.items()],
                    "styles": list(STYLES), "languages": LANGUAGES,
                })
            else:
                self._send(404, b"Not found", "text/plain; charset=utf-8")

        def do_POST(self):
            if not self._authorized():
                return
            if self.path.split("?", 1)[0] != "/api/speak":
                return self._send(404, b"Not found", "text/plain; charset=utf-8")
            # JSON only: a cross-site form cannot send it without a CORS preflight.
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(415, {"error": "Send JSON."})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length <= 0 or length > MAX_BODY:
                return self._json(413, {"error": "The request is too big (voice sample 20 MB at most)."})
            try:
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "The request was not valid JSON."})
            try:
                wav, engine = vs.speak(parse_speak(body))
            except VoiceStudioError as exc:
                return self._json(502, {"error": str(exc)})
            self._send(200, wav, "audio/wav", {"X-Engine": engine,
                                               "Content-Disposition": 'inline; filename="voice.wav"'})

    return Handler


def serve(vs: VoiceStudio, host: str = "127.0.0.1", port: int = 3910,
          password: str | None = None, open_network: bool = False) -> ThreadingHTTPServer:
    """Build (not start) the server; ``serve_forever()`` runs it."""
    if not password and not open_network and not is_loopback(host):
        raise SystemExit(
            f"Refusing to share the page on {host} without a password: anyone who can "
            "reach it could clone voices with your computer. Pass --password (or set "
            "VOICE_WEB_PASSWORD), or --no-password if this network is yours alone.")
    try:
        httpd = ThreadingHTTPServer((host, port), make_handler(vs, password))
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        shown = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
        raise SystemExit(
            f"Port {port} is already in use. The page may already be running: open "
            f"http://{shown}:{port}. Otherwise stop what uses that port, or pass "
            f"--port {port + 1}.") from None
    httpd.daemon_threads = True
    return httpd

"""Speak text with your running VoiceStudio from a web page or a Telegram bot.

    python voice-companion web                 # http://127.0.0.1:3910
    python voice-companion telegram --token 123:ABC --allow 987654321
    python voice-companion all --token 123:ABC   # both at once

Both send text (and an optional voice sample to clone) to VoiceStudio's
/generate. VoiceStudio must be running (the desktop app, or
``python backend/main.py``). Python 3.9+, standard library only; ffmpeg on PATH
lets the bot reply with voice notes instead of WAV files.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from vs_client import DEFAULT_SERVER, VoiceStudio  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="voice-companion", description=__doc__.split("\n\n")[0])
    p.add_argument("mode", choices=["web", "telegram", "all"])
    p.add_argument("--server", default=DEFAULT_SERVER, help="VoiceStudio address (VOICESTUDIO_URL)")
    p.add_argument("--timeout", type=float, default=900, help="seconds to wait for one take")
    web = p.add_argument_group("web page")
    web.add_argument("--host", default="127.0.0.1", help="0.0.0.0 shares it on your network")
    web.add_argument("--port", type=int, default=3910)
    web.add_argument("--password", default=os.environ.get("VOICE_WEB_PASSWORD"),
                     help="ask for this password (any user name) — VOICE_WEB_PASSWORD")
    web.add_argument("--no-password", action="store_true",
                     help="share on the network without a password (trusted networks only)")
    bot = p.add_argument_group("Telegram bot")
    bot.add_argument("--token", default=os.environ.get("TELEGRAM_BOT_TOKEN"),
                     help="bot token from @BotFather — TELEGRAM_BOT_TOKEN")
    bot.add_argument("--allow", default=os.environ.get("TELEGRAM_ALLOWED_USERS", ""),
                     help="comma-separated user IDs or @usernames allowed to use the bot "
                          "(TELEGRAM_ALLOWED_USERS); empty = anyone")
    bot.add_argument("--data", type=Path, default=Path.home() / ".voicestudio-companion",
                     help="where the bot keeps settings and voice samples")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if args.mode in ("telegram", "all") and not args.token:
        p.error("the Telegram bot needs --token (or TELEGRAM_BOT_TOKEN) from @BotFather")
    vs = VoiceStudio(args.server, timeout=args.timeout)

    httpd = None
    if args.mode in ("web", "all"):
        from web_app import serve
        httpd = serve(vs, args.host, args.port, args.password, open_network=args.no_password)
        shown = "127.0.0.1" if args.host in ("0.0.0.0", "::") else args.host
        logging.info("Web page: http://%s:%s (VoiceStudio at %s)", shown, httpd.server_port, vs.server)
    try:
        if args.mode in ("telegram", "all"):
            from telegram_bot import Bot, Telegram
            if httpd:
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
            allow = {a for a in args.allow.split(",") if a.strip()}
            Bot(Telegram(args.token), vs, args.data, allow).run()
        else:
            httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

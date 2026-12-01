# Voice companion: web page and Telegram bot

Type text and get it back as speech, in a built-in voice or in the voice of a
sample you give, from a browser or a Telegram chat. Both are thin front ends
for your running VoiceStudio: the speech is made on your computer by the same
`/generate` call the app uses.

| You give | Engine it uses (Auto) |
|---|---|
| Text + a built-in voice (Anjali, Anju, Harish) and a style | Indic Parler-TTS; MMS-TTS Malayalam if that is the only one installed |
| Text + a voice sample + the sample's exact words | IndicF5 when installed (most natural Malayalam), otherwise OmniVoice |
| Text + a voice sample alone | OmniVoice; VoiceStudio transcribes the sample itself |

"More options" on the page (or the engine list VoiceStudio reports) lets you
pick another installed engine. Install engines in VoiceStudio under
**Engines**; see [docs/malayalam.md](../docs/malayalam.md).

## Requirements

- VoiceStudio running on the same computer (the desktop app, or
  `python backend/main.py`), at `http://127.0.0.1:3900` unless you pass
  `--server` or set `VOICESTUDIO_URL`. If VoiceStudio has an API key, set
  `OMNIVOICE_API_KEY` for the companion too.
- Python 3.9 or later. Standard library only; nothing to install.
- Optional: `ffmpeg` on `PATH`, so the bot replies with voice notes. Without
  it the bot sends WAV files.

## Web page

```bash
python voice-companion web
```

Open <http://127.0.0.1:3910>. Type text (Malayalam script for Malayalam), then
either pick a built-in voice and style, or open **My voice sample** and upload
or record a clean 5–15 second clip of one person. Adding the clip's exact
words gives the most natural Malayalam. Each take plays in the page and has a
**Download WAV** link.

To use it from your phone or another computer on your network, give it a
password (any user name works in the browser prompt):

```bash
VOICE_WEB_PASSWORD='choose-one' python voice-companion web --host 0.0.0.0
```

It refuses to listen on the network without a password, because anyone who
can reach it could clone voices with your computer; `--no-password` overrides
that on a network that is yours alone. Browsers allow microphone recording
only on `https://` or `localhost`; over plain `http` on the network, upload a
clip instead.

The page only talks to the companion, which forwards to VoiceStudio, so
VoiceStudio itself can stay on loopback.

## Telegram bot

1. In Telegram, message **@BotFather**, send `/newbot` and copy the token.
2. Find your Telegram user ID: run the bot once with `--allow 0` and message
   it; it replies with your ID because you are not on its list yet.
3. Run:

   ```bash
   TELEGRAM_BOT_TOKEN='123456:ABC…' python voice-companion telegram --allow 987654321
   ```

`--allow` (or `TELEGRAM_ALLOWED_USERS`) takes comma-separated user IDs or
`@usernames`. Without it the bot answers anyone who finds it, using your
computer, so set it unless that is what you want.

In a private chat with the bot:

| Send | It does |
|---|---|
| Any text | Replies with it spoken |
| A voice message or audio file | Keeps it as your voice; text after that is spoken in it. A caption is taken as the clip's exact words |
| `/transcript <words>` | Sets the exact words of your sample |
| `/voice` | Pick Anjali, Anju, Harish or your sample |
| `/style` | Clear, excited, calm or news |
| `/lang` | Language you type (Malayalam by default) |
| `/format` | Voice note or WAV file |
| `/forget` | Deletes your sample |
| `/settings`, `/help` | Show settings and help |

In groups the bot only speaks on `/say <text>` and never collects voice
samples. Requests are spoken one at a time; the bot tells you when you are
queued.

The bot keeps each chat's settings and voice sample in
`~/.voicestudio-companion` (change with `--data`) until `/forget`. It uses
long polling, so it needs no public address. Text and audio you exchange with
it pass through Telegram's servers; the speech itself is generated on your
computer.

## Both at once

```bash
TELEGRAM_BOT_TOKEN='…' python voice-companion all --allow 987654321
```

Run it next to VoiceStudio for as long as you want the page and bot available.

## When a take fails or is slow

The page and bot show VoiceStudio's own message. The common ones:

- **"Licence not accepted for …"**: the engine's model has a licence to
  accept first, in VoiceStudio's **Model Catalogue**. OmniVoice's weights are
  non-commercial (CC-BY-NC).
- **Slow first take with a voice sample**: with no transcript, VoiceStudio
  loads a speech-recognition model to transcribe the clip, which takes minutes
  on a computer without an NVIDIA GPU. Type the clip's exact words (in its own
  language and script) to skip that. VoiceStudio remembers a clip's transcript,
  so later takes with the same clip are faster.
- **"Not enough free memory to prepare this … voice reference"**: use a
  5–10 second clip, add its transcript, and close memory-heavy apps (video
  renders, many browser tabs). Restarting VoiceStudio returns memory it holds.

The sample may be in another language than the text (a Tamil clip speaking
Malayalam, for example): keep **Language** on the text's language. The voice
carries over, and so does some of the sample's accent.

## Use voices fairly

Only clone voices you have permission to use, and label the result as
synthetic speech. The reference clips from
`scripts/malayalam_reference_voices.py` come with their own licence and
credit requirements (see [docs/malayalam.md](../docs/malayalam.md)).

# RAJAN X HINATA 🎀

Personal Telegram voice chat music bot with an owner website. YouTube (via yt-dlp) is the only source. No API keys besides your own Telegram ones.

## Variables

| Name | Value |
|---|---|
| `BOT_TOKEN` | from @BotFather |
| `OWNER_ID` | your numeric Telegram user id |

Attach a **volume** to the service (mount path `/data`). Without it the SQLite database, including your Telegram login, is lost on every deploy.

## Setup

1. Send `/start` to your bot on Telegram (so it can message you).
2. Open the website, press "Send code", enter the code the bot sent you.
3. Enter API ID and API Hash (from https://my.telegram.org), the assistant account's phone number, the OTP and the 2FA password if it has one.
4. Add the bot to your group as admin (with "invite users"), start a voice chat and send `/play song name`.

Commands: `/play /pause /resume /skip /stop /queue /volume /loop /shuffle /ping /stats /help`

Only `OWNER_ID` can control the bot unless you allow group members on the website. Commands sent in the
bot's private chat act on the group selected on the website.

Telegram allows an account to be in a voice chat from one device at a time: while the bot is playing,
don't join that same voice chat from your phone with the connected account.

`tools/make_background.py` renders the background video.

The session, API hash and cookies are encrypted with a key derived from `BOT_TOKEN`. If you change the token, log in again.

YouTube sometimes blocks cloud server IPs ("confirm you're not a bot"). If that happens, paste a `cookies.txt` of a spare YouTube account in the website.

## Run locally

    pip install -r requirements.txt   # also needs ffmpeg and deno
    BOT_TOKEN=... OWNER_ID=... python -m musicbot
    python -m unittest discover tests

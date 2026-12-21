"""HTML for the owner website. Every value from Telegram or YouTube is escaped here."""
from html import escape

from aiohttp import web

from .player import LOOP_MODES, MAX_VOLUME

BRAND = "RAJAN X HINATA 🎀"


def page(body: str, media: dict, status: int = 200, app: bool = False) -> web.Response:
    """media: {"hero": url, "video": url}. app=True adds the dashboard's live refresh."""
    return web.Response(status=status, content_type="text/html", text=(
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'><meta name=theme-color content='#140a22'>"
        f"<title>{BRAND}</title><link rel=stylesheet href=/static/style.css></head>"
        f"<body class='{'app' if app else 'gate'}'>"
        f"<video class=bg autoplay muted loop playsinline poster=/static/poster.jpg src='{media['video']}'></video>"
        "<div class=veil></div><div id=petals aria-hidden=true></div>"
        f"<main>{body}</main><script src=/static/app.js></script></body></html>"))


def note(message: str, error: bool = False) -> str:
    return f"<div class='msg {'err' if error else ''}' role=status>{escape(message)}</div>" if message else ""


def card(title: str, body: str, extra: str = "") -> str:
    return f"<section class='card {extra}'><h2>{title}</h2>{body}</section>"


def button(label: str, name: str = "", value: str = "", kind: str = "") -> str:
    attrs = f" name={name} value='{escape(value)}'" if name else ""
    return f"<button class='{kind}'{attrs}>{label}</button>"


def form(path: str, token: str, inner: str, extra: str = "") -> str:
    return f"<form method=post action={path} {extra}>{token}{inner}</form>"


def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}"


# ---- signed out ----
def gate(media: dict, inner: str, status: int = 200) -> web.Response:
    return page(f"<div class=login><img class=hero src='{media['hero']}' alt='Anime girl with sakura blossoms'>"
                f"<h1 class=brand>{BRAND}</h1><p class=tag>Personal voice chat music system</p>{inner}</div>",
                media, status)


# ---- dashboard ----
def header(media: dict, token: str) -> str:
    return (f"<header class=top><img src='{media['hero']}' alt=''><div><h1 class=brand>{BRAND}</h1>"
            "<p class=tag>Owner dashboard</p></div>"
            f"{form('/auth/logout', token, button('Logout', kind='ghost'))}</header>")


def status_chips(tg) -> str:
    bot_on = bool(tg.running and tg.bot and getattr(tg.bot, "is_connected", True))
    user_on = bool(tg.running and tg.user and getattr(tg.user, "is_connected", True))
    voice = len(tg.player.queues) if tg.player else 0
    account = "Connected" if user_on else ("Saved, offline" if tg.configured else "Not connected")
    chips = (("Telegram bot", "Online" if bot_on else "Offline", bot_on),
             ("Personal account", account, user_on),
             ("Voice chat", f"{voice} active" if voice else "Idle", bool(voice)))
    return "<div class=chips>" + "".join(
        f"<div class=chip><span class='dot {'on' if on else ''}'></span><small>{name}</small><b>{value}</b></div>"
        for name, value, on in chips) + "</div>"


def players(tg, token: str, elapsed: dict[int, int]) -> str:
    player = tg.player
    if not player or not player.queues:
        return card("Now playing", "<div class=empty><div class=eq><i></i><i></i><i></i><i></i></div>"
                    "<p>Abhi kuch nahi baj raha.</p></div>", "wide")
    titles = dict(tg.chats())
    out = ""
    for chat_id, queue in list(player.queues.items()):
        track, paused = queue[0], chat_id in player.paused
        done = min(elapsed.get(chat_id, 0), track.seconds)
        loop = player.loops.get(chat_id, "off")
        volume = player.volumes.get(chat_id, 100)
        chat = f"<input type=hidden name=chat value={int(chat_id)}>"
        toggle = ("resume", "▶ Resume") if paused else ("pause", "⏸ Pause")
        buttons = "".join(button(text, "action", value, "ghost") for value, text in (
            toggle, ("skip", "⏭ Skip"), ("stop", "⏹ Stop"), ("shuffle", "🔀 Shuffle")))
        next_loop = LOOP_MODES[(LOOP_MODES.index(loop) + 1) % len(LOOP_MODES)]
        buttons += (f"<input type=hidden name=loop value={next_loop}>"
                    + button(f"🔁 Loop: {loop}", "action", "loop", "ghost"))
        slider = (f"{chat}<input type=hidden name=action value=volume><label>🔊 Volume <output>{volume}</output>"
                  f"<input type=range name=volume min=1 max={MAX_VOLUME} value={volume} data-submit></label>"
                  "<noscript><button>Set</button></noscript>")
        rest = "".join(
            f"<li><img src='{escape(t.thumbnail)}' alt='' loading=lazy><span>{escape(t.title)}</span>"
            f"<small>{t.duration}</small></li>" for t in queue[1:])
        body = (f"<div class=track><img class='cover {'paused' if paused else ''}' src='{escape(track.thumbnail)}' alt=''>"
                f"<div><small>{escape(titles.get(chat_id, str(chat_id)))} · {'Paused' if paused else 'Connected, playing'}</small>"
                f"<h3><a href='{escape(track.url)}' target=_blank rel=noreferrer>{escape(track.title)}</a></h3>"
                f"<small>{escape(track.channel)}</small></div></div>"
                f"<progress max={track.seconds or 1} value={done}></progress>"
                f"<div class=times><small>{clock(done)}</small><small>{track.duration}</small></div>"
                + form("/control", token, chat + buttons, "class=row")
                + form("/control", token, slider)
                + "<h4>Queue</h4>" + (f"<ol class=queue>{rest}</ol>" if rest else "<p class=mute>Agla gaana koi nahi.</p>"))
        out += card("Now playing", body, "wide")
    return out


def play_card(tg, token: str) -> str:
    chats = tg.chats()
    if chats:
        options = "".join(f"<option value={int(i)} {'selected' if i == tg.default_chat else ''}>{escape(t)}</option>"
                          for i, t in chats)
        picker = f"<label>Group<select name=chat>{options}</select></label>"
    else:
        picker = "<label>Group ID (-100...)<input name=chat required></label>"
    return card("Gaana chalao", form("/play", token, picker + (
        "<label>Gaane ka naam ya YouTube link<input name=query required placeholder='Teri Meri Kahaani'></label>"
        + button("▶ Play")), "data-busy='Dhoond raha hoon…'")
        + "<p class=mute>Group mein voice chat chalu honi chahiye.</p>")


def service_card(tg, token: str) -> str:
    buttons = (button("Start", "action", "start") if not tg.running else
               button("Stop", "action", "stop", "ghost")) + button("Restart", "action", "restart", "ghost")
    state = "Chal raha hai" if tg.running else ("Aapne band kiya hai" if tg.stopped else "Band hai")
    return card("Bot service", f"<p class=mute>{state}</p>" + form("/service", token, buttons, "class=row"))


def settings_card(tg, token: str) -> str:
    options = "<option value=''>Koi nahi</option>" + "".join(
        f"<option value={int(i)} {'selected' if i == tg.default_chat else ''}>{escape(t)}</option>" for i, t in tg.chats())
    members = "checked" if tg.members_allowed else ""
    return card("Settings", form("/settings", token, (
        f"<label>Private chat commands is group mein chalein<select name=default_chat>{options}</select></label>"
        f"<label class=check><input type=checkbox name=members value=1 {members}> Group members bhi /play kar sakein"
        "</label><p class=mute>Off rahe to sirf aap bot chala sakte ho.</p>" + button("Save"))))


def stats_card(tg) -> str:
    items = "".join(f"<div><b>{escape(v)}</b><small>{k}</small></div>" for k, v in tg.stats().items())
    return card("Stats", f"<div class=stats>{items}</div>")


def account_card(tg, token: str) -> str:
    """Telegram account login: phone, then OTP, then 2FA if the account has it."""
    if tg.configured:
        return card("Telegram account", "<p class=mute>Account juda hua hai. Session encrypted save hai.</p>"
                    "<p class=mute>Jab bot is account se voice chat mein ho, phone se wahi voice chat join mat karo.</p>"
                    + form("/telegram/logout", token, button("Account hatao", kind="ghost"),
                           "data-confirm='Telegram account hata dein?'"))
    pending = tg.pending
    cancel = form("/telegram/cancel", token, button("Cancel", kind="ghost"))
    if pending and pending["step"] == "code":
        return card("OTP daalo", f"<p class=mute>Telegram ne {escape(pending['phone'])} par code bheja hai.</p>"
                    + form("/telegram/code", token,
                           "<label>OTP<input name=code inputmode=numeric required autocomplete=one-time-code></label>"
                           + button("Verify")) + cancel, "wide")
    if pending and pending["step"] == "password":
        return card("2FA password", form("/telegram/password", token,
                    "<label>Password<input type=password name=password required></label>" + button("Login")) + cancel, "wide")
    return card("Telegram account jodo", (
        "<p class=mute>Yahi account voice chat join karke gaane bajayega. API ID aur Hash "
        "<a href=https://my.telegram.org target=_blank rel=noreferrer>my.telegram.org</a> se milte hain.</p>"
        + form("/telegram/send", token,
               "<label>API ID<input name=api_id inputmode=numeric required></label>"
               "<label>API Hash<input name=api_hash type=password autocomplete=off required></label>"
               "<label>Phone (country code ke saath)<input name=phone type=tel placeholder=+919876543210 required></label>"
               + button("OTP bhejo"))), "wide")


def cookies_card(tg, token: str) -> str:
    saved = "Cookies saved hain." if tg.db.get("cookies") else "Sirf tab chahiye jab YouTube block kare."
    return card("YouTube cookies", f"<details><summary>Optional</summary><p class=mute>{saved} Spare account ka "
                "Netscape format cookies.txt paste karo. Khaali save karne par hat jate hain.</p>"
                + form("/cookies", token, "<textarea name=cookies rows=5></textarea>" + button("Save", kind="ghost"))
                + "</details>")


def media_card(token: str) -> str:
    upload = form("/media", token, (
        "<label>Artwork (PNG, JPG, WebP)<input type=file name=hero accept='image/png,image/jpeg,image/webp'></label>"
        "<label>Background video (MP4, WebM)<input type=file name=video accept='video/mp4,video/webm'></label>"
        "<div class=row>" + button("Upload") + button("Default wapas", "reset", "1", "ghost") + "</div>"),
        "enctype=multipart/form-data data-busy='Upload ho raha hai…'")
    return card("Appearance", f"<details><summary>Apna Hinata art ya video lagao (max 25 MB)</summary>{upload}</details>")


def log_html(logs) -> str:
    errors = "".join(f"{escape(line)}\n" for line in reversed(logs.errors)) if logs else ""
    lines = "".join(f"{escape(line)}\n" for line in reversed(logs.lines)) if logs else ""
    return (f"<h4>Errors ({len(logs.errors) if logs else 0})</h4><pre class=errors>{errors or 'Koi error nahi.'}</pre>"
            f"<h4>System logs (naye upar)</h4><pre>{lines or 'Abhi kuch nahi.'}</pre>")

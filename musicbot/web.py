"""Owner website. Sign in with a one-time code that the bot sends to OWNER_ID."""
import hashlib
import hmac
import logging
import secrets
import time
from html import escape

import aiohttp
from aiohttp import web

from .player import PlayerError
from .telegram import LoginError, Telegram
from .youtube import YouTubeError

log = logging.getLogger("musicbot")
SESSION_SECONDS = 12 * 3600
CODE_SECONDS = 300
CODE_TRIES = 5
RESEND_SECONDS = 60

CSS = """
:root{--bg:#0e1015;--card:#171a22;--line:#272b37;--text:#e8eaf0;--mute:#8d93a5;--accent:#7c6cff;--bad:#ff6b6b;--ok:#4ade80}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif}
main{max-width:640px;margin:0 auto;padding:24px 16px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:16px}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 8px}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px;margin-bottom:12px}
.mute{color:var(--mute);font-size:13px}a{color:var(--accent)}form{margin:0}label{display:block;margin-top:10px;font-size:13px;color:var(--mute)}
input,textarea,select{width:100%;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:9px 10px;font:inherit;margin-top:4px}
button{background:var(--accent);color:#fff;border:0;border-radius:8px;padding:9px 14px;font:inherit;cursor:pointer;margin-top:12px}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text)}.row{display:flex;gap:8px;flex-wrap:wrap}
.msg{border:1px solid var(--accent);border-radius:8px;padding:10px 14px;margin-bottom:12px}.err{border-color:var(--bad)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;background:var(--bad);margin-right:6px}.dot.on{background:var(--ok)}
ol{padding-left:20px;margin:8px 0 0}
"""
REFRESH = """<script>setInterval(async()=>{const r=await fetch('/now');if(r.ok&&!r.redirected){
const e=document.getElementById('now'),h=await r.text();if(e.innerHTML!==h)e.innerHTML=h}},5000)</script>"""


def page(body: str, status: int = 200) -> web.Response:
    return web.Response(status=status, content_type="text/html", text=(
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Music Bot</title><style>{CSS}</style><main>{body}</main>"))


def note(message: str, error: bool = False) -> str:
    return f"<div class='msg {'err' if error else ''}'>{escape(message)}</div>" if message else ""


class Panel:
    def __init__(self, telegram: Telegram | None, bot_token: str, owner_id: int, send=None):
        self.tg, self.bot_token, self.owner_id = telegram, bot_token, owner_id
        self.send = send or self._send
        self.secret = secrets.token_bytes(32)
        self.code: tuple[str, float] | None = None
        self.tries = 0
        self.sent_at = -RESEND_SECONDS * 1.0

    # ---- sign in ----
    async def _send(self, text: str) -> None:
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
            async with http.post(url, json={"chat_id": self.owner_id, "text": text}) as response:
                data = await response.json()
        if not data.get("ok"):
            raise LoginError(f"Code nahi bheja ja saka: {data.get('description')}. "
                             "Telegram par apne bot ko /start bhejo aur BOT_TOKEN, OWNER_ID check karo.")

    def sign(self, value: str) -> str:
        return hmac.new(self.secret, value.encode(), hashlib.sha256).hexdigest()

    def session(self, request) -> str | None:
        raw = request.cookies.get("panel", "")
        expires, _, sig = raw.partition(".")
        if not expires.isdigit() or int(expires) < time.time():
            return None
        return raw if hmac.compare_digest(sig.encode(), self.sign(expires).encode()) else None

    def sign_in_page(self, message: str = "", error: bool = False, status: int = 200) -> web.Response:
        if not self.tg:
            return page("<div class=card><h1>Setup baaki hai</h1><p>Service ke Variables mein <b>BOT_TOKEN</b> "
                        "aur <b>OWNER_ID</b> daalo, phir dobara deploy karo.</p></div>")
        body = note(message, error)
        body += ("<div class=card><h1>Owner login</h1><p class=mute>Code aapke bot se Telegram par aayega. "
                 "Pehle bot ko ek baar /start bhejo.</p>"
                 "<form method=post action=/auth/send><button>Send code</button></form>")
        if self.code:
            body += ("<form method=post action=/auth/verify><label>Code<input name=code inputmode=numeric "
                     "autocomplete=one-time-code required></label><button>Login</button></form>")
        return page(body + "</div>", status)

    async def auth_send(self, request):
        if not self.tg:
            return self.sign_in_page()
        if time.monotonic() - self.sent_at < RESEND_SECONDS:
            return self.sign_in_page("Code abhi bheja hai, 1 minute ruko.", True, 429)
        self.sent_at = time.monotonic()
        code = f"{secrets.randbelow(10**6):06d}"
        try:
            await self.send(f"Website login code: {code}\nAapne nahi manga to ignore karo.")
        except LoginError as error:
            return self.sign_in_page(str(error), True)
        except Exception as error:
            log.warning("could not send login code: %s", type(error).__name__)  # the URL holds the token
            return self.sign_in_page("Telegram se connect nahi ho paya.", True)
        self.code, self.tries = (code, time.monotonic() + CODE_SECONDS), 0
        return self.sign_in_page("Code Telegram par bhej diya.")

    async def auth_verify(self, request):
        given = str((await request.post()).get("code", "")).strip()
        if not self.code or time.monotonic() > self.code[1]:
            self.code = None
            return self.sign_in_page("Code expire ho gaya, naya mangao.", True, 401)
        if not hmac.compare_digest(given.encode(), self.code[0].encode()):
            self.tries += 1
            if self.tries >= CODE_TRIES:
                self.code = None
            return self.sign_in_page("Galat code.", True, 401)
        self.code = None
        expires = str(int(time.time()) + SESSION_SECONDS)
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie("panel", f"{expires}.{self.sign(expires)}", max_age=SESSION_SECONDS, httponly=True,
                            samesite="Strict", secure=request.headers.get("X-Forwarded-Proto") == "https")
        return response

    # ---- dashboard ----
    def now_html(self, token: str) -> str:
        player = self.tg.player
        if not player or not player.queues:
            return "<div class=card><span class=mute>Abhi kahin kuch nahi baj raha.</span></div>"
        titles = dict(self.tg.db.chats())
        out = ""
        for chat_id, queue in list(player.queues.items()):
            paused = chat_id in player.paused
            rest = "".join(f"<li>{escape(t.title)} ({t.duration})</li>" for t in queue[1:])
            toggle = ("resume", "Resume") if paused else ("pause", "Pause")
            buttons = "".join(f"<button class=ghost name=action value={a}>{t}</button>"
                              for a, t in (toggle, ("skip", "Skip"), ("stop", "Stop")))
            out += (f"<div class=card><div class=mute>{escape(titles.get(chat_id, str(chat_id)))}"
                    f"{' · paused' if paused else ''}</div><h2>{escape(queue[0].title)} ({queue[0].duration})</h2>"
                    + (f"<ol>{rest}</ol>" if rest else "")
                    + f"<form method=post action=/control class=row>{token}<input type=hidden name=chat value={int(chat_id)}>"
                    f"{buttons}</form></div>")
        return out

    def token(self, session: str) -> str:
        return f"<input type=hidden name=csrf value={self.sign('csrf:' + session)}>"

    def dashboard(self, session: str, message: str = "", error: bool = False) -> web.Response:
        tg, token = self.tg, self.token(session)
        state = "Bot chal raha hai" if tg.running else "Bot band hai"
        body = (f"<header><h1>Music Bot</h1><form method=post action=/auth/logout>{token}"
                "<button class=ghost style=margin:0>Logout</button></form></header>"
                f"<p><span class='dot {'on' if tg.running else ''}'></span>{state}</p>")
        body += note(message, error) + note(tg.error, True)

        if not tg.configured:
            body += self.connect_card(token)
        else:
            chats = tg.db.chats()
            body += f"<div id=now>{self.now_html(token)}</div>"
            if tg.running:
                options = "".join(f"<option value={int(i)}>{escape(t)}</option>" for i, t in chats)
                picker = (f"<label>Group<select name=chat>{options}</select></label>" if chats else
                          "<label>Group ID (-100...)<input name=chat required></label>")
                body += (f"<div class=card><h2>Gaana chalao</h2><form method=post action=/play>{token}{picker}"
                         "<label>Gaane ka naam ya YouTube link<input name=query required></label>"
                         "<button>Play</button></form>"
                         "<p class=mute>Group mein voice chat on honi chahiye. Group mein ek baar /play bhejne par "
                         "wo is list mein aa jata hai.</p></div>")
            restart = "" if tg.running else (f"<form method=post action=/restart>{token}<button>Dobara start karo</button></form>")
            body += (f"<div class=card><h2>Telegram assistant</h2><div class=mute>Account juda hua hai.</div>{restart}"
                     f"<form method=post action=/telegram/logout>{token}<button class=ghost>Account hatao</button></form></div>")

        saved = "Cookies saved hain." if tg.db.get("cookies") else "Sirf tab chahiye jab YouTube block kare."
        body += (f"<div class=card><details><summary>YouTube cookies (optional)</summary><p class=mute>{saved} "
                 "Spare account ka Netscape format cookies.txt paste karo. Khaali save karne par hat jate hain.</p>"
                 f"<form method=post action=/cookies>{token}<textarea name=cookies rows=5></textarea>"
                 "<button class=ghost>Save</button></form></details></div>")
        return page(body + (REFRESH if tg.configured else ""))

    def connect_card(self, token: str) -> str:
        pending = self.tg.pending
        cancel = f"<form method=post action=/telegram/cancel>{token}<button class=ghost>Cancel</button></form>"
        if pending and pending["step"] == "code":
            return (f"<div class=card><h2>OTP daalo</h2><p class=mute>Telegram ne {escape(pending['phone'])} par code bheja hai.</p>"
                    f"<form method=post action=/telegram/code>{token}<label>OTP<input name=code inputmode=numeric required></label>"
                    f"<button>Verify</button></form>{cancel}</div>")
        if pending and pending["step"] == "password":
            return (f"<div class=card><h2>2FA password</h2><form method=post action=/telegram/password>{token}"
                    "<label>Password<input type=password name=password required></label>"
                    f"<button>Login</button></form>{cancel}</div>")
        return (f"<div class=card><h2>Telegram account jodo</h2><p class=mute>Ye account voice chat join karke gaane "
                "bajayega. Alag (spare) account use karna behtar hai. API ID aur Hash "
                "<a href=https://my.telegram.org target=_blank rel=noreferrer>my.telegram.org</a> se milte hain.</p>"
                f"<form method=post action=/telegram/send>{token}<label>API ID<input name=api_id inputmode=numeric required></label>"
                "<label>API Hash<input name=api_hash type=password autocomplete=off required></label>"
                "<label>Phone (country code ke saath)<input name=phone placeholder=+919876543210 required></label>"
                "<button>OTP bhejo</button></form></div>")

    # ---- handlers ----
    async def index(self, request):
        session = self.session(request)
        return self.dashboard(session) if session else self.sign_in_page()

    async def now(self, request):
        session = self.session(request)
        if not session:
            raise web.HTTPUnauthorized()
        return web.Response(text=self.now_html(self.token(session)), content_type="text/html")

    async def action(self, request):
        session = self.session(request)
        if not session:
            raise web.HTTPSeeOther("/")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf", "")).encode(), self.sign("csrf:" + session).encode()):
            raise web.HTTPForbidden(text="Page refresh karke dobara try karo.")
        tg, path = self.tg, request.path
        value = lambda name: str(form.get(name, ""))
        try:
            if path == "/auth/logout":
                self.secret = secrets.token_bytes(32)  # ends every session
                response = web.Response(status=303, headers={"Location": "/"})
                response.del_cookie("panel")
                return response
            if path == "/telegram/send":
                await tg.send_code(value("api_id"), value("api_hash"), value("phone"))
            elif path == "/telegram/code":
                await tg.sign_in(value("code"))
            elif path == "/telegram/password":
                await tg.check_password(value("password"))
            elif path == "/telegram/cancel":
                await tg.cancel_login()
            elif path == "/telegram/logout":
                await tg.logout()
            elif path == "/restart":
                await tg.start()
            elif path == "/cookies":
                text = value("cookies").strip().replace("\r\n", "\n")
                if text:
                    if "youtube.com" not in text or "\t" not in text:
                        return self.dashboard(session, "Ye Netscape format cookies.txt nahi lag raha.", True)
                    tg.db.set_secret("cookies", text + "\n")
                else:
                    tg.db.delete("cookies")
                return self.dashboard(session, "Save ho gaya.")
            elif path in ("/play", "/control"):
                try:
                    chat_id = int(value("chat").strip())
                except ValueError:
                    return self.dashboard(session, "Group ID number hona chahiye.", True)
                if path == "/play":
                    if not value("query").strip():
                        return self.dashboard(session, "Gaane ka naam likho.", True)
                    track, position = await tg.play(chat_id, value("query"), "Website", tg.owner_id)
                    return self.dashboard(session, f"{'Baj raha hai' if position == 0 else 'Queue mein'}: {track.title}")
                if value("action") not in ("pause", "resume", "skip", "stop"):
                    raise web.HTTPBadRequest()
                await tg.control(chat_id, value("action"))
        except (LoginError, PlayerError, YouTubeError) as error:
            return self.dashboard(session, str(error), True)
        except web.HTTPException:
            raise
        except Exception as error:
            log.exception("%s failed", path)
            return self.dashboard(session, f"Nahi ho paya: {type(error).__name__}", True)
        raise web.HTTPSeeOther("/")

    def app(self) -> web.Application:
        @web.middleware
        async def headers(request, handler):
            response = await handler(request)
            response.headers.update({"Cache-Control": "no-store", "X-Frame-Options": "SAMEORIGIN",
                                     "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})
            return response

        async def health(_):
            return web.Response(text="ok")

        app = web.Application(middlewares=[headers], client_max_size=256 * 1024)
        app.add_routes([web.get("/", self.index), web.get("/health", health), web.get("/now", self.now),
                        web.post("/auth/send", self.auth_send), web.post("/auth/verify", self.auth_verify)])
        app.add_routes([web.post(path, self.action) for path in (
            "/auth/logout", "/telegram/send", "/telegram/code", "/telegram/password", "/telegram/cancel",
            "/telegram/logout", "/restart", "/cookies", "/play", "/control")])
        return app

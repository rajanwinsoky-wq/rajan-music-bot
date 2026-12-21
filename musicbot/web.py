"""Owner website. Sign in with a one-time code that the bot sends to OWNER_ID."""
import hashlib
import hmac
import logging
import secrets
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from . import views
from .player import PlayerError
from .telegram import LoginError, Telegram
from .youtube import YouTubeError

log = logging.getLogger("musicbot")
SESSION_SECONDS = 12 * 3600
CODE_SECONDS = 300
CODE_TRIES = 5
RESEND_SECONDS = 60
FORM_BYTES = 256 * 1024
UPLOAD_BYTES = 26 * 1024 * 1024


def sniff(start: bytes) -> str | None:
    """Content type of an uploaded file, from its first bytes."""
    if start.startswith(b"\x89PNG"):
        return "image/png"
    if start.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if start[:4] == b"RIFF" and start[8:12] == b"WEBP":
        return "image/webp"
    if start[4:8] == b"ftyp":
        return "video/mp4"
    if start.startswith(b"\x1a\x45\xdf\xa3"):
        return "video/webm"
    return None


class Panel:
    def __init__(self, telegram: Telegram | None, bot_token: str, owner_id: int, send=None, logs=None,
                 media: Path | None = None):
        self.tg, self.bot_token, self.owner_id = telegram, bot_token, owner_id
        self.send = send or self._send
        self.logs, self.media = logs, media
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

    def assets(self) -> dict:
        """The owner's uploaded artwork and video, or the built-in ones."""
        urls = {"hero": "/static/hinata.svg", "video": "/static/bg.mp4"}
        for name in urls:
            file = self.media / name if self.media else None
            if file and file.is_file():
                urls[name] = f"/media/{name}?v={int(file.stat().st_mtime)}"
        return urls

    def sign_in_page(self, message: str = "", error: bool = False, status: int = 200) -> web.Response:
        if not self.tg:
            return views.gate(self.assets(), "<div class=card><h2>Setup baaki hai</h2><p>Service ke Variables mein "
                              "<b>BOT_TOKEN</b> aur <b>OWNER_ID</b> daalo, phir dobara deploy karo.</p></div>")
        body = views.note(message, error)
        body += ("<div class=card><h2>Owner login</h2><p class=mute>Code aapke bot se Telegram par aayega. "
                 "Pehle bot ko ek baar /start bhejo.</p>"
                 "<form method=post action=/auth/send><button>Send code</button></form>")
        if self.code:
            body += ("<form method=post action=/auth/verify><label>Code<input name=code inputmode=numeric "
                     "autocomplete=one-time-code required></label><button>Login</button></form>")
        return views.gate(self.assets(), body + "</div>", status)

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
    def token(self, session: str) -> str:
        return f"<input type=hidden name=csrf value={self.sign('csrf:' + session)}>"

    async def live_html(self, token: str) -> str:
        """The part of the dashboard that refreshes by itself."""
        elapsed = {}
        if self.tg.player and self.tg.calls:
            for chat_id in list(self.tg.player.queues):
                try:
                    elapsed[chat_id] = await self.tg.calls.time(chat_id)
                except Exception:
                    pass
        return views.status_chips(self.tg) + views.players(self.tg, token, elapsed)

    async def dashboard(self, session: str, message: str = "", error: bool = False) -> web.Response:
        tg, token, media = self.tg, self.token(session), self.assets()
        body = views.header(media, token) + views.note(message, error) + views.note(tg.error, True)
        account = views.account_card(tg, token)
        if not tg.configured:
            body += views.status_chips(tg) + "<div class=grid>" + account
        else:
            body += f"<div id=live data-src=/live>{await self.live_html(token)}</div><div class=grid>"
            if tg.running:
                body += views.play_card(tg, token)
            body += views.service_card(tg, token) + views.stats_card(tg) + views.settings_card(tg, token) + account
        body += views.cookies_card(tg, token) + views.media_card(token)
        body += views.card("Monitoring", f"<div id=logs data-src=/logs>{views.log_html(self.logs)}</div>", "wide")
        return views.page(body + "</div>", media, app=True)

    # ---- handlers ----
    async def index(self, request):
        session = self.session(request)
        return await self.dashboard(session) if session else self.sign_in_page()

    def require(self, request) -> str:
        session = self.session(request)
        if not session:
            raise web.HTTPUnauthorized()
        return session

    async def live(self, request):
        session = self.require(request)
        return web.Response(text=await self.live_html(self.token(session)), content_type="text/html")

    async def log_lines(self, request):
        self.require(request)
        return web.Response(text=views.log_html(self.logs), content_type="text/html")

    async def media_file(self, request):
        name = request.match_info["name"]
        file = self.media / name if self.media and name in ("hero", "video") else None
        if not file or not file.is_file():
            raise web.HTTPNotFound()
        with file.open("rb") as handle:
            kind = sniff(handle.read(16))
        return web.FileResponse(file, headers={"Content-Type": kind or "application/octet-stream"})

    def save_media(self, form) -> str:
        if form.get("reset"):
            for name in ("hero", "video"):
                (self.media / name).unlink(missing_ok=True)
            return "Default artwork wapas aa gaya."
        uploads = {}
        for name, family in (("hero", "image/"), ("video", "video/")):
            field = form.get(name)
            if isinstance(field, web.FileField) and field.filename:
                data = field.file.read()
                if not (sniff(data[:16]) or "").startswith(family):
                    raise ValueError(f"{field.filename}: ye file type nahi chalegi.")
                uploads[name] = data
        if not uploads:
            raise ValueError("Pehle file chuno.")
        self.media.mkdir(parents=True, exist_ok=True)
        for name, data in uploads.items():
            (self.media / name).write_bytes(data)
        return "Upload ho gaya."

    async def action(self, request):
        session = self.session(request)
        if not session:
            raise web.HTTPSeeOther("/")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf", "")).encode(), self.sign("csrf:" + session).encode()):
            raise web.HTTPForbidden(text="Page refresh karke dobara try karo.")
        tg, path = self.tg, request.path
        value = lambda name: str(form.get(name, "")).strip()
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
                await tg.check_password(str(form.get("password", "")))
            elif path == "/telegram/cancel":
                await tg.cancel_login()
            elif path == "/telegram/logout":
                await tg.logout()
            elif path == "/service":
                if value("action") == "stop":
                    await tg.turn_off()
                elif value("action") == "start":
                    await tg.turn_on()
                elif value("action") == "restart":
                    tg.db.delete("stopped")
                    await tg.restart_keeping_queue()
                else:
                    raise web.HTTPBadRequest()
            elif path == "/settings":
                chat = value("default_chat")
                if chat.lstrip("-").isdigit():
                    tg.db.set("default_chat", chat)
                else:
                    tg.db.delete("default_chat")
                tg.db.set("members", "1" if value("members") else "0")
                return await self.dashboard(session, "Settings save ho gayi.")
            elif path == "/media":
                if not self.media:
                    raise web.HTTPNotFound()
                return await self.dashboard(session, self.save_media(form))
            elif path == "/cookies":
                text = value("cookies").replace("\r\n", "\n")
                if text:
                    if "youtube.com" not in text or "\t" not in text:
                        return await self.dashboard(session, "Ye Netscape format cookies.txt nahi lag raha.", True)
                    tg.db.set_secret("cookies", text + "\n")
                else:
                    tg.db.delete("cookies")
                return await self.dashboard(session, "Save ho gaya.")
            elif path in ("/play", "/control"):
                try:
                    chat_id = int(value("chat"))
                except ValueError:
                    return await self.dashboard(session, "Group ID number hona chahiye.", True)
                if path == "/play":
                    if not value("query"):
                        return await self.dashboard(session, "Gaane ka naam likho.", True)
                    track, position = await tg.play(chat_id, value("query"), "Website", tg.owner_id)
                    return await self.dashboard(
                        session, f"{'Baj raha hai' if position == 0 else 'Queue mein'}: {track.title}")
                action = value("action")
                if action not in ("pause", "resume", "skip", "stop", "shuffle", "loop", "volume"):
                    raise web.HTTPBadRequest()
                await tg.control(chat_id, action, value(action) if action in ("loop", "volume") else "")
        except (LoginError, PlayerError, YouTubeError, ValueError) as error:
            return await self.dashboard(session, str(error), True)
        except web.HTTPException:
            raise
        except Exception as error:
            log.exception("%s failed", path)
            return await self.dashboard(session, f"Nahi ho paya: {type(error).__name__}", True)
        raise web.HTTPSeeOther("/")

    def app(self) -> web.Application:
        @web.middleware
        async def headers(request, handler):
            # only a signed-in upload may send a big body
            if (request.content_length or 0) > FORM_BYTES and not (request.path == "/media" and self.session(request)):
                raise web.HTTPRequestEntityTooLarge(max_size=FORM_BYTES, actual_size=request.content_length)
            response = await handler(request)
            cache = "public, max-age=3600" if request.path.startswith(("/static/", "/media/")) else "no-store"
            response.headers.update({"Cache-Control": cache, "X-Frame-Options": "SAMEORIGIN",
                                     "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"})
            return response

        async def health(_):
            return web.Response(text="ok")

        app = web.Application(middlewares=[headers], client_max_size=UPLOAD_BYTES)
        app.add_routes([web.get("/", self.index), web.get("/health", health), web.get("/live", self.live),
                        web.get("/logs", self.log_lines), web.get("/media/{name}", self.media_file),
                        web.post("/auth/send", self.auth_send), web.post("/auth/verify", self.auth_verify),
                        web.static("/static", Path(__file__).parent / "static")])
        app.add_routes([web.post(path, self.action) for path in (
            "/auth/logout", "/telegram/send", "/telegram/code", "/telegram/password", "/telegram/cancel",
            "/telegram/logout", "/service", "/settings", "/media", "/cookies", "/play", "/control")])
        return app

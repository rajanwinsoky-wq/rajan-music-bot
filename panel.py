"""Owner panel: a small password protected web page to manage the bot.

Runs inside the bot (see __main__.py). It can also run on its own against the
database, to preview the page:  MONGO_DB_URI=... PANEL_PASSWORD=... python panel.py
"""
import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
from html import escape

from aiohttp import web

logger = logging.getLogger("ArtistMusic")

SESSION_SECONDS = 12 * 3600
MAX_FAILS, FAIL_WINDOW = 10, 300

# key -> (label, help, cache doc id, field, attribute on the bot's db object)
TOGGLES = {
    "maintenance": ("Maintenance mode", "Sirf owner aur sudo users bot chala sakte hain", "maintenance", "status", "maintenance"),
    "vplay": ("Video play", "/vplay commands on ya off", "vplay_toggle", "enabled", "vplay_enabled"),
    "logger": ("Play logs", "Har play ka log logger group mein", "logger", "status", "logger"),
    "logger_cache": ("Song cache", "Logger group se gaane dobara use karna", "logger_cache", "status", "logger_cache"),
}
# kind -> (title, cache doc id, list field)
LISTS = {
    "sudo": ("Sudo users", "sudoers", "user_ids"),
    "block": ("Blocked users", "bl_users", "user_ids"),
    "chat": ("Blacklisted chats", "bl_chats", "chat_ids"),
}

CSS = """
:root{--bg:#0e1015;--card:#171a22;--line:#272b37;--text:#e8eaf0;--mute:#8d93a5;--accent:#7c6cff;--bad:#ff6b6b}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 system-ui,sans-serif}
main{max-width:960px;margin:0 auto;padding:24px 16px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px}
h1{font-size:22px;margin:0}h2{font-size:16px;margin:0 0 12px}.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));margin-bottom:12px}
.stats{grid-template-columns:repeat(auto-fit,minmax(150px,1fr))}.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:16px}
.num{font-size:30px;font-weight:700}.mute{color:var(--mute);font-size:13px}.row{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;border-top:1px solid var(--line)}
form{margin:0}.add{display:flex;gap:8px;margin-top:10px}input{flex:1;min-width:0;background:var(--bg);color:var(--text);border:1px solid var(--line);border-radius:8px;padding:8px 10px;font:inherit}
button{background:var(--accent);color:#fff;border:0;border-radius:8px;padding:8px 14px;font:inherit;cursor:pointer}
button.ghost{background:transparent;border:1px solid var(--line);color:var(--text)}button.on{min-width:64px}
.msg{border:1px solid var(--accent);border-radius:8px;padding:10px 14px;margin-bottom:12px}.err{border-color:var(--bad)}
.login{max-width:340px;margin:12vh auto}.login input{width:100%;margin:12px 0}.login button{width:100%}
"""


def page(body: str, status: int = 200) -> web.Response:
    html = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>Owner Panel</title><style>{CSS}</style><main>{body}</main>"
    )
    return web.Response(text=html, content_type="text/html", status=status)


class Panel:
    def __init__(self, mdb, password: str, owner_id: int, bot=None, store=None):
        self.mdb = mdb  # pymongo AsyncDatabase
        self.password = password
        self.owner_id = owner_id
        self.bot = bot  # running Bot client, None in preview
        self.store = store  # bot's MongoDB wrapper (in-memory cache), None in preview
        self.secret = secrets.token_bytes(32)
        self.fails: list[float] = []

    # ---- sessions ----
    def sign(self, value: str) -> str:
        return hmac.new(self.secret, value.encode(), hashlib.sha256).hexdigest()

    def session(self, request) -> str | None:
        raw = request.cookies.get("panel", "")
        expires, _, sig = raw.partition(".")
        if not expires.isdigit() or int(expires) < time.time():
            return None
        return raw if hmac.compare_digest(sig.encode(), self.sign(expires).encode()) else None

    def csrf(self, session: str) -> str:
        return self.sign("csrf:" + session)

    # ---- data ----
    async def ids(self, kind: str) -> list[int]:
        _, doc_id, field = LISTS[kind]
        doc = await self.mdb.cache.find_one({"_id": doc_id}) or {}
        return sorted(doc.get(field, []))

    async def toggle_state(self, key: str) -> bool:
        _, _, doc_id, field, attr = TOGGLES[key]
        if self.store is not None:  # what the bot is actually using
            return bool(getattr(self.store, attr))
        doc = await self.mdb.cache.find_one({"_id": doc_id}) or {}
        return bool(doc.get(field, key == "vplay"))

    async def set_toggle(self, key: str, value: bool) -> None:
        _, _, doc_id, field, attr = TOGGLES[key]
        await self.mdb.cache.update_one({"_id": doc_id}, {"$set": {field: value}}, upsert=True)
        if self.store is not None:
            setattr(self.store, attr, value)

    async def change_list(self, kind: str, target: int, add: bool) -> str | None:
        """Add/remove an id. Returns an error message, or None on success."""
        if kind == "chat" and target >= 0:
            return "Chat ID minus (-) se shuru hota hai."
        if kind != "chat" and target <= 0:
            return "User ID positive number hota hai."
        if add and kind == "block" and (target == self.owner_id or target in await self.ids("sudo")):
            return "Owner ya sudo user ko block nahi kar sakte."
        if kind == "sudo" and target == self.owner_id:
            return "Owner pehle se sab kuch kar sakta hai."
        _, doc_id, field = LISTS[kind]
        await self.mdb.cache.update_one(
            {"_id": doc_id}, {"$addToSet" if add else "$pull": {field: target}}, upsert=add
        )
        self.sync(kind, target, add)

    def sync(self, kind: str, target: int, add: bool) -> None:
        """Keep the running bot's memory in step with the database."""
        if kind == "chat" and self.store is not None:
            if add and target not in self.store.blacklisted:
                self.store.blacklisted.append(target)
            while not add and target in self.store.blacklisted:
                self.store.blacklisted.remove(target)
        if self.bot is None:
            return
        if kind == "block":
            (self.bot.bl_users.add if add else self.bot.bl_users.discard)(target)
        if kind == "sudo":
            for group in (self.bot.sudoers, self.bot.sudo_filter):
                (group.add if add else group.discard)(target)

    # ---- pages ----
    def login_page(self, error: str = "", status: int = 200):
        if not self.password:
            return page("<div class='card login'><h1>Owner Panel</h1><p>Panel band hai. "
                        "<b>PANEL_PASSWORD</b> variable set karke bot restart karo.</p></div>")
        note = f"<div class='msg err'>{escape(error)}</div>" if error else ""
        return page(f"<form class='card login' method=post action=/login><h1>Owner Panel</h1>{note}"
                    "<input type=password name=password placeholder=Password autofocus required>"
                    "<button>Login</button></form>", status)

    async def dashboard(self, session: str, error: str = ""):
        token = f"<input type=hidden name=csrf value={self.csrf(session)}>"
        lists = {kind: await self.ids(kind) for kind in LISTS}
        stats = [
            ("Users", await self.mdb.users.count_documents({})),
            ("Groups", await self.mdb.chats.count_documents({})),
            ("Sudo users", len(lists["sudo"])),
            ("Cached songs", await self.mdb.song_cache.count_documents({})),
        ]
        if self.store is not None:
            stats.append(("Abhi baj raha", len(self.store.active_calls)))
        cards = "".join(f"<div class=card><div class=num>{n}</div><div class=mute>{label}</div></div>" for label, n in stats)

        rows = ""
        for key, (label, help_text, *_rest) in TOGGLES.items():
            on = await self.toggle_state(key)
            rows += (f"<div class=row><div>{label}<div class=mute>{help_text}</div></div>"
                     f"<form method=post action=/toggle>{token}<input type=hidden name=key value={key}>"
                     f"<input type=hidden name=value value={0 if on else 1}>"
                     f"<button class='on {'' if on else 'ghost'}' title='Badalne ke liye dabao'>{'ON' if on else 'OFF'}</button></form></div>")

        boxes = ""
        for kind, (title, *_rest) in LISTS.items():
            hidden = f"{token}<input type=hidden name=kind value={kind}>"
            items = "".join(
                f"<div class=row><code>{int(i)}</code><form method=post action=/list>{hidden}"
                f"<input type=hidden name=id value={int(i)}><button class=ghost name=op value=remove>Hatao</button></form></div>"
                for i in lists[kind]
            ) or "<div class='row mute'>Abhi koi nahi</div>"
            hint = "Chat ID (-100...)" if kind == "chat" else "User ID"
            boxes += (f"<div class=card><h2>{title}</h2>{items}<form class=add method=post action=/list>{hidden}"
                      f"<input name=id placeholder='{hint}' inputmode=text required><button name=op value=add>Add</button></form></div>")

        note = f"<div class='msg err'>{escape(error)}</div>" if error else ""
        if self.bot is None:
            note += "<div class=msg>Preview mode: bot connected nahi hai, sirf database dikh raha hai.</div>"
        name = escape(self.bot.name or "") if self.bot else ""
        return page(f"<header><h1>Owner Panel <span class=mute>{name}</span></h1>"
                    f"<form method=post action=/logout>{token}<button class=ghost>Logout</button></form></header>{note}"
                    f"<div class='grid stats'>{cards}</div><div class=grid><div class=card><h2>Settings</h2>{rows}</div>{boxes}</div>")

    # ---- handlers ----
    async def index(self, request):
        session = self.session(request)
        return await self.dashboard(session) if session and self.password else self.login_page()

    async def login(self, request):
        if not self.password:
            return self.login_page()
        now = time.time()
        self.fails = [t for t in self.fails if now - t < FAIL_WINDOW]
        if len(self.fails) >= MAX_FAILS:
            return self.login_page("Bahut galat koshishein. 5 minute baad try karo.", 429)
        given = str((await request.post()).get("password", ""))
        if not hmac.compare_digest(given.encode(), self.password.encode()):
            self.fails.append(now)
            await asyncio.sleep(1)
            return self.login_page("Galat password.", 401)
        expires = str(int(now) + SESSION_SECONDS)
        response = web.HTTPSeeOther("/")
        response.set_cookie("panel", f"{expires}.{self.sign(expires)}", max_age=SESSION_SECONDS, httponly=True,
                            samesite="Strict", secure=request.headers.get("X-Forwarded-Proto") == "https")
        return response

    async def action(self, request):
        session = self.session(request)
        if not session or not self.password:
            raise web.HTTPSeeOther("/")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf", "")).encode(), self.csrf(session).encode()):
            raise web.HTTPForbidden(text="Page refresh karke dobara try karo.")
        if request.path == "/logout":
            response = web.HTTPSeeOther("/")
            response.del_cookie("panel")
            return response
        if request.path == "/toggle":
            if form.get("key") not in TOGGLES:
                raise web.HTTPBadRequest()
            await self.set_toggle(form["key"], form.get("value") == "1")
        else:
            if form.get("kind") not in LISTS or form.get("op") not in ("add", "remove"):
                raise web.HTTPBadRequest()
            try:
                target = int(str(form.get("id", "")).strip())
                if abs(target) >= 2**63:
                    raise ValueError
            except ValueError:
                return await self.dashboard(session, "ID sirf number hona chahiye.")
            error = await self.change_list(form["kind"], target, form["op"] == "add")
            if error:
                return await self.dashboard(session, error)
        raise web.HTTPSeeOther("/")

    def app(self) -> web.Application:
        app = web.Application()
        app.add_routes([web.get("/", self.index), web.post("/login", self.login),
                        web.post("/logout", self.action), web.post("/toggle", self.action),
                        web.post("/list", self.action)])
        return app


async def start(mdb, owner_id: int, port: int, bot=None, store=None) -> web.AppRunner:
    panel = Panel(mdb, os.getenv("PANEL_PASSWORD", ""), owner_id, bot, store)
    runner = web.AppRunner(panel.app(), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logger.info(f"🌐 Owner panel started on port {port}")
    return runner


async def _preview():
    from pymongo import AsyncMongoClient

    mongo = AsyncMongoClient(os.environ["MONGO_DB_URI"])
    await start(mongo.ArtistMusic, int(os.getenv("OWNER_ID", "0")), int(os.getenv("PORT", "8080")))
    await asyncio.Event().wait()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_preview())

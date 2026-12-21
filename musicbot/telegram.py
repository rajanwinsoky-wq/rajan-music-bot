"""The bot (commands), the assistant userbot (joins voice chats) and its website login."""
import asyncio
import html
import logging
import random
import time
from pathlib import Path

from pyrogram import Client, enums, errors, filters, raw, types
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pytgcalls import PyTgCalls, exceptions
from pytgcalls import filters as call_filters
from pytgcalls.types import ChatUpdate, MediaStream, StreamEnded

from .db import DB
from .player import MAX_VOLUME, Player, PlayerError
from .youtube import Track, YouTube, YouTubeError

log = logging.getLogger("musicbot")
LOGIN_TIMEOUT = 600

WATCH_SECONDS = 30
HELP = (
    "🎀 <b>RAJAN X HINATA</b>\n\n"
    "/play <i>gaane ka naam ya YouTube link</i>\n/pause · /resume\n/skip · /stop\n/queue · /shuffle\n"
    "/loop <i>off | one | all</i>\n/volume <i>1-200</i>\n/ping · /stats\n\n"
    "Group mein voice chat start karo, phir /play bhejo. Private chat mein bheje commands "
    "website par chune hue group mein chalte hain."
)
COMMANDS = (
    ("play", "Gaana chalao"), ("pause", "Pause"), ("resume", "Resume"), ("skip", "Agla gaana"),
    ("stop", "Band karo"), ("queue", "Queue dekho"), ("volume", "Volume 1-200"), ("loop", "Repeat"),
    ("shuffle", "Queue mix karo"), ("ping", "Bot speed"), ("stats", "Statistics"), ("help", "Madad"),
)


class LoginError(Exception):
    pass


class CallBackend:
    def __init__(self, calls: PyTgCalls):
        self.calls = calls

    async def play(self, chat_id: int, path: str) -> None:
        try:
            await self.calls.play(chat_id, MediaStream(path, video_flags=MediaStream.Flags.IGNORE))
        except exceptions.NoActiveGroupCall:
            raise PlayerError("Group mein voice chat start karo, phir /play bhejo.") from None

    async def pause(self, chat_id: int) -> None:
        await self.calls.pause(chat_id)

    async def resume(self, chat_id: int) -> None:
        await self.calls.resume(chat_id)

    async def leave(self, chat_id: int) -> None:
        await self.calls.leave_call(chat_id)

    async def volume(self, chat_id: int, volume: int) -> None:
        await self.calls.change_volume_call(chat_id, volume)


def controls(paused: bool = False) -> types.InlineKeyboardMarkup:
    button = types.InlineKeyboardButton
    toggle = button("▶ Resume", callback_data="resume") if paused else button("⏸ Pause", callback_data="pause")
    return types.InlineKeyboardMarkup(
        [[toggle, button("⏭ Skip", callback_data="skip"), button("⏹ Stop", callback_data="stop")]]
    )


def describe(track: Track) -> str:
    info = f"⏱ {track.duration}"
    if track.channel:
        info += f"\n🎤 {html.escape(track.channel)}"
    if track.views:
        info += f"\n👁 {track.views:,} views"
    return (f"<b><a href='{track.url}'>{html.escape(track.title)}</a></b>\n{info}\n"
            f"💗 {html.escape(track.requester)}")


class Telegram:
    def __init__(self, db: DB, youtube: YouTube, bot_token: str, owner_id: int, data_dir: Path):
        self.db, self.youtube = db, youtube
        self.bot_token, self.owner_id, self.data_dir = bot_token, owner_id, data_dir
        self.bot: Client | None = None
        self.user: Client | None = None
        self.player: Player | None = None
        self.error = ""  # why the services are not running
        self.pending: dict | None = None  # website login in progress
        self.lock = asyncio.Lock()
        self.calls: PyTgCalls | None = None
        self.groups: dict[int, str] = {}  # groups the personal account is in
        self.started = time.time()
        self.watcher: asyncio.Task | None = None
        self.failures = 0
        self.retries, self.retry_at = 0, 0.0  # backoff for starting again, so Telegram is not hammered

    @property
    def running(self) -> bool:
        return self.player is not None

    @property
    def configured(self) -> bool:
        return bool(self.db.get_secret("session"))

    @property
    def stopped(self) -> bool:
        """The owner pressed Stop; nothing restarts by itself."""
        return self.db.get("stopped") == "1"

    @property
    def members_allowed(self) -> bool:
        return self.db.get("members") == "1"

    def chats(self) -> list[tuple[int, str]]:
        known = {**dict(self.db.chats()), **self.groups}
        return sorted(known.items(), key=lambda item: item[1].lower())

    @property
    def default_chat(self) -> int | None:
        saved = self.db.get("default_chat")
        if saved:
            return int(saved)
        used = self.db.chats()
        return used[0][0] if len(used) == 1 else None

    # ---- lifecycle ----
    async def start(self) -> None:
        session, api_hash, api_id = self.db.get_secret("session"), self.db.get_secret("api_hash"), self.db.get("api_id")
        if not (session and api_hash and api_id):
            return
        async with self.lock:
            await self._shutdown()
            self.error = ""
            try:
                user = Client("assistant", api_id=int(api_id), api_hash=api_hash, session_string=session,
                              in_memory=True)
                bot = Client("bot", api_id=int(api_id), api_hash=api_hash, bot_token=self.bot_token,
                             workdir=str(self.data_dir), parse_mode=enums.ParseMode.HTML)
                self.user, self.bot = user, bot
                calls = PyTgCalls(user)
                await calls.start()  # also starts the assistant client
                groups = {}
                async for dialog in user.get_dialogs(limit=200):  # also learns chat peers after a restart
                    if dialog.chat.type in (enums.ChatType.GROUP, enums.ChatType.SUPERGROUP):
                        groups[dialog.chat.id] = dialog.chat.title or str(dialog.chat.id)
                self.groups, self.calls = groups, calls
                player = Player(CallBackend(calls))
                player.on_start = self.announce
                player.on_play = self._count_play
                self._call_handlers(calls, player)
                self._bot_handlers(bot)
                self.player = player
                await bot.start()
                await bot.set_bot_commands([types.BotCommand(name, text) for name, text in COMMANDS])
                self.failures = self.retries = 0
                log.info("bot and assistant started (%d groups)", len(groups))
            except errors.Unauthorized:
                log.error("the Telegram session was revoked")
                await self._shutdown()
                self.db.delete("session", "api_hash", "api_id")
                self.error = "Telegram session khatam ho gaya. Account dobara jodo."
            except Exception as error:
                log.exception("start failed")
                await self._shutdown()
                self.error = f"Start nahi hua: {type(error).__name__}: {error}"[:300]

    # ---- owner start / stop / restart ----
    async def turn_on(self) -> None:
        self.db.delete("stopped")
        await self.start()

    async def turn_off(self) -> None:
        self.db.set("stopped", "1")
        await self.stop()
        log.info("stopped by the owner")

    # ---- reconnection ----
    def watch(self) -> None:
        self.watcher = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            try:
                await self.check()
            except Exception:
                log.exception("health watch failed")

    async def check(self) -> None:
        if not self.running:
            if self.configured and not self.stopped and not self.lock.locked() and time.monotonic() >= self.retry_at:
                log.warning("services are down, starting again")
                self.retries += 1
                self.retry_at = time.monotonic() + min(900, WATCH_SECONDS * 2 ** self.retries)
                await self.start()
            return
        try:
            for client in (self.user, self.bot):
                await asyncio.wait_for(client.invoke(raw.functions.Ping(ping_id=random.getrandbits(31))), 15)
            self.failures = 0
        except errors.Unauthorized:
            await self.start()  # reports the revoked session
            return
        except Exception as error:
            self.failures += 1
            log.warning("Telegram ping failed (%d): %s", self.failures, type(error).__name__)
            if self.failures >= 3:
                await self.restart_keeping_queue()
            return
        active = await self.calls.calls
        for chat_id in list(self.player.queues):
            if chat_id not in active and chat_id not in self.player.paused:
                log.warning("voice chat connection lost in %s, rejoining", chat_id)
                await self.player.replay(chat_id)

    async def restart_keeping_queue(self) -> None:
        saved = {chat: list(queue) for chat, queue in self.player.queues.items()} if self.player else {}
        loops = dict(self.player.loops) if self.player else {}
        await self.start()
        if self.player:
            for chat_id, queue in saved.items():
                self.player.queues[chat_id] = queue
                self.player.loops[chat_id] = loops.get(chat_id, "off")
                await self.player.replay(chat_id)

    async def _shutdown(self) -> None:
        player, self.player = self.player, None
        if player:
            for chat_id in list(player.queues):
                try:
                    await player.stop(chat_id)
                except Exception:
                    pass
        for client in (self.bot, self.user):
            if client and client.is_connected:
                try:
                    await client.stop()
                except Exception:
                    log.exception("stop failed")
        self.bot = self.user = self.calls = None

    async def stop(self) -> None:
        async with self.lock:
            await self._shutdown()
        await self._drop_pending()

    async def logout(self) -> None:
        async with self.lock:
            if self.user and self.user.is_connected:
                try:
                    await self.user.invoke(raw.functions.auth.LogOut())
                except Exception:
                    log.exception("telegram logout failed")
            await self._shutdown()
            self.groups = {}
            self.db.delete("session", "api_hash", "api_id", "default_chat", "stopped")

    # ---- website login: phone -> OTP -> optional 2FA ----
    async def _drop_pending(self) -> None:
        pending, self.pending = self.pending, None
        if pending:
            try:
                await pending["client"].disconnect()
            except Exception:
                pass

    async def send_code(self, api_id: str, api_hash: str, phone: str) -> None:
        api_id, api_hash = api_id.strip(), api_hash.strip()
        phone = "+" + "".join(c for c in phone if c.isdigit())
        if not api_id.isdigit() or len(api_hash) != 32 or len(phone) < 8:
            raise LoginError("API ID number, API Hash 32 characters aur phone country code ke saath daalo.")
        await self._drop_pending()
        client = Client("login", api_id=int(api_id), api_hash=api_hash, in_memory=True)
        try:
            await client.connect()
            sent = await client.send_code(phone)
        except Exception as error:
            if client.is_connected:
                await client.disconnect()
            raise LoginError(self._reason(error)) from None
        self.pending = {"client": client, "api_id": api_id, "api_hash": api_hash, "phone": phone,
                        "hash": sent.phone_code_hash, "step": "code", "time": asyncio.get_running_loop().time()}

    def _pending(self, step: str) -> dict:
        pending = self.pending
        if (not pending or pending["step"] != step
                or asyncio.get_running_loop().time() - pending["time"] > LOGIN_TIMEOUT):
            raise LoginError("Login expire ho gaya, dobara shuru karo.")
        return pending

    async def sign_in(self, code: str) -> None:
        pending = self._pending("code")
        code = "".join(c for c in code if c.isdigit())
        try:
            result = await pending["client"].sign_in(pending["phone"], pending["hash"], code)
        except errors.SessionPasswordNeeded:
            pending["step"] = "password"
            return
        except Exception as error:
            raise LoginError(self._reason(error)) from None
        if not isinstance(result, types.User):
            await self._drop_pending()
            raise LoginError("Is number par Telegram account nahi hai.")
        await self._finish()

    async def check_password(self, password: str) -> None:
        pending = self._pending("password")
        try:
            await pending["client"].check_password(password)
        except Exception as error:
            raise LoginError(self._reason(error)) from None
        await self._finish()

    async def cancel_login(self) -> None:
        await self._drop_pending()

    async def _finish(self) -> None:
        pending = self.pending
        session = await pending["client"].export_session_string()
        self.db.set("api_id", pending["api_id"])
        self.db.set_secret("api_hash", pending["api_hash"])
        self.db.set_secret("session", session)
        await self._drop_pending()
        await self.turn_on()

    @staticmethod
    def _reason(error: Exception) -> str:
        if isinstance(error, errors.FloodWait):
            return f"Telegram ne {error.value} second rukne ko kaha hai."
        known = {
            "ApiIdInvalid": "API ID ya API Hash galat hai.",
            "PhoneNumberInvalid": "Phone number galat hai.",
            "PhoneCodeInvalid": "OTP galat hai.",
            "PhoneCodeExpired": "OTP expire ho gaya, dobara bhejo.",
            "PasswordHashInvalid": "2FA password galat hai.",
        }
        return known.get(type(error).__name__, f"Telegram error: {type(error).__name__}")

    # ---- playing ----
    async def ensure_assistant(self, chat_id: int) -> None:
        if chat_id in self.groups:
            return
        me = self.user.me.id
        try:
            member = await self.bot.get_chat_member(chat_id, me)
            if member.status == enums.ChatMemberStatus.BANNED:
                raise PlayerError("Assistant account is group mein banned hai, unban karo.")
            if member.status != enums.ChatMemberStatus.LEFT:
                await self.user.get_chat(chat_id)
                return
        except errors.UserNotParticipant:
            pass
        except errors.PeerIdInvalid:
            pass
        try:
            chat = await self.bot.get_chat(chat_id)
            link = chat.username or await self.bot.export_chat_invite_link(chat_id)
            await self.user.join_chat(link)
            self.groups[chat_id] = chat.title or str(chat_id)
        except errors.UserAlreadyParticipant:
            pass
        except Exception as error:
            raise PlayerError(
                f"Assistant group join nahi kar paya ({type(error).__name__}). "
                "Bot ko 'invite users' admin permission do ya assistant ko khud add karo."
            ) from None

    async def play(self, chat_id: int, query: str, requester: str, requester_id: int) -> tuple[Track, int]:
        if not self.running:
            raise PlayerError("Bot abhi ready nahi hai.")
        await self.ensure_assistant(chat_id)
        track = await self.youtube.fetch(query)
        track.requester, track.requester_id = requester, requester_id
        position = await self.player.add(chat_id, track)
        self.youtube.trim_cache(self.player.files())
        return track, position

    async def announce(self, chat_id: int, track: Track) -> None:
        try:
            await self.send_card(chat_id, "🎶 Ab baj raha hai", track)
        except Exception:
            log.exception("announce failed")

    async def send_card(self, chat_id: int, head: str, track: Track) -> None:
        text = f"{head}\n\n{describe(track)}"
        try:
            await self.bot.send_photo(chat_id, track.thumbnail, caption=text, reply_markup=controls())
        except errors.RPCError:  # groups may forbid photos
            await self.bot.send_message(chat_id, text, reply_markup=controls())

    def _count_play(self) -> None:
        self.db.set("plays", str(int(self.db.get("plays") or 0) + 1))

    def _call_handlers(self, calls: PyTgCalls, player: Player) -> None:
        @calls.on_update(call_filters.stream_end())
        async def ended(_, update: StreamEnded):
            if update.stream_type == StreamEnded.Type.AUDIO:
                try:
                    await player.next(update.chat_id, ended=True)
                except PlayerError:
                    pass

        @calls.on_update(call_filters.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def left(_, update: ChatUpdate):
            player.forget(update.chat_id)

    # ---- bot commands ----
    async def can_control(self, chat_id: int, user_id: int) -> bool:
        """The owner always; group admins and the requester only if the owner opened the bot to members."""
        if user_id == self.owner_id:
            return True
        if not self.members_allowed:
            return False
        queue = self.player.queues.get(chat_id) if self.player else None
        if queue and queue[0].requester_id == user_id:
            return True
        try:
            member = await self.bot.get_chat_member(chat_id, user_id)
        except errors.RPCError:
            return False
        return member.status in (enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR)

    async def control(self, chat_id: int, action: str, value: str = "") -> str:
        if not self.running:
            raise PlayerError("Bot abhi ready nahi hai.")
        if action == "skip":
            return "⏭ Skip kiya." if await self.player.next(chat_id) else "Queue khatam."
        if action == "shuffle":
            count = self.player.shuffle(chat_id)
            return f"🔀 {count} gaane mix kiye." if count else "Queue mein aur gaane nahi hain."
        if action == "loop":
            mode = self.player.set_loop(chat_id, value.lower())
            return {"off": "🔁 Loop band.", "one": "🔂 Yahi gaana repeat hoga.", "all": "🔁 Puri queue repeat hogi."}[mode]
        if action == "volume":
            if not value:
                return f"🔊 Volume {self.player.volumes.get(chat_id, 100)}. Badalne ke liye /volume 1-{MAX_VOLUME}"
            if not value.isdigit():
                raise PlayerError(f"Aise likho: /volume 80 (1-{MAX_VOLUME})")
            await self.player.set_volume(chat_id, int(value))
            return f"🔊 Volume {int(value)}."
        await getattr(self.player, action)(chat_id)
        return {"pause": "⏸ Pause kiya.", "resume": "▶ Resume kiya.", "stop": "⏹ Band kiya."}[action]

    def queue_text(self, chat_id: int) -> str:
        queue = self.player.queues.get(chat_id)
        if not queue:
            return "Queue khaali hai."
        lines = [f"{'▶' if i == 0 else f'{i}.'} {html.escape(t.title)} ({t.duration})" for i, t in enumerate(queue[:11])]
        if len(queue) > 11:
            lines.append(f"aur {len(queue) - 11}")
        loop = self.player.loops.get(chat_id, "off")
        if loop != "off":
            lines.append(f"Loop: {loop}")
        return "\n".join(lines)

    def stats(self) -> dict[str, str]:
        up = int(time.time() - self.started)
        queues = self.player.queues if self.player else {}
        folder = getattr(self.youtube, "folder", None)
        cache = sum(f.stat().st_size for f in folder.iterdir() if f.is_file()) if folder else 0
        return {
            "Uptime": f"{up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m",
            "Songs played": self.db.get("plays") or "0",
            "Active voice chats": str(len(queues)),
            "Songs in queue": str(sum(len(q) for q in queues.values())),
            "Groups": str(len(self.chats())),
            "Audio cache": f"{cache / 1024 / 1024:.0f} MB",
        }

    async def ping(self) -> str:
        start = time.perf_counter()
        await self.bot.invoke(raw.functions.Ping(ping_id=random.getrandbits(31)))
        text = f"🏓 Pong\nTelegram: {(time.perf_counter() - start) * 1000:.0f} ms"
        if self.calls and self.player.queues:
            text += f"\nVoice chat: {self.calls.ping:.0f} ms"
        return text

    async def _target(self, m) -> int | None:
        """Which group a command is for, or None after telling the sender why it can't run."""
        anonymous = m.sender_chat and m.sender_chat.id == m.chat.id
        private = m.chat.type == enums.ChatType.PRIVATE
        user_id = m.from_user.id if m.from_user else 0
        action = m.command[0].lower()
        if user_id != self.owner_id:
            allowed = not private and self.members_allowed and (
                anonymous or action in ("play", "queue", "ping") or await self.can_control(m.chat.id, user_id))
            if not allowed:
                await m.reply_text("Anonymous admin band karke bhejo." if anonymous else
                                   "Ye personal bot hai, ye command aapke liye nahi hai. 🎀")
                return None
        if not self.running:
            await m.reply_text("Bot abhi ready nahi hai.")
            return None
        if not private:
            return m.chat.id
        if self.default_chat is None and action not in ("ping", "stats"):
            await m.reply_text("Pehle website par group chuno, ya ye command group mein bhejo.")
            return None
        return self.default_chat or m.chat.id

    async def on_start_command(self, _, m):
        if m.chat.type == enums.ChatType.PRIVATE and (not m.from_user or m.from_user.id != self.owner_id):
            return await m.reply_text("Ye RAJAN X HINATA 🎀 personal music bot hai.")
        await m.reply_text(HELP)

    async def on_play(self, _, m):
        chat_id = await self._target(m)
        if chat_id is None:
            return
        query = m.text.split(maxsplit=1)[1:]
        if not query:
            return await m.reply_text("Aise likho: /play kesariya")
        user_id = m.from_user.id if m.from_user else 0
        name = m.from_user.first_name if m.from_user else "Admin"
        if chat_id == m.chat.id:
            self.db.add_chat(chat_id, m.chat.title or str(chat_id))
        status = await m.reply_text("🔎 Dhoond raha hoon...")
        try:
            track, position = await self.play(chat_id, query[0], name, user_id)
        except (PlayerError, YouTubeError) as error:
            return await status.edit_text(html.escape(str(error)))
        except Exception as error:
            log.exception("play failed")
            return await status.edit_text(f"Play nahi hua: {type(error).__name__}")
        head = "🎶 Ab baj raha hai" if position == 0 else f"➕ Queue mein #{position}"
        try:
            await self.send_card(m.chat.id, head, track)
            await status.delete()
        except errors.RPCError:
            log.exception("could not send the song card")

    async def on_command(self, _, m):
        action = m.command[0].lower()
        action = "stop" if action == "end" else action
        chat_id = await self._target(m)
        if chat_id is None:
            return
        try:
            if action == "queue":
                text = self.queue_text(chat_id)
            elif action == "ping":
                text = await self.ping()
            elif action == "stats":
                text = "📊 <b>Stats</b>\n" + "\n".join(f"{k}: {v}" for k, v in self.stats().items())
            else:
                text = await self.control(chat_id, action, m.command[1] if len(m.command) > 1 else "")
        except PlayerError as error:
            text = str(error)
        except Exception as error:
            log.exception("/%s failed", action)
            text = f"Nahi ho paya: {type(error).__name__}"
        await m.reply_text(text)

    async def on_button(self, _, q):
        chat_id = q.message.chat.id
        if chat_id == self.owner_id:  # card sent to the owner's private chat
            chat_id = self.default_chat or chat_id
        if not await self.can_control(chat_id, q.from_user.id):
            return await q.answer("Ye button aapke liye nahi hai.", show_alert=True)
        try:
            await q.answer(await self.control(chat_id, q.data))
            if q.data in ("pause", "resume"):
                await q.message.edit_reply_markup(controls(q.data == "pause"))
            else:
                await q.message.edit_reply_markup(None)
        except PlayerError as error:
            await q.answer(str(error), show_alert=True)

    def _bot_handlers(self, bot: Client) -> None:
        bot.add_handler(MessageHandler(self.on_start_command, filters.command(["start", "help"])))
        bot.add_handler(MessageHandler(self.on_play, filters.command("play")))
        bot.add_handler(MessageHandler(self.on_command, filters.command(
            ["pause", "resume", "skip", "stop", "end", "queue", "volume", "loop", "shuffle", "ping", "stats"])))
        bot.add_handler(CallbackQueryHandler(self.on_button, filters.regex("^(pause|resume|skip|stop)$")))

"""The bot (commands), the assistant userbot (joins voice chats) and its website login."""
import asyncio
import html
import logging
import os
from pathlib import Path

import aiohttp
from pyrogram import Client, enums, errors, filters, raw, types
from pyrogram.handlers import CallbackQueryHandler, MessageHandler
from pytgcalls import PyTgCalls, exceptions
from pytgcalls import filters as call_filters
from pytgcalls.types import ChatUpdate, MediaStream, StreamEnded

from .db import DB
from .player import Player, PlayerError
from .youtube import Track, YouTube, YouTubeError

log = logging.getLogger("musicbot")
LOGIN_TIMEOUT = 600

HELP = (
    "<b>YouTube VC Music</b>\n\n"
    "/play <i>gaane ka naam ya YouTube link</i>\n/pause  /resume\n/skip  /stop\n/queue\n\n"
    "Mujhe group mein admin banao (invite users permission ke saath) aur voice chat start karo."
)


class LoginError(Exception):
    pass


def standby_reply(user_id: int, owner_id: int) -> str:
    """What the bot says before the assistant account is connected."""
    if user_id != owner_id:
        return f"Bot abhi setup ho raha hai. Aapki Telegram ID: {user_id}"
    domain = os.getenv("RAILWAY_PUBLIC_DOMAIN")
    where = f"https://{domain}" if domain else "website"
    return (f"Bot online hai.\n\nGaane chalane ke liye ek kaam baaki hai: {where} kholo, login karo "
            "aur assistant account jodo (API ID, API Hash, phone, OTP).")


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


def controls(paused: bool = False) -> types.InlineKeyboardMarkup:
    button = types.InlineKeyboardButton
    toggle = button("▶ Resume", callback_data="resume") if paused else button("⏸ Pause", callback_data="pause")
    return types.InlineKeyboardMarkup(
        [[toggle, button("⏭ Skip", callback_data="skip"), button("⏹ Stop", callback_data="stop")]]
    )


def describe(track: Track) -> str:
    return f"<b>{html.escape(track.title)}</b> ({track.duration})\nRequested by {html.escape(track.requester)}"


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
        self.standby: asyncio.Task | None = None

    @property
    def running(self) -> bool:
        return self.player is not None

    @property
    def configured(self) -> bool:
        return bool(self.db.get_secret("session"))

    # ---- standby: answer /start over the Bot API, which needs no API ID or Hash ----
    def _standby_start(self) -> None:
        if not self.standby or self.standby.done():
            self.standby = asyncio.create_task(self._standby())

    async def _standby_stop(self) -> None:
        task, self.standby = self.standby, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _standby(self) -> None:
        base = f"https://api.telegram.org/bot{self.bot_token}/"
        offset = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=40)) as http:
            while True:
                try:
                    async with http.get(base + "getUpdates", params={"offset": offset, "timeout": 25}) as response:
                        data = await response.json()
                    if not data.get("ok"):
                        log.warning("standby: %s", data.get("description"))
                        await asyncio.sleep(10)
                        continue
                    for update in data["result"]:
                        offset = update["update_id"] + 1
                        message = update.get("message") or {}
                        if (message.get("chat", {}).get("type") == "private"
                                and message.get("text", "").startswith(("/start", "/help"))):
                            reply = {"chat_id": message["chat"]["id"],
                                     "text": standby_reply(message["from"]["id"], self.owner_id)}
                            async with http.post(base + "sendMessage", json=reply):
                                pass
                except Exception as error:  # the message would contain the token
                    log.warning("standby: %s", type(error).__name__)
                    await asyncio.sleep(5)

    # ---- lifecycle ----
    async def start(self) -> None:
        session, api_hash, api_id = self.db.get_secret("session"), self.db.get_secret("api_hash"), self.db.get("api_id")
        if not (session and api_hash and api_id):
            self._standby_start()
            return
        async with self.lock:
            await self._standby_stop()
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
                async for _ in user.get_dialogs(limit=200):  # learn chat peers after a restart
                    pass
                player = Player(CallBackend(calls))
                player.on_start = self.announce
                self._call_handlers(calls, player)
                self._bot_handlers(bot)
                self.player = player
                await bot.start()
                await bot.set_bot_commands([
                    types.BotCommand(name, text) for name, text in (
                        ("play", "Gaana chalao"), ("pause", "Pause"), ("resume", "Resume"),
                        ("skip", "Agla gaana"), ("stop", "Band karo"), ("queue", "Queue dekho"))
                ])
                log.info("bot and assistant started")
            except Exception as error:
                log.exception("start failed")
                await self._shutdown()
                self.error = f"Start nahi hua: {type(error).__name__}: {error}"[:300]
                self._standby_start()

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
        self.bot = self.user = None

    async def stop(self) -> None:
        await self._standby_stop()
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
            self.db.delete("session", "api_hash", "api_id")
            self._standby_start()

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
        await self.start()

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
            await self.bot.send_message(chat_id, "Ab baj raha hai:\n" + describe(track), reply_markup=controls())
        except Exception:
            log.exception("announce failed")

    def _call_handlers(self, calls: PyTgCalls, player: Player) -> None:
        @calls.on_update(call_filters.stream_end())
        async def ended(_, update: StreamEnded):
            if update.stream_type == StreamEnded.Type.AUDIO:
                try:
                    await player.next(update.chat_id)
                except PlayerError:
                    pass

        @calls.on_update(call_filters.chat_update(ChatUpdate.Status.LEFT_CALL))
        async def left(_, update: ChatUpdate):
            player.forget(update.chat_id)

    # ---- bot commands ----
    async def can_control(self, chat_id: int, user_id: int) -> bool:
        queue = self.player.queues.get(chat_id)
        if user_id == self.owner_id or (queue and queue[0].requester_id == user_id):
            return True
        try:
            member = await self.bot.get_chat_member(chat_id, user_id)
        except errors.RPCError:
            return False
        return member.status in (enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR)

    async def control(self, chat_id: int, action: str) -> str:
        if not self.running:
            raise PlayerError("Bot abhi ready nahi hai.")
        if action == "skip":
            return "Skip kiya." if await self.player.next(chat_id) else "Queue khatam."
        await getattr(self.player, action)(chat_id)
        return {"pause": "Pause kiya.", "resume": "Resume kiya.", "stop": "Band kiya."}[action]

    def queue_text(self, chat_id: int) -> str:
        queue = self.player.queues.get(chat_id)
        if not queue:
            return "Queue khaali hai."
        lines = [f"{'▶' if i == 0 else f'{i}.'} {html.escape(t.title)} ({t.duration})" for i, t in enumerate(queue[:11])]
        if len(queue) > 11:
            lines.append(f"aur {len(queue) - 11}")
        return "\n".join(lines)

    def _bot_handlers(self, bot: Client) -> None:
        async def start(_, m):
            await m.reply_text(HELP)

        async def play(_, m):
            query = m.text.split(maxsplit=1)[1:]
            if not query:
                return await m.reply_text("Aise likho: /play kesariya")
            user_id = m.from_user.id if m.from_user else 0
            name = m.from_user.first_name if m.from_user else "Admin"
            self.db.add_chat(m.chat.id, m.chat.title or str(m.chat.id))
            status = await m.reply_text("Dhoond raha hoon...")
            try:
                track, position = await self.play(m.chat.id, query[0], name, user_id)
            except (PlayerError, YouTubeError) as error:
                return await status.edit_text(html.escape(str(error)))
            except Exception as error:
                log.exception("play failed")
                return await status.edit_text(f"Play nahi hua: {type(error).__name__}")
            head = "Ab baj raha hai" if position == 0 else f"Queue mein #{position}"
            await status.edit_text(f"{head}:\n{describe(track)}", reply_markup=controls())

        async def command(_, m):
            action = m.command[0].lower()
            action = "stop" if action == "end" else action
            # anonymous admins post as the group itself
            anonymous = m.sender_chat and m.sender_chat.id == m.chat.id
            if not anonymous and not (m.from_user and await self.can_control(m.chat.id, m.from_user.id)):
                return await m.reply_text("Sirf admin ya gaana lagane wala ye kar sakta hai.")
            try:
                await m.reply_text(await self.control(m.chat.id, action))
            except PlayerError as error:
                await m.reply_text(str(error))

        async def queue(_, m):
            await m.reply_text(self.queue_text(m.chat.id) if self.running else "Bot ready nahi hai.")

        async def button(_, q):
            chat_id = q.message.chat.id
            if not await self.can_control(chat_id, q.from_user.id):
                return await q.answer("Sirf admin ya gaana lagane wala.", show_alert=True)
            try:
                await q.answer(await self.control(chat_id, q.data))
                if q.data in ("pause", "resume"):
                    await q.message.edit_reply_markup(controls(q.data == "pause"))
                else:
                    await q.message.edit_reply_markup(None)
            except PlayerError as error:
                await q.answer(str(error), show_alert=True)

        group = filters.group
        bot.add_handler(MessageHandler(start, filters.command(["start", "help"])))
        bot.add_handler(MessageHandler(play, filters.command("play") & group))
        bot.add_handler(MessageHandler(command, filters.command(["pause", "resume", "skip", "stop", "end"]) & group))
        bot.add_handler(MessageHandler(queue, filters.command("queue") & group))
        bot.add_handler(CallbackQueryHandler(button, filters.regex("^(pause|resume|skip|stop)$")))

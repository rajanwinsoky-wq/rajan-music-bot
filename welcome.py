# ==========================================================
# Copyright (c) 2026 ArtistBots
# All Rights Reserved.
#
# Project      : ArtistBots API Telegram Music Bot
# Powered By   : Artist
# Channel      : https://t.me/artistbots
#
# Plugin       : Group welcome card (image + info + colored buttons)
# Location     : ArtistMusic/Artistbots/welcome.py
# ==========================================================

import asyncio
import html
from datetime import datetime, timedelta, timezone
from typing import Optional

import aiohttp
from pyrogram import enums, filters
from pyrogram.errors import TopicClosed
from pyrogram.types import (
    ChatMemberUpdated,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from ArtistMusic import app, config, db, logger

# ─────────────────────────── PATHS ───────────────────────────
# Welcome picture is NOT bundled: admins set it per group with /setwelcomepic,
# the owner can set a default for all groups in the bot DM (Telegram file_id in MongoDB).
PIC_DOC_ID = "global_pic"

# ─────────────────────────── TEXT ────────────────────────────
BTN_VIEW = "ᴠɪєᴡ ϻєϻʙєʀ"
BTN_ADD = "ᴧᴅᴅ ϻє ᴛσ ʏσυʀ ɢʀσυᴘ"

CAPTION_TXT = """✨❄───✧ <b>ᴡᴇʟᴄᴏᴍᴇ</b> ✧───❄✨
🥀 <b>{chat_title}</b> 🥀

╔═══════════════════╗
║ 👤 <b>Nᴀᴍᴇ</b> : {mention}
║ 🆔 <b>Iᴅ</b> : <code>{uid}</code>
║ 🔗 <b>Usᴇʀɴᴀᴍᴇ</b> : @{uname}
║ 🌐 <b>Tᴏᴛᴀʟ Mᴇᴍʙᴇʀs</b> : {count}
╚═══════════════════╝

❄✦─────❅💖💖✦─────✦❄"""

# ─────────────────────── ANTI-SPAM SETTINGS ───────────────────────
JOIN_THRESHOLD = 20   # joins inside TIME_WINDOW => treated as a raid
TIME_WINDOW = 10      # seconds
COOL_MINUTES = 5      # base cooldown
WELCOME_LIMIT = 5     # keep only the last N welcome messages per chat

last_messages: dict[int, list] = {}


# ═══════════════════════════════════════════════════════════
#  DATABASE  (uses the bot's existing MongoDB connection)
# ═══════════════════════════════════════════════════════════
def _col():
    return db.db.welcome


async def is_on(chat_id: int) -> bool:
    doc = await _col().find_one({"_id": chat_id}, {"state": 1})
    return (doc or {}).get("state", "on") == "on"


async def set_state(chat_id: int, flag: str) -> None:
    if flag not in ("on", "off"):
        raise ValueError("flag must be 'on' or 'off'")
    update = {"$set": {"state": flag}}
    if flag == "on":
        update["$unset"] = {"cool_until": ""}
    await _col().update_one({"_id": chat_id}, update, upsert=True)


async def bump(chat_id: int, time_window: int = 8) -> int:
    now = datetime.now(timezone.utc)
    doc = await _col().find_one({"_id": chat_id}, {"last_ts": 1, "join_cnt": 1})
    last_ts: Optional[datetime] = doc.get("last_ts") if doc else None

    if last_ts and last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=timezone.utc)

    if last_ts and (now - last_ts).total_seconds() <= time_window:
        cnt = int(doc.get("join_cnt") or 0) + 1
    else:
        cnt = 1

    await _col().update_one(
        {"_id": chat_id},
        {"$set": {"last_ts": now, "join_cnt": cnt}},
        upsert=True,
    )
    return cnt


async def cool(chat_id: int, cool_minutes: int = 10) -> None:
    now = datetime.now(timezone.utc)
    await _col().update_one(
        {"_id": chat_id},
        {"$set": {"state": "off", "cool_until": now + timedelta(minutes=cool_minutes)}},
        upsert=True,
    )


async def auto_on(chat_id: int) -> bool:
    """Re-enable welcome after an anti-raid cooldown has expired."""
    now = datetime.now(timezone.utc)
    doc = await _col().find_one({"_id": chat_id}, {"cool_until": 1})
    cool_until: Optional[datetime] = (doc or {}).get("cool_until")

    if cool_until and cool_until.tzinfo is None:
        cool_until = cool_until.replace(tzinfo=timezone.utc)

    if cool_until and now >= cool_until:
        await _col().update_one(
            {"_id": chat_id},
            {"$set": {"state": "on"}, "$unset": {"cool_until": ""}},
            upsert=True,
        )
        return True
    return False


async def get_welcome_pic(chat_id: Optional[int] = None) -> Optional[str]:
    """Group's own pic first, then the owner's global pic, else None."""
    if chat_id is not None:
        doc = await _col().find_one({"_id": chat_id}, {"pic": 1})
        if (doc or {}).get("pic"):
            return doc["pic"]
    doc = await _col().find_one({"_id": PIC_DOC_ID}, {"file_id": 1})
    return (doc or {}).get("file_id")


async def set_welcome_pic(file_id: str, chat_id: Optional[int] = None) -> None:
    """chat_id given -> that group only; None -> global default."""
    if chat_id is None:
        await _col().update_one({"_id": PIC_DOC_ID}, {"$set": {"file_id": file_id}}, upsert=True)
    else:
        await _col().update_one({"_id": chat_id}, {"$set": {"pic": file_id}}, upsert=True)


async def del_welcome_pic(chat_id: Optional[int] = None) -> None:
    if chat_id is None:
        await _col().delete_one({"_id": PIC_DOC_ID})
    else:
        await _col().update_one({"_id": chat_id}, {"$unset": {"pic": ""}})


# ═══════════════════════════════════════════════════════════
#  COLORED BUTTONS  (Bot API HTTP, falls back to normal buttons)
# ═══════════════════════════════════════════════════════════
_http: Optional[aiohttp.ClientSession] = None


def _get_session() -> aiohttp.ClientSession:
    """One shared session for Bot API calls (keeps the connection warm)."""
    global _http
    if _http is None or _http.closed:
        _http = aiohttp.ClientSession()
    return _http


def styled_button(text: str, url: str, style: str = None) -> dict:
    btn = {"text": text, "url": url}
    if style:
        btn["style"] = style  # "primary" (blue) | "success" (green) | "danger" (red)
    return btn


def _to_markup(buttons: list[list[dict]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(b["text"], url=b["url"]) for b in row] for row in buttons]
    )


async def _send_colored(chat_id: int, photo: Optional[str], caption: str, buttons: list[list[dict]]):
    """Send through the Bot API so the buttons keep their colors.

    photo = Telegram file_id of the welcome picture, or None for a text-only welcome.
    Returns {"chat_id", "message_id"} on success, None on failure.
    """
    if not config.BOT_TOKEN:
        return None

    import json

    try:
        payload = {
            "chat_id": chat_id,
            "parse_mode": "HTML",
            "reply_markup": json.dumps({"inline_keyboard": buttons}),
        }
        if photo:
            method = "sendPhoto"
            payload["photo"] = photo
            payload["caption"] = caption
        else:
            method = "sendMessage"
            payload["text"] = caption
            payload["link_preview_options"] = json.dumps({"is_disabled": True})

        url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/{method}"
        timeout = aiohttp.ClientTimeout(total=30, connect=8)
        async with _get_session().post(url, data=payload, timeout=timeout) as resp:
            data = await resp.json()
        if data.get("ok"):
            res = data["result"]
            return {"chat_id": res["chat"]["id"], "message_id": res["message_id"]}
        logger.warning(f"Welcome colored send failed: {data.get('description')}")
    except Exception as e:
        logger.warning(f"Welcome colored send error: {e}")
    return None


# ═══════════════════════════════════════════════════════════
#  IMAGE
# ═══════════════════════════════════════════════════════════
def _cooldown_minutes(burst: int, threshold: int = JOIN_THRESHOLD, base: int = COOL_MINUTES) -> int:
    if burst < threshold:
        return 0
    extra = max(0, burst - threshold)
    return min(60, base + extra * 2)


# ═══════════════════════════════════════════════════════════
#  /setwelcomepic  (reply to a photo)   /delwelcomepic
#  - in a group : group admins & owner -> that group's own welcome pic
#  - in bot DM  : owner only           -> default pic for every group
# ═══════════════════════════════════════════════════════════
async def _pic_scope(m: Message):
    """Returns (allowed, chat_id_or_None). chat_id None = global default."""
    if not m.from_user:
        return False, None
    if m.chat.type == enums.ChatType.PRIVATE:
        return m.from_user.id in app.sudoers, None
    admins = await db.get_admins(m.chat.id)
    return (m.from_user.id in app.sudoers or m.from_user.id in admins), m.chat.id


@app.on_message(filters.command(["setwelcomepic"]) & ~app.bl_users)
async def set_welcome_pic_cmd(_, m: Message):
    allowed, scope = await _pic_scope(m)
    if not allowed:
        return await m.reply_text("<blockquote>❌  σηʟʏ ᴧᴅϻɪηs ᴄᴧη υsє ᴛʜɪs ᴄσϻϻᴧηᴅ.</blockquote>")

    # photo sent with the command as caption, or the command used as a reply to a photo
    src = m if m.photo else m.reply_to_message
    photo = getattr(src, "photo", None) if src else None
    if not photo:
        return await m.reply_text(
            "<blockquote>🖼  ᴘʜσᴛσ ᴋє ʀєᴘʟʏ ϻєɪη <code>/setwelcomepic</code> ʟɪᴋʜσ.</blockquote>"
        )

    await set_welcome_pic(photo.file_id, scope)
    where = "ɪs ɢʀσυᴘ ᴋє ʟɪʏє" if scope else "sᴧʙʜɪ ɢʀσυᴘs ᴋє ʟɪʏє (ᴅєғᴧυʟᴛ)"
    await m.reply_text(f"<blockquote>✅  ᴡєʟᴄσϻє ᴘɪᴄ sєᴛ ʜσ ɢᴧʏɪ — {where}.</blockquote>")


@app.on_message(filters.command(["delwelcomepic"]) & ~app.bl_users)
async def del_welcome_pic_cmd(_, m: Message):
    allowed, scope = await _pic_scope(m)
    if not allowed:
        return await m.reply_text("<blockquote>❌  σηʟʏ ᴧᴅϻɪηs ᴄᴧη υsє ᴛʜɪs ᴄσϻϻᴧηᴅ.</blockquote>")
    await del_welcome_pic(scope)
    await m.reply_text("<blockquote>✅  ᴡєʟᴄσϻє ᴘɪᴄ ʜᴧᴛᴧ ᴅɪʏᴧ.</blockquote>")


# ═══════════════════════════════════════════════════════════
#  /welcome on | off   (group admins & sudoers)
# ═══════════════════════════════════════════════════════════
@app.on_message(filters.command(["welcome"]) & filters.group & ~app.bl_users)
async def welcome_toggle(_, m: Message):
    if not m.from_user:
        return

    admins = await db.get_admins(m.chat.id)
    if m.from_user.id not in app.sudoers and m.from_user.id not in admins:
        return await m.reply_text("<blockquote>❌  σηʟʏ ᴧᴅϻɪηs ᴄᴧη υsє ᴛʜɪs ᴄσϻϻᴧηᴅ.</blockquote>")

    state = "єηᴧʙʟєᴅ" if await is_on(m.chat.id) else "ᴅɪsᴧʙʟєᴅ"
    if len(m.command) < 2 or m.command[1].lower() not in ("on", "off", "enable", "disable"):
        return await m.reply_text(
            f"<blockquote>👋  ᴡєʟᴄσϻє ϻєssᴧɢєs: <b>{state}</b></blockquote>\n\n"
            "<blockquote><b>υsᴧɢє:</b>\n"
            "▸  <code>/welcome on</code>\n"
            "▸  <code>/welcome off</code></blockquote>"
        )

    flag = "on" if m.command[1].lower() in ("on", "enable") else "off"
    await set_state(m.chat.id, flag)
    await m.reply_text(
        "<blockquote>✅  ᴡєʟᴄσϻє ϻєssᴧɢєs єηᴧʙʟєᴅ.</blockquote>"
        if flag == "on"
        else "<blockquote>✅  ᴡєʟᴄσϻє ϻєssᴧɢєs ᴅɪsᴧʙʟєєᴅ.</blockquote>"
    )


# ═══════════════════════════════════════════════════════════
#  WELCOME HANDLER
# ═══════════════════════════════════════════════════════════
@app.on_chat_member_updated(filters.group, group=-3)
async def welcome(client, update: ChatMemberUpdated):
    old = update.old_chat_member
    new = update.new_chat_member
    cid = update.chat.id

    if not (new and new.status == enums.ChatMemberStatus.MEMBER):
        return
    # Welcome regular users AND other bots; only skip this music bot itself.
    if new.user.id == client.me.id:
        return

    valid_old = (enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.BANNED)
    if old and old.status not in valid_old:
        return

    if not await is_on(cid):
        if await auto_on(cid):
            try:
                await client.send_message(cid, "**ᴡєʟᴄσϻє ϻєssᴧɢєs ʀє-єηᴧʙʟєᴅ.**")
            except TopicClosed:
                return
            except Exception:
                pass
        else:
            return

    burst = await bump(cid, TIME_WINDOW)
    if burst >= JOIN_THRESHOLD:
        minutes = _cooldown_minutes(burst, JOIN_THRESHOLD, COOL_MINUTES)
        await cool(cid, minutes)
        try:
            return await client.send_message(
                cid,
                f"**ϻᴧssɪᴠє ᴊσɪη ᴅєᴛєᴄᴛєᴅ (x{burst}). ᴡєʟᴄσϻє ϻєssᴧɢєs ᴅɪsᴧʙʟєᴅ ғσʀ {minutes} ϻɪηυᴛєs.**",
            )
        except Exception:
            return

    # Heavy work (avatar download, card render, upload) runs in the background so the
    # update worker is freed at once and one slow join can't delay the next ones.
    task = asyncio.create_task(_send_welcome(client, update, new.user))
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


_bg_tasks: set = set()


async def _send_welcome(client, update: ChatMemberUpdated, user) -> None:
    cid = update.chat.id
    try:
        try:
            members = await client.get_chat_members_count(cid)
        except Exception:
            members = "?"

        caption = CAPTION_TXT.format(
            chat_title=html.escape(str(update.chat.title)),
            mention=user.mention,
            uid=user.id,
            uname=html.escape(user.username or "No Username"),
            count=members,
        )

        buttons = [
            [styled_button(BTN_VIEW, f"tg://openmessage?user_id={user.id}", "primary")],
            [styled_button(BTN_ADD, f"https://t.me/{app.username}?startgroup=true", "success")],
        ]

        pic = await get_welcome_pic(cid)  # group pic -> owner's default pic -> text only

        try:
            sent = await _send_colored(cid, pic, caption, buttons)
            if not sent:  # Bot API failed -> normal (uncolored) buttons via pyrogram
                if pic:
                    sent = await client.send_photo(cid, pic, caption=caption, reply_markup=_to_markup(buttons))
                else:
                    sent = await client.send_message(
                        cid, caption, reply_markup=_to_markup(buttons), disable_web_page_preview=True
                    )
        except TopicClosed:
            return

        # keep only the last WELCOME_LIMIT welcome messages in the chat
        last_messages.setdefault(cid, []).append(sent)
        if len(last_messages[cid]) > WELCOME_LIMIT:
            old_msg = last_messages[cid].pop(0)
            try:
                if isinstance(old_msg, dict):
                    await client.delete_messages(old_msg["chat_id"], old_msg["message_id"])
                elif old_msg:
                    await old_msg.delete()
            except Exception:
                pass

    except TopicClosed:
        return
    except Exception as e:
        logger.warning(f"Welcome failed in {cid}: {e}")
        try:
            await client.send_message(cid, f"🎉  ᴡєʟᴄσϻє, {user.mention}!")
        except Exception:
            return

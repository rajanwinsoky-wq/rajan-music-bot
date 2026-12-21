"""Website, login flow, queue and storage, with Telegram faked. Run: python -m unittest discover tests"""
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer
from pyrogram import enums, errors, types

from musicbot import telegram as tg_module
from musicbot.db import DB
from musicbot.player import Player, PlayerError
from musicbot.web import Panel
from musicbot.youtube import Track


class FakeBackend:
    def __init__(self):
        self.calls = []

    async def play(self, chat_id, path):
        self.calls.append(("play", path))

    async def pause(self, chat_id):
        self.calls.append(("pause",))

    async def resume(self, chat_id):
        self.calls.append(("resume",))

    async def leave(self, chat_id):
        self.calls.append(("leave",))

    async def volume(self, chat_id, volume):
        self.calls.append(("volume", volume))


class FakeClient:
    """Stands in for the Telegram login connection: OTP 12345, then 2FA password 'secret'."""

    def __init__(self, *args, **kwargs):
        self.is_connected = False

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def send_code(self, phone):
        return SimpleNamespace(phone_code_hash="h")

    async def sign_in(self, phone, code_hash, code):
        if code != "12345":
            raise errors.PhoneCodeInvalid()
        raise errors.SessionPasswordNeeded()

    async def check_password(self, password):
        if password != "secret":
            raise errors.PasswordHashInvalid()

    async def export_session_string(self):
        return "SESSION-STRING-VALUE"


class PlayerTest(unittest.IsolatedAsyncioTestCase):
    async def test_queue(self):
        backend = FakeBackend()
        player = Player(backend)
        self.assertEqual(await player.add(1, Track("a", "A", 10, "a.m4a")), 0)
        self.assertEqual(await player.add(1, Track("b", "B", 10, "b.m4a")), 1)
        await player.pause(1)
        self.assertIn(1, player.paused)
        self.assertEqual((await player.next(1)).id, "b")
        self.assertNotIn(1, player.paused)
        self.assertIsNone(await player.next(1))
        self.assertEqual(backend.calls[-1], ("leave",))
        with self.assertRaises(PlayerError):
            await player.stop(1)


class DBTest(unittest.TestCase):
    def test_secrets_are_encrypted(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "m.db"
            DB(path, "token").set_secret("session", "plain-session")
            self.assertNotIn(b"plain-session", path.read_bytes())
            self.assertEqual(DB(path, "token").get_secret("session"), "plain-session")
            self.assertIsNone(DB(path, "other-token").get_secret("session"))


class WebTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.db = DB(Path(self.folder.name) / "m.db", "token")
        self.tg = tg_module.Telegram(self.db, None, "token", 7, Path(self.folder.name))
        self.started = 0

        async def start():
            self.started += 1

        self.tg.start = start
        self.sent = []

        async def send(text):
            self.sent.append(text)

        self.panel = Panel(self.tg, "token", 7, send, media=Path(self.folder.name) / "media")
        self.client = TestClient(TestServer(self.panel.app()))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self.folder.cleanup()

    async def post(self, path, **data):
        response = await self.client.post(path, data={"csrf": self.csrf, **data})
        return response.status, await response.text()

    async def test_full_login(self):
        self.csrf = ""
        status, body = await self.post("/telegram/send", api_id="1")
        self.assertIn("Owner login", body)  # not signed in yet

        await self.client.post("/auth/send")
        code = re.search(r"\d{6}", self.sent[0]).group()
        wrong = "000000" if code != "000000" else "111111"
        self.assertEqual((await self.client.post("/auth/verify", data={"code": wrong})).status, 401)
        body = await (await self.client.post("/auth/verify", data={"code": code})).text()
        self.assertIn("Telegram account jodo", body)
        self.csrf = re.search(r"name=csrf value=([0-9a-f]+)", body).group(1)

        self.assertEqual((await self.client.post("/cookies", data={"csrf": "bad"})).status, 403)
        with patch.object(tg_module, "Client", FakeClient):
            _, body = await self.post("/telegram/send", api_id="1", api_hash="a" * 32, phone="+91 98765 43210")
            self.assertIn("OTP daalo", body)
            _, body = await self.post("/telegram/code", code="1")
            self.assertIn("OTP galat hai", body)
            _, body = await self.post("/telegram/code", code="12345")
            self.assertIn("2FA password", body)
            _, body = await self.post("/telegram/password", password="nope")
            self.assertIn("2FA password galat", body)
            _, body = await self.post("/telegram/password", password="secret")
        self.assertIn("Account juda hua hai", body)
        self.assertEqual(self.started, 1)
        self.assertEqual(self.db.get_secret("session"), "SESSION-STRING-VALUE")

        _, body = await self.post("/play", chat="-100", query="x")
        self.assertIn("ready nahi", body)
        for path in ("/live", "/logs"):
            self.assertEqual((await self.client.get(path)).status, 200)
        _, body = await self.post("/settings", default_chat="-100", members="1")
        self.assertTrue(self.tg.members_allowed)
        _, body = await self.post("/service", action="stop")
        self.assertTrue(self.tg.stopped)
        for data, expected in ((b"not an image", "nahi chalegi"), (b"\x89PNG\r\n" + b"0" * 400_000, "Upload ho gaya")):
            form = FormData({"csrf": self.csrf})
            form.add_field("hero", data, filename="a.png")
            self.assertIn(expected, await (await self.client.post("/media", data=form)).text())
        self.assertEqual((await self.client.get("/media/hero")).content_type, "image/png")
        _, body = await self.post("/telegram/logout")
        self.assertIsNone(self.db.get_secret("session"))

    async def test_strangers_get_nothing(self):
        self.assertEqual((await self.client.get("/live")).status, 401)
        self.assertEqual((await self.client.get("/logs")).status, 401)
        self.assertEqual((await self.client.post("/media", data=b"x" * 300_000)).status, 413)
        self.assertEqual((await self.client.get("/static/bg.mp4")).status, 200)


class FakeMessage:
    def __init__(self, text, user_id=7, private=False):
        self.text = text
        self.command = [part.lstrip("/") if i == 0 else part for i, part in enumerate(text.split())]
        self.from_user = SimpleNamespace(id=user_id, first_name="Rajan")
        self.sender_chat = None
        kind = enums.ChatType.PRIVATE if private else enums.ChatType.SUPERGROUP
        self.chat = SimpleNamespace(id=user_id if private else -100, type=kind, title="Group")
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append(text)
        replies = self.replies

        class Status:
            async def edit_text(self, text, **kwargs):
                replies.append(text)

            async def delete(self):
                pass

        return Status()


class FakeYouTube:
    async def fetch(self, query):
        return Track(query[:11], query, 200, f"{query}.m4a", channel="Ch", views=1234)

    def trim_cache(self, keep):
        pass


class BotCommandTest(unittest.IsolatedAsyncioTestCase):
    """The /play workflow and every command, from a Telegram message to the voice chat backend."""

    async def asyncSetUp(self):
        self.folder = tempfile.TemporaryDirectory()
        db = DB(Path(self.folder.name) / "m.db", "token")
        self.tg = tg_module.Telegram(db, FakeYouTube(), "token", 7, Path(self.folder.name))
        self.backend = FakeBackend()
        self.tg.player = Player(self.backend)
        self.tg.player.on_play = self.tg._count_play
        self.tg.groups = {-100: "Group"}
        self.photos = []

        async def send_photo(chat_id, url, caption, **kwargs):
            self.photos.append((chat_id, caption))

        async def invoke(query):
            pass

        self.tg.bot = SimpleNamespace(send_photo=send_photo, invoke=invoke)

    async def asyncTearDown(self):
        self.folder.cleanup()

    async def say(self, text, **kwargs):
        message = FakeMessage(text, **kwargs)
        handler = self.tg.on_play if text.startswith("/play") else self.tg.on_command
        await handler(None, message)
        return message.replies[-1] if message.replies else ""

    async def test_play_workflow_and_commands(self):
        await self.say("/play Teri Meri Kahaani")
        self.assertEqual(self.backend.calls[-1], ("play", "Teri Meri Kahaani.m4a"))
        self.assertIn("Ab baj raha hai", self.photos[-1][1])
        self.assertIn("1,234 views", self.photos[-1][1])
        await self.say("/play second")
        self.assertIn("Queue mein #1", self.photos[-1][1])
        self.assertIn("second", await self.say("/queue"))
        self.assertIn("Pause", await self.say("/pause"))
        self.assertIn("Resume", await self.say("/resume"))
        self.assertIn("Volume 60", await self.say("/volume 60"))
        self.assertEqual(self.backend.calls[-1], ("volume", 60))
        self.assertIn("200 ke beech", await self.say("/volume 500"))
        self.assertIn("repeat", await self.say("/loop one"))
        await self.tg.player.next(-100, ended=True)  # loop one: the same song again
        self.assertEqual(self.tg.player.queues[-100][0].title, "Teri Meri Kahaani")
        self.assertIn(("volume", 60), self.backend.calls[-2:])  # volume survives the next song
        self.assertIn("mix", await self.say("/shuffle"))
        await self.say("/loop all")
        await self.say("/skip")
        self.assertEqual([t.title for t in self.tg.player.queues[-100]], ["second", "Teri Meri Kahaani"])
        self.assertIn("Pong", await self.say("/ping", private=True))
        self.assertIn("Songs played: 3", await self.say("/stats"))
        self.assertIn("Band", await self.say("/stop"))
        self.assertEqual(self.backend.calls[-1], ("leave",))

    async def test_only_the_owner_unless_opened(self):
        self.assertIn("personal bot", await self.say("/play song", user_id=99))
        self.assertEqual(self.backend.calls, [])
        self.tg.db.set("members", "1")
        await self.say("/play song", user_id=99)
        self.assertEqual(self.backend.calls[-1][0], "play")
        self.assertIn("personal bot", await self.say("/stop", user_id=99, private=True))

    async def test_private_chat_plays_in_the_selected_group(self):
        self.assertIn("group chuno", await self.say("/play song", private=True))
        self.tg.db.set("default_chat", "-100")
        await self.say("/play song", private=True)
        self.assertIn(-100, self.tg.player.queues)

    async def test_dropped_call_is_rejoined(self):
        await self.say("/play song")

        class Calls:
            @property
            async def calls(self):
                return {}

        async def invoke(query):
            pass

        self.tg.calls, self.tg.user = Calls(), SimpleNamespace(invoke=invoke)
        await self.tg.check()
        self.assertEqual([c[0] for c in self.backend.calls], ["play", "play"])


if __name__ == "__main__":
    unittest.main()

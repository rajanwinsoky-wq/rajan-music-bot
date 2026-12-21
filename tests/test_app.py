"""Website, login flow, queue and storage, with Telegram faked. Run: python -m unittest discover tests"""
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from pyrogram import errors, types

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


class StandbyTest(unittest.TestCase):
    def test_reply(self):
        self.assertIn("assistant account", tg_module.standby_reply(7, 7))
        self.assertIn("ID: 8", tg_module.standby_reply(8, 7))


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
        self.tg._standby_start = lambda: None
        self.sent = []

        async def send(text):
            self.sent.append(text)

        self.panel = Panel(self.tg, "token", 7, send)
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
        _, body = await self.post("/telegram/logout")
        self.assertIsNone(self.db.get_secret("session"))


if __name__ == "__main__":
    unittest.main()

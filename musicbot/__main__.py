import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

from aiohttp import web

from .db import DB
from .logs import LogBuffer
from .telegram import Telegram
from .web import Panel
from .youtube import YouTube


async def main() -> None:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO, stream=sys.stdout)
    logs = LogBuffer()
    logging.getLogger().addHandler(logs)
    logging.getLogger("pyrogram").setLevel(logging.WARNING)
    log = logging.getLogger("musicbot")

    token = os.getenv("BOT_TOKEN", "").strip()
    owner = os.getenv("OWNER_ID", "").strip()
    volume = os.getenv("DATA_DIR") or os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    data_dir = Path(volume or "data").resolve()
    if os.getenv("RAILWAY_ENVIRONMENT_ID") and not volume:
        log.warning("No volume attached: the database will be lost on the next deploy")

    telegram = db = None
    if token and owner.isdigit():
        db = DB(data_dir / "music.db", token)
        youtube = YouTube(data_dir / "downloads", lambda: db.get_secret("cookies"))
        telegram = Telegram(db, youtube, token, int(owner), data_dir)
    else:
        log.warning("BOT_TOKEN and OWNER_ID are not set")

    runner = web.AppRunner(Panel(telegram, token, int(owner) if owner.isdigit() else 0,
                                  logs=logs, media=data_dir / "media").app(), access_log=None)
    await runner.setup()
    port = int(os.getenv("PORT", "8080"))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("website on port %s", port)

    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    if telegram:
        if not telegram.stopped:
            await telegram.start()
        telegram.watch()
    await stop.wait()
    if telegram:
        telegram.watcher.cancel()
        await telegram.stop()
    await runner.cleanup()


asyncio.run(main())

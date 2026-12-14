"""SnehCache client: play cached songs straight from B2, upload new ones in the background.
Every error is swallowed, so the bot keeps working normally if SnehCache is down or not configured."""

import asyncio
import os

import aiohttp

from ArtistMusic import config, logger

_skip: set = set()      # (video_id, video) whose cached copy the player rejected
_tasks: set = set()     # keeps background uploads alive


def _enabled() -> bool:
    return bool(config.SNEH_BACKEND_URL and config.SNEH_BACKEND_KEY)


async def _call(path: str, params: dict) -> dict:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
        async with session.get(
            f"{config.SNEH_BACKEND_URL}{path}",
            params=params,
            headers={"X-SnehCache-Key": config.SNEH_BACKEND_KEY},
        ) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            return await response.json()


def _params(video_id: str, video: bool) -> dict:
    return {"id": video_id, "type": "video" if video else "audio", "q": str(config.VIDEO_MAX_HEIGHT)}


async def lookup(video_id: str, video: bool = False):
    """Stream URL when the song is cached, else None."""
    if not _enabled() or (video_id, video) in _skip:
        return None
    try:
        data = await _call("/check", _params(video_id, video))
        if data.get("hit"):
            logger.info(f"⚡ [SnehCache HIT] {video_id} ({'video' if video else 'audio'})")
            return data["url"]
    except Exception as e:
        logger.warning(f"SnehCache check failed for {video_id}: {type(e).__name__}")
    return None


def mark_bad(video_id: str, video: bool = False) -> None:
    _skip.add((video_id, video))
    if not video:
        _skip.add((video_id, True))     # /play may have been served the cached video


def _extension(path: str, video: bool) -> str:
    with open(path, "rb") as f:
        head = f.read(12)
    if head[4:8] == b"ftyp":
        return "mp4" if video else "m4a"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "webm"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:3] == b"ID3":
        return "mp3"
    return "mp4" if video else "m4a"


async def _upload(video_id: str, path: str, video: bool) -> None:
    try:
        size = os.path.getsize(path)
        params = _params(video_id, video)
        params.update(size=str(size), ext=_extension(path, video))
        if (video_id, video) in _skip:
            params["force"] = "1"      # overwrite the broken copy
        data = await _call("/upload", params)
        if not data.get("url"):
            return
        with open(path, "rb") as f:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
                async with session.put(data["url"], data=f, headers={"Content-Length": str(size)}) as response:
                    if response.status != 200:
                        raise RuntimeError(f"B2 HTTP {response.status}")
        _skip.discard((video_id, video))
        logger.info(f"💾 [SnehCache] saved {video_id}")
    except Exception as e:
        logger.warning(f"SnehCache upload failed for {video_id}: {e if isinstance(e, RuntimeError) else type(e).__name__}")


def store(video_id: str, path: str, video: bool = False) -> None:
    """Fire-and-forget upload; never delays playback."""
    if not _enabled():
        return
    task = asyncio.create_task(_upload(video_id, path, video))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)

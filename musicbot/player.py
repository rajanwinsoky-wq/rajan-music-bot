"""Per-chat queue on top of a voice chat backend."""
import asyncio
import logging
from collections import defaultdict

from .youtube import Track

log = logging.getLogger("musicbot")
QUEUE_LIMIT = 30


class PlayerError(Exception):
    pass


class Player:
    def __init__(self, backend):
        self.backend = backend  # play(chat_id, path), pause(chat_id), resume(chat_id), leave(chat_id)
        self.queues: dict[int, list[Track]] = {}  # first item is the one playing
        self.paused: set[int] = set()
        self.locks = defaultdict(asyncio.Lock)
        self.on_start = None  # async callback(chat_id, track) when the next queued song starts

    async def add(self, chat_id: int, track: Track) -> int:
        """Queue a downloaded track. Returns its position; 0 means it started now."""
        async with self.locks[chat_id]:
            queue = self.queues.get(chat_id, [])
            if len(queue) >= QUEUE_LIMIT:
                raise PlayerError("Queue full hai.")
            if not queue:
                await self.backend.play(chat_id, track.path)
                self.queues[chat_id] = [track]
                self.paused.discard(chat_id)
                return 0
            queue.append(track)
            return len(queue) - 1

    async def next(self, chat_id: int) -> Track | None:
        """Drop the current song and start the next one. Leaves the call when the queue ends."""
        async with self.locks[chat_id]:
            queue = self.queues.get(chat_id)
            if not queue:
                raise PlayerError("Abhi kuch nahi baj raha.")
            queue.pop(0)
            self.paused.discard(chat_id)
            while queue:
                try:
                    await self.backend.play(chat_id, queue[0].path)
                    break
                except Exception:
                    log.exception("could not play %s", queue[0].id)
                    queue.pop(0)
            if not queue:
                await self._leave(chat_id)
                return None
            track = queue[0]
        if self.on_start:
            await self.on_start(chat_id, track)
        return track

    async def pause(self, chat_id: int) -> None:
        self._require(chat_id)
        await self.backend.pause(chat_id)
        self.paused.add(chat_id)

    async def resume(self, chat_id: int) -> None:
        self._require(chat_id)
        await self.backend.resume(chat_id)
        self.paused.discard(chat_id)

    async def stop(self, chat_id: int) -> None:
        self._require(chat_id)
        async with self.locks[chat_id]:
            await self._leave(chat_id)

    def forget(self, chat_id: int) -> None:
        """The voice chat ended on Telegram's side."""
        self.queues.pop(chat_id, None)
        self.paused.discard(chat_id)

    def files(self) -> set[str]:
        return {t.path for q in self.queues.values() for t in q}

    def _require(self, chat_id: int) -> None:
        if not self.queues.get(chat_id):
            raise PlayerError("Abhi kuch nahi baj raha.")

    async def _leave(self, chat_id: int) -> None:
        self.forget(chat_id)
        try:
            await self.backend.leave(chat_id)
        except Exception as error:
            log.info("leave %s: %s", chat_id, error)

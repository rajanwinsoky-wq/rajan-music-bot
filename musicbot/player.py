"""Per-chat queue on top of a voice chat backend."""
import asyncio
import logging
import random
from collections import defaultdict

from .youtube import Track

log = logging.getLogger("musicbot")
QUEUE_LIMIT = 30
LOOP_MODES = ("off", "one", "all")
MAX_VOLUME = 200


class PlayerError(Exception):
    pass


class Player:
    def __init__(self, backend):
        self.backend = backend  # play, pause, resume, leave, volume
        self.queues: dict[int, list[Track]] = {}  # first item is the one playing
        self.paused: set[int] = set()
        self.loops: dict[int, str] = {}
        self.volumes: dict[int, int] = {}  # kept when playback stops
        self.locks = defaultdict(asyncio.Lock)
        self.on_play = None  # callback() every time a song starts, for stats
        self.on_start = None  # async callback(chat_id, track) when the next queued song starts

    async def add(self, chat_id: int, track: Track) -> int:
        """Queue a downloaded track. Returns its position; 0 means it started now."""
        async with self.locks[chat_id]:
            queue = self.queues.get(chat_id, [])
            if len(queue) >= QUEUE_LIMIT:
                raise PlayerError("Queue full hai.")
            if not queue:
                await self._start(chat_id, track)
                self.queues[chat_id] = [track]
                self.paused.discard(chat_id)
                return 0
            queue.append(track)
            return len(queue) - 1

    async def next(self, chat_id: int, ended: bool = False) -> Track | None:
        """Start the next song; leaves the call when the queue ends.

        ended=True means the song finished by itself, so "loop one" repeats it. A skip moves on.
        """
        async with self.locks[chat_id]:
            queue = self.queues.get(chat_id)
            if not queue:
                raise PlayerError("Abhi kuch nahi baj raha.")
            loop = self.loops.get(chat_id, "off")
            if not (ended and loop == "one"):
                done = queue.pop(0)
                if loop == "all":
                    queue.append(done)
            self.paused.discard(chat_id)
            while queue:
                try:
                    await self._start(chat_id, queue[0])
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

    async def replay(self, chat_id: int) -> None:
        """Rejoin after the call connection dropped. Gives up (and clears) if it can't."""
        async with self.locks[chat_id]:
            queue = self.queues.get(chat_id)
            if not queue:
                return
            try:
                await self._start(chat_id, queue[0])
                self.paused.discard(chat_id)
            except Exception:
                log.exception("could not rejoin voice chat %s", chat_id)
                self.forget(chat_id)

    def shuffle(self, chat_id: int) -> int:
        """Shuffle the waiting songs, not the one playing. Returns how many."""
        self._require(chat_id)
        queue = self.queues[chat_id]
        rest = queue[1:]
        random.shuffle(rest)
        queue[1:] = rest
        return len(rest)

    def set_loop(self, chat_id: int, mode: str = "") -> str:
        """Set a loop mode, or move to the next one when mode is empty."""
        self._require(chat_id)
        mode = mode or LOOP_MODES[(LOOP_MODES.index(self.loops.get(chat_id, "off")) + 1) % len(LOOP_MODES)]
        if mode not in LOOP_MODES:
            raise PlayerError("Loop: off, one ya all.")
        self.loops[chat_id] = mode
        return mode

    async def set_volume(self, chat_id: int, volume: int) -> None:
        self._require(chat_id)
        if not 1 <= volume <= MAX_VOLUME:
            raise PlayerError(f"Volume 1 se {MAX_VOLUME} ke beech do.")
        await self.backend.volume(chat_id, volume)
        self.volumes[chat_id] = volume

    async def _start(self, chat_id: int, track: Track) -> None:
        await self.backend.play(chat_id, track.path)
        if self.volumes.get(chat_id, 100) != 100:
            try:
                await self.backend.volume(chat_id, self.volumes[chat_id])
            except Exception as error:
                log.warning("could not set volume in %s: %s", chat_id, error)
        if self.on_play:
            self.on_play()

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
        self.loops.pop(chat_id, None)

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

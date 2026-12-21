"""YouTube search and audio download with yt-dlp. No API keys."""
import asyncio
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yt_dlp

MAX_SECONDS = 60 * 60
CACHE_BYTES = 500 * 1024 * 1024
# android_vr and web_embedded work from server IPs without cookies more often than the defaults
CLIENTS = ["android_vr", "web_embedded", "web_music", "default"]
URL_RE = re.compile(r"^https?://((www|m|music)\.)?(youtube\.com|youtu\.be)/", re.I)


class YouTubeError(Exception):
    pass


@dataclass
class Track:
    id: str
    title: str
    seconds: int
    path: str = ""
    requester: str = ""
    requester_id: int = 0
    channel: str = ""
    views: int = 0

    @property
    def thumbnail(self) -> str:
        return f"https://i.ytimg.com/vi/{self.id}/hqdefault.jpg"

    @property
    def url(self) -> str:
        return f"https://youtu.be/{self.id}"

    @property
    def duration(self) -> str:
        return f"{self.seconds // 60}:{self.seconds % 60:02d}"


class YouTube:
    def __init__(self, folder: Path, cookies=lambda: None):
        self.folder = folder
        self.cookies = cookies  # returns cookies.txt content or None
        folder.mkdir(parents=True, exist_ok=True)

    def _run(self, target: str, download: bool, **extra) -> dict:
        options = {
            "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True, "socket_timeout": 20,
            "extractor_args": {"youtube": {"player_client": CLIENTS}},
            "js_runtimes": {name: {} for name in ("deno", "node") if shutil.which(name)},
            **extra,
        }
        cookie_file = None
        try:
            content = self.cookies()
            if content:
                fd, cookie_file = tempfile.mkstemp(suffix=".txt")
                os.write(fd, content.encode())
                os.close(fd)
                options["cookiefile"] = cookie_file
            with yt_dlp.YoutubeDL(options) as ydl:
                return ydl.extract_info(target, download=download)
        except Exception as error:
            text = str(error)
            if "not a bot" in text:
                raise YouTubeError("YouTube ne is server ko block kiya hai. Website par cookies.txt add karo.") from None
            raise YouTubeError(f"YouTube error: {text.removeprefix('ERROR: ')[:200]}") from None
        finally:
            if cookie_file:
                os.unlink(cookie_file)

    def _search(self, query: str) -> Track:
        query = query.strip()
        is_url = bool(URL_RE.match(query))
        info = self._run(query if is_url else f"ytsearch5:{query}", False, extract_flat="in_playlist")
        entries = info["entries"] if "entries" in info else [info]
        for item in entries:
            seconds = int(item.get("duration") or 0)
            if 0 < seconds <= MAX_SECONDS:
                return Track(item["id"], item.get("title") or item["id"], seconds,
                             channel=item.get("channel") or item.get("uploader") or "",
                             views=int(item.get("view_count") or 0))
        raise YouTubeError("Gaana nahi mila (live streams aur 1 ghante se lambe videos nahi chalte).")

    def _download(self, track: Track) -> Track:
        found = [p for p in self.folder.glob(f"{track.id}.*") if p.suffix not in (".part", ".ytdl")]
        if not found:
            self._run(
                f"https://www.youtube.com/watch?v={track.id}", True,
                format="bestaudio/worst[acodec!=none]/best", outtmpl=str(self.folder / "%(id)s.%(ext)s"),
            )
            found = [p for p in self.folder.glob(f"{track.id}.*") if p.suffix not in (".part", ".ytdl")]
        if not found:
            raise YouTubeError("Download fail ho gaya.")
        track.path = str(found[0])
        return track

    async def fetch(self, query: str) -> Track:
        track = await asyncio.to_thread(self._search, query)
        return await asyncio.to_thread(self._download, track)

    def trim_cache(self, keep: set[str]) -> None:
        files = sorted(self.folder.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
        total = 0
        for file in files:
            total += file.stat().st_size
            if total > CACHE_BYTES and str(file) not in keep:
                file.unlink(missing_ok=True)

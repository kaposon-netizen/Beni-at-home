"""Private household events and verified five-second preview excerpts."""
import asyncio
from bisect import bisect_left
from collections import deque
from contextlib import suppress
import json
import shutil
import sqlite3
import time
import uuid

import aiohttp

from brain import scene_signal, vision_thumbnail
from scene import ACTIVITIES


CLIP_SECONDS = 5
CLIP_FPS = 8
FRAME_COUNT = CLIP_SECONDS * CLIP_FPS
LOG_MEDIA = ("photo.jpg", "thumb.jpg", "clip.mp4")
MAX_LOG_BYTES = 16 * 1024 * 1024
MAX_PENDING_CLIPS = 4


def clip_window(stamp, frames):
    """Sample a real five-second window without bridging a stopped feed."""
    images = dict(frames)
    times = sorted(images)
    if len(times) < 12:
        return ()
    for offset in (3, CLIP_SECONDS - 1 / CLIP_FPS, 1.25, 0):
        start = stamp - offset
        selected = []
        for index in range(FRAME_COUNT):
            target = start + index / CLIP_FPS
            at = bisect_left(times, target)
            nearest = min(times[max(0, at - 1):at + 1], key=lambda value: abs(value - target))
            if abs(nearest - target) > .30:
                break
            selected.append(nearest)
        if (len(selected) == FRAME_COUNT and len(set(selected)) >= 12
                and selected[-1] - selected[0] >= CLIP_SECONDS - .25):
            return tuple((value, images[value]) for value in selected)
    return ()


async def run_media(executable, *args):
    import shutil
    binary = shutil.which(executable) or ("/opt/homebrew/bin/" + executable)
    process = await asyncio.create_subprocess_exec(
        binary, *map(str, args),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(15):
            output, _ = await process.communicate()
        if process.returncode:
            raise ValueError("日志短片处理失败")
        return output.strip()
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()


async def trim_archive(source, target):
    probe = await run_media("ffprobe", "-v", "error", "-show_entries",
                            "stream=duration", "-select_streams", "v:0", "-of", "json", source)
    streams = json.loads(probe).get("streams", [])
    duration = float(streams[0].get("duration", 0)) if streams else 0
    if not CLIP_SECONDS <= duration < float("inf"):
        return False
    await run_media("ffmpeg", "-v", "error", "-y", "-ss", max(0, (duration - CLIP_SECONDS) / 2),
                    "-i", source, "-map", "0:v:0", "-an", "-vf", f"fps={CLIP_FPS}", "-frames:v", FRAME_COUNT,
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-movflags", "+faststart", target)
    probe = await run_media("ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                            "-show_entries", "stream=nb_read_frames", "-of", "json", target)
    streams = json.loads(probe).get("streams", [])
    return bool(streams and streams[0].get("nb_read_frames") == str(FRAME_COUNT))


class FamilyJournal:
    def __init__(self, hub):
        self.hub = hub
        self.root = hub.root / "journal"
        self.frames = deque()
        self.bytes = 0
        self.until = 0.
        self.connection = None
        self.started_at = 0.
        self.next_review = 0.
        self.baseline = None
        self.risks = {}
        self.jobs = {}
        self.clip_waiters = {}
        self.buffer_generation = 0
        self.worker = None
        self.error = ""

    def live(self, now):
        return self.until > now or self.hub.director_until > now or self.hub.guardian.active

    @property
    def clip_pending(self):
        return bool(self.clip_waiters)

    def media_pending(self, entry_id):
        return entry_id in self.jobs or entry_id in self.clip_waiters

    def status(self):
        now = time.monotonic()
        return {"observing": self.until > now, "automatic": self.hub.director_until > now,
                "receiving": bool(self.frames and 0 <= now - self.frames[-1][0] < 2),
                "error": self.error}

    def start(self, connection=None):
        now = time.monotonic()
        self.until = now + 15 * 60
        self.connection = connection
        self.started_at = now
        self.next_review = 0.
        self.error = ""
        self.reset()

    def stop_observation(self):
        self.until = 0.
        self.connection = None
        if not self.live(time.monotonic()) and not self.clip_pending:
            self.reset()

    async def check_observation_preview(self):
        connection = self.connection
        if connection is None:
            return True
        until = self.until
        state = await self.hub.bridge("state")
        if (connection, until) != (self.connection, self.until):
            return False
        if (state.get("connection") == connection and state.get("connected") and state.get("preview")
                and not state.get("preview_pending") and state.get("preview_reason") != "voice"):
            return True
        self.stop_observation()
        self.error = "日志观察已结束，请确认控制台预览后重新开始"
        return False

    def reset(self):
        self.buffer_generation += 1
        self.frames.clear()
        self.bytes = 0
        self.baseline = None
        self.risks.clear()

    def push(self, stamp, jpeg):
        if len(jpeg) > MAX_LOG_BYTES or not (self.live(stamp) or self.clip_pending):
            return
        if self.frames and stamp - self.frames[-1][0] > 2:
            self.reset()
        self.frames.append((stamp, jpeg))
        self.bytes += len(jpeg)
        while stamp - self.frames[0][0] > 9 or self.bytes > MAX_LOG_BYTES:
            self.bytes -= len(self.frames.popleft()[1])

    def enqueue(self, entry_id, frames=(), *, archived_video=False, album=False):
        if self.media_pending(entry_id):
            return
        if frames and self.clip_slots() >= MAX_PENDING_CLIPS:
            frames = ()
        self.jobs[entry_id] = (frames, archived_video, album)
        if self.worker is None or self.worker.done():
            self.worker = self.hub.spawn(self.save_media())

    def clip_slots(self):
        return len(self.clip_waiters) + sum(bool(job[0]) for job in self.jobs.values())

    async def complete_guard_clip(self, entry_id, stamp, connection, initial_frames, generation):
        frames = ()
        deadline = stamp + CLIP_SECONDS + .3
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                while generation == self.buffer_generation:
                    candidate = clip_window(stamp, (*initial_frames, *self.frames))
                    if candidate:
                        state = await self.hub.bridge("state")
                        if (generation == self.buffer_generation and state.get("connection") == connection
                                and state.get("connected") and state.get("preview") and not state.get("preview_pending")):
                            frames = candidate
                        break
                    await asyncio.sleep(.12)
        except (aiohttp.ClientError, OSError, RuntimeError, TimeoutError, ValueError):
            pass
        finally:
            waiting = self.clip_waiters.pop(entry_id, None)
        if waiting is not None:
            self.enqueue(entry_id, frames)

    async def cancel_guard_clips(self):
        waiting = list(self.clip_waiters.items())
        self.clip_waiters.clear()
        for entry_id, task in waiting:
            task.cancel()
            self.hub.store.set_log_clip(entry_id, "unavailable")
        await asyncio.gather(*(task for _, task in waiting), return_exceptions=True)

    async def save_media(self):
        while self.jobs:
            entry_id = next(iter(self.jobs))
            frames, archived_video, album = self.jobs[entry_id]
            folder = self.root / entry_id
            temporary = folder / "staged.mp4"
            clip = folder / "clip.mp4"
            ready = clip.is_file()
            try:
                if not album and (folder / "photo.jpg").is_file():
                    with suppress(OSError, RuntimeError, TimeoutError):
                        thumbnail = await vision_thumbnail((folder / "photo.jpg").read_bytes(), 240)
                        (folder / "thumb.jpg").write_bytes(thumbnail)
                if not ready and (frames or archived_video):
                    if not self.hub.store.db.execute("SELECT 1 FROM family_log WHERE id=?", (entry_id,)).fetchone():
                        continue
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                    if frames:
                        with suppress(OSError, TimeoutError):
                            ready = await self.hub.encode_preview_clip(temporary, frames, fixed_fps=CLIP_FPS)
                    if not ready and archived_video:
                        source = self.hub.root / "moments" / entry_id / "clip.mp4"
                        ready = await trim_archive(source, temporary)
                    if ready:
                        temporary.replace(clip)
                if not album and (folder / "photo.jpg").is_file():
                    await self.hub.records.identify(entry_id, folder / "photo.jpg")
            except (OSError, RuntimeError, ValueError, TimeoutError):
                ready = clip.is_file()
            finally:
                temporary.unlink(missing_ok=True)
                self.jobs.pop(entry_id, None)
            self.hub.store.set_log_clip(entry_id, "ready" if ready else "unavailable")

    def display(self, row, *, retry=False):
        entry_id = row["id"]
        album = row["kind"] == "album"
        clip_status = row["clip_status"]
        archived_video = "clip.mp4" in row["album_files"]
        if retry and album and archived_video and clip_status == "unavailable":
            self.hub.store.set_log_clip(entry_id, "pending")
            clip_status = "pending"
        if clip_status == "pending":
            if album:
                self.enqueue(entry_id, archived_video=archived_video, album=True)
            elif not self.media_pending(entry_id):
                self.enqueue(entry_id)
        folder = self.root / entry_id
        if album:
            moment = self.hub.records.display({"id": entry_id, "record": row["album_record"], "files": row["album_files"]})
            record = {"title": row["album_title"], "theme": row["album_reason"], **(moment["record"] or {})}
            status, image, thumb = (moment[key] for key in ("summary_status", "image", "thumbnail"))
        else:
            record = row["details"]
            status = "ready"
            image = "photo.jpg" if (folder / "photo.jpg").is_file() else None
            thumb = "thumb.jpg" if (folder / "thumb.jpg").is_file() else None
        return {"id": entry_id, "kind": row["kind"], "created": row["created"], "record": record,
                "summary_status": status, "image": image, "thumbnail": thumb, "members": row["members"],
                "clip_status": clip_status, "clip": "clip.mp4" if (folder / "clip.mp4").is_file() else None}

    def observe(self, frame, result, frames=None):
        stamp, jpeg = frame
        warning = result.get("warning")
        room = result.get("room")
        if room in ("不确定", "其他室内"):
            room = None
        objects = result.get("objects", [])
        activity = result.get("activity")
        people = result.get("people")
        count = result.get("people_count", 0 if people is False else None)
        confident = result.get("confidence", 0) >= .75
        if not confident and not warning:
            return
        if warning and stamp - self.risks.get(warning["code"], -float("inf")) < 25:
            warning = None
        old = self.baseline or (None, None, None, None, set())
        changes = []
        current_objects = set(objects)
        if confident:
            if room and old[0] != room:
                changes.append("房间")
            if (people and old[1] is not True) or (people is False and old[1] is True) or (
                    type(count) is int and count > 0 and old[2] != count):
                changes.append("人物")
            if activity in ACTIVITIES and activity != "unknown" and old[3] != activity:
                changes.append("活动")
            if current_objects - old[4]:
                changes.append("物体")
            # Preserve a known room or count through temporarily obscured views.
            self.baseline = (room or old[0], old[1] if people is None else people,
                             old[2] if count is None else count,
                             None if people is False else activity or old[3], current_objects or old[4])
        if not (changes or warning):
            return
        details = {"title": warning["title"] if warning else result.get("title") or "家庭观察",
                   "changes": changes, "warning": warning}
        if confident:
            details.update(room=room, people_count=count, people_present=people, objects=objects,
                           positions=result.get("positions", []), relations=result.get("relations", []),
                           activity=ACTIVITIES.get(activity, ""),
                           theme=result.get("theme") or result.get("composition") or result.get("reason", ""))
        if self.archive(frame, details, "risk" if warning else "observation", frames) and warning:
            self.risks[warning["code"]] = stamp

    def archive(self, frame, details, kind, frames=None, *, connection=None):
        stamp, jpeg = frame
        entry_id = uuid.uuid4().hex
        folder = self.root / entry_id
        try:
            folder.mkdir(mode=0o700, parents=True)
            (folder / "photo.jpg").write_bytes(jpeg)
            self.hub.store.add_log_entry(entry_id, self.hub.capture_timestamp(stamp), kind, details)
        except (OSError, sqlite3.Error):
            shutil.rmtree(folder, ignore_errors=True)
            self.error = "日志暂时无法写入本机"
            return
        self.error = ""
        window = self.frames if frames is None else frames
        clip = clip_window(stamp, window)
        if (connection is not None and not clip and 0 <= time.monotonic() - stamp < CLIP_SECONDS
                and self.clip_slots() < MAX_PENDING_CLIPS):
            task = self.hub.spawn(self.complete_guard_clip(
                entry_id, stamp, connection, tuple(window), self.buffer_generation))
            self.clip_waiters[entry_id] = task
        else:
            self.enqueue(entry_id, clip)
        return entry_id

    def review_enabled(self, now):
        return ((self.until > now or self.hub.director_until > now)
                and not (self.hub.guardian.active and self.hub.guardian.phase in ("locating", "checking"))
                and not self.hub.hunt.busy and not self.hub.scene_query_active)

    async def monitor(self):
        while True:
            await asyncio.sleep(.5)
            now = time.monotonic()
            if self.until and (now >= self.until or now - max(self.started_at, self.hub.frame_at) > 9):
                self.stop_observation()
            live = self.live(now)
            if not (live or self.clip_pending) or (self.frames and now - self.frames[-1][0] > 2):
                self.reset()
                continue
            if (not self.review_enabled(now) or now < self.next_review or not self.frames or now - self.frames[-1][0] > .8
                    or self.hub.auto.scene_task or self.hub.auto.context_task or self.hub.scene_query_active
                    or getattr(self.hub, "voice_turn_active", lambda: False)()
                    or not hasattr(self.hub.brain, "lock") or getattr(self.hub.brain, "busy", self.hub.brain.lock.locked())):
                continue
            frame = self.frames[-1]
            if frame[0] - self.frames[0][0] < CLIP_SECONDS - .15:
                continue
            pinned = tuple(self.frames)
            earlier = min(pinned, key=lambda item: abs(item[0] - frame[0] + .8))
            self.next_review = now + 7
            session = (self.until, self.hub.director_until, self.buffer_generation)
            try:
                if not await self.check_observation_preview():
                    continue
                async with asyncio.timeout(12):
                    signal = await scene_signal(frame[1])
                    result = await self.hub.brain.scene(frame[1], signal, earlier=earlier[1])
                if (await self.check_observation_preview()
                        and session == (self.until, self.hub.director_until, self.buffer_generation)
                        and self.review_enabled(time.monotonic())):
                    self.error = ""
                    self.observe(frame, result, pinned)
            except (OSError, RuntimeError, ValueError, TimeoutError, aiohttp.ClientError, sqlite3.Error):
                self.error = "本机画面分析暂时不可用"

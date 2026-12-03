"""Hand a recognized wake request to the native browser SDK client."""

import asyncio
from dataclasses import dataclass, field
import secrets
import sys

CLAIM_SECONDS = 2


@dataclass
class WakeAttempt:
    result: asyncio.Future
    ticket: str = ""
    attached: asyncio.Event = field(default_factory=asyncio.Event)
    claim_until: float = 0
    observer: object = None


class VoiceConnect:
    def __init__(self):
        self.pending = None
        self.available = asyncio.Event()
        self.watchers = 0
        self.closing = False

    async def request(self, observer, *, port):
        if observer and not observer.closing:
            if observer.power_only:
                raise ValueError("Beni 正在查电量，查完后可以再唤醒我。")
            if observer.session_id:
                return {"connected": True, "opened": False}
        if self.pending:
            return await self.wait(self.pending)
        attempt = self.pending = WakeAttempt(asyncio.get_running_loop().create_future())
        if observer and not observer.closing:
            self.attach(observer)
        self.available.set()
        browser = None
        try:
            if not attempt.observer and sys.platform == "darwin":
                browser = asyncio.create_task(self.open_browser(attempt, port, bool(self.watchers)))
            return await self.wait(attempt)
        finally:
            if self.pending is attempt:
                self.pending = None
            if browser:
                browser.cancel()
                await asyncio.gather(browser, return_exceptions=True)

    async def open_browser(self, attempt, port, wait_for_watcher):
        if wait_for_watcher:
            try:
                await asyncio.wait_for(attempt.attached.wait(), CLAIM_SECONDS + .5)
                return
            except TimeoutError:
                pass
        if self.pending is not attempt or attempt.observer or self.closing:
            return
        browser = await asyncio.create_subprocess_exec(
            "/usr/bin/open", f"http://127.0.0.1:{port}/",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await browser.wait()

    async def wait(self, attempt):
        try:
            await asyncio.wait_for(attempt.attached.wait(), 7)
        except TimeoutError:
            raise ValueError("Mac 的浏览器控制台没有响应这次唤醒。") from None
        try:
            connected = await asyncio.wait_for(asyncio.shield(attempt.result), 26)
        except TimeoutError:
            connected = False
        if not connected:
            raise ValueError("这次 SDK 连接没有完成。")
        return {"connected": True, "opened": True}

    async def claim(self):
        self.watchers += 1
        try:
            clock = asyncio.get_running_loop().time
            async with asyncio.timeout(20):
                while not self.closing:
                    pending = self.pending
                    remaining = None
                    # A lost poll can replace its unused ticket. An attached observer is never retried.
                    if pending and not pending.observer:
                        now = clock()
                        remaining = pending.claim_until - now
                        if remaining <= 0:
                            pending.ticket = secrets.token_urlsafe(18)
                            pending.claim_until = now + CLAIM_SECONDS
                            return pending.ticket
                    self.available.clear()
                    try:
                        async with asyncio.timeout(remaining):
                            await self.available.wait()
                    except TimeoutError:
                        pass
        except TimeoutError:
            pass
        finally:
            self.watchers -= 1
        return None

    def accepts(self, ticket):
        attempt = self.pending
        return bool(attempt and not attempt.observer and ticket == attempt.ticket
                    and asyncio.get_running_loop().time() < attempt.claim_until)

    def attach(self, observer):
        if self.pending and not self.pending.observer and not observer.power_only:
            self.pending.observer = observer
            self.pending.attached.set()

    def finish(self, observer, connected):
        if self.pending and self.pending.observer is observer and not self.pending.result.done():
            self.pending.result.set_result(connected)

    def close(self):
        self.closing = True
        self.available.set()

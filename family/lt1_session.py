"""Own one Mac Bluetooth helper across family-service requests."""
import asyncio
import base64
from pathlib import Path


class LT1Session:
    def __init__(self):
        self.content_generation = 0
        self.cached_content = {}
        self.lock = asyncio.Lock()
        self.process = None
        self.lamp = None

    async def until(self, marker):
        while line := await self.process.stdout.readline():
            if line.strip() == marker:
                return
        raise ConnectionError("LT1 蓝牙连接已断开")

    async def close(self):
        self.cached_content.clear()
        proc, self.process = self.process, None
        self.lamp = None
        if proc is None or proc.returncode is not None:
            return
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 2)
        except TimeoutError:
            proc.kill()
            await proc.wait()

    async def connect(self, lamp):
        if self.process and self.process.returncode is None:
            if self.lamp != lamp:
                raise ValueError("请先断开当前 LT1")
            return
        self.cached_content.clear()
        helper = Path(__file__).resolve().parents[1] / "tools" / "godox_lt1.swift"
        self.process = await asyncio.create_subprocess_exec(
            "/usr/bin/swift", str(helper), lamp, "0", "--session",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        try:
            await asyncio.wait_for(self.until(b"READY"), 30)
            self.lamp = lamp
        except BaseException:
            await self.close()
            raise

    def text_slot(self, page):
        for slot, content in self.cached_content.items():
            if slot in (7, 8) and content == page:
                return slot
        for slot in (7, 8):
            if slot not in self.cached_content:
                return slot
        return next(slot for slot in self.cached_content if slot in (7, 8))

    async def submit(self, material, raw, *, page=None, symbol=None):
        line = str(material).encode()
        key = page if page is not None else symbol
        if key and self.cached_content.get(material) == key:
            key = None
        elif page is not None:
            line += b" text " + base64.b64encode(page.encode())
        elif symbol is not None:
            line += b" " + symbol.encode("ascii")
        if raw is not None:
            line += b" " + base64.b64encode(raw)
        try:
            self.process.stdin.write(line + b"\n")
            await self.process.stdin.drain()
            await asyncio.wait_for(self.until(b"Submitted material"), 20)
            if page or symbol:
                self.cached_content.pop(material, None)
                self.cached_content[material] = page or symbol
            elif raw is not None:
                self.cached_content.pop(material, None)
        except BaseException:
            await self.close()
            raise

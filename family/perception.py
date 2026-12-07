"""Fast local human/face rectangles, separate from the slower scene-language model."""
import asyncio
import json
from pathlib import Path
import struct
import time

ROOT=Path(__file__).resolve().parent


def empty_view(observations, captured_at):
    """Require a run of recent, successful detections with no body or face."""
    samples = [item for item in observations if captured_at - 2 <= item['captured_at'] <= captured_at]
    if len(samples) < 3 or samples[-1]['captured_at'] < captured_at - .35:
        return False
    if samples[-1]['captured_at'] - samples[0]['captured_at'] < .5:
        return False
    return all(not item.get('error') and item.get('boxes') == [] and item.get('faces') == []
               for item in samples)


class PeopleDetector:
    def __init__(self, *worker_args):
        self.process=None
        self.lock=asyncio.Lock()
        self.worker_args=worker_args

    async def request(self, *images, wait=False):
        if self.lock.locked() and not wait:
            return None  # Drop background work; explicit user commands may wait.
        async with self.lock:
            if not self.process or self.process.returncode is not None:
                self.process=await asyncio.create_subprocess_exec(str(ROOT/'bin/people'), *self.worker_args,
                    stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL)
            try:
                async with asyncio.timeout(2):
                    for jpeg in images:
                        self.process.stdin.write(struct.pack('!I',len(jpeg))+jpeg)
                    await self.process.stdin.drain()
                    line=await self.process.stdout.readline()
                value=json.loads(line)
                if not isinstance(value, dict) or value.get('error'):
                    raise ValueError('本机视觉分析失败')
                return value
            except (Exception, asyncio.CancelledError):
                await self.close()
                raise

    async def detect(self, jpeg, captured_at, *, wait=False):
        value = await self.request(jpeg, wait=wait)
        if value is None:
            return None
        if not isinstance(value.get('boxes'),list) or not isinstance(value.get('faces'),list):
            raise ValueError('人物检测结果格式错误')
        return {**value,'captured_at':captured_at,'latency_s':time.monotonic()-captured_at}

    async def close(self):
        if self.process and self.process.returncode is None:
            self.process.kill()
            await self.process.wait()
        self.process=None

"""Import a locally exported Beni recording without re-encoding its streams."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import tempfile

from aiohttp import web


MAX_ORIGINAL = 4 * 1024**3


async def run_media(tool, *args):
    binary = shutil.which(tool) or ("/opt/homebrew/bin/" + tool)
    process = await asyncio.create_subprocess_exec(
        binary, "-v", "error", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(process.communicate(), 300)
        if process.returncode:
            raise ValueError("无法读取这段录像，请选择完整导出的 MP4 或 MOV 文件")
        return out
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def import_original(request, hub):
    mid = request.match_info["mid"]
    row = hub.store.db.execute("SELECT files,source FROM moments WHERE id=?", (mid,)).fetchone()
    if not row or ("clip.mp4" not in json.loads(row["files"]) and row["source"] != "device_recorded"):
        raise web.HTTPNotFound()
    folder = hub.root / "moments" / mid
    target = folder / "original.mp4"
    if target.exists():
        raise ValueError("这条留念已经导入原片")
    if request.content_length and request.content_length > MAX_ORIGINAL:
        raise ValueError("单段原片超过 4 GiB")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        source, output = Path(tmp)/"input", Path(tmp)/"original.mp4"
        count = 0
        with source.open("wb") as stream:
            async for chunk in request.content.iter_chunked(256*1024):
                count += len(chunk)
                if count > MAX_ORIGINAL:
                    raise ValueError("单段原片超过 4 GiB")
                await asyncio.to_thread(stream.write, chunk)
        # Force the container and permit only local-file input. Never follow playlists.
        opts = ("-protocol_whitelist","file","-f","mov")
        meta = json.loads(await run_media("ffprobe", *opts, "-select_streams","V:0",
            "-show_entries","stream=width,height,codec_name:format=duration","-of","json",str(source)))
        video = next(iter(meta.get("streams", [])), {})
        if (min(video.get("width",0),video.get("height",0)) < 720
                or video.get("codec_name") not in ("h264","hevc")
                or not float(meta.get("format",{}).get("duration",0)) > 0):
            raise ValueError("请选择至少 720p 的 H.264 或 H.265 高清录像")
        await run_media("ffmpeg","-nostdin","-xerror",*opts,"-i",str(source),"-map","0:V:0",
                        "-map","0:a?","-c","copy","-movflags","+faststart",str(output))
        await run_media("ffmpeg","-nostdin","-xerror","-i",str(output),"-frames:v","1","-f","null","-")
        try:
            os.link(output,target)
        except FileExistsError:
            raise ValueError("这条留念已经导入原片") from None
    return web.json_response({"playback":"original.mp4","width":video["width"],"height":video["height"]})

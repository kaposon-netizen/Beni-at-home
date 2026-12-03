"""Append-only local activity journal shared by the family service and SDK console."""
import argparse
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
import os
import re
import secrets
import time
import wave
from pathlib import Path

if __package__:
    from .privacy import private_context
else:
    from privacy import private_context

LOG = logging.getLogger(__name__)
def activity_time():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def clean_details(details, *, private=False):
    if isinstance(details, str):
        if details and private_context(details):
            return None
        return details[:1000]
    if isinstance(details, dict):
        fields = {}
        for key, value in details.items():
            id_length = {"record_id": 32, "sample_id": 24}.get(key)
            if id_length and isinstance(value, str) and len(value) == id_length and re.fullmatch(r"[a-f0-9]+", value):
                fields[key] = value
                continue
            if private and key in ("text", "transcript", "reply"):
                fields[f"{key}_omitted"] = True
                continue
            clean = clean_details(value, private=private)
            if clean is None and value is not None:
                fields[f"{key}_omitted"] = True
            else:
                fields[key] = clean
        return fields
    if isinstance(details, (list, tuple)):
        items = []
        for value in details[:20]:
            clean = clean_details(value, private=private)
            if clean is None and value is not None:
                return None
            items.append(clean)
        return items
    return details


def activity_source(owner):
    group = owner.partition(":")[0] if isinstance(owner, str) else ""
    return {"desktop": "console", "parent": "console", "remote": "accessory",
            "auto": "automatic", "game": "automatic", "director": "automatic", "guardian": "guardian"}.get(group, "family")


class ActivityLog:
    def __init__(self, directory):
        self.directory = Path(directory)

    def record(self, category, event, source, outcome, **details):
        stamp = activity_time()
        private = details.pop("private", False)
        row = {"time": stamp, "category": category, "event": event, "source": source, "outcome": outcome,
               "details": clean_details(details, private=private)}
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Use a single append operation so readers and the two service processes can share the file.
            fd = os.open(self.directory / f"{stamp[:10]}.jsonl",
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            try:
                if os.write(fd, line) != len(line):
                    LOG.warning("本机活动日志写入不完整")
            finally:
                os.close(fd)
        except OSError as error:
            LOG.warning("本机活动日志写入失败 · %s", type(error).__name__)

    @property
    def motion_samples(self):
        return self.directory / "motion-samples"

    def prune_motion_samples(self, now=None):
        now = time.time() if now is None else now
        try:
            samples = sorted(
                ((path.stat().st_mtime, path) for path in self.motion_samples.glob("*.wav")
                 if re.fullmatch(r"[a-f0-9]{24}\.wav", path.name)),
                reverse=True,
            )
            for index, (stamp, path) in enumerate(samples):
                if index >= 64 or now - stamp > 24 * 60 * 60:
                    path.unlink(missing_ok=True)
        except OSError as error:
            LOG.warning("动作诊断音频清理失败 · %s", type(error).__name__)

    def record_motion_pcm(self, pcm, **details):
        sample = secrets.token_hex(12)
        path = self.motion_samples / (sample + ".wav")
        try:
            self.motion_samples.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as file, wave.open(file, "wb") as audio:
                audio.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                audio.writeframes(pcm)
        except OSError as error:
            with suppress(OSError):
                path.unlink(missing_ok=True)
            LOG.warning("动作诊断音频写入失败 · %s", type(error).__name__)
            return None
        self.record("motion", "voice_sample", "voice", "captured", sample_id=sample,
                    pcm_bytes=len(pcm), sample_rate_hz=48000, **details)
        self.prune_motion_samples()
        return sample

    def entries(self, *, since="", category="", source="", outcome="", contains=""):
        for path in sorted(self.directory.glob("????-??-??.jsonl")):
            if since and path.stem < since[:10]:
                continue
            with path.open(encoding="utf-8", errors="replace") as file:
                for line in file:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if (isinstance(row, dict) and isinstance(row.get("time"), str) and row["time"] >= since
                            and (not category or row.get("category") == category)
                            and (not source or row.get("source") == source)
                            and (not outcome or row.get("outcome") == outcome)
                            and (not contains or contains.casefold() in line.casefold())):
                        yield row


def main():
    parser = argparse.ArgumentParser(description="查询保存在 Mac 的 Beni 运行日志")
    parser.add_argument("--directory", type=Path, default=Path(__file__).resolve().parent / "data/activity")
    parser.add_argument("--since", help="开始时间，ISO 8601 时间或日期")
    parser.add_argument("--category")
    parser.add_argument("--source")
    parser.add_argument("--outcome")
    parser.add_argument("--contains")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args()
    if not 1 <= args.limit <= 5000:
        parser.error("--limit 必须是 1–5000")
    since = ""
    if args.since:
        try:
            entered = datetime.fromisoformat(args.since)
            since = entered.astimezone(timezone.utc).isoformat(timespec="milliseconds")
        except ValueError:
            parser.error("--since 需要 ISO 8601 时间或日期")
    result = ActivityLog(args.directory).entries(since=since, category=args.category, source=args.source,
                                                 outcome=args.outcome, contains=args.contains)
    for row in deque(result, maxlen=args.limit):
        print(json.dumps(row, ensure_ascii=False))


if __name__ == "__main__":
    main()

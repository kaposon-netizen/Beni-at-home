"""Local data retention, usage accounting and a parent session lock.

Everything stays on the Mac. The parent lock is an extra gate on top of the
existing admin token because one Mac can be shared by the whole family.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import time

CATEGORIES = ("album", "logs", "identity")
DEFAULT_RETENTION = {name: 0 for name in CATEGORIES}  # 0 keeps records forever
SESSION_SECONDS = 15 * 60
MAX_PIN_ATTEMPTS = 5
PIN_COOLDOWN_SECONDS = 60
ID = re.compile(r"^[0-9a-f]{32}$")


def _write_private(path: Path, payload: dict):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name("." + path.name + "." + secrets.token_hex(4))
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def _directory_bytes(directory: Path) -> int:
    if directory.is_symlink() or not directory.is_dir():
        return 0
    return sum(path.stat().st_size for path in directory.rglob("*") if path.is_file() and not path.is_symlink())


class DataManager:
    def __init__(self, root, store, activity=None):
        self.root = Path(root)
        self.store = store
        self.activity = activity
        self.settings_path = self.root / "data-retention.json"
        self.lock_path = self.root / "parent-lock.json"
        self.unlocked_until = 0.0

    # ---- retention -----------------------------------------------------
    def retention(self):
        settings = dict(DEFAULT_RETENTION)
        if self.settings_path.is_file():
            try:
                saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
                for name in CATEGORIES:
                    value = saved.get(name, 0)
                    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 3650:
                        settings[name] = value
            except (ValueError, OSError):
                pass
        return settings

    def set_retention(self, values):
        self.require_unlock()
        if not isinstance(values, dict) or set(values) - set(CATEGORIES):
            raise ValueError("请选择相册、日志或身份资料")
        current = self.retention()
        for name, value in values.items():
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 3650:
                raise ValueError("保留天数应为 0 到 3650，0 表示永久保留")
            current[name] = value
        _write_private(self.settings_path, current)
        self._audit("settings", "retention_saved", "completed", days=current)
        return current

    def cleanup(self, now=None):
        """Apply retention. Only timestamped records can expire automatically."""
        self.require_unlock()
        now = time.time() if now is None else now
        days = self.retention()
        removed = {}
        for name in ("album", "logs"):
            removed[name] = self.delete(name, before=now - days[name] * 86400,
                                        reason="retention") if days[name] else 0
        if days["identity"]:
            removed["identity"] = self._delete_identity(before=now - days["identity"] * 86400,
                                                        reason="retention")
        else:
            removed["identity"] = 0
        return removed

    # ---- usage and deletion -------------------------------------------
    def _media_ids(self, folder, legacy=None):
        base = self.root / folder
        if base.is_symlink():
            raise ValueError("家庭媒体目录指向外部路径，请检查存储配置")
        if not base.exists():
            return set()
        names = {p.name for p in base.iterdir()}
        valid = {name for name in names if ID.fullmatch(name)}
        if legacy is not None:
            legacy.update(names - valid)
        return valid

    def _album_entries(self, before=None):
        db = self.store.db
        where = "" if before is None else " WHERE created<?"
        args = () if before is None else (before,)
        moments = {r[0] for r in db.execute("SELECT id FROM moments" + where, args)}
        journal = set(moments)
        for entry, moment, created in db.execute("SELECT id,moment_id,created FROM family_log WHERE kind='album'"):
            if moment in moments or before is None or (moment is None and created < before):
                journal.add(entry)
        return moments, journal

    def _orphan_album_clips(self, journal_dirs):
        # Earlier releases could erase an album index while leaving its journal
        # cut. Standalone observation folders have a photo, album cuts only a clip.
        indexed = {r[0] for r in self.store.db.execute("SELECT id FROM family_log")}
        found = set()
        for entry in journal_dirs - indexed:
            folder = self.root / "journal" / entry
            if folder.is_symlink() or not folder.is_dir():
                continue
            contents = {path.name for path in folder.iterdir()}
            if "clip.mp4" in contents and contents <= {"clip.mp4", "staged.mp4"}:
                found.add(entry)
        return found

    def _practice_takes(self):
        base = self.root / "share-practice"
        if base.is_symlink() or not base.is_dir():
            return []
        takes = []
        for client_dir in base.iterdir():
            if client_dir.is_symlink() or not client_dir.is_dir() or not ID.fullmatch(client_dir.name):
                continue
            for item in client_dir.iterdir():
                if item.is_symlink() or not item.is_dir() or not ID.fullmatch(item.name):
                    continue
                try:
                    stamp = item.stat().st_mtime
                except OSError:
                    continue
                takes.append((stamp, item))
        return takes

    def _motion_wavs(self):
        samples_dir = self.root / "activity/motion-samples"
        if samples_dir.is_symlink() or not samples_dir.is_dir():
            return []
        wavs = []
        for wav in samples_dir.glob("*.wav"):
            if wav.is_symlink() or not re.fullmatch(r"[0-9a-f]{24}\.wav", wav.name):
                continue
            try:
                wavs.append((wav.stat().st_mtime, wav, wav.stat().st_size))
            except OSError:
                continue
        return wavs

    def _embodied_episodes(self):
        ep_dir = self.root / "activity/embodied_episodes"
        if ep_dir.is_symlink() or not ep_dir.is_dir():
            return [], []
        album_eps, log_eps = [], []
        for item in ep_dir.iterdir():
            if item.is_symlink() or not item.is_file() or item.suffix not in (".jsonl", ".npz"):
                continue
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}\.(?:jsonl|npz)", item.name):
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            target = album_eps if item.name.startswith("moment_") else log_eps
            target.append((st.st_mtime, item, st.st_size))
        return album_eps, log_eps

    def usage(self):
        db = self.store.db
        moments, album_journal = self._album_entries()
        legacy = {key for key in moments | album_journal if not ID.fullmatch(key)}
        moment_dirs = self._media_ids("moments", legacy)
        journal_dirs = self._media_ids("journal", legacy)
        orphan_clips = self._orphan_album_clips(journal_dirs)
        practice_takes = self._practice_takes()
        motion_wavs = self._motion_wavs()
        album_eps, log_eps = self._embodied_episodes()
        known_moment_prefixes = {m[:16] for m in (moments | moment_dirs) if len(m) >= 16}
        orphan_album_eps = [
            ep for ep in album_eps
            if not any(ep[1].name.startswith(f"moment_{pref}_") for pref in known_moment_prefixes)
        ]
        album_journal.update(moment_dirs | orphan_clips)
        logs = {r[0] for r in db.execute("SELECT id FROM family_log WHERE kind!='album'")}
        legacy.update(key for key in logs if not ID.fullmatch(key))
        log_dirs = journal_dirs - album_journal
        result = {
            "album": {"records": len(moments | moment_dirs | orphan_clips) + len(practice_takes) + len(orphan_album_eps),
                      "bytes": sum(_directory_bytes(self.root / "moments" / i) for i in moment_dirs)
                               + sum(_directory_bytes(self.root / "journal" / i) for i in journal_dirs & album_journal)
                               + sum(_directory_bytes(path) for _, path in practice_takes)
                               + sum(size for _, _, size in album_eps)},
            "logs": {"records": len(logs | log_dirs) + len(motion_wavs) + len(log_eps),
                     "bytes": sum(_directory_bytes(self.root / "journal" / i) for i in log_dirs)
                              + sum(size for _, _, size in motion_wavs)
                              + sum(size for _, _, size in log_eps)},
        }
        for table, column in (("scene_examples", "jpeg"), ("item_sightings", "jpeg"),
                              ("guard_checks", "CAST(details AS BLOB)"),
                              ("household_items", "reference")):
            condition = " WHERE reference IS NOT NULL" if table == "household_items" else ""
            count, size = db.execute(f"SELECT count(*),coalesce(sum(length({column})),0) FROM {table}{condition}").fetchone()
            result["logs"]["records"] += count
            result["logs"]["bytes"] += size
        identity = db.execute("""
            SELECT
              (SELECT count(*) FROM identity_samples) +
              (SELECT count(*) FROM member_profiles) +
              (SELECT count(*) FROM memories WHERE child_id!='family' AND deleted=0) +
              (SELECT count(*) FROM todos) +
              (SELECT count(*) FROM turns) AS records,
              (SELECT coalesce(sum(length(CAST(vector AS BLOB))),0) FROM identity_samples) +
              (SELECT coalesce(sum(length(CAST(details AS BLOB))),0) FROM member_profiles) +
              (SELECT coalesce(sum(length(CAST(text AS BLOB))),0) FROM memories WHERE child_id!='family' AND deleted=0) +
              (SELECT coalesce(sum(length(CAST(text AS BLOB))),0) FROM todos) +
              (SELECT coalesce(sum(length(CAST(text AS BLOB))),0) FROM turns) AS bytes
        """).fetchone()
        result["identity"] = {"records": identity["records"], "bytes": identity["bytes"]}
        database = self.root / "family.sqlite3"
        wal = self.root / "family.sqlite3-wal"
        wal_bytes = wal.stat().st_size if wal.is_file() else 0
        result["database"] = {"bytes": database.stat().st_size + wal_bytes, "wal_bytes": wal_bytes}
        result["diagnostics"] = {"bytes": _directory_bytes(self.root / "activity")}
        result["legacy"] = {"records": len(legacy)}
        return result

    def delete(self, category, *, before=None, reason="manual"):
        self.require_unlock()
        if category not in ("album", "logs"):
            raise ValueError("请选择相册或日志")
        db = self.store.db
        moments, album_journal = self._album_entries(before if category == "album" else None)
        moment_dirs = self._media_ids("moments")
        journal_dirs = self._media_ids("journal")
        orphan_clips = self._orphan_album_clips(journal_dirs) if before is None else set()
        if category == "album":
            if before is None:
                moments.update(moment_dirs | orphan_clips)
            entries = album_journal | moments
            files = (("moments", moment_dirs & moments), ("journal", journal_dirs & entries))
            count = len(moments)
        else:
            query = "SELECT id FROM family_log WHERE kind!='album'"
            args = () if before is None else (before,)
            entries = {r[0] for r in db.execute(query + (" AND created<?" if args else ""), args)}
            if before is None:
                entries.update(journal_dirs - album_journal - moment_dirs - orphan_clips)
            files = (("journal", journal_dirs & entries),)
            count = len(entries)

        failures = set()
        removal_error = None
        for folder, ids in files:
            for entry in ids:
                path = self.root / folder / entry
                try:
                    if path.is_symlink() or path.is_file():
                        path.unlink()
                    else:
                        shutil.rmtree(path)
                except OSError as error:
                    failures.add(entry)
                    removal_error = error
        # A moment and its associated journal cuts form one deletion unit.
        # Keep all of their indexes if any file in the unit needs a retry.
        if failures:
            if category == "album":
                links = list(db.execute("SELECT id,moment_id FROM family_log WHERE kind='album'"))
                failures.update(moment for entry, moment in links if entry in failures and moment)
                failures.update(entry for entry, moment in links if moment in failures)
                moments -= failures
            entries -= failures
            count = len(moments if category == "album" else entries)
        with db:
            if category == "album":
                for table, key in (("moment_records", "moment_id"), ("moments", "id")):
                    db.executemany(f"DELETE FROM {table} WHERE {key}=?", ((i,) for i in moments))
            else:
                for table, timestamp in (("guard_checks", "created"), ("scene_examples", "created"),
                                         ("item_sightings", "seen_at")):
                    where = "" if before is None else f" WHERE {timestamp}<?"
                    count += db.execute(f"DELETE FROM {table}" + where, args).rowcount
                if before is None:
                    count += db.execute("UPDATE household_items SET reference=NULL WHERE reference IS NOT NULL").rowcount
            for table, key in (("record_members", "entry_id"), ("record_member_review", "entry_id"), ("family_log", "id")):
                db.executemany(f"DELETE FROM {table} WHERE {key}=?", ((i,) for i in entries))
        extra_removed = 0
        album_eps, log_eps = self._embodied_episodes()
        if category == "album":
            for stamp, take_dir in self._practice_takes():
                if before is not None and stamp >= before:
                    continue
                try:
                    shutil.rmtree(take_dir)
                    extra_removed += 1
                    latest_file = take_dir.parent / "latest.json"
                    if before is None and latest_file.is_file() and not latest_file.is_symlink():
                        latest_file.unlink(missing_ok=True)
                except OSError as error:
                    failures.add(take_dir.name)
                    removal_error = error
            deleted_prefixes = tuple(f"moment_{m[:16]}_" for m in moments if len(m) >= 16)
            for stamp, ep_path, _ in album_eps:
                matched_deleted = bool(deleted_prefixes and ep_path.name.startswith(deleted_prefixes))
                if before is not None and not matched_deleted and stamp >= before:
                    continue
                try:
                    ep_path.unlink(missing_ok=True)
                    if not matched_deleted:
                        extra_removed += 1
                except OSError as error:
                    failures.add(ep_path.name)
                    removal_error = error
        else:
            for stamp, wav_path, _ in self._motion_wavs():
                if before is not None and stamp >= before:
                    continue
                try:
                    wav_path.unlink(missing_ok=True)
                    extra_removed += 1
                except OSError as error:
                    failures.add(wav_path.name)
                    removal_error = error
            for stamp, ep_path, _ in log_eps:
                if before is not None and stamp >= before:
                    continue
                try:
                    ep_path.unlink(missing_ok=True)
                    extra_removed += 1
                except OSError as error:
                    failures.add(ep_path.name)
                    removal_error = error
        count += extra_removed
        self._checkpoint()
        if removal_error is not None:
            status = "partial" if count else "failed"
            self._audit("data", f"{category}_deleted", status, count=count, pending=len(failures), reason=reason)
            raise removal_error
        self._audit("data", f"{category}_deleted", "completed", count=count, reason=reason)
        return count

    def _checkpoint(self):
        if self.store.db.execute("PRAGMA freelist_count").fetchone()[0]:
            self.store.db.execute("VACUUM")
        if self.store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            raise ValueError("数据库正在使用，清理尚未完成，请重试")

    def _delete_identity(self, *, before=None, reason="manual"):
        self.require_unlock()
        db = self.store.db
        with db:
            if before is None:
                removed = [db.execute(query).rowcount for query in (
                    "DELETE FROM identity_samples", "DELETE FROM member_profiles", "DELETE FROM todos",
                    "DELETE FROM memories WHERE child_id!='family'", "DELETE FROM turns")]
            else:
                # Only timestamped personal history can expire automatically.
                # Face, voice and profile records need an explicit manual delete.
                removed = [db.execute("DELETE FROM memories WHERE child_id!='family' AND created<?",
                                      (before,)).rowcount,
                           db.execute("DELETE FROM turns WHERE created<?", (before,)).rowcount]
        self._checkpoint()
        self._audit("data", "identity_deleted", "completed", reason=reason)
        return sum(removed)

    def delete_identity(self, *, reason="manual"):
        return self._delete_identity(reason=reason)

    # ---- parent lock ----------------------------------------------------
    def lock_state(self):
        return {
            "enabled": self.lock_path.is_file(),
            "unlocked": self.lock_path.is_file() and time.time() < self.unlocked_until,
            "expires_in": max(0, int(self.unlocked_until - time.time())) if self.lock_path.is_file() else 0,
        }

    def require_unlock(self):
        if not self.lock_path.is_file() or time.time() < self.unlocked_until:
            return
        raise ValueError("请先解锁家长会话")

    def _verify_pin(self, pin):
        saved = json.loads(self.lock_path.read_text(encoding="utf-8"))
        if time.time() < saved.get("lock_until", 0):
            raise ValueError("尝试次数过多，请稍后再试")
        if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{4,12}", pin):
            raise ValueError("口令为 4 到 12 位数字")
        digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), bytes.fromhex(saved["salt"]), 200_000)
        if not hmac.compare_digest(digest.hex(), saved["hash"]):
            attempts = saved.get("failed_attempts", 0) + 1
            saved["failed_attempts"] = attempts
            if attempts >= MAX_PIN_ATTEMPTS:
                delay = min(3600, PIN_COOLDOWN_SECONDS * 2 ** min(attempts - MAX_PIN_ATTEMPTS, 6))
                saved["lock_until"] = time.time() + delay
            _write_private(self.lock_path, saved)
            if attempts >= MAX_PIN_ATTEMPTS:
                raise ValueError("尝试次数过多，请稍后再试")
            raise ValueError("家长口令不正确")
        return saved

    def unlock(self, pin):
        if not self.lock_path.is_file():
            raise ValueError("尚未设置家长锁")
        saved = self._verify_pin(pin)
        if saved.get("failed_attempts"):
            saved.update(failed_attempts=0, lock_until=0)
            _write_private(self.lock_path, saved)
        self.unlocked_until = time.time() + SESSION_SECONDS
        self._audit("settings", "parent_unlocked", "completed")
        return self.lock_state()

    def set_lock(self, pin, *, current=None):
        if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{6,12}", pin):
            raise ValueError("新口令为 6 到 12 位数字")
        creating = not self.lock_path.is_file()
        if not creating:
            if current is None:
                raise ValueError("修改口令需要当前家长口令")
            self._verify_pin(current)
        salt = secrets.token_bytes(16)
        digest = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 200_000)
        _write_private(self.lock_path, {"salt": salt.hex(), "hash": digest.hex(), "updated": time.time()})
        if creating:
            self.unlocked_until = time.time() + SESSION_SECONDS
        self._audit("settings", "parent_lock_set", "completed")
        return self.lock_state()

    def clear_lock(self, pin):
        if not self.lock_path.is_file():
            raise ValueError("尚未设置家长锁")
        self._verify_pin(pin)
        self.lock_path.unlink()
        self.unlocked_until = 0.0
        self._audit("settings", "parent_lock_cleared", "completed")
        return self.lock_state()

    def lock_now(self):
        self.unlocked_until = 0.0
        return self.lock_state()

    def _audit(self, category, action, status, **fields):
        if self.activity is not None:
            self.activity.record(category, action, "parent", status, **fields)

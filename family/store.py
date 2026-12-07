"""Household-local memory with explicit child scope and evidence provenance.

"""
import json
from pathlib import Path
import sqlite3
import time
import uuid
from activity_log import ActivityLog
from scene import labels, scene_distance
from route_replay import replay_route

FAMILY_MEMORY = "family"
MEMBER_PROFILE_LIMITS = {"nickname": 20, "note": 240, "style": 150, "guidance": 150}


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.activity = ActivityLog(self.root / "activity")
        self.db = sqlite3.connect(self.root / "family.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA secure_delete=ON;
            CREATE TABLE IF NOT EXISTS children(id TEXT PRIMARY KEY, name TEXT, age INTEGER);
            CREATE TABLE IF NOT EXISTS member_profiles(child_id TEXT PRIMARY KEY, details TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS identity_samples(id INTEGER PRIMARY KEY, child_id TEXT NOT NULL,
                kind TEXT NOT NULL, vector TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS memories(id TEXT PRIMARY KEY, child_id TEXT NOT NULL,
                kind TEXT NOT NULL, text TEXT NOT NULL, source TEXT NOT NULL,
                evidence TEXT NOT NULL, confirmed INTEGER NOT NULL, created REAL NOT NULL,
                deleted INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY, child_id TEXT,
                role TEXT, text TEXT, created REAL);
            CREATE TABLE IF NOT EXISTS todos(id TEXT PRIMARY KEY, child_id TEXT,
                text TEXT, due TEXT, done INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS moments(id TEXT PRIMARY KEY, title TEXT,
                reason TEXT, created REAL, source TEXT, files TEXT);
            CREATE TABLE IF NOT EXISTS moment_records(
                moment_id TEXT PRIMARY KEY, details TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS family_log(
                id TEXT PRIMARY KEY, moment_id TEXT UNIQUE, created REAL NOT NULL,
                kind TEXT NOT NULL, details TEXT NOT NULL, clip_status TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS family_log_time ON family_log(created DESC);
            INSERT OR IGNORE INTO family_log(id,moment_id,created,kind,details,clip_status)
                SELECT id,id,created,'album','{}','pending' FROM moments;
            CREATE TABLE IF NOT EXISTS record_members(
                entry_id TEXT NOT NULL, child_id TEXT NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY(entry_id, child_id));
            CREATE INDEX IF NOT EXISTS record_members_by_child ON record_members(child_id, entry_id);
            CREATE TABLE IF NOT EXISTS record_member_review(entry_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS guard_checks(
                id TEXT PRIMARY KEY, created REAL NOT NULL, point TEXT NOT NULL,
                status TEXT NOT NULL, details TEXT NOT NULL, notifications TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS guard_checks_time ON guard_checks(created DESC);
            CREATE TABLE IF NOT EXISTS scene_examples(id TEXT PRIMARY KEY, signature TEXT NOT NULL,
                jpeg BLOB NOT NULL, objects TEXT NOT NULL, rating TEXT NOT NULL, note TEXT NOT NULL,
                created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS household_points(id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL,
                tags TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS landmark_calibration(id INTEGER PRIMARY KEY CHECK(id=1),
                width INTEGER NOT NULL, height INTEGER NOT NULL, focal_px REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS household_items(id TEXT PRIMARY KEY, owner TEXT NOT NULL,
                name TEXT NOT NULL, description TEXT NOT NULL, reference BLOB, UNIQUE(owner,name));
            CREATE TABLE IF NOT EXISTS item_sightings(item_id TEXT PRIMARY KEY, point_id TEXT,
                location TEXT NOT NULL, seen_at REAL NOT NULL, source TEXT NOT NULL, jpeg BLOB);
        """)
        self.db.executemany("INSERT OR IGNORE INTO children VALUES(?,?,?)",
                            [("child10", "大孩子", 10), ("child5", "小孩子", 5)])
        self.db.commit()
        (self.root / "family.sqlite3").chmod(0o600)

    def children(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM children ORDER BY age DESC")]

    def child(self, child_id):
        if not isinstance(child_id, str) or not child_id:
            raise ValueError("请选择说话的孩子；不能从画面推断身份")
        row = self.db.execute("SELECT * FROM children WHERE id=?", (child_id,)).fetchone()
        if not row:
            raise ValueError("请选择说话的孩子；不能从画面推断身份")
        return dict(row)

    def add_adult(self, name):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 20:
            raise ValueError("称呼请使用 1–20 个字")
        existing = self.db.execute("SELECT id FROM children WHERE age=0 AND name=?", (name.strip(),)).fetchone()
        if existing:
            return existing["id"]
        member = "adult-" + uuid.uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO children VALUES(?,?,0)", (member, name.strip()))
        return member

    def identity_templates(self, kind):
        rows = self.db.execute("SELECT child_id, vector FROM identity_samples WHERE kind=? ORDER BY id DESC", (kind,))
        templates = {}
        for child_id, vector in rows:
            templates.setdefault(child_id, []).append(json.loads(vector))
        return templates

    def add_identity_sample(self, child_id, kind, vector):
        self.child(child_id)
        with self.db:
            self.db.execute("INSERT INTO identity_samples(child_id,kind,vector) VALUES(?,?,?)",
                            (child_id, kind, json.dumps(vector)))
            self.db.execute("DELETE FROM identity_samples WHERE child_id=? AND kind=? AND id NOT IN "
                            "(SELECT id FROM identity_samples WHERE child_id=? AND kind=? ORDER BY id DESC LIMIT 3)",
                            (child_id, kind, child_id, kind))

    def delete_identity_samples(self, child_id, kind=None):
        self.child(child_id)
        if kind is not None and kind not in ("face", "voice"):
            raise ValueError("请选择人脸或声纹")
        with self.db:
            if kind is None:
                self.db.execute("DELETE FROM identity_samples WHERE child_id=?", (child_id,))
            else:
                self.db.execute("DELETE FROM identity_samples WHERE child_id=? AND kind=?", (child_id, kind))
            if kind in (None, "face"):
                self.db.execute("DELETE FROM record_members WHERE child_id=? AND source='face'", (child_id,))

    def delete_adult(self, child_id):
        member = self.child(child_id)
        if member["age"] != 0:
            raise ValueError("仅支持移除手动添加的成人成员")
        with self.db:
            for table in ("identity_samples", "member_profiles", "memories", "todos", "turns", "record_members"):
                self.db.execute(f"DELETE FROM {table} WHERE child_id=?", (child_id,))
            self.db.execute("DELETE FROM item_sightings WHERE item_id IN (SELECT id FROM household_items WHERE owner=?)",
                            (child_id,))
            self.db.execute("DELETE FROM household_items WHERE owner=?", (child_id,))
            self.db.execute("DELETE FROM children WHERE id=? AND age=0", (child_id,))

    def rename(self, child_id, name):
        self.child(child_id)
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 20:
            raise ValueError("称呼请使用 1–20 个字")
        with self.db:
            self.db.execute("UPDATE children SET name=? WHERE id=?", (name.strip(), child_id))

    def memories(self, child_id, *, confirmed_only=False):
        if child_id != FAMILY_MEMORY:
            self.child(child_id)
        suffix = " AND confirmed=1" if confirmed_only else ""
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM memories WHERE child_id=? AND deleted=0" + suffix +
            " ORDER BY created DESC LIMIT 80", (child_id,))]

    def remember(self, child_id, kind, text, *, source, evidence="", confirmed=False):
        self.validate_memory_kind(child_id, kind)
        if child_id == FAMILY_MEMORY and source != "parent_set":
            raise ValueError("家庭记忆需要由家长确认录入")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 400:
            raise ValueError("记忆长度应为 1–400 个字")
        if source not in ("parent_set", "child_said", "model", "vision"):
            raise ValueError("记忆缺少有效来源")
        if source in ("model", "vision") and confirmed:
            raise ValueError("模型和视觉推测不能直接写成已确认事实")
        previous = self.db.execute("SELECT id FROM memories WHERE child_id=? AND kind=? AND text=? AND source=? AND deleted=0",
            (child_id, kind, text.strip(), source)).fetchone()
        if previous:
            return previous["id"]
        mid = uuid.uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO memories VALUES(?,?,?,?,?,?,?,?,0)",
                            (mid, child_id, kind, text.strip(), source, evidence[:1000],
                             int(confirmed), time.time()))
        return mid

    def validate_memory_kind(self, owner, kind):
        if owner == FAMILY_MEMORY:
            allowed = ("preference", "episode", "guidance")
        else:
            self.child(owner)
            allowed = ("interest", "episode", "preference", "strength", "support")
        if kind not in allowed:
            raise ValueError("不支持的记忆类型")

    def member_profile(self, child_id):
        self.child(child_id)
        row = self.db.execute("SELECT details FROM member_profiles WHERE child_id=?", (child_id,)).fetchone()
        return {**dict.fromkeys(MEMBER_PROFILE_LIMITS, ""), **(json.loads(row["details"]) if row else {})}

    def set_member_profile(self, child_id, values):
        profile = self.member_profile(child_id)
        if not isinstance(values, dict) or set(values) - MEMBER_PROFILE_LIMITS.keys():
            raise ValueError("请填写这位成员的画像资料")
        for field, value in values.items():
            if not isinstance(value, str) or len(value.strip()) > MEMBER_PROFILE_LIMITS[field]:
                raise ValueError("画像或家长嘱托超出字数限制")
            profile[field] = value.strip()
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO member_profiles VALUES(?,?)",
                            (child_id, json.dumps(profile, ensure_ascii=False)))
        return profile

    def edit_memory(self, child_id, mid, kind, text):
        if not isinstance(child_id, str) or not isinstance(mid, str):
            raise ValueError("记忆参数无效")
        self.validate_memory_kind(child_id, kind)
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 400:
            raise ValueError("记忆长度应为 1–400 个字")
        with self.db:
            changed = self.db.execute("UPDATE memories SET kind=?, text=?, source='parent_set', confirmed=1, "
                "evidence='家长编辑' WHERE child_id=? AND id=? AND deleted=0", (kind, text.strip(), child_id, mid))
            if not changed.rowcount:
                raise ValueError("该成员没有这条记忆")

    def memory_action(self, child_id, mid, action):
        if not isinstance(child_id, str) or not isinstance(mid, str):
            raise ValueError("记忆参数无效")
        if child_id != FAMILY_MEMORY:
            self.child(child_id)
        if action == "confirm":
            sql = "UPDATE memories SET confirmed=1,source='parent_set' WHERE child_id=? AND id=? AND deleted=0"
        elif action == "forget":
            sql = "UPDATE memories SET deleted=1 WHERE child_id=? AND id=?"
        else:
            raise ValueError("不支持的记忆操作")
        with self.db:
            if not self.db.execute(sql, (child_id, mid)).rowcount:
                raise ValueError("该孩子没有这条记忆")

    def history(self, child_id):
        self.child(child_id)
        rows = self.db.execute("SELECT role,text FROM turns WHERE child_id=? AND created>? ORDER BY id DESC LIMIT 12",
                               (child_id,time.time()-86400)).fetchall()
        return [{"role": r["role"], "content": r["text"]} for r in reversed(rows)]

    def add_turn(self, child_id, role, text):
        self.child(child_id)
        if role not in ("user", "assistant") or not isinstance(text, str):
            raise ValueError("未知说话角色")
        with self.db:
            self.db.execute("INSERT INTO turns(child_id,role,text,created) VALUES(?,?,?,?)",
                            (child_id, role, text[:1500], time.time()))

    def todos(self, child_id):
        self.child(child_id)
        return [dict(r) for r in self.db.execute("SELECT * FROM todos WHERE child_id=?", (child_id,))]

    def add_todo(self, child_id, text, due=""):
        from datetime import datetime
        self.child(child_id)
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 200:
            raise ValueError("待办事项长度应为 1–200 个字")
        if due is None:
            due = ""
        if not isinstance(due, str):
            raise ValueError("待办时间格式无效")
        if due:
            parsed = datetime.fromisoformat(due)
            if parsed.tzinfo is None:
                raise ValueError("待办时间必须带时区")
        tid = uuid.uuid4().hex
        with self.db:
            self.db.execute("INSERT INTO todos VALUES(?,?,?,?,0)", (tid, child_id, text.strip(), due))
        return tid

    def complete_todo(self, child_id, tid):
        self.child(child_id)
        if not isinstance(tid, str) or not tid:
            raise ValueError("待办编号无效")
        with self.db:
            if not self.db.execute("UPDATE todos SET done=1 WHERE child_id=? AND id=?", (child_id, tid)).rowcount:
                raise ValueError("该孩子没有这条待办")

    def add_moment(self, mid, title, reason, files, *, captured_at=None):
        stamp = time.time() if captured_at is None else captured_at
        with self.db:
            self.db.execute("INSERT INTO moments VALUES(?,?,?,?,?,?)",
                            (mid, title[:80], reason[:400], stamp, "preview", json.dumps(files)))
            self.db.execute("INSERT INTO family_log VALUES(?,?,?,?,?,?)",
                            (mid, mid, stamp, "album", "{}", "pending"))
        self.activity.record("capture", "moment_saved", "family", "completed",
                             record_id=mid, title=title, reason=reason, files=files)

    def record_album_capture(self, mid, confirmed):
        with self.db:
            self.db.execute("UPDATE moments SET source=? WHERE id=?",
                            ("device_recorded" if confirmed else "device_unconfirmed",mid))

    def record_members(self, entry_id):
        return [dict(row) for row in self.db.execute("""
            SELECT c.id, c.name, rm.source FROM record_members rm
            JOIN children c ON c.id = rm.child_id
            WHERE rm.entry_id=? ORDER BY c.id
        """, (entry_id,))]

    def set_record_members(self, entry_id, members):
        if not self.db.execute("SELECT 1 FROM family_log WHERE id=?", (entry_id,)).fetchone():
            raise ValueError("找不到这条家庭记录")
        if not isinstance(members, list) or len(members) > 40 or any(not isinstance(m, str) for m in members):
            raise ValueError("请选择这条记录里出现的家庭成员")
        members = list(dict.fromkeys(members))
        for member in members:
            self.child(member)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO record_member_review VALUES(?)", (entry_id,))
            self.db.execute("DELETE FROM record_members WHERE entry_id=?", (entry_id,))
            self.db.executemany("INSERT INTO record_members VALUES(?,?,'manual')",
                                [(entry_id, member) for member in members])
        return self.record_members(entry_id)

    def record_members_reviewed(self, entry_id):
        return self.db.execute("SELECT 1 FROM record_member_review WHERE entry_id=?", (entry_id,)).fetchone() is not None

    def add_record_face(self, entry_id, child_id):
        with self.db:
            self.db.execute("""
                INSERT OR IGNORE INTO record_members(entry_id,child_id,source)
                SELECT ?,?,'face' WHERE NOT EXISTS (SELECT 1 FROM record_member_review WHERE entry_id=?)
                AND EXISTS (SELECT 1 FROM family_log WHERE id=?)
                AND EXISTS (SELECT 1 FROM identity_samples WHERE kind='face' AND child_id=?)
            """, (entry_id, child_id, entry_id, entry_id, child_id))

    @staticmethod
    def record_filters(query, alias, searchable, photo, video):
        if query is None:
            return "", []
        clauses, args = [], []
        members = f"SELECT 1 FROM record_members rm WHERE rm.entry_id={alias}.id"
        for person in query.people:
            clauses.append(f"EXISTS ({members} AND rm.child_id=?)")
            args.append(person)
        if query.unmarked:
            clauses.append(f"NOT EXISTS ({members})")
        for boundary, operator in ((query.starts, ">="), (query.ends, "<")):
            if boundary is not None:
                clauses.append(f"{alias}.created {operator} ?")
                args.append(boundary)
        for group in query.terms:
            clauses.append("(" + " OR ".join(f"instr(lower({searchable}),?)>0" for _ in group) + ")")
            args.extend(group)
        if query.media == "photo":
            clauses.append(photo)
        elif query.media == "video":
            clauses.append(video)
        return ("WHERE " + " AND ".join(clauses) if clauses else ""), args

    def moments(self, limit=100, offset=0, *, search=None):
        where, args = self.record_filters(search, "m", "m.title || ' ' || m.reason || ' ' || coalesce(r.details,'')",
                                          """instr(m.files,'"photo.jpg"')>0""", """instr(m.files,'"clip.mp4"')>0""")
        return [{**dict(row), "files": json.loads(row["files"]), "members": self.record_members(row["id"]),
                 "record": json.loads(row["record"]) if row["record"] else None}
                for row in self.db.execute(f"""
                    SELECT m.*, r.details AS record FROM moments m
                    LEFT JOIN moment_records r ON r.moment_id = m.id
                    {where}
                    ORDER BY m.created DESC, m.rowid DESC LIMIT ? OFFSET ?
                """, (*args, limit, offset))]

    def save_moment_record(self, mid, details):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO moment_records SELECT ?,? WHERE EXISTS(SELECT 1 FROM moments WHERE id=?)",
                            (mid, json.dumps(details, ensure_ascii=False), mid))

    def add_log_entry(self, entry_id, created, kind, details):
        with self.db:
            self.db.execute("INSERT INTO family_log VALUES(?,NULL,?,?,?,'pending')",
                            (entry_id, created, kind, json.dumps(details, ensure_ascii=False)))
        self.activity.record("observation", "scene_recorded", "automatic", "completed",
                             record_id=entry_id, kind=kind,
                             **{key: details[key] for key in ("title", "place", "activity", "objects", "people_count")
                                if key in details})

    def log_entries(self, limit, offset, *, search=None):
        where, args = self.record_filters(search, "j",
            "j.details || ' ' || coalesce(m.title,'') || ' ' || coalesce(m.reason,'') || ' ' || coalesce(r.details,'')",
            """(j.kind!='album' OR instr(m.files,'"photo.jpg"')>0)""", """j.clip_status='ready'""")
        rows = self.db.execute(f"""
            SELECT j.*, m.title AS album_title, m.reason AS album_reason, m.files AS album_files,
                   r.details AS album_record
            FROM family_log j
            LEFT JOIN moments m ON m.id = j.moment_id
            LEFT JOIN moment_records r ON r.moment_id = m.id
            {where}
            ORDER BY j.created DESC, j.rowid DESC LIMIT ? OFFSET ?
        """, (*args, limit, offset))
        return [{**dict(row), "details": json.loads(row["details"]),
                 "members": self.record_members(row["id"]),
                 "album_files": json.loads(row["album_files"] or "[]"),
                 "album_record": json.loads(row["album_record"]) if row["album_record"] else None}
                for row in rows]

    def set_log_clip(self, entry_id, status):
        with self.db:
            self.db.execute("UPDATE family_log SET clip_status=? WHERE id=?", (status, entry_id))
        self.activity.record("capture", "journal_clip", "automatic", status, record_id=entry_id)

    def guard_checks(self, status=None, *, exclude=False):
        query = "SELECT * FROM guard_checks"
        args = ()
        if status is not None:
            query += " WHERE status <> ?" if exclude else " WHERE status = ?"
            args = (status,)
        query += " ORDER BY created DESC, rowid DESC LIMIT 30"
        return [{**dict(row), "details": json.loads(row["details"]), "notifications": json.loads(row["notifications"])}
                for row in self.db.execute(query, args)]

    def save_guard_check(self, entry_id, created, point, status, details, notifications):
        with self.db:
            self.db.execute("INSERT INTO guard_checks VALUES (?,?,?,?,?,?)", (
                entry_id, created, point, status, json.dumps(details, ensure_ascii=False), json.dumps(notifications)))
        self.activity.record("guardian", "inspect", "automatic", status, record_id=entry_id, point=point,
                             title=details.get("title"))

    def guard_evidence(self, code):
        rows = self.db.execute("""SELECT details FROM guard_checks
            WHERE status='warning' AND id GLOB ? LIMIT 2""", (code + "*",)).fetchall()
        if len(rows) == 1:
            return json.loads(rows[0]["details"])
        return None

    def recent_guard_alert(self, point, code, since, channel):
        return self.db.execute("""SELECT 1 FROM guard_checks
            WHERE point=? AND created>=? AND status='warning' AND json_extract(details,'$.code')=?
            AND json_extract(notifications,?) IN ('pending','accepted') LIMIT 1
            """, (point, since, code, "$." + channel)).fetchone() is not None

    def set_guard_notifications(self, entry_id, notifications):
        with self.db:
            self.db.execute("UPDATE guard_checks SET notifications=? WHERE id=?", (json.dumps(notifications), entry_id))
        channels = {key: value for key, value in notifications.items()
                    if key in ("clawbot", "sms", "wecom") and isinstance(value, str)
                    and value in ("pending", "accepted", "failed", "disabled", "skipped", "unavailable",
                                  "configuration_changed")}
        self.activity.record("guardian", "notify", "automatic", "updated", record_id=entry_id, channels=channels)

    def save_scene_example(self, key, signature, jpeg, objects, rating, note):
        objects = labels(objects)
        if rating not in ("keep", "skip") or not isinstance(note,str) or len(note) > 240:
            raise ValueError("请选择保留或跳过，构图备注最多 240 字")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO scene_examples VALUES(?,?,?,?,?,?,?)",
                            (key, signature, jpeg, json.dumps(objects,ensure_ascii=False), rating, note.strip(), time.time()))

    def matching_scene_example(self, signature):
        rows = self.db.execute("SELECT signature,objects,rating,note FROM scene_examples ORDER BY created DESC LIMIT 120")
        best, distance = None, 10.
        for row in rows:
            difference = scene_distance(signature, row["signature"])
            if difference < distance:
                best, distance = row, difference
        if best:
            return {"objects":json.loads(best["objects"]), "rating":best["rating"], "note":best["note"]}
        return None

    def seed_household_landmarks(self, landmarks):
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO household_points VALUES(?,?,?)",
                [(f"landmark-{tag}",name,json.dumps([tag])) for tag,name in landmarks.items()])

    def landmark_calibration(self):
        row = self.db.execute("SELECT width,height,focal_px FROM landmark_calibration WHERE id=1").fetchone()
        return dict(row) if row else None

    def save_landmark_calibration(self, calibration):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO landmark_calibration VALUES(1,?,?,?)",
                [calibration[key] for key in ("width","height","focal_px")])

    def add_household_point(self, name, tags):
        name = household_label(name)
        if tags:
            replay_route(tags, [])
        elif tags != []:
            raise ValueError("路线地标必须是列表")
        with self.db:
            self.db.execute("INSERT INTO household_points VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET tags=excluded.tags",
                            (uuid.uuid4().hex,name,json.dumps(tags)))

    def household_points(self):
        return [{**dict(row),"tags":json.loads(row["tags"])} for row in self.db.execute(
            "SELECT * FROM household_points ORDER BY name")]

    def household_point(self, point_id):
        row = self.db.execute("SELECT * FROM household_points WHERE id=?", (point_id,)).fetchone()
        if row is None:
            raise ValueError("请先登记观察点")
        return {**dict(row),"tags":json.loads(row["tags"])}

    def add_household_item(self, owner, name, description, reference):
        if owner != "family":
            self.child(owner)
        name = household_label(name)
        description = household_label(description, maximum=140, empty=True)
        with self.db:
            self.db.execute("""INSERT INTO household_items VALUES(?,?,?,?,?)
                ON CONFLICT(owner,name) DO UPDATE SET description=excluded.description,
                reference=COALESCE(excluded.reference,household_items.reference)""",
                (uuid.uuid4().hex,owner,name,description,reference))

    def household_items(self, owner):
        if owner is not None:
            self.child(owner)
        return [dict(row) for row in self.db.execute("""SELECT id,name,owner,description,reference IS NOT NULL AS has_photo
            FROM household_items WHERE owner IN ('family',?) ORDER BY name""", (owner,))]

    def match_household_item(self, owner, name):
        if owner is None:
            return self.db.execute("SELECT * FROM household_items WHERE owner='family' AND name=?", (name,)).fetchone()
        self.child(owner)
        return self.db.execute("""SELECT * FROM household_items WHERE owner IN ('family',?) AND name=?
            ORDER BY owner=? DESC LIMIT 1""", (owner,name,owner)).fetchone()

    def record_item_sighting(self, item_id, point_id, location, seen_at, source, evidence):
        with self.db:
            self.db.execute("""INSERT INTO item_sightings VALUES(?,?,?,?,?,?)
                ON CONFLICT(item_id) DO UPDATE SET point_id=excluded.point_id,location=excluded.location,
                seen_at=excluded.seen_at,source=excluded.source,jpeg=excluded.jpeg
                WHERE excluded.seen_at>=item_sightings.seen_at""",
                (item_id,point_id,location,seen_at,source,evidence))

    def item_sighting(self, item_id):
        row = self.db.execute("""SELECT s.item_id,s.point_id,s.location,s.seen_at,s.source,
            s.jpeg IS NOT NULL AS has_photo,p.name AS point_name FROM item_sightings s
            LEFT JOIN household_points p ON s.point_id=p.id WHERE s.item_id=?""", (item_id,)).fetchone()
        return dict(row) if row else None

    def item_evidence(self, item_id, owner):
        self.child(owner)
        row = self.db.execute("""SELECT s.jpeg FROM item_sightings s JOIN household_items i ON s.item_id=i.id
            WHERE s.item_id=? AND i.owner IN ('family',?)""", (item_id,owner)).fetchone()
        return row["jpeg"] if row else None

    def close(self):
        self.db.close()


def household_label(value, maximum=40, *, empty=False):
    if not isinstance(value,str) or not int(not empty) <= len(value.strip()) <= maximum:
        raise ValueError(f"名称或描述最多 {maximum} 个字")
    return value.strip()

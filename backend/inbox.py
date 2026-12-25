from __future__ import annotations

# F13：收件箱（手机传的照片、视频、语音、文字）、发过的归档、相机导入、媒体库。
# 规矩照老课达 收件箱.py / 学生档案.py / 相机导入.py / 素材编辑.py（中文原句照搬），数据换成新课达自己的：
#   媒体库 data/media/<sha前2>/<sha>.<ext>：按 sha256 存、同一内容一份、只加不删；落盘路径只由 sha256 和认出的扩展名算。
#   条目 inbox_items（只追加）+ 现状 inbox_state（能改）+ 历史 inbox_events（只追加）；归档 archives（只追加）。
# 命令行（lessons.py 的 inbox / camera 组）和本机服务（server.py 的 /v1/inbox*、/v1/camera*）调的都是这里的函数。

import contextlib
import datetime as dt
import errno
import filelock as fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import core
from core import DAYS, LessonsError, bad

VIDEO = {".mov", ".mp4", ".m4v"}
PHOTO = {".jpg", ".jpeg", ".png", ".heic", ".heif"}
AUDIO = {".m4a", ".aac", ".wav"}
TEXT = {".txt"}
EXT_OK = {"jpg", "jpeg", "heic", "heif", "png", "mov", "mp4", "m4v", "m4a", "aac", "wav", "txt", "mts", "arw", "hif"}
STATUS = ("新", "待剪辑", "已发家长", "已处理", "预删除", "已移除")
MEDIA_KINDS = ("video", "photo", "voice", "text", "edited", "card", "other")
OLD_NAMES = {}  # 独立实例不预置姓名
APPLE_EPOCH = 978307200
WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
CARD_MAX = 15 * 1024 * 1024
SPACE_MARGIN = 2 * 1024 ** 3
ID_MAX = 300
HERE = Path(__file__).resolve().parent

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS media(sha256 TEXT PRIMARY KEY, ext TEXT NOT NULL, size INTEGER NOT NULL, kind TEXT NOT NULL,"
    " original_name TEXT, added_at TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_items(id TEXT PRIMARY KEY, note_id INTEGER, sha256 TEXT NOT NULL, kind TEXT NOT NULL,"
    " students TEXT NOT NULL, shot_at TEXT NOT NULL, size INTEGER, device TEXT, text TEXT, origin TEXT NOT NULL,"
    " added_at TEXT NOT NULL, extra TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_state(id TEXT PRIMARY KEY, sha256 TEXT, students TEXT, status TEXT NOT NULL DEFAULT '新',"
    " edit TEXT, sent_to TEXT, auto TEXT, text TEXT, seen TEXT, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, item TEXT NOT NULL,"
    " field TEXT NOT NULL, old TEXT, new TEXT, source TEXT, note TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_missing(key TEXT PRIMARY KEY, status TEXT, reason TEXT, at TEXT)",
    "CREATE TABLE IF NOT EXISTS archives(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, action TEXT NOT NULL,"
    " at TEXT NOT NULL, text TEXT, files TEXT, folder TEXT, before TEXT, after TEXT, origin TEXT, source TEXT, extra TEXT)",
    "CREATE TABLE IF NOT EXISTS inbox_imports(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, ok INTEGER NOT NULL,"
    " summary TEXT)",
    "CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL, sha256 TEXT NOT NULL, at TEXT NOT NULL,"
    " source TEXT)",
)
APPEND_ONLY = ("media", "inbox_items", "inbox_events", "archives", "inbox_imports", "cards")
TABLES = ("media", "inbox_items", "inbox_state", "inbox_events", "inbox_missing", "archives", "inbox_imports", "cards")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """只在写命令和服务起来时调：建 F13 的表和只追加触发器（只加不改）。"""
    if all(core.has_table(conn, t) for t in TABLES):
        return
    for sql in SCHEMA:
        conn.execute(sql)
    for t in APPEND_ONLY:
        for op in ("UPDATE", "DELETE"):
            conn.execute(f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t}"
                         f" BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END")


def has_schema(conn: sqlite3.Connection) -> bool:
    return all(core.has_table(conn, t) for t in TABLES)


def now_iso() -> str:
    return core.now_iso()


def bj_now() -> dt.datetime:
    fake = os.environ.get("LESSONS_FAKE_NOW")
    if fake and core.testing():
        return dt.datetime.fromisoformat(fake)
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo(core.BJ_TZ)).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return dt.datetime.utcnow() + dt.timedelta(hours=8)


def write(conn: sqlite3.Connection, fn, *a, **kw):
    """写的外壳：建表、BEGIN IMMEDIATE、出错整体回滚。"""
    ensure_schema(conn)
    return core._tx_write(conn, fn, *a, **kw)


def event(conn: sqlite3.Connection, item: str, field: str, old: Any, new: Any, note: str = "") -> None:
    conn.execute("INSERT INTO inbox_events(at,item,field,old,new,source,note) VALUES(?,?,?,?,?,?,?)",
                 (now_iso(), item, field, _j(old), _j(new), core.current_source(), note))


def _j(v: Any) -> Optional[str]:
    if v is None:
        return None
    return v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)


def _l(v: Optional[str], default: Any = None) -> Any:
    if v in (None, ""):
        return default
    try:
        return json.loads(v)
    except ValueError:
        return default


# ====================================================================== 媒体库

def data_dir() -> Path:
    return core.data_dir()


def media_root() -> Path:
    return data_dir() / "media"


def data_counts(conn: sqlite3.Connection) -> Dict[str, Any]:
    """服务管理页「数据」那格：课、学生、流水几条（只数，不算）。"""
    def cnt(sql):
        try:
            return conn.execute(sql).fetchone()[0]
        except sqlite3.Error:
            return None
    return {"courses": cnt("SELECT count(*) FROM courses WHERE removed=0"),
            "students": cnt("SELECT count(*) FROM students WHERE in_roster=1"),
            "ledger": cnt("SELECT count(*) FROM ledger")}


def archive_root() -> Path:
    return data_dir() / "archive"


def _mkdir(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass


def ext_of(name: str) -> str:
    e = os.path.splitext(str(name))[1].lower().lstrip(".")
    return e if e in EXT_OK else "bin"


def media_path(sha: str, ext: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
        raise bad("sha256 不对")
    if ext not in EXT_OK and ext != "bin":
        ext = "bin"
    return media_root() / sha[:2] / f"{sha}.{ext}"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def kind_by_ext(ext: str) -> str:
    e = "." + ext
    if e in VIDEO or ext == "mts":
        return "video"
    if e in PHOTO or ext in ("arw", "hif"):
        return "photo"
    if e in AUDIO:
        return "voice"
    if e in TEXT:
        return "text"
    return "other"


def free_bytes(p: Path) -> int:
    q = p
    while not q.exists():
        q = q.parent
    return shutil.disk_usage(str(q)).free


class Unstable(Exception):
    """文件还在写（读前读后大小或修改时间变了）。"""


def _stat_key(p: Path) -> Tuple[int, int]:
    st = p.stat()
    return st.st_size, st.st_mtime_ns


def clone_into_tmp(src: Path, stats: Optional[Dict[str, int]] = None) -> Tuple[Path, bool]:
    """把本地文件克隆（APFS cp -c，不多占盘、不改原件）到媒体库临时名；克隆不了才真拷（先看剩余空间）。回 (临时文件, 是不是克隆)。"""
    tmpdir = media_root() / ".tmp"
    _mkdir(media_root())
    _mkdir(tmpdir)
    tmp = tmpdir / ("in-" + secrets.token_hex(8))
    before = _stat_key(src)
    r = subprocess.run(["/bin/cp", "-c", str(src), str(tmp)], capture_output=True, text=True)
    cloned = r.returncode == 0
    if not cloned:
        if tmp.exists():
            tmp.unlink()
        if free_bytes(media_root()) < before[0] + SPACE_MARGIN:
            raise LessonsError(core.EXIT_ERR, "磁盘剩余空间不够（要 %d MB 再加 2 GB），没有拷：%s" % (before[0] // 2 ** 20, src.name))
        shutil.copyfile(str(src), str(tmp))
    if _stat_key(src) != before:
        tmp.unlink()
        raise Unstable(str(src))
    if stats is not None:
        stats["cloned" if cloned else "copied"] = stats.get("cloned" if cloned else "copied", 0) + 1
        stats["bytes"] = stats.get("bytes", 0) + before[0]
    return tmp, cloned


def land(conn: sqlite3.Connection, tmp: Path, ext: str, kind: str, original_name: str, source: str) -> str:
    """临时文件进库：算落盘文件的 sha256 → 0444 → rename 到 sha 路径（已有就丢掉临时文件）→ 登记（同一事务外，可重跑补登记）。"""
    sha = sha256_file(tmp)
    final = media_path(sha, ext)
    _mkdir(final.parent)
    if final.exists():
        tmp.unlink()
    else:
        os.chmod(tmp, 0o444)
        os.rename(tmp, final)
    if sha256_file(final) != sha:
        raise LessonsError(core.EXIT_ERR, "媒体库里的文件和登记的 sha256 对不上：%s" % final.name)
    register(conn, sha, ext, final.stat().st_size, kind, original_name, source)
    return sha


def register(conn: sqlite3.Connection, sha: str, ext: str, size: int, kind: str, name: str, source: str) -> None:
    ensure_schema(conn)
    conn.execute("INSERT OR IGNORE INTO media(sha256,ext,size,kind,original_name,added_at,source) VALUES(?,?,?,?,?,?,?)",
                 (sha, ext, size, kind if kind in MEDIA_KINDS else "other", str(name)[:300], now_iso(), source))


def put_file(conn: sqlite3.Connection, src: Path, kind: str, source: str, stats: Optional[Dict[str, int]] = None,
             name: Optional[str] = None) -> str:
    tmp, _ = clone_into_tmp(Path(src), stats)
    try:
        return land(conn, tmp, ext_of(name or Path(src).name), kind, name or Path(src).name, source)
    finally:
        if tmp.exists():
            tmp.unlink()


def put_bytes(conn: sqlite3.Connection, raw: bytes, ext: str, kind: str, name: str, source: str) -> str:
    _mkdir(media_root())
    tmpdir = media_root() / ".tmp"
    _mkdir(tmpdir)
    if free_bytes(media_root()) < len(raw) + SPACE_MARGIN:
        raise LessonsError(core.EXIT_ERR, "磁盘剩余空间不够，没有存")
    tmp = tmpdir / ("in-" + secrets.token_hex(8))
    try:
        with open(tmp, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        return land(conn, tmp, ext, kind, name, source)
    finally:
        if tmp.exists():
            tmp.unlink()


def media_row(conn: sqlite3.Connection, sha: Optional[str]) -> Optional[sqlite3.Row]:
    if not sha or not core.has_table(conn, "media"):
        return None
    return conn.execute("SELECT * FROM media WHERE sha256=?", (sha,)).fetchone()


def media_file(conn: sqlite3.Connection, sha: Optional[str]) -> Optional[Path]:
    """媒体库里这份原件的路径；文件被删了 / 变成 0 字节 / 大小不对 → None。"""
    r = media_row(conn, sha)
    if r is None:
        return None
    p = media_path(r["sha256"], r["ext"])
    try:
        st = p.stat()
    except OSError:
        return None
    if st.st_size != r["size"] or (st.st_size == 0 and r["size"] != 0) or not p.is_file():
        return None
    return p


def clean_tmp() -> int:
    """清掉拷到一半留下的临时名（服务起来时、同步开始时调）。"""
    d = media_root() / ".tmp"
    n = 0
    if d.is_dir():
        for f in d.iterdir():
            try:
                if time.time() - f.stat().st_mtime > 60:
                    f.unlink()
                    n += 1
            except OSError:
                pass
    return n


# ====================================================================== 校验

def check_id(v: Any) -> str:
    if not isinstance(v, str) or not v or len(v) > ID_MAX or "\x00" in v or ".." in v.split("/") or v.startswith("/"):
        raise bad("请求无效")
    if not re.fullmatch(r"(照片与视频|笔记)/[^/]+/[^/]+|camera/[0-9a-f]{16}|new/[0-9a-f]{16}", v):
        raise bad("请求无效")
    return v


def check_ids(v: Any) -> List[str]:
    if not isinstance(v, list) or not v or len(v) > 500:
        raise bad("请求无效")
    return [check_id(x) for x in v]


def check_key(v: Any) -> Tuple[str, str, str]:
    if not isinstance(v, str) or v.count("|") != 1 or len(v) > 60 or "\x00" in v or "/" in v:
        raise bad("请求无效")
    day, st = v.split("|")
    if not core.DATE_RE.match(day) or not st.strip() or ".." in st:
        raise bad("请求无效")
    try:
        dt.date.fromisoformat(day)
    except ValueError:
        raise bad("请求无效")
    return v, day, st


def clean(name: Any) -> str:
    """老课达 收件箱.clean：文件名里不能有的字换成 _；再去掉开头的点（不出隐藏文件、不出 ..）。"""
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name)).strip()
    s = s.lstrip(".").strip()
    return s or "未命名"


def roster(conn: sqlite3.Connection) -> List[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM students WHERE in_roster=1 ORDER BY name")]


# ====================================================================== 课表（照老课达 收件箱.lessons / lesson_teachers / classmates / missing）

class Weeks:
    """按周缓存新课达那一周的课（固定课表 + 这周改动），每项带 date / studentNames / time。"""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.cache: Dict[str, List[Dict[str, Any]]] = {}
        self.has = core.has_table(conn, "courses")

    def of(self, day: str) -> List[Dict[str, Any]]:
        try:
            d = dt.date.fromisoformat(day[:10])
        except ValueError:
            return []
        mon = (d - dt.timedelta(days=d.weekday())).isoformat()
        if mon not in self.cache:
            try:
                self.cache[mon] = core.week_courses(self.conn, mon) if self.has else []
            except Exception:  # noqa: BLE001
                self.cache[mon] = []
        return [r for r in self.cache[mon] if r["day"] == DAYS[d.weekday()]]


def lessons_map(w: Weeks, pairs: Iterable[Tuple[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for day, n in pairs:
        key = day + "|" + n
        if key in out:
            continue
        out[key] = "、".join(r["start"] + "–" + r["end"] for r in w.of(day) if n in r["students"])
    return out


def teachers_of(r: Dict[str, Any]) -> set:
    cs = set()
    dual = r.get("dual")
    if dual:
        cs |= {c for c in (dual.get("left"), dual.get("right")) if c and c != "both"} or {"red", "blue"}
    cs.add(r.get("teacher") or "blue")
    return cs


def lesson_teachers(w: Weeks, pairs: Iterable[Tuple[str, str]]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for day, n in pairs:
        key = day + "|" + n
        if key in out:
            continue
        cs: set = set()
        for r in w.of(day):
            if n in r["students"]:
                cs |= teachers_of(r)
        out[key] = sorted(cs)
    return out


def leave_set(conn: sqlite3.Connection) -> set:
    """账本里没撤的请假：{(学生, 日期)}。新课达没有「请假标记」（F5 已知），只看账本。"""
    if not core.has_table(conn, "ledger"):
        return set()
    voided = {r["target"] for r in conn.execute("SELECT target FROM ledger WHERE kind='void' AND target IS NOT NULL")}
    return {(r["student"], r["date"]) for r in conn.execute("SELECT id,student,date FROM ledger WHERE kind='leave'")
            if r["id"] not in voided}


def lesson_set(conn: sqlite3.Connection) -> set:
    if not core.has_table(conn, "ledger"):
        return set()
    voided = {r["target"] for r in conn.execute("SELECT target FROM ledger WHERE kind='void' AND target IS NOT NULL")}
    return {(r["student"], r["date"]) for r in conn.execute("SELECT id,student,date FROM ledger WHERE kind IN ('lesson','noshow')")
            if r["id"] not in voided}


def classmates(conn: sqlite3.Connection, w: Weeks, items: List[Dict[str, Any]]) -> Dict[str, List[str]]:
    leave, booked = leave_set(conn), lesson_set(conn)
    out: Dict[str, List[str]] = {}
    for x in items:
        try:
            t = dt.datetime.fromisoformat(x["date"][:19])
        except ValueError:
            continue
        day = t.date().isoformat()
        mins = t.hour * 60 + t.minute
        rows = w.of(day)
        multi = [r for r in rows if len(r["students"]) > 1 and set(r["students"]) & set(x["students"])]
        for r in rows:
            names = r["students"]
            if len(names) < 2 or not set(names) & set(x["students"]):
                continue
            try:
                s = int(r["start"][:2]) * 60 + int(r["start"][3:5])
                e = int(r["end"][:2]) * 60 + int(r["end"][3:5])
            except (ValueError, TypeError):
                continue
            if s - 20 <= mins <= e + 20 or len(multi) == 1:
                here = [n for n in names if not ((n, day) in leave and (n, day) not in booked)]
                if len(here) > 1:
                    out[x["id"]] = here
                break
    return out


def missing(conn: sqlite3.Connection, w: Weeks, items: List[Dict[str, Any]], archives: Dict[str, Any],
            texts: Dict[str, str], done: Dict[str, Any]) -> List[Dict[str, Any]]:
    now = bj_now()
    today = now.date()
    mon = today - dt.timedelta(days=today.weekday())
    hm = now.strftime("%H:%M")
    have = set()
    for x in items:
        for n in set(x.get("students") or []) | set(x.get("classmates") or []):
            have.add(x["date"][:10] + "|" + n)
    have |= set(archives) | set(texts)
    leave = leave_set(conn)
    paused = {}
    if core.has_table(conn, "students"):
        paused = {r["name"]: r["paused_since"] for r in conn.execute("SELECT name, paused_since FROM students WHERE paused_since IS NOT NULL")}
    out = []
    for m in (mon - dt.timedelta(days=7), mon):
        try:
            entries = core.week_courses(conn, m.isoformat()) if w.has else []
        except Exception:  # noqa: BLE001
            continue
        for e in entries:
            for n in e["students"]:
                d = e["date"]
                tm = e["start"] + "–" + e["end"]
                if d > str(today) or (d == str(today) and e["start"] > hm):
                    continue
                ongoing = d == str(today) and e["end"] > hm
                if n in paused and d >= paused[n]:
                    continue
                if (n, d) in leave:
                    continue
                if d + "|" + n in have or d + "|" + n in done:
                    continue
                out.append({"student": n, "date": d, "day": e["day"], "time": tm, "teachers": sorted(teachers_of(e)),
                            "ongoing": ongoing})
    out.sort(key=lambda x: (x["date"], x["time"], x["student"]), reverse=True)
    return out


# ====================================================================== 读：收件箱列表（同形 老课达 收件箱.listing）

def _items(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not core.has_table(conn, "inbox_items") or not core.has_table(conn, "inbox_state"):
        return []
    out = []
    for r in conn.execute("SELECT i.*, s.sha256 AS cur_sha, s.students AS cur_students, s.status, s.edit, s.sent_to, s.auto,"
                          " s.text AS cur_text FROM inbox_items i LEFT JOIN inbox_state s ON s.id=i.id"):
        sha = r["cur_sha"] or r["sha256"]
        edit = _l(r["edit"])
        e = None
        if edit and media_file(conn, edit.get("sha")):
            e = {k: edit.get(k) for k in ("rotate", "start", "end", "auto")}
        d = {"id": r["id"], "kind": r["kind"], "students": _l(r["cur_students"]) or _l(r["students"], []),
             "date": r["shot_at"], "size": r["size"], "text": (r["cur_text"] if r["cur_text"] is not None else r["text"]) or "",
             "device": r["device"], "status": r["status"] or "新", "auto": _l(r["auto"]), "sentTo": _l(r["sent_to"], []),
             "edit": e, "_sha": sha, "_edit_sha": (edit or {}).get("sha"), "_origin": r["origin"]}
        if media_file(conn, sha) is None:
            d["missing_file"] = True
        out.append(d)
    out.sort(key=lambda x: (x["date"], x["id"]), reverse=True)
    return out


def current_archives(conn: sqlite3.Connection) -> Dict[str, sqlite3.Row]:
    out: Dict[str, Any] = {}
    if not core.has_table(conn, "archives"):
        return out
    for r in conn.execute("SELECT * FROM archives ORDER BY id"):
        if r["action"] in ("sent", "import"):
            out[r["key"]] = r
        elif r["action"] == "undo":
            out.pop(r["key"], None)
    return out


def texts_map(conn: sqlite3.Connection) -> Dict[str, str]:
    out = {}
    for r in conn.execute("SELECT student, date, text FROM notes WHERE source_key LIKE 'inbox:%' AND text <> ''"):
        if r["text"]:
            out[r["date"] + "|" + r["student"]] = r["text"]
    return out


def missing_done(conn: sqlite3.Connection) -> Dict[str, Any]:
    if not core.has_table(conn, "inbox_missing"):
        return {}
    return {r["key"]: {"status": r["status"], "reason": r["reason"], "at": r["at"]} for r in conn.execute("SELECT * FROM inbox_missing")}


def listing(conn: sqlite3.Connection, student: Optional[str] = None, status: Optional[str] = None,
            since: Optional[str] = None, private: bool = False) -> Dict[str, Any]:
    if since is not None:
        since = core.check_date(since, "起始日期")
    if status is not None and status not in STATUS:
        raise bad("状态只能是：" + "、".join(STATUS))
    items = _items(conn)
    w = Weeks(conn)
    mates = classmates(conn, w, items)
    for x in items:
        x["classmates"] = mates.get(x["id"], [])
    arch = current_archives(conn)
    texts = texts_map(conn)
    done = missing_done(conn)
    miss = missing(conn, w, items, arch, texts, done)
    pairs = [(x["date"][:10], n) for x in items for n in x["students"]]
    lt_pairs = pairs + [(k.split("|")[0], k.split("|")[1]) for k in texts if "|" in k]
    res = {"items": items, "statuses": list(STATUS), "lessons": lessons_map(w, pairs),
           "archives": {k: {"at": v["at"], "files": len(_l(v["files"], []))} for k, v in arch.items()},
           "texts": texts, "missing": miss, "missingDone": done, "lessonTeachers": lesson_teachers(w, lt_pairs)}
    if student or status or since:
        res["items"] = [x for x in items if (not student or student in x["students"]) and (not status or x["status"] == status)
                        and (not since or x["date"][:10] >= since)]
    if not private:
        for x in res["items"]:
            for k in [k for k in x if k.startswith("_")]:
                del x[k]
    return res


def item_row(conn: sqlite3.Connection, item_id: str) -> Dict[str, Any]:
    check_id(item_id)
    for x in _items(conn):
        if x["id"] == item_id:
            return x
    raise LessonsError(44, "找不到这份资料")


def file_of(conn: sqlite3.Connection, item_id: Any, edited: bool = False) -> Dict[str, Any]:
    """原件 / 改好的那份在新课达媒体库里的本地路径（只给壳和命令行）。"""
    x = item_row(conn, item_id)
    sha = x["_edit_sha"] if edited and x["_edit_sha"] and media_file(conn, x["_edit_sha"]) else x["_sha"]
    p = media_file(conn, sha)
    if p is None:
        raise LessonsError(44, "原件不在新课达媒体库里")
    r = media_row(conn, sha)
    return {"id": x["id"], "path": str(p), "sha256": sha, "size": r["size"], "ext": r["ext"], "kind": x["kind"],
            "mime": mime(r["ext"]), "name": Path(x["id"]).name if not x["id"].startswith(("camera/", "new/")) else (r["original_name"] or p.name),
            "edited": sha != x["_sha"]}


def mime(ext: str) -> str:
    return {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "heic": "image/heic", "heif": "image/heif",
            "mov": "video/quicktime", "mp4": "video/mp4", "m4v": "video/x-m4v", "m4a": "audio/mp4", "aac": "audio/aac",
            "wav": "audio/wav", "txt": "text/plain; charset=utf-8"}.get(ext, "application/octet-stream")


def card_file(conn: sqlite3.Connection, name: Any) -> Dict[str, Any]:
    if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{64}\.jpg", name):
        raise bad("找不到课堂卡片")
    sha = name[:64]
    if not core.has_table(conn, "cards") or not conn.execute("SELECT 1 FROM cards WHERE sha256=?", (sha,)).fetchone():
        raise LessonsError(44, "找不到课堂卡片")
    p = media_file(conn, sha)
    if p is None:
        raise LessonsError(44, "找不到课堂卡片")
    return {"card": name, "path": str(p), "sha256": sha}


# ====================================================================== 写：状态、改学生、不用传、编辑、卡片

def _state(conn: sqlite3.Connection, item_id: str) -> sqlite3.Row:
    r = conn.execute("SELECT * FROM inbox_state WHERE id=?", (item_id,)).fetchone()
    if r is None:
        raise LessonsError(44, "找不到这份资料")
    return r


def _need_items(conn: sqlite3.Connection, ids: List[str]) -> None:
    if not has_schema(conn):
        raise LessonsError(44, "找不到这份资料")
    for i in ids:
        if conn.execute("SELECT 1 FROM inbox_items WHERE id=?", (i,)).fetchone() is None:
            raise LessonsError(44, "找不到这份资料")


def set_status(conn: sqlite3.Connection, ids: Any, status: Any) -> Dict[str, Any]:
    ids = check_ids(ids)
    if status not in STATUS:
        raise bad("请求无效")
    _need_items(conn, ids)

    def go(c):
        n = 0
        for i in ids:
            r = _state(c, i)
            if r["status"] != status:
                c.execute("UPDATE inbox_state SET status=?, updated_at=? WHERE id=?", (status, now_iso(), i))
                event(c, i, "status", r["status"], status)
                n += 1
        return n
    n = write(conn, go)
    return dict(listing(conn), changed=n)


def students_arg(conn: sqlite3.Connection, student: Any = None, students: Any = None) -> List[str]:
    if students is not None:
        if isinstance(students, str):
            try:
                students = json.loads(students)
            except ValueError:
                raise bad("students 要是 JSON 数组")
        if not isinstance(students, list) or not students or len(students) > 30:
            raise bad("请求无效")
        names = [str(n).strip() if isinstance(n, str) else None for n in students]
        if None in names:
            raise bad("请求无效")
        if len(set(names)) != len(names):
            raise bad("学生名字重复了")
    else:
        if not isinstance(student, str) or not student.strip():
            raise bad("请求无效")
        names = [student.strip()]
    ro = set(roster(conn))
    for n in names:
        if n not in ro:
            raise bad("名单里没有“%s”" % n)
    return names


def reassign(conn: sqlite3.Connection, ids: Any, student: Any = None, students: Any = None) -> Dict[str, Any]:
    ids = check_ids(ids)
    names = students_arg(conn, student, students)
    _need_items(conn, ids)

    def go(c):
        n = 0
        for i in ids:
            r = _state(c, i)
            old = _l(r["students"]) or _l(c.execute("SELECT students FROM inbox_items WHERE id=?", (i,)).fetchone()[0], [])
            if old != names:
                c.execute("UPDATE inbox_state SET students=?, updated_at=? WHERE id=?", (_j(names), now_iso(), i))
                event(c, i, "students", old, names)
                n += 1
        return n
    n = write(conn, go)
    return dict(listing(conn), changed=n)


def mark_missing(conn: sqlite3.Connection, key: Any, status: Any = None, reason: Any = None, clear: bool = False) -> Dict[str, Any]:
    if not isinstance(key, str) or key.count("|") != 1 or len(key) > 60 or "\x00" in key:
        raise bad("请求无效")
    key, _, _ = check_key(key)
    status = str(status or "").strip()[:20]
    reason = str(reason or "").strip()[:200]
    if not clear and not status:
        raise bad("请选一个状态")

    def go(c):
        r = c.execute("SELECT * FROM inbox_missing WHERE key=?", (key,)).fetchone()
        old = {"status": r["status"], "reason": r["reason"]} if r else None
        if clear:
            if r is None:
                return False
            c.execute("DELETE FROM inbox_missing WHERE key=?", (key,))
            event(c, "missing:" + key, "missingDone", old, None)
            return True
        new = {"status": status, "reason": reason}
        if old == new:
            return False
        c.execute("INSERT OR REPLACE INTO inbox_missing(key,status,reason,at) VALUES(?,?,?,?)",
                  (key, status, reason, bj_now().isoformat(timespec="seconds")))
        event(c, "missing:" + key, "missingDone", old, new)
        return True
    ch = write(conn, go)
    return dict(listing(conn), changed=ch)


TOOL_LOCK = threading.Lock()


def tool_path() -> Path:
    return data_dir() / "bin" / "素材编辑工具"


def ensure_tool() -> Path:
    """素材编辑工具：从拷进来的 media/素材编辑.swift 编一份进 数据/bin（不进 git）；源码比编出来的新就重编。"""
    src = HERE / "media" / "素材编辑.swift"
    out = tool_path()
    with TOOL_LOCK:
        if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        swiftc = shutil.which("swiftc", path=os.environ.get("PATH", ""))
        if not swiftc:
            raise LessonsError(core.EXIT_ERR, "素材编辑工具编不出来：这台 Mac 上没有 swiftc（装 Xcode 命令行工具后再试）")
        _mkdir(out.parent)
        tmp = out.with_name(out.name + ".building")
        r = subprocess.run([swiftc, "-O", "-swift-version", "5", "-o", str(tmp), str(src)], capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not tmp.is_file():
            raise LessonsError(core.EXIT_ERR, "素材编辑工具编不出来：" + (r.stderr.strip()[-200:] or "未知原因"))
        os.replace(tmp, out)
        return out


def run_tool(job: Dict[str, Any], timeout: int = 600) -> Dict[str, Any]:
    t = ensure_tool()
    r = subprocess.run([str(t)], input=json.dumps(job, ensure_ascii=False), text=True, capture_output=True, timeout=timeout)
    try:
        o = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        raise LessonsError(core.EXIT_ERR, "素材编辑工具没有完成：" + (r.stderr.strip()[-200:] or "未知原因"))
    if o.get("error"):
        raise LessonsError(core.EXIT_ERR, str(o["error"]))
    return o


@contextlib.contextmanager
def flock(name: str, block: bool = True, *, shared: bool = False):
    path = data_dir() / "locks" / name
    lock = None
    if shared:
        try:
            lock = path.open("r")
        except FileNotFoundError:
            pass
    if lock is None:
        try:
            if shared:
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            else:
                _mkdir(path.parent)
            lock = path.open("a+")
        except OSError as e:
            if not shared or e.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
                raise
            try:
                lock = path.open("r")
            except FileNotFoundError:
                # 只读备份缺锁文件时，同权限的写入也无法取得锁。
                yield True
                return
    with lock:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(lock.fileno(), mode | (0 if block else fcntl.LOCK_NB))
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _num(v: Any, label: str) -> Optional[float]:
    if v in (None, ""):
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise bad(label + "不对")
    try:
        f = float(v)
    except ValueError:
        raise bad(label + "不对")
    if f != f or f < 0 or f > 86400:
        raise bad(label + "不对")
    return f


def apply_edit(conn: sqlite3.Connection, item_id: Any, rotate: Any = 0, start: Any = 0, end: Any = None) -> Dict[str, Any]:
    """{id, rotate, start, end}：按原文件重新做一份改好的（每次都从原文件做）；全是默认值 = 还原。改好的进媒体库 edited。"""
    item_id = check_id(item_id)
    if isinstance(rotate, bool) or not isinstance(rotate, (int, str)) or str(rotate).lstrip("-") not in ("0", "90", "180", "270"):
        raise bad("只能转 90 度的整数倍")
    rotate = int(rotate) % 360
    start_f = _num(start, "开头时间") or 0.0
    end_f = _num(end, "结尾时间")
    x = item_row(conn, item_id)
    if x["kind"] not in ("video", "photo"):
        raise bad("只有照片和视频能编辑")
    src = media_file(conn, x["_sha"])
    if src is None:
        raise LessonsError(44, "原件不在新课达媒体库里")
    if x["kind"] == "photo":
        start_f, end_f = 0.0, None
    if end_f is not None and end_f <= start_f:
        raise bad("结尾要比开头晚")
    with flock("edit-" + hashlib.sha1(item_id.encode()).hexdigest()[:16]):
        cur = _l(_state(conn, item_id)["edit"])
        if rotate == 0 and start_f <= 0.05 and end_f is None:
            if cur is None:
                return {"id": item_id, "edit": None, "unchanged": True}

            def go0(c):
                c.execute("UPDATE inbox_state SET edit=NULL, updated_at=? WHERE id=?", (now_iso(), item_id))
                event(c, item_id, "edit", cur, None)
            write(conn, go0)
            return {"id": item_id, "edit": None}
        want = {"rotate": rotate, "start": start_f, "end": end_f}
        if cur and {k: cur.get(k) for k in want} == want and media_file(conn, cur.get("sha")):
            return {"id": item_id, "edit": {k: cur.get(k) for k in ("rotate", "start", "end", "auto")}, "unchanged": True}
        if x["kind"] == "video":
            probe = run_tool({"probe": str(src)}, timeout=120)
            dur = float(probe.get("duration") or 0)
            if dur > 0 and (start_f >= dur or (end_f is not None and end_f > dur + 0.5)):
                raise bad("剪的时间超过了视频长度（%.1f 秒）" % dur)
        tmpdir = media_root() / ".tmp"
        _mkdir(tmpdir)
        out = tmpdir / ("ed-%s.%s" % (secrets.token_hex(8), "mov" if x["kind"] == "video" else "jpg"))
        try:
            if x["kind"] == "photo":
                run_tool({"photo": str(src), "out": str(out), "rotate": rotate})
            else:
                job = {"in": str(src), "out": str(out), "start": start_f, "rotate": rotate}
                if end_f is not None:
                    job["end"] = end_f
                run_tool(job)
            if not out.is_file():
                raise LessonsError(core.EXIT_ERR, "素材编辑工具没有出文件")
            ext = "mov" if x["kind"] == "video" else "jpg"
            sha = land(conn, out, ext, "edited", "edited-" + Path(item_id).name, core.current_source())
        finally:
            if out.exists():
                out.unlink()
        edit = dict(want, sha=sha, auto=False)

        def go(c):
            c.execute("UPDATE inbox_state SET edit=?, updated_at=? WHERE id=?", (_j(edit), now_iso(), item_id))
            event(c, item_id, "edit", cur, edit)
        write(conn, go)
        return {"id": item_id, "edit": {k: edit[k] for k in ("rotate", "start", "end", "auto")}}


def save_card(conn: sqlite3.Connection, key: Any, raw: bytes) -> Dict[str, Any]:
    key, _, _ = check_key(key)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 4 or raw[:2] != b"\xff\xd8":
        raise bad("卡片内容不对")
    if len(raw) > CARD_MAX:
        raise LessonsError(41, "卡片太大")
    sha = put_bytes(conn, bytes(raw), "jpg", "card", "card-" + key, core.current_source())

    def go(c):
        last = c.execute("SELECT sha256 FROM cards WHERE key=? ORDER BY id DESC LIMIT 1", (key,)).fetchone()
        if not last or last["sha256"] != sha:
            c.execute("INSERT INTO cards(key,sha256,at,source) VALUES(?,?,?,?)", (key, sha, now_iso(), core.current_source()))
    write(conn, go)
    return {"card": sha + ".jpg"}


# ====================================================================== 归档：已发、撤销已发

def compose(name: str, day: str, notes: List[Dict[str, Any]], times: Dict[str, str]) -> str:
    """老课达 收件箱.compose：第一行 学生 日期 星期 上课时间 上课内容；后面一条一条 1. 2. 3."""
    d = dt.date.fromisoformat(day)
    tm = times.get(day + "|" + name, "")
    points = [re.sub(r"^[(（]?\d{1,2}[.、．)）:：]\s*", "", t.strip()) for x in sorted(notes, key=lambda y: y["date"])
              for t in x["text"].splitlines()]
    points = [t for t in points if t]
    return "\n".join(["%s %d月%d日 %s%s 上课内容" % (name, d.month, d.day, WEEK[d.weekday()], " " + tm if tm else "")]
                     + ["%d. %s" % (i + 1, t) for i, t in enumerate(points)])


def group_items(conn: sqlite3.Connection, key: str) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    day, st = key.split("|", 1)
    lst = listing(conn, private=True)
    return lst, [x for x in lst["items"] if x["date"][:10] == day and st in x["students"]]


def lesson_folder(student: str, day: str, time_label: str) -> Path:
    d = dt.date.fromisoformat(day)
    return archive_root() / clean(student) / "课堂记录" / ("%s %s%s" % (day, WEEK[d.weekday()], " " + time_label.split("–")[0] if time_label else ""))


def _stamp() -> str:
    return bj_now().strftime("%m-%d %H%M%S")


def _set_aside(folder: Path, word: str) -> Optional[str]:
    if not folder.exists():
        return None
    dest = folder.with_name("%s（%s %s）" % (folder.name, word, _stamp()))
    k = 1
    while dest.exists():
        k += 1
        dest = folder.with_name("%s（%s %s-%d）" % (folder.name, word, _stamp(), k))
    os.rename(folder, dest)
    return str(dest)


def _clone(src: Path, dest: Path) -> None:
    r = subprocess.run(["/bin/cp", "-c", str(src), str(dest)], capture_output=True)
    if r.returncode != 0:
        try:
            os.link(src, dest)
        except OSError:
            shutil.copyfile(str(src), str(dest))


def build_folder(folder: Path, text: str, files: List[Tuple[Path, str]]) -> None:
    """建归档文件夹：先在旁边建临时名，全建好再改名；中途出错把临时名标「（没建完）」，不留半个正式文件夹。"""
    _mkdir(folder.parent)
    tmp = folder.with_name(folder.name + ".building-" + secrets.token_hex(4))
    try:
        tmp.mkdir()
        if text.strip():
            (tmp / "上课内容.txt").write_text(text.strip() + "\n", encoding="utf-8")
        for i, (src, name) in enumerate(files, 1):
            _clone(src, tmp / ("%02d_%s" % (i, clean(name))))
        os.rename(tmp, folder)
    except BaseException:
        if tmp.exists():
            try:
                os.rename(tmp, folder.with_name(folder.name + "（没建完 %s）" % _stamp()))
            except OSError:
                pass
        raise


def _send_name(conn: sqlite3.Connection, x: Dict[str, Any], sha: str) -> str:
    r = media_row(conn, sha)
    base = Path(x["id"]).name if not x["id"].startswith(("camera/", "new/")) else (r["original_name"] if r else sha[:16])
    stem = os.path.splitext(base)[0]
    return stem + "." + (r["ext"] if r else "bin")


def _stale_archive_folders(conn: sqlite3.Connection, key: str, target: Path) -> Tuple[List[Path], List[Tuple[str, str]]]:
    """F16：这节当前归档（上次「撤销」之后的 sent / import 记录）记的文件夹里，不是这次要建的那个、又在新课达 archive/ 里的。
    返回（能挪的，没挪的和原因）。不在 archive/ 里的（老课达原文件夹）、符号链接、磁盘上已经没有的：不挪。"""
    chain: List[Any] = []
    for r in conn.execute("SELECT * FROM archives WHERE key=? ORDER BY id", (key,)):
        if r["action"] in ("sent", "import"):
            chain.append(r)
        elif r["action"] == "undo":
            chain = []
    movable: List[Path] = []
    skipped: List[Tuple[str, str]] = []
    seen = set()
    try:
        root = archive_root().resolve()
    except OSError:
        return movable, skipped
    for r in chain:
        p = arch_dir(r["folder"])
        if p is None:
            continue
        try:
            if p.is_symlink():
                skipped.append((str(p), "是符号链接"))
                continue
            if not p.is_dir():
                continue                                   # 磁盘上已经没有了（手动删过）：不挪
            rp = p.resolve()
            if root not in rp.parents:
                skipped.append((str(p), "不在新课达的归档文件夹里"))
                continue
            if target.exists() and os.path.samefile(p, target):
                continue                                   # 就是这次要建的那个，由原来的「旧版」逻辑处理
            if rp in seen:
                continue
            seen.add(rp)
            movable.append(p)
        except OSError:
            continue
    return movable, skipped


def _undo_moves(moves: List[Tuple[Path, Optional[str]]]) -> bool:
    restored = True
    for orig, dest in reversed(moves):
        try:
            if dest is None or os.path.lexists(orig):
                restored = False
                continue
            os.rename(dest, orig)
        except OSError:
            restored = False
    return restored


def sent(conn: sqlite3.Connection, key: Any, text: Any = "") -> Dict[str, Any]:
    """点「已发」：这节课的资料标「已发家长」（班课记 sentTo），存进新课达的归档（记录 + 文件夹）。同一节再点 = 按现在的内容更新。"""
    key, day, student = check_key(key)
    if text is None:
        text = ""
    if not isinstance(text, str) or len(text) > 20000 or "\x00" in text:
        raise bad("请求无效")
    ensure_schema(conn)
    with flock("archive"):
        lst, items = group_items(conn, key)
        items = [x for x in items if x["status"] not in ("已移除", "预删除")]
        if not items and not text.strip():
            raise bad("这节课没有资料")
        media = []
        for x in items:
            if x["kind"] not in ("photo", "video"):
                continue
            sha = x["_edit_sha"] if x["_edit_sha"] and media_file(conn, x["_edit_sha"]) else x["_sha"]
            p = media_file(conn, sha)
            if p is None:
                raise LessonsError(44, "原件不在新课达媒体库里：%s，这节没有存档" % x["id"])
            media.append((p, _send_name(conn, x, sha), sha))
        files = [{"sha256": s, "name": "%02d_%s" % (i, clean(n))} for i, (_, n, s) in enumerate(media, 1)]
        cur = current_archives(conn).get(key)
        after_ids = {x["id"] for x in items}
        if cur is not None and cur["action"] == "sent" and (cur["text"] or "") == text.strip() and _l(cur["files"], []) == files:
            mine = _l(cur["after"], {})
            if set(mine) >= after_ids and all(_now_val(x) == mine.get(x["id"]) for x in items):
                return dict(listing(conn), archived={"folder": str(arch_dir(cur["folder"])), "at": cur["at"], "files": len(files)}, works=0, already=True)
        folder = lesson_folder(student, day, lst["lessons"].get(key, "") or lessons_map(Weeks(conn), [(day, student)]).get(key, ""))
        stale, skipped = _stale_archive_folders(conn, key, folder)
        moves: List[Tuple[Path, Optional[str]]] = []
        try:
            if folder.exists():
                moves.append((folder, _set_aside(folder, "旧版")))
            for p in stale:                      # F16：导进来的 17_15 和新建的 17:15 不并排
                moves.append((p, _set_aside(p, "旧版")))
        except OSError as e:
            _undo_moves(moves)
            raise LessonsError(core.EXIT_ERR, "旧的归档文件夹挪不开（%s），这次没有存档，库里也没记" % (getattr(e, "strerror", None) or e))
        old_folders = [d for _, d in moves if d is not None]
        old_folder = old_folders[0] if old_folders else None
        try:
            build_folder(folder, text, [(p, n) for p, n, _ in media])
        except BaseException:
            _undo_moves(moves)
            raise
        at = bj_now().isoformat(timespec="seconds")

        def go(c):
            before, after = {}, {}
            for x in items:
                r = _state(c, x["id"])
                st0, to0 = r["status"], _l(r["sent_to"], [])
                to = sorted(set(to0) | {student})
                new_to = to if len(x["students"]) > 1 else to0
                new_st = "已发家长" if set(to) >= set(x["students"]) else st0
                before[x["id"]] = {"status": st0, "sentTo": to0}
                after[x["id"]] = {"status": new_st, "sentTo": new_to}
                if new_st != st0:
                    c.execute("UPDATE inbox_state SET status=?, updated_at=? WHERE id=?", (new_st, now_iso(), x["id"]))
                    event(c, x["id"], "status", st0, new_st, "已发 " + key)
                if new_to != to0:
                    c.execute("UPDATE inbox_state SET sent_to=?, updated_at=? WHERE id=?", (_j(new_to), now_iso(), x["id"]))
                    event(c, x["id"], "sentTo", to0, new_to, "已发 " + key)
            for sp, why in skipped:
                event(c, key, "archive-skip", None, sp, "旧归档文件夹没挪：" + why)
            extra: Dict[str, Any] = {}
            if old_folder:
                extra["old_folder"] = old_folder
                if len(old_folders) > 1:
                    extra["old_folders"] = old_folders
            c.execute("INSERT INTO archives(key,action,at,text,files,folder,before,after,origin,source,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                      (key, "sent", at, text.strip(), _j(files), str(folder), _j(before), _j(after), "new", core.current_source(),
                       _j(extra or None)))
        try:
            write(conn, go)
        except BaseException as e:
            try:
                saved = _set_aside(folder, "没记上") is not None
            except OSError:
                saved = False
            restored = _undo_moves(moves)
            if not (saved and restored):
                raise LessonsError(core.EXIT_ERR, "归档未记入数据库，文件夹没能全部恢复，请先检查归档目录") from e
            raise
        rec = {"folder": str(folder), "at": at, "files": len(files)}
        return dict(listing(conn), archived=rec, works=0)


def _now_val(x: Dict[str, Any]) -> Dict[str, Any]:
    return {"status": x["status"], "sentTo": x["sentTo"]}


def unsend(conn: sqlite3.Connection, key: Any) -> Dict[str, Any]:
    """今天页「撤销已发」：这节的归档记「撤销」、文件夹改名留着；资料回到这节第一次「已发」之前（发之后又被改过的不动）。"""
    if not isinstance(key, str) or key.count("|") != 1:
        raise bad("请求无效")
    key, day, student = check_key(key)
    ensure_schema(conn)
    with flock("archive"):
        rows = [r for r in conn.execute("SELECT * FROM archives WHERE key=? ORDER BY id", (key,))]
        chain: List[Any] = []
        for r in rows:
            if r["action"] in ("sent", "import"):
                chain.append(r)
            elif r["action"] == "undo":
                chain = []
        _, items = group_items(conn, key)
        kept, reverted = [], []
        first_before: Dict[str, Any] = {}
        last_after: Dict[str, Any] = {}
        legacy = any(r["action"] == "import" for r in chain)
        for r in chain:
            for i, v in (_l(r["before"], {}) or {}).items():
                first_before.setdefault(i, v)
            for i, v in (_l(r["after"], {}) or {}).items():
                last_after[i] = v
        folder = chain[-1]["folder"] if chain else None

        def go(c):
            for x in items:
                r = _state(c, x["id"])
                now = {"status": r["status"], "sentTo": _l(r["sent_to"], [])}
                if x["id"] in first_before and not legacy:
                    if now != last_after.get(x["id"]):
                        kept.append(x["id"])
                        continue
                    target = first_before[x["id"]]
                else:
                    # 导进来的老归档、或者没有「发之前」的记录：照老课达（sentTo 去掉这个人，已发家长 → 新）
                    if not (r["status"] == "已发家长" or student in now["sentTo"]):
                        continue
                    target = {"status": "新" if r["status"] == "已发家长" else r["status"],
                              "sentTo": [n for n in now["sentTo"] if n != student]}
                if target["status"] != now["status"]:
                    c.execute("UPDATE inbox_state SET status=?, updated_at=? WHERE id=?", (target["status"], now_iso(), x["id"]))
                    event(c, x["id"], "status", now["status"], target["status"], "撤销已发 " + key)
                if target["sentTo"] != now["sentTo"]:
                    c.execute("UPDATE inbox_state SET sent_to=?, updated_at=? WHERE id=?", (_j(target["sentTo"]), now_iso(), x["id"]))
                    event(c, x["id"], "sentTo", now["sentTo"], target["sentTo"], "撤销已发 " + key)
                reverted.append(x["id"])
            if chain:
                c.execute("INSERT INTO archives(key,action,at,folder,origin,source) VALUES(?,?,?,?,?,?)",
                          (key, "undo", bj_now().isoformat(timespec="seconds"), folder, "new", core.current_source()))
        write(conn, go)
        moved = None
        if folder and chain and chain[-1]["origin"] == "new":
            p = arch_dir(folder)
            try:
                if p.is_dir() and archive_root().resolve() in p.resolve().parents:
                    moved = _set_aside(p, "已撤销")
            except OSError:
                moved = None
        out = {"ok": True, "reverted": reverted, "kept": kept, "folder": moved}
        if kept:
            out["msg"] = "这条后来改过，没回退：" + "、".join(kept)
        return out


def arch_dir(stored: Optional[str]) -> Optional[Path]:
    """归档记录里存的文件夹是绝对路径；数据目录整个挪过（拷贝现场、从备份退回）时，按「archive/学生/课堂记录/那节」接到现在的 archive/ 下。"""
    if not stored:
        return None
    p = Path(stored)
    root = archive_root()
    if root == p or root in p.parents:
        return p
    parts = p.parts
    if len(parts) >= 4 and parts[-4] == "archive" and parts[-2] == "课堂记录":
        return root.joinpath(*parts[-3:])
    return p


def archive_path(conn: sqlite3.Connection, key: Any) -> Dict[str, Any]:
    key, _, _ = check_key(key)
    # 「已发」会先挪文件夹再提交数据库，两处要在同一次加锁期间查。
    with flock("archive", shared=True):
        cur = current_archives(conn).get(key)
        if cur is None:
            raise LessonsError(44, "这节课还没存档")
        p = arch_dir(cur["folder"])
        if p is None or not p.is_dir():
            raise LessonsError(44, "文件夹不在了")
        return {"key": key, "folder": str(p), "at": cur["at"], "files": len(_l(cur["files"], []))}


# ====================================================================== 改名 / 合并（F6 的 student rename|merge 里调）

def move_student(conn: sqlite3.Connection, a: str, b: str) -> Dict[str, int]:
    """同一事务里：条目学生、sentTo、归档 key、不用传 key 从 a 换成 b（留历史）。"""
    if not has_schema(conn):
        return {"inbox": 0}
    n = 0
    for r in conn.execute("SELECT s.id, s.students, s.sent_to, i.students AS orig FROM inbox_state s JOIN inbox_items i ON i.id=s.id").fetchall():
        st = _l(r["students"]) or _l(r["orig"], [])
        to = _l(r["sent_to"], [])
        if a in st:
            new = []
            for x in st:
                y = b if x == a else x
                if y not in new:
                    new.append(y)
            conn.execute("UPDATE inbox_state SET students=?, updated_at=? WHERE id=?", (_j(new), now_iso(), r["id"]))
            event(conn, r["id"], "students", st, new, "改名 / 合并 %s→%s" % (a, b))
            n += 1
        if a in to:
            new_to = sorted({b if x == a else x for x in to})
            conn.execute("UPDATE inbox_state SET sent_to=?, updated_at=? WHERE id=?", (_j(new_to), now_iso(), r["id"]))
            event(conn, r["id"], "sentTo", to, new_to, "改名 / 合并 %s→%s" % (a, b))
    for r in conn.execute("SELECT * FROM inbox_missing").fetchall():
        day, st = r["key"].split("|", 1)
        if st == a:
            nk = day + "|" + b
            conn.execute("DELETE FROM inbox_missing WHERE key=?", (r["key"],))
            conn.execute("INSERT OR IGNORE INTO inbox_missing(key,status,reason,at) VALUES(?,?,?,?)", (nk, r["status"], r["reason"], r["at"]))
            event(conn, "missing:" + r["key"], "key", r["key"], nk, "改名 / 合并 %s→%s" % (a, b))
    cur = current_archives(conn)
    for k, r in cur.items():
        day, st = k.split("|", 1)
        if st == a:
            nk = day + "|" + b
            if nk in cur:
                continue
            conn.execute("INSERT INTO archives(key,action,at,text,files,folder,before,after,origin,source,extra) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                         (nk, r["action"], r["at"], r["text"], r["files"], r["folder"], r["before"], r["after"], r["origin"],
                          core.current_source(), _j({"renamed_from": k})))
            conn.execute("INSERT INTO archives(key,action,at,folder,origin,source,extra) VALUES(?,?,?,?,?,?,?)",
                         (k, "undo", now_iso(), r["folder"], "rename", core.current_source(), _j({"renamed_to": nk})))
    return {"inbox": n}


# ====================================================================== 手机传来的条目：拍摄时间、种类、学生（phone.py 用）

def _when(name: str, side: Dict[str, Any], p: Path) -> dt.datetime:
    """老课达 收件箱.when：先用文件名里手机记下的当地时间；再用旁注的 date（按北京时间算）；最后才用文件时间。"""
    m = re.search(r"_(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})-(\d{2})_", name)
    if m:
        try:
            return dt.datetime.fromisoformat("%s %s:%s:%s" % m.groups())
        except ValueError:
            pass
    v = side.get("date")
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(core.BJ_TZ)
    except Exception:  # noqa: BLE001
        tz = dt.timezone(dt.timedelta(hours=8))
    try:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return dt.datetime.fromtimestamp(APPLE_EPOCH + v, tz).replace(tzinfo=None)
        if isinstance(v, str):
            return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).astimezone(tz).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        pass
    return dt.datetime.fromtimestamp(p.stat().st_mtime, tz).replace(tzinfo=None)


def _kind(p: Path, side: Dict[str, Any]) -> str:
    ext = p.suffix.lower()
    k = side.get("kind")
    if k == "voice-note" or ext in AUDIO:
        return "voice"
    if k == "text-note" or ext in TEXT:
        return "text"
    if ext in VIDEO:
        return "video"
    if ext in PHOTO:
        return "photo"
    return "other"


def _side_students(side: Dict[str, Any], p: Path) -> List[str]:
    found = [s.get("name") for s in (side.get("students") or ([side["student"]] if side.get("student") else []))
             if isinstance(s, dict) and s.get("name")]
    return [OLD_NAMES.get(n, n) for n in (found or [p.name.split("_")[0]])]


# ====================================================================== 相机导入（照老课达 相机导入.py；卡上一个字节不写）

CAM_VIDEO = {".mp4", ".mov", ".mts", ".m4v"}
CAM_PHOTO = {".jpg", ".jpeg", ".arw", ".heif", ".hif", ".heic"}
MARGIN = dt.timedelta(minutes=10)
JOB: Dict[str, Any] = {"running": False}
JOB_LOCK = threading.Lock()


def volumes_root() -> Path:
    return Path(os.environ.get("LESSONS_VOLUMES_ROOT") or "/Volumes")


def volumes() -> List[Path]:
    out = []
    root = volumes_root()
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return out
    for v in entries:
        try:
            if v.is_symlink() or not v.is_dir():
                continue
            if (v / "DCIM").is_dir() or (v / "PRIVATE" / "M4ROOT").is_dir() or (v / "PRIVATE" / "AVCHD").is_dir():
                out.append(v)
        except OSError:
            continue
    return out


def volume(name: Any) -> Path:
    if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
        raise bad("没找到这张卡，可能已经拔出")
    for v in volumes():
        if v.name == name:
            return v
    raise bad("没找到这张卡，可能已经拔出")


def exif_time(path: Path) -> Optional[dt.datetime]:
    try:
        with open(path, "rb") as f:
            raw = f.read(512 * 1024)
    except OSError:
        return None
    base = None
    if raw[:2] == b"\xff\xd8":
        i = 2
        while i + 4 < len(raw) and raw[i] == 0xFF:
            marker, size = raw[i + 1], struct.unpack(">H", raw[i + 2:i + 4])[0]
            if marker == 0xE1 and raw[i + 4:i + 10] == b"Exif\x00\x00":
                base = i + 10
                break
            i += 2 + size
    elif raw[:4] in (b"II*\x00", b"MM\x00*"):
        base = 0
    if base is None:
        return None
    tiff = raw[base:]
    if len(tiff) < 8:
        return None
    e = "<" if tiff[:2] == b"II" else ">"

    def ifd(off):
        out = {}
        if off + 2 > len(tiff):
            return out
        n = struct.unpack(e + "H", tiff[off:off + 2])[0]
        for k in range(n):
            p = off + 2 + 12 * k
            if p + 12 > len(tiff):
                break
            tag, typ, cnt = struct.unpack(e + "HHI", tiff[p:p + 8])
            val = tiff[p + 8:p + 12]
            if typ == 2:
                o = struct.unpack(e + "I", val)[0] if cnt > 4 else None
                out[tag] = (tiff[o:o + cnt] if o is not None else val[:cnt]).split(b"\x00")[0].decode("ascii", "ignore")
            elif typ == 4:
                out[tag] = struct.unpack(e + "I", val)[0]
        return out
    try:
        first = ifd(struct.unpack(e + "I", tiff[4:8])[0])
        sub = ifd(first[0x8769]) if 0x8769 in first else {}
        text = sub.get(0x9003) or sub.get(0x9004) or first.get(0x0132)
        return dt.datetime.strptime(text.strip(), "%Y:%m:%d %H:%M:%S") if text else None
    except Exception:  # noqa: BLE001
        return None


def sony_xml_time(path: Path) -> Optional[dt.datetime]:
    xml = path.with_name(path.stem + "M01.XML")
    if not xml.is_file():
        xml = path.with_name(path.stem + "M01.xml")
    try:
        m = re.search(r'CreationDate\s+value="(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)', xml.read_text(errors="ignore"))
    except OSError:
        return None
    return dt.datetime.fromisoformat(m[1]) if m else None


def shot_time(path: Path) -> Tuple[dt.datetime, str]:
    t = sony_xml_time(path) if path.suffix.lower() in CAM_VIDEO else exif_time(path)
    return (t, "相机记录") if t else (dt.datetime.fromtimestamp(path.stat().st_mtime), "文件时间")


def thumb_of(path: Path, vol: Path) -> Optional[str]:
    if path.suffix.lower() in CAM_VIDEO:
        t = vol / "PRIVATE" / "M4ROOT" / "THMBNL" / (path.stem + "T01.JPG")
        return str(t.relative_to(vol)) if t.is_file() else None
    return str(path.relative_to(vol)) if path.suffix.lower() in (".jpg", ".jpeg") else None


def media_files(vol: Path):
    for r in (vol / "PRIVATE" / "M4ROOT" / "CLIP", vol / "DCIM", vol / "PRIVATE" / "AVCHD"):
        if not r.is_dir():
            continue
        for f in sorted(r.rglob("*")):
            if f.is_file() and not f.name.startswith(".") and f.suffix.lower() in CAM_VIDEO | CAM_PHOTO:
                yield f


def match(t: dt.datetime, w: Weeks) -> List[Dict[str, Any]]:
    inside, near = [], []
    for r in w.of(t.date().isoformat()):
        a = dt.datetime.combine(t.date(), dt.time.fromisoformat(r["start"]))
        b = dt.datetime.combine(t.date(), dt.time.fromisoformat(r["end"]))
        hit = {"course": r["course"], "time": r["start"] + "–" + r["end"], "students": r["students"]}
        if a <= t < b:
            inside.append(hit)
        elif a - MARGIN <= t <= b + MARGIN:
            near.append(hit)
    return inside or near


def key_of(path: Path) -> str:
    st = path.stat()
    return hashlib.sha1(("%s|%d|%d" % (path.name, st.st_size, int(st.st_mtime))).encode()).hexdigest()[:16]


def imported_keys(conn: sqlite3.Connection) -> set:
    if not core.has_table(conn, "inbox_items"):
        return set()
    return {r["id"][7:] for r in conn.execute("SELECT id FROM inbox_items WHERE id LIKE 'camera/%'")}


def camera_list(conn: sqlite3.Connection) -> Dict[str, Any]:
    return {"volumes": [v.name for v in volumes()], "job": {k: v for k, v in JOB.items()}}


def camera_scan(conn: sqlite3.Connection, volume_name: Any, offset: Any = 0) -> Dict[str, Any]:
    vol = volume(volume_name)
    try:
        off_min = int(offset or 0)
    except (TypeError, ValueError):
        raise bad("偏移不对")
    off = dt.timedelta(minutes=off_min)
    if abs(off) > dt.timedelta(days=400):
        raise bad("偏移太大")
    now = bj_now()
    monday = now.date() - dt.timedelta(days=now.date().weekday())
    since = monday - dt.timedelta(days=7)
    w = Weeks(conn)
    done = imported_keys(conn)
    files = []
    for f in media_files(vol):
        raw, source = shot_time(f)
        t = raw + off
        k = key_of(f)
        m = match(t, w) if t.date() >= since else []
        files.append({"path": str(f.relative_to(vol)), "name": f.name, "kind": "video" if f.suffix.lower() in CAM_VIDEO else "photo",
                      "size": f.stat().st_size, "shot": t.isoformat(timespec="seconds"), "source": source, "lessons": m,
                      "students": m[0]["students"] if len(m) == 1 else [], "mark": None, "thumb": thumb_of(f, vol),
                      "imported": k in done, "recent": t.date() >= since, "future": t > now + dt.timedelta(minutes=30)})
    recent = [x for x in files if x["recent"]]
    this_week = [x for x in recent if x["shot"][:10] >= str(monday)]
    matched = [x for x in recent if x["lessons"]]
    checks = []
    if not files:
        checks.append("这张卡上没有找到视频或照片，是不是插错卡了？")
    elif not this_week:
        checks.append("卡上没有这一周（%s 起）拍的视频照片。是不是插错卡了？或者相机时间不准？最新一个是 %s 拍的。" % (
            monday.strftime("%m/%d"), max(x["shot"] for x in files)[:16].replace("T", " ")))
    if any(x["future"] for x in files):
        checks.append("有 %d 个文件的拍摄时间比现在还晚，相机时间大概不准。" % sum(x["future"] for x in files))
    suggest = None
    if recent and len(matched) < len(recent) * 0.5 or (files and not this_week):
        suggest = suggest_offset(vol, off, len(matched), w)
    if suggest:
        checks.append("试试相机时间 %s：能对上课的从 %d 个变成 %d 个。" % (suggest["label"], len(matched), suggest["matched"]))
    return {"volume": vol.name, "offset": int(off.total_seconds() // 60), "now": now.isoformat(timespec="minutes"), "since": str(since),
            "files": files, "older": len(files) - len(recent), "checks": checks, "suggest": suggest, "store": "新课达媒体库"}


def suggest_offset(vol: Path, current: dt.timedelta, best_now: int, w: Weeks) -> Optional[Dict[str, Any]]:
    times = [shot_time(f)[0] for f in media_files(vol)][-200:]
    if not times:
        return None
    best = None
    for h in range(-48, 49):
        off = dt.timedelta(hours=h)
        if off == current:
            continue
        n = sum(1 for t in times if match(t + off, w))
        if n > best_now and (not best or n > best["matched"]):
            best = {"minutes": h * 60, "matched": n, "label": "不调整（改回 0）" if h == 0 else ("往后 " if h > 0 else "往前 ") + str(abs(h)) + " 小时"}
    return best


def camera_plan(conn: sqlite3.Connection, volume_name: Any, items: Any) -> Tuple[Path, List[Tuple[Path, List[str], dt.datetime, str]]]:
    vol = volume(volume_name)
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except ValueError:
            raise bad("items 要是 JSON 数组")
    if not isinstance(items, list) or not items:
        raise bad("请先勾选要导入的")
    if len(items) > 500:
        raise bad("一次最多导 500 个")
    names = set(roster(conn))
    plan = []
    for x in items:
        if not isinstance(x, dict):
            raise bad("请先勾选要导入的")
        rel = str(x.get("path", ""))
        if not rel or rel.startswith("/") or ".." in rel.split("/") or "\x00" in rel:
            raise bad("找不到卡上的文件：" + rel[:80])
        p = (vol / rel).resolve()
        if vol.resolve() not in p.parents or not p.is_file():
            raise bad("找不到卡上的文件：" + rel[:80])
        people = x.get("students")
        if not isinstance(people, list) or not people or any(n not in names for n in people):
            raise bad(p.name + "：请先选学生")
        try:
            shot = dt.datetime.fromisoformat(str(x.get("shot")))
        except ValueError:
            raise bad(p.name + "：拍摄时间不对")
        plan.append((p, [str(n) for n in people], shot, "video" if p.suffix.lower() in CAM_VIDEO else "photo"))
    need = sum(p[0].stat().st_size for p in plan)
    if free_bytes(data_dir()) < need + SPACE_MARGIN:
        raise LessonsError(core.EXIT_ERR, "磁盘剩余空间不够这一批（要 %d MB 再加 2 GB），一个也没拷" % (need // 2 ** 20))
    return vol, plan


def camera_start(plan: List[Tuple[Path, List[str], dt.datetime, str]]) -> None:
    with JOB_LOCK:
        if JOB.get("running"):
            raise bad("上一批还在复制，请等它完成")
        JOB.clear()
        JOB.update(running=True, total=sum(p[0].stat().st_size for p in plan), done=0, count=len(plan), copied=0, current="", errors=[])


def camera_copy_all(conn_factory, plan: List[Tuple[Path, List[str], dt.datetime, str]], source: str) -> Dict[str, Any]:
    """一个一个拷：卡上流式读 → 临时名 → 算 sha256 进媒体库 → 登记条目（同一个文件第二次导就跳过）。"""
    try:
        for src, people, shot, kind in plan:
            JOB["current"] = src.name
            tmp = None
            try:
                k = key_of(src)
                conn = conn_factory()
                try:
                    if conn.execute("SELECT 1 FROM inbox_items WHERE id=?", ("camera/" + k,)).fetchone() if has_schema(conn) else None:
                        JOB["done"] += src.stat().st_size
                        JOB["copied"] += 1
                        continue
                finally:
                    conn.close()
                tmpdir = media_root() / ".tmp"
                _mkdir(media_root())
                _mkdir(tmpdir)
                tmp = tmpdir / ("cam-" + secrets.token_hex(8))
                with open(src, "rb") as a, open(tmp, "wb") as b:
                    while True:
                        chunk = a.read(8 << 20)
                        if not chunk:
                            break
                        b.write(chunk)
                        JOB["done"] += len(chunk)
                    b.flush()
                    os.fsync(b.fileno())
                conn = conn_factory()
                try:
                    old = dict(core.CURRENT)
                    core.CURRENT["source"] = source
                    try:
                        sha = land(conn, tmp, ext_of(src.name), kind, src.name, "camera")
                        size = media_file(conn, sha).stat().st_size

                        def go(c):
                            if c.execute("SELECT 1 FROM inbox_items WHERE id=?", ("camera/" + k,)).fetchone():
                                return
                            c.execute("INSERT INTO inbox_items(id,note_id,sha256,kind,students,shot_at,size,device,text,origin,added_at,extra)"
                                      " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                      ("camera/" + k, None, sha, kind, _j(people), shot.isoformat(timespec="seconds"), size, "相机", "",
                                       "camera", now_iso(), _j({"card_name": src.name})))
                            c.execute("INSERT INTO inbox_state(id,sha256,students,status,sent_to,text,updated_at) VALUES(?,?,?,?,?,?,?)",
                                      ("camera/" + k, sha, _j(people), "新", "[]", "", now_iso()))
                            event(c, "camera/" + k, "import", None, {"students": people}, "相机导入")
                        write(conn, go)
                    finally:
                        core.CURRENT.update(old)
                finally:
                    conn.close()
                JOB["copied"] += 1
            except Exception as e:  # noqa: BLE001
                msg = e.message if isinstance(e, LessonsError) else (e.strerror if isinstance(e, OSError) and e.strerror else str(e))
                JOB["errors"].append(src.name + "：" + str(msg))
            finally:
                if tmp is not None and tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
    finally:
        JOB["running"] = False
        JOB["current"] = ""
    return {k: v for k, v in JOB.items()}


def camera_file(volume_name: Any, rel: Any) -> Path:
    vol = volume(volume_name)
    rel = str(rel or "")
    if not rel or rel.startswith("/") or ".." in rel.split("/") or "\x00" in rel:
        raise bad("找不到卡上的文件")
    p = (vol / rel).resolve()
    if vol.resolve() not in p.parents or not p.is_file():
        raise bad("找不到卡上的文件")
    return p

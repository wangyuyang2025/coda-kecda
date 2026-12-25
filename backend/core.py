from __future__ import annotations

# 新课达核心：数据库、课时规则（完整重放）、排课。只用标准库。
# 课时规则见 ../README.md「名词和式子」。

import datetime as dt
import json
import os
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

VERSION = "3.6.0"   # 3.5.0 对账只报新冒出来的、带着能直接处理的清单（open）、办过的能认（--ack）；schedule move 碰到这周已记课的，这周不动、下周起生效；3.4.0 试算（try：在账本副本上跑一遍，说出改前改后，真账本不写）、schedule add/move/remove 走整表保存（从本周一起生效）、命令行时区默认北京；3.0.0 按五步重做（launchd 常驻、对账进收件台、去掉切换退回和 bedrock 旁支）；3.1.0 加「管理」钥匙（S6）；3.2.0 去掉从老课达导入、Dock 开课达 App（S7）；3.2.1 /v1/pair 回复带 role；3.3.0 引擎备课（prep.py：prep 命令组、/v1/prep 三个接口）；3.3.1 恢复 3.2.0 误删的补记一节、批量补记、改起点（接口回 200 却不写）
EXIT_ERR, EXIT_INPUT, EXIT_TESTGUARD = 1, 2, 4
HERE = Path(__file__).resolve().parent
KINDS = ("opening", "payment", "lesson", "leave", "noshow", "adjust", "void")
CONSUME = ("lesson", "noshow")
RECHARGE = ("opening", "payment")
DAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
INSERT OR IGNORE INTO meta VALUES('schema_version','1');
CREATE TABLE IF NOT EXISTS students(
  name TEXT PRIMARY KEY, paused_since TEXT, in_roster INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'cli');
CREATE TABLE IF NOT EXISTS courses(
  id TEXT PRIMARY KEY, name TEXT, students TEXT NOT NULL, day TEXT NOT NULL,
  start TEXT NOT NULL, end TEXT NOT NULL, teacher TEXT, units INTEGER NOT NULL DEFAULT 1,
  dual TEXT, removed INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'cli');
CREATE TABLE IF NOT EXISTS week_changes(
  week TEXT NOT NULL, id TEXT NOT NULL, type TEXT NOT NULL, course TEXT, name TEXT, students TEXT,
  day TEXT, start TEXT, end TEXT, teacher TEXT, units INTEGER, note TEXT,
  source TEXT NOT NULL DEFAULT 'cli', PRIMARY KEY(week, id));
CREATE TABLE IF NOT EXISTS ledger(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE, student TEXT NOT NULL,
  kind TEXT NOT NULL, date TEXT NOT NULL, units INTEGER, delta INTEGER NOT NULL,
  time TEXT, course TEXT, teacher TEXT, note TEXT, target TEXT,
  created_at TEXT, sort_ts TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'cli', raw TEXT);
CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger
  BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger
  BEGIN SELECT RAISE(ABORT, 'ledger is append-only'); END;
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, student TEXT NOT NULL, date TEXT NOT NULL, text TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'cli', source_key TEXT UNIQUE, created_at TEXT, extra TEXT);
CREATE TABLE IF NOT EXISTS note_files(
  note_id INTEGER NOT NULL REFERENCES notes(id), path TEXT NOT NULL, sha256 TEXT NOT NULL,
  PRIMARY KEY(note_id, path));
CREATE TABLE IF NOT EXISTS packages(
  id TEXT PRIMARY KEY, student TEXT NOT NULL, start TEXT, end TEXT, per_week INTEGER, note TEXT,
  weeks TEXT, source TEXT NOT NULL DEFAULT 'import');
"""


class LessonsError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def bad(msg: str) -> LessonsError:
    return LessonsError(EXIT_INPUT, msg)


def testing() -> bool:
    """LESSONS_TEST=1：测试模式，碰真账本、真旧课达一律退出码 4。"""
    return os.environ.get("LESSONS_TEST") == "1"


# 真账本：发布版程序在 workflows/lessons/programs，账本在旁边的 data/。测试模式下这两处都不许碰。
REAL_DATA = Path.home() / ".coda-web"


def real_data_dir() -> Path:
    return REAL_DATA


def _real_dirs() -> List[Path]:
    out = []
    for d in (real_data_dir(), REAL_DATA):
        try:
            out.append(d.resolve())
        except OSError:
            pass
    return out


# 谁记的：命令行 'cli'，手机服务在处理请求时临时改成 'phone:<编号>'（服务里一把锁串行，见 server.py）
CURRENT = {"source": "cli"}


def current_source() -> str:
    return CURRENT["source"]


def trial_dir() -> Path:
    return real_data_dir() / "trial"


def server_data_dir(real: bool = False) -> Path:
    """服务、配对、启动项用的数据文件夹：LESSONS_DATA 优先；否则默认测试库 data/trial/，--real 才是真库。"""
    env = os.environ.get("LESSONS_DATA")
    if env:
        return Path(env).expanduser()
    return real_data_dir() if real else trial_dir()


def data_dir() -> Path:
    env = os.environ.get("LESSONS_DATA")
    d = Path(env).expanduser() if env else real_data_dir()
    if testing():
        dd = d.resolve()
        for rd in _real_dirs():
            if dd == rd or rd in dd.parents or dd in rd.parents:
                raise LessonsError(EXIT_TESTGUARD, f"测试模式不碰真数据：{d}")
    return d


def guard_real_path(path: Path) -> None:
    """测试模式：来源在真数据文件夹里就拦（退出码 4）。"""
    p = Path(path).resolve()
    for rd in _real_dirs():
        if p == rd or rd in p.parents:
            raise LessonsError(EXIT_TESTGUARD, f"测试模式不碰真数据：{path}")


def db_path() -> Path:
    return data_dir() / "lessons.db"


def connect(create: bool = False) -> sqlite3.Connection:
    p = db_path()
    if not p.exists():
        if not create:
            raise LessonsError(EXIT_ERR, f"还没有数据库 {p}；先 import 或记一条再用")
        p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists() and not os.access(str(p), os.W_OK):
        # F5：库文件只读（权限）→ 只读打开、不建表，读命令照常；写命令会报「账本是只读的」
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn
    conn = sqlite3.connect(str(p), isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    if not _schema_complete(conn):      # F16：表都在就别再跑建表脚本——CREATE IF NOT EXISTS 也要写锁，库被别人锁着时每一个读都会被拖到超时
        conn.executescript(SCHEMA)
    return conn


_SCHEMA_OBJS = re.findall(r"CREATE\s+(?:UNIQUE\s+)?(?:TABLE|TRIGGER|INDEX)\s+IF NOT EXISTS\s+(\w+)", SCHEMA)


def _schema_complete(conn: sqlite3.Connection) -> bool:
    """SCHEMA 里的表、触发器、索引都已经在、meta 里有 schema_version：true（只读检查，不要写锁）。"""
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        return all(n in have for n in _SCHEMA_OBJS) and \
            conn.execute("SELECT 1 FROM meta WHERE key='schema_version'").fetchone() is not None
    except sqlite3.Error:
        return False


# ---------- 校验小工具 ----------

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def check_date(s: str, label: str = "日期") -> str:
    if not s or not DATE_RE.match(s):
        raise bad(f"{label}要写 YYYY-MM-DD：{s!r}")
    try:
        dt.date.fromisoformat(s)
    except ValueError:
        raise bad(f"{label}不是真日期：{s!r}")
    return s


def check_time(s: str, label: str = "时间") -> str:
    if not s or not TIME_RE.match(s):
        raise bad(f"{label}要写 HH:MM（24 小时制）：{s!r}")
    return s


def check_span(start: str, end: str) -> None:
    check_time(start, "开始时间")
    check_time(end, "结束时间")
    if end <= start:
        raise bad(f"结束时间要晚于开始时间：{start}-{end}")


def monday_of(s: str) -> str:
    d = dt.date.fromisoformat(check_date(s, "周"))
    return (d - dt.timedelta(days=d.weekday())).isoformat()


def today_str() -> str:
    """今天 = 北京今天（命令行和服务一个算法；测试模式可以用 LESSONS_FAKE_TODAY 造日子）。"""
    return bj_today()


# ---------- 学生 ----------

def student_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM students WHERE name=?", (name,)).fetchone() is not None


def need_student(conn: sqlite3.Connection, name: str) -> None:
    if not name or not student_exists(conn, name):
        raise bad(f"没有这个学生：{name!r}（先 student add）")


def utc_key(created_at: Optional[str]) -> str:
    """createdAt 换成 UTC 的可比字符串；没有或解析不了 → ''。"""
    if not created_at:
        return ""
    try:
        d = dt.datetime.fromisoformat(created_at)
    except ValueError:
        return ""
    if d.tzinfo is None:
        d = d.astimezone()
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------- 流水 ----------

def tx_units(t: sqlite3.Row) -> int:
    """课时数：units；没有按 |delta|；再没有按 1（只用于上课、旷课、请假）。"""
    if t["units"] is not None:
        return int(t["units"])
    if t["delta"]:
        return abs(int(t["delta"]))
    return 1


def ledger_rows(conn: sqlite3.Connection, student: Optional[str] = None) -> List[sqlite3.Row]:
    sql = "SELECT * FROM ledger"
    args: tuple = ()
    if student is not None:
        sql += " WHERE student=?"
        args = (student,)
    return conn.execute(sql + " ORDER BY date, sort_ts, seq", args).fetchall()


def voided_ids(rows: List[sqlite3.Row]) -> set:
    return {r["target"] for r in rows if r["kind"] == "void" and r["target"]}


def effective(rows: List[sqlite3.Row]) -> List[sqlite3.Row]:
    v = voided_ids(rows)
    return [r for r in rows if r["kind"] != "void" and r["id"] not in v]


def replay(rows: List[sqlite3.Row]) -> Dict[str, Any]:
    """一个学生的课时：从全部有效流水完整重放，不存中间结果。

    rows = 这个学生的全部流水（含 void），已按 date、sort_ts、seq 排好。
    """
    eff = effective(rows)
    first = next((i for i, r in enumerate(eff) if r["kind"] in RECHARGE), None)
    out: Dict[str, Any] = {
        "has_start": first is not None, "period_start": None, "base": None, "used": 0,
        "leave_units": 0, "leave_into": 0, "unleft": 0, "pending": 0, "remaining": None,
        "cleared": [], "cleared_total": 0, "pre_start": [], "leaves": [], "periods": 0,
        "effective_count": len(eff),
    }
    if first is None:
        return out
    # 起点前的流水算进第一期：把第一次充值挪到最前面，原来排在它前面的流水跟在后面
    order = [eff[first]] + eff[:first] + eff[first + 1:]
    out["pre_start"] = [{"id": r["id"], "kind": r["kind"], "date": r["date"],
                         "units": abs(int(r["delta"])) if r["kind"] == "adjust" else tx_units(r)}
                        for r in eff[:first]]
    R = P = 0
    base = used = lv = lin = unleft = 0
    leaves: List[Dict[str, Any]] = []
    periods = 0
    for idx, r in enumerate(order):
        k = r["kind"]
        if k in RECHARGE:
            if periods > 0 and P:
                out["cleared"].append({"date": r["date"], "units": P, "id": r["id"]})
                out["cleared_total"] += P
            amount = int(r["delta"])
            periods += 1
            P = 0
            R = R + amount
            base, used, lv, lin, unleft, leaves = R, 0, 0, 0, 0, []
            out["period_start"] = r["date"]
            continue
        if k == "adjust":
            d = int(r["delta"])
            R += d
            base += d
        elif k == "leave":
            u = tx_units(r)
            into = min(u, max(R, 0))
            R -= into
            P += into
            lv += u
            lin += into
            unleft += u - into
            leaves.append({"id": r["id"], "date": r["date"], "units": u, "into": into, "unleft": u - into})
        elif k in CONSUME:
            u = tx_units(r)
            used += u
            m = min(u, max(R, 0))
            R -= m
            u -= m
            m = min(u, P)
            P -= m
            u -= m
            R -= u
    out.update(base=base, used=used, leave_units=lv, leave_into=lin, unleft=unleft,
               pending=P, remaining=R, leaves=leaves, periods=periods)
    return out


def old_balance(rows: List[sqlite3.Row]) -> int:
    """旧课达 rawBalance 口径：该学生全部流水 delta 之和（撤销条自己带反向 delta）。"""
    return sum(int(r["delta"]) for r in rows)


def old_balance_effective(rows: List[sqlite3.Row]) -> int:
    return sum(int(r["delta"]) for r in effective(rows))


def student_state(conn: sqlite3.Connection, name: str) -> Dict[str, Any]:
    rows = ledger_rows(conn, name)
    s = replay(rows)
    s["student"] = name
    s["total"] = (s["remaining"] + s["pending"]) if s["has_start"] else None
    s["old_balance"] = old_balance(rows)
    srow = conn.execute("SELECT paused_since FROM students WHERE name=?", (name,)).fetchone()
    s["paused"] = srow["paused_since"] if srow else None
    return s


def all_states(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    names = [r["name"] for r in conn.execute("SELECT name FROM students ORDER BY name")]
    by: Dict[str, List[sqlite3.Row]] = {n: [] for n in names}
    for r in ledger_rows(conn):
        by.setdefault(r["student"], []).append(r)
    paused = {r["name"]: r["paused_since"] for r in conn.execute("SELECT name, paused_since FROM students")}
    out = []
    for n in names:
        s = replay(by[n])
        s["student"] = n
        s["total"] = (s["remaining"] + s["pending"]) if s["has_start"] else None
        s["old_balance"] = old_balance(by[n])
        s["paused"] = paused.get(n)
        out.append(s)
    return out


def new_tx_id() -> str:
    return "tx-" + uuid.uuid4().hex[:12]


def add_tx(conn: sqlite3.Connection, student: str, kind: str, date: str, *, units: Optional[int] = None,
           delta: int = 0, time: Optional[str] = None, course: Optional[str] = None,
           teacher: Optional[str] = None, note: Optional[str] = None, target: Optional[str] = None,
           source: Optional[str] = None, tid: Optional[str] = None, created_at: Optional[str] = None,
           raw: Optional[str] = None) -> str:
    tid = tid or new_tx_id()
    ca = created_at or now_iso()
    conn.execute(
        "INSERT INTO ledger(id,student,kind,date,units,delta,time,course,teacher,note,target,created_at,sort_ts,source,raw)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, student, kind, date, units, delta, time, course, teacher, note, target, ca, utc_key(ca), source or current_source(), raw))
    return tid


# ---------- 排课 ----------

# ---- F5：固定课表按周留版本（改固定课表只从北京本周起生效，过去的周照当时的课表） ----
EXIT_CONFLICT = 5
COLORS = ("red", "orange", "yellow", "green", "cyan", "blue", "purple")
ID_RE = re.compile(r"^[\w-]{1,80}$")
COURSE_COLS = ("id", "name", "students", "day", "start", "end", "teacher", "units", "dual", "removed", "source")


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})"))


def ensure_schedule_schema(conn: sqlite3.Connection) -> None:
    """只在写课表的命令和服务起来时调：week_changes 加 dual 列、建 course_versions。只读命令不调（不改库文件）。"""
    if not has_col(conn, "week_changes", "dual"):
        try:
            conn.execute("ALTER TABLE week_changes ADD COLUMN dual TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):     # 两个进程同时第一次写：另一个刚加上
                raise
    conn.execute("CREATE TABLE IF NOT EXISTS course_versions(until_week TEXT PRIMARY KEY, rows TEXT NOT NULL, at TEXT, source TEXT)")


def course_row(r: Any) -> Dict[str, Any]:
    d = dict(r)
    return {k: d.get(k) for k in COURSE_COLS}


def all_course_rows(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    return [course_row(r) for r in conn.execute("SELECT * FROM courses ORDER BY id")]


def fixed_rows_for_week(conn: sqlite3.Connection, mon: str) -> List[Dict[str, Any]]:
    """那一周用的固定课表（全部行，含 removed）：版本表里 until_week 比这周大的最小那份；没有就是现在的 courses。"""
    if has_table(conn, "course_versions"):
        v = conn.execute("SELECT rows FROM course_versions WHERE until_week>? ORDER BY until_week LIMIT 1", (mon,)).fetchone()
        if v:
            return [course_row(x) for x in json.loads(v["rows"])]
    return all_course_rows(conn)


def load_dual(v: Any) -> Any:
    if v in (None, ""):
        return None
    try:
        return json.loads(v) if isinstance(v, str) else v
    except ValueError:
        return None


def week_courses(conn: sqlite3.Connection, week: str, base_rows: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """某一周（周一日期）的课：那一周用的固定课表 + 这一周的改动。每项带 date。
    base_rows：F9 待补按老课达当时的课表算时，拿那份旧课表代替固定课表（见 reports.gap_week）。"""
    mon = dt.date.fromisoformat(monday_of(week))
    rows = base_rows if base_rows is not None else fixed_rows_for_week(conn, mon.isoformat())
    base = {r["id"]: r for r in rows if not r["removed"]}
    items: List[Dict[str, Any]] = []
    changes = [dict(c) for c in conn.execute("SELECT * FROM week_changes WHERE week=? ORDER BY rowid", (mon.isoformat(),))]
    cancelled = {c["course"] for c in changes if c["type"] == "cancel"}
    moved = {c["course"]: c for c in changes if c["type"] == "move"}
    for cid, c in base.items():
        if cid in cancelled:
            continue
        day, start, end, teacher = c["day"], c["start"], c["end"], c["teacher"]
        tag = changed = was = None
        if cid in moved:
            m = moved[cid]
            day, start, end = m["day"] or day, m["start"] or start, m["end"] or end
            teacher = m["teacher"] or teacher
            tag, changed, was = "本周改时间", "move", {"day": c["day"], "start": c["start"], "end": c["end"]}
        items.append({"course": cid, "name": c["name"], "students": json.loads(c["students"]), "day": day,
                      "start": start, "end": end, "teacher": teacher, "units": c["units"], "tag": tag,
                      "dual": load_dual(c["dual"]), "changed": changed, "was": was})
    for c in changes:
        if c["type"] == "add":
            items.append({"course": c["id"], "name": c["name"], "students": json.loads(c["students"] or "[]"),
                          "day": c["day"], "start": c["start"], "end": c["end"], "teacher": c["teacher"],
                          "units": c["units"] or 1, "tag": "本周加课", "dual": load_dual(c.get("dual")),
                          "changed": "add", "was": None})
    for it in items:
        di = DAYS.index(it["day"]) if it["day"] in DAYS else 0
        it["date"] = (mon + dt.timedelta(days=di)).isoformat()
    items.sort(key=lambda x: (x["date"], x["start"], x["course"]))
    return items


def cancelled_courses(conn: sqlite3.Connection, week: str) -> List[Dict[str, Any]]:
    mon = monday_of(week)
    return [dict(r) for r in conn.execute(
        "SELECT course, note FROM week_changes WHERE week=? AND type='cancel' ORDER BY rowid", (mon,))]


# ---------- F5：课程管理页要用的（整张固定课表、整周改动、这节记了没） ----------

RECORD_KINDS = ("lesson", "leave", "noshow")
RECORD_CN = {"lesson": "上课", "leave": "请假", "noshow": "旷课"}
WEEK_MIN = "2020-01-01"


def rev_of(obj: Any) -> str:
    import hashlib
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "nk-" + hashlib.sha256(raw).hexdigest()[:16]


def _content(r: Dict[str, Any]) -> Dict[str, Any]:
    return {k: r.get(k) for k in COURSE_COLS if k != "source"}


def fixed_revision(conn: sqlite3.Connection) -> str:
    return rev_of([_content(r) for r in all_course_rows(conn) if not r["removed"]])


def change_row(c: Dict[str, Any]) -> Dict[str, Any]:
    return {"id": c["id"], "type": c["type"], "course": c.get("course"), "name": c.get("name"),
            "students": json.loads(c["students"]) if c.get("students") else None, "day": c.get("day"),
            "start": c.get("start"), "end": c.get("end"), "teacher": c.get("teacher"), "units": c.get("units"),
            "dual": load_dual(c.get("dual")), "note": c.get("note")}


def week_changes_of(conn: sqlite3.Connection, mon: str) -> List[Dict[str, Any]]:
    return [change_row(dict(c)) for c in conn.execute("SELECT * FROM week_changes WHERE week=? ORDER BY rowid", (mon,))]


def week_revision(conn: sqlite3.Connection, mon: str) -> str:
    base = [_content(r) for r in fixed_rows_for_week(conn, mon) if not r["removed"]]
    return rev_of({"changes": sorted(week_changes_of(conn, mon), key=lambda x: x["id"]), "base": base})


def fixed_view(r: Dict[str, Any]) -> Dict[str, Any]:
    return {"course": r["id"], "name": r["name"], "students": json.loads(r["students"]), "day": r["day"],
            "start": r["start"], "end": r["end"], "teacher": r["teacher"], "units": r["units"], "dual": load_dual(r["dual"])}


def week_monday(s: Any, label: str = "周") -> str:
    """课程页用的周：要是周一、在 2020-01-01 到今天 + 2 年之间。"""
    if not isinstance(s, str) or not DATE_RE.match(s):
        raise bad(f"{label}要写 YYYY-MM-DD 的周一日期：{s!r}")
    try:
        d = dt.date.fromisoformat(s)
    except ValueError:
        raise bad(f"{label}不是真日期：{s!r}")
    if d.weekday() != 0:
        raise bad("每周从周一算起，请选周一的日期")
    hi = dt.date.fromisoformat(today_str()) + dt.timedelta(days=731)
    if s < WEEK_MIN or d > hi:
        raise bad(f"{label}超出范围（{WEEK_MIN} 到 {hi.isoformat()}）：{s}")
    return s


def record_rows(conn: sqlite3.Connection, start: str, end: str) -> List[sqlite3.Row]:
    """start–end（含）之间没撤的上课 / 请假 / 旷课流水。"""
    voided = {r["target"] for r in conn.execute("SELECT target FROM ledger WHERE kind='void' AND target IS NOT NULL")}
    return [r for r in conn.execute(
        "SELECT * FROM ledger WHERE date>=? AND date<=? AND kind IN ('lesson','leave','noshow') ORDER BY date, sort_ts, seq",
        (start, end)) if r["id"] not in voided]


def slot_records(recs: List[sqlite3.Row], student: str, date: str, course: str, fallback: bool = True) -> List[sqlite3.Row]:
    """这节这人记了什么：流水带课号的按课号认；没课号的（老流水）按学生 + 日期认。"""
    return [r for r in recs if r["student"] == student and r["date"] == date
            and (r["course"] == course or (fallback and not r["course"]))]


def slot_status(rs: List[sqlite3.Row]) -> Optional[str]:
    kinds = {r["kind"] for r in rs}
    for k in ("lesson", "noshow", "leave"):
        if k in kinds:
            return RECORD_CN[k]
    return None


def in_package(conn: sqlite3.Connection, student: str, date: str) -> bool:
    return any(p["start"] and p["end"] and p["start"] <= date <= p["end"]
               for p in conn.execute("SELECT start, end FROM packages WHERE student=?", (student,)))


def week_view(conn: sqlite3.Connection, week: str) -> Dict[str, Any]:
    """schedule show 的结果：原有 week / courses / cancelled，加 F5 的 booked、revision、changes、base。"""
    mon = monday_of(week)
    items = week_courses(conn, mon)
    sun = (dt.date.fromisoformat(mon) + dt.timedelta(days=6)).isoformat()
    recs = record_rows(conn, mon, sun)
    for it in items:
        b: Dict[str, Any] = {}
        pk = []
        for st in it["students"]:
            ip = in_package(conn, st, it["date"])
            if ip:
                pk.append(st)
            rs = slot_records(recs, st, it["date"], it["course"])
            if rs:
                b[st] = {"status": slot_status(rs), "tx": [{"id": r["id"], "kind": r["kind"]} for r in rs], "in_package": ip}
        it["booked"] = b
        it["in_package"] = pk
    base = [r for r in fixed_rows_for_week(conn, mon) if not r["removed"]]
    return {"week": mon, "courses": items, "cancelled": cancelled_courses(conn, mon),
            "revision": week_revision(conn, mon), "fixed_revision": fixed_revision(conn),
            "changes": week_changes_of(conn, mon), "base": [fixed_view(r) for r in base],
            "weeks_with_changes": [r["week"] for r in conn.execute("SELECT DISTINCT week FROM week_changes ORDER BY week")]}


# ---- 校验（照老课达 课表存取.validate、周调整存取.save） ----

def _minutes(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _names(v: Any, label: str) -> List[str]:
    if not isinstance(v, list) or not v or not all(isinstance(n, str) and 0 < len(n.strip()) <= 40 for n in v):
        raise bad(f"{label}学生姓名不对")
    out = [n.strip() for n in v]
    if len(set(out)) != len(out):
        raise bad(f"{label}学生姓名重复")
    return out


def _span(r: Dict[str, Any], label: str) -> None:
    if r.get("day") not in DAYS:
        raise bad(f"{label}：星期不对")
    s, e = r.get("start"), r.get("end")
    if not all(isinstance(v, str) and TIME_RE.match(v) for v in (s, e)) or _minutes(s) >= _minutes(e):
        raise bad(f"{label}：时间不对")


def _int12(v: Any) -> bool:
    return type(v) is int and v in (1, 2)


def _dual(v: Any, r: Dict[str, Any], label: str) -> Optional[Dict[str, Any]]:
    if v is None:
        return None
    if (not isinstance(v, dict) or type(v.get("minutes")) is not int
            or not 0 < v["minutes"] < _minutes(r["end"]) - _minutes(r["start"])
            or any(v.get(k) not in COLORS + ("both",) for k in ("left", "right"))):
        raise bad(f"{label}：双老师设置不对")
    return {"minutes": v["minutes"], "left": v["left"], "right": v["right"]}


def check_course(r: Any, label_default: str = "课") -> Dict[str, Any]:
    """一节课（固定课或临时加课）：学生、名字、周几、时间、老师颜色、课时 1/2、双师。"""
    if not isinstance(r, dict):
        raise bad("课表格式不对")
    names = _names(r.get("students"), "")
    name = r.get("name")
    if not isinstance(name, str) or not name.strip():
        raise bad("课程名称缺失")
    label = name
    _span(r, label)
    if r.get("teacher") not in COLORS:
        raise bad(f"{label}：老师设置不对")
    if not _int12(r.get("units")):
        raise bad(f"{label}：课时数只能是 1 或 2")
    return {"name": name, "students": names, "day": r["day"], "start": r["start"], "end": r["end"],
            "teacher": r["teacher"], "units": r["units"], "dual": _dual(r.get("dual"), r, label)}


def _ensure_students(conn: sqlite3.Connection, names: List[str], create: bool) -> List[str]:
    added = []
    for n in names:
        if student_exists(conn, n) or n in added:
            continue
        if not create:
            raise bad(f"没有这个学生：{n!r}（先 student add，或带 --create-students）")
        added.append(n)
    for n in added:
        conn.execute("INSERT INTO students(name,source) VALUES(?,?)", (n, current_source()))
    return added


def _key(it: Dict[str, Any]) -> tuple:
    return (it["date"], it["start"], it["end"])


def check_moved_booked(conn: sqlite3.Connection, before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> None:
    """改前 / 改后这一周每节课比：日子、时间、在不在、学生变了的，那节那人已经记过课时就不许改（E2）。"""
    b = {it["course"]: it for it in before}
    a = {it["course"]: it for it in after}
    dates = [it["date"] for it in before + after]
    if not dates:
        return
    recs = record_rows(conn, min(dates), max(dates))
    for cid in sorted(set(b) | set(a)):
        x, y = b.get(cid), a.get(cid)
        if x and y and _key(x) == _key(y) and x["students"] == y["students"]:
            continue
        if x:
            for st in x["students"]:
                if y and _key(x) == _key(y) and st in y["students"]:
                    continue
                if slot_records(recs, st, x["date"], cid):
                    raise LessonsError(EXIT_CONFLICT, f"{st} 这节已经记过课时（{x['date'][5:].replace('-', '/')}），要调先撤销")
        if y:
            for st in y["students"]:
                if x and _key(x) == _key(y) and st in x["students"]:
                    continue
                if slot_records(recs, st, y["date"], cid, fallback=False):
                    raise LessonsError(EXIT_CONFLICT, f"{st} 这节已经记过课时（{y['date'][5:].replace('-', '/')}），要调先撤销")


def _begin(conn: sqlite3.Connection) -> None:
    conn.execute("BEGIN IMMEDIATE")


def _keep_booked(conn: sqlite3.Connection, week: str, before: List[Dict[str, Any]], moved: List[str]) -> List[str]:
    """这周那节已经记过课时的：这周留在原来的时间（记一条这一周的改动），新时间从下周起。回留在原地的课号。"""
    b, a = {x["course"]: x for x in before}, {x["course"]: x for x in week_courses(conn, week)}
    has = {r["course"] for r in conn.execute("SELECT course FROM week_changes WHERE week=? AND course IS NOT NULL", (week,))}
    kept = []
    for cid in moved:
        x, y = b.get(cid), a.get(cid)
        if not x or not y or _key(x) == _key(y) or cid in has:
            continue
        if any(slot_records(record_rows(conn, x["date"], x["date"]), st, x["date"], cid) for st in x["students"]):
            conn.execute("INSERT INTO week_changes(week,id,type,course,day,start,end,note,source) VALUES(?,?,'move',?,?,?,?,?,?)",
                         (week, "wc-" + uuid.uuid4().hex[:8], cid, x["day"], x["start"], x["end"], "这周已经记过课，留在原来的时间", current_source()))
            kept.append(cid)
    return kept


def fixed_set(conn: sqlite3.Connection, rows: Any, revision: Optional[str], create_students: bool = False,
              keep_booked: bool = False) -> Dict[str, Any]:
    """整张固定课表替换（一个事务）。改动从北京本周一起生效，以前的周照当时的课表（course_versions）。
    keep_booked：这周那节已经记过课时的，这周不动、下周起按新的（不给就照旧拒掉，见 check_moved_booked）。"""
    if not revision:
        raise bad("要带 revision（先读一次课表）")
    if not isinstance(rows, list) or len(rows) > 500:
        raise bad("课表格式不对")
    want: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if not isinstance(r, dict):
            raise bad("课表格式不对")
        cid = r.get("course")
        if not isinstance(cid, str) or not ID_RE.match(cid) or cid in want:
            raise bad("课程编号缺失或重复")
        c = check_course(r)
        want[cid] = {"id": cid, "name": c["name"], "students": json.dumps(c["students"], ensure_ascii=False),
                     "day": c["day"], "start": c["start"], "end": c["end"], "teacher": c["teacher"], "units": c["units"],
                     "dual": json.dumps(c["dual"], ensure_ascii=False) if c["dual"] else None, "removed": 0}
    ensure_schedule_schema(conn)
    _begin(conn)
    try:
        if fixed_revision(conn) != revision:
            raise LessonsError(EXIT_CONFLICT, "课表刚在别处改过，请刷新页面后再改")
        cur = {r["id"]: r for r in all_course_rows(conn)}
        created, updated, removed = [], [], []
        for cid, w in want.items():
            old = cur.get(cid)
            if old is None:
                created.append(cid)
            elif _content(old) != {k: w.get(k) for k in COURSE_COLS if k != "source"}:
                updated.append(cid)
        for cid, old in cur.items():
            if not old["removed"] and cid not in want:
                removed.append(cid)
        if not (created or updated or removed):
            conn.execute("ROLLBACK")
            return {"changed": False, "revision": revision, "added": [], "created": [], "updated": [], "removed": []}
        added = _ensure_students(conn, sorted({n for w in want.values() for n in json.loads(w["students"])}), create_students)
        W = monday_of(today_str())
        before = week_courses(conn, W)
        if conn.execute("SELECT 1 FROM course_versions WHERE until_week>=?", (W,)).fetchone() is None:
            conn.execute("INSERT INTO course_versions(until_week,rows,at,source) VALUES(?,?,?,?)",
                         (W, json.dumps(list(cur.values()), ensure_ascii=False), now_iso(), current_source()))
        src = current_source()
        for cid in created:
            w = want[cid]
            conn.execute("INSERT INTO courses(id,name,students,day,start,end,teacher,units,dual,removed,source) VALUES(?,?,?,?,?,?,?,?,?,0,?)",
                         (cid, w["name"], w["students"], w["day"], w["start"], w["end"], w["teacher"], w["units"], w["dual"], src))
        for cid in updated:
            w = want[cid]
            conn.execute("UPDATE courses SET name=?,students=?,day=?,start=?,end=?,teacher=?,units=?,dual=?,removed=0,source=? WHERE id=?",
                         (w["name"], w["students"], w["day"], w["start"], w["end"], w["teacher"], w["units"], w["dual"], src, cid))
        for cid in removed:
            conn.execute("UPDATE courses SET removed=1, source=? WHERE id=?", (src, cid))
        kept = _keep_booked(conn, W, before, updated) if keep_booked else []
        check_moved_booked(conn, before, week_courses(conn, W))
        # 改回原样就没有净变化：这周新加又去掉、没有流水指着的课真删；内容和版本一样就把来源也还原、删掉版本
        v = conn.execute("SELECT rows FROM course_versions WHERE until_week=?", (W,)).fetchone()
        if v:
            snap = {r["id"]: course_row(r) for r in json.loads(v["rows"])}
            for r in all_course_rows(conn):
                if r["id"] not in snap and r["removed"] and conn.execute(
                        "SELECT 1 FROM ledger WHERE course=? LIMIT 1", (r["id"],)).fetchone() is None \
                        and conn.execute("SELECT 1 FROM week_changes WHERE course=? LIMIT 1", (r["id"],)).fetchone() is None:
                    conn.execute("DELETE FROM courses WHERE id=?", (r["id"],))
            now = {r["id"]: r for r in all_course_rows(conn)}
            if set(now) == set(snap) and all(_content(now[k]) == _content(snap[k]) for k in now):
                for k, r in snap.items():
                    conn.execute("UPDATE courses SET source=? WHERE id=?", (r["source"], k))
                conn.execute("DELETE FROM course_versions WHERE until_week=?", (W,))
        check_scheduled_trials(conn, today_str(), "9999-12-31")
        rev = fixed_revision(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"changed": True, "revision": rev, "added": added, "created": created, "updated": updated, "removed": removed,
            "effective_from": W, "kept_this_week": kept}


def week_set(conn: sqlite3.Connection, week: Any, ops: Any, revision: Optional[str],
             create_students: bool = False) -> Dict[str, Any]:
    """某一周的改动整周替换（一个事务）。照老课达 周调整存取.save：一节课一周只一条，ops 空 = 清掉这一周。"""
    mon = week_monday(week)
    if not revision:
        raise bad("要带 revision（先读一次这一周）")
    if not isinstance(ops, list) or len(ops) > 200:
        raise bad("调整内容格式不对")
    for o in ops:
        if not isinstance(o, dict) or not isinstance(o.get("id"), str) or not ID_RE.match(o["id"]):
            raise bad("调整编号缺失或重复")
    ensure_schedule_schema(conn)
    _begin(conn)
    try:
        if week_revision(conn, mon) != revision:
            raise LessonsError(EXIT_CONFLICT, "这一周的调整刚被别处改过，请刷新页面后再改")
        base = {r["id"]: r for r in fixed_rows_for_week(conn, mon) if not r["removed"]}
        old_rows = [dict(r) for r in conn.execute("SELECT * FROM week_changes WHERE week=? ORDER BY rowid", (mon,))]
        known = {r["id"] for r in old_rows}
        seen, touched, clean, names_all, dropped = set(), set(), [], [], []
        for o in ops:
            if o["id"] in seen:
                raise bad("调整编号缺失或重复")
            seen.add(o["id"])
            kind = o.get("type")
            note = str(o.get("note") or "")[:200] or None
            if kind in ("cancel", "move"):
                cid = o.get("course")
                if not isinstance(cid, str) or cid not in base:
                    if o["id"] in known:
                        dropped.append(o["id"])
                        continue
                    raise bad("找不到这节课，课表可能已变，请刷新页面")
                if cid in touched:
                    raise bad(f"{base[cid]['name']}这周只能有一条调整")
                touched.add(cid)
                row = {"id": o["id"], "type": kind, "course": cid, "name": None, "students": None, "day": None,
                       "start": None, "end": None, "teacher": None, "units": None, "dual": None, "note": note}
                if kind == "move":
                    _span(o, base[cid]["name"])
                    row.update(day=o["day"], start=o["start"], end=o["end"])
                clean.append(row)
            elif kind == "add":
                names = _names(o.get("students"), "临时课的")
                c = check_course({**o, "students": names, "name": "、".join(names)})
                names_all += names
                clean.append({"id": o["id"], "type": "add", "course": None, "name": c["name"],
                              "students": json.dumps(names, ensure_ascii=False), "day": c["day"], "start": c["start"],
                              "end": c["end"], "teacher": c["teacher"], "units": c["units"],
                              "dual": json.dumps(c["dual"], ensure_ascii=False) if c["dual"] else None, "note": note})
            else:
                raise bad("调整类型不对")
        cols = ("id", "type", "course", "name", "students", "day", "start", "end", "teacher", "units", "dual", "note")
        oldc = {r["id"]: {k: r.get(k) for k in cols} for r in old_rows}
        newc = {r["id"]: {k: r.get(k) for k in cols} for r in clean}
        if oldc == newc:
            conn.execute("ROLLBACK")
            return {**week_view(conn, mon), "changed": False, "added": [], "dropped": dropped}
        added = _ensure_students(conn, names_all, create_students)
        before = week_courses(conn, mon)
        osrc = {r["id"]: r["source"] for r in old_rows}
        conn.execute("DELETE FROM week_changes WHERE week=?", (mon,))
        for r in clean:
            same = oldc.get(r["id"]) == newc[r["id"]]
            conn.execute("INSERT INTO week_changes(week,id,type,course,name,students,day,start,end,teacher,units,note,dual,source)"
                         " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (mon, r["id"], r["type"], r["course"], r["name"], r["students"], r["day"], r["start"], r["end"],
                          r["teacher"], r["units"], r["note"], r["dual"], osrc[r["id"]] if same else current_source()))
        check_moved_booked(conn, before, week_courses(conn, mon))
        check_scheduled_trials(conn, max(mon, today_str()), week_end(mon))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {**week_view(conn, mon), "changed": True, "added": added, "dropped": dropped}


# =====================================================================================
# F6：课时管理页要用的（账本总览、记一笔、批量、编辑一笔、课包、学生报名 / 改名 / 合并 / 移除、补缺、改起点）
# 规矩照老课达 账本存取 / 课包 / 补记录 / 学生状态；算账（replay）不改，只在外面加。流水照样只追加：
# 改、删、改名、合并都是「void 原条 + 记新条」。每个写在一个 BEGIN IMMEDIATE 事务里。
# =====================================================================================

import decimal as _dec
import hashlib as _hashlib

BJ_TZ = "Asia/Shanghai"
SPAN_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")
CID_RE = re.compile(r"^[\w-]{8,64}$")
WORD = {"lesson": "上课", "leave": "请假", "noshow": "旷课"}
F6_GAP_SCHEMA = ("CREATE TABLE IF NOT EXISTS gap_dismissed(student TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL, "
                 "at TEXT, source TEXT, PRIMARY KEY(student, date, time))")


def conflict(msg: str) -> LessonsError:
    return LessonsError(EXIT_CONFLICT, msg)


def bj_today() -> str:
    """北京今天。测试模式下可以用 LESSONS_FAKE_TODAY 造日子（周日 / 周一边界）。"""
    fake = os.environ.get("LESSONS_FAKE_TODAY")
    if fake and testing():
        return check_date(fake, "LESSONS_FAKE_TODAY")
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo(BJ_TZ)).date().isoformat()
    except Exception:  # noqa: BLE001
        return (dt.datetime.utcnow() + dt.timedelta(hours=8)).date().isoformat()


def ensure_f6_schema(conn: sqlite3.Connection) -> None:
    """只在写命令和服务起来时调：ledger 加 money 列（只加不改）、建 edits / client_ids / gap_dismissed。"""
    if not has_col(conn, "ledger", "money"):
        try:
            conn.execute("ALTER TABLE ledger ADD COLUMN money TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    conn.execute("CREATE TABLE IF NOT EXISTS edits(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, student TEXT, "
                 "label TEXT, from_json TEXT, to_json TEXT, source TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS client_ids(client_id TEXT PRIMARY KEY, student TEXT NOT NULL, kind TEXT NOT NULL, "
                 "tx TEXT, at TEXT)")
    conn.execute(F6_GAP_SCHEMA)


def _tx_write(conn: sqlite3.Connection, fn, *a, **kw):
    """写的公共外壳：加表、BEGIN IMMEDIATE、出错整体回滚。"""
    ensure_f6_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        ensure_f7_schema(conn)      # F7 的表在事务里建：中途被杀不留半截
        r = fn(conn, *a, **kw)
        conn.execute("COMMIT")
        return r
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# ---------- 金额 ----------

def norm_money(v: Any, allow_str: bool = False) -> Optional[str]:
    """金额：0…1000000，最多两位小数；存成规范的十进制串（1800、199.5）。bool、负数、三位小数、字符串（页面来的）→ 金额不对。"""
    if v is None or v == "":
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)) or (isinstance(v, str) and not allow_str):
        raise bad("金额不对")
    try:
        d = _dec.Decimal(v.strip() if isinstance(v, str) else repr(v) if isinstance(v, float) else str(v))
    except (_dec.InvalidOperation, ValueError):
        raise bad("金额不对")
    if not d.is_finite() or d < 0 or d > 1000000 or d != d.quantize(_dec.Decimal("0.01")):
        raise bad("金额不对")
    s = format(d.normalize(), "f")
    return s


def money_out(s: Any) -> Any:
    if s in (None, ""):
        return None
    try:
        d = _dec.Decimal(str(s))
    except _dec.InvalidOperation:
        return None
    return int(d) if d == d.to_integral_value() else float(d)


def row_money(r: Any) -> Any:
    d = dict(r)
    if d.get("money") not in (None, ""):
        return money_out(d["money"])
    raw = d.get("raw")
    if raw and d.get("kind") == "payment":
        try:
            m = json.loads(raw).get("money")
        except (ValueError, AttributeError):
            return None
        if isinstance(m, (int, float)) and not isinstance(m, bool):
            return m
    return None


# ---------- 写一条流水（F6 用：能带金额、原样的 sort_ts） ----------

def put_tx(conn: sqlite3.Connection, student: str, kind: str, date: str, *, delta: int = 0, units: Optional[int] = None,
           time: Optional[str] = None, course: Optional[str] = None, teacher: Optional[str] = None,
           note: Optional[str] = None, target: Optional[str] = None, money: Optional[str] = None,
           tid: Optional[str] = None, created_at: Optional[str] = None, sort_ts: Optional[str] = None,
           raw: Optional[str] = None) -> str:
    tid = tid or new_tx_id()
    ca = created_at or now_iso()
    conn.execute(
        "INSERT INTO ledger(id,student,kind,date,units,delta,time,course,teacher,note,target,created_at,sort_ts,source,raw,money)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, student, kind, date, units, delta, time, course, teacher, note, target, ca,
         sort_ts if sort_ts is not None else utc_key(ca), current_source(), raw, money))
    return tid


def void_row(conn: sqlite3.Connection, r: Any, note: str) -> str:
    """撤一条（追加 void，日期用原条日期，同 hours void）。"""
    return put_tx(conn, r["student"], "void", r["date"], delta=-int(r["delta"]), target=r["id"], note=note)


def is_voided(conn: sqlite3.Connection, tid: str) -> bool:
    return conn.execute("SELECT 1 FROM ledger WHERE kind='void' AND target=? LIMIT 1", (tid,)).fetchone() is not None


def live_rows(conn: sqlite3.Connection, student: str) -> List[sqlite3.Row]:
    return effective(ledger_rows(conn, student))


# ---------- 账本总览（课时管理页 /api/ledger） ----------

def ledger_revision(conn: sqlite3.Connection) -> str:
    led = conn.execute("SELECT count(*), coalesce(max(seq),0) FROM ledger").fetchone()
    st = [list(r) for r in conn.execute("SELECT name, paused_since, in_roster FROM students ORDER BY rowid")]
    pk = [list(r) for r in conn.execute("SELECT id, student, start, end, per_week, note, weeks FROM packages ORDER BY id")]
    gd = [list(r) for r in conn.execute("SELECT student, date, time FROM gap_dismissed ORDER BY 1,2,3")] if has_table(conn, "gap_dismissed") else []
    ed = conn.execute("SELECT count(*) FROM edits").fetchone()[0] if has_table(conn, "edits") else 0
    return rev_of({"l": list(led), "s": st, "p": pk, "g": gd, "e": ed})


def _period_info(eff: List[Any]) -> Dict[str, Any]:
    """照老课达 账本存取.summary：本期 = 最近一次缴费 / 起始余额以来（按日期排，稳定）。"""
    live = sorted(eff, key=lambda t: t["date"])
    start = max((i for i, t in enumerate(live) if t["kind"] in RECHARGE), default=0)
    per = live[start:]
    lv = [t for t in per if t["kind"] == "leave"]
    ns = [t for t in per if t["kind"] == "noshow"]
    enrolled = int(per[0]["delta"]) if per and per[0]["kind"] in RECHARGE and int(per[0]["delta"]) > 0 else 0
    return {"leaveN": len(lv), "noshowN": len(ns), "leaveRate": round(len(lv) / enrolled, 3) if enrolled else None,
            "periodFrom": per[0]["date"] if per else None, "enrolled": enrolled}


def tx_view(r: Any, voided: set, leaves: set) -> Dict[str, Any]:
    d = dict(r)
    delta = int(d["delta"])
    if d["kind"] == "leave" or (d["kind"] == "void" and d.get("target") in leaves):
        delta = 0
    return {"id": d["id"], "kind": d["kind"], "student": d["student"], "date": d["date"], "delta": delta,
            "units": d["units"], "time": d["time"], "course": d["course"], "teacher": d["teacher"], "note": d["note"] or "",
            "target": d["target"], "money": row_money(d), "createdAt": d["created_at"], "voided": d["id"] in voided,
            "source": d["source"]}


def ledger_summary(conn: sqlite3.Connection) -> Dict[str, Any]:
    roster = [dict(r) for r in conn.execute("SELECT name, paused_since, in_roster FROM students ORDER BY rowid")]
    allrows = ledger_rows(conn)
    by: Dict[str, List[Any]] = {}
    for r in allrows:
        by.setdefault(r["student"], []).append(r)
    students = []
    for s in roster:
        n = s["name"]
        rows = by.get(n, [])
        st = replay(rows)
        info = _period_info(effective(rows))
        hs = st["has_start"]
        students.append({"name": n, "balance": st["remaining"] if hs else 0, "green": st["pending"] if hs else 0,
                         "hasOpening": hs, "paused": s["paused_since"], "last": max((r["date"] for r in rows), default=None),
                         "count": len(rows), "leaveN": info["leaveN"], "noshowN": info["noshowN"],
                         "leaveRate": info["leaveRate"], "periodFrom": info["periodFrom"], "enrolled": info["enrolled"],
                         "owed": max(0, -(st["remaining"] or 0)) if hs else 0, "inRoster": bool(s["in_roster"])})
    voided = voided_ids(allrows)
    leaves = {r["id"] for r in allrows if r["kind"] == "leave"}
    import sheets   # F12：有签字截图的流水多一个 sign（证据库里那张的文件名；改过名的顺着 moved_from 找）
    signs = sheets.sign_names(conn)
    txs = [dict(tx_view(r, voided, leaves), sign=signs.get(r["id"])) for r in sorted(allrows, key=lambda r: r["seq"], reverse=True)]
    return {"students": students, "transactions": txs, "revision": ledger_revision(conn)}


# ---------- 记一笔（照老课达 账本存取.make_tx / check_live / check_package） ----------

REC_KINDS = ("opening", "payment", "lesson", "leave", "noshow", "adjust", "makeup")
LESSON_KINDS = ("lesson", "leave", "noshow")


def _int(v: Any, lo: int, hi: int, label: str) -> int:
    if type(v) is not int or not lo <= v <= hi:
        raise bad(f"{label}要在 {lo} 到 {hi} 之间的整数")
    return v


def roster_name(conn: sqlite3.Connection, v: Any, msg: str = "这个学生不在名单里") -> str:
    """名字：去两头空格后逐字相等；空串、不是字符串 → 2。"""
    if not isinstance(v, str) or not v.strip():
        raise bad(msg)
    n = v.strip()
    if not student_exists(conn, n):
        raise bad(msg)
    return n


def check_cid(v: Any) -> Optional[str]:
    if v is None:
        return None
    if not isinstance(v, str) or not CID_RE.match(v) or v.startswith("void-"):
        raise bad("记录编号无效")
    return v


def _span_of(t: Optional[str]) -> Optional[Tuple[int, int]]:
    t = (t or "").replace("–", "-")
    if not SPAN_RE.match(t):
        return None
    a, b = t.split("-")
    return _minutes(a), _minutes(b)


def same_lesson(a: Optional[str], b: Optional[str]) -> bool:
    x, y = _span_of(a), _span_of(b)
    if not x or not y:
        return True
    return x[0] < y[1] and y[0] < x[1]


def build_tx(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """校验一条（还不写）。坏输入 → 2，句子同老课达。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    kind = d.get("kind")
    if kind == "makeup":
        raise bad("新课达不收『补课（加回）』，要加回课时请记一条调整并写原因")
    if kind not in REC_KINDS:
        raise bad("记录类型不对")
    student = roster_name(conn, d.get("student"))
    date = d.get("date")
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise bad("日期不对")
    try:
        dd = dt.date.fromisoformat(date)
    except ValueError:
        raise bad("日期不对")
    if not 2020 <= dd.year <= 2100:
        raise bad("日期不对")
    note = d.get("note")
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise bad("备注不对")
    note = note.strip()
    if len(note) > 200:
        raise bad("备注请控制在 200 字内")
    span = d.get("time") or ""
    if not isinstance(span, str):
        raise bad("时间格式不对，例如 09:00-09:45")
    span = span.strip().replace("–", "-")
    if span:
        if not SPAN_RE.match(span) or span[:5] >= span[6:]:
            raise bad("时间格式不对，例如 09:00-09:45")
    tx: Dict[str, Any] = {"kind": kind, "student": student, "date": date, "note": note, "units": None, "time": None,
                          "money": None, "course": None, "teacher": None}
    if kind in LESSON_KINDS:
        u = d.get("units", 1)
        u = _int(u, 1, 2, "课时数")
        tx.update(units=u, delta=0 if kind == "leave" else -u, time=span or None)
    elif kind == "payment":
        tx["delta"] = _int(d.get("count"), 1, 500, "缴费课时数")
        tx["money"] = norm_money(d.get("money"))
    elif kind == "opening":
        tx["delta"] = _int(d.get("delta"), -500, 500, "起始余额")
    else:
        tx["delta"] = _int(d.get("delta"), -500, 500, "调整课时数")
        if tx["delta"] == 0 or not note:
            raise bad("手动调整不能为 0，并且要写备注")
    for k in ("course", "teacher"):
        v = d.get(k)
        if v not in (None, "") and kind in LESSON_KINDS:
            if not isinstance(v, str) or len(v) > 80:
                raise bad("课号或老师不对")
            tx[k] = v
    return tx


def find_same(live: List[Any], date: str, time: Optional[str]) -> Optional[Any]:
    return next((t for t in live if t["kind"] in LESSON_KINDS and t["date"] == date and same_lesson(t["time"], time)), None)


def start_covers(live: List[Any], date: str) -> Optional[Any]:
    ops = sorted((x for x in live if x["kind"] == "opening"), key=lambda x: x["date"], reverse=True)
    if not ops:
        return None
    t = ops[0]
    if date < t["date"] or (date == t["date"] and str(t["id"]).startswith(("restart-", "paper-"))):
        return t
    return None


def check_live(conn: sqlite3.Connection, tx: Dict[str, Any], edit_of: Optional[Any] = None) -> None:
    """起始余额只能有一条；一节课只算一次；起点已含的日子不再记；课包期间不一节节记上课。冲突 → 5。"""
    live = [r for r in live_rows(conn, tx["student"]) if not edit_of or r["id"] != edit_of["id"]]
    if tx["kind"] == "opening" and any(t["kind"] == "opening" for t in live):
        raise conflict("这个学生已登记过起始余额；要改请先撤销，或用“手动调整”")
    if tx["kind"] not in LESSON_KINDS:
        return
    if not (edit_of and edit_of["date"] == tx["date"] and (edit_of["time"] or "") == (tx["time"] or "")):
        old = find_same(live, tx["date"], tx["time"])
        if old:
            raise conflict("这个学生 %s%s 已经记过%s（%s），同一节课只算一次；要改请到课时单里改那一条" % (
                tx["date"][5:].replace("-", "/"), " " + old["time"] if old["time"] else "", WORD[old["kind"]],
                old["note"] or "之前记的"))
        if not (edit_of and edit_of["date"] == tx["date"]):
            st = start_covers(live, tx["date"])
            if st:
                raise conflict("这个学生的起点是 %s，这天的课已经算在起点里了，不用再记；确实要记请先改起点" % st["date"][5:].replace("-", "/"))
    if tx["kind"] == "lesson" and not edit_of and in_package(conn, tx["student"], tx["date"]):
        raise conflict("%s 这段时间是课包，按周扣，不用一节节记；要改这周扣几节，去课时管理“…”→“课包”" % tx["student"])


def match_course(conn: sqlite3.Connection, tx: Dict[str, Any]) -> None:
    """上课类没给课号：那天这人恰好一节、时段对得上，就配上课号和老师；配不上空着（不挡记录）。"""
    if tx["kind"] not in LESSON_KINDS or tx.get("course"):
        return
    try:
        items = [c for c in week_courses(conn, tx["date"]) if c["date"] == tx["date"] and tx["student"] in c["students"]]
    except Exception:  # noqa: BLE001
        return
    if tx.get("time"):
        items = [c for c in items if same_lesson(f"{c['start']}-{c['end']}", tx["time"])]
    if len(items) == 1:
        tx["course"] = items[0]["course"]
        if not tx.get("teacher"):
            tx["teacher"] = items[0]["teacher"]


def claim_cid(conn: sqlite3.Connection, cid: Optional[str], student: str, kind: str) -> Optional[str]:
    """同一 client_id：同学生同 kind → 回原来的流水号（不再写）；别的 → 5。"""
    if not cid:
        return None
    r = conn.execute("SELECT * FROM client_ids WHERE client_id=?", (cid,)).fetchone()
    if r is None:
        return None
    if r["student"] == student and r["kind"] == kind:
        return r["tx"] or ""
    raise conflict("这条记录编号已经用过")


def note_cid(conn: sqlite3.Connection, cid: Optional[str], student: str, kind: str, tid: str) -> None:
    if cid:
        conn.execute("INSERT INTO client_ids(client_id,student,kind,tx,at) VALUES(?,?,?,?,?)", (cid, student, kind, tid, now_iso()))


def _write_tx(conn: sqlite3.Connection, tx: Dict[str, Any], note_prefix: str = "") -> str:
    match_course(conn, tx)
    note = (note_prefix + (tx["note"] or "")) or None
    return put_tx(conn, tx["student"], tx["kind"], tx["date"], delta=int(tx["delta"]), units=tx["units"], time=tx["time"],
                  course=tx["course"], teacher=tx["teacher"], note=note, money=tx["money"])


def state_brief(conn: sqlite3.Connection, student: str) -> Dict[str, Any]:
    s = student_state(conn, student)
    return {k: s[k] for k in ("has_start", "remaining", "pending", "total", "unleft")}


def record(conn: sqlite3.Connection, d: Any, *, guard=None) -> Dict[str, Any]:
    tx = build_tx(conn, d)
    cid = check_cid(d.get("client_id", d.get("id")) if isinstance(d, dict) else None)

    def go(c):
        old = claim_cid(c, cid, tx["student"], tx["kind"])
        if guard is not None:  # 收件台在同一写锁下校验预览版本和重放内容
            guard(c, old)
        if old is not None:
            return {"id": old, "student": tx["student"], "kind": tx["kind"], "duplicate": True,
                    "state": state_brief(c, tx["student"])}
        check_live(c, tx)
        tid = _write_tx(c, tx)
        note_cid(c, cid, tx["student"], tx["kind"], tid)
        return {"id": tid, "student": tx["student"], "kind": tx["kind"], "duplicate": False,
                "state": state_brief(c, tx["student"])}
    return _tx_write(conn, go)


def batch(conn: sqlite3.Connection, items: Any) -> Dict[str, Any]:
    if not isinstance(items, list) or not 1 <= len(items) <= 300:
        raise bad("请求无效")
    built = []
    for x in items:
        try:
            built.append((build_tx(conn, x), check_cid(x.get("client_id", x.get("id")) if isinstance(x, dict) else None)))
        except LessonsError as e:
            who = x.get("student", "") if isinstance(x, dict) and isinstance(x.get("student"), str) else ""
            raise bad(f"{who}：{e.message}")

    def go(c):
        added, skipped, ids = 0, [], []
        for tx, cid in built:
            if claim_cid(c, cid, tx["student"], tx["kind"]) is not None:
                continue
            try:
                check_live(c, tx)
            except LessonsError as e:
                if e.code == EXIT_CONFLICT and tx["kind"] in LESSON_KINDS:
                    skipped.append(f"{tx['student']}：{e.message}")
                    continue
                raise LessonsError(e.code, f"{tx['student']}：{e.message}")
            tid = _write_tx(c, tx)
            note_cid(c, cid, tx["student"], tx["kind"], tid)
            ids.append(tid)
            added += 1
        return {"added": added, "skipped": skipped, "ids": ids}
    return _tx_write(conn, go)


# ---------- 编辑一笔、改动记录 ----------

def _brief(r: Any) -> Optional[Dict[str, Any]]:
    if r is None:
        return None
    d = dict(r)
    return {"kind": d["kind"], "date": d["date"], "time": d.get("time") or "", "units": d.get("units") or 1, "delta": int(d["delta"])}


def log_edit(conn: sqlite3.Connection, student: str, label: str, old: Any, new: Any) -> None:
    conn.execute("INSERT INTO edits(at,student,label,from_json,to_json,source) VALUES(?,?,?,?,?,?)",
                 (now_iso(), student, label, json.dumps(_brief(old), ensure_ascii=False),
                  json.dumps(_brief(new), ensure_ascii=False) if new is not None else None, current_source()))


def changes(conn: sqlite3.Connection, student: Optional[str] = None) -> List[Dict[str, Any]]:
    if not has_table(conn, "edits"):
        return []
    sql, args = "SELECT * FROM edits", ()
    if student:
        sql, args = sql + " WHERE student=?", (student,)
    out = []
    for r in conn.execute(sql + " ORDER BY id", args):
        out.append({"at": r["at"], "student": r["student"], "label": r["label"], "from": json.loads(r["from_json"] or "null"),
                    "to": json.loads(r["to_json"]) if r["to_json"] else None})
    return out


def edit(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    if not isinstance(d, dict) or not isinstance(d.get("id"), str):
        raise bad("请求无效")
    action = d.get("action", "edit")
    if action not in ("edit", "delete", "package"):
        raise bad("请求无效")
    gone = "找不到这一条（可能已经改过），请刷新"

    def go(c):
        old = c.execute("SELECT * FROM ledger WHERE id=?", (d["id"],)).fetchone()
        if (not old or old["kind"] in ("void", "opening", "payment") or is_voided(c, old["id"])
                or str(old["id"]).startswith("pkg-")):
            raise bad(gone)
        if d.get("student") not in (None, "") and d.get("student") != old["student"]:
            raise bad(gone)
        if action == "delete":
            void_row(c, old, "课时单删除这一节")
            log_edit(c, old["student"], "删除", old, None)
            return {"action": "delete", "student": old["student"], "voided": old["id"]}
        if action == "package":
            n = d.get("perWeek")
            add_week(c, old["student"], monday_of(old["date"]), n)
            void_row(c, old, "课时单改成按课包扣")
            sync_packages(c)
            label = "改成按课包扣 %s 节" % n
            log_edit(c, old["student"], label, old, None)
            return {"action": "package", "student": old["student"], "voided": old["id"]}
        kind = d.get("kind") or old["kind"]
        if kind not in ("lesson", "leave", "noshow", "adjust"):
            raise bad("类型不对")
        same = kind == old["kind"]
        src = {"kind": kind, "student": old["student"], "date": d.get("date") or old["date"],
               "time": d.get("time", old["time"] or ""), "units": d.get("units", old["units"] or 1),
               "note": (old["note"] or "") if same else ((old["note"] or "") + " 改自" + old["kind"])[:200],
               "delta": d.get("delta", int(old["delta"]))}
        new = build_tx(c, src)
        if new["kind"] in LESSON_KINDS and new["date"] == old["date"] and (new["time"] or "") == (old["time"] or ""):
            new["course"], new["teacher"] = old["course"], old["teacher"]
        check_live(c, new, edit_of=old)
        void_row(c, old, "课时单改这一节")
        tid = _write_tx(c, new)
        nr = c.execute("SELECT * FROM ledger WHERE id=?", (tid,)).fetchone()
        log_edit(c, old["student"], "修改", old, nr)
        return {"action": "edit", "student": old["student"], "voided": old["id"], "id": tid}
    return _tx_write(conn, go)


# ---------- 课包（照老课达 课包.py：按周扣，一周过完才扣，id pkg-<课包>-<周一>） ----------

def _monday(d: str) -> dt.date:
    x = dt.date.fromisoformat(d)
    return x - dt.timedelta(days=x.weekday())


def pkg_dict(r: Any) -> Dict[str, Any]:
    w = r["weeks"]
    try:
        weeks = json.loads(w) if w else {}
    except ValueError:
        weeks = {}
    return {"id": r["id"], "student": r["student"], "start": r["start"], "end": r["end"], "perWeek": r["per_week"],
            "note": r["note"] or "", "weeks": weeks if isinstance(weeks, dict) else {}}


def pkg_weeks(p: Dict[str, Any]) -> List[dt.date]:
    if not p["start"] or not p["end"]:
        return []
    m, b, out = _monday(p["start"]), dt.date.fromisoformat(p["end"]), []
    while m <= b:
        out.append(m)
        m += dt.timedelta(days=7)
    return out


def week_count(p: Dict[str, Any], m: dt.date) -> int:
    v = p["weeks"].get(str(m))
    return p["perWeek"] if v is None else v


def all_packages(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    return [pkg_dict(r) for r in conn.execute("SELECT * FROM packages ORDER BY rowid")]


def pkg_view(p: Dict[str, Any], today: str) -> Dict[str, Any]:
    t = dt.date.fromisoformat(today)
    return dict(p, weekList=[{"monday": str(m), "sunday": str(m + dt.timedelta(days=6)), "count": week_count(p, m),
                              "state": "done" if m + dt.timedelta(days=6) < t else "now" if m <= t else "later"}
                             for m in pkg_weeks(p)])


def package_list(conn: sqlite3.Connection, student: Optional[str] = None) -> Dict[str, Any]:
    today = bj_today()
    return {"packages": [pkg_view(p, today) for p in all_packages(conn) if student in (None, "", p["student"])]}


def _pkg_want(conn: sqlite3.Connection) -> Dict[str, Tuple[str, int, str, str]]:
    today = dt.date.fromisoformat(bj_today())
    want = {}
    for p in all_packages(conn):
        if p["perWeek"] is None:
            continue
        for m in pkg_weeks(p):
            if m + dt.timedelta(days=6) >= today:
                continue
            n = week_count(p, m)
            if n:
                want["pkg-%s-%s" % (p["id"], m)] = (p["student"], -n, "课包 %s 起这一周扣 %d 节%s" % (
                    m.strftime("%m/%d"), n, "（" + p["note"] + "）" if p["note"] else ""), str(m + dt.timedelta(days=6)))
    return want


def next_pkg_id(conn: sqlite3.Connection, base: str) -> str:
    tid, k = base, 1
    while conn.execute("SELECT 1 FROM ledger WHERE id=?", (tid,)).fetchone():
        k += 1
        tid = "%s#%d" % (base, k)
    return tid


def sync_packages(conn: sqlite3.Connection, dry: bool = False) -> Dict[str, Any]:
    """把「该扣的」和账本对齐（调用方已开事务，或 dry 只读）：过完的周按节数扣；节数改了、课包删了，撤旧的再记新的。"""
    want = _pkg_want(conn)
    rows = ledger_rows(conn)
    v = voided_ids(rows)
    live: Dict[str, Any] = {}
    for t in rows:
        if str(t["id"]).startswith("pkg-") and t["kind"] != "void" and t["id"] not in v:
            live[str(t["id"]).split("#")[0]] = t
    added, voided = [], []
    still = set()
    for base, t in live.items():
        w = want.get(base)
        if not w or w[1] != int(t["delta"]) or w[0] != t["student"]:
            voided.append({"id": t["id"], "student": t["student"], "date": t["date"], "delta": int(t["delta"])})
            if not dry:
                void_row(conn, t, "课包改了，重新按周扣")
        else:
            still.add(base)
    names = {r["name"] for r in conn.execute("SELECT name FROM students")}
    for base, (student, delta, note, day) in sorted(want.items()):
        if base in still or student not in names:
            continue
        tid = next_pkg_id(conn, base)
        added.append({"id": tid, "student": student, "date": day, "delta": delta, "note": note})
        if not dry:
            put_tx(conn, student, "adjust", day, delta=delta, note=note, tid=tid)
    return {"added": added, "voided": voided, "dry_run": dry}


def package_sync(conn: sqlite3.Connection, dry: bool = False) -> Dict[str, Any]:
    if dry:
        return sync_packages(conn, True)
    return _tx_write(conn, sync_packages)


def _pkg_overlap(conn: sqlite3.Connection, student: str, a: str, b: str, pid: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for p in all_packages(conn):
        if p["student"] == student and p["id"] != pid and p["start"] and p["end"] and not (b < p["start"] or a > p["end"]):
            return p
    return None


def _pkg_put(conn: sqlite3.Connection, p: Dict[str, Any]) -> None:
    conn.execute("DELETE FROM packages WHERE id=?", (p["id"],))
    conn.execute("INSERT INTO packages(id,student,start,end,per_week,note,weeks,source) VALUES(?,?,?,?,?,?,?,?)",
                 (p["id"], p["student"], p["start"], p["end"], p["perWeek"], p["note"],
                  json.dumps(p["weeks"], ensure_ascii=False, sort_keys=True), current_source()))


def new_pkg_id(conn: sqlite3.Connection) -> str:
    while True:
        pid = os.urandom(4).hex()
        if not conn.execute("SELECT 1 FROM packages WHERE id=?", (pid,)).fetchone():
            return pid


def add_week(conn: sqlite3.Connection, student: str, mon: str, n: Any) -> None:
    """补记录、课时单「按课包扣」：那一周扣 n 节；和前后紧挨着的「补记录」课包连成一个，不然新建一个一周的。"""
    if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 20:
        raise bad("课包这周扣几节：1 到 20")
    m = _monday(mon)
    sun = m + dt.timedelta(days=6)
    p0 = _pkg_overlap(conn, student, str(m), str(sun))
    if p0:
        raise bad("%s 这周（%s 起）已经在课包 %s–%s 里了" % (student, m.strftime("%m/%d"), p0["start"], p0["end"]))
    near = [p for p in all_packages(conn) if p["student"] == student and p["note"] == "补记录"
            and (p["end"] == str(m - dt.timedelta(days=1)) or p["start"] == str(sun + dt.timedelta(days=1)))]
    if near:
        p = near[0]
        ws = {str(w): week_count(p, w) for w in pkg_weeks(p)}
        ws[str(m)] = n
        p.update(start=min(p["start"], str(m)), end=max(p["end"], str(sun)), perWeek=max(ws.values()))
        p["weeks"] = {k: v for k, v in ws.items() if v != p["perWeek"]}
    else:
        p = {"id": new_pkg_id(conn), "student": student, "start": str(m), "end": str(sun), "perWeek": n, "note": "补记录", "weeks": {}}
    _pkg_put(conn, p)


def package_save(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    d = d if isinstance(d, dict) else {}
    if d.get("delete"):
        return package_delete(conn, d.get("id"), d.get("student"))
    student = d.get("student")
    if not isinstance(student, str) or not student_exists(conn, student.strip()):
        raise bad("没有这个学生")
    student = student.strip()
    try:
        a, b = dt.date.fromisoformat(str(d.get("start"))), dt.date.fromisoformat(str(d.get("end")))
    except ValueError:
        raise bad("请填开始和结束日期")
    if b < a:
        raise bad("结束日期要在开始日期之后")
    if (b - a).days > 366:
        raise bad("课包最长一年")
    per = d.get("perWeek")
    if isinstance(per, bool) or not isinstance(per, int) or not 1 <= per <= 20:
        raise bad("每周节数要在 1 到 20 之间")
    pid = d.get("id")
    if pid not in (None, "") and (not isinstance(pid, str) or not ID_RE.match(pid)):
        raise bad("课包编号不对")
    wk = d.get("weeks") or {}
    if not isinstance(wk, dict):
        raise bad("每周节数格式不对")
    ws = {}
    for k, v in wk.items():
        try:
            m = _monday(str(k))
        except ValueError:
            continue
        if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= per:
            raise bad("每周最多扣 %d 节（%s 那周写的是 %s）" % (per, k, v))
        if v != per:
            ws[str(m)] = v
    note = d.get("note")
    note = (note if isinstance(note, str) else "").strip()[:40]

    def go(c):
        p_id = pid or new_pkg_id(c)
        o = _pkg_overlap(c, student, str(a), str(b), p_id)
        if o:
            raise bad("这段时间和 %s 已有的课包（%s–%s）重叠了" % (student, o["start"], o["end"]))
        _pkg_put(c, {"id": p_id, "student": student, "start": str(a), "end": str(b), "perWeek": per, "note": note, "weeks": ws})
        s = sync_packages(c)
        return dict(package_list(c, student), saved=p_id, sync=s)
    return _tx_write(conn, go)


def package_delete(conn: sqlite3.Connection, pid: Any, student: Any = None) -> Dict[str, Any]:
    if not isinstance(pid, str) or not pid:
        raise bad("课包编号不对")

    def go(c):
        c.execute("DELETE FROM packages WHERE id=?", (pid,))
        s = sync_packages(c)
        return dict(package_list(c, student if isinstance(student, str) else None), deleted=pid, sync=s)
    return _tx_write(conn, go)


# ---------- 学生：报名、改名、合并、移除 ----------

BAD_NAME_CH = "、,，/"


def _ctrl(s: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in s)


def enroll(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    if not isinstance(d, dict):
        raise bad("请求无效")
    raw = d.get("name")
    if not isinstance(raw, str):
        raise bad("请填学生名字（一个人一个名字）")
    name = raw.strip()
    if not 0 < len(name) <= 40 or any(c in name for c in BAD_NAME_CH) or _ctrl(name):
        raise bad("请填学生名字（一个人一个名字）")
    cid = d.get("client_id", d.get("id"))
    if cid is not None and (not isinstance(cid, str) or not 8 <= len(cid) <= 40 or not CID_RE.match(cid)):
        raise bad("请求无效")
    day = d.get("date") or bj_today()
    if not isinstance(day, str):
        raise bad("日期不对")
    day = check_date(day)
    count = _int(d.get("count"), 1, 500, "缴费课时数")
    money = norm_money(d.get("money"))
    note = d.get("note")
    note = (note.strip() if isinstance(note, str) else "")[:200] or "新生报名"
    paused = d.get("paused", False)
    if paused not in (True, False):
        raise bad("暂停要是 true 或 false")

    def go(c):
        if cid:
            r = c.execute("SELECT * FROM client_ids WHERE client_id=?", (cid,)).fetchone()
            if r is not None:
                if r["student"] == name and r["kind"] == "enroll":
                    return {"student": name, "duplicate": True}
                raise conflict("这条记录编号已经用过")
        if student_exists(c, name):
            raise bad(name + " 已经在名单里了；要缴费请在他那一行点“缴费”")
        c.execute("INSERT INTO students(name,paused_since,source) VALUES(?,?,?)", (name, day if paused else None, current_source()))
        o = put_tx(c, name, "opening", day, delta=0, note="新生报名")
        p = put_tx(c, name, "payment", day, delta=count, note=note, money=money)
        note_cid(c, cid, name, "enroll", p)
        return {"student": name, "duplicate": False, "opening": o, "payment": p, "paused": day if paused else None,
                "state": state_brief(c, name)}
    return _tx_write(conn, go)


def _swap(lst: List[str], a: str, b: str) -> List[str]:
    out: List[str] = []
    for n in lst:
        n = b if n == a else n
        if n not in out:
            out.append(n)
    return out


def _swap_course_json(students_json: Optional[str], name: Optional[str], a: str, b: str) -> Tuple[Optional[str], Optional[str], bool]:
    """课表里一节课的学生（JSON 数组）：按元素整个比，不碰子串。名字是「、」连起来的就跟着改。"""
    if not students_json:
        return students_json, name, False
    try:
        lst = json.loads(students_json)
    except ValueError:
        return students_json, name, False
    if not isinstance(lst, list) or a not in lst:
        return students_json, name, False
    new = _swap(lst, a, b)
    nm = "、".join(new) if name == "、".join(lst) else name
    return json.dumps(new, ensure_ascii=False), nm, True


def _move_names(conn: sqlite3.Connection, a: str, b: str) -> Dict[str, int]:
    n = {"courses": 0, "versions": 0, "week_changes": 0}
    for r in conn.execute("SELECT id, students, name FROM courses").fetchall():
        s, nm, hit = _swap_course_json(r["students"], r["name"], a, b)
        if hit:
            conn.execute("UPDATE courses SET students=?, name=? WHERE id=?", (s, nm, r["id"]))
            n["courses"] += 1
    if has_table(conn, "course_versions"):
        for v in conn.execute("SELECT until_week, rows FROM course_versions").fetchall():
            rows = json.loads(v["rows"])
            hit = False
            for r in rows:
                s, nm, h = _swap_course_json(r.get("students"), r.get("name"), a, b)
                if h:
                    r["students"], r["name"], hit = s, nm, True
            if hit:
                conn.execute("UPDATE course_versions SET rows=? WHERE until_week=?", (json.dumps(rows, ensure_ascii=False), v["until_week"]))
                n["versions"] += 1
    for r in conn.execute("SELECT week, id, students, name FROM week_changes").fetchall():
        s, nm, hit = _swap_course_json(r["students"], r["name"], a, b)
        if hit:
            conn.execute("UPDATE week_changes SET students=?, name=? WHERE week=? AND id=?", (s, nm, r["week"], r["id"]))
            n["week_changes"] += 1
    conn.execute("UPDATE packages SET student=? WHERE student=?", (b, a))
    n["notesMerged"] = _move_note_keys(conn, a, b)
    conn.execute("UPDATE notes SET student=? WHERE student=?", (b, a))
    conn.execute("INSERT OR IGNORE INTO gap_dismissed(student,date,time,at,source) SELECT ?,date,time,at,source FROM gap_dismissed WHERE student=?", (b, a))
    conn.execute("DELETE FROM gap_dismissed WHERE student=?", (a,))
    conn.execute("UPDATE client_ids SET student=? WHERE student=?", (b, a))
    conn.execute("UPDATE edits SET student=? WHERE student=?", (b, a))
    return n


def _move_ledger(conn: sqlite3.Connection, a: str, b: str, why: str) -> int:
    """a 每条没撤的流水在 b 名下照原样重记（日期、时间、课号、课时、金额、sort_ts 不变，note 加「（原 a）」），原条 void。"""
    moved = 0
    for r in live_rows(conn, a):
        d = dict(r)
        if str(d["id"]).startswith("pkg-"):
            tid = next_pkg_id(conn, str(d["id"]).split("#")[0])
        else:
            tid = "mv-" + uuid.uuid4().hex[:12]
        put_tx(conn, b, d["kind"], d["date"], delta=int(d["delta"]), units=d["units"], time=d["time"], course=d["course"],
               teacher=d["teacher"], note=(d["note"] or "") + "（原 %s）" % a, money=_money_str(d),
               tid=tid, created_at=d["created_at"], sort_ts=d["sort_ts"],
               raw=json.dumps({"moved_from": d["id"], "from_student": a}, ensure_ascii=False))
        void_row(conn, r, why)
        moved += 1
    return moved


def _money_str(d: Dict[str, Any]) -> Optional[str]:
    if d.get("money") not in (None, ""):
        return str(d["money"])
    m = row_money(d)
    return None if m is None else str(m)


def new_name_ok(b: Any) -> str:
    if not isinstance(b, str) or not b.strip():
        raise bad("请写新名字")
    if b != b.strip() or any(c in b for c in "、,，/|\\") or len(b) > 12 or b.isdigit() or any(c.isspace() for c in b) or _ctrl(b):
        raise bad("新名字最长 12 个字，不能有空格、逗号、顿号、斜杠，也不能只是数字")
    return b


def rename(conn: sqlite3.Connection, a: Any, b: Any) -> Dict[str, Any]:
    a = roster_name(conn, a, "没有这个学生")
    if not isinstance(b, str) or not b.strip() or b.strip() == a:
        raise bad("请写新名字")
    if student_exists(conn, b.strip()):
        raise bad(b.strip() + " 已经在名单里了；同一个人有两个名字请用“合并到另一个名字”")
    b = new_name_ok(b)

    def go(c):
        before = state_brief(c, a)
        moved = _move_ledger(c, a, b, "改名为 %s" % b)
        n = _move_names(c, a, b)
        import inbox     # F13：收件箱条目、归档、不用传跟着改名（同一事务）
        n.update(inbox.move_student(c, a, b))
        import prep      # 3.3.0：备课和学生的乐器级别跟着改名（同一事务）
        n.update(prep.move_student(c, a, b))
        c.execute("UPDATE students SET name=? WHERE name=?", (b, a))
        after = state_brief(c, b)
        if {k: before[k] for k in ("remaining", "pending", "total", "has_start")} != {k: after[k] for k in ("remaining", "pending", "total", "has_start")}:
            raise LessonsError(EXIT_ERR, "改名前后余额对不上，没有改（%s → %s）" % (before, after))
        return {"renamed": {"from": a, "to": b, "service": False}, "records": moved, **n, "state": after}
    return _tx_write(conn, go)


def _merge_info(conn: sqlite3.Connection, a: str, b: str) -> Tuple[Dict[str, Any], Optional[Any]]:
    la, lb = live_rows(conn, a), live_rows(conn, b)
    ka = {(t["date"], t["time"]) for t in la if t["kind"] in ("lesson", "leave") and t["time"]}
    kb = {(t["date"], t["time"]) for t in lb if t["kind"] in ("lesson", "leave") and t["time"]}
    clash = sorted(ka & kb)
    if clash:
        raise bad("%s 和 %s 在同一时段都记过课（%s），请先在流水里撤销重复的那条再合并" % (
            a, b, "、".join(x[0][5:] + " " + x[1] for x in clash[:3])))
    for p in all_packages(conn):
        if p["student"] == a and _pkg_overlap(conn, b, p["start"], p["end"]):
            raise bad("两人的课包时间重叠，先在课包里改好再合并")
    ops = [t for t in la + lb if t["kind"] == "opening"]
    drop = None
    if any(t["student"] == a for t in ops) and any(t["student"] == b for t in ops):
        drop = min(ops, key=lambda t: (t["date"], t["sort_ts"], t["seq"]))
    courses = sum(1 for r in conn.execute("SELECT students FROM courses WHERE removed=0") if a in json.loads(r["students"] or "[]"))
    paused = conn.execute("SELECT paused_since FROM students WHERE name=?", (a,)).fetchone()["paused_since"]
    info = {"from": a, "to": b, "records": conn.execute("SELECT count(*) FROM ledger WHERE student=?", (a,)).fetchone()[0],
            "courses": courses, "photos": 0,
            "openingDropped": ("%s %s 起始余额 %s" % (drop["student"], drop["date"], drop["delta"])) if drop else "",
            "service": False, "paused": bool(paused)}
    return info, drop


def merge(conn: sqlite3.Connection, a: Any, b: Any, dry: bool = False) -> Dict[str, Any]:
    if not isinstance(a, str) or not isinstance(b, str) or not student_exists(conn, a.strip()) or not student_exists(conn, b.strip()):
        raise bad("两个名字都要在名单里")
    a, b = a.strip(), b.strip()
    if a == b:
        raise bad("请选另一个名字")
    if dry:
        return _merge_info(conn, a, b)[0]

    def go(c):
        info, drop = _merge_info(c, a, b)
        if drop is not None:
            void_row(c, drop, "合并 %s → %s：保留较新的起始余额" % (a, b))
        info["records_moved"] = _move_ledger(c, a, b, "合并到 %s" % b)
        info.update(_move_names(c, a, b))
        import inbox     # F13：收件箱条目、归档、不用传跟着合并（同一事务）
        info.update(inbox.move_student(c, a, b))
        import prep      # 3.3.0：备课和学生的乐器级别跟着合并（同一事务）
        info.update(prep.move_student(c, a, b))
        c.execute("DELETE FROM students WHERE name=?", (a,))
        info["state"] = state_brief(c, b)
        return {"merged": info}
    return _tx_write(conn, go)


def withdraw(conn: sqlite3.Connection, name: str, revision: Optional[str]) -> Dict[str, Any]:
    """不续费。固定课从本周生效，本周已开始的课保留原课号，流水、课包和课堂资料不动。"""
    ensure_schedule_schema(conn)

    def go(c):
        n = roster_name(c, name)
        today = today_str()
        mon = monday_of(today)
        clock = (dt.datetime.utcnow() + dt.timedelta(hours=8)).strftime("%H:%M")
        rows = all_course_rows(c)
        changes = [dict(r) for r in c.execute("SELECT * FROM week_changes WHERE week>=? ORDER BY week,id", (mon,))]
        current = {x["course"]: x for x in week_courses(c, mon)}
        past = {cid for cid, x in current.items() if n in x["students"] and
                ((x["date"], x["start"]) <= (today, clock) or
                 slot_records(record_rows(c, x["date"], x["date"]), n, x["date"], cid))}
        rev = rev_of([today, sorted(past), ledger_revision(c), fixed_revision(c), changes])
        if revision and revision != rev:
            raise LessonsError(EXIT_CONFLICT, "课表或账本变了，请重新试算")
        fixed = [r for r in rows if not r["removed"] and n in json.loads(r["students"])]
        extra = [r for r in changes if r["type"] == "add" and n in json.loads(r["students"])
                 and not (r["week"] == mon and r["id"] in past)]
        if fixed:
            c.execute("INSERT OR IGNORE INTO course_versions(until_week,rows,at,source) VALUES(?,?,?,?)",
                      (mon, json.dumps(rows, ensure_ascii=False), now_iso(), current_source()))
        weeks = {mon} | {r["week"] for r in changes}
        before = {w: week_courses(c, w) for w in weeks}
        for r in fixed + extra:
            names = json.loads(r["students"])
            left = [s for s in names if s != n]
            title = "、".join(left) if r["name"] in (n, "、".join(names)) else r["name"]
            args = (json.dumps(left, ensure_ascii=False), title)
            cid = r["id"]
            if "week" in r:
                key = (r["week"], cid)
                if left:
                    c.execute("UPDATE week_changes SET students=?,name=? WHERE week=? AND id=?", args + key)
                else:
                    c.execute("DELETE FROM week_changes WHERE week=? AND id=?", key)
                continue
            if left:
                c.execute("UPDATE courses SET students=?,name=? WHERE id=?", args + (cid,))
            else:
                c.execute("UPDATE courses SET removed=1 WHERE id=?", (cid,))
                c.execute("DELETE FROM week_changes WHERE week>=? AND course=? AND type IN ('move','cancel')", (mon, cid))
            if cid in past:
                x = current[cid]
                if left:
                    c.execute("DELETE FROM week_changes WHERE week=? AND course=?", (mon, cid))
                    c.execute("INSERT INTO week_changes(week,id,type,course,source) VALUES(?,?,'cancel',?,?)",
                              (mon, "wc-" + uuid.uuid4().hex[:8], cid, current_source()))
                c.execute("INSERT INTO week_changes(week,id,type,name,students,day,start,end,teacher,units,dual,source) "
                          "VALUES(?,?,'add',?,?,?,?,?,?,?,?,?)",
                          (mon, cid, x["name"], r["students"], x["day"], x["start"], x["end"], x["teacher"],
                           x["units"], r["dual"], current_source()))
        for w in weeks:
            check_moved_booked(c, before[w], week_courses(c, w))
        c.execute("UPDATE students SET in_roster=0,paused_since=coalesce(paused_since,?) WHERE name=?", (today, n))
        return {"student": n, "revision": rev, "fixed": len(fixed), "temporary": len(extra),
                "remaining": student_state(c, n)["remaining"]}
    return _tx_write(conn, go)


def remove_student(conn: sqlite3.Connection, name: Any) -> Dict[str, Any]:
    n = roster_name(conn, name, "没有这个学生")

    def go(c):
        if any(n in json.loads(r["students"] or "[]") for r in c.execute("SELECT students FROM courses WHERE removed=0")):
            raise bad(n + " 还在固定课表里，请先在课程管理里把他拖回“未排课学生”")
        if any(n in json.loads(r["students"] or "[]") for r in c.execute("SELECT students FROM week_changes WHERE type='add'")):
            raise bad(n + " 在临时安排里还有课，请先删掉那节临时课")
        live = live_rows(c, n)
        if any(t["kind"] != "opening" for t in live):
            raise bad(n + " 已经有上课或缴费记录，不能删除；不来了请用“暂停上课”")
        for t in live:
            void_row(c, t, "删除学生")
        c.execute("DELETE FROM students WHERE name=?", (n,))
        return {"removed": n, "voided": [t["id"] for t in live]}
    return _tx_write(conn, go)


# ---------- 补缺记录（照老课达 补记录.py） ----------

def _gap_key(date: str, time: str) -> Tuple[str, str]:
    return date, (time or "").replace("–", "-").strip()


def gap_start_row(conn: sqlite3.Connection, student: str) -> Optional[Any]:
    """待补的起点：最近一条没撤销的起始余额（F9 照老课达 补记录.starts：没有起始余额就没有起点，不拿缴费顶）。"""
    eff = live_rows(conn, student)
    ops = [r for r in eff if r["kind"] == "opening"]
    return ops[-1] if ops else None


def _start_view(r: Any) -> Optional[Dict[str, Any]]:
    return {"date": r["date"], "delta": int(r["delta"]), "note": r["note"] or "", "id": r["id"]} if r is not None else None


def gaps_overview(conn: sqlite3.Connection) -> Dict[str, Any]:
    import reports
    g = reports.gaps(conn, today=bj_today())
    cnt: Dict[str, int] = {}
    for x in g["items"]:
        cnt[x["student"]] = cnt.get(x["student"], 0) + 1
    return {"students": {n: {"count": k, "start": _start_view(gap_start_row(conn, n))} for n, k in cnt.items()},
            "total": g["total"]}


def gaps_detail(conn: sqlite3.Connection, name: Any) -> Dict[str, Any]:
    import reports
    n = roster_name(conn, name, "没有这个学生")
    st = gap_start_row(conn, n)
    g = reports.gaps(conn, n, today=bj_today())
    gone = set()
    if has_table(conn, "gap_dismissed"):
        gone = {(r["student"], r["date"], r["time"]) for r in conn.execute("SELECT student,date,time FROM gap_dismissed")}
    cache: Dict[str, List[Dict[str, Any]]] = {}
    kinds: Dict[Tuple[str, str], str] = {}
    items = []
    for x in g["items"]:
        mon = monday_of(x["date"])
        if mon not in cache:
            cache[mon] = reports.gap_week(conn, mon)
        mates = []
        for c in cache[mon]:
            if c["course"] == x["course"] and c["date"] == x["date"]:
                for m in c["students"]:
                    if m == n:
                        continue
                    if (m, x["date"]) not in kinds:
                        k = [t["kind"] for t in live_rows(conn, m) if t["date"] == x["date"] and t["kind"] in LESSON_KINDS]
                        kinds[(m, x["date"])] = WORD[k[0]] if k else ""
                    s = kinds[(m, x["date"])] or ("没这节课" if (m, x["date"], x["time"]) in gone else "没记")
                    mates.append({"name": m, "status": s})
        items.append({"date": x["date"], "day": x["weekday"], "time": x["time"].replace("-", "–"), "units": x["units"],
                      "course": x["course"], "classmates": mates})
    since = st["date"] if st is not None else ""
    rec = [{"date": t["date"], "time": t["time"] or "", "kind": WORD[t["kind"]]}
           for t in live_rows(conn, n) if t["kind"] in LESSON_KINDS and t["date"] >= since]
    rec.sort(key=lambda x: (x["date"], x["time"]))
    return {"name": n, "start": _start_view(st), "items": items, "recorded": rec}


def _gap_id(student: str, date: str, time: str, extra: str = "") -> str:
    return "gap-" + _hashlib.sha1((student + "|" + date + "|" + time + extra).encode("utf-8")).hexdigest()[:16]


def _fresh(conn: sqlite3.Connection, tid: str) -> str:
    if not conn.execute("SELECT 1 FROM ledger WHERE id=?", (tid,)).fetchone():
        return tid
    k = 2
    while conn.execute("SELECT 1 FROM ledger WHERE id=?", (f"{tid}-r{k}",)).fetchone():
        k += 1
    return f"{tid}-r{k}"


def _moved(slot: Dict[str, Any], it: Dict[str, Any]) -> Tuple[str, str]:
    nd = it.get("newDate")
    try:
        day = dt.date.fromisoformat(str(nd if nd is not None else ""))
    except ValueError:
        raise bad("补录时间：日期不对")
    if day >= dt.date.fromisoformat(bj_today()):
        raise bad("补录时间：只能补今天以前的课")
    hm = str(it.get("newTime", ""))
    try:
        h, m = map(int, hm.split(":"))
        assert 0 <= h < 24 and 0 <= m < 60 and len(hm) == 5
    except Exception:  # noqa: BLE001
        raise bad("补录时间：钟点不对（例如 17:30）")
    a, _, b = slot["time"].partition("-")
    dur = _minutes(b) - _minutes(a)
    s = h * 60 + m
    t = "%02d:%02d" % (h, m)
    if dur > 0:
        e = min(s + dur, 1439)
        t += "-%02d:%02d" % (e // 60, e % 60)
    return str(day), t


def resolve_batch(conn: sqlite3.Connection, name: Any, items: Any) -> Dict[str, Any]:
    import reports
    n = roster_name(conn, name, "没有这个学生")
    if not isinstance(items, list) or not 1 <= len(items) <= 500:
        raise bad("请至少选一节")

    def go(c):
        known = {(x["date"], x["time"]): x for x in reports.gaps(c, n, today=bj_today())["items"]}
        gone_set = {(r["date"], r["time"]) for r in c.execute("SELECT date,time FROM gap_dismissed WHERE student=?", (n,))}
        live = live_rows(c, n)
        txs, skip, pkg, dup, seen = [], [], {}, [], set()
        gone = 0
        for it in items:
            if not isinstance(it, dict):
                raise bad("请求无效")
            st = it.get("status")
            if st not in ("上课", "请假", "没上", "改时间", "课包"):
                raise bad("请为每一节选 上课 / 请假 / 没这节课")
            if not isinstance(it.get("date"), str) or not isinstance(it.get("time"), str):
                raise bad("请求无效")
            k = _gap_key(it["date"], it["time"])
            slot = known.get(k)
            if slot is None or k in seen:
                if k in seen or k in gone_set or find_same(live, k[0], k[1]):
                    dup.append("%s %s 已经补过了" % (k[0][5:].replace("-", "/"), k[1]))
                else:
                    gone += 1
                continue
            seen.add(k)
            if st == "课包":
                pw = it.get("perWeek")
                m = monday_of(slot["date"])
                if pkg.get(m, pw) != pw:
                    raise bad("同一周的课包节数要一样")
                pkg[m] = pw
                continue
            if st == "没上":
                skip.append(k)
                continue
            if st == "改时间":
                at = _moved(slot, it)
                skip.append(k)
                txs.append({"tid": _gap_id(n, k[0], k[1], ">" + at[0] + " " + at[1]), "kind": "lesson", "date": at[0],
                            "time": at[1], "units": slot["units"], "course": None, "teacher": None,
                            "note": "补记录（课表 %s %s，实际 %s %s）" % (slot["date"], k[1], at[0], at[1])})
                continue
            txs.append({"tid": _gap_id(n, k[0], k[1]), "kind": "lesson" if st == "上课" else "leave", "date": slot["date"],
                        "time": k[1], "units": slot["units"], "course": slot["course"], "teacher": slot["teacher"], "note": "补记录"})
        for m, pw in sorted(pkg.items()):
            add_week(c, n, m, pw)
        if pkg:
            sync_packages(c)
        ids, saved = [], 0
        for t in txs:
            tx = {"kind": t["kind"], "student": n, "date": t["date"], "units": t["units"], "time": t["time"],
                  "delta": 0 if t["kind"] == "leave" else -t["units"], "note": t["note"], "money": None,
                  "course": t["course"], "teacher": t["teacher"]}
            try:
                check_live(c, tx)
            except LessonsError as e:
                if e.code == EXIT_CONFLICT:
                    dup.append(f"{n}：{e.message}")
                    continue
                raise
            match_course(c, tx)
            tid = put_tx(c, n, tx["kind"], tx["date"], delta=tx["delta"], units=tx["units"], time=tx["time"],
                         course=tx["course"], teacher=tx["teacher"], note=tx["note"], tid=_fresh(c, t["tid"]))
            ids.append(tid)
            saved += 1
        for k in skip:
            c.execute("INSERT OR IGNORE INTO gap_dismissed(student,date,time,at,source) VALUES(?,?,?,?,?)",
                      (n, k[0], k[1], now_iso(), current_source()))
        return {"saved": saved, "skipped": len(skip), "dup": dup, "gone": gone, "packaged": len(pkg), "ids": ids}
    r = _tx_write(conn, go)
    return dict(gaps_detail(conn, n), **r, overview=gaps_overview(conn))


def _replay_remaining(rows: List[Any], extra: Dict[str, Any]) -> Optional[int]:
    allr = [dict(r) for r in rows] + [extra]
    allr.sort(key=lambda r: (r["date"], r.get("sort_ts") or "", r.get("seq") or 0))
    return replay(allr)["remaining"]


def restart_in_tx(c: sqlite3.Connection, n: str, date: str, remaining: int, note: str, raw: Optional[str] = None) -> str:
    """改起点的写法（在事务里调；F6 gaps restart 和 F12 理账填起点同一套）：旧起点都撤销，新起点让那天结束时剩 remaining 节。"""
    first = c.execute("SELECT min(date) FROM ledger WHERE student=? AND kind!='void'", (n,)).fetchone()[0]
    if first and date < first:
        raise bad("起点不能早于这个学生的第一条记录（%s）" % first)
    for t in [r for r in live_rows(c, n) if r["kind"] == "opening"]:
        void_row(c, t, note)
    rows = [r for r in ledger_rows(c, n) if r["kind"] == "void" or r["date"] <= date]
    ca = now_iso()
    base = {"id": "__new__", "kind": "opening", "date": date, "units": None, "target": None, "sort_ts": utc_key(ca),
            "seq": 1 << 62, "student": n}
    lo, hi = -5000, 5000
    while lo < hi:
        mid = (lo + hi) // 2
        if (_replay_remaining(rows, dict(base, delta=mid)) or 0) >= remaining:
            hi = mid
        else:
            lo = mid + 1
    return put_tx(c, n, "opening", date, delta=lo, note=note, tid="restart-" + os.urandom(6).hex(), created_at=ca, raw=raw)


def restart(conn: sqlite3.Connection, name: Any, date: Any, remaining: Any) -> Dict[str, Any]:
    """改起点：截至 date（含这天的记录）还剩 remaining 节。旧起点都撤销，新起点的课时数让那天结束时的剩余正好是填的数。"""
    n = roster_name(conn, name, "没有这个学生")
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise bad("日期不对")
    try:
        dt.date.fromisoformat(date)
    except ValueError:
        raise bad("日期不对")
    if date > bj_today():
        raise bad("起点不能是以后的日期")
    if isinstance(remaining, bool) or not isinstance(remaining, int) or not -500 <= remaining <= 500:
        raise bad("请填那天还剩几节课（整数，欠课填负数）")

    def go(c):
        tid = restart_in_tx(c, n, date, remaining, "改起点：截至 %s 剩 %d 节" % (date, remaining))
        return {"id": tid, "delta": c.execute("SELECT delta FROM ledger WHERE id=?", (tid,)).fetchone()[0]}
    r = _tx_write(conn, go)
    return dict(gaps_detail(conn, n), restart=r, overview=gaps_overview(conn))


# ---------- 停课区间（课时管理页看板） ----------

def cancelled_between(conn: sqlite3.Connection, a: Any, b: Any) -> Dict[str, Any]:
    if not isinstance(a, str) or not isinstance(b, str):
        raise bad("日期要写 YYYY-MM-DD")
    a, b = check_date(a, "开始日期"), check_date(b, "结束日期")
    if b < a:
        raise bad("结束日期要不早于开始日期")
    if (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days > 800:
        raise bad("日期范围太大（最多 800 天）")
    out = []
    weeks = [r["week"] for r in conn.execute("SELECT DISTINCT week FROM week_changes WHERE type='cancel' ORDER BY week")]
    for wk in weeks:
        mon = dt.date.fromisoformat(wk)
        if str(mon) > b or str(mon + dt.timedelta(days=6)) < a:
            continue
        base = {r["id"]: r for r in fixed_rows_for_week(conn, wk)}
        for x in cancelled_courses(conn, wk):
            r = base.get(x["course"])
            if not r or r["day"] not in DAYS:
                continue
            d = str(mon + dt.timedelta(days=DAYS.index(r["day"])))
            if a <= d <= b:
                out.append({"date": d, "day": r["day"], "time": r["start"] + "–" + r["end"], "name": r["name"],
                            "students": json.loads(r["students"] or "[]"), "note": x["note"] or ""})
    out.sort(key=lambda x: (x["date"], x["time"]))
    return {"items": out}


# ---------- F7：上课内容一格（今天页写的那格文字） ----------
# 一格 = notes 里 source_key = "inbox:日期|学生" 那行（和 F2 从老课达收件箱导入的同一格）。
# 改字改那一行，旧字进 note_edits（只追加）；清空 = text 置 ''，行留着。改名 / 合并把 key 一起换，旧 key 记进 note_aliases（再导不重复）。

SLOT_PREFIX = "inbox:"
NOTE_BODY_MAX = 20000
F7_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS note_edits(id INTEGER PRIMARY KEY AUTOINCREMENT, note_id INTEGER NOT NULL, at TEXT NOT NULL,"
    " source TEXT, student TEXT, date TEXT, old_text TEXT, new_text TEXT)",
    "CREATE TRIGGER IF NOT EXISTS note_edits_no_update BEFORE UPDATE ON note_edits"
    " BEGIN SELECT RAISE(ABORT, 'note_edits is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS note_edits_no_delete BEFORE DELETE ON note_edits"
    " BEGIN SELECT RAISE(ABORT, 'note_edits is append-only'); END",
    "CREATE TABLE IF NOT EXISTS note_aliases(source_key TEXT PRIMARY KEY, note_id INTEGER NOT NULL, at TEXT)",
    "CREATE TRIGGER IF NOT EXISTS note_aliases_no_update BEFORE UPDATE ON note_aliases"
    " BEGIN SELECT RAISE(ABORT, 'note_aliases is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS note_aliases_no_delete BEFORE DELETE ON note_aliases"
    " BEGIN SELECT RAISE(ABORT, 'note_aliases is append-only'); END",
)


def ensure_f7_schema(conn: sqlite3.Connection) -> None:
    """只在写命令和服务起来时调：建 note_edits、note_aliases 和它们的只追加触发器（只加不改）。"""
    if has_table(conn, "note_edits") and has_table(conn, "note_aliases"):
        return
    for sql in F7_SCHEMA:
        conn.execute(sql)


def slot_key(date: str, student: str) -> str:
    return "%s%s|%s" % (SLOT_PREFIX, date, student)


def note_edit(conn: sqlite3.Connection, note_id: int, student: str, date: str, old: str, new: str,
              source: Optional[str] = None) -> None:
    conn.execute("INSERT INTO note_edits(note_id,at,source,student,date,old_text,new_text) VALUES(?,?,?,?,?,?,?)",
                 (note_id, now_iso(), source or current_source(), student, date, old, new))


def renamed_map(conn: sqlite3.Connection) -> Dict[str, str]:
    """不在名单的旧名 → 现在名单里的名字。从改名 / 合并搬过来的流水（raw.from_student）推，顺着链走到名单里的人。"""
    step: Dict[str, str] = {}
    for r in conn.execute("SELECT student, raw FROM ledger WHERE raw LIKE '%\"from_student\"%' ORDER BY seq"):
        try:
            frm = json.loads(r["raw"]).get("from_student")
        except (ValueError, AttributeError):
            continue
        if isinstance(frm, str) and frm and frm != r["student"]:
            step[frm] = r["student"]
    if has_table(conn, "note_aliases"):     # 没流水的人：从换过 key 的上课内容格子推（inbox:日期|旧名 → 那格现在的学生）
        for r in conn.execute("SELECT a.source_key, n.student FROM note_aliases a JOIN notes n ON n.id=a.note_id ORDER BY a.rowid"):
            frm = str(r["source_key"]).split("|", 1)[-1]
            if frm and frm != r["student"] and frm not in step:
                step[frm] = r["student"]
    roster = {r["name"] for r in conn.execute("SELECT name FROM students")}
    out: Dict[str, str] = {}
    for a in step:
        if a in roster:
            continue
        cur, seen = a, {a}
        while cur not in roster and cur in step and step[cur] not in seen:
            cur = step[cur]
            seen.add(cur)
        if cur in roster:
            out[a] = cur
    return out


def slot_student(conn: sqlite3.Connection, v: Any) -> str:
    """上课内容的学生：同 roster_name（去两头空格、逐字相等）；改过名的说清改成了谁。"""
    try:
        return roster_name(conn, v)
    except LessonsError:
        if isinstance(v, str) and v.strip():
            to = renamed_map(conn).get(v.strip())
            if to:
                raise bad("这个名字在新课达已改名为 %s" % to)
        raise


def check_note_date(v: Any) -> str:
    if not isinstance(v, str):
        raise bad("日期要写 YYYY-MM-DD")
    d = check_date(v)
    if d < "2020-01-01":
        raise bad("日期太早了：%s" % d)
    if d > bj_today():
        raise bad("不能给以后的日子写上课内容（%s）" % d)
    return d


def set_slot(conn: sqlite3.Connection, student: Any, date: Any, body: Any, expected=None) -> Dict[str, Any]:
    """今天页那格上课内容：没有 → 建；有 → 改字；空白 → 清掉（行留着）；一样 → 不写。原文照存。"""
    if not isinstance(body, str):
        raise bad("上课内容要是文字")
    if len(body) > NOTE_BODY_MAX:
        raise bad("上课内容太长了（最多 %d 字）" % NOTE_BODY_MAX)
    if "\x00" in body:
        raise bad("上课内容里有不认识的字符")
    st = slot_student(conn, student)
    d = check_note_date(date)
    key = slot_key(d, st)
    clear = not body.strip()

    def go(c):
        r = c.execute("SELECT id, text FROM notes WHERE source_key=?", (key,)).fetchone()
        if expected is not None and (r["text"] if r else "") != expected:
            raise conflict("上课内容已变化，请重新核对")
        res = {"student": st, "date": d, "created": False, "cleared": clear, "unchanged": False}
        if r is None:
            if clear:
                return dict(res, id=None, text="", cleared=False, unchanged=True)
            cur = c.execute("INSERT INTO notes(student,date,text,source,source_key,created_at) VALUES(?,?,?,?,?,?)",
                            (st, d, body, current_source(), key, now_iso()))
            note_edit(c, cur.lastrowid, st, d, "", body)
            return dict(res, id=cur.lastrowid, text=body, created=True)
        new = "" if clear else body
        if r["text"] == new:
            return dict(res, id=r["id"], text=new, unchanged=True, cleared=False)
        c.execute("UPDATE notes SET text=? WHERE id=?", (new, r["id"]))
        note_edit(c, r["id"], st, d, r["text"], new)
        return dict(res, id=r["id"], text=new)
    return _tx_write(conn, go)


def _move_note_keys(conn: sqlite3.Connection, a: str, b: str) -> int:
    """改名 / 合并：a 的「那一格」key 换成 b 的；b 那天已有一格 → a 那格改成 inbox-merged:<id>（不再算那一格，行和字都在）。
    旧 key 记进 note_aliases（F2 再导一次时当已导过）。回：合并成 inbox-merged 的格数。"""
    ensure_f7_schema(conn)
    merged = 0
    for r in conn.execute("SELECT id, date, text, source_key FROM notes WHERE student=? AND source_key LIKE ?",
                          (a, SLOT_PREFIX + "%")).fetchall():
        if r["source_key"] != slot_key(r["date"], a):
            continue
        new = slot_key(r["date"], b)
        conn.execute("INSERT OR IGNORE INTO note_aliases(source_key,note_id,at) VALUES(?,?,?)", (r["source_key"], r["id"], now_iso()))
        if conn.execute("SELECT 1 FROM notes WHERE source_key=?", (new,)).fetchone():
            conn.execute("UPDATE notes SET source_key=? WHERE id=?", ("inbox-merged:%d" % r["id"], r["id"]))
            note_edit(conn, r["id"], b, r["date"], r["text"], r["text"], "合并 %s→%s" % (a, b))
            merged += 1
        else:
            conn.execute("UPDATE notes SET source_key=? WHERE id=?", (new, r["id"]))
    return merged


NOTE_LIVE_SQL = "(notes.text <> '' OR EXISTS(SELECT 1 FROM note_files f WHERE f.note_id = notes.id))"


def list_notes(conn: sqlite3.Connection, student: Optional[str] = None, date: Optional[str] = None,
               since: Optional[str] = None, include_cleared: bool = False) -> List[Dict[str, Any]]:
    sql = ("SELECT id,student,date,substr(text,1,40) AS head,source,text,source_key,created_at,"
           "(SELECT count(*) FROM note_files f WHERE f.note_id=notes.id) AS files FROM notes WHERE 1=1")
    args: List[Any] = []
    if student:
        sql += " AND student=?"
        args.append(student)
    if date:
        sql += " AND date=?"
        args.append(check_date(date))
    if since:
        sql += " AND date>=?"
        args.append(check_date(since, "起始日期"))
    if not include_cleared:
        sql += " AND " + NOTE_LIVE_SQL
    rows = [dict(r) for r in conn.execute(sql + " ORDER BY date, id", args)]
    last: Dict[int, str] = {}
    if rows and has_table(conn, "note_edits"):
        for r in conn.execute("SELECT note_id, max(at) AS at FROM note_edits GROUP BY note_id"):
            last[r["note_id"]] = r["at"]
    out = []
    for r in rows:
        d = {"id": r["id"], "student": r["student"], "date": r["date"], "head": r["head"], "source": r["source"],
             "files": r["files"], "text": r["text"], "slot": str(r["source_key"] or "").startswith(SLOT_PREFIX),
             "edited_at": last.get(r["id"]) or r["created_at"]}
        if include_cleared:
            d["cleared"] = r["text"] == "" and r["files"] == 0
        out.append(d)
    return out


def note_edits_of(conn: sqlite3.Connection, note_id: int) -> List[Dict[str, Any]]:
    if not has_table(conn, "note_edits"):
        return []
    return [dict(r) for r in conn.execute("SELECT at, source, student, date, old_text, new_text FROM note_edits"
                                          " WHERE note_id=? ORDER BY id DESC", (note_id,))]


# ---------- 账本每天备份（lessons.py backup；launchd 每日快照 定时跑） ----------
# 用 sqlite 在线备份拷真库（18782 开着、有 WAL 也行），先拷成 .tmp、integrity_check ok 了再改名；只留最新 N 份，多的进废纸篓。

BACKUP_RE = re.compile(r"^lessons-(\d{8})-(\d{6})\.db$")


def _trash_bin() -> str:
    fake = os.environ.get("LESSONS_TRASH_BIN")
    return fake if (fake and testing()) else "/usr/bin/trash"


def _bj_now() -> dt.datetime:
    fake = os.environ.get("LESSONS_FAKE_NOW")      # 测试模式下造「现在」（北京零点边上）
    if fake and testing():
        from zoneinfo import ZoneInfo
        return dt.datetime.fromisoformat(fake).astimezone(ZoneInfo(BJ_TZ))
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo(BJ_TZ))
    except Exception:  # noqa: BLE001
        return dt.datetime.utcnow() + dt.timedelta(hours=8)


def backup(db: Optional[str] = None, dest: Optional[str] = None, keep: Any = 30, if_due: bool = False) -> Dict[str, Any]:
    import filelock as fcntl
    import subprocess
    try:
        k = int(str(keep))
        if str(keep).strip() != str(k) or k < 1:
            raise ValueError
    except (TypeError, ValueError):
        raise bad("--keep 要是正整数（留几份），这次什么都没删")
    src = Path(db).expanduser() if db else data_dir() / "lessons.db"
    out = Path(dest).expanduser() if dest else data_dir() / "backups"
    if testing():
        guard_real_path(src)
        guard_real_path(out)
    if not src.is_file():
        raise LessonsError(EXIT_ERR, f"账本不在：{src}")
    try:
        if not out.is_dir():
            out.mkdir(parents=True, mode=0o700)
            os.chmod(out, 0o700)
    except OSError as e:
        raise LessonsError(EXIT_ERR, f"备份目录建不了：{out}（{e.strerror or e}）")
    now = _bj_now()
    day = now.strftime("%Y%m%d")
    try:
        lockf = open(out / ".backup.lock", "a+")
    except OSError as e:
        raise LessonsError(EXIT_ERR, f"备份目录写不进去：{out}（{e.strerror or e}）")
    try:
        try:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"skipped": True, "why": "另一个备份正在跑", "dir": str(out)}
        have = sorted(p.name for p in out.iterdir() if BACKUP_RE.match(p.name))
        if if_due and any(BACKUP_RE.match(n).group(1) == day for n in have):
            return {"skipped": True, "why": "今天（北京）已经有一份", "dir": str(out), "count": len(have),
                    "latest": have[-1] if have else None}
        name = f"lessons-{day}-{now.strftime('%H%M%S')}.db"
        if name in have:
            raise LessonsError(EXIT_ERR, f"同一秒已经有一份：{name}，过一秒再跑")
        final = out / name
        tmp = out / (name + ".tmp")
        try:
            s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
            try:
                d = sqlite3.connect(str(tmp))
                try:
                    s.backup(d)
                    ok = d.execute("PRAGMA integrity_check").fetchone()[0]
                finally:
                    d.close()
            finally:
                s.close()
            if ok != "ok":
                raise LessonsError(EXIT_ERR, f"拷出来的那份体检没过（{ok}），已丢掉")
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
        except LessonsError:
            _unlink(tmp)
            raise
        except (sqlite3.Error, OSError) as e:
            _unlink(tmp)
            raise LessonsError(EXIT_ERR, f"备份没成（{getattr(e, 'strerror', None) or e}），没留半截文件")
        have = sorted(p.name for p in out.iterdir() if BACKUP_RE.match(p.name))
        old = have[:-k] if len(have) > k else []
        trashed = []
        for n in old:
            if not Path(_trash_bin()).is_file():
                break  # 无系统废纸篓时保留旧快照
            r = subprocess.run([_trash_bin(), str(out / n)], capture_output=True, text=True)
            if r.returncode == 0:
                trashed.append(n)
        left = sorted(p.name for p in out.iterdir() if BACKUP_RE.match(p.name))
        return {"skipped": False, "path": str(final), "size": final.stat().st_size, "count": len(left), "keep": k,
                "trashed": trashed, "dir": str(out)}
    finally:
        lockf.close()


def _unlink(p: Path) -> None:
    try:
        p.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


# 试听只占时间。独立于课程、学生和流水，改约和取消都追加版本。
def trials(conn, first, last):
    if not has_table(conn, "trial_events"):
        return []
    return [dict(r) for r in conn.execute("""
        SELECT id,revision,name,date,start,end,teacher,memo FROM trial_events
        WHERE revision IN (SELECT max(revision) FROM trial_events GROUP BY id)
        AND cancelled=0 AND date BETWEEN ? AND ? ORDER BY date,start,id""", (first, last))]


def _check_trial(t, courses):
    for r in courses:
        if r["date"] != t["date"] or r["start"] >= t["end"] or r["end"] <= t["start"]:
            continue
        dual = r.get("dual")
        if dual:
            split = _minutes(r["start"]) + dual["minutes"]
            teachers = ([dual["left"]] if _minutes(t["start"]) < split else []) + (
                [dual["right"]] if _minutes(t["end"]) > split else [])
        else:
            teachers = [r["teacher"]]
        if t["teacher"] in teachers or "both" in teachers:
            raise conflict(f'{t["date"]} 试听与 {r["start"]}–{r["end"]} 的课重叠，请换时间或老师')


def week_end(mon):
    return (dt.date.fromisoformat(mon) + dt.timedelta(days=6)).isoformat()


def check_scheduled_trials(conn, first, last):
    weeks = {}
    for t in trials(conn, first, last):
        mon = monday_of(t["date"])
        if mon not in weeks:
            weeks[mon] = week_courses(conn, mon)
        _check_trial(t, weeks[mon])


def book_trial(conn, data, cancel=False):
    def go(c):
        c.execute("""CREATE TABLE IF NOT EXISTS trial_events(
            revision INTEGER PRIMARY KEY, id TEXT NOT NULL, name TEXT, date TEXT, start TEXT,
            end TEXT, teacher TEXT, memo TEXT, cancelled INTEGER, at TEXT, source TEXT)""")
        keys = {"name", "date", "start", "end", "teacher", "memo"}
        if set(data) - ({"id", "revision"} if cancel else keys | {"id", "revision"}):
            raise bad("试听预约参数不对")
        tid = data.get("id")
        if cancel or "id" in data or "revision" in data:
            if not isinstance(tid, str) or type(data.get("revision")) is not int:
                raise bad("改约或取消需要预约编号和版本")
            old = c.execute("SELECT * FROM trial_events WHERE id=? ORDER BY revision DESC LIMIT 1", (tid,)).fetchone()
            if not old or old["cancelled"] or old["revision"] != data["revision"]:
                raise conflict("预约已变动，请刷新后再试")
        else:
            tid = uuid.uuid4().hex
        if cancel:
            item = {k: old[k] for k in keys}
        else:
            if any(not isinstance(data.get(k, ""), str) or "\0" in data.get(k, "") for k in keys):
                raise bad("预约信息要用文字")
            item = {k: data.get(k, "").strip() for k in keys}
            if not 1 <= len(item["name"]) <= 80 or len(item["memo"]) > 500:
                raise bad("姓名要写 1–80 字，备注最多 500 字")
            if item["teacher"] not in COLORS:
                raise bad("请选择老师")
            day = check_date(item["date"])
            check_span(item["start"], item["end"])
            if day + " " + item["start"] < _bj_now().strftime("%Y-%m-%d %H:%M"):
                raise bad("请选择还没过去的时间（北京时间）")
            other = [r for r in trials(c, day, day) if r["id"] != tid]
            _check_trial(item, week_courses(c, day) + other)
        cur = c.execute("""INSERT INTO trial_events(id,name,date,start,end,teacher,memo,cancelled,at,source)
                         VALUES(:id,:name,:date,:start,:end,:teacher,:memo,:cancelled,:at,:source)""",
                        dict(item, id=tid, cancelled=cancel, at=now_iso(), source=current_source()))
        return dict(item, id=tid, revision=cur.lastrowid, cancelled=cancel)
    return _tx_write(conn, go)

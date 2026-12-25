"""引擎备课（3.3.0）：课达里给老师看的那一面。

一件备课 = 引擎里的一件委托（编号相同）。引擎的备课节点每走一步，用命令行 `lessons.py prep …` 往这里写一次；
课达 App 用 /v1/prep 读、/v1/prep/decide 把点头转给本机引擎、/v1/prep/release 解除。命令行和接口共用这里的函数。

- 自带三张表：preps（备课）、prep_events（只追加的变动记录）、prep_profiles（学生的乐器和级别）。
- 备课不进课堂记录那一格（notes）：家长素材、缺内容判断、对账都看不到它。
- 点头只有一个真相：引擎里那张卡。这里不存「已点头」，decide 只转达。
- 打开网址按一处配置的曲库台地址现拼（meta 表 prep_site_url，`prep site --url` 设），库里不存整条网址。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

import core
import inbox
from core import LessonsError, bad

STATUSES = ("在选歌", "等你点头", "放着", "卡住", "不备了", "已解除")
FINAL = ("不备了", "已解除")          # 到了这两个就不再变
PLAYING, RELEASED, DROPPED, STUCK = "放着", "已解除", "不备了", "卡住"
AGREED = (PLAYING, RELEASED)          # 老师点过头的
MASK = "这位学生"
NEAR = dt.timedelta(hours=3)          # prep at 的 near：同一天开始时间在那一刻前后 3 小时内
SITE_KEY = "prep_site_url"
SITE_DEFAULT = "http://127.0.0.1:8797"
ENGINE_TIMEOUT = 15
EXIT_UNSENT = 52                      # 引擎没应（服务回 502）
EXIT_MISSING = 44                     # 没有这条备课（服务回 404）
ID_RE = re.compile(r"^[\w.-]{1,80}$")
EID_RE = re.compile(r"^E\d{4,9}$")        # 和曲库台一致：E 加至少四位数字
# 带时区的 ISO 时刻（Z 或 ±HH:MM / ±HHMM）
TIME_RE = re.compile(r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}):(\d{2})(?::(\d{2})(?:[.,]\d+)?)?(?:[Zz]|([+-])(\d{2}):?(\d{2}))")
BJ = dt.timezone(dt.timedelta(hours=8))      # 课表是北京的墙上时间
URL_RE = re.compile(r"^https?://[^\s/?#]+(/[^\s?#]*)?$")
TEXT_MAX = {"song": 200, "eid": 12, "path": 500, "view": 40, "instrument": 40, "series": 80, "level": 40, "reason": 1000, "stuck": 500}
TEXT_CN = {"song": "歌名", "eid": "E 号", "path": "路径", "view": "播放方式", "instrument": "乐器", "series": "系列", "level": "级别",
           "reason": "理由", "stuck": "卡在哪"}
# 库里的列名（round、view 是 SQL 里有别的意思的词，列名避开）→ 对外的字段名
COLS = (("id", "id"), ("student", "student"), ("source_date", "source_date"), ("source_course", "source_course"),
        ("status", "status"), ("round_no", "round"), ("song", "song"), ("eid", "eid"), ("path", "path"),
        ("view_mode", "view"), ("instrument", "instrument"), ("series", "series"), ("level", "level"),
        ("reason", "reason"), ("stuck", "stuck"), ("created", "created"), ("updated", "updated"), ("released", "released"))
COL_OF = {k: c for c, k in COLS}
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS preps(id TEXT PRIMARY KEY, student TEXT NOT NULL, source_date TEXT NOT NULL,"
    " source_course TEXT NOT NULL, status TEXT NOT NULL, round_no INTEGER NOT NULL DEFAULT 1,"
    " song TEXT NOT NULL DEFAULT '', eid TEXT NOT NULL DEFAULT '', path TEXT NOT NULL DEFAULT '',"
    " view_mode TEXT NOT NULL DEFAULT '', instrument TEXT NOT NULL DEFAULT '', series TEXT NOT NULL DEFAULT '',"
    " level TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT '', stuck TEXT NOT NULL DEFAULT '',"
    " created TEXT NOT NULL, updated TEXT NOT NULL, released TEXT)",
    "CREATE TABLE IF NOT EXISTS prep_events(id INTEGER PRIMARY KEY AUTOINCREMENT, prep TEXT NOT NULL, action TEXT NOT NULL,"
    " data TEXT, at TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS prep_profiles(student TEXT PRIMARY KEY, instrument TEXT NOT NULL DEFAULT '',"
    " series TEXT NOT NULL DEFAULT '', level TEXT NOT NULL DEFAULT '', updated TEXT NOT NULL)",
)
APPEND_ONLY = ("prep_events",)
TABLES = ("preps", "prep_events", "prep_profiles")


# ---------------------------------------------------------------- 表

def has_schema(conn: sqlite3.Connection) -> bool:
    return all(core.has_table(conn, t) for t in TABLES)


def ensure_schema(conn: sqlite3.Connection) -> None:
    """建备课的三张表和变动记录的只追加触发器（只加不改；能重跑；在一个事务里）。只在写和服务起来时调。"""
    if has_schema(conn):
        return
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for sql in SCHEMA:
            conn.execute(sql)
        for t in APPEND_ONLY:
            for op in ("UPDATE", "DELETE"):
                conn.execute(f"CREATE TRIGGER IF NOT EXISTS {t}_no_{op.lower()} BEFORE {op} ON {t}"
                             f" BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END")
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def tx_write(conn: sqlite3.Connection, fn, *a, **kw):
    """写的外壳：一个事务（BEGIN IMMEDIATE），表不在就先建，出错整体回滚。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        ensure_schema(conn)
        r = fn(conn, *a, **kw)
        conn.execute("COMMIT")
        return r
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def now() -> str:
    """北京现在（带 +08:00）。命令行由引擎在 Mac 的时区里跑、服务在北京时区里跑，存的时候统一。"""
    return core._bj_now().replace(microsecond=0).isoformat()


def event(conn: sqlite3.Connection, prep_id: str, action: str, data: Any) -> None:
    conn.execute("INSERT INTO prep_events(prep,action,data,at,source) VALUES(?,?,?,?,?)",
                 (prep_id, action, json.dumps(data, ensure_ascii=False, sort_keys=True), now(), core.current_source()))


def view(r: Any) -> Dict[str, Any]:
    return {k: r[c] for c, k in COLS}


def source_start(w: inbox.Weeks, date: str, course: str) -> str:
    """来源那节课在来源那天的开始钟点 "HH:MM"；那天课表上查不到这节 → ""。"""
    for r in w.of(date):
        if r["course"] == course:
            return r["start"] or ""
    return ""


def shown(conn: sqlite3.Connection, r: Any, w: Optional[inbox.Weeks] = None) -> Dict[str, Any]:
    """对外的一条备课：库里的字段加 source_start（现查课表，不存）。"""
    p = view(r)
    out: Dict[str, Any] = {}
    for k, v in p.items():
        out[k] = v
        if k == "source_course":
            out["source_start"] = source_start(w or inbox.Weeks(conn), p["source_date"], p["source_course"])
    return out


def row(conn: sqlite3.Connection, prep_id: str) -> Optional[sqlite3.Row]:
    if not core.has_table(conn, "preps"):
        return None
    return conn.execute("SELECT * FROM preps WHERE id=?", (prep_id,)).fetchone()


# ---------------------------------------------------------------- 校验

def check_id(v: Any) -> str:
    if not isinstance(v, str) or not ID_RE.match(v):
        raise bad("委托编号不对")
    return v


def student_name(conn: sqlite3.Connection, v: Any) -> str:
    """学生要在课达里；改过名、合并掉的旧名认成现在的名字。"""
    if not isinstance(v, str) or not v.strip():
        raise bad("要写学生")
    n = v.strip()
    if core.student_exists(conn, n):
        return n
    to = core.renamed_map(conn).get(n)
    if to:
        return to
    raise bad("课达里没有这个学生：%s" % n)


def check_day(v: Any, label: str = "日期") -> str:
    """备课的日期：可以是将来的。"""
    if not isinstance(v, str):
        raise bad("%s要写 YYYY-MM-DD" % label)
    d = core.check_date(v.strip(), label)
    if d < "2020-01-01":
        raise bad("%s太早了：%s" % (label, d))
    return d


def _text(v: Any, key: str) -> str:
    if not isinstance(v, str):
        raise bad("%s要是文字" % TEXT_CN[key])
    v = v.strip()
    if "\x00" in v:
        raise bad("%s里有不认识的字符" % TEXT_CN[key])
    if len(v) > TEXT_MAX[key]:
        raise bad("%s太长了（最多 %d 字）" % (TEXT_CN[key], TEXT_MAX[key]))
    return v


def _round(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, str)) or not re.fullmatch(r"\d{1,6}", str(v).strip()):
        raise bad("轮次要是整数")
    return int(str(v).strip())


# ---------------------------------------------------------------- 写：备课

def put(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """按委托编号写一条。d = {id, student, date, course, status, round?, song?, eid?, path?, view?, instrument?, series?,
    level?, reason?, stuck?}，值是 None = 没给（保留原值；新建时按空）。重复写结果一样（内容没变就不写、不留变动记录）。
    「放着」要同时有歌名和 E 号；「卡在哪」只跟着「卡住」，状态不是「卡住」就清空。
    「已解除」「不备了」不许变回别的；「已解除」只能从「放着」来。"""
    d = d if isinstance(d, dict) else {}
    extra = sorted(set(d) - {"id", "student", "date", "course", "status", "round"} - set(TEXT_MAX))
    if extra:
        raise bad("不认识的参数：" + "、".join(extra))
    pid = check_id(d.get("id"))
    given: Dict[str, Any] = {}
    if d.get("status") is not None:
        if d["status"] not in STATUSES:
            raise bad("状态只能是：" + "、".join(STATUSES))
        given["status"] = d["status"]
    if d.get("date") is not None:
        given["source_date"] = check_day(d["date"], "来源日期")
    if d.get("course") is not None:
        if not isinstance(d["course"], str) or not core.ID_RE.match(d["course"].strip()):
            raise bad("来源课号不对")
        given["source_course"] = d["course"].strip()
    if d.get("round") is not None:
        given["round"] = _round(d["round"])
    for k in TEXT_MAX:
        if d.get(k) is not None:
            given[k] = _text(d[k], k)
    if given.get("eid") and not EID_RE.match(given["eid"]):
        raise bad("E 号不对：%s（要是 E 加至少四位数字）" % given["eid"])

    def need_song(p: Dict[str, Any]) -> None:
        if p["status"] == PLAYING and not (p["song"] and p["eid"]):
            raise bad("「放着」要有歌名和 E 号（现在缺%s）" % "、".join(w for k, w in (("song", "歌名"), ("eid", "E 号")) if not p[k]))

    def go(c):
        if d.get("student") is not None:
            given["student"] = student_name(c, d["student"])
        old = row(c, pid)
        t = now()
        if old is None:
            miss = [w for k, w in (("student", "学生"), ("source_date", "来源日期"), ("source_course", "来源课号"), ("status", "状态"))
                    if k not in given]
            if miss:
                raise bad("新的一条备课要写：" + "、".join(miss))
            if given["status"] == RELEASED:
                raise bad("还没放着的备课不能直接记成「已解除」")
            new = {k: "" for k in TEXT_MAX}
            new.update(id=pid, round=1, created=t, updated=t, released=None)
            new.update(given)
            if new["status"] != STUCK:
                new["stuck"] = ""
            need_song(new)
            c.execute("INSERT INTO preps(%s) VALUES(%s)" % (",".join(COL_OF[k] for k in new), ",".join("?" * len(new))),
                      [new[k] for k in new])
            event(c, pid, "add", new)
            return {"ok": True, "prep": shown(c, row(c, pid))}
        cur = view(old)
        merged = dict(cur, **given)
        if merged["status"] != STUCK:
            merged["stuck"] = ""                # 卡住的原因只跟着「卡住」：状态一走就清掉
        changes = {k: merged[k] for k in list(given) + ["stuck"] if cur[k] != merged[k]}
        if "status" in changes:
            if cur["status"] in FINAL:
                raise bad("这条备课已经是「%s」，不能再改成「%s」" % (cur["status"], changes["status"]))
            if changes["status"] == RELEASED and cur["status"] != PLAYING:
                raise bad("只有「放着」的备课能解除（现在是「%s」）" % cur["status"])
            if changes["status"] == RELEASED:
                changes["released"] = t
        if not changes:
            return {"ok": True, "prep": shown(c, old)}
        need_song(dict(cur, **changes))
        changes["updated"] = t
        c.execute("UPDATE preps SET %s WHERE id=?" % ",".join(COL_OF[k] + "=?" for k in changes), [changes[k] for k in changes] + [pid])
        event(c, pid, "put", {k: {"from": cur[k], "to": v} for k, v in changes.items() if k != "updated"})
        return {"ok": True, "prep": shown(c, row(c, pid))}
    return tx_write(conn, go)


def release(conn: sqlite3.Connection, prep_id: Any) -> Dict[str, Any]:
    """解除：只把这一条从「放着」改成「已解除」，不删行、不碰曲库。已经解除的再解除一次 = 原样回。"""
    pid = check_id(prep_id)

    def go(c):
        old = row(c, pid)
        if old is None:
            raise LessonsError(EXIT_MISSING, "没有这条备课")
        if old["status"] == RELEASED:
            return {"ok": True, "prep": shown(c, old)}
        if old["status"] != PLAYING:
            raise bad("只有「放着」的备课能解除（现在是「%s」）" % old["status"])
        t = now()
        c.execute("UPDATE preps SET status=?, released=?, updated=? WHERE id=?", (RELEASED, t, t, pid))
        event(c, pid, "release", {"status": {"from": old["status"], "to": RELEASED}})
        return {"ok": True, "prep": shown(c, row(c, pid))}
    return tx_write(conn, go)


# ---------------------------------------------------------------- 写：学生的乐器和级别

def profile_view(r: Any) -> Dict[str, Any]:
    return {"student": r["student"], "instrument": r["instrument"], "series": r["series"], "level": r["level"], "updated": r["updated"]}


def profile_of(conn: sqlite3.Connection, student: str) -> Optional[Dict[str, Any]]:
    if not core.has_table(conn, "prep_profiles"):
        return None
    r = conn.execute("SELECT * FROM prep_profiles WHERE student=?", (student,)).fetchone()
    return profile_view(r) if r is not None else None


def profile_set(conn: sqlite3.Connection, student: Any, instrument: Any, series: Any = None, level: Any = None) -> Dict[str, Any]:
    """记学生的乐器和级别。系列、级别没给：乐器没变就保留原值，乐器换了就清空（原来的级别是另一样乐器的）。"""
    ins = _text(instrument, "instrument") if instrument is not None else ""
    if not ins:
        raise bad("要写乐器")
    ser = _text(series, "series") if series is not None else None
    lev = _text(level, "level") if level is not None else None

    def go(c):
        st = student_name(c, student)
        old = profile_of(c, st)
        keep = old is not None and old["instrument"] == ins
        new = {"student": st, "instrument": ins,
               "series": ser if ser is not None else (old["series"] if keep else ""),
               "level": lev if lev is not None else (old["level"] if keep else "")}
        if old is not None and all(old[k] == new[k] for k in new):
            return {"ok": True, "profile": old}
        t = now()
        if old is None:
            c.execute("INSERT INTO prep_profiles(student,instrument,series,level,updated) VALUES(?,?,?,?,?)",
                      (st, new["instrument"], new["series"], new["level"], t))
        else:
            c.execute("UPDATE prep_profiles SET instrument=?, series=?, level=?, updated=? WHERE student=?",
                      (new["instrument"], new["series"], new["level"], t, st))
        event(c, "profile:" + st, "profile", {"from": old, "to": new})
        return {"ok": True, "profile": profile_of(c, st)}
    return tx_write(conn, go)


# ---------------------------------------------------------------- 读：这一刻在上哪节课

class _Mine:
    """给 inbox.match 用的课表：只留某位老师的课（没给老师 = 全部）。"""

    def __init__(self, w: inbox.Weeks, teacher: Optional[str]):
        self.w, self.teacher = w, teacher

    def of(self, day: str) -> List[Dict[str, Any]]:
        return [r for r in self.w.of(day) if not self.teacher or self.teacher in inbox.teachers_of(r)]


def bj_time(v: Any) -> dt.datetime:
    """带时区的 ISO 时刻 → 那一刻的北京时间（固定 +08:00）的日期和钟点。
    课表是北京的墙上时间；Mac 在太平洋时间、手机可能在任何时区，同一个瞬间不管写成哪个时区，对到的都是同一节课。"""
    if not isinstance(v, str) or not v.strip():
        raise bad("要写时刻（带时区的 ISO 时间，如 2026-12-13T15:04:05+08:00）")
    m = TIME_RE.fullmatch(v.strip())
    if not m:
        raise bad("时刻不对：%s（要带时区的 ISO 时间，如 2026-12-13T15:04:05+08:00）" % v)
    try:
        off = dt.timedelta(0)
        if m.group(5):
            off = dt.timedelta(hours=int(m.group(6)), minutes=int(m.group(7))) * (-1 if m.group(5) == "-" else 1)
        if abs(off) > dt.timedelta(hours=14) or int(m.group(7) or 0) > 59:
            raise ValueError("offset")
        t = dt.datetime.combine(dt.date.fromisoformat(m.group(1)), dt.time(int(m.group(2)), int(m.group(3)), int(m.group(4) or 0)),
                                dt.timezone(off))
        return t.astimezone(BJ).replace(tzinfo=None)
    except (ValueError, OverflowError):
        raise bad("时刻不对：%s" % v)


def at(conn: sqlite3.Connection, time: Any, teacher: Any = None) -> Dict[str, Any]:
    """那一刻先换算到北京时间，再对课表。
    lessons：那一刻在上的课（照 inbox.match：正在上的；一节都没有时取开始前、结束后 10 分钟以内的）。
    near：北京同一天开始时间在那一刻前后 3 小时内的（含 lessons）。只读。"""
    t = bj_time(time)
    if teacher is not None:
        if not isinstance(teacher, str) or teacher.strip() not in core.COLORS:
            raise bad("老师只认：" + " ".join(core.COLORS))
        teacher = teacher.strip()
    w = _Mine(inbox.Weeks(conn), teacher)
    day = t.date().isoformat()
    rows = {r["course"]: r for r in w.of(day)}

    def lesson(r: Dict[str, Any]) -> Dict[str, Any]:
        return {"course": r["course"], "name": r["name"] or "", "date": day, "start": r["start"], "end": r["end"],
                "students": list(r["students"]), "teacher": r["teacher"] or ""}
    hits = [lesson(rows[h["course"]]) for h in inbox.match(t, w) if h["course"] in rows]
    near = []
    for r in rows.values():
        try:
            a = dt.datetime.combine(t.date(), dt.time.fromisoformat(r["start"]))
        except ValueError:
            continue
        if abs(a - t) <= NEAR:
            near.append(lesson(r))
    have = {x["course"] for x in near}
    near += [x for x in hits if x["course"] not in have]
    key = lambda x: (x["start"], x["end"], x["course"])      # noqa: E731
    return {"ok": True, "lessons": sorted(hits, key=key), "near": sorted(near, key=key)}


# ---------------------------------------------------------------- 读：备课要用的线索

def all_names(conn: sqlite3.Connection) -> List[str]:
    """课达里所有学生的名字，加改过名、合并掉的旧名和老资料里的旧写法；长的在前（先换长的，不留半个名字）。"""
    names = {r["name"] for r in conn.execute("SELECT name FROM students")}
    if core.has_table(conn, "ledger"):
        ren = core.renamed_map(conn)
        names |= set(ren) | set(ren.values())
        for r in conn.execute("SELECT DISTINCT student FROM ledger"):      # 删掉、合并走的人，流水里还有名字
            names.add(r["student"])
    names |= {r["student"] for r in conn.execute("SELECT DISTINCT student FROM notes")}
    names |= set(inbox.OLD_NAMES) | set(inbox.OLD_NAMES.values())
    return sorted((n for n in names if isinstance(n, str) and n.strip()), key=lambda n: (-len(n), n))


def mask(text: str, names: List[str]) -> str:
    for n in names:
        text = text.replace(n, MASK)
    return text


def context(conn: sqlite3.Connection, student: Any) -> Dict[str, Any]:
    """这位学生的乐器和级别、最近 3 条课堂记录（名字都换成「这位学生」）、正放着的歌、
    以前点过头的备课（放着、已解除）记过的乐器。只读。"""
    st = student_name(conn, student)
    names = all_names(conn)
    notes = [{"date": r["date"], "text": mask(r["text"], names)} for r in conn.execute(
        "SELECT date, text FROM notes WHERE student=? AND trim(text) <> '' ORDER BY date DESC, id DESC LIMIT 3", (st,))]
    p = profile_of(conn, st) or {"instrument": "", "series": "", "level": ""}
    playing: List[Dict[str, Any]] = []
    past: List[str] = []
    if core.has_table(conn, "preps"):
        for r in conn.execute("SELECT * FROM preps WHERE student=? ORDER BY updated DESC, id DESC", (st,)):
            if r["status"] == PLAYING:
                playing.append({"id": r["id"], "song": r["song"], "eid": r["eid"]})
            if r["status"] in AGREED and r["instrument"] and r["instrument"] not in past:
                past.append(r["instrument"])            # 只算老师点过头的（放着、已解除）；没定下来的那些行里的乐器不算
    return {"ok": True, "student": st, "instrument": p["instrument"], "series": p["series"], "level": p["level"],
            "notes": notes, "playing": playing, "past_instruments": past}


# ---------------------------------------------------------------- 读：这一天看得到的备课

def site_url(conn: sqlite3.Connection) -> str:
    r = conn.execute("SELECT value FROM meta WHERE key=?", (SITE_KEY,)).fetchone() if core.has_table(conn, "meta") else None
    return (r["value"] if r is not None and r["value"] else SITE_DEFAULT).rstrip("/")


def site_set(conn: sqlite3.Connection, url: Any) -> Dict[str, Any]:
    """设曲库台地址（手机浏览器打得开的那个）。只存在 meta 表这一处；改了马上生效，不用重启。"""
    if not isinstance(url, str) or not URL_RE.match(url.strip()):
        raise bad("曲库台地址要写成 http(s)://主机[:端口]")
    u = url.strip().rstrip("/")

    def go(c):
        old = site_url(c)
        c.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (SITE_KEY, u))
        if old != u:
            event(c, "site", "site", {"from": old, "to": u})
        return {"ok": True, "site": u}
    return tx_write(conn, go)


def open_url(site: str, p: Dict[str, Any]) -> str:
    """<曲库台地址>/e/<E 号>?n=<歌名>&v=<播放方式>（百分号编码）。歌名或 E 号缺一样就不拼（回 ""）。"""
    if not (p["song"] and p["eid"]):
        return ""
    q = [("n", p["song"])] + ([("v", p["view"])] if p["view"] else [])
    return "%s/e/%s?%s" % (site, urllib.parse.quote(p["eid"], safe=""), urllib.parse.urlencode(q, quote_via=urllib.parse.quote))


def visible(conn: sqlite3.Connection, date: Any = None, urls: bool = False) -> Dict[str, Any]:
    """这一天各节课看得到的备课：
    - 从来源那节课那天起，这位学生之后每个有课的日子都看得到，直到解除；
    - 「不备了」只在来源那天看得到；「已解除」不显示；
    - 一位学生可以同时有几条，各是各的；
    - 学生已经不在课达里了（student remove 删掉的）：他的备课不显示，行留着。
    urls：状态是「放着」的带一个现拼的打开网址（接口用）。只读。"""
    day = check_day(date, "日期") if date is not None else core.bj_today()
    items: List[Dict[str, Any]] = []
    if core.has_table(conn, "preps"):
        w = inbox.Weeks(conn)
        here = {n for r in w.of(day) for n in r["students"]}
        alive = {r["name"] for r in conn.execute("SELECT name FROM students")}
        site = site_url(conn) if urls else ""
        for r in conn.execute("SELECT * FROM preps WHERE source_date<=? AND status<>? ORDER BY student, created, id", (day, RELEASED)):
            p = shown(conn, r, w)
            if p["student"] not in alive:
                continue
            if p["status"] == DROPPED and p["source_date"] != day:
                continue
            if p["source_date"] != day and p["student"] not in here:
                continue
            if urls and p["status"] == PLAYING and open_url(site, p):
                p["url"] = open_url(site, p)
            items.append(p)
    return {"ok": True, "date": day, "items": items}


# ---------------------------------------------------------------- 点头：只转达给本机引擎

def engine_url(path: str = "/api/decide") -> str:
    """本机引擎的地址：和对账报收件台用同一个（audit.inbox_url，LESSONS_INBOX_URL 可换），只换路径。"""
    import audit
    u = urllib.parse.urlsplit(audit.inbox_url())
    return urllib.parse.urlunsplit((u.scheme, u.netloc, path, "", ""))


def decide_check(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """核请求、核这条备课在课达里（只读）。回要转给引擎的四样：{id, round, choice, text}。
    round 没带就不转这一项（引擎对委托卡自己会拒）；note 没带、空的都照转成 text。"""
    d = d if isinstance(d, dict) else {}
    extra = sorted(set(d) - {"id", "round", "choice", "note"})
    if extra:
        raise bad("不认识的参数：" + "、".join(extra))
    pid = check_id(d.get("id"))
    rnd = _round(d["round"]) if d.get("round") is not None else None
    choice = d.get("choice")
    if not isinstance(choice, str) or not choice.strip() or len(choice) > 80:
        raise bad("缺参数：choice")
    note = d.get("note")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > 2000:
        raise bad("备注要是文字（最多 2000 字）")
    if row(conn, pid) is None:
        raise LessonsError(EXIT_MISSING, "没有这条备课")
    req: Dict[str, Any] = {"id": pid, "choice": choice.strip(), "text": note}
    if rnd is not None:
        req["round"] = rnd
    return req


def decide_send(req: Dict[str, Any]) -> Dict[str, Any]:
    """把点头原样转给本机引擎的 /api/decide。课达自己什么都不改。
    引擎没应、回 200 但正文不是 JSON 对象或没明写 ok: true → 「没送到」（服务回 502）；
    引擎 404 → 「已经定过了」（409）；引擎 400 → 引擎的原因（400）。"""
    body = json.dumps(req, ensure_ascii=False).encode("utf-8")
    rq = urllib.request.Request(engine_url(), body, {"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))      # 本机回环，不走系统代理

    def said(raw: bytes) -> Optional[Dict[str, Any]]:
        try:
            v = json.loads(raw.decode("utf-8"))
            return v if isinstance(v, dict) else None
        except (ValueError, UnicodeDecodeError):
            return None
    try:
        with opener.open(rq, timeout=ENGINE_TIMEOUT) as r:
            o = said(r.read())
            if o is None:
                raise LessonsError(EXIT_UNSENT, "没送到：引擎回的不是 JSON 对象（%s）" % r.status)
            if r.status != 200 or o.get("ok") is not True:      # 要明写 ok: true 才算收下
                raise LessonsError(EXIT_UNSENT, "没送到：引擎回 %s，没说收下%s" % (r.status, ("（%s）" % o["error"]) if o.get("error") else ""))
            return {"ok": True, "msg": str(o.get("msg") or o.get("message") or "")}
    except urllib.error.HTTPError as e:
        why = str((said(e.read() or b"") or {}).get("error") or "")
        if e.code == 404:
            raise core.conflict("已经定过了")
        if e.code == 400:
            raise bad(why or "引擎没收下")
        raise LessonsError(EXIT_UNSENT, "没送到：引擎回 %d%s" % (e.code, ("（%s）" % why) if why else ""))
    except (OSError, ValueError) as e:      # 连不上、超时、断了（URLError 是 OSError）
        raise LessonsError(EXIT_UNSENT, "没送到：引擎没应（%s）" % (getattr(e, "reason", None) or e))


# ---------------------------------------------------------------- 改名 / 合并（core.rename、core.merge 的同一事务里调）

def move_student(conn: sqlite3.Connection, a: str, b: str) -> Dict[str, int]:
    """备课和乐器级别跟着学生走：a 的备课改记在 b 名下；乐器级别 b 自己有就用 b 的，没有就接 a 的。"""
    if not has_schema(conn):
        return {"preps": 0}
    ids = [r["id"] for r in conn.execute("SELECT id FROM preps WHERE student=? ORDER BY id", (a,))]
    if ids:
        conn.execute("UPDATE preps SET student=?, updated=? WHERE student=?", (b, now(), a))
        for i in ids:
            event(conn, i, "student", {"from": a, "to": b})
    pa, pb = profile_of(conn, a), profile_of(conn, b)
    if pa is not None:
        if pb is None:
            conn.execute("UPDATE prep_profiles SET student=? WHERE student=?", (b, a))
        else:
            conn.execute("DELETE FROM prep_profiles WHERE student=?", (a,))
        event(conn, "profile:" + b, "student", {"from": a, "to": b, "was": pa, "kept": pb or dict(pa, student=b)})
    return {"preps": len(ids)}

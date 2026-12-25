from __future__ import annotations

# 今天、报表、对照表。都从 core 的完整重放算出来，不存中间结果。

import csv
import io
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

import core
from core import DAYS

STATUS = {"lesson": "上课", "leave": "请假", "noshow": "旷课"}
RENEW_LIMIT = 2


def day_status(conn: sqlite3.Connection, student: str, date: str) -> List[Dict[str, Any]]:
    rows = core.effective(core.ledger_rows(conn, student))
    return [{"id": r["id"], "status": STATUS[r["kind"]], "time": r["time"]}
            for r in rows if r["date"] == date and r["kind"] in STATUS]


def now_hm() -> str:
    return core.dt.datetime.now().strftime("%H:%M")


def renew_soon(states: List[Dict[str, Any]]) -> Dict[str, Any]:
    items, paused_n = [], 0
    for s in states:
        if not s["has_start"] or s["total"] > RENEW_LIMIT:
            continue
        if s["paused"]:
            paused_n += 1
            continue
        items.append({"student": s["student"], "remaining": s["remaining"], "pending": s["pending"],
                      "total": s["total"], "owed": s["total"] < 0,
                      "label": "欠课" if s["total"] < 0 else ""})
    items.sort(key=lambda x: (x["total"], x["student"]))
    return {"limit": RENEW_LIMIT, "items": items, "paused_not_listed": paused_n,
            "no_start": sum(1 for s in states if not s["has_start"])}


def makeup_due(states: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for s in states:
        if s["has_start"] and s["pending"] > 0:
            out.append({"student": s["student"], "pending": s["pending"], "paused": bool(s["paused"]),
                        "leave_dates": [l["date"] for l in s["leaves"] if l["into"] > 0]})
    out.sort(key=lambda x: (-x["pending"], x["student"]))
    return out


# ---------- 待补的过期课（课过了、课表上有、流水里没记） ----------
# 口径照老课达「缺记录」：每个学生从起点（最近一条没撤销的起始余额，没有就第一次缴费）之后、今天以前，
# 课表上有课、当天却没有上课 / 请假 / 旷课流水的，列出来；暂停之后、课包期间、点过「没上」的不算。
# 课表只有现在的固定课表加每周改动，往回推；以前课表不一样时会多列，点「没上」就不再提醒。

GAP_SCHEMA = ("CREATE TABLE IF NOT EXISTS gap_dismissed(student TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL, "
              "at TEXT, source TEXT, PRIMARY KEY(student, date, time))")
RECORDED = ("lesson", "leave", "noshow")


def norm_span(t: Optional[str]) -> str:
    return (t or "").replace("–", "-")


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def gap_start(rows: List[sqlite3.Row]) -> Optional[str]:
    """起点 = 最近一条没撤销的起始余额（F9 照老课达 补记录.starts：没有起始余额的人不算待补）。"""
    eff = core.effective(rows)
    ops = [r for r in eff if r["kind"] == "opening"]
    return ops[-1]["date"] if ops else None


# ---------- F9：以前的固定课表（照老课达 签课表.version_days / entries_asof） ----------
# 老课达每次改固定课表前把旧表存成 备份/基础排课_YYYYMMDD_*.json；那天 d 用的课表 = d 之后第一次改动前的那份
# （同一天只留最早一份，当天改的算当天起生效）。gaps import-history 只读导进 course_history（只加），这里照同样的规则挑。

HISTORY_SCHEMA = ("CREATE TABLE IF NOT EXISTS course_history(changed_on TEXT PRIMARY KEY, file TEXT NOT NULL, rows TEXT NOT NULL, "
                  "at TEXT, source TEXT)")
HISTORY_TRIGGERS = (
    "CREATE TRIGGER IF NOT EXISTS course_history_no_update BEFORE UPDATE ON course_history BEGIN SELECT RAISE(ABORT,'course_history 只加不改'); END",
    "CREATE TRIGGER IF NOT EXISTS course_history_no_delete BEFORE DELETE ON course_history BEGIN SELECT RAISE(ABORT,'course_history 只加不改'); END",
)


def history_versions(conn: sqlite3.Connection) -> List[tuple]:
    if not has_table(conn, "course_history"):
        return []
    return [(r["changed_on"], r["rows"]) for r in conn.execute("SELECT changed_on, rows FROM course_history ORDER BY changed_on")]


def history_rows(raw: str, ren: Dict[str, str]) -> List[Dict[str, Any]]:
    """老课达的一份旧课表 → 新课达 courses 行的样子（改过名的换成现名）。"""
    out = []
    for r in json.loads(raw):
        names = [ren.get(n, n) for n in (r.get("studentNames") or [])]
        out.append({"id": r["id"], "name": r.get("name"), "students": json.dumps(names, ensure_ascii=False), "day": r["day"],
                    "start": r["start"], "end": r["end"], "teacher": r.get("teacher"), "units": r.get("units", 1),
                    "dual": json.dumps(r["dual"], ensure_ascii=False) if r.get("dual") else None, "removed": 0, "source": "import"})
    return out


def gap_week(conn: sqlite3.Connection, mon: str, vers: Optional[List[tuple]] = None,
             ren: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    """待补用的某一周的课：过去的日子按当时的固定课表（course_history）+ 这一周的改动；这周以后没改过就和 week_courses 一样。"""
    vers = history_versions(conn) if vers is None else vers
    cur = core.week_courses(conn, mon)
    if not vers or vers[-1][0] <= mon:
        return cur
    ren = core.renamed_map(conn) if ren is None else ren
    m = core.dt.date.fromisoformat(mon)
    out: List[Dict[str, Any]] = []
    built: Dict[str, List[Dict[str, Any]]] = {}
    for i in range(7):
        d = (m + core.dt.timedelta(days=i)).isoformat()
        v = next((raw for day, raw in vers if day > d), None)
        if v is None:
            out += [c for c in cur if c["date"] == d]
            continue
        if v not in built:
            built[v] = core.week_courses(conn, mon, base_rows=history_rows(v, ren))
        out += [c for c in built[v] if c["date"] == d]
    out.sort(key=lambda x: (x["date"], x["start"], x["course"]))
    return out


def gaps(conn: sqlite3.Connection, student: Optional[str] = None, since: Optional[str] = None,
         today: Optional[str] = None) -> Dict[str, Any]:
    today = today or core.today_str()
    names = [student] if student else [r["name"] for r in conn.execute("SELECT name FROM students ORDER BY name")]
    by: Dict[str, List[sqlite3.Row]] = {n: [] for n in names}
    for r in core.ledger_rows(conn, student):
        if r["student"] in by:
            by[r["student"]].append(r)
    start, days = {}, set()
    for n in names:
        st = gap_start(by[n])
        if st:
            start[n] = st
        for r in core.effective(by[n]):
            if r["kind"] in RECORDED:
                days.add((n, r["date"]))
    paused = {r["name"]: r["paused_since"] for r in conn.execute("SELECT name, paused_since FROM students") if r["paused_since"]}
    gone = set()
    if has_table(conn, "gap_dismissed"):
        gone = {(r["student"], r["date"], r["time"]) for r in conn.execute("SELECT * FROM gap_dismissed")}
    pk: Dict[str, List[sqlite3.Row]] = {}
    for r in conn.execute("SELECT student, start, end FROM packages"):
        pk.setdefault(r["student"], []).append(r)
    items: List[Dict[str, Any]] = []
    if start:
        first = min(start.values())
        if since:
            first = max(first, core.check_date(since, "起始日期"))
        mon = core.dt.date.fromisoformat(core.monday_of(first))
        end = core.dt.date.fromisoformat(today)
        vers, ren = history_versions(conn), core.renamed_map(conn)
        while mon <= end:
            for c in gap_week(conn, mon.isoformat(), vers, ren):
                d = c["date"]
                if d >= today or (since and d < since):
                    continue
                span = f"{c['start']}-{c['end']}"
                for n in c["students"]:
                    if n not in start or d <= start[n] or (n, d) in days or (n, d, span) in gone:
                        continue
                    if n in paused and d >= paused[n]:
                        continue
                    if any(p["start"] and p["end"] and p["start"] <= d <= p["end"] for p in pk.get(n, [])):
                        continue
                    items.append({"student": n, "date": d, "weekday": c["day"], "time": span, "course": c["course"],
                                  "teacher": c["teacher"], "units": c["units"] if c["units"] in (1, 2) else 1})
            mon += core.dt.timedelta(days=7)
    items.sort(key=lambda x: (x["date"], x["time"], x["student"]))
    cnt: Dict[str, int] = {}
    for x in items:
        cnt[x["student"]] = cnt.get(x["student"], 0) + 1
    return {"today": today, "total": len(items),
            "by_student": [{"student": k, "count": v} for k, v in sorted(cnt.items())], "items": items}


def today(conn: sqlite3.Connection, date: str) -> Dict[str, Any]:
    d = core.dt.date.fromisoformat(date)
    mon = (d - core.dt.timedelta(days=d.weekday())).isoformat()
    sessions = [c for c in core.week_courses(conn, mon) if c["date"] == date]
    # F7：清掉的那格（text 空、没文件）不算有课堂记录
    notes = conn.execute("SELECT student FROM notes WHERE date=? AND " + core.NOTE_LIVE_SQL, (date,)).fetchall()
    noted = {r["student"] for r in notes}
    rows: List[Dict[str, Any]] = []
    real_today, hm = core.today_str(), now_hm()
    for c in sessions:
        for st in c["students"]:
            sts = day_status(conn, st, date) if core.student_exists(conn, st) else []
            status = "/".join(sorted({x["status"] for x in sts})) if sts else "没记"
            span = f"{c['start']}-{c['end']}"
            cmd = {k: f"lessons.py hours {k} {st} --date {date} --time {span} --course {c['course']}"
                   for k in ("attend", "leave", "noshow")}
            rows.append({"time": span, "course": c["course"], "student": st, "teacher": c["teacher"],
                         "units": c["units"], "status": status, "tag": c["tag"],
                         "missing_note": ("上课" in status.split("/")) and st not in noted,
                         "record_cmds": cmd,
                         # 以下几项给「今天」页：课表日期、开始 / 结束了没、是不是请假、记了哪几条（点一下能撤销）、有没有课堂记录
                         "date": date, "week": mon, "off": status.split("/") == ["请假"],
                         "started": date < real_today or (date == real_today and c["start"] <= hm),
                         "over": date < real_today or (date == real_today and c["end"] <= hm),
                         "tx": [{"id": x["id"], "status": x["status"]} for x in sts],
                         "has_note": st in noted})
    states = core.all_states(conn)
    sess = len(rows)
    people_up = len({r["student"] for r in rows if "上课" in r["status"].split("/")})
    people_leave = len({r["student"] for r in rows if "请假" in r["status"].split("/")})
    people_none = len({r["student"] for r in rows if r["status"] == "没记"})
    people_noshow = len({r["student"] for r in rows if "旷课" in r["status"].split("/")})
    rn = renew_soon(states)
    gp = gaps(conn)
    return {"date": date, "weekday": DAYS[d.weekday()], "sessions": rows,
            "counts": {"sessions": sess, "unfinished": sum(1 for r in rows if not r["off"] and (r["status"] == "没记" or r["missing_note"])),
                       "gaps": gp["total"]},
            "missing_notes": [{"time": r["time"], "student": r["student"]} for r in rows if r["missing_note"]],
            "report": {"sessions": sess, "attended_people": people_up, "leave_people": people_leave,
                       "noshow_people": people_noshow, "unrecorded_people": people_none},
            "renew_soon": rn, "makeup_due": makeup_due(states)}

from __future__ import annotations

# 试算（3.4.0）：lessons.py try <组> <动作> …
# 把账本拷到临时文件夹，在那份上真跑一遍这条命令，再和原样对比，说出「会多哪几条流水、余额和课表怎么变、
# 待补少了哪几节、有什么要留神的」。真账本只读打开拷一次，一个字节不写。
# 收件台的执行卡用它给老师看「改前改后」；人手敲命令前也能先试。

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import core
import reports
from core import LessonsError, bad

ALLOWED = ("hours", "schedule", "gaps", "package")  # 只动账本这一个文件的组；别的组还会碰文件、服务、启动项，不给试
WORD = {"opening": "起始", "payment": "缴费", "lesson": "上课", "leave": "请假", "noshow": "旷课",
        "adjust": "调整", "void": "撤销"}
STATE_KEYS = ("remaining", "pending", "total")


def _ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    return conn


def _copy(src: Path, dst: Path) -> None:
    a = _ro(src)
    try:
        b = sqlite3.connect(str(dst))
        try:
            a.backup(b)
        finally:
            b.close()
    finally:
        a.close()


def _courses(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    return {r["id"]: core.fixed_view(r) for r in core.all_course_rows(conn) if not r["removed"]}


def _changes(conn: sqlite3.Connection) -> Dict[tuple, Dict[str, Any]]:
    if not core.has_table(conn, "week_changes"):
        return {}
    return {(r["week"], r["id"]): dict(r) for r in conn.execute("SELECT * FROM week_changes")}


def _gaps(conn: sqlite3.Connection) -> Dict[tuple, Dict[str, Any]]:
    return {(x["student"], x["date"], x["time"]): x for x in reports.gaps(conn)["items"]}


def _state(conn: sqlite3.Connection, name: str) -> Optional[Dict[str, Any]]:
    if not core.student_exists(conn, name):
        return None
    s = core.student_state(conn, name)
    return {k: s.get(k) for k in STATE_KEYS}


def _overlaps(rows: Dict[str, Dict[str, Any]], cid: str) -> List[str]:
    me = rows[cid]
    return [f"{o['name']} {o['start']}-{o['end']}" for k, o in rows.items()
            if k != cid and o["day"] == me["day"] and o.get("teacher") == me.get("teacher")
            and o["start"] < me["end"] and me["start"] < o["end"]]


def compare(before: Path, after: Path) -> Dict[str, Any]:
    """两份账本对比：多了哪些流水、谁的余额变了、课表哪几节变了、这一周的调整、待补的进出，外加要留神的事。"""
    a, b = _ro(before), _ro(after)
    try:
        top = a.execute("SELECT COALESCE(MAX(seq),0) FROM ledger").fetchone()[0]
        added = [dict(r) for r in b.execute("SELECT * FROM ledger WHERE seq>? ORDER BY seq", (top,))]
        ledger = [{k: r[k] for k in ("id", "student", "kind", "date", "units", "delta", "time", "course", "teacher",
                                    "note", "target")} for r in added]
        ca, cb = _courses(a), _courses(b)
        courses = [{"course": k, "before": ca.get(k), "after": cb.get(k)}
                   for k in sorted(set(ca) | set(cb)) if ca.get(k) != cb.get(k)]
        wa, wb = _changes(a), _changes(b)
        week = [{k: v for k, v in wb[key].items() if v is not None} for key in sorted(set(wb) - set(wa))]
        week_gone = [{k: v for k, v in wa[key].items() if v is not None} for key in sorted(set(wa) - set(wb))]
        ga, gb = _gaps(a), _gaps(b)
        gaps = {"before": len(ga), "after": len(gb),
                "removed": [ga[k] for k in sorted(set(ga) - set(gb))], "added": [gb[k] for k in sorted(set(gb) - set(ga))]}
        names = sorted({r["student"] for r in added}
                       | {n for c in courses for side in ("before", "after") for n in ((c[side] or {}).get("students") or [])})
        balances = []
        for n in names:
            x, y = _state(a, n), _state(b, n)
            if x != y:
                balances.append({"student": n, "before": x, "after": y})
        warn: List[str] = []
        voided = {r["target"] for r in a.execute("SELECT target FROM ledger WHERE kind='void' AND target IS NOT NULL")}
        for r in added:
            if r["kind"] not in ("lesson", "leave", "noshow"):
                continue
            for o in a.execute("SELECT * FROM ledger WHERE student=? AND date=? AND kind IN ('lesson','leave','noshow') "
                               "ORDER BY seq", (r["student"], r["date"])):
                if o["id"] in voided:
                    continue
                warn.append(f"{r['student']} {r['date']} 当天已经有一条：{WORD[o['kind']]} {o['time'] or '没写时间'}"
                            f" {o['units'] or 0} 课时" + (f"（{o['note']}）" if o["note"] else ""))
        for x in balances:
            y = x["after"] or {}
            if isinstance(y.get("remaining"), int) and y["remaining"] < 0:
                warn.append(f"{x['student']} 记完余额是负的：{y['remaining']}")
        for c in courses:
            if c["after"]:
                hit = _overlaps(cb, c["course"])
                if hit:
                    warn.append(f"{c['after']['name']} 改后和同一位老师的课时间重叠：{'；'.join(hit)}")
        return {"ledger_added": ledger, "balances": balances, "courses": courses, "week_changes_added": week,
                "week_changes_removed": week_gone, "gaps": gaps, "warnings": warn}
    finally:
        a.close()
        b.close()


def run(rest: List[str], text: bool = False) -> int:
    """在账本的副本上跑 rest 这条命令，打印一行 JSON（或中文），返回那条命令的退出码。"""
    group = next((x for x in rest if not x.startswith("-")), None)
    if group not in ALLOWED and rest[:2] != ["student", "withdraw"]:
        raise bad(f"只能试算这几组：{'、'.join(ALLOWED)}（给的是 {group!r}）")
    src = core.db_path()
    if not src.exists():
        raise LessonsError(core.EXIT_ERR, f"还没有数据库 {src}")
    with tempfile.TemporaryDirectory(prefix="lessons-try-") as tmp:
        before, work = Path(tmp) / "before.db", Path(tmp) / "work"
        work.mkdir()
        _copy(src, before)
        _copy(before, work / "lessons.db")
        env = dict(os.environ, LESSONS_DATA=str(work))
        p = subprocess.run([sys.executable, "-S", "-E", "-B", str(Path(__file__).resolve().parent / "lessons.py"), *rest],
                           capture_output=True, text=True, env=env, timeout=120)
        try:
            result = json.loads(p.stdout.splitlines()[0]) if p.stdout.strip() else None
        except ValueError:
            result = p.stdout.strip()
        res: Dict[str, Any] = {"dry_run": True, "ok": p.returncode == 0, "exit": p.returncode, "command": rest,
                               "result": result}
        if p.returncode != 0:
            res["error"] = (p.stderr.strip().splitlines() or ["命令没跑成"])[-1]
        res.update(compare(before, work / "lessons.db"))
    if text:
        print("\n".join(lines(res)))
    else:
        print(json.dumps(res, ensure_ascii=False))
    return p.returncode


def _bal(s: Optional[Dict[str, Any]]) -> str:
    if not s:
        return "没有这个学生"
    return f"剩 {s['remaining']}" + (f"、待补 {s['pending']}" if s.get("pending") else "")


def _course(c: Optional[Dict[str, Any]]) -> str:
    if not c:
        return "没有"
    return f"{c['day']} {c['start']}-{c['end']} {c['name']}（{c.get('teacher') or '-'}）{c['units']} 课时"


def lines(r: Dict[str, Any]) -> List[str]:
    """给人看的几行：只说会变的。"""
    out = ["（只试算，没写）" + ("" if r["ok"] else f"这条命令会失败：{r.get('error', '')}")]
    if r["ok"] and r["command"][:2] == ["student", "withdraw"]:
        result = r["result"]
        out.append(f"{result['student']} 将移出在读和续费提醒，撤下固定课 {result['fixed']} 项、临时课 {result['temporary']} 节，保留历史和余额")
    for x in r["ledger_added"]:
        out.append(f"会多一条流水：{x['student']} {x['date']} {WORD.get(x['kind'], x['kind'])}"
                   f" {x['time'] or ''} {x['delta']:+d} 课时" + (f"（{x['note']}）" if x["note"] else ""))
    for x in r["balances"]:
        out.append(f"余额：{x['student']} {_bal(x['before'])} → {_bal(x['after'])}")
    for x in r["courses"]:
        out.append(f"固定课：{_course(x['before'])} → {_course(x['after'])}")
    for x in r["week_changes_added"]:
        out.append(f"这一周的调整会多一条：{x.get('week')} {x.get('type')} {x.get('course') or x.get('name') or ''}")
    g = r["gaps"]
    if g["removed"] or g["added"]:
        out.append(f"待补：{g['before']} 节 → {g['after']} 节")
        out += [f"  少了 {x['date']} {x['time']} {x['student']}" for x in g["removed"]]
        out += [f"  多了 {x['date']} {x['time']} {x['student']}" for x in g["added"]]
    out += [f"留神：{w}" for w in r["warnings"]]
    if len(out) == 1 and r["ok"]:
        out.append("这条命令不会改变账本。")
    return out

from __future__ import annotations

# 新课达命令行：lessons.py <组> <动作> [参数]
# 默认每行一个 JSON，--text 输出中文。退出码：0 成功、1 其他错误、2 输入不合格、4 测试模式下碰到真数据、
# 5 冲突（课表 / 这一周刚被别处改过，或那节已经记过课时不能调走）。
# 说明见 README.md、API.md。

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import core  # noqa: E402
import inbox  # noqa: E402
import reports  # noqa: E402
import net  # noqa: E402
import pairing  # noqa: E402
import phone  # noqa: E402
import qr  # noqa: E402
import sheets  # noqa: E402
from core import LessonsError, bad  # noqa: E402

KIND_CN = {"opening": "起始", "payment": "缴费", "lesson": "上课", "leave": "请假", "noshow": "旷课",
           "adjust": "调整", "void": "撤销"}


SINK: Dict[str, Any] = {"on": False, "v": None}  # 服务调用时收结果，不打印（server.py 经 run_capture 用）


def out(obj: Any, args: argparse.Namespace, text: Optional[Callable[[Any], str]] = None) -> None:
    """单个对象：JSON 一行；--text 走 text 函数。列表：每个元素一行。"""
    if SINK["on"]:
        SINK["v"] = obj
        return
    if args.text:
        if isinstance(obj, list):
            for x in obj:
                print(text(x) if text else json.dumps(x, ensure_ascii=False))
        else:
            print(text(obj) if text else json.dumps(obj, ensure_ascii=False, indent=1))
        return
    for x in (obj if isinstance(obj, list) else [obj]):
        print(json.dumps(x, ensure_ascii=False, sort_keys=False))


# ---------- 文字渲染 ----------

def t_balance(s: Dict[str, Any]) -> str:
    if not s["has_start"]:
        return f"{s['student']}：没登记起点（用 hours opening 补登记后才算课时）"
    p = f"，暂停自 {s['paused']}" if s["paused"] else ""
    extra = f"，未进待补课 {s['unleft']}" if s["unleft"] else ""
    return (f"{s['student']}：剩余 {s['remaining']}，待补课 {s['pending']}（合计 {s['total']}）；"
            f"这期从 {s['period_start']} 起，期初 {s['base']}，已上 {s['used']}，请假 {s['leave_units']}{extra}{p}")


def t_tx(r: Dict[str, Any]) -> str:
    v = "（已撤销）" if r.get("voided") else ""
    u = f" {r['units']}课时" if r.get("units") is not None else ""
    return f"{r['date']} {KIND_CN.get(r['kind'], r['kind'])}{u} delta={r['delta']} {r.get('time') or ''} {r.get('note') or ''} [{r['id']}]{v}".replace("  ", " ")


def t_today(r: Dict[str, Any]) -> str:
    L = [f"{r['date']} {r['weekday']}：{r['report']['sessions']} 节"]
    for s in r["sessions"]:
        flag = "（缺课堂记录）" if s["missing_note"] else ""
        tag = f"〔{s['tag']}〕" if s["tag"] else ""
        L.append(f"  {s['time']} {s['student']}（{s['teacher'] or '-'}）{tag} {s['status']}{flag}")
    L.extend(trial_line(t) for t in r.get("trials", []))
    rp = r["report"]
    L.append(f"报表：上课 {rp['attended_people']} 人，请假 {rp['leave_people']} 人，旷课 {rp['noshow_people']} 人，没记 {rp['unrecorded_people']} 人")
    rn = r["renew_soon"]
    L.append(f"即将续费（剩余+待补课 ≤ {rn['limit']}）：")
    for i in rn["items"]:
        L.append(f"  {i['student']} 剩余 {i['remaining']} 待补课 {i['pending']}{' 【欠课】' if i['owed'] else ''}")
    if not rn["items"]:
        L.append("  （无）")
    L.append(f"  暂停 {rn['paused_not_listed']} 人没列；没登记起点 {rn['no_start']} 人")
    L.append("待补课：")
    for m in r["makeup_due"]:
        L.append(f"  {m['student']} {m['pending']} 节，请假日期 {'、'.join(m['leave_dates'])}")
    if not r["makeup_due"]:
        L.append("  （无）")
    return "\n".join(L)


def t_sched(r: Dict[str, Any]) -> str:
    tag = f" 〔{r['tag']}〕" if r.get("tag") else ""
    return f"{r['date']} {r['day']} {r['start']}-{r['end']} {'、'.join(r['students'])}（{r.get('teacher') or '-'}）[{r['course']}]{tag}"


# ---------- 动作 ----------

def cmd_student(a: argparse.Namespace) -> None:
    conn = core.connect(create=a.act == "add")
    if a.act == "add":
        for n in a.names:
            if not n.strip():
                raise bad("学生名不能空")
        added = []
        for n in a.names:
            if not core.student_exists(conn, n):
                conn.execute("INSERT INTO students(name,source) VALUES(?,?)", (n, core.current_source()))
                added.append(n)
        out({"added": added, "existing": [n for n in a.names if n not in added]}, a)
    elif a.act == "list":
        rows = [dict(r) for r in conn.execute("SELECT name, paused_since, in_roster FROM students ORDER BY name")]
        out(rows, a, lambda r: f"{r['name']}{'（暂停自 ' + r['paused_since'] + '）' if r['paused_since'] else ''}")
    elif a.act == "enroll":
        d = jarg(a.json, "--json", dict) if a.json else {}
        if a.name is not None:
            d["name"] = a.name
        for k, v in (("count", a.count), ("date", a.date), ("note", a.note), ("client_id", a.client_id)):
            if v is not None:
                d[k] = v
        if a.money is not None:
            d["money"] = core.money_out(core.norm_money(a.money, allow_str=True))
        if a.paused:
            d["paused"] = True
        out(core.enroll(conn, d), a, lambda r: f"{r['student']} 已报名" + ("（同一个编号，没有再记）" if r["duplicate"] else ""))
    elif a.act == "renamed":
        out(core.renamed_map(conn), a, lambda r: "\n".join(f"{k} → {v}" for k, v in sorted(r.items())) or "没有改过名的")
    elif a.act == "rename":
        out(core.rename(conn, a.frm, a.to), a, lambda r: f"已改名：{r['renamed']['from']} → {r['renamed']['to']}（流水 {r['records']} 条重记）")
    elif a.act == "merge":
        r = core.merge(conn, a.frm, a.to, a.dry_run)
        out(r, a, lambda r: (f"（预览）{r['from']} → {r['to']}：流水 {r['records']} 条，课表 {r['courses']} 节" if a.dry_run
                             else f"已合并：{r['merged']['from']} → {r['merged']['to']}"))
    elif a.act == "withdraw":
        out(core.withdraw(conn, a.name, a.revision), a, lambda r: f"{r['student']} 已移出在读和续费提醒，撤下固定课 {r['fixed']} 项、临时课 {r['temporary']} 节，历史保留")
    elif a.act == "remove":
        out(core.remove_student(conn, a.name), a, lambda r: f"已删除 {r['removed']}（流水还在）")
    elif a.act in ("pause", "resume"):
        core.need_student(conn, a.name)
        since = core.check_date(a.date) if a.act == "pause" and a.date else (core.today_str() if a.act == "pause" else None)
        if a.act == "resume":
            conn.execute("UPDATE students SET paused_since=NULL,in_roster=1 WHERE name=?", (a.name,))
        else:
            conn.execute("UPDATE students SET paused_since=? WHERE name=?", (since, a.name))
        out({"student": a.name, "paused_since": since}, a)


def parse_students(conn: sqlite3.Connection, names: List[str]) -> List[str]:
    if not names:
        raise bad("要写学生（--student）")
    for n in names:
        core.need_student(conn, n)
    return names


def cmd_schedule(a: argparse.Namespace) -> None:
    conn = core.connect(create=a.act in ("add", "week-change"))
    if a.act == "week-change":
        core.ensure_schedule_schema(conn)
    if a.act == "show":
        week = core.monday_of(a.week or core.today_str())
        res = core.week_view(conn, week)
        res["trials"] = core.trials(conn, week, core.week_end(week))
        items = res["courses"]
        if a.text:
            print(f"{week} 这一周：")
            for t in res["trials"]:
                print("  " + trial_line(t))
            for it in items:
                print("  " + t_sched(it))
            for c in res["cancelled"]:
                print(f"  停课：{c['course']} {c['note'] or ''}")
        else:
            out(res, a)
    elif a.act == "cancelled":
        out(core.cancelled_between(conn, a.frm, a.to), a,
            lambda r: "\n".join(f"{x['date']} {x['day']} {x['time']} {x['name']} {x['note']}" for x in r["items"]) or "这段时间没有停课")
    elif a.act == "fixed":
        rows = [core.fixed_view(r) for r in core.all_course_rows(conn) if not r["removed"]]
        out({"rows": rows, "revision": core.fixed_revision(conn)}, a)
    elif a.act in ("set", "week-set"):
        raw = a.rows if a.act == "set" else a.ops
        try:
            val = json.loads(raw)
        except ValueError:
            raise bad(("--rows" if a.act == "set" else "--ops") + " 不是 JSON")
        if a.act == "set":
            res = core.fixed_set(conn, val, a.revision, a.create_students)
            out(res, a, lambda r: (f"固定课表已保存（{r['effective_from']} 这周起生效）" if r["changed"] else "固定课表没变")
                + (f"；新建学生 {'、'.join(r['added'])}" if r["added"] else ""))
        else:
            res = core.week_set(conn, a.week, val, a.revision, a.create_students)
            out(res, a, lambda r: f"{r['week']} 这一周的调整已保存（{len(r['changes'])} 条）" if r["changed"] else f"{r['week']} 这一周没变")
    elif a.act in ("add", "move", "remove"):
        # 3.4.0：这三个都走整表保存（core.fixed_set）：从北京本周一起生效，以前的周照当时的课表。
        # 以前是直接改 courses 那一行，连以前的周一起变（上周的待补会跟着挪日子）。
        core.ensure_schedule_schema(conn)
        rows = [core.fixed_view(r) for r in core.all_course_rows(conn) if not r["removed"]]
        rev = getattr(a, "revision", None) or core.fixed_revision(conn)
        if a.act == "add":
            students = parse_students(conn, a.student)
            cid = "course-" + uuid.uuid4().hex[:6]
            rows.append({"course": cid, "name": a.name or "、".join(students), "students": students, "day": a.day,
                         "start": a.start, "end": a.end, "teacher": a.teacher, "units": a.units, "dual": None})
            res = core.fixed_set(conn, rows, rev)
            out({"course": cid, "students": students, "day": a.day, "start": a.start, "end": a.end,
                 "effective_from": res.get("effective_from")}, a)
            return
        row = next((r for r in rows if r["course"] == a.course), None)
        if not row:
            raise bad(f"没有这节固定课：{a.course}")
        if a.act == "remove":
            res = core.fixed_set(conn, [r for r in rows if r["course"] != a.course], rev)
            out({"course": a.course, "removed": True, "effective_from": res.get("effective_from")}, a)
            return
        row.update(day=a.day or row["day"], start=a.start or row["start"], end=a.end or row["end"],
                   teacher=a.teacher or row["teacher"])
        res = core.fixed_set(conn, rows, rev, keep_booked=True)
        out({"course": a.course, "day": row["day"], "start": row["start"], "end": row["end"], "teacher": row["teacher"],
             "changed": res["changed"], "effective_from": res.get("effective_from"),
             "kept_this_week": bool(res.get("kept_this_week"))}, a)
    elif a.act == "week-change":
        week = core.monday_of(a.week)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            if getattr(a, "revision", None) and core.week_revision(conn, week) != a.revision:
                raise core.conflict("周课表已变，请重新试算")
            wid = "wc-" + uuid.uuid4().hex[:8]
            if a.type in ("cancel", "move"):
                row = conn.execute("SELECT * FROM courses WHERE id=? AND removed=0", (a.course,)).fetchone()
                if not row:
                    raise bad(f"没有这节固定课：{a.course}")
            if a.type == "cancel":
                conn.execute("INSERT INTO week_changes(week,id,type,course,note,source) VALUES(?,?,'cancel',?,?,?)",
                             (week, wid, a.course, a.note, core.current_source()))
            elif a.type == "move":
                if not (a.day or a.start or a.end or a.teacher):
                    raise bad("改时间要给 --day / --start / --end / --teacher 至少一个")
                day, start, end = a.day or row["day"], a.start or row["start"], a.end or row["end"]
                if day not in core.DAYS:
                    raise bad(f"周几要写 {'/'.join(core.DAYS)}")
                core.check_span(start, end)
                conn.execute("INSERT INTO week_changes(week,id,type,course,day,start,end,teacher,note,source) VALUES(?,?,'move',?,?,?,?,?,?,?)",
                             (week, wid, a.course, a.day, a.start, a.end, a.teacher, a.note, core.current_source()))
            else:
                students = parse_students(conn, a.student)
                if not (a.day and a.start and a.end):
                    raise bad("加课要给 --day --start --end")
                if a.day not in core.DAYS:
                    raise bad(f"周几要写 {'/'.join(core.DAYS)}")
                core.check_span(a.start, a.end)
                conn.execute("INSERT INTO week_changes(week,id,type,name,students,day,start,end,teacher,units,note,source) VALUES(?,?,'add',?,?,?,?,?,?,?,?,?)",
                             (week, wid, a.name or "、".join(students), json.dumps(students, ensure_ascii=False), a.day,
                              a.start, a.end, a.teacher, a.units, a.note, core.current_source()))
            core.check_scheduled_trials(conn, max(week, core.today_str()), core.week_end(week))
        out({"week": week, "change": wid, "type": a.type}, a)


def cmd_hours(a: argparse.Namespace) -> None:
    act = a.act
    create = act in ("attend", "leave", "noshow", "pay", "adjust", "opening", "void")
    conn = core.connect(create=False)
    if act in ("attend", "leave", "noshow", "pay", "adjust", "opening"):
        core.need_student(conn, a.student)
        date = core.check_date(a.date or core.today_str())
        atime = getattr(a, "time", None)
        if atime:
            s, _, e = atime.partition("-")
            core.check_span(s, e)
        u = a.units
        if act in ("attend", "leave", "noshow") and u < 1:
            raise bad("课时数要 ≥ 1")
        if act == "pay" and u < 1:
            raise bad("缴费课时要 ≥ 1")
        if act in ("adjust", "opening") and u == 0:
            raise bad("课时数不能是 0")
        kind = {"attend": "lesson"}.get(act, act if act != "pay" else "payment")
        if kind == "lesson":
            delta, units = -u, u
        elif kind == "noshow":
            delta, units = -u, u
        elif kind == "leave":
            delta, units = 0, u
        else:
            delta, units = u, None
        money = core.norm_money(getattr(a, "money", None), allow_str=True) if kind == "payment" else None
        if money is not None:
            core.ensure_f6_schema(conn)
            tid = core.put_tx(conn, a.student, kind, date, units=units, delta=delta, note=a.note, money=money)
        else:
            tid = core.add_tx(conn, a.student, kind, date, units=units, delta=delta, time=atime,
                              course=getattr(a, "course", None), teacher=getattr(a, "teacher", None), note=a.note)
        s = core.student_state(conn, a.student)
        res = {"id": tid, "student": a.student, "kind": kind, "date": date, "units": u,
               "state": {k: s[k] for k in ("has_start", "remaining", "pending", "total", "unleft")}}
        if kind == "leave" and s["has_start"]:
            det = next((l for l in s["leaves"] if l["id"] == tid), None)
            if det:
                res["leave"] = {"into_pending": det["into"], "not_into_pending": det["unleft"]}
                if det["unleft"]:
                    res["note"] = f"未进待补课 {det['unleft']} 课时（没有已付的课可补）"
        out(res, a, lambda r: f"已记 {KIND_CN[r['kind']]} {r['units']} 课时 [{r['id']}]；"
            + (f"剩余 {r['state']['remaining']}，待补课 {r['state']['pending']}" if r["state"]["has_start"] else "没登记起点")
            + (f"；{r['note']}" if r.get("note") else ""))
    elif act == "void":
        if a.note is not None and len(a.note) > 200:
            raise bad("撤销原因请控制在 200 字内")
        conn.execute("BEGIN IMMEDIATE")
        try:
            t = conn.execute("SELECT * FROM ledger WHERE id=?", (a.tx,)).fetchone()
            if not t:
                raise bad(f"没有这条流水：{a.tx}")
            if t["kind"] == "void":
                raise bad("撤销条不能再撤销")
            if conn.execute("SELECT 1 FROM ledger WHERE kind='void' AND target=?", (a.tx,)).fetchone():
                raise bad("这条已经撤销过了")
            if str(t["id"]).startswith("pkg-"):   # F6：课包按周扣的，撤了下次同步又补回，等于没撤
                raise bad("这是课包按周扣的，要改到课包里改这一周的节数")
            tid = core.add_tx(conn, t["student"], "void", t["date"], delta=-int(t["delta"]), target=a.tx, note=a.note)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        s = core.student_state(conn, t["student"])
        out({"id": tid, "target": a.tx, "student": t["student"],
             "state": {k: s[k] for k in ("has_start", "remaining", "pending", "total")}}, a,
            lambda r: f"已撤销 {r['target']} [{r['id']}]")
    elif act == "balance":
        if a.student:
            core.need_student(conn, a.student)
            out(_bal(core.student_state(conn, a.student)), a, t_balance_dict)
        else:
            out([_bal(s) for s in core.all_states(conn)], a, t_balance_dict)
    elif act == "history":
        core.need_student(conn, a.student)
        rows = core.ledger_rows(conn, a.student)
        v = core.voided_ids(rows)
        res = [{**{k: r[k] for k in ("id", "kind", "date", "units", "delta", "time", "course", "teacher", "note", "target", "source")},
                "voided": r["id"] in v} for r in rows]
        out(res, a, t_tx)
    elif act in ("ledger", "book"):
        out(core.ledger_summary(conn), a, lambda r: f"{len(r['students'])} 名学生，{len(r['transactions'])} 条流水，revision {r['revision']}")
    elif act == "record":
        d = jarg(a.json, "--json", dict)
        if a.client_id:
            d["client_id"] = a.client_id
        out(core.record(conn, d), a, lambda r: ("这条已经记过了（同一个编号）" if r["duplicate"] else f"已记 {KIND_CN.get(r['kind'], r['kind'])} [{r['id']}]"))
    elif act == "batch":
        out(core.batch(conn, jarg(a.items, "--items", list)), a,
            lambda r: f"已记 {r['added']} 条" + (f"；跳过 {len(r['skipped'])} 条：" + "；".join(r["skipped"]) if r["skipped"] else ""))
    elif act == "edit":
        d = jarg(a.json, "--json", dict) if a.json else {}
        if a.tx:
            d["id"] = a.tx
        for k, v in (("action", a.action), ("kind", a.kind), ("date", a.date), ("time", a.time), ("units", a.units),
                     ("delta", a.delta), ("perWeek", a.per_week)):
            if v is not None:
                d[k] = v
        out(core.edit(conn, d), a, lambda r: f"已改（{r['action']}），原条 {r['voided']} 已撤" + (f"，新条 [{r['id']}]" if r.get("id") else ""))
    elif act == "changes":
        if a.student:
            core.need_student(conn, a.student)
        out({"changes": list(reversed(core.changes(conn, a.student)))}, a,
            lambda r: "\n".join(f"{c['at']} {c['student']} {c['label']}" for c in r["changes"]) or "还没有改动记录")
    elif act == "renew-soon":
        r = reports.renew_soon(core.all_states(conn))
        if a.text:
            for i in r["items"]:
                print(f"{i['student']} 剩余 {i['remaining']} 待补课 {i['pending']}{' 【欠课】' if i['owed'] else ''}")
            print(f"暂停 {r['paused_not_listed']} 人没列；没登记起点 {r['no_start']} 人")
        else:
            out(r, a)
    elif act == "makeup-due":
        out(reports.makeup_due(core.all_states(conn)), a,
            lambda m: f"{m['student']} {m['pending']} 节，请假日期 {'、'.join(m['leave_dates'])}")


def jarg(raw: Optional[str], label: str, typ: type) -> Any:
    """命令行里的 JSON 参数：坏的、类型不对 → 2 中文。"""
    if raw is None:
        raise bad(f"要给 {label}")
    try:
        v = json.loads(raw)
    except ValueError:
        raise bad(f"{label} 不是 JSON")
    if not isinstance(v, typ):
        raise bad(f"{label} 要是 JSON {'对象' if typ is dict else '数组'}")
    return v


def cmd_package(a: argparse.Namespace) -> None:
    conn = core.connect()
    if a.act == "list":
        out(core.package_list(conn, a.student), a,
            lambda r: "\n".join(f"{p['id']} {p['student']} {p['start']}–{p['end']} 每周 {p['perWeek']} 节" for p in r["packages"]) or "没有课包")
    elif a.act == "save":
        out(core.package_save(conn, jarg(a.json, "--json", dict)), a, lambda r: f"课包已存；按周扣补了 {len(r['sync']['added'])} 条、撤了 {len(r['sync']['voided'])} 条")
    elif a.act == "delete":
        out(core.package_delete(conn, a.id, a.student), a, lambda r: f"课包已删；撤了 {len(r['sync']['voided'])} 条")
    elif a.act == "sync":
        out(core.package_sync(conn, a.dry_run), a,
            lambda r: ("（只算不写）" if r["dry_run"] else "") + f"按周扣：要补 {len(r['added'])} 条、要撤 {len(r['voided'])} 条")


def _bal(s: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("student", "has_start", "period_start", "base", "used", "leave_units", "unleft", "pending", "remaining",
            "total", "cleared_total", "paused")
    d = {k: s[k] for k in keys}
    if not s["has_start"]:
        d["status"] = "没登记起点"
    return d


def t_balance_dict(s: Dict[str, Any]) -> str:
    return t_balance({**s, "unleft": s.get("unleft", 0)})


def cmd_record(a: argparse.Namespace) -> None:
    conn = core.connect(create=a.act in ("add", "set"))
    if a.act == "add":
        core.need_student(conn, a.student)
        date = core.check_date(a.date or core.today_str())
        if not (a.body or "").strip():
            raise bad("课堂记录要有文字（--body）")
        files = []
        for f in a.file or []:
            p = Path(f).expanduser()
            if not p.is_file():
                raise bad(f"文件不存在：{f}")
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            files.append((str(p.resolve()), h.hexdigest()))
        conn.execute("BEGIN")
        c = conn.execute("INSERT INTO notes(student,date,text,source,created_at) VALUES(?,?,?,?,?)",
                         (a.student, date, a.body, core.current_source(), core.now_iso()))
        for path, sha in files:
            conn.execute("INSERT OR IGNORE INTO note_files(note_id,path,sha256) VALUES(?,?,?)", (c.lastrowid, path, sha))
        conn.execute("COMMIT")
        out({"id": c.lastrowid, "student": a.student, "date": date, "files": [{"path": p, "sha256": s} for p, s in files]}, a,
            lambda r: f"已记课堂记录 #{r['id']}（{len(r['files'])} 个文件）")
    elif a.act == "set":
        if a.json is not None:
            try:
                d = json.loads(a.json)
            except ValueError:
                raise bad("请求正文不是 JSON")
            if not isinstance(d, dict):
                raise bad("请求正文要是 JSON 对象")
            extra = sorted(set(d) - {"student", "date", "body", "expected"})
            if extra:
                raise bad("不认识的参数：" + "、".join(extra))
            for k in ("student", "date", "body"):
                if not isinstance(d.get(k), str):
                    raise bad("%s 要是文字" % k)
            st, date, body = d["student"], d["date"], d["body"]
        else:
            if a.student is None or a.date is None or a.body is None:
                raise bad("要写 --student、--date、--body（body 空 = 清掉这格）")
            st, date, body = a.student, a.date, a.body
        r = core.set_slot(conn, st, date, body, d.get("expected") if a.json is not None else None)

        def t_set(r):
            if r["unchanged"]:
                return f"{r['date']} {r['student']}：没变"
            if r["cleared"]:
                return f"{r['date']} {r['student']}：上课内容清掉了（旧字留在改动记录里）"
            return f"{r['date']} {r['student']}：{'记上了' if r['created'] else '改好了'}上课内容 #{r['id']}"
        out(r, a, t_set)
    elif a.act == "list":
        res = core.list_notes(conn, a.student, a.date, a.since, a.include_cleared)
        out(res, a, lambda r: f"{r['date']} {r['student']}：{r['text']}（{r['files']} 个文件）")
    elif a.act == "show":
        r = conn.execute("SELECT * FROM notes WHERE id=?", (a.id,)).fetchone()
        if not r:
            raise bad(f"没有这条课堂记录：{a.id}")
        d = dict(r)
        d["files"] = [dict(x) for x in conn.execute("SELECT path,sha256 FROM note_files WHERE note_id=?", (a.id,))]
        d["edits"] = core.note_edits_of(conn, a.id)
        if a.text and not SINK["on"]:
            print(f"#{d['id']} {d['date']} {d['student']}\n{d['text']}")
            for f in d["files"]:
                print(f"  文件 {f['path']}  sha256={f['sha256']}")
            for e in d["edits"]:
                print(f"  {str(e['at'])[5:16].replace('T', ' ')} {e['source']} {'清掉了' if not e['new_text'] else '改了'}")
        else:
            out(d, a)


GAP_STATUS = {"上课": "lesson", "请假": "leave"}


def cmd_backup(a: argparse.Namespace) -> None:
    r = core.backup(a.db, a.dir, a.keep, a.if_due)

    def t(r: Dict[str, Any]) -> str:
        if r.get("skipped"):
            return f"没备份：{r['why']}（{r['dir']}）"
        x = f"备份好了：{r['path']}（{r['size'] // 1024} KB），现在 {r['count']} 份"
        return x + (f"；旧的 {len(r['trashed'])} 份进了废纸篓" if r["trashed"] else "")
    out(r, a, t)


def cmd_audit(a: argparse.Namespace) -> None:
    import audit
    if a.ack:
        return out(audit.ack(a.ack, a.reason or ""), a, lambda r: "认下了：" + r["text"] if r["acked"] else r["why"])
    r = audit.run_audit(a)
    text = r.pop("_text", None)

    def t(x: Dict[str, Any]) -> str:
        if a.dry and text and not x.get("skipped"):
            return text.rstrip("\n")
        return audit.t_audit(dict(x, _text=text or ""))
    out(r, a, t)


def cmd_gaps(a: argparse.Namespace) -> None:
    conn = core.connect()
    if a.act == "list":
        if a.student:
            core.need_student(conn, a.student)
        r = reports.gaps(conn, a.student, core.check_date(a.since, "起始日期") if a.since else None)
        if a.text and not SINK["on"]:
            print(f"待补的过期课 {r['total']} 节" if r["items"] else "没有待补的过期课")
            for x in r["items"]:
                print(f"{x['date']} {x['weekday']} {x['time']} {x['student']}（{x['teacher'] or '-'}）{x['units']} 课时")
            return
        out(r, a)
        return
    if a.act == "student":
        out(core.gaps_detail(conn, a.name), a, lambda r: f"{r['name']} 缺 {len(r['items'])} 节")
        return
    if a.act == "overview":
        out(core.gaps_overview(conn), a, lambda r: f"待补的过期课 {r['total']} 节，{len(r['students'])} 人")
        return
    # 下面三段（批量补记、改起点、补记一节）3.2.0 删旧导入代码时被连带删掉过，接口回 200 却什么都不写；3.3.1 恢复
    if a.act == "resolve-batch":
        r = core.resolve_batch(conn, a.student, jarg(a.items, "--items", list))
        out(r, a, lambda r: f"补记 {r['saved']} 节，没上 {r['skipped']} 节，课包 {r['packaged']} 周，已补过 {len(r['dup'])} 节，不在清单 {r['gone']} 节")
        return
    if a.act == "restart":
        if a.json:      # 服务、课时管理页：{student, date, remaining}，remaining 要是整数
            d = jarg(a.json, "--json", dict)
            extra = sorted(set(d) - {"student", "name", "date", "remaining"})
            if extra:
                raise bad("不认识的参数：" + "、".join(extra))
            name, date, left = d.get("student", d.get("name")), d.get("date"), d.get("remaining")
        else:
            name, date = a.name, a.date
            try:
                left = int(a.remaining)
            except (TypeError, ValueError):
                raise bad("请填那天还剩几节课（整数，欠课填负数）")
        r = core.restart(conn, name, date, left)
        out(r, a, lambda r: f"{r['name']} 起点改好了：{date} 剩 {left} 节（起点记 {r['restart']['delta']}）")
        return
    # resolve：一节过期的课，选 上课 / 请假（写流水）/ 没上（以后不再提醒）/ 恢复（把「没上」改回来）
    core.need_student(conn, a.student)
    date, span = core.check_date(a.date), reports.norm_span(a.time)
    s_, _, e_ = span.partition("-")
    core.check_span(s_, e_)
    res: Dict[str, Any] = {"student": a.student, "date": date, "time": span, "status": a.status, "saved": 0}
    if a.status == "恢复":
        conn.execute(reports.GAP_SCHEMA)
        n = conn.execute("DELETE FROM gap_dismissed WHERE student=? AND date=? AND time=?", (a.student, date, span)).rowcount
        res["restored"] = n > 0
        out(res, a, lambda r: "已恢复提醒" if r["restored"] else "这节没有点过「没上」")
        return
    slot = next((x for x in reports.gaps(conn, a.student)["items"] if x["date"] == date and x["time"] == span), None)
    if slot is None:
        res["already"] = True
        res["note"] = "这节不在待补清单里（已经补过、点过没上，或课表上没有）"
        out(res, a, lambda r: r["note"])
        return
    if a.status == "没上":
        conn.execute(reports.GAP_SCHEMA)
        conn.execute("INSERT OR IGNORE INTO gap_dismissed(student,date,time,at,source) VALUES(?,?,?,?,?)",
                     (a.student, date, span, core.now_iso(), core.current_source()))
        res["dismissed"] = True
        out(res, a, lambda r: "这节以后不再提醒")
        return
    kind = GAP_STATUS[a.status]
    u = slot["units"]
    tid = core.add_tx(conn, a.student, kind, date, units=u, delta=-u if kind == "lesson" else 0, time=span,
                      course=slot["course"], teacher=slot["teacher"], note="补记录")
    s = core.student_state(conn, a.student)
    res.update(saved=1, id=tid, kind=kind, units=u,
               state={k: s[k] for k in ("has_start", "remaining", "pending", "total", "unleft")})
    out(res, a, lambda r: f"已补记 {a.status} {u} 课时 [{tid}]")


def cmd_today(a: argparse.Namespace) -> None:
    conn = core.connect()
    date = core.check_date(a.date or core.today_str())
    result = reports.today(conn, date)
    appointments = core.trials(conn, date, date)
    if appointments:
        result["trials"] = appointments
    out(result, a, t_today)


def trial_line(t):
    return f'{t["date"]} {t["start"]}–{t["end"]} 试听 {t["name"]}（{t["teacher"]}）'


def cmd_audition(a):
    out(core.book_trial(core.connect(), jarg(a.json, "--json", dict), a.act == "cancel"), a)


# ---------- 第 2 期：本机服务、配对、测试库、启动项 ----------

def use_server_data(a: argparse.Namespace) -> Path:
    """服务系列动作的数据文件夹：LESSONS_DATA 优先，否则默认测试库 data/trial/，--real 才是真库。"""
    d = core.server_data_dir(getattr(a, "real", False))
    os.environ["LESSONS_DATA"] = str(d)
    return core.data_dir()  # 测试模式碰真数据在这里拦（退出码 4）


def need_db(d: Path) -> None:
    if not (d / "lessons.db").exists():
        raise LessonsError(core.EXIT_ERR, f"还没有数据库 {d / 'lessons.db'}；先运行 python3 deploy/coda.py init")


def server_conn(d: Path, write: bool = True) -> sqlite3.Connection:
    need_db(d)
    c = sqlite3.connect(str(d / "lessons.db"), isolation_level=None, timeout=5)
    c.row_factory = sqlite3.Row
    if write:
        pairing.ensure_schema(c)
    return c


def cmd_serve(a: argparse.Namespace) -> None:
    import server
    d = use_server_data(a)
    need_db(d)
    srv = server.make_server(d, a.host, a.port, real=a.real)
    host, port = srv.server_address[0], srv.server_address[1]
    out({"listening": f"https://{host}:{port}", "host": host, "port": port, "data": str(d),
         "db": "真库" if a.real else "测试库", "fingerprint": srv.fingerprint,
         "lan_ip": net.lan_ip()}, a,
        lambda r: f"服务已开：{r['listening']}（{r['db']}，数据 {r['data']}）\n证书指纹 {r['fingerprint']}\n局域网地址 {r['lan_ip']}")
    sys.stdout.flush()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


def cmd_pair(a: argparse.Namespace) -> None:
    d = use_server_data(a)
    ro = a.act in ("list", "requests")     # F13：只读的不建表、不迁移
    c = server_conn(d, write=not ro)
    if ro and not c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='phones'").fetchone():
        out([], a)
        c.close()
        return
    if a.act == "requests":
        out(pairing.open_requests(c), a, lambda r: f"{r['name']}  代码 {r['code']}  申请号 {r['rid'][:6]}…")
        c.close()
        return
    if a.act == "decide":
        out(pairing.decide(c, a.rid, a.decision, "cli"), a,
            lambda r: {"admin": "已允许（管理）", "full": "已允许（能记账）", "view": "已允许（只能看）", "deny": "已拒绝"}[r["decision"]])
        c.close()
        return
    if a.act == "new":
        tls = d / "tls"
        host = a.host or net.lan_ip()
        net.ensure_cert(tls, host)
        fp = net.fingerprint(net.cert_paths(tls)[0])
        r = pairing.new_code(c, pairing.norm_role(a.role))
        text = f"bedrock-lessons://pair?host={host}&port={a.port}&fp={fp}&code={r['code']}"
        m = qr.make(text)
        outdir = d / "pairing"
        outdir.mkdir(parents=True, exist_ok=True)
        stamp = time_stamp()
        svg, png = outdir / f"pair-{stamp}.svg", outdir / f"pair-{stamp}.png"
        svg.write_text(qr.to_svg(m), encoding="utf-8")
        png.write_bytes(qr.to_png(m))
        out({"code": r["code"], "role": r["role"], "expires_at": r["expires_at"], "ttl_seconds": r["ttl_seconds"], "host": host,
             "port": a.port, "fingerprint": fp, "text": text, "svg": str(svg), "png": str(png)}, a,
            lambda r: f"配对码 {r['code']}（{pairing.ROLE_CN[r['role']]}；{r['ttl_seconds'] // 60} 分钟内有效，用一次就作废）\n{r['text']}\n二维码 {r['svg']}\n          {r['png']}")
    elif a.act == "list":
        out(pairing.list_phones(c), a, lambda r: f"#{r['no']} {r['name']}  {r['role']}  配对 {fmt_ts(r['paired_at'])}  最近 {fmt_ts(r['last_seen'])}"
            + ("" if r["active"] else "（已取消）") + ("  在线" if r["online"] else ""))
    elif a.act == "desktop":
        # 本机桌面端（课达助手）的钥匙：不用手机扫码，在本机直接发一把，写进 <数据>/desktop.key（只有自己能读），屏幕上不打印
        tls = d / "tls"
        net.ensure_cert(tls)
        crt = net.cert_paths(tls)[0]
        r = pairing.issue_desktop(c, a.name, d / "desktop.key")
        out({"no": r["no"], "name": r["name"], "key_file": r["key_file"], "cert_file": str(crt),
             "fingerprint": net.fingerprint(crt), "url": f"https://127.0.0.1:{a.port}",
             "db": "真库" if a.real else "测试库", "revoked_old": r["revoked_old"]}, a,
            lambda r: f"已发桌面钥匙 #{r['no']} {r['name']}（{r['db']}）\n钥匙文件 {r['key_file']}\n证书 {r['cert_file']}\n地址 {r['url']}"
            + (f"\n旧的桌面钥匙 {r['revoked_old']} 把已作废" if r["revoked_old"] else ""))
    elif a.act == "revoke":
        out(pairing.revoke(c, a.no, "cli"), a, lambda r: f"已取消 #{r['no']} {r['name']}，它再连就是 401")
    c.close()


def time_stamp() -> str:
    import datetime as dt
    return dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def fmt_ts(t: Optional[float]) -> str:
    import datetime as dt
    return dt.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M") if t else "-"


# ---------- F12：签课表、纸质课表、理账、证据 ----------

def _jarg(v: Optional[str], label: str = "--json") -> Any:
    try:
        return json.loads(v) if v is not None else None
    except ValueError:
        raise bad(f"{label} 不是 JSON")


def _jfile(a: argparse.Namespace) -> Any:
    if getattr(a, "json_file", None):
        p = Path(a.json_file).expanduser()
        if not p.is_file():
            raise bad(f"文件不存在：{a.json_file}")
        return _jarg(p.read_text(encoding="utf-8"), "--json-file")
    if getattr(a, "json", None) is None:
        raise bad("要带 --json 或 --json-file")
    return _jarg(a.json)


def _write_bytes(a: argparse.Namespace, raw: bytes, ct: str) -> None:
    if getattr(a, "out", None):
        Path(a.out).expanduser().write_bytes(raw)
        out({"out": a.out, "size": len(raw), "content_type": ct, "sha256": hashlib.sha256(raw).hexdigest()}, a,
            lambda r: f"已写 {r['out']}（{r['size']} 字节，{r['content_type']}）")
    else:
        out({"size": len(raw), "content_type": ct, "sha256": hashlib.sha256(raw).hexdigest()}, a,
            lambda r: f"{r['size']} 字节，{r['content_type']}（加 --out 文件名 存下来）")


def t_show(r: Dict[str, Any]) -> str:
    head = f"{r['tx']}：{r['student']} {r['date']} {r.get('time') or ''} {KIND_CN.get(r['kind'], r['kind'])}{'（已撤销）' if r['voided'] else ''}"
    if r.get("source_tx"):
        head += f"（原条 {r['source_tx']}）"
    L = [head]
    for i in r["items"]:
        extra = f" 表 {i['sheet_id']} 第 {(i['page'] or 0) + 1} 页 行 {i['row_id']}" if i.get("sheet_id") else ""
        L.append(f"  {i['role']} {i['kind']} {i['sha256'][:16]}… {i.get('original_name') or ''}{extra}{'  ！' + i['problem'] if i.get('problem') else ''}")
    if r.get("paper"):
        L.append(f"  老课表：{r['paper']['date']} 剩 {r['paper']['remaining']} 节")
    if r.get("none_reason"):
        L.append(f"  没有纸：{r['none_reason']}")
    return "\n".join(L)


def cmd_evidence(a: argparse.Namespace) -> None:
    conn = core.connect(create=False)
    if a.act == "show":
        out(sheets.evidence_show(conn, a.tx), a, t_show)
    elif a.act == "list":
        def t(r):
            L = [f"{r['student']}："]
            for i in r["items"]:
                L.append(f"  {i['date']} {i.get('time') or ''} {KIND_CN.get(i['kind'], i['kind'])} [{i['tx']}]{'（已撤销）' if i['voided'] else ''}"
                         + (f" 证据：{'、'.join(i['kinds'])}" if i["has_evidence"] else f" 没有纸：{i['none_reason']}")
                         + (f" {i['note']}" if i.get("note") else ""))
            for p in r["unlinked_paper"]:
                L.append(f"  老课表照片 {p['name']} {p['date'] or ''} 剩 {p['remaining']}：{p['note']}")
            return "\n".join(L)
        out(sheets.evidence_list(conn, a.student, a.since), a, t)
    elif a.act == "file":
        out(sheets.evidence_file(conn, a.sha), a, lambda r: r["path"])
    elif a.act == "verify":
        r = sheets.evidence_verify(conn)
        def t(r):
            L = [f"证据库：{r['ok']} 份对得上；登记了没文件 {len(r['missing'])}、文件对不上 {len(r['mismatch'])}、挂接指向没登记的 {len(r['bad_links'])}；无主文件 {len(r['orphans'])}（只列，不算错）"]
            L += [f"  原件不见了：{x['sha256']} {x['kind']} {x['original_name'] or ''}" for x in r["missing"]]
            L += [f"  原件对不上：{x['sha256']} {x['kind']} {x['original_name'] or ''}" for x in r["mismatch"]]
            L += [f"  无主：{x}" for x in r["orphans"]]
            return "\n".join(L)
        out(r, a, t)
        if r["problems"]:
            raise LessonsError(core.EXIT_ERR, f"证据库有 {r['problems']} 处问题")


def cmd_sheets(a: argparse.Namespace) -> None:
    conn = core.connect(create=False)
    act = a.act
    if act == "generate":
        out(sheets.generate(conn, a.week), a, lambda r: f"签课表 {r['id']}（{r['rows']} 行）")
    elif act == "print":
        html = sheets.print_html(conn, a.id)
        if getattr(a, "out", None):
            _write_bytes(a, html.encode("utf-8"), "text/html; charset=utf-8")
        elif SINK["on"]:
            out({"html": html}, a)
        else:
            sys.stdout.write(html)
    elif act == "layout":
        out(sheets.layout_cells(conn, a.id), a, lambda r: f"{len(r['cells'])} 个格子")
    elif act == "upload":
        out(phone.sheet_upload(conn, _file_b64(a.file)), a,
            lambda r: "认出 %d 张，跳过 %d 页" % (len(r["sheets"]), len(r["skipped"])) + "".join("\n  第 %d 页：%s" % (x["page"], x["reason"]) for x in r["skipped"]))
    elif act == "stash":
        if a.file:
            p = Path(a.file).expanduser()
            if not p.is_file():
                raise bad(f"文件不存在：{a.file}")
            import base64
            d = {"filename": p.name, "data": base64.b64encode(p.read_bytes()).decode("ascii")}
        else:
            d = _jfile(a)
        out(sheets.stash(conn, d), a, lambda r: f"原件 {r['file']}" + ("（识别过，直接给结果）" if r.get("cached") else ""))
    elif act == "scanfile":
        raw, ct = sheets.scanfile(conn, a.name)
        _write_bytes(a, raw, ct)
    elif act == "scanned":
        out(sheets.scanned(conn, _jfile(a)), a, lambda r: "\n".join(f"{s['sheetId']}：{len(s['rows'])} 行，要看 {s['ask']} 行 [{s['reviewId']}]" for s in r["sheets"]))
    elif act == "list":
        out(sheets.sheets_list(conn), a, lambda r: "\n".join([f"对不上：{p['week']} {p['sourceFile']} {p['left']} 行 [{p['reviewId']}]" for p in r["pending"]]
                                                          + [f"已生成：{p['id']} {p['week']} {p['rows']} 行 {p['made']}" for p in r["printed"]]) or "没有")
    elif act == "review":
        out(sheets.get_review(conn, {"reviewId": a.review}), a, lambda r: f"{r['sheetId']}：{len(r['rows'])} 行，已入账 {r['booked']}，要看 {r['ask']}")
    elif act == "ack":
        out(sheets.acknowledge(conn, {"reviewId": a.review, "row": a.row}), a, lambda r: f"已记下以账为准；还要看 {r['ask']} 行")
    elif act == "rename":
        out(sheets.rename_row(conn, {"reviewId": a.review, "from": getattr(a, "from"), "to": a.to}), a, lambda r: f"换好了 {r['renamed']} 行")
    elif act == "archive":
        out(sheets.archive_sheet(conn, {"reviewId": a.review}), a, lambda r: "已归档，不再提醒")
    elif act == "topaper":
        out(sheets.to_paper(conn, {"reviewId": a.review}), a, lambda r: f"已放进纸质课表待归档：{r['file']}")
    elif act == "commit":
        d = {"reviewId": a.review, "decisions": _jarg(a.decisions, "--decisions"), "wrong": _jarg(a.wrong, "--wrong") or {}}
        r = sheets.commit(conn, d)
        if not SINK["on"] and not a.text:
            r = dict(r, ledger={"revision": r["ledger"]["revision"]})
        out(r, a, lambda r: f"已入账 {r['saved']} 条，跳过 {r['skipped']} 条，还有 {r['pending']} 行没处理" + "".join("\n  " + n for n in r["notes"]))


def cmd_paper(a: argparse.Namespace) -> None:
    conn = core.connect(create=False)
    if a.act == "list":
        out(sheets.paper_pending(conn), a, lambda r: f"待归档 {len(r['files'])} 张，不要的 {len(r['dropped'])} 张")
    elif a.act == "student":
        out(sheets.paper_student(conn, a.name), a, lambda r: "\n".join(f"{i['file']} {i.get('date', '')} 剩 {i.get('remaining', '')}" for i in r["items"]) or "没有老课表")
    elif a.act == "image":
        raw, ct = sheets.paper_image(conn, a.where, a.file)
        _write_bytes(a, raw, ct)
    elif a.act == "file":
        out(sheets.paper_file(conn, _jarg(a.json)), a, lambda r: r["result"])
    elif a.act == "restore":
        out(sheets.paper_restore(conn, {"file": a.file}), a, lambda r: r["result"])
    elif a.act == "add":
        out(phone.paper_add(conn, _file_b64(a.file)), a, lambda r: "放进待归档：" + r["file"])


def _file_b64(path: str) -> Dict[str, Any]:
    import base64 as _b64
    p = Path(path).expanduser()
    if not p.is_file():
        raise bad("文件不存在：%s" % path)
    if p.stat().st_size > 31 * 1024 * 1024:
        raise bad("文件太小或超过 30MB")
    return {"filename": p.name, "data": _b64.b64encode(p.read_bytes()).decode("ascii")}


def cmd_marks(a: argparse.Namespace) -> None:
    if a.act == "list":
        out(phone.marks_list(_ro_conn(), a.since), a, lambda m: "%s  %s–%s  %s" % (m["date"], m["start"][11:16], m["end"][11:16], "、".join(m["students"])))
        return
    out(phone.marks_save(core.connect(create=False), _jarg(a.json)), a, lambda r: "存好了" if r.get("mark") else "撤掉了")


# ---------- 3.3.0：引擎备课（引擎的备课节点调；输出一行 JSON，失败也是一行 JSON 加非零退出码） ----------

def cmd_prep(a: argparse.Namespace) -> None:
    import prep
    if a.act == "at":
        out(prep.at(_ro_conn(), a.time, a.teacher), a)
    elif a.act == "context":
        out(prep.context(_ro_conn(), a.student), a)
    elif a.act == "list":
        out(prep.visible(_ro_conn(), a.date), a)
    elif a.act == "put":
        d = {k: getattr(a, k) for k in ("id", "student", "date", "course", "status", "round", "song", "eid", "path", "view",
                                        "instrument", "series", "level", "reason", "stuck")}
        out(prep.put(core.connect(create=False), d), a)
    elif a.act == "release":
        out(prep.release(core.connect(create=False), a.id), a)
    elif a.act == "profile":
        out(prep.profile_set(core.connect(create=False), a.student, a.instrument, a.series, a.level), a)
    elif a.act == "site":
        if a.url is None:
            out({"ok": True, "site": prep.site_url(_ro_conn())}, a)
        else:
            out(prep.site_set(core.connect(create=False), a.url), a)


# ---------- F13：收件箱、归档、相机 ----------

def _ro_conn() -> sqlite3.Connection:
    """只读命令：库在就打开（core.connect 不建 F13 的表），不建 media/ 目录。"""
    return core.connect(create=False)


def t_inbox(r: Dict[str, Any]) -> str:
    return "%s  %s  %s  %s  %s%s" % (r["date"].replace("T", " ")[:16], r["status"], r["kind"], "、".join(r["students"]), r["id"],
                                     "（原件不在媒体库）" if r.get("missing_file") else "")


def cmd_inbox(a: argparse.Namespace) -> None:
    if a.act == "list" and getattr(a, "need_transcript", False):
        out({"items": phone.need_transcript(_ro_conn())}, a, lambda r: "\n".join("%s  %s" % (x["id"], x["path"]) for x in r["items"]) or "没有要转的语音")
        return
    if a.act == "add":
        meta = _jarg(a.meta, "--meta") if a.meta else None
        h = {"X-Filename": Path(a.file).name}
        if meta is not None:
            if not isinstance(meta, dict) or not isinstance(meta.get("id"), str):
                raise bad("--meta 要是 JSON 对象，带 id（拍摄编号）")
            import base64 as _b64
            h["X-Capture-ID"] = meta["id"]
            h["X-Capture-Metadata"] = _b64.b64encode(json.dumps(meta, ensure_ascii=False).encode("utf-8")).decode("ascii")
        out(phone.upload_file(core.connect(create=False), Path(a.file), h), a,
            lambda r: ("收进收件箱：" if r["created"] else "已经有了（同一条）：") + r["id"])
        return
    if a.act == "transcript":
        out(phone.transcript(core.connect(create=False), a.id, a.text_body), a,
            lambda r: "记成没听出说话" if r["none"] else "填上了字")
        return
    if a.act == "list":
        r = inbox.listing(_ro_conn(), a.student, a.status, a.since)
        if a.text and not SINK["on"]:
            for x in r["items"]:
                print(t_inbox(x))
            print("（%d 条；归档 %d 节；缺内容 %d 节）" % (len(r["items"]), len(r["archives"]), len(r["missing"])))
            return
        out(r, a)
        return
    if a.act == "file":
        out(inbox.file_of(_ro_conn(), a.id, a.edited), a, lambda r: f"{r['path']}（{r['mime']}，{r['size']} 字节）")
        return
    if a.act == "archive-path":
        out(inbox.archive_path(_ro_conn(), a.key), a, lambda r: r["folder"])
        return
    conn = core.connect(create=False)
    if a.act == "status":
        r = inbox.set_status(conn, _jlist(a.ids, "--ids"), a.status)
        out({"changed": r["changed"]}, a, lambda r: f"改了 {r['changed']} 条")
    elif a.act == "reassign":
        r = inbox.reassign(conn, _jlist(a.ids, "--ids"), a.student, a.students)
        out({"changed": r["changed"]}, a, lambda r: f"改了 {r['changed']} 条")
    elif a.act == "missing":
        r = inbox.mark_missing(conn, a.key, a.status, a.reason, a.clear)
        out({"changed": r["changed"]}, a, lambda r: "改好了" if r["changed"] else "没变")
    elif a.act == "edit":
        out(inbox.apply_edit(conn, a.id, a.rotate, a.start, a.end), a, lambda r: "还原了" if r["edit"] is None else "改好的那份做好了")
    elif a.act == "card":
        p = Path(a.image_file)
        if not p.is_file():
            raise bad("文件不存在：%s" % a.image_file)
        if p.stat().st_size > inbox.CARD_MAX:
            raise LessonsError(41, "卡片太大")
        out(inbox.save_card(conn, a.key, p.read_bytes()), a, lambda r: "卡片存好了 " + r["card"])
    elif a.act == "sent":
        r = inbox.sent(conn, a.key, a.body or "")
        out({"archived": r["archived"], "already": r.get("already", False)}, a,
            lambda r: ("没变（和上次存的一样）" if r["already"] else "存档了：") + r["archived"]["folder"])
    elif a.act == "unsend":
        out(inbox.unsend(conn, a.key), a, lambda r: "撤销了已发" + ("；" + r["msg"] if r.get("msg") else ""))


def _jlist(raw: str, label: str) -> Any:
    try:
        v = json.loads(raw)
    except ValueError:
        raise bad(f"{label} 要是 JSON 数组")
    if not isinstance(v, list):
        raise bad(f"{label} 要是 JSON 数组")
    return v


def cmd_camera(a: argparse.Namespace) -> None:
    conn = core.connect(create=False)
    if a.act == "list":
        out(inbox.camera_list(conn), a, lambda r: "插着的卡：" + ("、".join(r["volumes"]) or "没有"))
    elif a.act == "scan":
        out(inbox.camera_scan(conn, a.volume, a.offset), a,
            lambda r: "\n".join(["%s  %s  %s  %s" % (x["shot"], x["name"], "、".join(x["students"]) or "（没对上）", "已导入" if x["imported"] else "")
                                for x in r["files"]] + r["checks"]))
    elif a.act == "import":
        vol, plan = inbox.camera_plan(conn, a.volume, a.items)
        inbox.camera_start(plan)
        r = inbox.camera_copy_all(lambda: core.connect(create=False), plan, core.current_source())
        out(r, a, lambda r: "拷了 %d / %d 个" % (r["copied"], r["count"]) + "".join("\n出错 " + e for e in r["errors"]))
    elif a.act == "file":
        out({"path": str(inbox.camera_file(a.volume, a.path))}, a, lambda r: r["path"])


def cmd_reconcile(a: argparse.Namespace) -> None:
    conn = core.connect(create=False)
    if a.act == "list":
        out(sheets.reconcile_list(conn), a, lambda r: f"理账 {r['total']} 人" + "".join(f"\n  {i['student']} {i['balance']} 节 {i['reason']}：{i['detail']}" for i in r["items"]))
    elif a.act == "apply":
        out(sheets.reconcile_apply(conn, _jarg(a.json)), a, lambda r: "已写账 " + "、".join(r["ids"]))
    elif a.act == "undo":
        out(sheets.reconcile_undo(conn, _jarg(a.json)), a, lambda r: "已撤销 " + "、".join(r["ids"]))


# ---------- 参数 ----------

def build() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="lessons.py", description="新课达：当天工作、排课、课时、课堂记录")
    ap.add_argument("--version", action="version", version="新课达 " + core.VERSION)
    ap.add_argument("--text", action="store_true", help="输出中文（默认每行一个 JSON）")
    sub = ap.add_subparsers(dest="group", required=True)

    def grp(name: str, help_: str) -> Any:
        p = sub.add_parser(name, help=help_, description=help_)
        return p.add_subparsers(dest="act", required=True)

    def add_text(p: argparse.ArgumentParser) -> None:
        p.add_argument("--text", action="store_true", default=argparse.SUPPRESS, help="输出中文")

    g = grp("student", "学生")
    p = g.add_parser("add", help="加学生"); p.add_argument("names", nargs="+"); add_text(p)
    p = g.add_parser("list", help="列学生"); add_text(p)
    p = g.add_parser("pause", help="暂停（不进即将续费）"); p.add_argument("name"); p.add_argument("--date"); add_text(p)
    p = g.add_parser("resume", help="恢复"); p.add_argument("name"); add_text(p)
    p = g.add_parser("enroll", help="新生报名：建学生 + 起始余额 0 + 缴费（一个事务）")
    p.add_argument("name", nargs="?"); p.add_argument("--count", type=int); p.add_argument("--money"); p.add_argument("--date")
    p.add_argument("--note"); p.add_argument("--paused", action="store_true"); p.add_argument("--client-id")
    p.add_argument("--json", help="整个请求的 JSON 对象（课时管理页用）"); add_text(p)
    p = g.add_parser("rename", help="改名：流水在新名字下重记、原条撤销；课表、课包、课堂记录跟着改")
    p.add_argument("frm", metavar="FROM"); p.add_argument("to", metavar="TO"); add_text(p)
    p = g.add_parser("merge", help="合并：FROM 的资料并到 TO，名单去掉 FROM")
    p.add_argument("frm", metavar="FROM"); p.add_argument("to", metavar="TO"); p.add_argument("--dry-run", action="store_true"); add_text(p)
    p = g.add_parser("withdraw", help="不续费：移出在读和续费提醒，撤下未来排课，保留历史")
    p.add_argument("name"); p.add_argument("--revision"); add_text(p)
    p = g.add_parser("remove", help="删除学生（只许没上过课、没缴过费、不在课表里的；流水留着）"); p.add_argument("name"); add_text(p)
    p = g.add_parser("renamed", help="改过名 / 合并掉的旧名 → 现在的名字（从搬过来的流水推，只读）"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_student)

    g = grp("audition", "预约试听")
    for action in ("save", "cancel"):
        p = g.add_parser(action)
        p.add_argument("--json", required=True)
        p.set_defaults(fn=cmd_audition, text=False)

    g = grp("schedule", "排课")
    p = g.add_parser("show", help="看一周课表（周一开始）"); p.add_argument("--week", help="那周周一的日期 YYYY-MM-DD（给别的日期归到它所在的周）"); add_text(p)
    p = g.add_parser("add", help="加固定课（从本周一起生效）")
    p.add_argument("--student", action="append", required=True); p.add_argument("--day", required=True, help="周一…周日")
    p.add_argument("--start", required=True); p.add_argument("--end", required=True); p.add_argument("--teacher", required=True)
    p.add_argument("--units", type=int, default=1); p.add_argument("--name"); add_text(p)
    p = g.add_parser("move", help="改固定课的时间（从本周一起生效，以前的周照当时的课表）")
    p.add_argument("course"); p.add_argument("--day"); p.add_argument("--start"); p.add_argument("--end"); p.add_argument("--teacher"); add_text(p)
    p = g.add_parser("remove", help="删固定课（流水不动；从本周一起没有，以前的周照当时的课表）"); p.add_argument("course"); add_text(p)
    p = g.add_parser("fixed", help="整张固定课表（没删的）和它的 revision"); add_text(p)
    p = g.add_parser("cancelled", help="一段日子里停掉的课（课时管理页看板）")
    p.add_argument("--from", dest="frm", required=True); p.add_argument("--to", required=True); add_text(p)
    p = g.add_parser("set", help="整张固定课表替换（课程管理页用）；改动从本周一起生效，以前的周照当时的课表")
    p.add_argument("--rows", required=True, help="JSON 数组，每节 {course,name,students,day,start,end,teacher,units,dual}")
    p.add_argument("--revision", required=True, help="schedule fixed 给的 revision；对不上退出码 5")
    p.add_argument("--create-students", action="store_true", help="名单里没有的学生在同一事务里新建"); add_text(p)
    p = g.add_parser("week-set", help="某一周的改动整周替换（课程管理页「临时安排」用）；ops 空 = 清掉这一周")
    p.add_argument("--week", required=True, help="那周周一 YYYY-MM-DD"); p.add_argument("--ops", required=True, help="JSON 数组：cancel / move / add")
    p.add_argument("--revision", required=True, help="schedule show 给的 revision；对不上退出码 5")
    p.add_argument("--create-students", action="store_true", help="临时课里名单没有的学生在同一事务里新建"); add_text(p)
    p = g.add_parser("week-change", help="只改某一周：cancel 停课 / add 加课 / move 改时间")
    p.add_argument("--week", required=True); p.add_argument("--type", required=True, choices=["cancel", "add", "move"])
    p.add_argument("--course"); p.add_argument("--student", action="append"); p.add_argument("--day"); p.add_argument("--start")
    p.add_argument("--end"); p.add_argument("--teacher"); p.add_argument("--units", type=int, default=1)
    p.add_argument("--name"); p.add_argument("--note"); add_text(p)
    for action in ("add", "move", "remove", "week-change"):
        g.choices[action].add_argument("--revision", help="出卡时的课表版本，变化后拒绝写入")
    for x in g.choices.values():
        x.set_defaults(fn=cmd_schedule)

    g = grp("hours", "课时")
    for name, h in (("attend", "记上课（补课也用它）"), ("leave", "记请假"), ("noshow", "记旷课")):
        p = g.add_parser(name, help=h); p.add_argument("student"); p.add_argument("--date"); p.add_argument("--units", type=int, default=1)
        p.add_argument("--time", help="HH:MM-HH:MM"); p.add_argument("--course"); p.add_argument("--teacher"); p.add_argument("--note"); add_text(p)
    for name, h in (("pay", "记缴费（一期的起点）"), ("opening", "补登记起始余额（可负）"), ("adjust", "手动调整（可负）")):
        p = g.add_parser(name, help=h); p.add_argument("student"); p.add_argument("--units", type=int, required=True)
        p.add_argument("--date"); p.add_argument("--note")
        if name == "pay":
            p.add_argument("--money", help="金额（元，最多两位小数）")
        add_text(p)
    p = g.add_parser("void", help="撤销一条流水（追加一条，原条还在）"); p.add_argument("tx"); p.add_argument("--note"); add_text(p)
    p = g.add_parser("ledger", aliases=["book"], help="账本总览（课时管理页用）：每人余额、全部流水、revision；book 是别名"); add_text(p)
    p = g.add_parser("record", help="记一笔（课时管理页那种）：--json {kind,student,date,…}"); p.add_argument("--json", required=True)
    p.add_argument("--client-id"); add_text(p)
    p = g.add_parser("batch", help="一次记多条（1…300），一个事务"); p.add_argument("--items", required=True); add_text(p)
    p = g.add_parser("edit", help="课时单里改一节：edit / delete / package")
    p.add_argument("tx", nargs="?"); p.add_argument("--action", choices=["edit", "delete", "package"]); p.add_argument("--kind")
    p.add_argument("--date"); p.add_argument("--time"); p.add_argument("--units", type=int); p.add_argument("--delta", type=int)
    p.add_argument("--per-week", type=int); p.add_argument("--json"); add_text(p)
    p = g.add_parser("changes", help="改动记录（最新在前）"); p.add_argument("student", nargs="?"); add_text(p)
    p = g.add_parser("balance", help="课时余额；不写学生就是全部"); p.add_argument("student", nargs="?"); add_text(p)
    p = g.add_parser("history", help="一个学生的全部流水"); p.add_argument("student"); add_text(p)
    p = g.add_parser("renew-soon", help="即将续费（剩余+待补课 ≤ 2）"); add_text(p)
    p = g.add_parser("makeup-due", help="待补课名单"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_hours)

    g = grp("record", "课堂记录")
    p = g.add_parser("add", help="写一条课堂记录"); p.add_argument("--student", required=True); p.add_argument("--date")
    p.add_argument("--body", required=True, help="课堂记录正文"); p.add_argument("--file", action="append"); add_text(p)
    p = g.add_parser("set", help="今天页那格上课内容（学生 + 日期一格）：没有就建、有就改字、空白 = 清掉；旧字留在改动记录")
    p.add_argument("--student"); p.add_argument("--date"); p.add_argument("--body", help="全文（原样存；空白 = 清掉这格）")
    p.add_argument("--json", help="{student,date,body}（服务用）"); add_text(p)
    p = g.add_parser("list", help="查课堂记录（全文；清掉的那格不列）"); p.add_argument("--student"); p.add_argument("--date")
    p.add_argument("--since", help="只看这天以后（含）"); p.add_argument("--include-cleared", action="store_true", help="清掉的那格也列（多 cleared）"); add_text(p)
    p = g.add_parser("show", help="打一条的全文和改动记录"); p.add_argument("id", type=int); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_record)

    g = grp("gaps", "待补的过期课：课过了、课表上有、流水里没记")
    p = g.add_parser("list", help="列清单（起点之后、今天以前；暂停后、课包期间、点过没上的不列）")
    p.add_argument("--student"); p.add_argument("--since", help="只看这天以后"); add_text(p)
    p = g.add_parser("resolve", help="补记一节：上课 / 请假 / 没上（以后不再提醒）/ 恢复（改回提醒）")
    p.add_argument("student"); p.add_argument("--date", required=True); p.add_argument("--time", required=True, help="HH:MM-HH:MM，同清单里的 time")
    p.add_argument("--status", required=True, choices=["上课", "请假", "没上", "恢复"]); add_text(p)
    p = g.add_parser("student", help="一个学生的补缺窗口：起点、缺的每节（带同班同学）、已登记的"); p.add_argument("name"); add_text(p)
    p = g.add_parser("overview", help="每人缺几节、起点"); add_text(p)
    p = g.add_parser("resolve-batch", help="一次补多节（1…500）：上课 / 请假 / 没上 / 改时间 / 课包，一个事务")
    p.add_argument("--student", required=True); p.add_argument("--items", required=True); add_text(p)
    p = g.add_parser("restart", help="改起点：截至那天还剩几节"); p.add_argument("name", nargs="?"); p.add_argument("--date")
    p.add_argument("--remaining"); p.add_argument("--json", help="{student,date,remaining}（服务用）"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_gaps)
    g = grp("package", "课包：按周扣")
    p = g.add_parser("list", help="列课包和每周状态（只读）"); p.add_argument("--student"); add_text(p)
    p = g.add_parser("save", help="新建或修改一个课包（同一事务里按周扣对齐）"); p.add_argument("--json", required=True); add_text(p)
    p = g.add_parser("delete", help="删一个课包（已扣的撤销）"); p.add_argument("id"); p.add_argument("--student"); add_text(p)
    p = g.add_parser("sync", help="按周扣和账本对齐；--dry-run 只算不写"); p.add_argument("--dry-run", action="store_true"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_package)

    g = grp("evidence", "证据（F12）：签过字的签课表、签字截图、老课表照片原件，按 sha256 存、只加不删")
    p = g.add_parser("show", help="一条流水的纸（改过名的顺着 moved_from 找原条）"); p.add_argument("tx"); add_text(p)
    p = g.add_parser("list", help="一个学生每条上课 / 请假 / 旷课 / 起点有没有纸"); p.add_argument("--student", required=True); p.add_argument("--since"); add_text(p)
    p = g.add_parser("file", help="一份原件在证据库里的路径"); p.add_argument("sha"); add_text(p)
    p = g.add_parser("verify", help="只读体检：重算 sha256，登记和文件两边谁缺谁；有问题退出码非 0"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_evidence)
    g = grp("sheets", "签课表（F12）：生成、打印、扫描、核对、入账，照老课达")
    p = g.add_parser("generate", help="出这一周的签课表（不写账）"); p.add_argument("--week"); add_text(p)
    p = g.add_parser("print", help="打印页 HTML（默认打到屏幕）"); p.add_argument("--id", required=True); p.add_argument("--out"); add_text(p)
    p = g.add_parser("layout", help="要量的格子"); p.add_argument("--id", required=True); add_text(p)
    p = g.add_parser("upload", help="F8：签课表照片 / PDF 在本机量格子、判定、存待核对（同手机拍的那条路）"); p.add_argument("--file", required=True); add_text(p)
    p = g.add_parser("stash", help="存扫描原件进证据库"); p.add_argument("--file"); p.add_argument("--json"); p.add_argument("--json-file"); add_text(p)
    p = g.add_parser("scanfile", help="给浏览器读的原件（HEIC 转 JPG）"); p.add_argument("--name", required=True); p.add_argument("--out"); add_text(p)
    p = g.add_parser("scanned", help="浏览器量好的格子 → 判定、存待核对"); p.add_argument("--json"); p.add_argument("--json-file"); add_text(p)
    p = g.add_parser("list", help="待核对（还有要看的行）+ 已生成的签课表"); add_text(p)
    p = g.add_parser("review", help="一次识别结果"); p.add_argument("--review", required=True); add_text(p)
    p = g.add_parser("ack", help="这一行以账为准 / 这行不记"); p.add_argument("--review", required=True); p.add_argument("--row", required=True); add_text(p)
    p = g.add_parser("rename", help="表上的名字换成名单里的人（所有待核对的一起换）"); p.add_argument("--review", required=True)
    p.add_argument("--from", required=True); p.add_argument("--to", required=True); add_text(p)
    p = g.add_parser("archive", help="整张归档，不再提醒（识别结果留着）"); p.add_argument("--review", required=True); add_text(p)
    p = g.add_parser("topaper", help="拍错了：这张是老课表，放进纸质课表待归档"); p.add_argument("--review", required=True); add_text(p)
    p = g.add_parser("commit", help="核对过的行入账（一个事务）"); p.add_argument("--review", required=True)
    p.add_argument("--decisions", required=True, help='JSON：{"行编号":"上课|请假|待确认"}'); p.add_argument("--wrong"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_sheets)
    g = grp("paper", "纸质课表（F12）：老课表照片归档、不要的、放回")
    p = g.add_parser("list", help="待归档 / 不要的 / 名单"); add_text(p)
    p = g.add_parser("student", help="这人的老课表"); p.add_argument("name"); add_text(p)
    p = g.add_parser("image", help="一张老课表照片"); p.add_argument("--where", required=True, help="待归档 / 不要的 / 学生名"); p.add_argument("--file", required=True)
    p.add_argument("--out"); add_text(p)
    p = g.add_parser("file", help='归档：--json {"file","student","date","remaining","create","paused"}；student=不要的 放进不要的'); p.add_argument("--json", required=True); add_text(p)
    p = g.add_parser("restore", help="不要的放回待归档"); p.add_argument("--file", required=True); add_text(p)
    p = g.add_parser("add", help="F8：一张老课表照片放进待归档（同手机拍老课表）"); p.add_argument("--file", required=True); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_paper)
    g = grp("marks", "F8 打点：手机上点学生名字记下谁、从几点开始拍（照老课达 打点.json）")
    p = g.add_parser("save", help='存一条：--json {"id","students":[…],"course","week","start","end"} 或 {"id","remove":true}'); p.add_argument("--json", required=True); add_text(p)
    p = g.add_parser("list", help="列打点（撤掉的不列）"); p.add_argument("--since"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_marks)
    g = grp("prep", "引擎备课（3.3.0）：引擎的备课节点用；输出一行 JSON {ok,…}，失败 {ok:false,error} 加非零退出码")
    p = g.add_parser("at", help="这一刻在上的课（那一刻换算到北京时间再对课表）")
    p.add_argument("--time", required=True, help="带时区的 ISO 时刻，如 2026-12-13T15:04:05+08:00")
    p.add_argument("--teacher", help="只看这位老师的课（课表里的值：red blue …）"); add_text(p)
    p = g.add_parser("context", help="备课要用的线索：乐器级别、最近 3 条课堂记录（名字换成「这位学生」）、正放着的歌")
    p.add_argument("--student", required=True); add_text(p)
    p = g.add_parser("put", help="按委托编号写一条备课（重复写结果一样；没给的可选项保留原值）")
    p.add_argument("--id", required=True); p.add_argument("--student"); p.add_argument("--date", help="来源那节课的日期（可以是将来）")
    p.add_argument("--course", help="来源课号"); p.add_argument("--status", help="在选歌 / 等你点头 / 放着 / 卡住 / 不备了 / 已解除")
    p.add_argument("--round", type=int); p.add_argument("--song"); p.add_argument("--eid"); p.add_argument("--path")
    p.add_argument("--view", help="播放方式"); p.add_argument("--instrument"); p.add_argument("--series"); p.add_argument("--level")
    p.add_argument("--reason"); p.add_argument("--stuck", help="卡在哪"); add_text(p)
    p = g.add_parser("release", help="解除一条放着的备课（不删行）"); p.add_argument("--id", required=True); add_text(p)
    p = g.add_parser("list", help="这一天各节课看得到的备课"); p.add_argument("--date", help="YYYY-MM-DD（默认北京今天）"); add_text(p)
    p = g.add_parser("profile", help="记学生的乐器和级别"); p.add_argument("--student", required=True)
    p.add_argument("--instrument", required=True); p.add_argument("--series"); p.add_argument("--level"); add_text(p)
    p = g.add_parser("site", help="曲库台地址（拼打开网址用）：不带 --url 只看，带了就设")
    p.add_argument("--url", help="手机浏览器打得开的曲库台地址，如 https://主机:端口"); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_prep)
    g = grp("reconcile", "理账（F12）：余额为负的人分清原因，老师点了才写账")
    p = g.add_parser("list", help="理账清单（只读）"); add_text(p)
    p = g.add_parser("apply", help='修：--json {"student","fix","date","remaining","confirm":true}'); p.add_argument("--json", required=True); add_text(p)
    p = g.add_parser("undo", help='撤销一次修：--json {"student","ids":[…],"confirm":true}'); p.add_argument("--json", required=True); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_reconcile)
    p = sub.add_parser("today", help="今天的课、每人记了没、当天报表、即将续费、待补课")
    p.add_argument("--date"); add_text(p); p.set_defaults(fn=cmd_today, act=None)
    # 第 2 期
    def real_flag(p: argparse.ArgumentParser) -> None:
        p.add_argument("--real", action="store_true", help="开真库（第 2 期不用；默认只开测试库 data/trial/）")

    p = sub.add_parser("serve", help="开本机服务（https，只出 JSON，默认只开测试库）")
    p.add_argument("--host", default="127.0.0.1"); p.add_argument("--port", type=int, default=18781); real_flag(p); add_text(p)
    p.set_defaults(fn=cmd_serve, act=None)
    g = grp("pair", "配对手机")
    p = g.add_parser("new", help="出一次性配对码和二维码（svg + png）"); p.add_argument("--host", help="写进配对信息的 Mac 地址（默认本机局域网地址）")
    p.add_argument("--port", type=int, default=18781)
    p.add_argument("--role", default="full", choices=["full", "admin", "能记账", "管理"],
                   help="扫这个码拿到的钥匙：能记账（默认）或 管理（能批准、作废设备；只有本机命令行能出）"); real_flag(p); add_text(p)
    p = g.add_parser("list", help="列配过的手机"); real_flag(p); add_text(p)
    p = g.add_parser("desktop", help="给本机桌面端（课达助手）发一把钥匙，写进 <数据>/desktop.key；同名旧钥匙作废")
    p.add_argument("--name", default=pairing.DESKTOP_PREFIX + "课达助手"); p.add_argument("--port", type=int, default=18781); real_flag(p); add_text(p)
    p = g.add_parser("revoke", help="取消一台手机（它再连就是 401）"); p.add_argument("no", type=int); real_flag(p); add_text(p)
    p = g.add_parser("requests", help="F13：等着审批的电脑（只读）"); real_flag(p); add_text(p)
    p = g.add_parser("decide", help="F13：审批一台电脑：full 能改 / view 只能看 / deny 拒绝"); p.add_argument("--rid", required=True)
    p.add_argument("--decision", required=True, choices=["admin", "full", "view", "deny", "管理", "能记账", "只能看"],
                   help="管理（能批准、作废设备）/ 能记账 / 只能看 / deny 拒绝；本机命令行能批成管理"); real_flag(p); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_pair)
    g = grp("inbox", "F13 收件箱：手机传的照片视频语音文字、发过的归档")
    p = g.add_parser("list", help="收件箱（同老课达服务管理页那份）"); p.add_argument("--student"); p.add_argument("--status"); p.add_argument("--since")
    p.add_argument("--need-transcript", action="store_true", help="F8：只列没字的语音（带媒体库本地路径），给语音补转用"); add_text(p)
    p = g.add_parser("add", help="F8：照手机直传那一套收一个文件（--meta 是手机的拍摄信息 JSON，带 id）"); p.add_argument("--file", required=True)
    p.add_argument("--meta"); add_text(p)
    p = g.add_parser("transcript", help="F8：给没字的语音填字（--body '' = 没听出说话）"); p.add_argument("--id", required=True)
    p.add_argument("--body", dest="text_body", required=True, help="文字；空 = 没听出说话"); add_text(p)
    p = g.add_parser("status", help="标状态"); p.add_argument("--ids", required=True, help="JSON 数组"); p.add_argument("--status", required=True); add_text(p)
    p = g.add_parser("reassign", help="改学生"); p.add_argument("--ids", required=True); p.add_argument("--student"); p.add_argument("--students", help="JSON 数组"); add_text(p)
    p = g.add_parser("missing", help="缺内容那节标处理过 / --clear 撤销"); p.add_argument("--key", required=True); p.add_argument("--status"); p.add_argument("--reason")
    p.add_argument("--clear", action="store_true"); add_text(p)
    p = g.add_parser("edit", help="转方向、剪头尾（全默认 = 还原）"); p.add_argument("--id", required=True); p.add_argument("--rotate", default="0")
    p.add_argument("--start", default="0"); p.add_argument("--end"); add_text(p)
    p = g.add_parser("card", help="课堂卡片图（JPEG ≤ 15 MB）"); p.add_argument("--key", required=True); p.add_argument("--image-file", required=True); add_text(p)
    p = g.add_parser("file", help="原件 / 改好的那份的本地路径"); p.add_argument("--id", required=True); p.add_argument("--edited", action="store_true"); add_text(p)
    p = g.add_parser("sent", help="这节已发：标已发家长、存归档（同一节再点 = 按现在的重做）"); p.add_argument("--key", required=True); p.add_argument("--body", help="发给家长的那段文字"); add_text(p)
    p = g.add_parser("unsend", help="撤销已发"); p.add_argument("--key", required=True); add_text(p)
    p = g.add_parser("archive-path", help="这节归档文件夹的路径"); p.add_argument("--key", required=True); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_inbox)
    g = grp("camera", "F13 相机导入（卡上一个字节不写）")
    p = g.add_parser("list", help="插着的卡、导入进度"); add_text(p)
    p = g.add_parser("scan", help="读卡、对课表"); p.add_argument("--volume", required=True); p.add_argument("--offset", default="0"); add_text(p)
    p = g.add_parser("import", help="拷进媒体库、登记进收件箱"); p.add_argument("--volume", required=True); p.add_argument("--items", required=True); add_text(p)
    p = g.add_parser("file", help="卡上一个文件的路径"); p.add_argument("--volume", required=True); p.add_argument("--path", required=True); add_text(p)
    for x in g.choices.values():
        x.set_defaults(fn=cmd_camera)
    p = sub.add_parser("backup", help="账本备份一份到 <数据>/backups/（sqlite 在线备份 + 体检；只留最新 --keep 份，多的进废纸篓）")
    p.add_argument("--if-due", action="store_true", help="今天（北京）已经有一份就什么都不做（launchd 每 10 分钟调一次）")
    p.add_argument("--keep", default="30", help="留几份（正整数，默认 30）")
    p.add_argument("--db", help=argparse.SUPPRESS); p.add_argument("--dir", help=argparse.SUPPRESS)   # 测试用：指临时的库和目录
    add_text(p); p.set_defaults(fn=cmd_backup, act=None)
    p = sub.add_parser("audit", help="每天对账（只读账本；核流水、余额、理账、待补、缺的记录、备份；有异常记一件进收件台）")
    p.add_argument("--if-due", action="store_true", help="launchd 每 10 分钟调：北京 06:00 以后、今天还没对过才跑")
    p.add_argument("--no-post", action="store_true", help="写报告和底，不报收件台")
    p.add_argument("--dry", action="store_true", help="什么都不写，只打出来（JSON 里 open 是此刻还开着的异常，一处一条）")
    p.add_argument("--ack", help="认下一处异常（给 open 里的 key），以后不再报；只记在 audit/acked.json，账本不动"); p.add_argument("--reason")
    p.add_argument("--date", help="当作那天跑（补跑、测试用；早于已有最新的底只许 --dry）"); add_text(p)
    p.set_defaults(fn=cmd_audit, act=None)
    return ap


def run_capture(argv: List[str], source: str):
    """服务用：和命令行走同一套解析和动作函数，结果收起来返回 (结果, 错误)。
    结果和命令行 JSON 输出一致（单个对象，或列表）；输入不合格抛 LessonsError（退出码 2 那种）。"""
    import contextlib
    import io
    ap = build()
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            a = ap.parse_args(argv)
    except SystemExit:
        msg = err.getvalue().strip().splitlines()
        raise bad("参数不对：" + (msg[-1] if msg else "无法解析"))
    if not hasattr(a, "fn"):
        raise bad("缺动作")
    a.text = False
    old = dict(core.CURRENT)
    core.CURRENT["source"] = source
    SINK["on"], SINK["v"] = True, None
    try:
        a.fn(a)
        return SINK["v"]
    finally:
        SINK["on"], SINK["v"] = False, None
        core.CURRENT.update(old)


def _is_prep(raw: List[str]) -> bool:
    return next((x for x in raw if not x.startswith("-")), None) == "prep"


def _prep_fail(on: bool, msg: str) -> None:
    """prep 组（引擎调）：失败时标准输出也给一行 JSON {ok:false,error}；别的组照旧只写 stderr。"""
    if on:
        print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))


def _beijing() -> None:
    """命令行和服务一个时区：没设 TZ 就按北京（服务的启动项本来就设了）。「今天」「本周一」「记录时间」都靠它。"""
    if not os.environ.get("TZ"):
        os.environ["TZ"] = core.BJ_TZ
        import time
        if hasattr(time,'tzset'):
            time.tzset()


def _try(raw: List[str]) -> Optional[int]:
    """lessons.py [--text] try <组> <动作> …：在账本副本上试算，真账本不写。不是 try 返回 None。"""
    i = next((k for k, x in enumerate(raw) if not x.startswith("-")), None)
    if i is None or raw[i] != "try":
        return None
    import tryrun
    try:
        core.data_dir()
        return tryrun.run(raw[i + 1:], text="--text" in raw[:i])
    except LessonsError as e:
        print(f"错误：{e.message}", file=sys.stderr)
        return core.EXIT_INPUT if e.code in (41, 44, 47, 48, 49) else (core.EXIT_ERR if e.code == 52 else e.code)


def main(argv: Optional[List[str]] = None) -> int:
    _beijing()
    ap = build()
    raw = list(sys.argv[1:] if argv is None else argv)
    tried = _try(raw)
    if tried is not None:
        return tried
    is_prep = _is_prep(raw)
    if is_prep:
        import contextlib
        import io
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                a = ap.parse_args(raw)
        except SystemExit as e:
            sys.stderr.write(err.getvalue())
            if e.code not in (0, None):
                lines = err.getvalue().strip().splitlines()
                _prep_fail(True, "参数不对：" + (lines[-1] if lines else "无法解析"))
            raise
    else:
        a = ap.parse_args(raw)
    try:
        if not hasattr(a, "fn"):
            ap.error("缺动作")
        if not getattr(a, "nodata", False):
            core.data_dir()  # 测试模式碰真数据在这里拦（退出码 4）
        a.fn(a)
        return 0
    except LessonsError as e:
        _prep_fail(is_prep, e.message)
        print(f"错误：{e.message}", file=sys.stderr)
        return core.EXIT_INPUT if e.code in (41, 44, 47, 48, 49) else (core.EXIT_ERR if e.code == 52 else e.code)
    except sqlite3.OperationalError as e:
        if "locked" in str(e) or "busy" in str(e):
            _prep_fail(is_prep, "库正忙，稍后再试")
            print("错误：库正忙，稍后再试", file=sys.stderr)
        elif "readonly" in str(e):
            _prep_fail(is_prep, "新课达账本是只读的，写不进去（看看 lessons.db 的权限）")
            print("错误：新课达账本是只读的，写不进去（看看 lessons.db 的权限）", file=sys.stderr)
        else:
            _prep_fail(is_prep, f"数据库错误：{e}")
            print(f"数据库错误：{e}", file=sys.stderr)
        return core.EXIT_ERR
    except sqlite3.Error as e:
        _prep_fail(is_prep, f"数据库错误：{e}")
        print(f"数据库错误：{e}", file=sys.stderr)
        return core.EXIT_ERR
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())

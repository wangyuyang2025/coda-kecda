from __future__ import annotations

# 每天对账（lessons.py audit；launchd 每日对账 定时跑 --if-due）。
# 只读账本（mode=ro），按北京算「今天」、核到「昨天」为止；写的只有：报告 <数据>/check/<日期>.md、底 <数据>/audit/<日期>.json、
# 上报过的 <数据>/audit/posted.json；有异常时直接记一件进本机收件台（127.0.0.1:8790 /api/add）。
# 「异常」进收件台；「提醒」只进报告。STALE_DAYS 是「过了几天还没补算异常」的建议值，只改这一处。

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import core
from core import EXIT_ERR, EXIT_INPUT, EXIT_TESTGUARD, LessonsError

STALE_DAYS = 7            # 待补、缺内容过了几天（北京日子）还没补算异常
KEEP = 90                 # 底留几份
MISSING_EVERY = 7         # 光是缺上课内容的，几天合成一次进收件台（天天都有课满 7 天，不天天打扰）
STICKY = ("base:", "ledger:", "balance:", "rows:")   # 只在发生那天看得出来的异常：记在底里一直带着，直到改对或你认过
DAY_START = "06:00"       # --if-due：北京几点以后才跑
APPEND_TABLES = ("ledger", "note_edits", "note_aliases", "prep_events")
BASE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.json$")
EFFECT_KINDS = ("opening", "payment", "adjust")
LESSON_KINDS = ("lesson", "leave", "noshow")
SOURCE_ID = "lessons-audit"   # 来源标识：每次都一样，收件台靠它认出是同一份周期报告
INBOX_URL = ""   # 本机收件台（life）
TITLES = {"health": "库体检", "ledger": "流水只加", "balance": "余额变化对得上流水", "rows": "新流水逐条体检",
          "reconcile": "理账", "gaps": "待补", "missing": "缺的记录（缺内容）", "backup": "备份"}
ORDER = ("health", "ledger", "balance", "rows", "reconcile", "gaps", "missing", "backup")


def bad(msg: str) -> LessonsError:
    return LessonsError(EXIT_INPUT, msg)


# ---------------------------------------------------------------- 路径（都能用环境变量指临时的）

def audit_dir() -> Path:
    return core.data_dir() / "audit"


def check_dir() -> Path:
    return core.data_dir() / "check"


def backup_dir() -> Path:
    return core.data_dir() / "backups"


def known_file() -> Path:
    return audit_dir() / "known.json"


def inbox_url() -> str:
    """收件台地址；LESSONS_INBOX_URL 可换（测试指到假收件台）。测试模式不许指真的。"""
    u = os.environ.get("LESSONS_INBOX_URL") or INBOX_URL
    if not u: raise core.bad("独立部署未配置收件台")
    if core.testing() and u == INBOX_URL:
        raise LessonsError(EXIT_TESTGUARD, "测试模式要给 LESSONS_INBOX_URL（不碰真的收件台）")
    return u


def lock_file() -> Path:
    return audit_dir().parent / "locks" / "audit.lock"


# ---------------------------------------------------------------- 时间（北京）

def bj_now() -> dt.datetime:
    return core._bj_now()


def bj_date_of(iso: Optional[str]) -> Optional[str]:
    if not iso:
        return None
    try:
        d = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if d.tzinfo is None:
        return d.date().isoformat()
    from zoneinfo import ZoneInfo
    return d.astimezone(ZoneInfo(core.BJ_TZ)).date().isoformat()


def day_add(d: str, n: int) -> str:
    return (dt.date.fromisoformat(d) + dt.timedelta(days=n)).isoformat()


def md(d: str) -> str:
    return d[5:]


def when(d: str, time: str) -> str:
    """12-10 周四 19:30"""
    return "%s %s %s" % (md(d), core.DAYS[dt.date.fromisoformat(d).weekday()], re.split("[–-]", time)[0])


# ---------------------------------------------------------------- 小工具

def sha_json(v: Any) -> str:
    return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def write_atomic(p: Path, text: str, mode: int = 0o600) -> None:
    tmp = p.with_name(p.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, p)


def mkdir_private(p: Path) -> None:
    if not p.is_dir():
        p.mkdir(parents=True, mode=0o700)
    os.chmod(p, 0o700)


def ro_connect() -> sqlite3.Connection:
    p = core.db_path()
    if not p.is_file():
        raise LessonsError(EXIT_ERR, f"新课达账本不在：{p}")
    try:
        c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, isolation_level=None, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute("SELECT count(*) FROM ledger").fetchone()
        return c
    except sqlite3.Error as e:
        raise LessonsError(EXIT_ERR, f"新课达账本打不开（{e}），这次没对账")


def acked() -> Dict[str, Dict[str, str]]:
    """你认过的异常：{键: {date, text, reason}}。收件台的对账卡点「知道了」「故意没登记」时由 ack 记。"""
    try:
        v = json.loads((audit_dir() / "acked.json").read_text(encoding="utf-8"))
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def ack(key: str, reason: str = "") -> Dict[str, Any]:
    """认下一处现在还开着的异常：以后不再报（没登记起点：这个人一直不报；别的：内容变了会再报）。账本不动。"""
    import filelock as fcntl
    conn = ro_connect()
    conn.close()
    today = bj_now().date().isoformat()
    cur = {x["key"]: x for x in open_items()}
    if key not in cur:
        return {"key": key, "acked": False, "why": "这处已经不在了"}
    if cur[key]["kind"] in ("missing", "gaps", "health", "backup"):
        raise bad("缺内容、待补、库体检、备份这几样要真处理，不能只认下")
    mkdir_private(audit_dir())
    mkdir_private(lock_file().parent)
    with open(lock_file(), "a+") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        a = acked()
        a[key] = {"date": today, "text": cur[key]["text"], "reason": str(reason or "")[:200]}
        write_atomic(audit_dir() / "acked.json", json.dumps(a, ensure_ascii=False, indent=1, sort_keys=True))
    return {"key": key, "acked": True, "text": cur[key]["text"]}


def open_items() -> List[Dict[str, Any]]:
    """此刻还开着的异常（只读，什么都不写）。"""
    return run_audit(argparse.Namespace(dry=True, no_post=False, if_due=False, date=None))["open"]


class Item:
    """一项：state = ok / 异常 / 没法核 / 提醒（只有提醒、没有异常）。"""

    def __init__(self, key: str):
        self.key = key
        self.anoms: List[Tuple[str, str]] = []     # (键, 一句话)
        self.info: Dict[str, Dict[str, Any]] = {}  # 键 → 处理它要用的（学生、日期、时间……），进 open
        self.notes: List[str] = []
        self.lines: List[str] = []
        self.cant: Optional[str] = None
        self.ok_text = "没问题"

    def anomaly(self, key: str, text: str, **info: Any) -> None:
        self.anoms.append((key, text))
        self.info[key] = info

    @property
    def state(self) -> str:
        if self.anoms:
            return "异常"
        if self.cant:
            return "没法核"
        return "提醒" if self.notes else "ok"

    def what(self) -> str:
        if self.anoms:
            return "异常 %d 处：%s" % (len(self.anoms), "；".join(t for _, t in self.anoms[:3]) + ("…" if len(self.anoms) > 3 else ""))
        if self.cant:
            return "没法核：" + self.cant
        if self.notes:
            return "提醒 %d 条：%s" % (len(self.notes), self.notes[0] + ("…" if len(self.notes) > 1 else ""))
        return self.ok_text


# ---------------------------------------------------------------- 底

def list_bases(d: Path) -> List[str]:
    if not d.is_dir():
        return []
    return sorted(m.group(1) for m in (BASE_RE.match(p.name) for p in d.iterdir()) if m)


BASE_KEYS = ("date", "ledger", "balances", "anomalies", "missing_from", "missing_keys", "k1")


def read_base(p: Path) -> Optional[Dict[str, Any]]:
    try:
        b = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(b, dict) or any(k not in b for k in BASE_KEYS):
        return None
    if not isinstance(b["ledger"], dict) or not isinstance(b["balances"], dict) or "max_seq" not in b["ledger"]:
        return None
    return b


def load_prev(d: Path, date: str) -> Tuple[Optional[Dict[str, Any]], List[str], bool, Optional[str]]:
    """上次 = 日期早于这次、最新一份读得通的底。回 (底, 读不通的那几份, 一份都没有, 上次的文件名)。
    F16：更早的一份都没有、同一天已经有一份（当天重跑、--dry、换机器）时，拿当天那份当上次，不再写「第一次，建底」；
    当天那份也读不通就按「读不通」报（不静默当第一次）。更早的有就照旧用更早的。"""
    allnames = list_bases(d)
    names = [n for n in allnames if n < date]
    broken: List[str] = []
    for n in reversed(names):
        b = read_base(d / (n + ".json"))
        if b is not None:
            return b, broken, False, n
        broken.append(n)
    if not names and date in allnames:
        b = read_base(d / (date + ".json"))
        if b is not None:
            return b, broken, False, date
        return None, [date], False, None
    return None, broken, not names, None


# ---------------------------------------------------------------- 流水

def ledger_all(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute("SELECT * FROM ledger ORDER BY seq").fetchall()


def ledger_fp(conn: sqlite3.Connection, upto: int) -> Dict[str, Any]:
    """seq ≤ upto 的流水：行数 + 指纹（全部列，按 seq 排）。C6 也拿它算切换前那份拷贝。"""
    h = hashlib.sha256()
    n = 0
    cur = conn.execute("SELECT * FROM ledger WHERE seq<=? ORDER BY seq", (upto,))
    cols = [x[0] for x in cur.description]
    for r in cur:
        h.update(json.dumps(dict(zip(cols, list(r))), ensure_ascii=False, sort_keys=True, default=str).encode())
        h.update(b"\n")
        n += 1
    return {"upto": upto, "count": n, "sha": h.hexdigest()}


def units_of(r: Any) -> int:
    if r["units"] is not None:
        return int(r["units"])
    if r["delta"]:
        return abs(int(r["delta"]))
    return 1


def effect(r: Any) -> int:
    """一条流水对「账面合计」的效果（audit 自己的规矩，不调 core 算余额的函数）。"""
    k = r["kind"]
    if k in EFFECT_KINDS:
        return int(r["delta"])
    if k in ("lesson", "noshow"):
        return -units_of(r)
    return 0


def own_total(rows: List[Any], upto: int) -> Dict[str, int]:
    """audit 自己按流水算的每人账面合计（seq ≤ upto 那一刻的有效流水）。"""
    part = [r for r in rows if r["seq"] <= upto]
    voided = {r["target"] for r in part if r["kind"] == "void" and r["target"]}
    out: Dict[str, int] = {}
    for r in part:
        if r["kind"] == "void" or r["id"] in voided:
            continue
        out[r["student"]] = out.get(r["student"], 0) + effect(r)
    return out


def core_totals(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    out = {}
    for s in core.all_states(conn):
        hs = bool(s["has_start"])
        out[s["student"]] = {"has_start": hs,
                             "total": (s["remaining"] + s["pending"] + s["cleared_total"]) if hs else None,
                             "remaining": s["remaining"] if hs else None}
    return out


def span(t: Optional[str]) -> Optional[Tuple[int, int]]:
    t = (t or "").replace("–", "-").strip()
    m = re.match(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$", t)
    if not m:
        return None
    a, b = int(m.group(1)) * 60 + int(m.group(2)), int(m.group(3)) * 60 + int(m.group(4))
    return (a, b) if a < b else None


def same_lesson(a: Any, b: Any) -> bool:
    sa, sb = span(a["time"]), span(b["time"])
    if sa and sb:
        return sa[0] < sb[1] and sb[0] < sa[1]
    if sa is None and sb is None:
        return a["kind"] == b["kind"]
    return True


# ---------------------------------------------------------------- 各项

def check_health(conn: sqlite3.Connection) -> Item:
    it = Item("health")
    ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
    it.lines.append("integrity_check：%s" % ok)
    if ok != "ok":
        it.anomaly("health:integrity", "integrity_check 不是 ok（%s）" % ok)
    fk = conn.execute("PRAGMA foreign_key_check").fetchall()
    it.lines.append("foreign_key_check：%d 行" % len(fk))
    if fk:
        it.anomaly("health:fk", "foreign_key_check 有 %d 行" % len(fk))
    trig = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    for t in APPEND_TABLES:
        if not core.has_table(conn, t):
            if t == "ledger":
                it.anomaly("health:table:ledger", "没有 ledger 表")
            else:
                it.notes.append("没有 %s 表（还没用到）" % t)
            continue
        for w in ("update", "delete"):
            name = "%s_no_%s" % (t, w)
            if name not in trig:
                it.anomaly("health:trigger:" + name, "只加触发器 %s 不在" % name)
    it.lines.append("只加触发器：%s" % ("都在" if not any(k.startswith("health:trigger") for k, _ in it.anoms) else "缺"))
    return it


def check_ledger(conn: sqlite3.Connection, prev: Optional[Dict[str, Any]], max_seq: int,
                 first: bool) -> Tuple[Item, Dict[str, Any]]:
    it = Item("ledger")
    cur = ledger_fp(conn, max_seq)
    base: Dict[str, Any] = {"max_seq": max_seq, "count": cur["count"], "sha": cur["sha"]}
    if prev is None:
        it.notes.append("第一次，建底（流水 %d 行，最大 seq %d）" % (cur["count"], max_seq) if first else
                        "没有读得通的上次，建底")
        it.lines.append("这次的底：最大 seq %d、%d 行、指纹 %s" % (max_seq, cur["count"], cur["sha"][:12]))
        return it, base
    p = prev["ledger"]
    again = ledger_fp(conn, int(p["max_seq"]))
    it.lines.append("上次（%s）：最大 seq %s、%s 行；这次重算 %d 行" % (prev["date"], p["max_seq"], p["count"], again["count"]))
    if again["count"] < int(p["count"]):
        it.anomaly("ledger:fewer", "上次核过的流水少了 %d 行" % (int(p["count"]) - again["count"]))
    elif again["sha"] != p["sha"]:
        it.anomaly("ledger:changed", "上次核过的流水（seq ≤ %s）被改过" % p["max_seq"])
    if max_seq < int(p["max_seq"]):
        it.anomaly("ledger:seq", "最大 seq 比上次小（%d < %s）" % (max_seq, p["max_seq"]))
    it.lines.append("新加流水：%d 行（seq %s 以后）" % (cur["count"] - again["count"], p["max_seq"]))
    return it, base


def check_balance(conn: sqlite3.Connection, prev: Optional[Dict[str, Any]], rows: List[Any], now_core: Dict[str, Dict[str, Any]],
                  max_seq: int) -> Tuple[Item, Dict[str, Any]]:
    it = Item("balance")
    roster = set(now_core)
    bal = {n: {"has_start": v["has_start"], "total": v["total"], "remaining": v["remaining"]} for n, v in now_core.items()}
    if prev is None:
        it.notes.append("第一次，建底（%d 人）" % len(bal))
        return it, bal
    pmax = int(prev["ledger"]["max_seq"])
    own_prev = own_total(rows, pmax)
    by_id = {r["id"]: r for r in rows}
    new = [r for r in rows if r["seq"] > pmax]
    voided_before = {r["target"] for r in rows if r["seq"] <= pmax and r["kind"] == "void" and r["target"]}
    change: Dict[str, int] = {}
    seen_targets = set()
    for r in new:
        if r["kind"] == "void":
            t = r["target"]
            if not t or t in seen_targets or t in voided_before or t not in by_id:
                continue
            seen_targets.add(t)
            tr = by_id[t]
            change[tr["student"]] = change.get(tr["student"], 0) - effect(tr)
        else:
            change[r["student"]] = change.get(r["student"], 0) + effect(r)
    ren = core.renamed_map(conn)
    pb = prev["balances"]
    nostart = []
    for n in sorted(set(pb) | roster):
        if n not in roster:
            if n in ren:
                it.notes.append("%s 改名成了 %s，接上" % (n, ren[n]))
            else:
                it.anomaly("balance:gone:" + n, "%s 上次有、这次名单里没了" % n)
            continue
        now = now_core[n]
        if not now["has_start"]:
            nostart.append(n)
            continue
        p = pb.get(n)
        prev_val = p["total"] if (p and p.get("has_start") and p.get("total") is not None) else own_prev.get(n, 0)
        expect = prev_val + change.get(n, 0)
        if now["total"] != expect:
            it.anomaly("balance:" + n, "%s 账面合计 %s，按流水该是 %s（上次 %s，新流水 %+d）"
                       % (n, now["total"], expect, prev_val, change.get(n, 0)))
    it.lines.append("比了 %d 人（账面合计 = 余额 + 待扣 + 续费时清掉的请假）；新流水动到 %d 人"
                    % (len(roster) - len(nostart), len([k for k, v in change.items() if v])))
    if nostart:
        it.lines.append("没起点，不比：%s" % "、".join(nostart))
    return it, bal


def check_rows(conn: sqlite3.Connection, rows: List[Any], start: int, dup_students: set, through: str,
               carried: Optional[List[str]] = None) -> Item:
    """start 以后的新流水逐条看。carried：以前报过、还没改对也没认的 rows: 键，连那几条一起重看一遍（撤销了就不再报）。"""
    it = Item("rows")
    since, carried = start, list(carried or [])
    old = [int(n) for k in carried for n in re.findall(r":(\d+)", k)]
    start = min([start] + [n - 1 for n in old])
    new = [r for r in rows if r["seq"] > start]
    names = {r["name"] for r in conn.execute("SELECT name FROM students")}
    ren = core.renamed_map(conn)
    by_id = {r["id"]: r for r in rows}
    voids_of: Dict[str, List[Any]] = {}
    for r in rows:
        if r["kind"] == "void" and r["target"]:
            voids_of.setdefault(r["target"], []).append(r)
    voided = set(voids_of)
    live_lessons: Dict[Tuple[str, str], List[Any]] = {}
    for r in rows:
        if r["kind"] in LESSON_KINDS and r["id"] not in voided:
            live_lessons.setdefault((r["student"], r["date"]), []).append(r)
    groups: Dict[str, List[str]] = {}
    dup_seen = set()
    for r in new:
        src = r["source"] or "（空）"
        line = "seq %d · %s · %s · %s %s%s%s" % (r["seq"], r["student"], core.WORD.get(r["kind"], r["kind"]),
                                                r["date"], r["time"] or "", " · delta %+d" % int(r["delta"]) if r["delta"] else "",
                                                " · 撤 %s" % r["target"] if r["kind"] == "void" else "")
        groups.setdefault(src, []).append(line)
        s = r["seq"]
        if r["student"] not in names and r["student"] not in ren:
            it.anomaly("rows:%d:student" % s, "seq %d 的学生「%s」不在名单里" % (s, r["student"]))
        try:
            dt.date.fromisoformat(r["date"])
            okd = bool(core.DATE_RE.match(r["date"]))
        except (TypeError, ValueError):
            okd = False
        if not okd:
            it.anomaly("rows:%d:date" % s, "seq %d 的日期「%s」不合法" % (s, r["date"]))
        else:
            made = bj_date_of(r["created_at"]) or through
            if r["kind"] in ("lesson", "noshow") and r["date"] > made and r["id"] not in voided:   # 提前请假是正常的
                it.anomaly("rows:%d:future" % s, "seq %d 记的是以后的日子（%s，记账那天 %s）" % (s, r["date"], made))
        if not (r["source"] or "").strip():
            it.anomaly("rows:%d:source" % s, "seq %d 没有来源" % s)
        if r["kind"] == "void":
            t = r["target"]
            if not t or t not in by_id:
                it.anomaly("rows:%d:target" % s, "seq %d 撤销指着的那条不在（%s）" % (s, t))
            elif len(voids_of.get(t, [])) > 1 and voids_of[t][-1]["seq"] == s:
                it.anomaly("rows:%d:void2" % s, "seq %d 把同一条（%s）撤了第 %d 次" % (s, t, len(voids_of[t])))
        elif r["kind"] in LESSON_KINDS and r["id"] not in voided:
            for o in live_lessons.get((r["student"], r["date"]), []):
                if o["seq"] == s or not same_lesson(r, o):
                    continue
                pair = tuple(sorted((s, o["seq"])))
                if pair in dup_seen:
                    continue
                dup_seen.add(pair)
                text = "%s %s 同一节记了两次（seq %d、%d）" % (r["student"], r["date"], pair[0], pair[1])
                if r["student"] in dup_students:
                    it.notes.append(text + "——理账已报，这里不重复算")
                else:
                    it.anomaly("rows:dup:%d:%d" % pair, text)
    if start < since:
        it.anoms = [(k, t) for k, t in it.anoms if k in carried or any(int(n) > since for n in re.findall(r":(\d+)", k))]
        new = [r for r in new if r["seq"] > since]
    it.lines.append("新流水 %d 条（seq %d 以后）" % (len(new), since))
    for src in sorted(groups):
        it.lines.append("来源 %s：%d 条" % (src, len(groups[src])))
        it.lines += ["  " + x for x in groups[src]]
    it.ok_text = "新流水 %d 条，都没问题" % len(new)
    return it


def check_reconcile(conn: sqlite3.Connection, k1: Dict[str, int]) -> Tuple[Item, set]:
    """没登记起点：认过的人（k1 = 用户 12-02 说故意没登记的，或卡上点过「故意没登记」）只提醒，再记几节课也不算新异常。"""
    import sheets
    it = Item("reconcile")
    r = sheets.reconcile_list(conn)
    dup = set()
    for x in r["items"]:
        n, why, b = x["student"], x["reason"], x["balance"]
        if why in ("撤销后没补记", "疑似同一节重复记账"):
            it.anomaly("reconcile:%s:%s" % (n, why), "%s %s（%s 节）" % (n, why, b))
            if why == "疑似同一节重复记账":
                dup.add(n)
        elif why == "没登记起点":
            if n in k1 or "reconcile:%s:没登记起点" % n in acked():
                it.notes.append("%s 没登记起点（你说过故意没登记；账上 %s 节）" % (n, b))
            else:
                it.anomaly("reconcile:%s:没登记起点" % n, "%s 没登记起点，算不出剩几节（账上 %s 节）" % (n, b), student=n)
        else:
            it.notes.append("%s 有起点真欠课 %s 节，该续费了" % (n, b))
    it.lines.append("理账 %d 人" % r["total"])
    return it, dup


def check_gaps(conn: sqlite3.Connection, today: str) -> Item:
    import reports
    it = Item("gaps")
    g = reports.gaps(conn, today=today)
    edge = day_add(today, -STALE_DAYS)
    per: Dict[str, List[Dict[str, Any]]] = {}
    for x in g["items"]:
        per.setdefault(x["student"], []).append(x)
    for n in sorted(per):
        xs = per[n]
        old = [x for x in xs if x["date"] <= edge]
        it.lines.append("%s：%d 节（%s）" % (n, len(xs), "、".join("%s %s" % (md(x["date"]), x["time"]) for x in xs)))
        for x in old:
            it.anomaly("gaps:%s:%s" % (n, x["date"]), "%s %s 那节没记：上了还是请假？" % (n, when(x["date"], x["time"])),
                       student=n, date=x["date"], time=x["time"], teacher=x.get("teacher"))
        if len(old) < len(xs):
            it.notes.append("%s 待补 %d 节（%d 天以内）" % (n, len(xs) - len(old), STALE_DAYS))
    it.lines.insert(0, "待补一共 %d 节 %d 人（核到 %s）；%s 和更早的算异常" % (g["total"], len(per), day_add(today, -1), edge))
    it.ok_text = "没有待补"
    return it


def _missing_scan(conn: sqlite3.Connection, today: str, start_mon: str) -> List[Dict[str, Any]]:
    """照 inbox.missing 的规矩（课表上有课、没请假、没暂停、没有素材 / 文字 / 归档、没点过处理过），「今天」和窗口由参数给；当天的不算。"""
    import inbox
    items = inbox._items(conn)
    w = inbox.Weeks(conn)
    mates = inbox.classmates(conn, w, items)
    for x in items:
        x["classmates"] = mates.get(x["id"], [])
    have = set()
    for x in items:
        for n in set(x.get("students") or []) | set(x.get("classmates") or []):
            have.add(x["date"][:10] + "|" + n)
    have |= set(inbox.current_archives(conn)) | set(inbox.texts_map(conn))
    done = inbox.missing_done(conn)
    leave = inbox.leave_set(conn)
    paused = {r["name"]: r["paused_since"] for r in conn.execute("SELECT name, paused_since FROM students WHERE paused_since IS NOT NULL")}
    out = []
    m = dt.date.fromisoformat(start_mon)
    end = dt.date.fromisoformat(today)
    while m <= end:
        try:
            entries = core.week_courses(conn, m.isoformat()) if w.has else []
        except Exception:  # noqa: BLE001
            entries = []
        for e in entries:
            d = e["date"]
            if d >= today:
                continue
            for n in e["students"]:
                if n in paused and d >= paused[n]:
                    continue
                if (n, d) in leave or d + "|" + n in have or d + "|" + n in done:
                    continue
                out.append({"student": n, "date": d, "time": e["start"] + "–" + e["end"], "teacher": e.get("teacher")})
        m += dt.timedelta(days=7)
    out.sort(key=lambda x: (x["date"], x["time"], x["student"]))
    return out


def page_window(today: str) -> str:
    d = dt.date.fromisoformat(today)
    return (d - dt.timedelta(days=d.weekday()) - dt.timedelta(days=7)).isoformat()


def check_missing(conn: sqlite3.Connection, today: str, prev: Optional[Dict[str, Any]]) -> Tuple[Item, str, List[str]]:
    it = Item("missing")
    page_from = page_window(today)
    covered = page_from                      # 连着核过的窗口起点：上一份底记的和这次页面的，取早的（Mac 关了几天也不漏）
    if prev and isinstance(prev.get("missing_from"), str) and core.DATE_RE.match(prev["missing_from"]):
        covered = min(covered, prev["missing_from"])
    remembered = [k for k in (prev or {}).get("missing_keys") or [] if isinstance(k, str) and k.count(":") >= 2]
    start = min([covered] + [k.split(":", 2)[2] for k in remembered if core.DATE_RE.match(k.split(":", 2)[2])])
    start_mon = (dt.date.fromisoformat(start) - dt.timedelta(days=dt.date.fromisoformat(start).weekday())).isoformat()
    found = _missing_scan(conn, today, start_mon)
    remembered_set = set(remembered)
    edge = day_add(today, -STALE_DAYS)
    keys: List[str] = []
    seen = set()
    for x in found:
        k = "missing:%s:%s" % (x["student"], x["date"])
        if k in seen:
            continue
        if x["date"] < covered and k not in remembered_set:
            continue
        seen.add(k)
        text = "%s %s 没写上课内容" % (x["student"], when(x["date"], x["time"]))
        if x["date"] <= edge:
            it.anomaly(k, text, student=x["student"], date=x["date"], time=x["time"], teacher=x["teacher"])
            keys.append(k)
        else:
            it.notes.append(text)
        it.lines.append(text + ("" if x["date"] >= page_from else "（课达 App 的今天页翻不到了，在收件台的对账卡上补）"))
    for k in sorted(remembered_set - seen):
        it.lines.append("%s %s 上次报过，这次不缺了（补了、处理过、请假、暂停，或课表上没这节了）" % tuple(k.split(":", 2)[1:]))
    it.lines.insert(0, "服务管理页的窗口从 %s 起；这次核 %s 到 %s（另加上次报过的再判一次）；%s 和更早的算异常"
                    % (page_from, covered, day_add(today, -1), edge))
    it.ok_text = "没有缺内容"
    return it, covered, keys


def check_backup(today: str) -> Item:
    it = Item("backup")
    d = backup_dir()
    days = {today.replace("-", ""), day_add(today, -1).replace("-", "")}
    names = sorted(p.name for p in d.iterdir() if core.BACKUP_RE.match(p.name)) if d.is_dir() else []
    mine = [n for n in names if core.BACKUP_RE.match(n).group(1) in days]
    it.lines.append("备份文件夹 %s：%d 份；最新 %s" % (d, len(names), names[-1] if names else "（没有）"))
    if not mine:
        it.anomaly("backup:none", "没有 %s 或 %s 的备份" % (day_add(today, -1), today))
        return it
    p = d / mine[-1]
    st = p.stat()
    if st.st_size == 0:
        it.anomaly("backup:empty", "最新那份 %s 是 0 字节" % p.name)
        return it
    if stat.S_IMODE(st.st_mode) != 0o600:
        it.anomaly("backup:mode", "最新那份 %s 权限是 %o，不是 600" % (p.name, stat.S_IMODE(st.st_mode)))
    try:
        c = sqlite3.connect("file:%s?mode=ro&immutable=1" % p, uri=True)
        try:
            ok = c.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            c.close()
    except sqlite3.Error as e:
        ok = "打不开（%s）" % e
    if ok != "ok":
        it.anomaly("backup:bad", "最新那份 %s 体检没过（%s）" % (p.name, ok))
    it.lines.append("核的是 %s：%d 字节、权限 %o、体检 %s" % (p.name, st.st_size, stat.S_IMODE(st.st_mode), ok))
    it.ok_text = "%s 在、600、体检 ok" % p.name
    return it


# ---------------------------------------------------------------- 报告

def render(date: str, items: Dict[str, Item], generated: str, head_notes: List[str], date_given: bool) -> str:
    anoms = [(k, t) for i in ORDER for k, t in items[i].anoms]
    notes = sum(len(items[i].notes) for i in ORDER)
    out = ["# 新课达对账 %s（核到 %s）：异常 %d · 提醒 %d" % (md(date), md(day_add(date, -1)), len(anoms), notes), "",
           "生成：%s（北京）" % generated, ""]
    out += ["> " + x for x in head_notes] + ([""] if head_notes else [])
    out.append("## 异常（%d）" % len(anoms))
    out += ["- %s" % t for _, t in anoms] or ["- 没有"]
    out.append("")
    order = sorted(ORDER, key=lambda k: {"异常": 0, "没法核": 1, "提醒": 2, "ok": 3}[items[k].state])
    for n, k in enumerate(order, 1):
        it = items[k]
        out.append("## %d. %s — %s" % (n, TITLES[k], it.state))
        out.append("")
        out.append(it.what())
        out.append("")
        if it.anoms:
            out += ["- 异常：%s" % t for _, t in it.anoms]
        if it.notes:
            out += ["- 提醒：%s" % t for t in it.notes]
        if it.lines:
            out += ["", "```"] + it.lines + ["```"]
        out.append("")
    out.append("说明：「异常」记进收件台；「提醒」只在这里。过了 %d 天还没补的待补、缺内容算异常（audit.py 的 STALE_DAYS）。" % STALE_DAYS)
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 收件台

def _posted() -> Dict[str, Any]:
    try:
        v = json.loads((audit_dir() / "posted.json").read_text(encoding="utf-8"))
        if isinstance(v, dict) and isinstance(v.get("keys"), list):
            return v
    except (OSError, ValueError):
        pass
    return {"date": None, "keys": []}


def send_inbox(text: str, cid: str) -> None:
    """记一件进本机收件台。同一个 cid 收件台只记一次。连不上、回的不是 200 → OSError。"""
    req = urllib.request.Request(inbox_url(), json.dumps({"text": text, "cid": cid, "source": SOURCE_ID,
                                                             "said": bj_now().isoformat(timespec="seconds")}, ensure_ascii=False).encode("utf-8"),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        if r.status != 200:
            raise OSError("收件台回 %d" % r.status)


def post(date: str, items: List[Dict[str, Any]], report: Path) -> Dict[str, Any]:
    """只报新冒出来的：报过、还开着的不再报；只是少了也不报。光是缺上课内容的，MISSING_EVERY 天合成一次。
    开头写「对账」：收件台的课务节点照领取清单领走，出一张能当场处理的卡（卡上现读 open，处理过的自己消失）。
    source（来源标识）不变：收件台拿它把没处理完的几次并成一件。"""
    p = _posted()
    was = set(p.get("keys") or [])
    here = [x["key"] for x in items]
    told = [k for k in here if k in was]
    last = p.get("missing_at") or (p.get("date") if any(k.startswith("missing:") for k in was) else None)
    new = [x for x in items if x["key"] not in was]
    due = not last or (dt.date.fromisoformat(date) - dt.date.fromisoformat(last)).days >= MISSING_EVERY
    if new and all(x["kind"] == "missing" for x in new) and not due:
        new, held = [], len(new)
    else:
        held = 0
    if not new:
        if told != p.get("keys"):
            write_atomic(audit_dir() / "posted.json", json.dumps(dict(p, keys=told, missing_at=last), ensure_ascii=False))
        return {"posted": "same" if here else None, **({"held": held} if held else {})}
    if not report.is_file():
        return {"posted": None, "post_error": "报告没写成，不报"}
    cid = "lessons-audit-%s-%s" % (date, hashlib.sha256("\n".join(x["key"] for x in new).encode()).hexdigest()[:12])
    lines = ["对账 %s：新的 %d 处" % (md(date), len(new)) + ("，以前的还有 %d 处" % len(told) if told else "")]
    lines += ["- " + x["text"] for x in new[:10]] + (["- …还有 %d 处" % (len(new) - 10)] if len(new) > 10 else [])
    try:
        send_inbox("\n".join(lines), cid)
    except (OSError, urllib.error.URLError, ValueError) as e:
        return {"posted": None, "post_error": "收件台没收下（%s）" % (getattr(e, "reason", None) or e)}
    if any(x["kind"] == "missing" for x in new):
        last = date
    try:
        write_atomic(audit_dir() / "posted.json", json.dumps({"date": date, "keys": here, "cid": cid, "missing_at": last}, ensure_ascii=False))
    except OSError as e:
        return {"posted": cid, "post_error": "posted.json 没写成（%s）" % e}
    return {"posted": cid}


# ---------------------------------------------------------------- 留 90 份

def prune(keep_names: set) -> List[str]:
    d = audit_dir()
    names = list_bases(d)
    extra = names[:-KEEP] if len(names) > KEEP else []
    fails = []
    for n in extra:
        if n in keep_names:
            continue
        r = subprocess.run([core._trash_bin(), str(d / (n + ".json"))], capture_output=True, text=True)
        if r.returncode != 0:
            fails.append(n)
    return fails


# ---------------------------------------------------------------- 主流程

def run_audit(a: argparse.Namespace) -> Dict[str, Any]:
    import filelock as fcntl
    if a.dry and a.no_post:
        raise bad("--dry 和 --no-post 只能给一个")
    if a.if_due and a.date:
        raise bad("--if-due 和 --date 只能给一个")
    now = bj_now()
    today = now.date().isoformat()
    date = today
    if a.date:
        try:
            date = core.check_date(a.date, "--date")
            dt.date.fromisoformat(date)
        except (LessonsError, ValueError):
            raise bad("--date 要是 YYYY-MM-DD 的合法日子")
        if date > today:
            raise bad("--date 不能晚于北京今天（%s）" % today)
    core.db_path()                                    # 测试模式指真账本 → 4
    if core.testing() and not a.dry and not a.no_post:
        inbox_url()                                   # 测试模式指真收件台 → 4
    ad = audit_dir()
    if a.if_due:
        if now.strftime("%H:%M:%S") < DAY_START + ":00":
            return {"skipped": "还没到点", "date": date, "why": "北京 %s 以前不跑" % DAY_START}
        if (ad / (date + ".json")).exists():
            return {"skipped": "今天对过了", "date": date}
    bases = list_bases(ad)
    if a.date and bases and date < bases[-1] and not a.dry:
        raise bad("--date %s 早于已有最新的底（%s），只许 --dry" % (date, bases[-1]))
    lockf = None
    if not a.dry:
        try:
            mkdir_private(lock_file().parent)
            lockf = open(lock_file(), "a+")
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if lockf:
                lockf.close()
            return {"skipped": "在跑", "date": date}
        except OSError as e:
            raise LessonsError(EXIT_ERR, "对账的锁拿不到（%s）" % e)
    try:
        if a.if_due and (ad / (date + ".json")).exists():
            return {"skipped": "今天对过了", "date": date}
        return _run(a, date, now, ad, write=not a.dry)
    finally:
        if lockf:
            lockf.close()


def _run(a: argparse.Namespace, date: str, now: dt.datetime, ad: Path, write: bool) -> Dict[str, Any]:
    conn = ro_connect()
    try:
        prev, broken, none_at_all, prev_name = load_prev(ad, date)
        rows = ledger_all(conn)
        max_seq = max((r["seq"] for r in rows), default=0)
        head: List[str] = []
        if prev is not None and prev_name == date:
            head.append("同一天重跑：和今天 %s 的底比" % str(prev.get("generated") or "")[11:16])
        items: Dict[str, Item] = {}
        items["health"] = check_health(conn)
        it_led, led_base = check_ledger(conn, prev, max_seq, none_at_all)
        if broken:
            it_led.anomaly("base:bad", "底读不通：%s%s" % ("、".join(n + ".json" for n in broken),
                                                       "，和前一份 %s 比" % prev_name if prev else "，一份都读不通，没重建底（要人看）"))
        items["ledger"] = it_led
        now_core = core_totals(conn)
        items["balance"], bal = check_balance(conn, prev, rows, now_core, max_seq)
        k1: Dict[str, int] = {}
        if prev is not None and isinstance(prev.get("k1"), dict):
            k1 = {k: int(v) for k, v in prev["k1"].items()}
        elif prev is None:
            try:
                kj = json.loads(known_file().read_text(encoding="utf-8"))
                k1 = {x["student"]: int(x["old"]) for x in kj.get("items", []) if x.get("id") == "K1" and x.get("field") == "balance"}
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                k1 = {}
        items["reconcile"], dup_students = check_reconcile(conn, k1)
        start = int(prev["ledger"]["max_seq"]) if prev is not None else max_seq
        known = acked()
        carried = {k: v for k, v in ((prev or {}).get("sticky") or {}).items()
                   if not (k in known and known[k]["date"] >= v["since"])}       # 以前报过、还没认的
        items["rows"] = check_rows(conn, rows, start, dup_students, day_add(date, -1), [k for k in carried if k.startswith("rows:")])
        for k, v in carried.items():                                          # 改对了也看不出来的几样：带着，等你认
            if k.startswith(("base:", "ledger:", "balance:")):
                box = items["balance" if k.startswith("balance:") else "ledger"]
                if k not in [x for x, _ in box.anoms]:
                    box.anomaly(k, v["text"])
        items["gaps"] = check_gaps(conn, date)
        items["missing"], miss_from, miss_keys = check_missing(conn, date, prev)
        items["backup"] = check_backup(date)
        if prev is None and none_at_all:
            head.append("第一次对账：建底（余额、流水只加两项从下次起比）")
    finally:
        conn.close()
    for i in ORDER:      # 认过的：今天（或以后）认的、话也没变的，不再算异常
        mine = [(k, t) for k, t in items[i].anoms if k in known and known[k]["text"] == t
                and known[k]["date"] >= (carried.get(k) or {}).get("since", date if k.startswith(STICKY) else "")]
        items[i].anoms = [x for x in items[i].anoms if x not in mine]
        items[i].notes += ["%s（你认过了）" % t for _, t in mine]
    opened = [dict(items[i].info.get(k) or {}, key=k, text=t, kind=k.split(":")[0] if i != "reconcile" else
                   "nostart" if k.endswith(":没登记起点") else "reconcile") for i in ORDER for k, t in items[i].anoms]
    keys = sorted(x["key"] for x in opened)
    notes_n = sum(len(items[i].notes) for i in ORDER)
    generated = now.strftime("%Y-%m-%d %H:%M:%S")
    text = render(date, items, generated, head, bool(a.date))
    res: Dict[str, Any] = {"date": date, "through": day_add(date, -1), "anomalies": len(keys), "notes": notes_n,
                           "items": [{"key": k, "state": items[k].state, "what": items[k].what()} for k in ORDER],
                           "open": opened, "report": None, "posted": None, "_text": text}
    if not write:
        return res
    cd = check_dir()
    mkdir_private(cd)
    rp = cd / (date + ".md")
    write_atomic(rp, text)
    res["report"] = str(rp)
    all_broken = bool(broken) and prev is None
    if not all_broken:
        mkdir_private(ad)
        base = {"date": date, "generated": generated, "ledger": led_base, "balances": bal, "anomalies": keys,
                "missing_from": miss_from, "missing_keys": miss_keys, "k1": k1,
                "sticky": {x["key"]: {"text": x["text"], "since": (carried.get(x["key"]) or {}).get("since", date)}
                           for x in opened if x["key"].startswith(STICKY)}}
        write_atomic(ad / (date + ".json"), json.dumps(base, ensure_ascii=False, indent=1, sort_keys=True))
    if not a.no_post:
        res.update(post(date, opened, rp))
    keep = {date} | ({prev["date"]} if prev else set())
    pd = _posted().get("date")
    if pd:
        keep.add(pd)
    fails = prune(keep)
    if fails:
        res["prune_error"] = "这几份底没挪进废纸篓：" + "、".join(fails)
    return res


def t_audit(r: Dict[str, Any]) -> str:
    if r.get("skipped"):
        return "没跑：%s" % r["skipped"]
    lines = r["_text"].splitlines()
    head = lines[0].lstrip("# ")
    out = [head]
    for it in r["items"]:
        if it["state"] != "ok":
            out.append("  %s %s：%s" % (TITLES[it["key"]], it["state"], it["what"]))
    if r.get("report"):
        out.append("报告：%s" % r["report"])
    if r.get("posted") not in (None, "same"):
        out.append("收件台：记了一件（%s）" % r["posted"])
    elif r.get("posted") == "same":
        out.append("收件台：没有新的，没报" + ("（缺上课内容攒着 %d 处，%d 天合成一次）" % (r["held"], MISSING_EVERY) if r.get("held") else ""))
    if r.get("post_error"):
        out.append("收件台没收下：%s" % r["post_error"])
    return "\n".join(out)

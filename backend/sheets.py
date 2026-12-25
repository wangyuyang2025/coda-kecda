from __future__ import annotations

# 新课达 F12（12-02）：签课表、纸质课表、理账、证据库。行为照老课达 签课表.py / 纸质课表.py / 理账.py，中文原句照搬；
# 账写进新课达 ledger（只追加），原件按 sha256 存进 <数据>/evidence/（0444，只加不删），登记表只追加。
# 说明见 ../API.md「签课表、纸质课表、理账、证据（F12）」。

import base64
import datetime as dt
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
import zlib
from html import escape as _esc
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import core
from core import LessonsError, bad

HEX64 = re.compile(r"^[0-9a-f]{64}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{10}$")
SIGN_NAME_RE = re.compile(r"^[0-9a-f]{32}\.png$")
SIGN_INK, LEAVE_INK = .003, .025
KINDS = ("sheet_scan", "sign_crop", "leave_crop", "paper", "sheet_template")
EXT_CT = {"pdf": "application/pdf", "jpg": "image/jpeg", "png": "image/png", "heic": "image/heic",
          "json": "application/json"}
SCAN_SUFFIX = (".pdf", ".jpg", ".jpeg", ".png", ".heic")
PAPER_SUFFIX = (".jpg", ".jpeg", ".png", ".heic", ".pdf")
SAFE_NAME = re.compile(r'^[^\\/:*?"<>|\x00-\x1f]{1,160}$')
BLANK = "未检测到明确笔迹"
DAYS = core.DAYS

# ---------------------------------------------------------------- 表

F12_SCHEMA = [
    "CREATE TABLE IF NOT EXISTS evidence(sha256 TEXT PRIMARY KEY, kind TEXT NOT NULL, ext TEXT NOT NULL, size INTEGER NOT NULL,"
    " original_name TEXT, added_at TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS evidence_names(id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, kind TEXT NOT NULL,"
    " name TEXT NOT NULL, info TEXT, at TEXT NOT NULL, source TEXT, UNIQUE(kind, name))",
    "CREATE TABLE IF NOT EXISTS evidence_links(id INTEGER PRIMARY KEY AUTOINCREMENT, tx_id TEXT NOT NULL, sha256 TEXT NOT NULL,"
    " role TEXT NOT NULL, sheet_id TEXT, page INTEGER, row_id TEXT, info TEXT, at TEXT NOT NULL, source TEXT,"
    " UNIQUE(tx_id, sha256, role))",
    "CREATE TABLE IF NOT EXISTS sheet_reviews(review_id TEXT PRIMARY KEY, sheet_id TEXT NOT NULL, week TEXT, source_file TEXT,"
    " page INTEGER, scan_sha TEXT, data TEXT NOT NULL, created_at TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS sheet_review_state(review_id TEXT PRIMARY KEY, state TEXT NOT NULL, acked TEXT NOT NULL DEFAULT '[]',"
    " names TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS sheet_review_events(id INTEGER PRIMARY KEY AUTOINCREMENT, review_id TEXT NOT NULL, action TEXT NOT NULL,"
    " detail TEXT, at TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS sheet_checks(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, data TEXT NOT NULL, source TEXT)",
    "CREATE TABLE IF NOT EXISTS paper_items(name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, state TEXT NOT NULL, student TEXT,"
    " date TEXT, remaining INTEGER, result TEXT, updated_at TEXT NOT NULL, seq INTEGER NOT NULL DEFAULT 0)",
    "CREATE TABLE IF NOT EXISTS paper_events(id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, action TEXT NOT NULL,"
    " detail TEXT, at TEXT NOT NULL, source TEXT)",
]
APPEND_ONLY = ("evidence", "evidence_names", "evidence_links", "sheet_reviews", "sheet_review_events", "sheet_checks", "paper_events")
for _t in APPEND_ONLY:
    F12_SCHEMA.append(f"CREATE TRIGGER IF NOT EXISTS {_t}_no_update BEFORE UPDATE ON {_t} BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END")
    F12_SCHEMA.append(f"CREATE TRIGGER IF NOT EXISTS {_t}_no_delete BEFORE DELETE ON {_t} BEGIN SELECT RAISE(ABORT, '{_t} is append-only'); END")
for _t in ("sheet_review_state", "paper_items"):
    F12_SCHEMA.append(f"CREATE TRIGGER IF NOT EXISTS {_t}_no_delete BEFORE DELETE ON {_t} BEGIN SELECT RAISE(ABORT, '{_t} rows stay'); END")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """只在写命令、evidence import、serve 起来时调。"""
    if all(core.has_table(conn, t) for t in ("evidence", "evidence_names", "evidence_links", "sheet_reviews",
                                             "sheet_review_state", "sheet_review_events", "sheet_checks",
                                             "paper_items", "paper_events")):
        return
    for sql in F12_SCHEMA:
        conn.execute(sql)


def has_schema(conn: sqlite3.Connection) -> bool:
    return core.has_table(conn, "evidence") and core.has_table(conn, "evidence_links")


def now() -> str:
    return core.now_iso()


def src() -> str:
    return core.current_source()


def tx_write(conn: sqlite3.Connection, fn, *a, **kw):
    """写的公共外壳：F6 / F7 的表 + F12 的表，BEGIN IMMEDIATE，出错整体回滚。"""
    core.ensure_f6_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        core.ensure_f7_schema(conn)
        ensure_schema(conn)
        r = fn(conn, *a, **kw)
        conn.execute("COMMIT")
        return r
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# ---------------------------------------------------------------- 证据库：文件

def ev_dir() -> Path:
    return core.data_dir() / "evidence"


def ev_path(sha: str, ext: str) -> Path:
    if not HEX64.match(sha) or not re.fullmatch(r"[a-z0-9]{1,5}", ext):
        raise bad("证据编号不对")
    return ev_dir() / sha[:2] / f"{sha}.{ext}"


def sha_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def sha_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def put_file(raw: bytes, ext: str) -> str:
    """原件落盘：路径只由 sha256 算；先写同目录临时文件、fsync、rename；已在且 sha 对就不写。返回 sha256。"""
    sha = sha_bytes(raw)
    p = ev_path(sha, ext)
    if p.is_file() and not p.is_symlink():
        try:
            if sha_file(p) == sha:
                return sha
        except OSError:
            pass
    for d in (ev_dir(), p.parent):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(p.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o444)
        if p.exists():
            os.chmod(p, 0o644)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return sha


def sniff(raw: bytes) -> Optional[str]:
    """认内容：pdf / jpg / png / heic；认不出 → None。"""
    if raw[:5] == b"%PDF-":
        return "pdf"
    if raw[:3] == b"\xff\xd8\xff":
        return "jpg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if raw[4:8] == b"ftyp" and raw[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1", b"heim", b"heis"):
        return "heic"
    return None


def ext_of_name(name: str) -> str:
    s = Path(name).suffix.lower().lstrip(".")
    return "jpg" if s == "jpeg" else s


def register(conn: sqlite3.Connection, sha: str, kind: str, ext: str, size: int, name: Optional[str],
             info: Any = None, source: Optional[str] = None, orig: Optional[str] = None) -> None:
    """登记（在事务里调）：evidence 一份内容一行（original_name 只当文字存）；evidence_names 每个 (kind, name) 一行。"""
    if conn.execute("SELECT 1 FROM evidence WHERE sha256=?", (sha,)).fetchone() is None:
        conn.execute("INSERT INTO evidence(sha256,kind,ext,size,original_name,added_at,source) VALUES(?,?,?,?,?,?,?)",
                     (sha, kind, ext, size, orig if orig is not None else name, now(), source or src()))
    if name is not None:
        row = conn.execute("SELECT sha256 FROM evidence_names WHERE kind=? AND name=?", (kind, name)).fetchone()
        if row is None:
            conn.execute("INSERT INTO evidence_names(sha256,kind,name,info,at,source) VALUES(?,?,?,?,?,?)",
                         (sha, kind, name, json.dumps(info, ensure_ascii=False) if info is not None else None, now(), source or src()))


def link(conn: sqlite3.Connection, tx: str, sha: str, role: str, sheet: Optional[str] = None, page: Optional[int] = None,
         row: Optional[str] = None, info: Any = None, source: Optional[str] = None) -> bool:
    if conn.execute("SELECT 1 FROM evidence_links WHERE tx_id=? AND sha256=? AND role=?", (tx, sha, role)).fetchone():
        return False
    conn.execute("INSERT INTO evidence_links(tx_id,sha256,role,sheet_id,page,row_id,info,at,source) VALUES(?,?,?,?,?,?,?,?,?)",
                 (tx, sha, role, sheet, page, row, json.dumps(info, ensure_ascii=False) if info is not None else None,
                  now(), source or src()))
    return True


def ev_row(conn: sqlite3.Connection, sha: str) -> Optional[sqlite3.Row]:
    if not has_schema(conn):
        return None
    return conn.execute("SELECT * FROM evidence WHERE sha256=?", (sha,)).fetchone()


def check_file(row: Any) -> Tuple[Optional[Path], Optional[str]]:
    """(路径, 问题)。问题：「原件不见了」「原件对不上」。"""
    p = ev_path(row["sha256"], row["ext"])
    if not p.is_file() or p.is_symlink():
        return None, "原件不见了"
    try:
        if sha_file(p) != row["sha256"]:
            return None, "原件对不上"
    except OSError:
        return None, "原件不见了"
    return p, None


def read_ev(conn: sqlite3.Connection, sha: str) -> Tuple[bytes, str]:
    """原件字节和 Content-Type。没登记 → 404；文件没了 / 对不上 → 404 / 409（LessonsError 码 404 / 409 由服务翻）。"""
    if not isinstance(sha, str) or not HEX64.match(sha):
        raise bad("证据编号要是 64 位小写十六进制")
    r = ev_row(conn, sha)
    if r is None:
        raise LessonsError(44, "证据库里没有这份原件")
    p, why = check_file(r)
    if why:
        raise LessonsError(44 if why == "原件不见了" else 49, why)
    return p.read_bytes(), EXT_CT.get(r["ext"], "application/octet-stream")


def name_sha(conn: sqlite3.Connection, kind: str, name: str) -> Optional[str]:
    if not has_schema(conn):
        return None
    r = conn.execute("SELECT sha256 FROM evidence_names WHERE kind=? AND name=?", (kind, name)).fetchone()
    return r["sha256"] if r else None


# ---------------------------------------------------------------- 证据：查一节课

def raw_of(r: Any) -> Dict[str, Any]:
    try:
        v = json.loads(r["raw"]) if r["raw"] else {}
        return v if isinstance(v, dict) else {}
    except (ValueError, TypeError):
        return {}


def origin_chain(conn: sqlite3.Connection, tid: str) -> Tuple[List[str], Optional[str]]:
    """顺着 raw.moved_from 找原条：[本条, 上一条, …]，和问题（「找不到原条」）。有环、断了都不死循环。"""
    chain, seen = [tid], {tid}
    cur = conn.execute("SELECT * FROM ledger WHERE id=?", (tid,)).fetchone()
    while cur is not None:
        mf = raw_of(cur).get("moved_from")
        if not mf:
            return chain, None
        if mf in seen or len(chain) > 50:
            return chain, "找不到原条（改名链有环）"
        chain.append(mf)
        seen.add(mf)
        cur = conn.execute("SELECT * FROM ledger WHERE id=?", (mf,)).fetchone()
        if cur is None:
            return chain, "找不到原条（%s 不在账本里）" % mf
    return chain, None


def week_of(sheet: Optional[str], conn: sqlite3.Connection) -> Optional[str]:
    if not sheet:
        return None
    sha = name_sha(conn, "sheet_template", sheet)
    if not sha:
        return None
    try:
        raw, _ = read_ev(conn, sha)
        return json.loads(raw).get("week")
    except Exception:  # noqa: BLE001
        return None


def none_reason(r: Any) -> str:
    rid, kind, raw = str(r["id"]), r["kind"], raw_of(r)
    if rid.startswith("sign-"):
        if raw.get("sheet"):
            return "签课表入账的，但证据库里没有它的纸（老课达自己缺，见导入对照表）"
        via = raw.get("via") or ("手机" if "手机" in (r["note"] or "") else "Mac")
        return "%s 记上课，没有纸" % via
    if rid.startswith("paper-"):
        return "老课表起点，但证据库里没有那张照片（见导入对照表）"
    if rid.startswith("pkg-"):
        return "课包按周扣的，没有纸"
    if rid.startswith(("restart-", "restore-", "redo-")):
        return "改起点 / 理账记的，没有纸"
    if kind == "payment":
        return "缴费，没有纸"
    if kind == "void":
        return "撤销记录，没有纸"
    s = str(r["source"] or "")
    if s == "import" or s.startswith("import"):
        return "老课达里记的（%s），没有纸" % ((r["note"] or "").strip() or "没写备注")
    if s.startswith("desktop:"):
        return "今天页 / 课程页 / 课时管理页记的，没有纸"
    if s.startswith("phone:"):
        return "手机记的，没有纸"
    return "命令行记的，没有纸"


def evidence_show(conn: sqlite3.Connection, tid: Any) -> Dict[str, Any]:
    if not isinstance(tid, str) or not tid.strip():
        raise bad("没有这条流水")
    tid = tid.strip()
    r = conn.execute("SELECT * FROM ledger WHERE id=?", (tid,)).fetchone()
    if r is None:
        raise bad("没有这条流水：%s" % tid)
    chain, chain_err = origin_chain(conn, tid)
    items: List[Dict[str, Any]] = []
    paper = None
    if has_schema(conn):
        for t in chain:
            for L in conn.execute("SELECT * FROM evidence_links WHERE tx_id=? ORDER BY id", (t,)):
                e = ev_row(conn, L["sha256"])
                it: Dict[str, Any] = {"kind": e["kind"] if e else None, "role": L["role"], "sha256": L["sha256"], "path": None,
                                      "original_name": e["original_name"] if e else None, "sheet_id": L["sheet_id"],
                                      "page": L["page"], "row_id": L["row_id"], "week": week_of(L["sheet_id"], conn), "via": t}
                if e is None:
                    it["problem"] = "证据库里没有这份原件"
                else:
                    p, why = check_file(e)
                    it["path"] = str(p) if p else None
                    if why:
                        it["problem"] = why
                if L["info"]:
                    try:
                        inf = json.loads(L["info"])
                        if L["role"] == "paper" and isinstance(inf, dict):
                            paper = {"date": inf.get("date"), "remaining": inf.get("remaining")}
                        it["info"] = inf
                    except ValueError:
                        pass
                items.append(it)
    voided = core.is_voided(conn, tid)
    out = {"tx": tid, "student": r["student"], "date": r["date"], "time": r["time"], "kind": r["kind"],
           "source_tx": chain[-1] if len(chain) > 1 else None, "voided": voided, "items": items, "paper": paper,
           "none_reason": None}
    if voided:
        out["voided_note"] = "已撤销"
    if chain_err:
        out["chain_problem"] = chain_err
    if not items:
        orig = conn.execute("SELECT * FROM ledger WHERE id=?", (chain[-1],)).fetchone() or r
        out["none_reason"] = none_reason(orig) if not chain_err else chain_err
    return out


def evidence_list(conn: sqlite3.Connection, student: Any, since: Optional[str] = None) -> Dict[str, Any]:
    if not isinstance(student, str) or not student.strip():
        raise bad("请写学生名字")
    student = student.strip()
    if since:
        core.check_date(since, "从哪天起")
    rows = conn.execute("SELECT * FROM ledger WHERE student=? AND kind IN ('lesson','leave','noshow','opening')"
                        + (" AND date>=?" if since else "") + " ORDER BY date, sort_ts, seq",
                        (student, since) if since else (student,)).fetchall()
    items = []
    for r in rows:
        s = evidence_show(conn, r["id"])
        kinds = sorted({i["kind"] for i in s["items"] if i["kind"]})
        it = {"tx": r["id"], "date": r["date"], "time": r["time"], "kind": r["kind"], "voided": s["voided"],
              "has_evidence": bool(s["items"]), "kinds": kinds, "paper": s["paper"], "none_reason": s["none_reason"]}
        if r["kind"] == "opening" and r["id"].startswith("paper-") and s["voided"]:
            it["note"] = "起点已换"
        items.append(it)
    extra = []
    if has_schema(conn):    # 挂在这人名下、没挂流水的老课表照片（比如被换掉的那张起点）
        linked = {it["sha256"] for r in rows for it in evidence_show(conn, r["id"])["items"]}
        for p in conn.execute("SELECT * FROM paper_items WHERE student=? ORDER BY date, name", (student,)):
            if p["sha256"] not in linked:
                extra.append({"name": p["name"], "sha256": p["sha256"], "date": p["date"], "remaining": p["remaining"],
                              "state": p["state"], "note": "照片在，没挂流水（%s）" % (p["result"] or "只存档")})
    return {"student": student, "items": items, "unlinked_paper": extra}


def evidence_file(conn: sqlite3.Connection, sha: Any) -> Dict[str, Any]:
    if not isinstance(sha, str) or not HEX64.match(sha):
        raise bad("证据编号要是 64 位小写十六进制")
    r = ev_row(conn, sha)
    if r is None:
        raise LessonsError(44, "证据库里没有这份原件")
    p, why = check_file(r)
    if why:
        raise LessonsError(44 if why == "原件不见了" else 49, why)
    return {"sha256": sha, "path": str(p), "kind": r["kind"], "ext": r["ext"], "size": r["size"], "original_name": r["original_name"],
            "content_type": EXT_CT.get(r["ext"], "application/octet-stream")}


def evidence_verify(conn: sqlite3.Connection) -> Dict[str, Any]:
    """只读体检：逐个重算 sha256；登记了没文件、文件对不上（算错）；有文件没登记（无主，只列）。"""
    missing, mismatch, orphans, ok = [], [], [], 0
    known = set()
    if has_schema(conn):
        for r in conn.execute("SELECT * FROM evidence ORDER BY sha256"):
            p = ev_path(r["sha256"], r["ext"])
            known.add(str(p))
            _, why = check_file(r)
            if why == "原件不见了":
                missing.append({"sha256": r["sha256"], "kind": r["kind"], "original_name": r["original_name"]})
            elif why:
                mismatch.append({"sha256": r["sha256"], "kind": r["kind"], "original_name": r["original_name"]})
            else:
                ok += 1
        bad_links = [dict(x) for x in conn.execute(
            "SELECT l.tx_id, l.sha256, l.role FROM evidence_links l LEFT JOIN evidence e ON e.sha256=l.sha256 WHERE e.sha256 IS NULL")]
    else:
        bad_links = []
    d = ev_dir()
    if d.is_dir():
        for p in sorted(d.rglob("*")):
            if p.is_file() and str(p) not in known:
                orphans.append(str(p.relative_to(d)))
    return {"ok": ok, "missing": missing, "mismatch": mismatch, "orphans": orphans, "bad_links": bad_links,
            "problems": len(missing) + len(mismatch) + len(bad_links), "tables": has_schema(conn)}


def sign_names(conn: sqlite3.Connection) -> Dict[str, str]:
    """流水号 → 课时单要画的签字图文件名（证据库里那张；改过名的顺着 moved_from）。没有证据表 → 空。"""
    if not has_schema(conn):
        return {}
    by_sha = {}
    for r in conn.execute("SELECT sha256, name FROM evidence_names WHERE kind='sign_crop' ORDER BY id"):
        by_sha.setdefault(r["sha256"], r["name"])
    direct: Dict[str, str] = {}
    for r in conn.execute("SELECT tx_id, sha256 FROM evidence_links WHERE role='sign' ORDER BY id"):
        if r["sha256"] in by_sha:
            direct.setdefault(r["tx_id"], by_sha[r["sha256"]])
    if not direct:
        return {}
    moved: Dict[str, str] = {}
    for r in conn.execute("SELECT id, raw FROM ledger WHERE raw LIKE '%\"moved_from\"%'"):
        mf = raw_of(r).get("moved_from")
        if isinstance(mf, str):
            moved[r["id"]] = mf
    out = dict(direct)
    for t in moved:
        cur, seen = t, {t}
        while cur in moved and cur not in direct:
            cur = moved[cur]
            if cur in seen:
                break
            seen.add(cur)
        if cur in direct:
            out[t] = direct[cur]
    return out


# ---------------------------------------------------------------- 签课表：生成（照老课达 签课表.entries_for_week / layout / cells / generate）

def _fixed_order(conn: sqlite3.Connection, mon: str) -> List[Dict[str, Any]]:
    """那一周用的固定课表（没删的），按老课达 基础排课.json 的先后（rowid = 导入时的先后）。"""
    rows = core.fixed_rows_for_week(conn, mon)
    order = {r["id"]: i for i, r in enumerate(conn.execute("SELECT id FROM courses ORDER BY rowid"))}
    return sorted([r for r in rows if not r["removed"]], key=lambda r: order.get(r["id"], 1 << 30))


def entries_for_week(conn: sqlite3.Connection, week: Any) -> Tuple[str, List[Dict[str, Any]]]:
    """这一周实际要上的课（新课达那一周的固定课表 + 这一周的改动），班课一人一行；行编号、顺序同老课达。"""
    if week in (None, ""):
        week = core.bj_today()
    if not isinstance(week, str):
        raise bad("日期要写 YYYY-MM-DD")
    mon = core.monday_of(week.strip())
    base = _fixed_order(conn, mon)
    changes = [dict(c) for c in conn.execute("SELECT * FROM week_changes WHERE week=? ORDER BY rowid", (mon,))]
    gone = {c["course"] for c in changes if c["type"] == "cancel"}
    moved = {c["course"]: c for c in changes if c["type"] == "move"}
    eff = []
    for r in base:
        if r["id"] in gone:
            continue
        x = {"id": r["id"], "studentNames": json.loads(r["students"] or "[]"), "day": r["day"], "start": r["start"], "end": r["end"],
             "teacher": r["teacher"], "units": r["units"], "dual": core.load_dual(r["dual"])}
        if r["id"] in moved:
            m = moved[r["id"]]
            x.update(day=m["day"] or r["day"], start=m["start"] or r["start"], end=m["end"] or r["end"])
        eff.append(x)
    for c in changes:
        if c["type"] == "add":
            eff.append({"id": c["id"], "studentNames": json.loads(c["students"] or "[]"), "day": c["day"], "start": c["start"],
                        "end": c["end"], "teacher": c["teacher"], "units": c["units"] if c["units"] is not None else 1,
                        "dual": core.load_dual(c.get("dual"))})
    eff.sort(key=lambda r: (DAYS.index(r["day"]) if r["day"] in DAYS else 0, r["start"]))
    monday = dt.date.fromisoformat(mon)
    out = []
    for r in eff:
        date = monday + dt.timedelta(days=DAYS.index(r["day"]) if r["day"] in DAYS else 0)
        for n in r["studentNames"]:
            out.append({"id": hashlib.sha1((r["id"] + "|" + n + "|" + str(date)).encode()).hexdigest()[:12], "course": r["id"],
                        "date": str(date), "day": r["day"], "time": r["start"] + "–" + r["end"], "name": n,
                        "units": r["units"] if r["units"] is not None else 1, "teacher": r["teacher"], "dual": r["dual"]})
    return mon, out


def layout(week: str, entries: List[Dict[str, Any]], token: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """签课表版式（老课达原样）：按日期分两栏，每行 时间｜学生｜签字｜请假框；1240×1754 页面坐标。"""
    items: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []

    def T(x, y, t, size):
        items.append({"t": "text", "x": x, "y": y, "s": t, "size": size})

    def R(x, y, w, h):
        items.append({"t": "rect", "x": x, "y": y, "w": w, "h": h})
    order: List[str] = []
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for e in entries:
        if e["date"] not in groups:
            order.append(e["date"])
        groups.setdefault(e["date"], []).append(e)
    columns: List[List[str]] = [[], []]
    weights = [0.0, 0.0]
    for d in sorted(order, key=lambda d: (-len(groups[d]), order.index(d))):
        c = 0 if weights[0] <= weights[1] else 1
        columns[c].append(d)
        weights[c] += len(groups[d]) + 1.4
    rh = min(64, min((1510 - 65 * len(col)) / max(1, sum(len(groups[d]) for d in col)) for col in columns))
    if rh < 38:
        raise bad("本周人数过多，签字空间不足，请分批生成")
    T(465, 80, "每周上课签到表", 28)
    T(410, 108, week + " 起 · 请假请勾选方框", 17)
    T(55, 106, "编号 " + token, 13)
    T(1035, 106, "v0.1", 13)
    for ci, col in enumerate(columns):
        x = 55 + ci * 578
        y = 145.0
        for d in sorted(col):
            day = sorted(groups[d], key=lambda e: (e["time"], e["id"]))
            T(x + 4, y + 24, d[5:] + " " + day[0]["day"], 22)
            y += 33
            bounds = [x, x + 135, x + 245, x + 497, x + 540]
            for j, label in enumerate(["时间", "学生", "签字", "请假"]):
                T(bounds[j] + 4, y + 20, label, 17)
            R(x, y, 540, 28)
            y += 28
            for e in day:
                R(x, y, 540, rh)
                for bx in bounds[1:-1]:
                    items.append({"t": "line", "x1": bx, "y1": y, "x2": bx, "y2": y + rh})
                T(x + 4, y + rh / 2 + 6, e["time"], 17)
                T(x + 139, y + rh / 2 + 6, e["name"], min(21, 100 / max(1, len(e["name"]))))
                box = [x + 507, y + rh / 2 - 10, 20, 20]
                R(*box)
                rows.append({"entry": e, "sign": [x + 249, y + 4, 244, rh - 8], "leave": box})
                y += rh
            y += 4
    T(55, 1694, "签字表示已上课；请假勾选方框。空白待确认。请保留四角黑色定位标记。", 16)
    return items, rows


def cells(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for r in rows:
        s, l, i = r["sign"], r["leave"], r["entry"]["id"]
        out += [{"id": i + "/sign", "rect": [s[0] + 2, s[1] + 2, s[2] - 4, s[3] - 4], "image": True, "frame": [s[0] - 4, s[1] - 4, s[2] + 8, s[3] + 8]},
                {"id": i + "/leave", "rect": [l[0] + 4, l[1] + 4, l[2] - 8, l[3] - 8], "frame": l, "follow": i + "/sign"},
                {"id": i + "/leaveview", "rect": [l[0] - 3, l[1] - 3, l[2] + 6, l[3] + 6], "image": True, "follow": i + "/leave"}]
    return out


def template(conn: sqlite3.Connection, token: Any) -> Dict[str, Any]:
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise bad("表单编号不对")
    sha = name_sha(conn, "sheet_template", token)
    if not sha:
        raise LessonsError(44, "找不到这张签课表")
    raw, _ = read_ev(conn, sha)
    m = json.loads(raw.decode("utf-8"))
    if "cells" not in m or m["cells"] != cells(m["rows"]):
        m["cells"] = cells(m["rows"])
    return m


def generate(conn: sqlite3.Connection, week: Any) -> Dict[str, Any]:
    wk, entries = entries_for_week(conn, week)
    if not entries:
        raise bad("这一周没有课")
    if len(entries) > 64:
        raise bad("签课表最多 64 行；请减少本次打印的课程")
    if len({e["id"] for e in entries}) != len(entries):
        raise bad("课程编号重复，请核对排课")
    token = hashlib.sha256(json.dumps({"version": "0.1", "week": wk, "entries": entries}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:10]
    items, rows = layout(wk, entries, token)
    fname = "签课表_%s_%s.pdf" % (wk, token)
    manifest = {"version": "0.1", "template": "签课表", "week": wk, "entries": entries, "id": token, "filename": fname, "width": 1240,
                "height": 1754, "rows": rows, "cells": cells(rows), "items": items, "title": "每周上课签到表 " + wk}
    raw = json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
    old = name_sha(conn, "sheet_template", token)
    if old is None:
        sha = put_file(raw, "json")

        def go(c):
            register(c, sha, "sheet_template", "json", len(raw), token, {"week": wk, "rows": len(entries)})
        tx_write(conn, go)
    return {"id": token, "filename": fname, "rows": len(entries)}


MARKERS = [(34, 34, 24), (1206, 34, 18), (1206, 1720, 21), (34, 1720, 15)]


def print_html(conn: sqlite3.Connection, token: Any, lang: str = "zh") -> str:
    """签课表打印页（老课达 print_html 原样）。"""
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise bad("表单编号不对")
    if not name_sha(conn, "sheet_template", token):
        raise LessonsError(44, "找不到这张签课表")
    m = template(conn, token)
    items = m.get("items") or layout(m["week"], m["entries"], token)[0]
    out = []
    for x, y, s in MARKERS:
        out.append('<rect x="%g" y="%g" width="%g" height="%g"/>' % (x - s / 2, y - s / 2, s, s))
    raw = [0xa6, 0x5c] + list(bytes.fromhex(token))
    raw.append((zlib.crc32(bytes(raw)) & 0xffffffff) & 0xff)
    bits = [(b >> i) & 1 for b in raw for i in range(7, -1, -1)]
    for i, b in enumerate(bits):
        if b:
            out.append('<rect x="%g" y="26" width="6" height="20"/>' % (428 + i * 6))
    for it in items:
        t = it.get("t")
        if t == "text":
            out.append('<text x="%g" y="%g" font-size="%g">%s</text>' % (it["x"], it["y"], it.get("size") or 18, _esc(str(it.get("s", "")))))
        elif t == "rect":
            out.append('<rect x="%g" y="%g" width="%g" height="%g"%s/>' % (it["x"], it["y"], it["w"], it["h"], "" if it.get("fill") else ' fill="none" stroke="#000" stroke-width="1"'))
        elif t == "line":
            out.append('<line x1="%g" y1="%g" x2="%g" y2="%g" stroke="#000" stroke-width="1"/>' % (it["x1"], it["y1"], it["x2"], it["y2"]))
    title = _esc(m.get("title") or ("每周上课签到表 " + m.get("week", "")))
    return (('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>%s</title><script>window.CODA_NO_LANG_TOGGLE=1;window.CODA_LANG="@@LANG@@"</script><script src="/assets/i18n.js"></script><style>'
             '@page{size:A4 portrait;margin:0}html,body{margin:0;padding:0;background:#fff}'
             'svg{display:block;width:210mm;height:297mm}svg text{font-family:"PingFang SC","Hiragino Sans GB","Microsoft YaHei","Noto Sans CJK SC","Noto Sans SC",sans-serif;fill:#000}'
             '.tip{font:15px -apple-system,"Microsoft YaHei",sans-serif;padding:12px 16px;background:#fff7e0;border-bottom:1px solid #f0d58a;display:flex;gap:12px;align-items:center}'
             '.tip button{font:inherit;padding:6px 16px;border-radius:8px;border:0;background:#223047;color:#fff;cursor:pointer}'
             '@media print{.tip{display:none}}</style></head><body>'
             '<div class="tip"><span>打印设置：纸张 <b>A4</b>，缩放 <b>实际大小 / 100%%</b>，边距 <b>无</b>。四个角的黑块要完整打出来。</span><button onclick="print()">打印</button></div>'
             '<svg viewBox="0 0 1240 1754" xmlns="http://www.w3.org/2000/svg">%s</svg>'
             '<script>addEventListener("load",()=>setTimeout(()=>print(),400))</script></body></html>') % (title, "".join(out))).replace("@@LANG@@", "en" if lang == "en" else "zh")


def layout_cells(conn: sqlite3.Connection, token: Any) -> Dict[str, Any]:
    if not isinstance(token, str) or not TOKEN_RE.match(token):
        raise bad("表单编号不对")
    if not name_sha(conn, "sheet_template", token):
        raise LessonsError(44, "找不到这张表（编号 %s）的版式快照，请确认是本系统打印的表单" % token)
    return {"cells": template(conn, token)["cells"]}


def printed(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not has_schema(conn):
        return []
    out = []
    rows = []
    for r in conn.execute("SELECT * FROM evidence_names WHERE kind='sheet_template'"):
        try:
            at = (json.loads(r["info"]) if r["info"] else {}).get("made") or r["at"]
        except (ValueError, AttributeError):
            at = r["at"]
        rows.append((at, r["id"], r))
    rows.sort(key=lambda x: (core.utc_key(x[0]), x[1]), reverse=True)
    for at, _, r in rows[:40]:
        try:
            m = template(conn, r["name"])
        except Exception:  # noqa: BLE001
            continue
        try:
            made = dt.datetime.fromisoformat(at).astimezone().strftime("%m/%d %H:%M")
        except ValueError:
            made = ""
        t = str(m.get("title", ""))
        out.append({"id": r["name"], "filename": m.get("filename", ""), "week": m.get("week", ""),
                    "title": t if not t.startswith("每周上课签到表") else "", "rows": len(m.get("rows", [])), "made": made})
    return out


# ---------------------------------------------------------------- 签课表：扫描、判定（照老课达 unreliable / misaligned_message / judge）

def unreliable(rows: List[Dict[str, Any]], shift: Dict[str, Tuple[float, float]]) -> set:
    bad_ = set()
    cols: List[List[Dict[str, Any]]] = []
    for r in rows:
        if cols and abs(cols[-1][-1]["sign"][0] - r["sign"][0]) < 50:
            cols[-1].append(r)
        else:
            cols.append([r])

    def med(v):
        return sorted(v)[len(v) // 2]
    for col in cols:
        edge = set()
        for r in col:
            s = r["sign"]
            dx, dy = shift.get(r["entry"]["id"], (0, 0))
            h = s[3] + 8
            if abs(dy) >= min(24, max(3, int(0.4 * h))) or abs(dx) >= min(24, max(3, int(0.4 * (s[2] + 8)))):
                edge.add(r["entry"]["id"])
        bad_ |= edge
        for k, r in enumerate(col):
            i = r["entry"]["id"]
            h = r["sign"][3] + 8
            dx, dy = shift.get(i, (0, 0))
            near = [shift.get(x["entry"]["id"], (0, 0)) for j, x in enumerate(col) if j != k and abs(j - k) <= 3 and x["entry"]["id"] not in edge]
            if len(near) >= 2 and (abs(dx - med([n[0] for n in near])) > 0.25 * h or abs(dy - med([n[1] for n in near])) > 0.25 * h):
                bad_.add(i)
    return bad_


def misaligned_message(rows: List[Dict[str, Any]], bad_: set) -> str:
    hit = [(i + 1, r["entry"]) for i, r in enumerate(rows) if r["entry"]["id"] in bad_]
    show = "、".join("第 %d 行（%s %s %s）" % (i, e["name"], e["date"][5:].replace("-", "/"), e["time"]) for i, e in hit[:5])
    more = " 等 %d 行" % len(hit) if len(hit) > 5 else ""
    return "%s%s 没对准，这张没有入账。重拍：把纸放平压住卷边，手机正对纸面（不要斜着拍），四个角的黑块都拍进去、不被手挡住，光线均匀没有阴影；还不行就用扫描仪。" % (show, more)


def judge_rows(m: Dict[str, Any], out_cells: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """老课达 judge 的判定部分：每行 status / reason / image / leaveImage / signatureInk / leaveInk。"""
    got = {c["id"]: c for c in out_cells}
    rows = []
    bad_ = unreliable(m["rows"], {c["id"][:-5]: tuple(c.get("shift", (0, 0))) for c in out_cells if c["id"].endswith("/sign")})
    if len(bad_) > 0.3 * len(m["rows"]):
        raise bad(misaligned_message(m["rows"], bad_))
    for r in m["rows"]:
        i = r["entry"]["id"]
        sign, leave = got.get(i + "/sign", {}), got.get(i + "/leave", {})
        has, checked = sign.get("ink", 0) > SIGN_INK, leave.get("ink", 0) > LEAVE_INK
        status = "待确认" if has == checked else ("请假" if checked else "上课")
        reason = "签字和请假均有笔迹，请核对" if has and checked else (BLANK if not has and not checked else ("请核对签字" if has else "请核对请假勾选"))
        if i in bad_:
            status, reason = "待确认", "这一行没完全对准（纸不平或拍斜了），请看图核对"
        rows.append({"entry": r["entry"], "status": status, "reason": reason, "image": sign.get("image", ""),
                     "leaveImage": got.get(i + "/leaveview", {}).get("image", ""), "signatureInk": sign.get("ink", 0),
                     "leaveInk": leave.get("ink", 0)})
    return rows


def _num(v: Any, lo: float, hi: float) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and lo <= v <= hi


def check_result(m: Dict[str, Any], result: Any) -> List[Dict[str, Any]]:
    """浏览器量好的格子：格子要是这张表的，ink 0…1，shift 两个有限数（±200），截图是 PNG data URI。"""
    if not isinstance(result, dict) or not isinstance(result.get("cells"), list):
        raise bad("识别结果不完整，请重新导入")
    want = {c["id"] for c in m["cells"]}
    seen = set()
    for c in result["cells"]:
        if not isinstance(c, dict) or not isinstance(c.get("id"), str) or c["id"] not in want or c["id"] in seen:
            raise bad("识别结果和这张表的格子对不上，请重新导入")
        seen.add(c["id"])
        if "ink" in c and not _num(c["ink"], 0, 1):
            raise bad("识别结果里的笔迹数不对，请重新导入")
        if "shift" in c:
            s = c["shift"]
            if not isinstance(s, (list, tuple)) or len(s) != 2 or not all(_num(x, -200, 200) for x in s):
                raise bad("识别结果里的位移不对，请重新导入")
        if c.get("image") not in (None, ""):
            im = c["image"]
            if not isinstance(im, str) or not im.startswith("data:image/png;base64,"):
                raise bad("识别结果里的截图不对，请重新导入")
            try:
                rawim = base64.b64decode(im.split(",", 1)[1], validate=True)
            except Exception:  # noqa: BLE001
                raise bad("识别结果里的截图不对，请重新导入")
            if rawim[:8] != b"\x89PNG\r\n\x1a\n":
                raise bad("识别结果里的截图不对，请重新导入")
    sign_n = sum(1 for c in result["cells"] if c["id"].endswith("/sign"))
    if sign_n != len(m["rows"]):
        raise bad("识别结果和这张表的格子对不上，请重新导入")
    return result["cells"]


def decode_png(uri: str) -> Optional[bytes]:
    if not isinstance(uri, str) or not uri.startswith("data:image/png;base64,"):
        return None
    return base64.b64decode(uri.split(",", 1)[1])


def png_uri(conn: sqlite3.Connection, sha: Optional[str]) -> str:
    if not sha:
        return ""
    try:
        raw, _ = read_ev(conn, sha)
    except LessonsError:
        return ""
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def scan_file_name(name: str, stamp: str) -> str:
    n = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(name or ""))[:120] or "扫描件"
    return stamp + "_" + n


def stash(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """先把照片原件存进证据库（sheet_scan），回文件名；同一个文件识别过就直接给结果。认内容不认扩展名。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", str(d.get("filename", "")))[:120] or "扫描件"
    if Path(name).suffix.lower() not in SCAN_SUFFIX:
        raise bad("请上传 PDF、JPG、PNG 或 HEIC 格式的扫描件")
    try:
        raw = base64.b64decode(str(d.get("data", "")), validate=True)
    except Exception:  # noqa: BLE001
        raise bad("文件没有传完整，请重试")
    if not 1000 < len(raw) <= 30 * 1024 * 1024:
        raise bad("文件太小或超过 30MB")
    kind = sniff(raw)
    if kind is None or kind != ext_of_name(name):
        raise bad("文件内容和扩展名对不上（认不出是 PDF、JPG、PNG 还是 HEIC），没有保存")
    sha = sha_bytes(raw)
    rid = sha_bytes(raw + b"#page0")
    have = conn.execute("SELECT name FROM evidence_names WHERE kind='sheet_scan' AND sha256=? ORDER BY id LIMIT 1", (sha,)).fetchone() if has_schema(conn) else None
    if have is not None and ev_row(conn, sha) is not None and check_file(ev_row(conn, sha))[1] is None:
        fname = have["name"]
    else:
        put_file(raw, kind)
        fname = have["name"] if have is not None else scan_file_name(name, dt.datetime.now().strftime("%Y%m%d_%H%M%S"))

        def go(c):
            nm = fname
            n = 1
            while c.execute("SELECT 1 FROM evidence_names WHERE kind='sheet_scan' AND name=? AND sha256<>?", (nm, sha)).fetchone():
                stem, suf = os.path.splitext(fname)
                nm = "%s_%d%s" % (stem, n, suf)
                n += 1
            register(c, sha, "sheet_scan", kind, len(raw), nm, {"filename": name})
            return nm
        fname = tx_write(conn, go)
    cached = None
    st = review_state(conn, rid)
    if st is not None and st["state"] == "pending":
        cached = review_view(conn, rid)
    return {"file": fname, "cached": cached}


def scan_sha(conn: sqlite3.Connection, name: Any) -> Tuple[str, Any]:
    if not isinstance(name, str) or not name or name != Path(name).name or name.startswith(".") or "\x00" in name:
        raise LessonsError(44, "找不到这张照片")
    sha = name_sha(conn, "sheet_scan", name)
    if not sha:
        raise LessonsError(44, "找不到这张照片")
    r = ev_row(conn, sha)
    if r is None:
        raise LessonsError(44, "找不到这张照片")
    return sha, r


def scanfile(conn: sqlite3.Connection, name: Any) -> Tuple[bytes, str]:
    """给浏览器读的照片：HEIC 用 /usr/bin/sips 在临时目录转 JPG（限时），原件不动。"""
    sha, r = scan_sha(conn, name)
    raw, ct = read_ev(conn, sha)
    if r["ext"] != "heic":
        return raw, ct
    if not Path("/usr/bin/sips").exists():
        raise bad("这台电脑打不开 HEIC 照片：请在手机上把照片存成 JPG（或截图）再导入")
    with tempfile.TemporaryDirectory(prefix="f12-heic-") as td:
        a, b = Path(td) / "in.heic", Path(td) / "out.jpg"
        a.write_bytes(raw)
        try:
            subprocess.run(["/usr/bin/sips", "-s", "format", "jpeg", str(a), "--out", str(b)], capture_output=True, timeout=60)
        except subprocess.TimeoutExpired:
            raise bad("HEIC 照片转换太久没完成，请改用 JPG")
        if not b.is_file():
            raise bad("HEIC 照片转换失败，请改用 JPG")
        return b.read_bytes(), "image/jpeg"


def review_state(conn: sqlite3.Connection, rid: str) -> Optional[sqlite3.Row]:
    if not core.has_table(conn, "sheet_review_state"):
        return None
    return conn.execute("SELECT * FROM sheet_review_state WHERE review_id=?", (rid,)).fetchone()


def review_event(conn: sqlite3.Connection, rid: str, action: str, detail: Any = None) -> None:
    conn.execute("INSERT INTO sheet_review_events(review_id,action,detail,at,source) VALUES(?,?,?,?,?)",
                 (rid, action, json.dumps(detail, ensure_ascii=False) if detail is not None else None, now(), src()))


def set_state(conn: sqlite3.Connection, rid: str, **kw: Any) -> None:
    cur = review_state(conn, rid)
    if cur is None:
        conn.execute("INSERT INTO sheet_review_state(review_id,state,acked,names,updated_at,seq) VALUES(?,?,?,?,?,1)",
                     (rid, kw.get("state", "pending"), json.dumps(kw.get("acked", []), ensure_ascii=False),
                      json.dumps(kw.get("names", {}), ensure_ascii=False), now()))
        return
    vals = {"state": cur["state"], "acked": cur["acked"], "names": cur["names"]}
    for k, v in kw.items():
        vals[k] = v if k == "state" else json.dumps(v, ensure_ascii=False)
    conn.execute("UPDATE sheet_review_state SET state=?, acked=?, names=?, updated_at=?, seq=seq+1 WHERE review_id=?",
                 (vals["state"], vals["acked"], vals["names"], now(), rid))


def scanned(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """浏览器量好的结果：{file, page, result:{token, cells:[{id, ink, shift, image}]}} → 判定、存待核对（新课达库里），回核对用的数据。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    name = d.get("file")
    try:
        sha, _ = scan_sha(conn, name if isinstance(name, str) else "")
    except LessonsError:
        raise bad("找不到这张照片，请重新导入")
    page = d.get("page") or 0
    if isinstance(page, bool) or not isinstance(page, int) or not 0 <= page <= 500:
        raise bad("页码不对")
    out = d.get("result") or {}
    if not isinstance(out, dict) or not TOKEN_RE.match(str(out.get("token", ""))) or not isinstance(out.get("cells"), list):
        raise bad("识别结果不完整，请重新导入")
    raw, _ = read_ev(conn, sha)
    rid = sha_bytes(raw + ("#page%d" % page).encode())
    st = review_state(conn, rid)
    if st is not None:
        if st["state"] != "pending":     # 归档过、改成老课表过的同一张再导：放回待核对（留历史）
            def back(c):
                set_state(c, rid, state="pending")
                review_event(c, rid, "reimport", {"from": st["state"]})
            tx_write(conn, back)
        return {"sheets": [review_view(conn, rid)], "skipped": [], "pages": 1}
    if not name_sha(conn, "sheet_template", out["token"]):
        raise bad("找不到这张表（编号 %s）的版式快照，请确认是本系统打印的表单" % out["token"])
    m = template(conn, out["token"])
    cl = check_result(m, out)
    rows = judge_rows(m, cl)
    # 截图进证据库（文件先写；登记和识别结果一个事务）
    crops = []
    for r in rows:
        for k, kind in (("image", "sign_crop"), ("leaveImage", "leave_crop")):
            b = decode_png(r.get(k, ""))
            if b:
                s = put_file(b, "png")
                crops.append((s, kind, len(b)))
                r[k + "Sha"] = s
            r.pop(k, None)
    review = {"reviewId": rid, "sheetId": out["token"], "week": m["week"], "sourceFile": name, "page": page, "rows": rows}

    def go(c):
        if c.execute("SELECT 1 FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone():
            return
        for s, kind, size in crops:
            register(c, s, kind, "png", size, s[:32] + ".png")
        c.execute("INSERT INTO sheet_reviews(review_id,sheet_id,week,source_file,page,scan_sha,data,created_at,source) VALUES(?,?,?,?,?,?,?,?,?)",
                  (rid, out["token"], m["week"], name, page, sha, json.dumps(review, ensure_ascii=False), now(), src()))
        set_state(c, rid, state="pending")
        review_event(c, rid, "scanned", {"file": name, "page": page})
        keep_evidence(c, rid)
    tx_write(conn, go)
    return {"sheets": [review_view(conn, rid)], "skipped": [], "pages": 1}


def keep_evidence(conn: sqlite3.Connection, rid: str) -> None:
    """对得上的行（别的路已经记了上课）：签字图挂到那条流水上（role sign），课时单照样能看到签字。账本不动。"""
    v = review_view(conn, rid, images=False)
    rv = conn.execute("SELECT * FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone()
    for r in v["rows"]:
        if r.get("match") == "一致" and r.get("txId") and r["status"] == "上课" and r.get("imageSha") and not str(r["txId"]).startswith("sign-"):
            if not conn.execute("SELECT 1 FROM evidence_links WHERE tx_id=? AND role='sign'", (r["txId"],)).fetchone():
                link(conn, r["txId"], r["imageSha"], "sign", v["sheetId"], v["page"], r["entry"]["id"])
                link(conn, r["txId"], rv["scan_sha"], "scan", v["sheetId"], v["page"], r["entry"]["id"])


def live_dicts(conn: sqlite3.Connection) -> Tuple[Dict[str, List[Any]], Dict[str, Any]]:
    """每人没撤的流水；流水号（去掉 -againN）→ 没撤的那条（签课表入账认原编号）。"""
    rows = core.ledger_rows(conn)
    voided = core.voided_ids(rows)
    by: Dict[str, List[Any]] = {}
    done: Dict[str, Any] = {}
    for r in rows:
        if r["kind"] == "void" or r["id"] in voided:
            continue
        by.setdefault(r["student"], []).append(r)
        done[re.sub(r"-again\d+$", "", r["id"])] = r
    return by, done


def cancelled_keys(conn: sqlite3.Connection, week: str) -> set:
    mon = core.monday_of(week)
    base = {r["id"]: r for r in core.fixed_rows_for_week(conn, mon)}
    out = set()
    for x in core.cancelled_courses(conn, mon):
        r = base.get(x["course"])
        if r and r["day"] in DAYS:
            out.add((x["course"], str(dt.date.fromisoformat(mon) + dt.timedelta(days=DAYS.index(r["day"])))))
    return out


def reconcile_row(conn: sqlite3.Connection, r: Dict[str, Any], live: List[Any], acked: set) -> Dict[str, Any]:
    """老课达 reconcile：只比对、不写账。"""
    e = r["entry"]
    t = core.find_same(live, e["date"], e["time"].replace("–", "-")) if live else None
    st = r["status"]
    kind = t["kind"] if t else None
    if st == "停课":
        match, ask = "停课", False
    elif r["booked"]:
        if not t or str(t["id"]).startswith("sign-"):
            match, ask = "一致", False
        elif st == "上课":
            match, ask = ("一致", False) if kind == "lesson" else ("对不上", True)
        elif st == "请假":
            match, ask = ("一致", False) if kind == "leave" else ("对不上", True)
        elif r.get("reason", "").startswith(BLANK):
            match, ask = ("对不上", True) if kind == "lesson" else ("一致", False)
        else:
            match, ask = "一致", False
    elif st == "上课" and core.in_package(conn, e["name"], e["date"]):
        match, ask = "课包", False
    elif st in ("上课", "请假"):
        match, ask = "纸有账无", True
    elif r.get("reason") == BLANK:
        match, ask = "都没有", False
    else:
        match, ask = "没认清", True
    out = dict(r, match=match, ask=ask and e["id"] not in acked, acked=e["id"] in acked)
    if t:
        out["ledgerKind"] = kind
        out["txId"] = t["id"]
    return out


def review_view(conn: sqlite3.Connection, rid: str, images: bool = True, by: Any = None) -> Dict[str, Any]:
    """给页面看的识别结果（老课达 review_view）：每行加 booked / 停课 / unknown / match / ask。"""
    rv = conn.execute("SELECT * FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone() if core.has_table(conn, "sheet_reviews") else None
    if rv is None:
        raise bad("找不到这次识别结果")
    review = json.loads(rv["data"])
    st = review_state(conn, rid)
    acked = set(json.loads(st["acked"])) if st else set()
    names = json.loads(st["names"]) if st else {}
    ren = core.renamed_map(conn)
    roster = {x["name"] for x in conn.execute("SELECT name FROM students")}
    if by is None:
        by, done = live_dicts(conn)
    else:
        by, done = by
    off = cancelled_keys(conn, review["week"]) if review.get("week") else set()
    rows = []
    for r0 in review["rows"]:
        r = dict(r0)
        e = dict(r["entry"])
        n = names.get(e["name"], e["name"])
        if n not in roster and n in ren:
            e["renamedFrom"] = n
            n = ren[n]
        e["name"] = n
        r["entry"] = e
        live = by.get(n, [])
        covered = bool(live) and bool(core.find_same(live, e["date"], e["time"].replace("–", "-")) or core.start_covers(live, e["date"]))
        booked = ("sign-" + e["id"]) in done or covered
        r["booked"] = booked
        if (e.get("course"), e["date"]) in off and not booked:
            r["status"], r["reason"] = "停课", "这节课在临时安排里停了"
        if n not in roster and not booked:
            r["unknown"] = True
        r = reconcile_row(conn, r, live, acked)
        if images:
            r["image"] = png_uri(conn, r.get("imageSha"))
            r["leaveImage"] = png_uri(conn, r.get("leaveImageSha"))
        rows.append(r)
    out = {k: v for k, v in review.items() if k != "rows"}
    out.update(rows=rows, booked=sum(1 for r in rows if r["booked"]), ask=sum(1 for r in rows if r.get("ask")),
               acked=sorted(acked), state=st["state"] if st else None)
    return out


def sheets_list(conn: sqlite3.Connection) -> Dict[str, Any]:
    """还有没入账行的扫描件（最新的在前）+ 已生成的签课表。"""
    out = []
    if core.has_table(conn, "sheet_review_state"):
        cache = live_dicts(conn)
        for s in conn.execute("SELECT s.review_id FROM sheet_review_state s JOIN sheet_reviews r ON r.review_id=s.review_id "
                              "WHERE s.state='pending' ORDER BY r.created_at DESC, r.rowid DESC"):
            try:
                v = review_view(conn, s["review_id"], images=False, by=cache)
            except Exception:  # noqa: BLE001
                continue
            if v["ask"]:
                out.append({"reviewId": v["reviewId"], "week": v["week"], "sourceFile": v["sourceFile"], "rows": len(v["rows"]), "left": v["ask"]})
    return {"pending": out, "printed": printed(conn)}


def need_review(conn: sqlite3.Connection, rid: Any, pending: bool = True) -> str:
    if not isinstance(rid, str) or not HEX64.match(rid):
        raise bad("核对记录无效")
    st = review_state(conn, rid)
    if st is None:
        raise bad("找不到这次识别结果")
    if pending and st["state"] != "pending":
        raise bad({"archived": "这张签课表已经归档了，不再入账；要入账请重新导入这张照片",
                   "topaper": "这张已经改成老课表了"}.get(st["state"], "找不到这次识别结果"))
    return rid


def get_review(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    rid = need_review(conn, (d or {}).get("reviewId") if isinstance(d, dict) else None, pending=False)
    return review_view(conn, rid)


def acknowledge(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    d = d if isinstance(d, dict) else {}
    rid = need_review(conn, d.get("reviewId"))
    row = str(d.get("row") or "")

    def go(c):
        rv = json.loads(c.execute("SELECT data FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone()["data"])
        if not any(x["entry"]["id"] == row for x in rv["rows"]):
            raise bad("这一行不在这张签课表上")
        acked = set(json.loads(review_state(c, rid)["acked"]))
        if row in acked:
            return
        set_state(c, rid, acked=sorted(acked | {row}))
        review_event(c, rid, "ack", {"row": row})
    tx_write(conn, go)
    return review_view(conn, rid)


def rename_row(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """签课表上的名字不在名单里 → 换成选的学生（所有待核对的签课表一起换）。"""
    d = d if isinstance(d, dict) else {}
    rid = need_review(conn, d.get("reviewId"), pending=False)
    a = str(d.get("from") or "").strip()
    b = str(d.get("to") or "").strip()
    roster = {x["name"] for x in conn.execute("SELECT name FROM students")}
    if not a or a in roster:
        raise bad("%s 在名单里，不用换" % a)
    if b not in roster:
        raise bad("请选名单里的学生")

    def go(c):
        n = 0
        for s in c.execute("SELECT review_id, names FROM sheet_review_state WHERE state='pending'").fetchall():
            rv = json.loads(c.execute("SELECT data FROM sheet_reviews WHERE review_id=?", (s["review_id"],)).fetchone()["data"])
            names = json.loads(s["names"])
            hit = [r for r in rv["rows"] if names.get(r["entry"]["name"], r["entry"]["name"]) == a]
            if not hit:
                continue
            for k in list(names):
                if names[k] == a:
                    names[k] = b
            for r in hit:
                names.setdefault(r["entry"]["name"], b)
                names[r["entry"]["name"]] = b
            set_state(c, s["review_id"], names=names)
            review_event(c, s["review_id"], "rename", {"from": a, "to": b, "rows": len(hit)})
            n += len(hit)
        return n
    n = tx_write(conn, go)
    return dict(review_view(conn, rid), renamed=n)


def archive_sheet(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    rid = need_review(conn, (d or {}).get("reviewId") if isinstance(d, dict) else None)

    def go(c):
        set_state(c, rid, state="archived")
        review_event(c, rid, "archive")
    tx_write(conn, go)
    return {"pending": sheets_list(conn)}


def paper_name(conn: sqlite3.Connection, name: str) -> str:
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", Path(str(name)).name)[:120] or "照片.jpg"
    nm = dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + base
    n = 1
    while conn.execute("SELECT 1 FROM paper_items WHERE name=?", (nm,)).fetchone():
        p = Path(nm)
        nm = p.stem + "_%d" % n + p.suffix
        n += 1
    return nm


def to_paper(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    rid = need_review(conn, (d or {}).get("reviewId") if isinstance(d, dict) else None)
    rv = review_view(conn, rid, images=False)
    if rv.get("booked"):
        raise bad("这张已经入账了 %d 行，不能改成老课表；要改先在课时管理的流水里撤销" % rv["booked"])
    row = conn.execute("SELECT * FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone()
    e = ev_row(conn, row["scan_sha"])
    if e is None or check_file(e)[1]:
        raise bad("找不到原来的照片")
    if e["ext"] == "pdf":
        raise bad("PDF 扫描件不能放进纸质课表（那里只收照片）")
    src_name = str(rv.get("sourceFile", ""))
    short = src_name.split("_", 2)[-1] if src_name[:8].isdigit() else src_name

    def go(c):
        nm = paper_name(c, short)
        c.execute("INSERT INTO paper_items(name,sha256,state,student,date,remaining,result,updated_at,seq) VALUES(?,?,?,?,?,?,?,?,1)",
                  (nm, row["scan_sha"], "pending", None, None, None, None, now()))
        c.execute("INSERT INTO paper_events(name,action,detail,at,source) VALUES(?,?,?,?,?)",
                  (nm, "topaper", json.dumps({"review": rid}, ensure_ascii=False), now(), src()))
        register(c, row["scan_sha"], "paper", e["ext"], e["size"], None)
        set_state(c, rid, state="topaper")
        review_event(c, rid, "topaper", {"paper": nm})
        return nm
    nm = tx_write(conn, go)
    return {"file": nm, "pending": sheets_list(conn)}


def keep_check(conn: sqlite3.Connection, review: Dict[str, Any], decisions: Dict[str, Any], wrong: Dict[str, Any]) -> None:
    """老课达 keep_check：机器认的 / 老师定的 / 认错，一格一行（图在证据库）。在事务里调。"""
    at = now()
    for r in review["rows"]:
        e = r["entry"]
        final = decisions.get(e["id"])
        if r["booked"] or r["status"] == "停课" or (final in (None, "待确认") and not wrong.get(e["id"])):
            continue
        x = {"at": at, "sheet": review["sheetId"], "week": review["week"], "source": review.get("sourceFile"), "page": review.get("page"),
             "row": e["id"], "name": e["name"], "date": e["date"], "machine": r["status"], "reason": r.get("reason", ""),
             "final": final, "wrong": bool(wrong.get(e["id"])), "image": r.get("imageSha") or "", "leaveImage": r.get("leaveImageSha") or ""}
        conn.execute("INSERT INTO sheet_checks(at,data,source) VALUES(?,?,?)", (at, json.dumps(x, ensure_ascii=False), src()))


def commit(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """把核对过的行写进新课达账本：上课扣 1 或 2 课时，请假不扣，待确认不动；同一行再交一次跳过。一个事务。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    rid = need_review(conn, d.get("reviewId"))
    decisions = d.get("decisions")
    if not isinstance(decisions, dict):
        raise bad("核对结果无效")
    wrong = d.get("wrong") or {}
    if not isinstance(wrong, dict):
        raise bad("核对结果无效")

    def go(c):
        review = review_view(c, rid, images=False)
        ids = {r["entry"]["id"] for r in review["rows"]}
        for k, v in decisions.items():
            if k not in ids:
                raise bad("这一行不在这张签课表上")
            if v not in ("上课", "请假", "待确认"):
                raise bad("出勤状态不对")
        row = c.execute("SELECT * FROM sheet_reviews WHERE review_id=?", (rid,)).fetchone()
        roster = {x["name"] for x in c.execute("SELECT name FROM students")}
        today = core.bj_today()
        notes: List[str] = []
        later = saved = skipped = 0
        tpl_sha = name_sha(c, "sheet_template", review["sheetId"])
        for r in review["rows"]:
            e = r["entry"]
            status = decisions.get(e["id"], "待确认")
            if r["status"] == "停课" or r["booked"]:
                continue
            if status == "待确认":
                continue
            if e["name"] not in roster:
                notes.append(e["name"] + " 已不在名单里，这一行没入账")
                continue
            if status == "上课" and e["date"] > today:
                later += 1
                continue
            if status == "上课" and core.in_package(c, e["name"], e["date"]):
                notes.append("%s %s 在课包期间，按周扣，这一行不另外扣" % (e["name"], e["date"][5:]))
                continue
            units = e.get("units") if e.get("units") in (1, 2) else 1
            kind = "lesson" if status == "上课" else "leave"
            span = e["time"].replace("–", "-")
            tx = {"kind": kind, "student": e["name"], "date": e["date"], "time": span if core.SPAN_RE.match(span) else None,
                  "units": units, "delta": -units if kind == "lesson" else 0}
            base = "sign-" + e["id"]
            known = {x["id"] for x in c.execute("SELECT id FROM ledger WHERE id=? OR id LIKE ?", (base, base + "-again%"))}
            tid = base
            if base in known:
                live = [i for i in known if re.sub(r"-again\d+$", "", i) == base and not core.is_voided(c, i)]
                if live:
                    skipped += 1
                    continue
                n = 2
                while base + "-again%d" % n in known:
                    n += 1
                tid = base + "-again%d" % n
            try:
                core.check_live(c, tx)
            except LessonsError as err:
                skipped += 1
                notes.append(e["name"] + "：" + err.message)
                continue
            sign_sha = r.get("imageSha")
            raw = {"sheet": review["sheetId"], "review": rid, "row": e["id"]}
            if sign_sha:
                raw["sign"] = sign_sha[:32] + ".png"
            if e.get("dual"):
                raw["dual"] = e["dual"]
            if e.get("renamedFrom"):
                raw["name_on_sheet"] = e["renamedFrom"]
            core.put_tx(c, e["name"], kind, e["date"], delta=tx["delta"], units=units, time=tx["time"], course=e.get("course"),
                        teacher=e.get("teacher"), note="签课表 " + review["sheetId"], tid=tid,
                        raw=json.dumps(raw, ensure_ascii=False))
            if sign_sha:
                link(c, tid, sign_sha, "sign", review["sheetId"], review["page"], e["id"])
            if r.get("leaveImageSha"):
                link(c, tid, r["leaveImageSha"], "leave", review["sheetId"], review["page"], e["id"])
            link(c, tid, row["scan_sha"], "scan", review["sheetId"], review["page"], e["id"])
            if tpl_sha:
                link(c, tid, tpl_sha, "template", review["sheetId"], None, e["id"])
            saved += 1
        keep_check(c, review, decisions, wrong)
        review_event(c, rid, "commit", {"saved": saved, "skipped": skipped})
        if later:
            notes.append("%d 节课还没到日子，先不记上课，到了再核对" % later)
        pend = later + sum(1 for r in review["rows"] if r.get("ask") and not r["booked"] and decisions.get(r["entry"]["id"], "待确认") == "待确认")
        return {"saved": saved, "skipped": skipped, "notes": notes, "pending": pend}
    res = tx_write(conn, go)
    res["ledger"] = core.ledger_summary(conn)
    return res


# ---------------------------------------------------------------- 纸质课表（照老课达 纸质课表.py）

def roster(conn: sqlite3.Connection) -> List[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM students WHERE in_roster=1 ORDER BY rowid")]


def paper_pending(conn: sqlite3.Connection) -> Dict[str, Any]:
    files, dropped = [], []
    if core.has_table(conn, "paper_items"):
        files = [r["name"] for r in conn.execute("SELECT name FROM paper_items WHERE state='pending' ORDER BY name")]
        dropped = [r["name"] for r in conn.execute("SELECT name FROM paper_items WHERE state='dropped' ORDER BY updated_at DESC, name")]
    return {"files": files, "students": roster(conn), "dropped": dropped}


paper_list = paper_pending      # 服务用这个名字（server.py 里不出现课时算法的词）


def paper_student(conn: sqlite3.Connection, name: Any) -> Dict[str, Any]:
    if not isinstance(name, str) or not core.student_exists(conn, name):
        raise bad("没有这个学生")
    items = []
    if core.has_table(conn, "paper_items"):
        for r in conn.execute("SELECT * FROM paper_items WHERE state='filed' AND student=? ORDER BY name", (name,)):
            it: Dict[str, Any] = {"file": r["name"]}
            if r["date"]:
                it.update(date=r["date"], remaining=r["remaining"])
            if r["result"]:
                it["start"] = r["result"]
            items.append(it)
    items.sort(key=lambda x: x.get("date", ""))
    return {"files": [x["file"] for x in items], "items": items}


def paper_resolve(conn: sqlite3.Connection, where: Any, name: Any) -> sqlite3.Row:
    if not isinstance(where, str) or not isinstance(name, str) or not core.has_table(conn, "paper_items"):
        raise LessonsError(44, "找不到这张图")
    if name != Path(name).name or not SAFE_NAME.match(name) or Path(name).suffix.lower() not in PAPER_SUFFIX:
        raise LessonsError(44, "找不到这张图")
    if where == "待归档":
        r = conn.execute("SELECT * FROM paper_items WHERE name=? AND state='pending'", (name,)).fetchone()
    elif where == "不要的":
        r = conn.execute("SELECT * FROM paper_items WHERE name=? AND state='dropped'", (name,)).fetchone()
    elif core.student_exists(conn, where):
        r = conn.execute("SELECT * FROM paper_items WHERE name=? AND state='filed' AND student=?", (name, where)).fetchone()
    else:
        r = None
    if r is None:
        raise LessonsError(44, "找不到这张图")
    return r


def paper_name_ok(name: Any) -> bool:
    return isinstance(name, str) and name == Path(name).name and bool(SAFE_NAME.match(name)) and Path(name).suffix.lower() in PAPER_SUFFIX


def paper_row_any(conn: sqlite3.Connection, name: Any) -> sqlite3.Row:
    """F16：名字合法才去查登记（不合法一律「找不到」），不管图在哪儿（待归档、不要的、学生名下）。"""
    if not paper_name_ok(name) or not core.has_table(conn, "paper_items"):
        raise LessonsError(44, "找不到这张图")
    r = conn.execute("SELECT * FROM paper_items WHERE name=?", (name,)).fetchone()
    if r is None:
        raise LessonsError(44, "找不到这张图")
    return r


def paper_conflict(r: sqlite3.Row, want: str) -> LessonsError:
    """图不在该在的地方时，照真实位置说话（只读登记，不算余额）。want：pending（要归档）或 dropped（要放回）。"""
    st = r["state"]
    if st == "filed":
        who = r["student"] or ""
        extra = "（%s，余 %d 节）" % (r["date"], r["remaining"]) if r["date"] and r["remaining"] is not None else ""
        if want == "pending":
            return LessonsError(49, "这张图已经归档到「%s」名下了%s，不用再归档" % (who, extra))
        return LessonsError(49, "这张图已经归档到「%s」名下了%s，要撤请先撤销归档" % (who, extra))
    if st == "dropped":
        return LessonsError(49, "这张图已经放进「不要的」了")
    if st == "pending":
        return LessonsError(49, "这张图本来就在待归档里")
    return LessonsError(44, "找不到这张图")


def paper_image(conn: sqlite3.Connection, where: Any, name: Any) -> Tuple[bytes, str]:
    r = paper_resolve(conn, where, name)
    return read_ev(conn, r["sha256"])


def paper_event(conn: sqlite3.Connection, name: str, action: str, detail: Any) -> None:
    conn.execute("INSERT INTO paper_events(name,action,detail,at,source) VALUES(?,?,?,?,?)",
                 (name, action, json.dumps(detail, ensure_ascii=False), now(), src()))


def paper_start(conn: sqlite3.Connection, student: str, day: str, left: int, fname: str) -> Tuple[str, Optional[str]]:
    live = [t for t in core.live_rows(conn, student) if t["kind"] == "opening"]
    if live:
        t = sorted(live, key=lambda x: (x["date"], x["seq"]))[-1]
        if not str(t["id"]).startswith("paper-"):
            return "已有手动登记的起始余额，这张只存档", None
        if t["date"] >= day:
            return "已有更晚的老课表起点，这张只存档", None
        core.void_row(conn, t, "换成更晚的老课表（" + day + "）")
    tid = "paper-" + hashlib.sha1((student + "|" + fname + "|" + day).encode()).hexdigest()[:12]
    if conn.execute("SELECT 1 FROM ledger WHERE id=?", (tid,)).fetchone():
        tid = tid + "-" + uuid.uuid4().hex[:6]
    core.put_tx(conn, student, "opening", day, delta=left, note="老课表 " + day + " 最后一次上课后", tid=tid)
    return "已作为起点：剩 %d 节" % left, tid


def paper_file(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """归档到学生名下（填最后一次上课日期和那时的余课 → 起点），或放进“不要的”。原件不挪不删，只改登记。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    r = paper_row_any(conn, d.get("file", ""))
    if r["state"] != "pending":
        raise paper_conflict(r, "pending")
    student = d.get("student")
    info = None
    if student == "不要的":
        pass
    elif isinstance(student, str) and student.strip():
        student = student.strip()
        if not core.student_exists(conn, student):
            if not d.get("create"):
                raise bad("名单里没有这个学生")
            core.new_name_ok(student)
        try:
            day = dt.date.fromisoformat(str(d.get("date", "")))
        except ValueError:
            raise bad("请填最后一次上课的日期")
        if str(day) > core.bj_today():
            raise bad("起点不能是以后的日期")
        left = d.get("remaining")
        if isinstance(left, bool) or not isinstance(left, int) or not -500 <= left <= 500:
            raise bad("请填那时剩几节课（整数，欠课填负数）")
        info = {"date": str(day), "remaining": left}
    else:
        raise bad("请选一个学生")
    paused = d.get("paused")

    def go(c):
        cur = c.execute("SELECT * FROM paper_items WHERE name=?", (r["name"],)).fetchone()
        if cur is None:
            raise LessonsError(44, "找不到这张图")
        if cur["state"] != "pending":
            raise paper_conflict(cur, "pending")      # F16：另一个请求刚归档了同一张
        if cur["seq"] != r["seq"]:
            raise bad("找不到这张图")
        if info is None:
            c.execute("UPDATE paper_items SET state='dropped', updated_at=?, seq=seq+1 WHERE name=?", (now(), r["name"]))
            paper_event(c, r["name"], "drop", {})
            return "已放进“不要的”", None
        if not core.student_exists(c, student):
            c.execute("INSERT INTO students(name, source) VALUES(?, ?)", (student, src()))
        res, tid = paper_start(c, student, info["date"], info["remaining"], r["name"])
        c.execute("UPDATE paper_items SET state='filed', student=?, date=?, remaining=?, result=?, updated_at=?, seq=seq+1 WHERE name=?",
                  (student, info["date"], info["remaining"], res, now(), r["name"]))
        paper_event(c, r["name"], "file", {"student": student, "date": info["date"], "remaining": info["remaining"], "result": res, "tx": tid})
        if tid:
            link(c, tid, r["sha256"], "paper", None, None, None, info)
        if paused:
            c.execute("UPDATE students SET paused_since=? WHERE name=?", (info["date"], student))
        return res, tid
    res, _ = tx_write(conn, go)
    return dict(paper_pending(conn), result=res, moved=r["name"])


def paper_restore(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    if not isinstance(d, dict):
        raise bad("请求无效")
    r = paper_row_any(conn, d.get("file", ""))
    if r["state"] != "dropped":
        raise paper_conflict(r, "dropped")

    def go(c):
        cur = c.execute("SELECT * FROM paper_items WHERE name=?", (r["name"],)).fetchone()
        if cur is None:
            raise LessonsError(44, "找不到这张图")
        if cur["state"] != "dropped":
            raise paper_conflict(cur, "dropped")
        c.execute("UPDATE paper_items SET state='pending', updated_at=?, seq=seq+1 WHERE name=?", (now(), r["name"]))
        paper_event(c, r["name"], "restore", {})
    tx_write(conn, go)
    return dict(paper_pending(conn), result="已放回待归档", moved=r["name"])


# ---------------------------------------------------------------- 理账（照老课达 理账.py；余额用新课达自己的）

REASONS = ("撤销后没补记", "没登记起点", "疑似同一节重复记账", "有起点真欠课")
FIX = {"没登记起点": "set_start", "撤销后没补记": "restore", "疑似同一节重复记账": "void_duplicate"}
FIXWORD = {"set_start": "填起点", "restore": "补回", "void_duplicate": "撤销重复"}
KIND_W = {"opening": "起点", "payment": "缴费"}


def md(d: str) -> str:
    return d[5:].replace("-", "/")


def tdict(r: Any) -> Dict[str, Any]:
    raw = raw_of(r)
    t = {"id": r["id"], "kind": r["kind"], "student": r["student"], "date": r["date"], "delta": int(r["delta"]), "time": r["time"],
         "target": r["target"], "createdAt": r["created_at"], "note": r["note"] or "", "units": r["units"],
         "money": core.row_money(r), "seq": r["seq"]}
    for k in ("reconcile", "reconcileUndo", "reconcileRedoOf"):
        if k in raw:
            t[k] = raw[k]
    return t


def _stamp(t: Dict[str, Any]) -> Optional[dt.datetime]:
    try:
        x = dt.datetime.fromisoformat(str(t.get("createdAt") or ""))
        return x if x.tzinfo else x.replace(tzinfo=dt.timezone(dt.timedelta(hours=8)))
    except ValueError:
        return None


def clean(mine: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    gone = {t["target"] for t in mine if t["kind"] == "void" and t.get("reconcileUndo")}
    return [t for t in mine if t["id"] not in gone and not (t["kind"] == "void" and t.get("reconcileUndo"))]


def unrestored(mine: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    order = {id(t): i for i, t in enumerate(mine)}
    by = {t["id"]: t for t in mine}
    voided = {t["target"] for t in mine if t["kind"] == "void"}
    live = [t for t in mine if t["kind"] != "void" and t["id"] not in voided]

    def not_before(x, v):
        a, b = _stamp(x), _stamp(v)
        return a >= b if a and b else order[id(x)] > order[id(v)]
    out = []
    for v in mine:
        t = by.get(v.get("target")) if v["kind"] == "void" else None
        if t and t["kind"] in KIND_W and not any(x["kind"] == t["kind"] and not_before(x, v) for x in live):
            out.append((t, v))
    return out


def duplicates(mine: List[Dict[str, Any]]) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    voided = {t["target"] for t in mine if t["kind"] == "void"}
    ls = [t for t in mine if t["kind"] in ("lesson", "noshow") and t["delta"] < 0 and t["id"] not in voided]
    pairs = []
    for i, a in enumerate(ls):
        for b in ls[i + 1:]:
            if a["date"] == b["date"] and core.same_lesson(a.get("time"), b.get("time")):
                pairs.append((a, b))
    return pairs


def later(pairs, mine):
    order = {id(t): i for i, t in enumerate(mine)}
    zero = dt.datetime.min.replace(tzinfo=dt.timezone.utc)
    return max((t for p in pairs for t in p), key=lambda t: (_stamp(t) or zero, order[id(t)]))


def judge_reason(mine: List[Dict[str, Any]]) -> str:
    m = clean(mine)
    if unrestored(m):
        return "撤销后没补记"
    if not any(t["kind"] == "opening" for t in m):
        return "没登记起点"
    if duplicates(m):
        return "疑似同一节重复记账"
    return "有起点真欠课"


def describe(reason: str, mine: List[Dict[str, Any]], bal: int) -> str:
    m = clean(mine)
    voided = {t["target"] for t in m if t["kind"] == "void"}
    owe = -bal
    live = [t for t in m if t["kind"] != "void" and t["id"] not in voided]
    lessons = sum(1 for t in live if t["kind"] in ("lesson", "noshow") and t["delta"] < 0)
    if reason == "撤销后没补记":
        t, v = unrestored(m)[-1]
        return "%s 那条%s %+d 节在 %s 撤销了，之后没再记。补回后余额 %d → %d。" % (md(t["date"]), KIND_W[t["kind"]], t["delta"], md(v["date"]), bal, bal + t["delta"])
    if reason == "没登记起点":
        return "账上从来没有起点，只记了 %d 节上课，所以显示欠 %d 节。填截至哪天还剩几节就对了。" % (lessons, owe)
    if reason == "疑似同一节重复记账":
        t = later(duplicates(m), m)
        a = next(x for p in duplicates(m) for x in p if x is not t and t in p)

        def when(x):
            return x.get("time") or "没写时间"
        return "%s 记了两条：%s 和 %s，时间重叠。真是同一节就撤销后记的那条（%s），余额 %d → %d。" % (md(t["date"]), when(a), when(t), when(t), bal, bal - t["delta"])
    start = sum(t["delta"] for t in live if t["kind"] == "opening")
    pay = sum(t["delta"] for t in live if t["kind"] == "payment")
    return "起点 %d 节、缴费 %d 节，已扣到欠 %d 节。账没毛病，该续费了。" % (start, pay, owe)


def _balance(conn: sqlite3.Connection, name: str, rows: List[Any]) -> Optional[int]:
    """理账用的余额：有起点 = hours balance 的 remaining；没起点、记过上课 = 没撤的流水加总（负的就进理账）。"""
    s = core.replay(rows)
    if s["has_start"]:
        return s["remaining"]
    eff = core.effective(rows)
    if any(r["kind"] in ("lesson", "noshow") for r in eff):
        return sum(int(r["delta"]) for r in eff)
    return None


def done_list(txs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    voided = {t["target"] for t in txs if t["kind"] == "void"}
    redo = {t.get("reconcileRedoOf") for t in txs}
    rows = [t for t in txs if t.get("reconcile") and t["id"] not in voided and t["id"] not in redo]
    rows.sort(key=lambda t: t["seq"])
    return [{"student": t["student"], "fix": t["reconcile"], "word": FIXWORD.get(t["reconcile"], ""), "ids": [t["id"]],
             "at": t.get("createdAt") or "", "note": t.get("note", "")} for t in reversed(rows)][:30]


def reconcile_list(conn: sqlite3.Connection) -> Dict[str, Any]:
    rows = core.ledger_rows(conn)
    by: Dict[str, List[Any]] = {}
    for r in rows:
        by.setdefault(r["student"], []).append(r)
    paused = {r["name"]: r["paused_since"] for r in conn.execute("SELECT name, paused_since FROM students")}
    names = [r["name"] for r in conn.execute("SELECT name FROM students ORDER BY rowid")]
    items = []
    for n in names:
        mine_rows = by.get(n, [])
        bal = _balance(conn, n, mine_rows)
        if bal is None or bal >= 0:
            continue
        mine = [tdict(r) for r in sorted(mine_rows, key=lambda r: r["seq"])]
        reason = judge_reason(mine)
        items.append({"student": n, "balance": bal, "reason": reason, "fixes": [FIX[reason]] if reason in FIX else [],
                      "detail": describe(reason, mine, bal), "paused": bool(paused.get(n))})
    items.sort(key=lambda x: (REASONS.index(x["reason"]), x["balance"], x["student"]))
    return {"total": len(items), "items": items, "done": done_list([tdict(r) for r in rows])}


def need_confirm(d: Any) -> None:
    if not isinstance(d, dict) or d.get("confirm") is not True:
        raise bad("理账写账要老师点确认")


def reconcile_apply(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    need_confirm(d)
    name, fix = d.get("student"), d.get("fix")
    if fix not in FIX.values():
        raise bad("没有这种修法")
    if not isinstance(name, str):
        raise bad("这个学生余额不是负的，不用理账")
    if fix == "set_start":      # 坏输入先拒（不进事务）
        date = d.get("date")
        try:
            day = dt.date.fromisoformat(str(date or ""))
        except ValueError:
            raise bad("日期不对")
        if str(day) > core.bj_today():
            raise bad("起点不能是以后的日期")
        left = d.get("remaining")
        if isinstance(left, bool) or not isinstance(left, int) or not -500 <= left <= 500:
            raise bad("请填那天还剩几节课（整数，欠课填负数）")

    def go(c):
        rows = core.ledger_rows(c, name)
        bal = _balance(c, name, rows)
        if not rows or bal is None or bal >= 0:
            raise bad("这个学生余额不是负的，不用理账")
        mine = [tdict(r) for r in sorted(rows, key=lambda r: r["seq"])]
        reason = judge_reason(mine)
        if FIX.get(reason) != fix:
            raise bad("%s 的原因是「%s」，不能这样修" % (name, reason))
        m = clean(mine)
        if fix == "set_start":
            tid = core.restart_in_tx(c, name, str(day), left, "理账填起点：截至 %s 剩 %d 节" % (day, left),
                                     raw=json.dumps({"reconcile": "set_start"}))
        elif fix == "restore":
            t = unrestored(m)[-1][0]
            head = next((p for p in ("restart-", "paper-") if str(t["id"]).startswith(p)), "restore-")
            orig = c.execute("SELECT * FROM ledger WHERE id=?", (t["id"],)).fetchone()
            tid = core.put_tx(c, name, t["kind"], t["date"], delta=t["delta"], units=t["units"],
                              money=core._money_str(dict(orig)), note=("理账补回：" + (t.get("note") or ""))[:200],
                              tid=head + os.urandom(6).hex(), raw=json.dumps({"reconcile": "restore"}))
        else:
            t = later(duplicates(m), m)
            tid = core.put_tx(c, name, "void", core.bj_today(), delta=-t["delta"], target=t["id"], note="理账：撤销重复记的这一节",
                              tid="void-" + uuid.uuid4().hex, raw=json.dumps({"reconcile": "void_duplicate"}))
        return {"ok": True, "ids": [tid]}
    return tx_write(conn, go)


def reconcile_undo(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    need_confirm(d)
    name, ids = d.get("student"), d.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise bad("请求无效")

    def go(c):
        allrows = [tdict(r) for r in core.ledger_rows(c)]
        by = {t["id"]: t for t in allrows}
        voided = {t["target"] for t in allrows if t["kind"] == "void"}
        redo = {t.get("reconcileRedoOf") for t in allrows}
        out = []
        for i in dict.fromkeys(ids):
            t = by.get(i)
            if not t or t["student"] != name or not t.get("reconcile"):
                raise bad("这条不是理账写的，不能在这里撤销")
            if i in voided or i in redo:
                raise bad("这次已经撤销过了")
            if t["kind"] == "void":
                old = by[t["target"]]
                orig = c.execute("SELECT * FROM ledger WHERE id=?", (old["id"],)).fetchone()
                tid = core.put_tx(c, name, old["kind"], old["date"], delta=old["delta"], units=old["units"], time=old["time"],
                                  course=orig["course"], teacher=orig["teacher"], money=core._money_str(dict(orig)),
                                  note=("撤销理账，重新记上：" + (old.get("note") or ""))[:200], tid="redo-" + os.urandom(6).hex(),
                                  raw=json.dumps({"reconcileRedoOf": i}))
            else:
                tid = core.put_tx(c, name, "void", core.bj_today(), delta=-t["delta"], target=i, note="撤销理账",
                                  tid="void-" + uuid.uuid4().hex, raw=json.dumps({"reconcileUndo": True}))
            out.append(tid)
        return {"ok": True, "ids": out}
    return tx_write(conn, go)

from __future__ import annotations

# 配对：一次性配对码、每台手机自己的钥匙（库里只存 SHA-256）。
# F13：phones.role（desktop / full / view，桌面端只看 role）、别的电脑申请 → 课达助手里审批、决定类另记 pair_events。
# 时钟可替换：测试里把 pairing.now 换成自己的函数。

import hashlib
import hmac
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

from core import LessonsError, bad

now = time.time  # 测试里替换

CODE_TTL = 300        # 配对码 5 分钟有效
CODE_MAX_FAILS = 5    # 连错 5 次作废当前码

SERVER_SCHEMA = """
CREATE TABLE IF NOT EXISTS phones(
  no INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
  paired_at REAL NOT NULL, last_seen REAL, revoked_at REAL);
CREATE TABLE IF NOT EXISTS pair_codes(
  id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT NOT NULL, created_at REAL NOT NULL, expires_at REAL NOT NULL,
  fails INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'open');
CREATE TABLE IF NOT EXISTS uploads(
  id INTEGER PRIMARY KEY AUTOINCREMENT, sha256 TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
  filename TEXT, note_id INTEGER, phone_no INTEGER, created_at REAL NOT NULL);
"""


F13_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS pair_requests(rid TEXT PRIMARY KEY, secret_hash TEXT NOT NULL, code6 TEXT NOT NULL, name TEXT NOT NULL,"
    " created_at REAL NOT NULL, expires_at REAL NOT NULL, state TEXT NOT NULL DEFAULT 'pending', decided_at REAL, phone_no INTEGER)",
    "CREATE TABLE IF NOT EXISTS pair_events(id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL, kind TEXT NOT NULL, rid TEXT,"
    " phone_no INTEGER, decision TEXT, source TEXT)",
    "CREATE TRIGGER IF NOT EXISTS pair_events_no_update BEFORE UPDATE ON pair_events BEGIN SELECT RAISE(ABORT, 'pair_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS pair_events_no_delete BEFORE DELETE ON pair_events BEGIN SELECT RAISE(ABORT, 'pair_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS phones_no_delete BEFORE DELETE ON phones BEGIN SELECT RAISE(ABORT, 'phones rows are never deleted'); END",
)
ROLES = ("desktop", "admin", "full", "view")
# 中文名（App、命令行用）：管理 = 能批准 / 作废设备、看设备列表，也能记账；能记账 = full；只能看 = view
ROLE_CN = {"admin": "管理", "full": "能记账", "view": "只能看", "desktop": "桌面"}
GRANT = ("admin", "full", "view")      # 批准时能给的
MANAGERS = ("desktop", "admin")        # 能批准、作废设备、看设备列表的


def norm_role(v: Any) -> Any:
    """「管理 / 能记账 / 只能看」也认，换成 admin / full / view；别的原样回去（由调用方判）。"""
    return {cn: en for en, cn in ROLE_CN.items() if en != "desktop"}.get(v, v)
REQ_TTL = 600          # 申请 10 分钟过期（同老课达 DESK）
REQ_MAX_WAITING = 5    # 最多 5 个等着


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SERVER_SCHEMA)
    ensure_f13(conn)


def ensure_f13(conn: sqlite3.Connection) -> None:
    """F13：phones 加 role（只加不改）；老库迁移时只把现有那行桌面钥匙标 desktop，其余 full。跑几次都一样。"""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(phones)")]
    if "role" not in cols:
        try:
            conn.execute("ALTER TABLE phones ADD COLUMN role TEXT")
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e):
                raise
    conn.execute("UPDATE phones SET role='desktop' WHERE role IS NULL AND name LIKE ?", (DESKTOP_PREFIX + "%",))
    conn.execute("UPDATE phones SET role='full' WHERE role IS NULL")
    for sql in F13_SCHEMA:
        conn.execute(sql)


def has_f13(conn: sqlite3.Connection) -> bool:
    return "role" in [r[1] for r in conn.execute("PRAGMA table_info(phones)")] and \
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pair_requests'").fetchone() is not None


def role_of(row: Any) -> str:
    """一行 phones 的角色：有 role 列看 role；没有（F13 前的库）照旧看名字前缀。"""
    try:
        r = row["role"]
    except (IndexError, KeyError):
        r = None
    if r in ROLES:
        return r
    return "desktop" if str(row["name"]).startswith(DESKTOP_PREFIX) else "full"


def pevent(conn: sqlite3.Connection, kind: str, rid: Optional[str] = None, phone_no: Optional[int] = None,
           decision: Optional[str] = None, source: str = "") -> None:
    conn.execute("INSERT INTO pair_events(at,kind,rid,phone_no,decision,source) VALUES(?,?,?,?,?,?)",
                 (now(), kind, rid, phone_no, decision, source))


def check_name(name: Any, label: str = "名字") -> str:
    name = (name if isinstance(name, str) else "").strip()
    if not name or len(name) > 40 or any(ord(ch) < 32 for ch in name):
        raise bad(f"{label}要写 1～40 个字")
    if name.startswith(DESKTOP_PREFIX):
        raise bad(f"{label}不能以「{DESKTOP_PREFIX}」开头（那是本机课达助手用的）")
    return name


def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _ensure_code_role(conn: sqlite3.Connection) -> None:
    """pair_codes 加 role 列（只加不改；没有 = full）。"""
    if "role" not in [r[1] for r in conn.execute("PRAGMA table_info(pair_codes)")]:
        conn.execute("ALTER TABLE pair_codes ADD COLUMN role TEXT")


def new_code(conn: sqlite3.Connection, role: str = "full") -> Dict[str, Any]:
    """出一个新配对码；以前没用的码一律作废。role=admin 的码只由本机命令行出（经隧道的接口出不了）。"""
    if role not in ("full", "admin"):
        raise bad("配对码只能是 能记账 或 管理")
    code = f"{secrets.randbelow(1000000):06d}"
    t = now()
    ensure_f13(conn)
    _ensure_code_role(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("UPDATE pair_codes SET state='void' WHERE state='open'")
        conn.execute("INSERT INTO pair_codes(code,created_at,expires_at,role) VALUES(?,?,?,?)", (code, t, t + CODE_TTL, role))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"code": code, "expires_at": t + CODE_TTL, "ttl_seconds": CODE_TTL, "role": role}


def redeem(conn: sqlite3.Connection, code: str, name: str) -> Dict[str, Any]:
    """用配对码换钥匙。整个过程在一个写事务里：两个请求同时用同一个码，只有一个成功。"""
    name = check_name(name, "手机名")
    code = (code or "").strip()
    ensure_f13(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        t = now()
        row = conn.execute("SELECT * FROM pair_codes WHERE state='open' ORDER BY id DESC LIMIT 1").fetchone()
        if row is None or t > row["expires_at"]:
            if row is not None:
                conn.execute("UPDATE pair_codes SET state='expired' WHERE id=?", (row["id"],))
            conn.execute("COMMIT")
            raise LessonsError(3, "配对码无效或已过期，请在 Mac 上重新 pair new")
        if not hmac.compare_digest(row["code"], code):
            fails = row["fails"] + 1
            state = "void" if fails >= CODE_MAX_FAILS else "open"
            conn.execute("UPDATE pair_codes SET fails=?, state=? WHERE id=?", (fails, state, row["id"]))
            conn.execute("COMMIT")
            raise LessonsError(3, "配对码不对" + ("（错了 5 次，这个码已作废，请重新 pair new）" if state == "void" else ""))
        key = secrets.token_hex(32)  # 32 字节随机
        role = row["role"] if "role" in row.keys() and row["role"] in ("full", "admin") else "full"
        conn.execute("UPDATE pair_codes SET state='used' WHERE id=?", (row["id"],))
        c = conn.execute("INSERT INTO phones(name,key_hash,paired_at,last_seen,role) VALUES(?,?,?,?,?)",
                         (name, sha(key), t, t, role))
        pevent(conn, "redeem", phone_no=c.lastrowid, decision=role)
        conn.execute("COMMIT")
        return {"no": c.lastrowid, "name": name, "key": key, "role": role}
    except LessonsError:
        raise
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


DESKTOP_PREFIX = "桌面·"  # 名字以它开头的是本机桌面端；流水来源记成 desktop:<编号>


def issue_desktop(conn: sqlite3.Connection, name: str, key_file: Path) -> Dict[str, Any]:
    """本机发一把桌面钥匙：同名没取消的旧钥匙作废，新钥匙只写进 key_file（0600），不返回、不打印。"""
    name = (name or "").strip()
    if not name.startswith(DESKTOP_PREFIX) or len(name) > 40:
        raise bad(f"桌面端的名字要以「{DESKTOP_PREFIX}」开头，不超过 40 个字")
    key = secrets.token_hex(32)
    t = now()
    ensure_f13(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute("UPDATE phones SET revoked_at=? WHERE name=? AND revoked_at IS NULL", (t, name)).rowcount
        c = conn.execute("INSERT INTO phones(name,key_hash,paired_at,last_seen,role) VALUES(?,?,?,?,?)", (name, sha(key), t, t, "desktop"))
        pevent(conn, "desktop", phone_no=c.lastrowid, decision="desktop")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    key_file = Path(key_file)
    tmp = key_file.with_name(key_file.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(key + "\n")
    os.replace(tmp, key_file)
    return {"no": c.lastrowid, "name": name, "key_file": str(key_file), "revoked_old": old}


LAST_SEEN_EVERY = 10   # F16：离上次记「最近来过」不到 10 秒就不再写（ONLINE 是 45 秒，不影响「在线」）
LAST_SEEN_WAIT_MS = 300  # F16：写 last_seen 最多等 0.3 秒；库被别人占着写锁就跳过，不拖住读


def authenticate(conn: sqlite3.Connection, key: str) -> Optional[sqlite3.Row]:
    if not key:
        return None
    row = conn.execute("SELECT * FROM phones WHERE key_hash=? AND revoked_at IS NULL", (sha(key),)).fetchone()
    if row is not None:
        _touch_last_seen(conn, row)
    return row


def _touch_last_seen(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    """last_seen 只是「最近来过」：写不进去（库只读、被别人锁着）不影响认人，也不拖住后面的读。
    别的 OperationalError（既不是只读也不是锁）照旧抛。"""
    t = now()
    last = row["last_seen"]
    if last is not None and 0 <= t - last < LAST_SEEN_EVERY:
        return
    try:
        old_wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    except sqlite3.Error:
        old_wait = None
    try:
        if old_wait is not None:
            conn.execute("PRAGMA busy_timeout=%d" % min(int(old_wait), LAST_SEEN_WAIT_MS))
        conn.execute("UPDATE phones SET last_seen=? WHERE no=?", (t, row["no"]))
    except sqlite3.OperationalError as e:   # F5：库只读时照样认钥匙；F16：库被别人锁着也一样
        msg = str(e)
        if not ("readonly" in msg or "locked" in msg or "busy" in msg):
            raise
    finally:
        if old_wait is not None:
            try:
                conn.execute("PRAGMA busy_timeout=%d" % int(old_wait))
            except sqlite3.Error:
                pass


ONLINE = 45   # 45 秒内来过算在线（同老课达 connected_devices）


def list_phones(conn: sqlite3.Connection):
    t = now()
    return [{"no": r["no"], "name": r["name"], "paired_at": r["paired_at"], "last_seen": r["last_seen"],
             "active": r["revoked_at"] is None, "revoked_at": r["revoked_at"], "role": role_of(r),
             "online": r["revoked_at"] is None and r["last_seen"] is not None and t - r["last_seen"] < ONLINE}
            for r in conn.execute("SELECT * FROM phones ORDER BY no")]


DESKTOP_REVOKE = "这是课达助手自己的钥匙，取消了课达助手就连不上新课达"


def revoke(conn: sqlite3.Connection, no: int, source: str = "") -> Dict[str, Any]:
    r = conn.execute("SELECT * FROM phones WHERE no=?", (no,)).fetchone()
    if r is None:
        raise bad(f"没有编号 {no} 的手机")
    if role_of(r) == "desktop":
        raise bad(DESKTOP_REVOKE)
    ensure_f13(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if r["revoked_at"] is None:
            conn.execute("UPDATE phones SET revoked_at=? WHERE no=?", (now(), no))
            pevent(conn, "revoke", phone_no=no, source=source)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"no": no, "name": r["name"], "revoked": True}


# ---------------- F13：别的电脑申请 → 课达助手里允许（能改 / 只能看）/ 拒绝 ----------------

def _expire(conn: sqlite3.Connection) -> None:
    for r in conn.execute("SELECT rid FROM pair_requests WHERE state='pending' AND expires_at<?", (now(),)).fetchall():
        conn.execute("UPDATE pair_requests SET state='expired' WHERE rid=?", (r["rid"],))
        pevent(conn, "expired", rid=r["rid"])


def request(conn: sqlite3.Connection, name: Any) -> Dict[str, Any]:
    """申请：回 rid（猜不出）、secret（只回给申请方，库里存它的 sha256）和 6 位码（两边对一下）。"""
    name = check_name(name, "电脑名")
    ensure_f13(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _expire(conn)
        n = conn.execute("SELECT count(*) FROM pair_requests WHERE state='pending'").fetchone()[0]
        if n >= REQ_MAX_WAITING:
            conn.execute("COMMIT")
            raise bad("等待允许的电脑太多了，请稍后再试")
        rid, secret = "r"+secrets.token_urlsafe(18), secrets.token_urlsafe(18)
        code = "%06d" % secrets.randbelow(1000000)
        t = now()
        conn.execute("INSERT INTO pair_requests(rid,secret_hash,code6,name,created_at,expires_at,state) VALUES(?,?,?,?,?,?,'pending')",
                     (rid, sha(secret), code, name, t, t + REQ_TTL))
        pevent(conn, "request", rid=rid)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"rid": rid, "secret": secret, "code": code, "expires_at": t + REQ_TTL}


def open_requests(conn: sqlite3.Connection):
    if not has_f13(conn):
        return []
    t = now()
    return [{"rid": r["rid"], "code": r["code6"], "name": r["name"], "created": int(r["created_at"])}
            for r in conn.execute("SELECT * FROM pair_requests WHERE state='pending' AND expires_at>=? ORDER BY created_at", (t,))]


def decide(conn: sqlite3.Connection, rid: Any, decision: Any, source: str = "") -> Dict[str, Any]:
    """批：admin（管理）/ full（能记账）/ view（只能看）/ deny。谁能调由服务（桌面、管理钥匙）和命令行（本机）把关。"""
    decision = norm_role(decision)
    if decision not in GRANT + ("deny",):
        raise bad("请求无效")
    if not isinstance(rid, str) or not rid or len(rid) > 64:
        raise bad("请求无效")
    ensure_f13(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        _expire(conn)
        r = conn.execute("SELECT * FROM pair_requests WHERE rid=?", (rid,)).fetchone()
        if r is None or r["state"] == "expired":
            conn.execute("COMMIT")
            raise bad("这个请求已经过期，请那台电脑重新打开")
        if decision == "admin" and r["name"].startswith("AI · "):
            raise bad("AI 连接只能批准为只能看或能记账")
        if r["state"] != "pending":
            conn.execute("COMMIT")
            raise bad("已经处理过了")
        conn.execute("UPDATE pair_requests SET state=?, decided_at=? WHERE rid=?", (decision, now(), rid))
        pevent(conn, "decide", rid=rid, decision=decision, source=source)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    return {"ok": True, "decision": decision}


def take(conn: sqlite3.Connection, rid: Any, secret: Any) -> Dict[str, Any]:
    """申请方来问结果：等着 / 拒了 / 过期 / 允许了。允许了就在这个写事务里生成钥匙、插 phones，钥匙只给这一次。"""
    if not isinstance(rid, str) or not rid or len(rid) > 64 or not isinstance(secret, str) or not secret or len(secret) > 64:
        return {"status": "expired"}
    if not has_f13(conn):
        return {"status": "expired"}
    conn.execute("BEGIN IMMEDIATE")
    try:
        _expire(conn)
        r = conn.execute("SELECT * FROM pair_requests WHERE rid=?", (rid,)).fetchone()
        if r is None or not hmac.compare_digest(r["secret_hash"], sha(secret)):
            conn.execute("COMMIT")
            return {"status": "expired"}
        st = r["state"]
        if st in GRANT:
            key = secrets.token_hex(32)
            t = now()
            c = conn.execute("INSERT INTO phones(name,key_hash,paired_at,last_seen,role) VALUES(?,?,?,?,?)",
                             (r["name"], sha(key), t, t, st))
            conn.execute("UPDATE pair_requests SET state='taken', phone_no=? WHERE rid=?", (c.lastrowid, rid))
            pevent(conn, "taken", rid=rid, phone_no=c.lastrowid, decision=st)
            conn.execute("COMMIT")
            return {"status": "approved", "role": st, "no": c.lastrowid, "key": key}
        conn.execute("COMMIT")
        return {"status": {"pending": "waiting", "deny": "denied", "expired": "expired", "taken": "taken"}.get(st, st),
                **({"msg": "已经取走"} if st == "taken" else {})}
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


pending = open_requests

"""F8（12-02）：手机那条路进新课达。

老课达手机网关（手机 App、手机网页版）新课达模式下由课达助手 18843 转来，这里是新课达这一边：
- 打点：照老课达 打点.save（编号 8–64 位、要有学生、名单里要有、时间格式；同编号再交 = 覆盖；撤掉只记 removed，行不删）。
- 手机直传收件箱：条目编号和老课达 手机上传/ 里的路径同一个（<照片与视频|笔记>/<拍摄编号>/<文件名>），
  F13 同步和直传认同一条；回执 {filename, bytes, sha256, captureId} 同老课达网关。
- 签课表照片在服务端量格子（拷来的 纸质表单识别工具）→ 交给 F12 stash + scanned 判定、存待核对。
- 拍老课表进纸质课表待归档（F12 paper_items）。
- 语音补转写回：只给没字的语音填字；空字 = 没听出说话，以后不再列为待转。
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import core
import inbox
import sheets
from core import LessonsError, bad

HERE = Path(__file__).resolve().parent
SCHEMA = (
    "CREATE TABLE IF NOT EXISTS marks(id TEXT PRIMARY KEY, students TEXT NOT NULL, course TEXT, week TEXT, date TEXT,"
    " start TEXT, end TEXT, by TEXT, removed INTEGER NOT NULL DEFAULT 0, at TEXT, updated_at TEXT)",
    "CREATE TABLE IF NOT EXISTS mark_events(id INTEGER PRIMARY KEY AUTOINCREMENT, mark TEXT NOT NULL, action TEXT NOT NULL,"
    " data TEXT, at TEXT NOT NULL, source TEXT)",
)
APPEND_ONLY = ("mark_events",)
TABLES = ("marks", "mark_events")
MARK_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
MARK_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$")
CAPTURE_ID = re.compile(r"^[A-Fa-f0-9-]{36}$")
UPLOAD_EXT = {".mov", ".mp4", ".m4v", ".heic", ".heif", ".jpg", ".jpeg", ".png"}
NOTE_EXT = {".m4a", ".txt"}
UPLOAD_MAX = 2 * 1024 ** 3
SPACE_MARGIN = 2 * 1024 ** 3
PHOTO_MAX = 30 * 1024 * 1024
STT_NONE = "没听出说话"
UP_LOCK = threading.Lock()


# ---------------------------------------------------------------- 表

def ensure_schema(conn: sqlite3.Connection) -> None:
    """建 F8 的表和只追加触发器（只加不改；能重跑；在一个事务里，中途出错不留半截）。"""
    if all(core.has_table(conn, t) for t in TABLES):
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
        if os.environ.get("LESSONS_F8_FAIL_MIGRATION") and core.testing():
            raise RuntimeError("测试：迁移中途出错")
        if own:
            conn.execute("COMMIT")
    except BaseException:
        if own and conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def tx_write(conn: sqlite3.Connection, fn, *a, **kw):
    """F8 写的外壳：F6 / F7 / F12 / F13 的表都在（同 sheets.tx_write），再加 F8 的表；一个事务。"""
    core.ensure_f6_schema(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        core.ensure_f7_schema(conn)
        sheets.ensure_schema(conn)
        inbox.ensure_schema(conn)
        ensure_schema(conn)
        r = fn(conn, *a, **kw)
        conn.execute("COMMIT")
        return r
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _j(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True)


def roster(conn: sqlite3.Connection) -> List[str]:
    return [r["name"] for r in conn.execute("SELECT name FROM students WHERE in_roster=1")]


def renamed(conn: sqlite3.Connection) -> Dict[str, str]:
    return core.renamed_map(conn) if core.has_table(conn, "ledger") else {}


# ---------------------------------------------------------------- 打点

def _mark_view(r: Any) -> Dict[str, Any]:
    return {"id": r["id"], "students": json.loads(r["students"]), "course": r["course"] or "", "week": r["week"] or "",
            "date": r["date"] or "", "start": r["start"] or "", "end": r["end"] or "", "by": r["by"] or "Mac", "at": r["at"] or ""}


def marks_save(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """{id, students:[…], course, week, start, end?, by} 或 {id, remove:true}。同老课达 打点.save。"""
    d = d if isinstance(d, dict) else {}
    mid = str(d.get("id", ""))
    if not MARK_ID.match(mid):
        raise bad("打点编号不对")
    if d.get("remove"):
        def rm(c):
            r = c.execute("SELECT * FROM marks WHERE id=?", (mid,)).fetchone()
            if r is not None and not r["removed"]:
                c.execute("UPDATE marks SET removed=1, updated_at=? WHERE id=?", (core.now_iso(), mid))
                c.execute("INSERT INTO mark_events(mark,action,data,at,source) VALUES(?,?,?,?,?)",
                          (mid, "remove", None, core.now_iso(), core.current_source()))
            return {"ok": True}
        return tx_write(conn, rm)
    raw = d.get("students")
    names = [str(n)[:20] for n in (raw if isinstance(raw, list) else []) if str(n).strip()]
    if not names or len(names) > 20:
        raise bad("打点要有学生")
    start = str(d.get("start", ""))[:19]
    end = str(d.get("end") or "")[:19]
    if not MARK_TIME.match(start) or (end and not MARK_TIME.match(end)):
        raise bad("打点时间不对")
    if end and end < start:
        raise bad("结束比开始还早")

    def go(c):
        ren = renamed(c)
        names2 = [ren.get(n, n) for n in names]
        ro = set(roster(c))
        miss = [n for n in names2 if n not in ro]
        if miss:
            raise bad("名单里没有：" + "、".join(miss))
        old = c.execute("SELECT * FROM marks WHERE id=?", (mid,)).fetchone()
        now = core.now_iso()
        row = {"id": mid, "students": names2, "course": str(d.get("course") or "")[:40], "week": str(d.get("week") or "")[:10],
               "date": start[:10], "start": start, "end": end or ((old["end"] or "") if old is not None and not old["removed"] else ""),
               "by": "手机" if d.get("by") == "手机" else "Mac",
               "at": (old["at"] if old is not None and not old["removed"] else None) or now}
        if old is None:
            c.execute("INSERT INTO marks(id,students,course,week,date,start,end,by,removed,at,updated_at) VALUES(?,?,?,?,?,?,?,?,0,?,?)",
                      (mid, json.dumps(names2, ensure_ascii=False), row["course"], row["week"], row["date"], row["start"], row["end"],
                       row["by"], row["at"], now))
            action = "add"
        else:
            same = (not old["removed"] and _mark_view(old) == row)
            if same:
                return {"ok": True, "mark": row}
            c.execute("UPDATE marks SET students=?, course=?, week=?, date=?, start=?, end=?, by=?, removed=0, at=?, updated_at=? WHERE id=?",
                      (json.dumps(names2, ensure_ascii=False), row["course"], row["week"], row["date"], row["start"], row["end"],
                       row["by"], row["at"], now, mid))
            action = "revive" if old["removed"] else "update"
        c.execute("INSERT INTO mark_events(mark,action,data,at,source) VALUES(?,?,?,?,?)",
                  (mid, action, json.dumps(row, ensure_ascii=False), now, core.current_source()))
        return {"ok": True, "mark": row}
    return tx_write(conn, go)


def marks_list(conn: sqlite3.Connection, since: Optional[str] = None) -> List[Dict[str, Any]]:
    if since:
        since = core.check_date(since, "起始日期")
    if not core.has_table(conn, "marks"):
        return []
    out = [_mark_view(r) for r in conn.execute("SELECT * FROM marks WHERE removed=0")]
    out.sort(key=lambda m: m["start"])
    return [m for m in out if not since or m["date"] >= since]


# ---------------------------------------------------------------- 手机直传收件箱

def clean_name(raw: Any) -> str:
    """X-Filename → 文件名：只留最后一段（挡 ../ 和绝对路径），同老课达网关的清洗。"""
    from urllib.parse import unquote
    s = unquote(str(raw or ""))
    name = s.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name)[:160]
    if name in ("", ".", "..") or name.startswith("."):
        raise bad("请选择视频或照片")
    return name


def upload_plan(headers: Dict[str, str], length: int, upload_max: int = UPLOAD_MAX) -> Dict[str, Any]:
    """收字节之前先把头核完：回 {name, capture, record, category}；不合格抛 LessonsError（400 / 413）。"""
    h = {k.lower(): v for k, v in headers.items()}
    if h.get("x-perf"):
        raise bad("演奏录像归作品管理（F14），新课达不收")
    if length <= 0:
        raise bad("每个文件需小于2GB")
    if length > upload_max:
        raise LessonsError(41, "每个文件需小于2GB")
    capture = h.get("x-capture-id", "") or ""
    name = clean_name(h.get("x-filename", ""))
    ok_ext = UPLOAD_EXT | (NOTE_EXT if capture else set())
    if Path(name).suffix.lower() not in ok_ext:
        raise bad("请选择视频或照片")
    record: Dict[str, Any] = {}
    if capture:
        if not CAPTURE_ID.match(capture):
            raise bad("拍摄编号无效")
        raw = h.get("x-capture-metadata", "") or ""
        if len(raw) > 16384:
            raise bad("拍摄信息过大")
        try:
            record = json.loads(base64.b64decode(raw, validate=True))
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise bad("拍摄信息不对")
        if not isinstance(record, dict) or record.get("id") != capture:
            raise bad("拍摄编号不符")
        if record.get("kind") == "perf":
            raise bad("演奏录像归作品管理（F14），新课达不收")
    category = "笔记" if record.get("kind") in ("voice-note", "text-note") else "照片与视频"
    want = (h.get("x-sha256") or "").strip().lower()
    return {"name": name, "capture": capture, "record": record, "category": category, "want": want}


def sweep_tmp() -> int:
    """服务起来时收掉媒体库 .tmp/ 里上次进程被杀留下的半个上传（进程已经不在的 up-<pid>-*）。别的进程正在传的不动。"""
    d = inbox.media_root() / ".tmp"
    n = 0
    if not d.is_dir():
        return 0
    for f in d.glob("up-*"):
        m = re.fullmatch(r"up-(\d+)-[0-9a-f]+", f.name)
        if not m:
            continue
        pid = int(m.group(1))
        try:
            os.kill(pid, 0)
            if pid != os.getpid():
                continue          # 那个进程还在（可能正在传）
        except ProcessLookupError:
            pass
        except PermissionError:
            continue
        try:
            f.unlink(); n += 1
        except OSError:
            pass
    return n


def receive(rfile, length: int, plan: Dict[str, Any]) -> Tuple[Path, str]:
    """把正文流进媒体库临时名（fsync），核 sha256；断了 / 对不上：临时文件删掉，抛错。"""
    root = inbox.media_root()
    inbox._mkdir(root)
    tmpdir = root / ".tmp"
    inbox._mkdir(tmpdir)
    if inbox.free_bytes(root) < length + SPACE_MARGIN:
        raise LessonsError(47, "Mac 剩余空间不够（要 %d MB 再加 2 GB），没有收，手机原件保留" % (length // 2 ** 20))
    tmp = tmpdir / ("up-%d-%s" % (os.getpid(), secrets.token_hex(8)))      # 带进程号：进程被杀留下的半个文件，服务下次起来认得出、收掉
    h = hashlib.sha256()
    left = length
    try:
        with open(tmp, "xb") as f:
            while left:
                block = rfile.read(min(left, 1 << 20))
                if not block:
                    raise LessonsError(48, "上传中断，未归档")
                f.write(block)
                h.update(block)
                left -= len(block)
            f.flush()
            os.fsync(f.fileno())
        actual = h.hexdigest()
        if plan["want"] and plan["want"] != actual:
            raise bad("文件校验失败，手机原件保留")
        return tmp, actual
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def receipt(name: str, length: int, sha: str, capture: str) -> Dict[str, Any]:
    """回给手机的回执（同老课达 手机网关.py:148）：手机 2xx 且 sha256、captureId 对得上才删原件。"""
    return {"filename": name, "bytes": length, "sha256": sha, "captureId": capture}


def item_sha(conn: sqlite3.Connection, item_id: str) -> Optional[str]:
    if not inbox.has_schema(conn):
        return None
    r = conn.execute("SELECT i.sha256, s.sha256 AS cur FROM inbox_items i LEFT JOIN inbox_state s ON s.id=i.id WHERE i.id=?", (item_id,)).fetchone()
    if r is None:
        return None
    return r["cur"] or r["sha256"]


def land_upload(conn: sqlite3.Connection, tmp: Path, sha: str, length: int, plan: Dict[str, Any]) -> Dict[str, Any]:
    """收完的文件进媒体库、建收件箱条目（同一个编号 + 同内容 = 回同一条；同编号不同内容 = 409）。临时文件这里收走。"""
    name, capture, record, category = plan["name"], plan["capture"], plan["record"], plan["category"]
    item_id = "%s/%s/%s" % (category, capture or sha[:32], name)
    try:
        with UP_LOCK:
            have = item_sha(conn, item_id)
            if have is not None:
                if have != sha:
                    raise LessonsError(core.EXIT_CONFLICT, "目标文件冲突，未覆盖")
                return dict(receipt(name, length, sha, capture), id=item_id, created=False)
            p = Path(name)
            kind = inbox._kind(p, record)
            text = record.get("text") if isinstance(record.get("text"), str) else ""
            if kind == "text" and not text:
                try:
                    text = tmp.read_text(encoding="utf-8", errors="ignore")[:4000]
                except OSError:
                    text = ""
            sha2 = inbox.land(conn, tmp, inbox.ext_of(name), kind if kind in inbox.MEDIA_KINDS else "other", name,
                              core.current_source())
            if sha2 != sha:
                raise LessonsError(core.EXIT_ERR, "媒体库里的文件和收到的 sha256 对不上")
            final = inbox.media_file(conn, sha)
            moment = inbox._when(name, record, final if final is not None else Path(name))

            def go(c):
                if item_sha(c, item_id) is not None:      # 同一时刻另一个请求刚建了
                    return False
                ren = renamed(c)
                students = [ren.get(n, n) for n in inbox._side_students(record, p)]
                sk = "upload:手机上传/" + item_id
                n = c.execute("SELECT id FROM notes WHERE source_key=?", (sk,)).fetchone()
                if n is None:
                    cur = c.execute("INSERT INTO notes(student,date,text,source,source_key,created_at,extra) VALUES(?,?,?,'phone',?,?,?)",
                                    (students[0], moment.date().isoformat(), text, sk, core.now_iso(),
                                     _j({"via": category, "kind": record.get("kind"), "students": students[1:], "capture": capture or None,
                                         "f8": True})))
                    note_id = cur.lastrowid
                    c.execute("INSERT OR IGNORE INTO note_files(note_id,path,sha256) VALUES(?,?,?)",
                              (note_id, str(final), sha))
                else:
                    note_id = n["id"]
                c.execute("INSERT INTO inbox_items(id,note_id,sha256,kind,students,shot_at,size,device,text,origin,added_at,extra)"
                          " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                          (item_id, note_id, sha, kind, json.dumps(students, ensure_ascii=False), moment.isoformat(timespec="seconds"),
                           length, record.get("deviceModel"), text, "phone", core.now_iso(),
                           _j({"capture": capture or None, "via": "phone"})))
                c.execute("INSERT INTO inbox_state(id,sha256,students,status,edit,sent_to,auto,text,seen,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                          (item_id, sha, json.dumps(students, ensure_ascii=False), "新", None, "[]", None, text,
                           _j({"direct": True}), core.now_iso()))
                inbox.event(c, item_id, "import", None, {"status": "新", "students": students}, "手机直传")
                return True
            created = tx_write(conn, go)
            return dict(receipt(name, length, sha, capture), id=item_id, created=created)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def upload_file(conn: sqlite3.Connection, path: Path, headers: Dict[str, str]) -> Dict[str, Any]:
    """命令行 inbox add：本地文件照手机直传那一套进收件箱。"""
    path = Path(path)
    if not path.is_file():
        raise bad("文件不存在：%s" % path)
    size = path.stat().st_size
    hd = dict(headers)
    hd.setdefault("X-Filename", path.name)
    plan = upload_plan(hd, size)
    with open(path, "rb") as f:
        tmp, sha = receive(f, size, plan)
    return land_upload(conn, tmp, sha, size, plan)


# ---------------------------------------------------------------- 语音补转

def _stt_done(conn: sqlite3.Connection) -> set:
    return {r["item"] for r in conn.execute("SELECT DISTINCT item FROM inbox_events WHERE field='stt'")}


def need_transcript(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """没字的语音（老课达同步来的、手机直传的都算），每条带媒体库里的本地路径。
    F10：收件箱里标了「已移除」的不挑（没有状态行的照旧算「新」、照旧列）；transcript() 那个口不跟着改。"""
    if not inbox.has_schema(conn):
        return []
    done = _stt_done(conn)
    out = []
    for x in inbox._items(conn):
        if x["kind"] != "voice" or (x.get("text") or "").strip() or x["id"] in done or x["id"].startswith(("camera/",)):
            continue
        if x.get("status") == "已移除":
            continue
        p = inbox.media_file(conn, x["_sha"])
        if p is None:
            continue
        out.append({"id": x["id"], "path": str(p), "sha256": x["_sha"], "date": x["date"], "students": x["students"]})
    return out


def transcript(conn: sqlite3.Connection, item_id: Any, text: Any) -> Dict[str, Any]:
    """填语音的字：只给 kind=voice、文字还空的；已有字 → 409；空字 = 没听出说话（以后不再列）。"""
    inbox.check_id(item_id)
    if not isinstance(text, str):
        raise bad("text 要是文字")
    text = text.strip()[:20000]

    def go(c):
        x = inbox.item_row(c, item_id)
        if x["kind"] != "voice":
            raise bad("这条不是语音")
        if (x.get("text") or "").strip():
            raise LessonsError(core.EXIT_CONFLICT, "已经有字了")
        if item_id in _stt_done(c):
            raise LessonsError(core.EXIT_CONFLICT, "已经转过了（没听出说话）")
        if not text:
            inbox.event(c, item_id, "stt", None, "none", STT_NONE)
            return {"id": item_id, "text": "", "none": True}
        c.execute("UPDATE inbox_state SET text=?, updated_at=? WHERE id=?", (text, core.now_iso(), item_id))
        inbox.event(c, item_id, "stt", None, "text", "语音补转")
        inbox.event(c, item_id, "text", "", text, "语音补转")
        nid = c.execute("SELECT note_id FROM inbox_items WHERE id=?", (item_id,)).fetchone()["note_id"]
        n = c.execute("SELECT student, date, text FROM notes WHERE id=?", (nid,)).fetchone() if nid else None
        if n is not None and not n["text"]:
            c.execute("UPDATE notes SET text=? WHERE id=?", (text, nid))
            core.note_edit(c, nid, n["student"], n["date"], "", text, core.current_source())
        return {"id": item_id, "text": text, "none": False}
    return tx_write(conn, go)


# ---------------------------------------------------------------- 签课表照片：服务端量格子

FORM_LOCK = threading.Lock()


def form_tool() -> Path:
    return core.data_dir() / "bin" / "纸质表单识别工具"


def ensure_form_tool() -> Path:
    """纸质表单识别工具：从拷进来的 media/纸质表单识别.swift 编一份进 数据/bin（不进 git）；源码比编出来的新就重编。
    LESSONS_FORM_TOOL 能指到别的（测试指到不存在的路径 = 工具不在）。"""
    env = os.environ.get("LESSONS_FORM_TOOL")
    if env:
        p = Path(env)
        if not p.is_file():
            raise bad("缺少 纸质表单识别工具（%s 不在），签课表照片没有识别" % p.name)
        return p
    src = HERE / "media" / "纸质表单识别.swift"
    out = form_tool()
    with FORM_LOCK:
        if out.is_file() and out.stat().st_mtime >= src.stat().st_mtime:
            return out
        swiftc = shutil.which("swiftc", path=os.environ.get("PATH", "") or "/usr/bin")
        if not swiftc:
            raise bad("缺少 纸质表单识别工具，编不出来（这台 Mac 上没有 swiftc），签课表照片没有识别")
        inbox._mkdir(out.parent)
        tmp = out.with_name(out.name + ".building")
        r = subprocess.run([swiftc, "-O", "-swift-version", "5", "-o", str(tmp), str(src)], capture_output=True, text=True, timeout=900)
        if r.returncode != 0 or not tmp.is_file():
            raise bad("缺少 纸质表单识别工具，编不出来：" + (r.stderr.strip()[-200:] or "未知原因"))
        os.replace(tmp, out)
        return out


def form_run(action: str, data: Dict[str, Any]) -> Dict[str, Any]:
    t = ensure_form_tool()
    try:
        r = subprocess.run([str(t)], input=json.dumps({"action": action, "data": data}, ensure_ascii=False), text=True,
                           capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise bad("识别工具没有反应，签课表照片没有识别")
    except OSError as e:
        raise bad("签课识别工具无法运行：" + str(e))
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise bad("识别工具没有完成：" + ((r.stderr.strip().splitlines() or ["未知错误"])[-1])[:200])
    if isinstance(out, dict) and out.get("error"):
        raise bad(str(out["error"]))
    return out


MAX_PAGES = 40


def sheet_upload(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """手机拍的签课表（老课达 签课表.upload 的新课达版）：先在临时目录量完每一页、核完，再一次存证据、存待核对；
    一页都认不出 / 工具不在 / 判定出错 → 400 中文，证据库不多东西。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    fname = d.get("filename")
    if not isinstance(fname, str):
        raise bad("请上传 PDF、JPG、PNG 或 HEIC 格式的扫描件")
    if "/" in fname or "\\" in fname or "\x00" in fname or fname.startswith("."):
        raise bad("文件名不对")
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", fname)[:120] or "扫描件"
    if Path(name).suffix.lower() not in sheets.SCAN_SUFFIX:
        raise bad("请上传 PDF、JPG、PNG 或 HEIC 格式的扫描件")
    try:
        raw = base64.b64decode(str(d.get("data", "")), validate=True)
    except (binascii.Error, ValueError):
        raise bad("文件没有传完整，请重试")
    if not 1000 < len(raw) <= PHOTO_MAX:
        raise bad("文件太小或超过 30MB")
    kind = sheets.sniff(raw)
    if kind is None or kind != sheets.ext_of_name(name):
        raise bad("文件内容和扩展名对不上（认不出是 PDF、JPG、PNG 还是 HEIC），没有保存")
    results: List[Tuple[int, Dict[str, Any]]] = []
    skipped: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="f8-sheet-") as td:
        f = Path(td) / ("in." + kind)
        f.write_bytes(raw)
        lay = Path(td) / "layouts"
        lay.mkdir()
        if sheets.has_schema(conn):
            for r in conn.execute("SELECT DISTINCT name FROM evidence_names WHERE kind='sheet_template'"):
                try:
                    m = sheets.template(conn, r["name"])
                except LessonsError:
                    continue
                (lay / (r["name"] + ".json")).write_text(json.dumps({"cells": m["cells"]}, ensure_ascii=False), encoding="utf-8")
        if kind == "pdf":
            try:
                pages = int(form_run("pages", {"file": str(f)})["pages"])
            except (KeyError, TypeError, ValueError):
                raise bad("这个 PDF 读不了（文件坏了？）")
            if pages < 1:
                raise bad("这个 PDF 读不了（文件坏了？）")
            if pages > MAX_PAGES:
                raise bad("一次最多 %d 页，请分开传" % MAX_PAGES)
        else:
            pages = 1
        for i in range(pages):
            try:
                out = form_run("scan", {"file": str(f), "page": i, "layouts": str(lay)})
                tok = str(out.get("token", ""))
                if not sheets.TOKEN_RE.match(tok) or not sheets.name_sha(conn, "sheet_template", tok):
                    raise bad("找不到这张表（编号 %s）的版式快照，请确认是本系统打印的表单" % tok)
                m = sheets.template(conn, tok)
                cl = sheets.check_result(m, out)
                sheets.judge_rows(m, cl)          # 判定先在内存里过一遍：对不准等出错就这页跳过，不存半张
                results.append((i, {"token": tok, "cells": cl}))
            except LessonsError as e:
                if e.code == core.EXIT_ERR:
                    raise
                skipped.append({"page": i + 1, "reason": e.message})
    if not results:
        reason = skipped[0]["reason"] if skipped else "没有找到签课表"
        raise bad(reason if pages == 1 else "这 %d 页里没有找到签课表（%s）" % (pages, reason))
    st = sheets.stash(conn, {"filename": name, "data": base64.b64encode(raw).decode("ascii")})
    out_sheets = []
    for i, res in results:
        r = sheets.scanned(conn, {"file": st["file"], "page": i, "result": res})
        out_sheets += r["sheets"]
    return {"sheets": out_sheets, "skipped": skipped, "pages": pages}


# ---------------------------------------------------------------- 拍老课表进待归档

PAPER_EXT = (".jpg", ".jpeg", ".png", ".heic")


def paper_add(conn: sqlite3.Connection, d: Any) -> Dict[str, Any]:
    """手机拍的老课表（老课达 /mobile/paper → 纸质课表.keep）：原件进证据库，纸质课表待归档里多一张。"""
    if not isinstance(d, dict):
        raise bad("请求无效")
    fname = d.get("filename")
    if not isinstance(fname, str) or "/" in fname or "\\" in fname or "\x00" in fname or fname.startswith("."):
        raise bad("文件名不对")
    if Path(fname).suffix.lower() not in PAPER_EXT:
        raise bad("请上传照片")
    try:
        raw = base64.b64decode(str(d.get("data", "")), validate=True)
    except (binascii.Error, ValueError):
        raise bad("照片没有传完整，请重拍")
    if not 1000 < len(raw) <= PHOTO_MAX:
        raise bad("照片太小或超过 30MB")
    kind = sheets.sniff(raw)
    if kind is None or kind != sheets.ext_of_name(fname):
        raise bad("照片内容和扩展名对不上，没有保存")
    sha = sheets.put_file(raw, kind)

    def go(c):
        have = c.execute("SELECT name FROM paper_items WHERE sha256=? AND state='pending'", (sha,)).fetchone()
        if have is not None:
            return have["name"]
        nm = sheets.paper_name(c, fname)
        sheets.register(c, sha, "paper", kind, len(raw), None, orig=fname)
        c.execute("INSERT INTO paper_items(name,sha256,state,student,date,remaining,result,updated_at,seq) VALUES(?,?,?,?,?,?,?,?,1)",
                  (nm, sha, "pending", None, None, None, None, core.now_iso()))
        c.execute("INSERT INTO paper_events(name,action,detail,at,source) VALUES(?,?,?,?,?)",
                  (nm, "phone", json.dumps({"filename": fname}, ensure_ascii=False), core.now_iso(), core.current_source()))
        return nm
    return {"file": tx_write(conn, go)}

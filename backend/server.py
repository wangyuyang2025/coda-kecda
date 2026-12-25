from __future__ import annotations

# 新课达本机服务：把第 1 期的命令开成 https 接口，只出 JSON。
# 规矩不在这里：每个接口都经 lessons.run_capture 走和命令行同一套解析和动作函数；这里只做认人、转参数、收上传。

import hashlib
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import urllib.parse
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import core
import inbox
import lessons
import net
import pairing
import phone
import prep
import sheets
from core import LessonsError

VERSION = core.VERSION
DEFAULT_PORT = 18781
JSON_LIMIT = 1 << 20
BIG_JSON = {"/v1/sheets/stash": 45000000, "/v1/sheets/scanned": 25000000,   # F12：同老课达 POST_LIMIT
            "/v1/inbox/card": 25000000, "/v1/camera/import": 4000000,      # F13：卡片 JSON（base64）≤ 25 MB，同老课达
            "/v1/sheets/upload": 45000000, "/v1/paper/add": 45000000}      # F8：手机拍的签课表、老课表（30 MB 原件的 base64）
# F13：只能看（view）的设备只许调这些读接口；不在名单上的（包括以后新加的）一律 403
VIEW_OK_GET = {"/v1/today", "/v1/students", "/v1/gaps", "/v1/schedule", "/v1/schedule/fixed", "/v1/hours/balance",
               "/v1/hours/history", "/v1/hours/renew-soon", "/v1/hours/makeup-due", "/v1/hours/book", "/v1/hours/changes",
               "/v1/packages", "/v1/gaps/student", "/v1/gaps/overview", "/v1/schedule/cancelled", "/v1/records",
               "/v1/students/renamed", "/v1/status", "/v1/inbox", "/v1/inbox/file", "/v1/sheets", "/v1/sheets/layout",
               "/v1/paper", "/v1/paper/student", "/v1/reconcile", "/v1/evidence", "/v1/evidence/list", "/v1/evidence/verify",
               "/v1/sheets/print", "/v1/sheets/scanfile", "/v1/paper/image", "/v1/evidence/file", "/v1/evidence/sign"}
VIEW_OK_RE = re.compile(r"^/v1/records/\d+$")
DESKTOP_ONLY = {"/v1/inbox/path", "/v1/inbox/archive", "/v1/inbox/tool", "/v1/pair/code",
                "/v1/inbox/need-transcript", "/v1/inbox/transcript"}                  # F8：语音补转只给本机课达助手
# F8：手机那条路（课达助手 18843 转来）
F8_PATHS = {"/v1/marks", "/v1/marks/save", "/v1/inbox/upload", "/v1/inbox/need-transcript", "/v1/inbox/transcript",
            "/v1/sheets/upload", "/v1/paper/add"}
VIEW_403 = "这台设备只能看"
DESKTOP_403 = "只有本机课达助手能调这个接口"
# 3.3.0 引擎备课：三个接口都不进 VIEW_OK_GET，只能看的设备读写都是 403
PREP_PATHS = {"/v1/prep", "/v1/prep/decide", "/v1/prep/release"}
MANAGE_ONLY = {"/v1/pair/devices", "/v1/pair/requests", "/v1/pair/decide", "/v1/pair/revoke"}   # 桌面、管理钥匙能调（S6）
MANAGE_403 = "这台设备不能管理设备（要「管理」钥匙）"


def log_path(path: str) -> str:
    """写日志的路径：申请号不进日志。"""
    return re.sub(r"^/v1/pair/request/[^/]+", "/v1/pair/request/*", path)
UPLOAD_MAX_DEFAULT = 2 * 1024 ** 3
LOCK = threading.Lock()  # 动作一个一个做（来源标记、结果收集都是全局的）

# 接口 → (命令前缀, 位置参数名, 允许的选项名, 列表型选项名)。参数名用下划线或短横线都行。
ROUTES: Dict[Tuple[str, str], Tuple[List[str], List[str], List[str], List[str]]] = {
    ("GET", "/v1/today"): (["today"], [], ["date"], []),
    ("GET", "/v1/students"): (["student", "list"], [], [], []),
    ("POST", "/v1/students/add"): (["student", "add"], ["names"], [], []),
    ("POST", "/v1/students/pause"): (["student", "pause"], ["name"], ["date"], []),
    ("POST", "/v1/students/resume"): (["student", "resume"], ["name"], [], []),
    ("GET", "/v1/gaps"): (["gaps", "list"], [], ["student", "since"], []),
    ("POST", "/v1/gaps/resolve"): (["gaps", "resolve"], ["student"], ["date", "time", "status"], []),
    ("GET", "/v1/schedule"): (["schedule", "show"], [], ["week"], []),
    ("POST", "/v1/schedule/add"): (["schedule", "add"], [], ["day", "start", "end", "teacher", "units", "name"], ["student"]),
    ("POST", "/v1/schedule/move"): (["schedule", "move"], ["course"], ["day", "start", "end", "teacher"], []),
    ("POST", "/v1/schedule/remove"): (["schedule", "remove"], ["course"], [], []),
    ("GET", "/v1/schedule/fixed"): (["schedule", "fixed"], [], [], []),
    ("POST", "/v1/schedule/set"): (["schedule", "set"], [], ["rows", "revision"], []),
    ("POST", "/v1/schedule/week-set"): (["schedule", "week-set"], [], ["week", "ops", "revision"], []),
    ("POST", "/v1/schedule/week-change"): (["schedule", "week-change"], [],
                                           ["week", "type", "course", "day", "start", "end", "teacher", "units", "name", "note"], ["student"]),
    ("POST", "/v1/hours/attend"): (["hours", "attend"], ["student"], ["date", "units", "time", "course", "teacher", "note"], []),
    ("POST", "/v1/hours/leave"): (["hours", "leave"], ["student"], ["date", "units", "time", "course", "teacher", "note"], []),
    ("POST", "/v1/hours/noshow"): (["hours", "noshow"], ["student"], ["date", "units", "time", "course", "teacher", "note"], []),
    ("POST", "/v1/hours/pay"): (["hours", "pay"], ["student"], ["units", "date", "note", "money"], []),
    ("POST", "/v1/hours/opening"): (["hours", "opening"], ["student"], ["units", "date", "note"], []),
    ("POST", "/v1/hours/adjust"): (["hours", "adjust"], ["student"], ["units", "date", "note"], []),
    ("POST", "/v1/hours/void"): (["hours", "void"], ["tx"], ["note"], []),
    ("GET", "/v1/hours/balance"): (["hours", "balance"], ["student?"], [], []),
    ("GET", "/v1/hours/history"): (["hours", "history"], ["student"], [], []),
    ("GET", "/v1/hours/renew-soon"): (["hours", "renew-soon"], [], [], []),
    ("GET", "/v1/hours/makeup-due"): (["hours", "makeup-due"], [], [], []),
    # F6：课时管理页
    ("GET", "/v1/hours/book"): (["hours", "book"], [], [], []),          # 账本总览（hours 的 book 就是课时管理页那张总表）
    ("GET", "/v1/hours/changes"): (["hours", "changes"], ["student?"], [], []),
    ("GET", "/v1/packages"): (["package", "list"], [], ["student"], []),
    ("POST", "/v1/packages/delete"): (["package", "delete"], ["id"], ["student"], []),
    ("POST", "/v1/packages/sync"): (["package", "sync"], [], [], []),
    ("POST", "/v1/students/rename"): (["student", "rename"], ["from", "to"], [], []),
    ("POST", "/v1/students/merge"): (["student", "merge"], ["from", "to"], [], []),
    ("POST", "/v1/students/remove"): (["student", "remove"], ["name"], [], []),
    ("GET", "/v1/gaps/student"): (["gaps", "student"], ["name"], [], []),
    ("GET", "/v1/gaps/overview"): (["gaps", "overview"], [], [], []),
    ("GET", "/v1/schedule/cancelled"): (["schedule", "cancelled"], [], ["from", "to"], []),
    ("POST", "/v1/records"): (["record", "add"], [], ["student", "date", "body"], []),
    ("GET", "/v1/records"): (["record", "list"], [], ["student", "date", "since"], []),
    ("GET", "/v1/students/renamed"): (["student", "renamed"], [], [], []),
}


# F6：正文整个当 JSON 交给命令（--json），或者某个字段当 JSON 数组（--items）
JSON_ROUTES: Dict[Tuple[str, str], List[str]] = {
    ("POST", "/v1/trial/save"): ["audition", "save"],
    ("POST", "/v1/trial/cancel"): ["audition", "cancel"],
    ("POST", "/v1/hours/record"): ["hours", "record"],
    ("POST", "/v1/hours/edit"): ["hours", "edit"],
    ("POST", "/v1/packages/save"): ["package", "save"],
    ("POST", "/v1/students/enroll"): ["student", "enroll"],
    ("POST", "/v1/gaps/restart"): ["gaps", "restart"],
}
FLAG_ROUTES = {"/v1/packages/sync", "/v1/students/merge"}   # 正文里可带 dry_run: true


F13_GET = {"/v1/inbox", "/v1/inbox/file", "/v1/inbox/path", "/v1/inbox/archive", "/v1/camera",
           "/v1/camera/file", "/v1/pair/devices", "/v1/pair/requests"}
F13_POST = {"/v1/inbox/status", "/v1/inbox/reassign", "/v1/inbox/missing", "/v1/inbox/edit", "/v1/inbox/card", "/v1/inbox/sent",
            "/v1/inbox/unsend", "/v1/camera/scan", "/v1/camera/import", "/v1/pair/decide", "/v1/pair/revoke",
            "/v1/pair/code", "/v1/inbox/tool"}


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def build_argv(spec, params: Dict[str, Any]) -> List[str]:
    prefix, pos, opts, lists = spec
    params = {k.replace("-", "_"): v for k, v in params.items()}
    known = {p.rstrip("?") for p in pos} | set(opts) | set(lists)
    extra = sorted(set(params) - known)
    if extra:
        raise HttpError(400, f"不认识的参数：{'、'.join(extra)}")
    argv = list(prefix)
    for p in pos:
        name = p.rstrip("?")
        v = params.get(name)
        if v in (None, ""):
            if p.endswith("?"):
                continue
            raise HttpError(400, f"缺参数：{name}")
        argv += [str(x) for x in v] if isinstance(v, list) else [str(v)]
    for o in opts:
        if params.get(o) not in (None, ""):
            argv += ["--" + o, str(params[o])]
    for o in lists:
        v = params.get(o)
        if v in (None, "", []):
            continue
        for x in (v if isinstance(v, list) else [v]):
            argv += ["--" + o, str(x)]
    return argv


class Service:
    """一个服务实例：数据文件夹、日志、上传上限。"""

    def __init__(self, data: Path, real: bool = False, upload_max: Optional[int] = None):
        self.data = Path(data)
        self.real = real
        self.upload_max = upload_max if upload_max is not None else int(os.environ.get("LESSONS_UPLOAD_MAX") or UPLOAD_MAX_DEFAULT)
        self.started = time.time()
        self.log = net.make_logger(self.data / "logs")
        self.uploads = self.data / "uploads"
        self.port = DEFAULT_PORT
        self._host: Optional[str] = None

    def host_name(self) -> Optional[str]:
        if self._host is None:
            try:
                import subprocess
                self._host = subprocess.check_output(["/usr/sbin/scutil", "--get", "LocalHostName"], text=True, timeout=3).strip() + ".local"
            except Exception:  # noqa: BLE001
                self._host = ""
        return self._host or None

    def log_tail(self, n: int = 15) -> List[str]:
        """服务日志最后 n 行（日志里本来就不写钥匙、Authorization、申请号）。"""
        f = self.data / "logs" / "serve.log"
        try:
            with open(f, "rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 8000))
                lines = fh.read().decode("utf-8", "ignore").splitlines()[-n:]
        except OSError:
            return []
        return [re.sub(r"/v1/pair/request/[A-Za-z0-9_-]+", "/v1/pair/request/*", x) for x in lines]

    def pair_code(self, c) -> Dict[str, Any]:
        """出 6 位配对码 + 二维码文字（同 pair new；不写二维码文件）。"""
        tls = self.data / "tls"
        host = net.lan_ip()
        fp = net.fingerprint(net.cert_paths(tls)[0])
        r = pairing.new_code(c)
        text = f"bedrock-lessons://pair?host={host}&port={self.port}&fp={fp}&code={r['code']}"
        import base64
        import qr
        png = base64.b64encode(qr.to_png(qr.make(text))).decode("ascii")
        return {"code": r["code"], "expires_at": r["expires_at"], "ttl_seconds": r["ttl_seconds"], "host": host, "port": self.port,
                "fingerprint": fp, "text": text, "png": png}

    def conn(self) -> sqlite3.Connection:
        # F6：mode=rw——库被删、被挪走时报错，不自己建一个空库顶上
        c = sqlite3.connect("file:%s?mode=rw" % urllib.parse.quote(str(self.data / "lessons.db")), uri=True,
                            isolation_level=None, timeout=float(os.environ.get("LESSONS_DB_TIMEOUT") or 5))
        c.row_factory = sqlite3.Row
        return c


def make_handler(svc: Service):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lessons/" + VERSION
        protocol_version = "HTTP/1.1"

        def setup(self):
            # TLS 握手放在每个连接自己的线程里，明文或卡住的连接不拖住别人
            self.request.settimeout(30)
            if isinstance(self.request, ssl.SSLSocket):
                self.request.do_handshake()
            super().setup()

        def log_message(self, fmt, *args):  # 不用默认的 stderr
            pass

        # ---- 小工具 ----
        def reply(self, status: int, obj: Any, close: bool = False) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)
            self._status = status

        def fail(self, status: int, msg: str, close: bool = False) -> None:
            self.reply(status, {"ok": False, "error": msg}, close)

        def read_json(self) -> Dict[str, Any]:
            n = self.headers.get("Content-Length")
            if n is None:
                if self.command == "POST":
                    raise HttpError(411, "要带 Content-Length")
                return {}
            n = int(n)
            if n > BIG_JSON.get(urllib.parse.urlsplit(self.path).path.rstrip("/"), JSON_LIMIT):
                self.close_connection = True
                raise HttpError(413, "请求太大")
            raw = self.rfile.read(n) if n else b""
            if not raw.strip():
                return {}
            try:
                v = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise HttpError(400, "请求正文不是 JSON")
            if not isinstance(v, dict):
                raise HttpError(400, "请求正文要是 JSON 对象")
            return v

        def bearer(self) -> str:
            h = self.headers.get("Authorization", "")
            return h[7:].strip() if h.lower().startswith("bearer ") else ""

        # ---- 入口 ----
        def do_GET(self):
            self.route()

        def do_POST(self):
            self.route()

        def route(self):
            self._status = 0
            u = urllib.parse.urlsplit(self.path)
            path = u.path.rstrip("/") or "/"
            try:
                if not net.is_allowed_source(self.client_address[0]):
                    raise HttpError(403, "只接受同一个 Wi-Fi（本机和私网）的连接")
                self.dispatch(path, dict(urllib.parse.parse_qsl(u.query)))
            except HttpError as e:
                self.fail(e.status, e.message, close=e.status in (411, 413))
            except LessonsError as e:
                self.fail({core.EXIT_INPUT: 400, 3: 403, core.EXIT_CONFLICT: 409, 41: 413, 44: 404, 49: 409, 47: 507, 48: 400,
                           prep.EXIT_UNSENT: 502}.get(e.code, 500), e.message,
                          close=e.code in (41, 47, 48))
            except sqlite3.OperationalError as e:
                if "locked" in str(e) or "busy" in str(e):
                    self.fail(503, "库正忙，稍后再试")
                elif "readonly" in str(e):
                    self.fail(503, "新课达账本是只读的，写不进去（看看 lessons.db 的权限）")
                elif "unable to open" in str(e):
                    self.fail(503, "新课达账本打不开（lessons.db 不在或没权限）")
                elif "disk" in str(e) and "full" in str(e):
                    self.fail(503, "磁盘满了，新课达账本写不进去")
                else:
                    svc.log.info("db error %s", e)
                    self.fail(500, "数据库错误")
            except (ConnectionError, ssl.SSLError, socket.timeout):
                self.close_connection = True
            except Exception as e:  # noqa: BLE001
                svc.log.info("error %r", e)
                self.fail(500, "服务出错了")
            finally:
                svc.log.info("%s %s %s -> %s", self.client_address[0], self.command, log_path(path), self._status)

        def dispatch(self, path: str, query: Dict[str, str]):
            if path == "/v1/ping" and self.command == "GET":
                return self.reply(200, {"ok": True, "version": VERSION})
            if path == "/v1/pair" and self.command == "POST":
                body = self.read_json()
                c = svc.conn()
                try:
                    r = pairing.redeem(c, str(body.get("code", "")), str(body.get("name", "")))
                finally:
                    c.close()
                svc.log.info("paired phone %s", r["no"])
                return self.reply(200, {"ok": True, "no": r["no"], "name": r["name"], "key": r["key"], "role": r["role"]})
            if path == "/v1/pair/request" and self.command == "POST":     # F13：别的电脑申请（不要钥匙）
                body = self.read_json()
                if set(body) - {"name"}:
                    raise HttpError(400, "不认识的参数：" + "、".join(sorted(set(body) - {"name"})))
                with LOCK:
                    c = svc.conn()
                    try:
                        r = pairing.request(c, body.get("name"))
                    finally:
                        c.close()
                return self.reply(200, {"ok": True, "data": r})
            m = re.fullmatch(r"/v1/pair/request/([A-Za-z0-9_-]{1,64})", path)
            if m and self.command == "GET":                                 # F13：申请方来取结果（rid + secret）
                with LOCK:
                    c = svc.conn()
                    try:
                        r = pairing.take(c, m.group(1), self.headers.get("X-Pair-Secret") or "")
                    finally:
                        c.close()
                if r.get("status") == "approved":
                    svc.log.info("paired device %s (%s)", r["no"], r["role"])
                return self.reply(200, {"ok": True, "data": r})
            # 其余都要钥匙
            c = svc.conn()
            try:
                phone = pairing.authenticate(c, self.bearer())
            finally:
                c.close()
            if phone is None:
                raise HttpError(401, "没有配对或钥匙不对")
            role = pairing.role_of(phone)
            self.hide_trial_memo = role == "view"
            source = ("desktop:" if role == "desktop" else "phone:") + str(phone["no"])
            if role == "view" and not (self.command == "GET" and (path in VIEW_OK_GET or VIEW_OK_RE.match(path))):
                raise HttpError(403, VIEW_403)
            if (path in DESKTOP_ONLY or path.startswith("/v1/camera")) and role != "desktop":
                raise HttpError(403, DESKTOP_403)
            if path in MANAGE_ONLY and role not in pairing.MANAGERS:
                raise HttpError(403, MANAGE_403)
            if path == "/v1/status" and self.command == "GET":
                return self.reply(200, dict({"ok": True, "version": VERSION, "db": "真库" if svc.real else "测试库",
                                             "phone": phone["no"], "uptime_seconds": int(time.time() - svc.started)},
                                            **self.status_more(role == "desktop")))
            if path in F8_PATHS:
                return self.f8(path, query, source, phone["no"])
            if path in PREP_PATHS:
                return self.prep_api(path, query, source)
            if path.startswith(("/v1/inbox", "/v1/camera", "/v1/pair/")):
                return self.f13(path, query, source)
            m = re.fullmatch(r"/v1/records/(\d+)/files", path)
            if m and self.command == "POST":
                return self.upload(int(m.group(1)), phone["no"], source)
            m = re.fullmatch(r"/v1/records/(\d+)", path)
            if m and self.command == "GET":
                return self.run(["record", "show", m.group(1)], source)
            if path.startswith(("/v1/sheets", "/v1/paper", "/v1/reconcile", "/v1/evidence")):
                return self.f12(path, query, source)
            jr = JSON_ROUTES.get((self.command, path))
            if jr is not None:
                return self.run(jr + ["--json", json.dumps(self.read_json(), ensure_ascii=False)], source)
            if self.command == "POST" and path == "/v1/records/set":
                # F7：今天页那格上课内容；正文 {student,date,body} 原样交给 record set --json（三个都要是文字）
                b = self.read_json()
                extra = sorted(set(b) - {"student", "date", "body", "expected"})
                if extra:
                    raise HttpError(400, "不认识的参数：" + "、".join(extra))
                for k in ("student", "date", "body"):
                    if not isinstance(b.get(k), str):
                        raise HttpError(400, ("缺参数：%s" if k not in b else "%s 要是文字") % k)
                return self.run(["record", "set", "--json", json.dumps(b, ensure_ascii=False)], source)
            if self.command == "GET" and path == "/v1/records" and "include_cleared" in query:
                q = dict(query)
                if q.pop("include_cleared") not in ("1", "true"):
                    raise HttpError(400, "include_cleared 只能是 1")
                return self.run(build_argv(ROUTES[("GET", "/v1/records")], q) + ["--include-cleared"], source)
            if self.command == "POST" and path == "/v1/hours/batch":
                b = self.read_json()
                if set(b) - {"items"}:
                    raise HttpError(400, "不认识的参数：" + "、".join(sorted(set(b) - {"items"})))
                if not isinstance(b.get("items"), list):
                    raise HttpError(400, "items 要是 JSON 数组")
                return self.run(["hours", "batch", "--items", json.dumps(b["items"], ensure_ascii=False)], source)
            if self.command == "POST" and path == "/v1/gaps/resolve-batch":
                b = self.read_json()
                if set(b) - {"student", "items"}:
                    raise HttpError(400, "不认识的参数：" + "、".join(sorted(set(b) - {"student", "items"})))
                if not isinstance(b.get("student"), str) or not b["student"]:
                    raise HttpError(400, "缺参数：student")
                if not isinstance(b.get("items"), list):
                    raise HttpError(400, "items 要是 JSON 数组")
                return self.run(["gaps", "resolve-batch", "--student", b["student"], "--items",
                                 json.dumps(b["items"], ensure_ascii=False)], source)
            spec = ROUTES.get((self.command, path))
            if spec is None:
                raise HttpError(404, "没有这个接口")
            if path in FLAG_ROUTES:
                params = self.read_json()
                dry = params.pop("dry_run", False)
                if dry not in (True, False):
                    raise HttpError(400, "dry_run 要是 true 或 false")
                for k, v in params.items():
                    if not isinstance(v, str):
                        raise HttpError(400, f"{k} 要是文字")
                argv = build_argv(spec, params)
                return self.run(argv + (["--dry-run"] if dry else []), source)
            params = dict(query) if self.command == "GET" else self.read_json()
            if self.command == "GET":
                params = dict(params)
            elif path in ("/v1/students/rename", "/v1/students/remove", "/v1/packages/delete"):
                for k, v in params.items():     # F6：这几个的参数都是文字或整数，别的类型（数组、对象、true）不收
                    if isinstance(v, bool) or not isinstance(v, (str, int)):
                        raise HttpError(400, f"{k} 的类型不对")
            create = False
            if path in ("/v1/schedule/set", "/v1/schedule/week-set"):
                # 课程管理页：rows / ops 是 JSON 数组，原样转成命令行的 JSON 字符串；create_students 是开关
                create = params.pop("create_students", False)
                if create not in (True, False):
                    raise HttpError(400, "create_students 要是 true 或 false")
                for k in ("rows", "ops"):
                    if k in params:
                        if not isinstance(params[k], list):
                            raise HttpError(400, f"{k} 要是 JSON 数组")
                        params[k] = json.dumps(params[k], ensure_ascii=False)
                if not params.get("revision"):
                    raise HttpError(400, "要带 revision（先读一次课表）")
            argv = build_argv(spec, params)
            if create:
                argv.append("--create-students")
            return self.run(argv, source)

        # ---- F12：签课表、纸质课表、理账、证据（和命令行同一套 sheets.py） ----
        def f12(self, path: str, query: Dict[str, str], source: str):
            G = {"/v1/sheets": lambda c, q: sheets.sheets_list(c),
                 "/v1/sheets/layout": lambda c, q: sheets.layout_cells(c, q.get("id")),
                 "/v1/paper": lambda c, q: sheets.paper_list(c),
                 "/v1/paper/student": lambda c, q: sheets.paper_student(c, q.get("name")),
                 "/v1/reconcile": lambda c, q: sheets.reconcile_list(c),
                 "/v1/evidence": lambda c, q: sheets.evidence_show(c, q.get("tx")),
                 "/v1/evidence/list": lambda c, q: sheets.evidence_list(c, q.get("student"), q.get("since") or None),
                 "/v1/evidence/verify": lambda c, q: sheets.evidence_verify(c)}
            B = {"/v1/sheets/print": lambda c, q: (sheets.print_html(c, q.get("id"), q.get("lang") or "zh").encode("utf-8"), "text/html; charset=utf-8"),
                 "/v1/sheets/scanfile": lambda c, q: sheets.scanfile(c, q.get("name")),
                 "/v1/paper/image": lambda c, q: sheets.paper_image(c, q.get("w"), q.get("f")),
                 "/v1/evidence/file": lambda c, q: sheets.read_ev(c, q.get("sha")),
                 "/v1/evidence/sign": lambda c, q: self.sign_bytes(c, q.get("f"))}
            P = {"/v1/sheets/generate": lambda c, b: sheets.generate(c, b.get("week")),
                 "/v1/sheets/stash": sheets.stash, "/v1/sheets/scanned": sheets.scanned,
                 "/v1/sheets/review": sheets.get_review, "/v1/sheets/ack": sheets.acknowledge,
                 "/v1/sheets/rename": sheets.rename_row, "/v1/sheets/archive": sheets.archive_sheet,
                 "/v1/sheets/topaper": sheets.to_paper, "/v1/sheets/commit": sheets.commit,
                 "/v1/paper/file": sheets.paper_file, "/v1/paper/restore": sheets.paper_restore,
                 "/v1/reconcile/apply": sheets.reconcile_apply, "/v1/reconcile/undo": sheets.reconcile_undo}
            if self.command == "GET" and (path in G or path in B):
                with LOCK:
                    old = dict(core.CURRENT)
                    core.CURRENT["source"] = source
                    c = core.connect(create=False)
                    try:
                        if path in G:
                            data = G[path](c, query)
                        else:
                            raw, ct = B[path](c, query)
                    finally:
                        c.close()
                        core.CURRENT.update(old)
                if path in G:
                    return self.reply(200, {"ok": True, "data": data})
                return self.reply_bytes(raw, ct)
            if self.command == "POST" and path in P:
                body = self.read_json()
                with LOCK:
                    old = dict(core.CURRENT)
                    core.CURRENT["source"] = source
                    c = core.connect(create=False)
                    try:
                        data = P[path](c, body)
                    finally:
                        c.close()
                        core.CURRENT.update(old)
                return self.reply(200, {"ok": True, "data": data})
            if path in G or path in B or path in P:
                raise HttpError(405, "方法不对")
            raise HttpError(404, "没有这个接口")

        # ---- F8：手机那条路（和命令行同一套 phone.py） ----
        def f8(self, path: str, query: Dict[str, str], source: str, phone_no: int):
            def under(fn):
                with LOCK:
                    old = dict(core.CURRENT)
                    core.CURRENT["source"] = source
                    c = core.connect(create=False)
                    try:
                        return fn(c)
                    finally:
                        c.close()
                        core.CURRENT.update(old)

            def ok(data):
                return self.reply(200, {"ok": True, "data": data})

            def keys(b, allowed):
                extra = sorted(set(b) - set(allowed))
                if extra:
                    raise HttpError(400, "不认识的参数：" + "、".join(extra))
                return b
            if path == "/v1/marks":
                if self.command != "GET":
                    raise HttpError(405, "方法不对")
                keys(query, ("since",))
                return ok(under(lambda c: phone.marks_list(c, query.get("since") or None)))
            if path == "/v1/inbox/need-transcript":
                if self.command != "GET":
                    raise HttpError(405, "方法不对")
                return ok(under(phone.need_transcript))
            if self.command != "POST":
                raise HttpError(405, "方法不对")
            if path == "/v1/inbox/upload":
                return self.phone_upload(source)
            b = self.read_json()
            if path == "/v1/marks/save":
                keys(b, ("id", "students", "course", "week", "start", "end", "remove", "by"))
                return ok(under(lambda c: phone.marks_save(c, b)))
            if path == "/v1/inbox/transcript":
                keys(b, ("id", "text"))
                return ok(under(lambda c: phone.transcript(c, b.get("id"), b.get("text"))))
            if path == "/v1/sheets/upload":
                keys(b, ("filename", "data"))
                return ok(under(lambda c: phone.sheet_upload(c, b)))
            if path == "/v1/paper/add":
                keys(b, ("filename", "data"))
                return ok(under(lambda c: phone.paper_add(c, b)))
            raise HttpError(404, "没有这个接口")

        # ---- 3.3.0：引擎备课（和命令行同一套 prep.py） ----
        def prep_api(self, path: str, query: Dict[str, str], source: str):
            def ok(data):
                return self.reply(200, {"ok": True, "data": data})

            def keys(b, allowed):
                extra = sorted(set(b) - set(allowed))
                if extra:
                    raise HttpError(400, "不认识的参数：" + "、".join(extra))
                return b

            def read(fn):
                """读不占服务的全局锁；开一个读事务，这一次读到的是同一个时刻的。"""
                c = core.connect(create=False)
                try:
                    c.execute("BEGIN")
                    try:
                        return fn(c)
                    finally:
                        if c.in_transaction:
                            c.execute("ROLLBACK")
                finally:
                    c.close()
            if path == "/v1/prep":
                if self.command != "GET":
                    raise HttpError(405, "方法不对")
                keys(query, ("date",))
                r = read(lambda c: prep.visible(c, query.get("date") or None, urls=True))
                return ok({"date": r["date"], "items": r["items"]})
            if self.command != "POST":
                raise HttpError(405, "方法不对")
            b = self.read_json()
            if path == "/v1/prep/decide":
                # 点头只转达给本机引擎，课达自己什么都不改；等引擎回话时不占服务的锁
                req = read(lambda c: prep.decide_check(c, b))
                return ok(prep.decide_send(req))
            keys(b, ("id",))
            with LOCK:
                old = dict(core.CURRENT)
                core.CURRENT["source"] = source
                c = core.connect(create=False)
                try:
                    r = prep.release(c, b.get("id"))
                finally:
                    c.close()
                    core.CURRENT.update(old)
            return ok(r)

        def phone_upload(self, source: str):
            """手机直传收件箱：头先核完，正文边收边写临时文件、核 sha256；进库那一下才占服务的锁。"""
            cl = self.headers.get("Content-Length")
            if cl is None:
                raise HttpError(411, "上传要带 Content-Length")
            try:
                size = int(cl)
            except ValueError:
                raise HttpError(400, "Content-Length 不对")
            try:
                plan = phone.upload_plan(dict(self.headers.items()), size, svc.upload_max)
            except LessonsError:
                self.close_connection = True
                raise
            try:
                tmp, sha = phone.receive(self.rfile, size, plan)
            except LessonsError:
                self.close_connection = True
                raise
            with LOCK:
                old = dict(core.CURRENT)          # 在锁里存：锁外存会把别的请求正用着的来源存下来、还原时留在全局（并发上传测出来的）
                core.CURRENT["source"] = source
                c = core.connect(create=False)
                try:
                    r = phone.land_upload(c, tmp, sha, size, plan)
                finally:
                    c.close()
                    core.CURRENT.update(old)
            return self.reply(200, {"ok": True, "data": r})

        # ---- F13：收件箱、归档、相机、设备审批（和命令行同一套 inbox.py / pairing.py） ----
        def status_more(self, desktop: bool) -> Dict[str, Any]:
            c = svc.conn()
            try:
                devs = pairing.list_phones(c)
                snaps = sorted((svc.data / "snapshots").glob("*")) if (svc.data / "snapshots").is_dir() else []
                out = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(svc.started)),
                       "host": svc.host_name(), "lan_ip": net.lan_ip(), "port": svc.port,
                       "connected": [d["name"] for d in devs if d["online"] and d["role"] != "desktop"],
                       "paired": [{"no": d["no"], "name": d["name"], "role": d["role"], "paired_at": d["paired_at"]}
                                  for d in devs if d["active"]],
                       "data": dict(inbox.data_counts(c), snapshots=len(snaps),
                                last_snapshot=time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(snaps[-1].stat().st_mtime)) if snaps else None,
                                folder=str(svc.data)),
                       "log": svc.log_tail() if desktop else []}
            finally:
                c.close()
            return out

        def f13(self, path: str, query: Dict[str, str], source: str):
            cmd = self.command

            def conn():
                return core.connect(create=False)

            def under(fn):
                with LOCK:
                    old = dict(core.CURRENT)
                    core.CURRENT["source"] = source
                    c = conn()
                    try:
                        return fn(c)
                    finally:
                        c.close()
                        core.CURRENT.update(old)

            def under_read(fn):
                """F16：读不占服务的全局锁（它是给写的来源标记、结果收集用的）。以前一个写请求在等被别人占着的库（最多 5 秒），后面的读全跟着排队。
                开一个读事务，这一次读到的东西是同一个时刻的。"""
                c = conn()
                try:
                    c.execute("BEGIN")
                    try:
                        return fn(c)
                    finally:
                        if c.in_transaction:
                            c.execute("ROLLBACK")
                finally:
                    c.close()

            def ok(data):
                return self.reply(200, {"ok": True, "data": data})

            def body_keys(b, allowed):
                extra = sorted(set(b) - set(allowed))
                if extra:
                    raise HttpError(400, "不认识的参数：" + "、".join(extra))
                return b
            if cmd == "GET":
                if path == "/v1/inbox":
                    q = body_keys(dict(query), ("student", "status", "since"))
                    return ok(under_read(lambda c: inbox.listing(c, q.get("student") or None, q.get("status") or None, q.get("since") or None)))
                if path in ("/v1/inbox/file", "/v1/inbox/path"):
                    if "card" in query and path == "/v1/inbox/path":
                        return ok(under_read(lambda c: inbox.card_file(c, query.get("card"))))
                    edited = query.get("edited") in ("1", "true")
                    info = under_read(lambda c: inbox.file_of(c, query.get("id"), edited))
                    if path == "/v1/inbox/path":
                        return ok(info)
                    return self.send_path(Path(info["path"]), info["mime"])
                if path == "/v1/inbox/archive":
                    with closing(conn()) as c:
                        info = inbox.archive_path(c, query.get("key"))
                    return ok(info)
                if path == "/v1/camera":
                    return ok(under_read(inbox.camera_list))
                if path == "/v1/camera/file":
                    p = inbox.camera_file(query.get("volume"), query.get("path"))
                    return self.send_path(p, inbox.mime(inbox.ext_of(p.name)))
                if path == "/v1/pair/devices":
                    return ok(under_read(pairing.list_phones))
                if path == "/v1/pair/requests":
                    return ok(under_read(pairing.open_requests))
                raise HttpError(404 if path not in F13_POST else 405, "没有这个接口" if path not in F13_POST else "方法不对")
            if cmd != "POST":
                raise HttpError(405, "方法不对")
            if path not in F13_POST:
                raise HttpError(404 if path not in F13_GET else 405, "没有这个接口" if path not in F13_GET else "方法不对")
            b = self.read_json()
            if path == "/v1/inbox/status":
                body_keys(b, ("ids", "status"))
                return ok(under(lambda c: inbox.set_status(c, b.get("ids"), b.get("status"))))
            if path == "/v1/inbox/reassign":
                body_keys(b, ("ids", "student", "students"))
                return ok(under(lambda c: inbox.reassign(c, b.get("ids"), b.get("student"), b.get("students"))))
            if path == "/v1/inbox/missing":
                body_keys(b, ("key", "status", "reason", "clear"))
                if b.get("clear") not in (None, True, False):
                    raise HttpError(400, "clear 要是 true 或 false")
                return ok(under(lambda c: inbox.mark_missing(c, b.get("key"), b.get("status"), b.get("reason"), bool(b.get("clear")))))
            if path == "/v1/inbox/edit":
                body_keys(b, ("id", "rotate", "start", "end"))
                return ok(under(lambda c: inbox.apply_edit(c, b.get("id"), b.get("rotate", 0), b.get("start", 0), b.get("end"))))
            if path == "/v1/inbox/card":
                body_keys(b, ("key", "image"))
                img = b.get("image")
                if not isinstance(img, str) or not img.startswith("data:image/jpeg;base64,"):
                    raise HttpError(400, "卡片内容不对")
                import base64
                import binascii
                try:
                    raw = base64.b64decode(img.split(",", 1)[1], validate=True)
                except (binascii.Error, ValueError):
                    raise HttpError(400, "卡片内容不对")
                return ok(under(lambda c: inbox.save_card(c, b.get("key"), raw)))
            if path == "/v1/inbox/sent":
                body_keys(b, ("key", "text"))
                return ok(under(lambda c: inbox.sent(c, b.get("key"), b.get("text") or "")))
            if path == "/v1/inbox/unsend":
                body_keys(b, ("key",))
                return ok(under(lambda c: inbox.unsend(c, b.get("key"))))
            if path == "/v1/camera/scan":
                body_keys(b, ("volume", "offset"))
                return ok(under(lambda c: inbox.camera_scan(c, b.get("volume"), b.get("offset", 0))))
            if path == "/v1/camera/import":
                body_keys(b, ("volume", "items"))
                vol, plan = under(lambda c: inbox.camera_plan(c, b.get("volume"), b.get("items")))
                inbox.camera_start(plan)
                threading.Thread(target=inbox.camera_copy_all, args=(conn, plan, source), daemon=True).start()
                return ok({k: v for k, v in inbox.JOB.items()})
            if path == "/v1/pair/decide":
                body_keys(b, ("rid", "decision"))
                return ok(under(lambda c: pairing.decide(c, b.get("rid"), b.get("decision"), source)))
            if path == "/v1/pair/revoke":
                body_keys(b, ("no",))
                no = b.get("no")
                if isinstance(no, bool) or not isinstance(no, (int, str)) or not str(no).isdigit():
                    raise HttpError(400, "设备编号不对")
                return ok(under(lambda c: pairing.revoke(c, int(no), source)))
            if path == "/v1/pair/code":
                body_keys(b, ())
                return ok(under(lambda c: svc.pair_code(c)))
            if path == "/v1/inbox/tool":
                body_keys(b, ())
                return ok({"path": str(inbox.ensure_tool())})
            raise HttpError(404, "没有这个接口")

        def send_path(self, p: Path, ct: str) -> None:
            """回文件字节：支持 Range（bytes=a-b、bytes=-n；越界 416），nosniff。"""
            size = p.stat().st_size
            start, end, status = 0, size - 1, 200
            rng = self.headers.get("Range") or ""
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip())
            if rng and not m:
                raise HttpError(416, "Range 不对")
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", "bytes */%d" % size)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    self._status = 416
                    return
                status = 206
            self.send_response(status)
            self.send_header("Content-Type", ct)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if status == 206:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.end_headers()
            self._status = status
            if self.command == "HEAD":
                return
            with open(p, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left:
                    chunk = f.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def sign_bytes(self, c, f):
            """课时单的签字图：只认登记表里的签字图文件名（32 位十六进制 .png），不拼路径。"""
            if not isinstance(f, str):
                raise HttpError(400, "缺签字图名字")
            if not sheets.SIGN_NAME_RE.fullmatch(f):
                raise HttpError(404, "找不到签字图片")      # F16：名字不对和没登记一样是「找不到」，不读文件系统
            sha = sheets.name_sha(c, "sign_crop", f)
            if not sha:
                raise HttpError(404, "找不到签字图片")
            return sheets.read_ev(c, sha)

        def reply_bytes(self, raw: bytes, ct: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            self._status = 200

        def run(self, argv: List[str], source: str):
            with LOCK:
                data = lessons.run_capture(argv, source)
            if getattr(self, "hide_trial_memo", False) and isinstance(data, dict):
                for trial in data.get("trials", []):
                    trial.pop("memo", None)
            self.reply(200, {"ok": True, "data": data})

        # ---- 上传 ----
        def upload(self, note_id: int, phone_no: int, source: str):
            cl = self.headers.get("Content-Length")
            if cl is None:
                raise HttpError(411, "上传要带 Content-Length")
            try:
                size = int(cl)
            except ValueError:
                raise HttpError(400, "Content-Length 不对")
            if size < 0:
                raise HttpError(400, "Content-Length 不对")
            if size > svc.upload_max:
                raise HttpError(413, f"文件太大（上限 {svc.upload_max} 字节）")
            want = (self.headers.get("X-Sha256") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", want):
                self.close_connection = True
                raise HttpError(400, "要在头里带 X-Sha256（64 位小写十六进制）")
            fname = urllib.parse.unquote(self.headers.get("X-Filename") or "")
            c = svc.conn()
            try:
                if c.execute("SELECT 1 FROM notes WHERE id=?", (note_id,)).fetchone() is None:
                    self.close_connection = True
                    raise HttpError(400, f"没有这条课堂记录：{note_id}")
            finally:
                c.close()
            svc.uploads.mkdir(parents=True, exist_ok=True)
            tmp = svc.uploads / f".tmp-{secrets.token_hex(8)}"
            h = hashlib.sha256()
            got = 0
            try:
                with open(tmp, "wb") as f:
                    while got < size:
                        chunk = self.rfile.read(min(1 << 20, size - got))
                        if not chunk:
                            break
                        f.write(chunk)
                        h.update(chunk)
                        got += len(chunk)
                if got < size:
                    self.close_connection = True
                    raise HttpError(400, "上传中断，文件不全")
                real = h.hexdigest()
                if real != want:
                    raise HttpError(400, "文件的 sha256 对不上，没有保存")
                ext = re.sub(r"[^A-Za-z0-9]", "", os.path.splitext(fname)[1])[:8]
                final = svc.uploads / real[:2] / (real + ("." + ext.lower() if ext else ""))
                final.parent.mkdir(parents=True, exist_ok=True)
                os.replace(tmp, final)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
            with LOCK:
                c = svc.conn()
                try:
                    c.execute("BEGIN IMMEDIATE")
                    c.execute("INSERT OR IGNORE INTO note_files(note_id,path,sha256) VALUES(?,?,?)",
                              (note_id, str(final), real))
                    c.execute("INSERT INTO uploads(sha256,path,size,filename,note_id,phone_no,created_at) VALUES(?,?,?,?,?,?,?)",
                              (real, str(final), got, fname, note_id, phone_no, time.time()))
                    c.execute("COMMIT")
                finally:
                    c.close()
            self.reply(200, {"ok": True, "data": {"note": note_id, "path": str(final), "sha256": real, "size": got,
                                                  "source": source}})

    return Handler


class LessonsServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, tls: Optional[ssl.SSLContext]):
        self.tls = tls
        super().__init__(addr, handler)

    def get_request(self):
        sock, addr = super().get_request()
        if self.tls is not None:
            sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr

    def handle_error(self, request, client_address):  # 明文来访、握手失败都安静断开
        pass


def make_server(data: Path, host: str = "0.0.0.0", port: int = DEFAULT_PORT, real: bool = False,
                upload_max: Optional[int] = None, tls_dir: Optional[Path] = None) -> LessonsServer:
    svc = Service(data, real, upload_max)
    c = svc.conn()
    try:
        try:
            pairing.ensure_schema(c)
            core.ensure_schedule_schema(c)
            core.ensure_f6_schema(c)
            core.ensure_f7_schema(c)
            sheets.ensure_schema(c)
            inbox.ensure_schema(c)
            phone.ensure_schema(c)
            prep.ensure_schema(c)
            try:
                phone.sweep_tmp()                 # F8：上次被杀留下的半个上传
            except OSError:
                pass
        except sqlite3.OperationalError as e:   # F7：库只读时照样起来（不建表；读照回，写回 503）
            if "readonly" not in str(e):
                raise
    finally:
        c.close()
    tls_dir = tls_dir or (Path(data) / "tls")
    net.ensure_cert(tls_dir)
    srv = LessonsServer((host, port), make_handler(svc), net.server_context(tls_dir))
    svc.port = srv.server_address[1]
    srv.svc = svc  # type: ignore[attr-defined]
    srv.fingerprint = net.fingerprint(net.cert_paths(tls_dir)[0])  # type: ignore[attr-defined]
    return srv

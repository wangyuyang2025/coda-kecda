"""One web gateway and one loopback Rattle process, supervised together."""
import fcntl
import http.client
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from urllib.parse import urlsplit

import native_web
import sqlite_pipe

root = Path('/data')
db = root / 'lessons.db'
origin = os.environ['CODA_ORIGIN']
os.umask(0o077)


def initialize():
    if not db.exists():
        if any(p.name != '.lock' for p in root.iterdir()):
            sys.exit('数据卷非空但缺少账本，停止启动，请核对挂载')
        with sqlite3.connect(db) as conn:
            conn.executescript(Path('/app/runtime/empty.sql').read_text())
            conn.execute("INSERT INTO meta VALUES('web_instance',?)", (secrets.token_hex(16),))
    with sqlite3.connect(db) as conn:
        instance = conn.execute("SELECT value FROM meta WHERE key='web_instance'").fetchone()
        if not instance:
            sys.exit('无法识别此卷，请恢复原版或先迁移')
        return instance[0]


def approve(recover=False):
    if not db.exists():
        sys.exit('请先启动服务')
    with sqlite3.connect(db) as conn:
        if not recover and conn.execute("SELECT 1 FROM phones WHERE role='admin' AND revoked_at IS NULL").fetchone():
            print('已有管理设备，请在教务审批')
            return
    if recover and input('仅限站点所有者恢复管理权限，旧授权仍有效。输入 RECOVER 继续：')!='RECOVER':
        sys.exit('未更改授权')
    print('在浏览器点「申请使用」，保留该页面。')
    code = input('输入自己的管理设备刚刚显示的六位码：').strip()
    with sqlite3.connect(db, timeout=5) as conn:
        conn.execute('BEGIN IMMEDIATE')
        if not recover and conn.execute("SELECT 1 FROM phones WHERE role='admin' AND revoked_at IS NULL").fetchone():
            sys.exit('已有管理设备，请在教务审批')
        rows = conn.execute("""SELECT rid FROM pair_requests WHERE code6=? AND state='pending'
          AND expires_at>=unixepoch('subsec') AND name NOT LIKE 'AI · %'""", (code,)).fetchall()
        if conn.execute("SELECT 1 FROM pair_requests WHERE state='admin' AND expires_at>=unixepoch('subsec')").fetchone():
            sys.exit('已有待领取的管理授权，请等待该设备连上或申请过期')
        if len(rows)!=1 or not re.fullmatch('[0-9]{6}',code):
            sys.exit('申请不唯一或已失效，请重新核对')
        rid = rows[0][0]
        conn.execute("UPDATE pair_requests SET state='admin',decided_at=unixepoch('subsec') WHERE rid=?", (rid,))
        conn.execute("INSERT INTO pair_events(at,kind,rid,decision,source) VALUES(unixepoch('subsec'),'decide',?,'admin','cli')",(rid,))
    print('已批准，请保持申请页面打开')


def serve():
    if not (re.fullmatch(r'https://[a-z0-9.-]+(:[0-9]+)?',origin) or
            re.fullmatch(r'http://127\.0\.0\.1:[0-9]+',origin)):
        sys.exit('CODA_ORIGIN 请填 HTTPS 完整站点或 http://127.0.0.1:端口，不带末尾斜线')
    urlsplit(origin).port
    lock = (root/'.lock').open('a')
    fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
    instance = initialize()
    def connect():
        return http.client.HTTPConnection('127.0.0.1',18782,timeout=45)
    def ready(child):
        for _ in range(100):
            try:
                with socket.create_connection(('127.0.0.1',18782),timeout=1):
                    break
            except OSError:
                if child.poll() is not None:
                    sys.exit('Rattle 未能启动')
                time.sleep(.1)
        else:
            sys.exit('等待 Rattle 超时')
        gateway=native_web.build(18779,origin,root/'spool',connect,host='0.0.0.0')
        gateway.instance=instance
        threading.Thread(target=native_web.expire,args=(gateway,),daemon=True).start()
        threading.Thread(target=gateway.serve_forever,daemon=True).start()
        print(origin,flush=True)
    sys.exit(sqlite_pipe.run('/app/lesson',db,on_ready=ready) or 1)


if __name__=='__main__':
    if sys.argv[1:] in (['approve'],['setup']):
        approve()
    elif sys.argv[1:]==['recover-admin']:
        approve(recover=True)
    elif not sys.argv[1:]:
        serve()
    else:
        sys.exit('用法：service.py [approve|recover-admin]')

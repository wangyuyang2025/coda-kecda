"""老师从手机、平板或电脑进入课达。首次申请本机授权。获准后直接看今天的课。"""
from http.cookies import SimpleCookie
import contextlib
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import ai_api
import qr
import tempfile
import threading
import time
from urllib.parse import urlsplit, parse_qs, urlencode

WEB = Path(__file__).resolve().parents[1] / 'web'
ROUTES = {'/':'today', '/week':'week', '/hours':'hours', '/admin':'admin'}
ASSETS = {'/offline-sw.js':'offline-sw.js','/offline.js':'offline.js','/classroom.js':'classroom.js', '/native.js':'native.js', '/queue.js':'queue.js',
          '/app.webmanifest':'app.webmanifest', '/icon.png':'手机网页图标.png',
          '/icon.svg':'icon.svg'}
TYPES = {'.js':'application/javascript', '.webmanifest':'application/manifest+json',
         '.png':'image/png', '.svg':'image/svg+xml'}
ALLOWED = re.compile(r'/v1/(status|students(/(add|enroll|pause|resume|remove|rename))?|'
                     r'pair(/(requests|decide|devices|revoke|request(/[a-zA-Z0-9_-]+)?))?|'
                     r'today|schedule(/(fixed|set|week-set))?|trial/(save|cancel)|'
                     r'hours/(balance|history|makeup-due|renew-soon|void|record|receipt)|'
                     r'gaps(/resolve)?|prep(/(decide|release))?|packages(/(save|delete))?|'
                     r'records(/(set|[0-9]+(/files)?))?)')


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(35)
        super().setup()

    def log_message(self, *args):
        pass

    def reply(self, status, content, mime='application/json'):
        cookie=None
        if status==200 and getattr(self,'pair_result',False):
            obj=json.loads(content)
            data=obj.get('data',obj)
            if 'key' in data:
                key=data.pop('key')
                if not re.fullmatch('[a-f0-9]{64}',key):
                    return self.reply(502,b'{}')
                data['paired_web']=True
                content=json.dumps(obj).encode()
                cookie=key
        if (status==401 and not self.path.startswith(('/ai/','/mcp'))) or getattr(self,'logout',False):
            cookie=''
        self.send_response(status)
        if cookie is not None:
            age=90*86400 if cookie else 0
            self.send_header('Set-Cookie',f'__Host-coda={cookie}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={age}')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Type', mime)
        if getattr(self,'etag',None):
            self.send_header('Cache-Control','private, no-cache')
            self.send_header('ETag',self.etag)
        else:
            self.send_header('Cache-Control','no-store')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('Content-Length', str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def segment(self, path, size, headers):
        # 每次续传重新核对设备权限。
        job = self.headers.get('X-Upload-Id','')
        total = self.headers.get('X-Upload-Size','')
        pos = self.headers.get('X-Offset','')
        if (not re.fullmatch('[a-f0-9-]{36}',job) or not re.fullmatch('[0-9]{1,10}',total)
                or not 0 < int(total) <= 4*1024**3 or size > 1024**2):
            return self.reply(400,b'{}')
        total = int(total)
        auth = headers.get('Authorization','')
        if not auth:
            return self.reply(401,b'{}')
        with contextlib.closing(self.server.connect()) as check:
            check.request('GET','/v1/status',headers={'Authorization':auth})
            res = check.getresponse()
            if res.status != 200:
                return self.reply(res.status,b'{}')
            data = json.loads(res.read())
            info = data if 'paired' in data else data.get('data',{})
            if not any(d['no']==info['phone'] and d['role'] in ('admin','desktop','full') for d in info.get('paired',[])):
                return self.reply(403,b'{}')
        key = hashlib.sha256(json.dumps([auth,path,job,total,headers.get('X-Filename')]).encode()).hexdigest()
        part = self.server.spool/key
        done = part.with_suffix('.json')
        with self.server.quota:
            if size:
                free=shutil.disk_usage(self.server.spool).free
                used=0
                for f in self.server.spool.iterdir():
                    with contextlib.suppress(FileNotFoundError):
                        used+=f.stat().st_size
                if free<5*1024**3 or used+size>8*1024**3:
                    return self.reply(507,b'{}')
        block = self.rfile.read(size)
        if size and (len(block)!=size or hashlib.sha256(block).hexdigest()!=self.headers.get('X-Chunk-Sha256')):
            return self.reply(400,b'{}')
        with self.server.locks[int(key[:2],16)%32]:
            if done.exists():
                return self.reply(200,done.read_bytes())
            offset = part.stat().st_size if part.exists() else 0
            if self.command == 'GET' and not size:
                return self.reply(200,json.dumps({'offset':offset}).encode())
            if self.command!='POST' or pos!=str(offset) or size!=min(1024**2,total-offset):
                return self.reply(409,b'{}')
            if size:
                with part.open('ab') as f:
                    try:
                        f.write(block)
                        f.flush()
                    except OSError:
                        f.truncate(offset)
                        raise
                offset += size
            if offset < total:
                return self.reply(200,json.dumps({'offset':offset}).encode())
            with part.open('rb') as f, contextlib.closing(self.server.connect()) as conn:
                digest = hashlib.file_digest(f,'sha256').hexdigest()
                f.seek(0)
                headers.update({'Content-Length':str(total),'X-Sha256':digest})
                conn.request('POST',path,f,headers)
                res = conn.getresponse()
                raw = res.read()
            if res.status != 200:
                return self.reply(res.status,raw)
            data = json.loads(raw)
            receipt = data.get('data',data)
            if (receipt.get('sha256')!=digest or receipt.get('size')!=total
                    or str(receipt.get('note'))!=path.split('/')[-2]):
                return self.reply(502,b'{}')
            tmp = done.with_suffix('.tmp')
            tmp.write_bytes(raw)
            tmp.replace(done)
            part.unlink()
            return self.reply(200,raw)

    def do_GET(self):
        self.connection.settimeout(35)
        try:
            self.dispatch()
        except (OSError,ValueError,http.client.HTTPException):
            self.pair_result=False
            self.reply(502,b'{}')

    def dispatch(self):
        origin=self.server.origin
        if (self.headers.get('Host')!=urlsplit(origin).netloc or
            self.headers.get('Origin',origin)!=origin or
            self.headers.get('Sec-Fetch-Site')=='cross-site' and self.command!='GET' or
            self.headers.get('Transfer-Encoding') or len(self.headers.get_all('Content-Length',[]))>1):
            return self.reply(403,b'{}')
        if self.command=='POST' and self.headers.get('Origin')!=origin:
            return self.reply(403,b'{}')
        if not self.path.startswith('/') or self.path.startswith('//'):
            return self.reply(400,b'{}')
        path=urlsplit(self.path).path
        if path in ('/favicon.ico','/apple-touch-icon.png'):
            path='/icon.png'
        if path in ('/mcp','/openapi.json') or path.startswith(('/ai/','/v1/ai/')):
            return ai_api.handle(self)
        if path=='/phone.png' and self.command=='GET' and self.server.phone_qr:
            return self.reply(200,self.server.phone_qr,'image/png')
        if path in ROUTES and self.command=='GET':
            html = (WEB/'课堂.html').read_text().replace('@@NAV@@',
                '<div id="workspace" data-view="'+ROUTES[path]+'"><nav class="coda-nav tabs"></nav></div>')
            html = html.replace('<main>', '<link rel="manifest" href="/app.webmanifest"><link rel="apple-touch-icon" href="/icon.png"><style>'
                                + (WEB/'课堂.css').read_text() + '</style><main class="workspace-main">')
            html=html.replace('<main class="workspace-main">','<main class="workspace-main" data-device-cookie="1">')
            html=html.replace('<meta charset="utf-8">','<meta charset="utf-8"><meta name="apple-mobile-web-app-capable" content="yes"><meta name="apple-mobile-web-app-title" content="课达">')
            html += '<script src="/queue.js"></script><script src="/offline.js"></script><script src="/native.js"></script><script src="/classroom.js"></script>'
            return self.reply(200, html.encode(), 'text/html; charset=utf-8')
        if path in ASSETS and self.command=='GET':
            f=WEB/ASSETS[path]
            raw=f.read_bytes()
            self.etag='"'+hashlib.sha256(raw).hexdigest()+'"'
            if self.headers.get('If-None-Match')==self.etag:
                return self.reply(304,b'',TYPES[f.suffix])
            return self.reply(200,raw,TYPES[f.suffix])
        if (self.headers.get('X-Coda-Web') != '1' or self.headers.get('Authorization')
                or self.headers.get('Sec-Fetch-Site','same-origin')!='same-origin'):
            return self.reply(403,b'{}')
        if path=='/v1/web/logout' and self.command=='POST':
            self.logout=True
            return self.reply(200,b'{"ok":true}')
        if not ALLOWED.fullmatch(path):
            return self.reply(404, b'{}')
        length=self.headers.get('Content-Length','0')
        if not re.fullmatch('[0-9]{1,9}',length):
            return self.reply(400,b'{}')
        size=int(length)
        if self.command=='GET' and size:
            return self.reply(400,b'{}')
        self.pair_result=(path=='/v1/pair' and self.command=='POST' or
                          path.startswith('/v1/pair/request/') and self.command=='GET')
        media = path.endswith('/files')
        if not 0 <= size <= (1024**2 if media else 2000000):
            return self.reply(413, b'{}')
        headers = {k:self.headers[k] for k in ['X-Pair-Secret','Content-Type','X-Filename'] if k in self.headers}
        if not self.path.startswith('/v1/') or '#' in self.path or chr(92) in self.path:
            return self.reply(400,b'{}')
        cookie=SimpleCookie()
        cookie.load(self.headers.get('Cookie',''))
        token=cookie.get('__Host-coda')
        if token and re.fullmatch('[a-f0-9]{64}',token.value):
            headers['Authorization']='Bearer '+token.value
        elif not self.pair_result and path!='/v1/pair/request':
            return self.reply(401,b'{}')
        if media and 'X-Upload-Id' in self.headers:
            return self.segment(path,size,headers)
        with contextlib.ExitStack() as stack:
            if media:
                # 限制内存占用，按流计算校验值，转发完即清理临时文件。
                body = stack.enter_context(tempfile.TemporaryFile())
                sha = hashlib.sha256()
                left = size
                while left:
                    block = self.rfile.read(min(left, 1024*1024))
                    if not block:
                        return self.reply(400,b'{}')
                    sha.update(block)
                    body.write(block)
                    left -= len(block)
                body.seek(0)
                headers.update({'Content-Length':str(size),'X-Sha256':sha.hexdigest()})
            else:
                body = self.rfile.read(size) if size else None
            # All note writes enter through this single gateway. Compare before appending.
            if path=='/v1/records/set' and self.command=='POST':
                stack.enter_context(self.server.notes)
                obj=json.loads(body or b'{}')
                if not isinstance(obj,dict):
                    return self.reply(400,b'{}')
                if 'expected' in obj:
                    if not all(isinstance(obj.get(k),str) for k in ('student','date','expected','body')):
                        return self.reply(400,b'{}')
                    query=urlencode({k:obj[k] for k in ('student','date')})
                    status,items=ai_api.upstream(self,headers,'records?'+query)
                    if status!=200 or not isinstance(items,list):
                        return self.reply(status if status!=200 else 502,b'{}')
                    if (items[-1]['text'] if items else '')!=obj.pop('expected'):
                        return self.reply(409,json.dumps(dict(error='上课内容已更新，请重新核对')).encode())
                    body=json.dumps(obj,ensure_ascii=False).encode()
            conn = self.server.connect()
            stack.callback(conn.close)
            receipt_query = path == '/v1/hours/receipt'
            if receipt_query:
                params = parse_qs(urlsplit(self.path).query)
                if self.command != 'GET' or size or any(len(params.get(k, [])) != 1 for k in ('student','tx')):
                    return self.reply(400,b'{}')
            conn.request(self.command,'/v1/hours/book' if receipt_query else self.path,body,headers)
            result = conn.getresponse()
            raw = result.read()
            if path=='/v1/status' and result.status==200:
                obj=json.loads(raw)
                obj['instance']=self.server.instance
                raw=json.dumps(obj).encode()
            if receipt_query:
                # history 缺少金额。沿用当前设备权限，只回传指定学生这一笔的金额。
                if result.status != 200:
                    return self.reply(result.status,b'{}')
                book = json.loads(raw)
                for tx in book.get('data',book)['transactions']:
                    if (tx['id'] == params['tx'][0] and tx['student'] == params['student'][0]
                            and tx['kind'] == 'payment'):
                        return self.reply(200,json.dumps({'money':tx.get('money')}).encode())
                return self.reply(404,b'{}')
            if media and result.status == 200:
                data = json.loads(raw)
                receipt = data.get('data',data)
                if receipt.get('sha256') != sha.hexdigest() or receipt.get('size') != size:
                    return self.reply(502,b'{}')
            self.reply(result.status,raw)

    do_POST = do_GET


def build(port,origin,spool,connect,host="127.0.0.1"):
    spool.mkdir(parents=True,exist_ok=True,mode=0o700)
    srv=ThreadingHTTPServer((host,port),Handler)
    srv.origin=origin
    srv.phone_qr=qr.to_png(qr.make(origin)) if origin.startswith('https://') and len(origin)<=200 else None
    srv.ai=ai_api.State()
    srv.notes=threading.Lock()
    srv.spool=spool
    srv.quota=threading.Lock()
    srv.locks=[threading.Lock() for _ in range(32)]
    srv.connect=connect
    return srv


def expire(srv):
    while True:
        for p in srv.spool.iterdir():
            if re.fullmatch('[0-9a-f]{64}(?:[.](?:json|tmp))?',p.name):
                with srv.locks[int(p.name[:2],16)%32],contextlib.suppress(FileNotFoundError):
                    if time.time()-p.stat().st_mtime>86400:
                        p.unlink()
        time.sleep(3600)

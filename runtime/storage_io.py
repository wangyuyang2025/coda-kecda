"""Local byte and SQLite primitives for the isolated Rattle service."""
import base64
import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import secrets
import tempfile
from urllib.parse import unquote


def beneath(root, rel):
    path = Path(rel)
    if path.is_absolute():
        path = path.relative_to(root)
    if '..' in path.parts or not path.parts:
        raise ValueError
    for part in path.parts:
        root = root / part
        if root.is_symlink():
            raise ValueError
    return root


def publish(path, data, digest):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=path.parent) as f:
            if isinstance(data,bytes):
                f.write(data)
            else:
                import shutil
                shutil.copyfileobj(data,f)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(),0o444)
            try:
                os.link(f.name,path)
            except FileExistsError:
                pass
    with path.open("rb") as f:
        if hashlib.file_digest(f,"sha256").hexdigest()!=digest:
            raise ValueError("storage mismatch")


def evidence_path(root, sha, ext):
    ext = ext.removeprefix('.').lower()
    if not re.fullmatch("[a-z0-9]{1,5}",ext) or not re.fullmatch("[a-f0-9]{64}",sha):
        raise ValueError
    return beneath(root, f"evidence/{sha[:2]}/{sha}.{ext}")


def register(db, root):
    import time
    started=time.time()
    db.create_function('machine_info',1,lambda desktop: machine_info(root,started,desktop))
    db.create_function("pair_image",1,lambda code: pair_image(root,code))
    def put(text,ext):
        data = base64.b64decode(text,validate=True)
        sha = hashlib.sha256(data).hexdigest()
        publish(evidence_path(root,sha,ext),data,sha)
        return sha

    def get(sha,ext):
        raw = evidence_path(root,sha,ext).read_bytes()
        if hashlib.sha256(raw).hexdigest()!=sha:
            raise ValueError
        return base64.b64encode(raw).decode()

    db.create_function('sha256',1,lambda s: hashlib.sha256(s.encode()).hexdigest())
    db.create_function('secure_equal',2,lambda a,b: hmac.compare_digest(a.encode(),b.encode()))
    db.create_function('token',1,lambda n: secrets.token_hex(n) if n in (18,32) else None)
    db.create_function('six_digits',0,lambda: f"{secrets.randbelow(1000000):06d}")
    db.create_function('b64encode',1,lambda s: base64.b64encode(s.encode()).decode())
    db.create_function('b64decode',1,lambda s: base64.b64decode(s,validate=True).decode())
    db.create_function('evidence_put',2,put)
    db.create_function('evidence_get',2,get)
    db.create_function('url_decode',1,unquote)


class Transfer:
    def __init__(self, root):
        self.root = root
        self.file = None
        self.temp = None

    def clear(self):
        if self.file:
            self.file.close()
            self.file = None
        if self.temp:
            self.temp.unlink(missing_ok=True)
            self.temp = None

    def handle(self, cmd, args, reader, writer):
        if cmd == '@begin':
            self.clear()
            folder = beneath(self.root,'.uploads')
            folder.mkdir(mode=0o700,exist_ok=True)
            self.file = tempfile.NamedTemporaryFile(dir=folder,delete=False)
            self.temp = Path(self.file.name)
            return self.temp.name
        if cmd == '@chunk':
            n = int(args[0])
            if not 0 < n <= 65536:
                raise ValueError
            block = reader.read(n)
            if len(block) != n or not self.temp:
                raise ValueError
            self.file.write(block)
            return ''
        if cmd == '@finish':
            self.file.flush()
            os.fsync(self.file.fileno())
            self.file.close()
            self.file = None
            return ''
        if cmd == '@clear':
            self.clear()
            return ''
        if cmd in ('@bytes','@file'):
            self.clear()
            if cmd=='@file':
                p=None
                path=Path(args[0])
                for prefix,name in (('media','CODA_MEDIA'),('previews','CODA_PREVIEWS')):
                    if name in os.environ and path.parts[:1]==(prefix,):
                        p=beneath(Path(os.environ[name]),Path(*path.parts[1:]))
                        break
                if p is None:
                    p=beneath(self.root,path)
                if not p.is_file():
                    raise ValueError
                self.file = p.open('rb')
            else:
                self.file = io.BytesIO(base64.b64decode(args[0],validate=True))
            return str(self.file.seek(0,2))
        if cmd == '@read':
            pos,n = map(int,args)
            if pos<0 or not 0<n<=65536:
                raise ValueError
            self.file.seek(pos)
            data = self.file.read(n)
            if len(data)!=n:
                raise ValueError
            writer.write(b'+\n'+data)
            writer.flush()
            return None
        raise ValueError


def pair_image(root, code):
    import json
    import ssl
    import qr
    host = os.environ.get('LESSONS_HOST','127.0.0.1')
    cert = beneath(root,'tls/server.crt')
    der = ssl.PEM_cert_to_DER_cert(cert.read_text())
    fingerprint = hashlib.sha256(der).hexdigest()
    text = f'bedrock-lessons://pair?host={host}&port=18782&fp={fingerprint}&code={code}'
    png = base64.b64encode(qr.to_png(qr.make(text))).decode('ascii')
    return json.dumps(dict(host=host,port=18782,fingerprint=fingerprint,text=text,png=png))


def machine_info(root,started,desktop):
    import datetime
    import json
    import socket
    import time
    def bj(timestamp):
        return datetime.datetime.fromtimestamp(timestamp,datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S%z")
    snapshots = beneath(root,"snapshots")
    files = [p for p in snapshots.glob('*') if not p.is_symlink()] if snapshots.is_dir() else []
    data = dict(folder=str(root),snapshots=len(files),
                last_snapshot=bj(max(p.stat().st_mtime for p in files)) if files else None)
    logs=[]
    path = beneath(root,'logs/serve.log')
    if desktop and path.is_file():
        with path.open('rb') as f:
            f.seek(max(0,path.stat().st_size-8000))
            logs = [re.sub(r'/v1/pair/request/[A-Za-z0-9_-]+','/v1/pair/request/*',line)
                    for line in f.read().decode(errors='replace').splitlines()[-15:]]
    return json.dumps(dict(started_at=bj(started),uptime_seconds=int(time.time()-started),
                      host=os.environ.get('LESSONS_HOST',socket.gethostname()),
                      lan_ip=os.environ.get('LESSONS_HOST','127.0.0.1'),port=18782,
                      data=data,log=logs,db='测试库' if os.environ.get('LESSONS_TEST')=='1' else '真库'))

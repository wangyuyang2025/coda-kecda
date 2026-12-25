"""仅在本机管理员开启后，将同一个网页服务绑定到内网 IPv4。"""
import contextlib
import ipaddress
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import threading
import time

import native_web
import qr
import net

sys.path.append(str(Path(__file__).resolve().parents[1]/'mac/程序'))
import 跨平台


class PhoneAccess:
    def __init__(self, desktop, data):
        self.desktop = desktop
        self.folder = data/'lan'
        self.flag = self.folder/'enabled'
        self.ca = self.folder/'Coda-Local.crt'
        self.lock = threading.Lock()
        self.srv = self.announce = None

    def certificates(self, ip):
        self.folder.mkdir(mode=0o700,exist_ok=True)
        key = self.folder/'ca.key'
        if not self.ca.exists() and not key.exists():
            public, private = 跨平台.make_ca('Coda Local CA')
            跨平台.write_private(key,private)
            self.ca.write_text(public,encoding='ascii')
        if not self.ca.is_file() or not key.is_file():
            raise ValueError('本机证书文件不完整')
        crt, leaf = net.cert_paths(self.folder)
        stamp = self.folder/'address'
        if not (stamp.exists() and stamp.read_text()==ip and crt.exists() and leaf.exists()
                and time.time()-crt.stat().st_mtime<60*86400):
            public, private = 跨平台.make_leaf(self.ca.read_text(),key.read_text(),'coda.local',[ip],days=90)
            跨平台.write_private(leaf,private)
            crt.write_text(public,encoding='ascii')
            stamp.write_text(ip)
        return net.server_context(self.folder)

    def change(self, enabled, ip=None):
        with self.lock:
            if enabled is False:
                self.flag.unlink(missing_ok=True)
                self.close()
            if enabled and not self.srv:
                ip = ip or net.lan_ip()
                if not net.is_allowed_source(ip) or ipaddress.ip_address(ip).is_loopback:
                    raise ValueError('请先连接可信的局域网')
                ctx = self.certificates(ip)
                port = self.desktop.server_port+1
                url = f'https://{ip}:{port}'
                srv = native_web.build(port,url,self.desktop.spool,self.desktop.connect,host=ip)
                try:
                    srv.instance = self.desktop.instance
                    srv.quota, srv.locks = self.desktop.quota,self.desktop.locks
                    srv.socket = ctx.wrap_socket(srv.socket,server_side=True,do_handshake_on_connect=False)
                    self.flag.touch()
                except BaseException:
                    srv.server_close()
                    raise
                self.srv = srv
                threading.Thread(target=srv.serve_forever,daemon=True).start()
                cmd = shutil.which('dns-sd') or shutil.which('avahi-publish-service')
                if cmd:
                    args = ['-R','Coda','_https._tcp','local',str(port)] if 'dns-sd' in cmd else ['Coda','_https._tcp',str(port)]
                    with contextlib.suppress(OSError):
                        self.announce = subprocess.Popen([cmd,*args,'path=/','url='+url],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            return dict(url=self.srv.origin if self.srv else '',fingerprint=net.fingerprint(self.ca) if self.srv else '')

    def close(self):
        if self.announce and self.announce.poll() is None:
            with contextlib.suppress(OSError,subprocess.TimeoutExpired):
                self.announce.terminate()
                self.announce.wait(timeout=3)
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def asset(self,h,path):
        if not self.srv:
            return h.reply(404,b'{}')
        if path=='/Coda-Local.crt':
            return h.reply(200,ssl.PEM_cert_to_DER_cert(self.ca.read_text()),'application/x-x509-ca-cert')
        return h.reply(200,qr.to_png(qr.make(self.srv.origin)),'image/png')

    def handle(self,h):
        if h.command!='POST' or not h.headers.get('Content-Length','').isdigit() or int(h.headers['Content-Length'])>64:
            return h.reply(400,b'{}')
        with contextlib.closing(self.desktop.connect()) as conn:
            from http.cookies import SimpleCookie
            import json
            cookie=SimpleCookie(h.headers.get('Cookie',''))
            if '__Host-coda' not in cookie:
                return h.reply(401,b'{}')
            token=cookie['__Host-coda'].value
            import re
            if not re.fullmatch('[a-f0-9]{64}',token):
                return h.reply(401,b'{}')
            conn.request('GET','/v1/pair/devices',headers={'Authorization':'Bearer '+token})
            if conn.getresponse().status!=200:
                return h.reply(403,b'{}')
        req=json.loads(h.rfile.read(int(h.headers['Content-Length'])))
        if not isinstance(req,dict) or ('enabled' in req and type(req['enabled']) is not bool):
            return h.reply(400,b'{}')
        try:
            data=self.change(req.get('enabled'))
        except (OSError,ValueError):
            return h.reply(409,json.dumps({'error':'请检查局域网连接、证书和端口，重启后再试'}).encode())
        h.reply(200,json.dumps(dict(ok=True,data=data)).encode())

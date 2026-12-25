"""只向临时回环假课达申请，检查凭据保存和撤销。"""
import http.client
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import unittest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'deploy'))
import native_web as web


class Fake(web.BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        self.rfile.read(int(self.headers.get('Content-Length','0')))
        code=200
        if self.path=='/v1/pair/request':
            data=dict(code='654321',rid='demo',secret='trial')
        elif self.path=='/v1/pair/request/demo' and self.headers.get('X-Pair-Secret')=='trial':
            data=dict(status='approved',key=self.server.key)
        elif self.headers.get('Authorization')!='Bearer '+self.server.key:
            code,data=401,{}
        elif self.path=='/v1/status':
            data=dict(phone=1,paired=[dict(no=1,role='view',name='演示机')])
        elif self.path.startswith('/v1/today?'):
            data=dict(sessions=[],trials=[],counts={})
        else:
            code,data=403,{}
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(dict(ok=code==200,data=data)).encode())
    do_POST=do_GET


class BrowserTest(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fake=web.ThreadingHTTPServer(('127.0.0.1',0),Fake)
        self.fake.key=secrets.token_hex(32)
        self.srv=web.build(0,'',Path(tmp.name),lambda:http.client.HTTPConnection(*self.fake.server_address))
        self.srv.origin='http://127.0.0.1:'+str(self.srv.server_port)
        for s in (self.fake,self.srv):
            threading.Thread(target=s.serve_forever,daemon=True).start()
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)

    def request(self,path,cookie='',origin=None,method='GET'):
        c=http.client.HTTPConnection(*self.srv.server_address)
        self.addCleanup(c.close)
        c.request(method,path,headers={'X-Coda-Web':'1','X-Pair-Secret':'trial','Cookie':cookie,
                                       'Origin':origin or self.srv.origin})
        r=c.getresponse()
        return r.status,r.getheader('Set-Cookie') or '',r.read()

    def test_login(self):
        self.assertEqual(self.request('/v1/status')[0],401)
        status,cookie,body=self.request('/v1/pair/request/demo')
        self.assertEqual(status,200)
        self.assertNotIn(self.fake.key.encode(),body)
        for tag in ('__Host-coda=','HttpOnly','Secure','SameSite=Strict','Max-Age=7776000'):
            self.assertIn(tag,cookie)
        saved=cookie.split(';')[0]
        self.assertEqual(self.request('/v1/status',saved)[0],200)
        self.assertEqual(self.request('/v1/hours/record',saved,method='POST')[0],403)
        self.assertEqual(self.request('/v1/status',saved,'https://example.invalid')[0],403)
        self.assertEqual(self.request('/v1/inbox/path',saved)[0],404)
        self.assertIn('Max-Age=0',self.request('/v1/web/logout',saved,method='POST')[1])
        self.fake.key=secrets.token_hex(32)
        status,cookie,_=self.request('/v1/status',saved)
        self.assertEqual(status,401)
        self.assertIn('Max-Age=0',cookie)

    def test_manifest(self):
        self.assertEqual(json.loads(self.request('/app.webmanifest')[2])['display'],'standalone')
        self.assertIn(b'data-device-cookie',self.request('/')[2])
        self.assertEqual(self.request('/icon.png')[0],200)


if __name__=='__main__':
    unittest.main()

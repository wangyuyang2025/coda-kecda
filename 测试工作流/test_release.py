"""独立实例全链路，只用临时数据和回环地址。"""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from connect import Client


class Release(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = str(Path(tmp.name)/'instance')
        self.env = dict(os.environ, CODA_HOME=data, LESSONS_DATA=data, LESSONS_TEST='1')
        self.cmd = [sys.executable,'-B','coda.py']
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            self.port = str(sock.getsockname()[1])
        self.start()

    def start(self):
        self.process = subprocess.Popen(self.cmd+['--port',self.port],cwd=ROOT,env=self.env,stdout=subprocess.PIPE,text=True)
        self.addCleanup(self.stop,self.process)
        self.url = 'http://127.0.0.1:'+self.port
        line = self.process.stdout.readline().strip()
        if line.startswith('已创建空账本'):
            line = self.process.stdout.readline().strip()
        self.assertEqual(line,self.url)

    def stop(self,p):
        if p.poll() is None:
            p.terminate()
            p.wait(timeout=5)
        p.stdout.close()

    def run_cli(self,*args):
        return subprocess.check_output([sys.executable,'-B',*args],cwd=ROOT,env=self.env,text=True)

    def grant(self,role):
        c = Client(self.url,role)
        r = c.post('request',dict(name=role))['data']
        self.assertIn(r['code'],self.run_cli('coda.py','requests'))
        self.run_cli('coda.py','approve','--role',role,'--rid',r['rid'])
        d = c.post('claim',dict(rid=r['rid'],secret=r['secret']))['data']
        c.key = d['key']
        self.assertEqual(c.post('status',{})['role'],role)
        return c

    def test_connector_reuse(self):
        keys = {}
        class MemoryStore:
            def get_password(self,service,account):
                return keys.get((service,account))
            def set_password(self,service,account,key):
                keys[service,account]=key
        def approve(_):
            req = json.loads(self.run_cli('coda.py','requests'))
            self.assertEqual(req['name'],'AI · Studio')
            self.run_cli('coda.py','approve','--rid',req['rid'],'--role','view')
        with patch('connect.time.sleep',side_effect=approve), patch('connect.sys.stderr'):
            one = Client(self.url,'Studio')
            one.login(MemoryStore())
            two = Client(self.url,'Studio')
            two.login(MemoryStore())
        self.assertEqual(one.post('status',{}),two.post('status',{}))
        self.assertEqual(self.run_cli('coda.py','requests').strip(),'')

    def test_status_pair(self):
        from connect import mcp
        import io
        keys = {}
        class Store:
            def get_password(self,*k): return keys.get(k)
            def set_password(self,s,a,v): keys[s,a]=v
            def delete_password(self,*k): del keys[k]
        def call(tool):
            request = dict(id=1,method='tools/call',params=dict(name='coda_'+tool,arguments={}))
            with patch('sys.stdin',io.StringIO(json.dumps(request))), patch('sys.stdout',new_callable=io.StringIO) as stream:
                mcp(Client(self.url,'Studio'),Store())
                raw = stream.getvalue()
            self.assertNotIn('secret',raw)
            return json.loads(raw)['result']
        self.assertTrue(call('payment')['isError'])
        def status(): return json.loads(call('status')['content'][0]['text'])
        first = status()
        self.assertFalse(first['connected'])
        self.assertEqual(first['code'],status()['code'])
        req = json.loads(self.run_cli('coda.py','requests'))
        self.assertEqual(req['code'],first['code'])
        self.run_cli('coda.py','approve','--rid',req['rid'],'--role','view')
        granted = status()
        self.assertEqual(granted['role'],'view')
        self.assertEqual(granted,status())
        self.assertEqual(len(keys),1)

    def test_studio(self):
        guest = Client(self.url,'guest')
        with self.assertRaisesRegex(ValueError,'401'):
            guest.post('status',{})
        view = self.grant('view')
        self.assertEqual(len(view.tools()),10)
        self.assertEqual(view.post('today',{'date':'2026-11-02'})['data']['sessions'],[])
        view.post('week',dict(week='2026-11-02'))
        name = '示例同学'
        self.run_cli('backend/lessons.py','student','add',name)
        payment = dict(student=name,date='2026-11-01',count=10,client_id=str(uuid.uuid4()))
        with self.assertRaisesRegex(ValueError,'403'):
            view.post('payment',payment)
        full = self.grant('full')
        full.post('payment',payment)
        full.post('payment',payment)
        week = dict(week='2026-11-02')
        book = dict(student=name,date=week['week'],teacher='blue',start='13:00',end='13:45',units=1,
                    revision=view.post('week',week)['data']['revision'],client_id=str(uuid.uuid4()))
        full.post('book',book)
        with self.assertRaisesRegex(ValueError,'409'):
            full.post('book',book)
        booked = view.post('week',week)['data']
        self.assertEqual(len(booked['courses']),1)
        with self.assertRaisesRegex(ValueError,'409'):
            full.post('book',dict(book,client_id=str(uuid.uuid4()),revision=booked['revision']))
        self.assertEqual(view.post('balance',dict(student=name))['data']['remaining'],10)
        a = dict(student=name,date='2026-11-02',time='13:00-13:45',units=1,kind='lesson',client_id=str(uuid.uuid4()))
        full.post('attendance',a)
        full.post('attendance',a)
        full.post('save_note',dict(student=name,date=a['date'],body='示例内容'))
        self.assertIn('示例内容',str(view.post('notes',dict(student=name,date=a['date']))))
        self.assertEqual(view.post('balance',dict(student=name))['data']['remaining'],9)
        view.post('history',dict(student=name))
        messages = [dict(jsonrpc='2.0',id=i,method=m,params=p) for i,(m,p) in enumerate([
            ('initialize',{}),('tools/list',{}),('tools/call',dict(name='coda_status',arguments={}))])]
        raw = subprocess.check_output([sys.executable,'-B','connect.py',self.url,'view','--mcp'],
            env=dict(self.env,CODA_TOKEN=view.key),cwd=ROOT,text=True,input=''.join(json.dumps(m)+'\n' for m in messages))
        self.assertNotIn(view.key,raw)
        self.assertIn('view',raw)
        self.run_cli('coda.py','backup')
        self.stop(self.process)
        self.start()
        self.assertEqual(view.post('balance',dict(student=name))['data']['remaining'],9)
        no = view.post('status',{})['device']
        self.run_cli('backend/lessons.py','pair','revoke',str(no))
        with self.assertRaisesRegex(ValueError,'401'):
            view.post('status',{})

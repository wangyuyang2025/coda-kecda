"""临时目录生成证书，用回环代替工作室 Wi-Fi，不对外广播。"""
import http.client
from pathlib import Path
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'deploy'),str(ROOT/'backend')]
import lan
import native_web


class Network(unittest.TestCase):
    def test_https(self):
        with tempfile.TemporaryDirectory() as tmp, patch('lan.shutil.which',return_value=None):
            path=Path(tmp)
            desktop=native_web.build(0,'',path/'spool',None)
            self.addCleanup(desktop.server_close)
            phone=lan.PhoneAccess(desktop,path)
            try:
                with patch('lan.ipaddress.ip_address') as addr, patch('lan.net.is_allowed_source',return_value=True):
                    addr.return_value.is_loopback=False
                    url=phone.change(True,'127.0.0.1')['url']
                ctx=ssl.create_default_context(cafile=str(phone.ca))
                conn=http.client.HTTPSConnection('127.0.0.1',desktop.server_port+1,context=ctx,timeout=6)
                conn.request('GET','/')
                r=conn.getresponse()
                self.assertEqual(r.status,200)
                self.assertIn('offline.js',r.read().decode())
                conn.close()
                self.assertTrue(url.startswith('https://'))
                self.assertEqual(phone.change(False)['url'],'')
                self.assertFalse(phone.flag.exists())
            finally:
                phone.close()

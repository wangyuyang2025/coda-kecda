# /// script
# requires-python = ">=3.9"
# dependencies = ["keyring>=25,<26", "pyperclip>=1.9,<2"]
# ///
"""独立 AI 连接器。授权保存在系统凭据库，工具协议只在标准输入输出间传输。"""
import argparse
import http.client
import json
import os
import re
import sys
from pathlib import Path
import shutil
import time
from urllib.parse import urlsplit


class Client:
    def __init__(self, url, name):
        self.url = url.rstrip('/')
        self.name = name
        p = urlsplit(self.url)
        if not (re.fullmatch(r'https://[a-zA-Z0-9.-]+(:[0-9]+)?',self.url) or
                re.fullmatch(r'http://127\.0\.0\.1:[0-9]+',self.url)):
            raise ValueError('请用 HTTPS 根地址或本机 127.0.0.1 地址')
        self.host = p.netloc
        self.connection = http.client.HTTPSConnection if p.scheme=='https' else http.client.HTTPConnection
        self.key = None

    def post(self, name, data):
        conn = self.connection(self.host, timeout=40)
        headers = {'Content-Type':'application/json'}
        if self.key:
            if not re.fullmatch('[0-9a-f]{64}',self.key):
                raise ValueError('无效设备密钥')
            headers['Authorization'] = 'Bearer '+self.key
        try:
            conn.request('POST','/ai/'+name,json.dumps(data).encode(),headers)
            res = conn.getresponse()
            raw = res.read()
            if res.status!=200:
                raise ValueError('课达返回 HTTP '+str(res.status)+'。写入失败时先核对，不要直接重试。')
            return json.loads(raw)
        finally:
            conn.close()

    def login(self, store):
        account = self.url+' '+self.name
        service = 'greattree.coda.device'
        self.key = store.get_password(service, account)
        if self.key:
            return
        req = self.post('request',dict(name=self.name))['data']
        print('请在教务核对设备名称和申请码',req['code'],'，批准只能看或能记账。', file=sys.stderr)
        for _ in range(200):
            time.sleep(3)
            result = self.post('claim',{k:req[k] for k in ('secret','rid')})['data']
            if result['status']=='waiting':
                continue
            if result['status']!='approved' or result['role'] not in ('view','full'):
                raise ValueError('未获合适权限，请撤销错误授权后重新申请')
            self.key = result['key']
            store.set_password(service, account, self.key)
            return
        raise ValueError('申请超时')

    def connect_once(self, store):
        """Only coda_status can start pairing. Never replay an earlier write."""
        account = self.url+' '+self.name
        service = 'greattree.coda.device'
        pending = 'greattree.coda.pending'
        self.key = store.get_password(service, account)
        if self.key:
            return None
        value = store.get_password(pending, account)
        if value:
            req = json.loads(value)
            result = self.post('claim',{k:req[k] for k in ('secret','rid')})['data']
            if result['status']!='waiting':
                store.delete_password(pending,account)
                if result['status']!='approved' or result['role'] not in ('view','full'):
                    raise ValueError('申请已结束，请向老师确认后重新连接')
                store.set_password(service,account,result['key'])
                self.key = result['key']
                return None
        else:
            req = self.post('request',dict(name=self.name))['data']
            store.set_password(pending,account,json.dumps(req))
        return dict(connected=False,device='AI · '+self.name,code=req['code'],
                    message='请老师到课达「教务」核对设备名和六位申请码。批准后再调用 coda_status，不要自动记账。')

    def tools(self):
        conn = self.connection(self.host, timeout=15)
        try:
            conn.request('GET','/openapi.json')
            paths = json.loads(conn.getresponse().read())['paths']
            return {path[4:]:dict(name='coda_'+path[4:],description=item['post']['summary'],
                    inputSchema=item['post']['requestBody']['content']['application/json']['schema'])
                    for path,item in paths.items() if re.fullmatch('/ai/[a-z_]+',path)}
        finally:
            conn.close()


def mcp(client,store=None):
    tools = client.tools()
    for line in sys.stdin:
        reply = {'jsonrpc':'2.0','id':None}
        try:
            msg = json.loads(line)
            if 'id' not in msg:
                continue
            reply['id'] = msg['id']
            method, params = msg['method'], msg.get('params',{})
            if method=='initialize':
                v = params.get('protocolVersion')
                result = dict(protocolVersion=v if v in ('2024-11-05','2025-03-26','2025-06-18','2025-11-25') else '2025-06-18',
                              capabilities={'tools':{}},serverInfo=dict(name='coda',version='1.0.0'))
            elif method=='ping':
                result = {}
            elif method=='tools/list':
                result = dict(tools=list(tools.values()))
            elif method=='tools/call' and params['name'].startswith('coda_') and params['name'][5:] in tools:
                try:
                    tool = params['name'][5:]
                    data = None
                    if store is not None and not client.key:
                        if tool!='status':
                            raise ValueError('请先调用 coda_status 连接课达。原操作未执行。')
                        data = client.connect_once(store)
                    if data is None:
                        data = client.post(tool,params.get('arguments',{}))
                    result = dict(content=[dict(type='text',text=json.dumps(data,ensure_ascii=False))])
                except (ValueError,OSError,http.client.HTTPException) as e:
                    result = dict(isError=True,content=[dict(type='text',text=str(e))])
            else:
                reply['error'] = dict(code=-32601,message='未知方法或工具')
                result = None
            if result is not None:
                reply['result'] = result
        except (ValueError,KeyError,TypeError,AttributeError):
            reply['error'] = dict(code=-32602,message='请求格式不正确')
        print(json.dumps(reply),flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('url')
    p.add_argument('name',help='设备名，每个平台单独命名')
    p.add_argument('--mcp',action='store_true')
    p.add_argument('--copy',action='store_true')
    p.add_argument('--forget',action='store_true')
    args = p.parse_args()
    client = Client(args.url,args.name)
    if args.mcp and os.environ.get('CODA_TOKEN'):
        client.key = os.environ['CODA_TOKEN']
    else:
        import keyring
        if args.forget:
            keyring.delete_password('greattree.coda.device',client.url+' '+client.name)
            return
        if args.mcp:
            client.key = keyring.get_password('greattree.coda.device',client.url+' '+client.name)
            return mcp(client,keyring)
        client.login(keyring)
    if args.mcp:
        return mcp(client)
    print(client.post('status',{}))
    if not args.copy:
        uv = shutil.which('uv')
        cmd = [uv,'run','--script'] if uv and os.environ.get('VIRTUAL_ENV') else [sys.executable]
        cmd += [str(Path(__file__).resolve()),client.url,args.name,'--mcp']
        print('将以下配置添加到自定义 MCP 连接器（不含密钥）')
        print(json.dumps({'mcpServers':{'coda':{'type':'stdio','command':cmd[0],'args':cmd[1:]}}},ensure_ascii=False,indent=2))
    if args.copy:
        import pyperclip
        pyperclip.copy(client.key)
        print('请在 30 秒内粘贴到平台的 Bearer 密钥栏，切勿粘贴到聊天框。')
        time.sleep(30)
        if pyperclip.paste()==client.key:
            pyperclip.copy('')


if __name__=='__main__':
    try:
        main()
    except (ValueError,OSError,http.client.HTTPException) as error:
        raise SystemExit(str(error))

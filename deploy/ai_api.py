"""课达 MCP 与 HTTP。AI 独立只读设备。写入由老师用自己的网页授权确认。"""
import contextlib
import datetime
from http.cookies import SimpleCookie
import json
import secrets
import re
import threading
import time
from urllib.parse import urlencode
import uuid

TOOLS={
    'status':('检查连接和设备权限','status',''),
    'today':('按北京时间查询一天的课','today','date'),
    'week':('查询一周课程，week 填周一','schedule','week'),
    'balance':('查一名学生的课时余额','hours/balance','student'),
    'history':('查一名学生的课时流水','hours/history','student'),
    'notes':('查指定学生当天的上课内容','records','student date'),
    'attendance':('记课、请假或旷课。提交待确认申请，老师在课达确认后才写入，同一操作重试沿用 UUID。','hours/record','student date time kind units client_id'),
    'book':('单次约课。先查周课表取得 revision，提交待确认申请，老师在课达确认后写入。','schedule/week-set','student date start end teacher units revision client_id')
}
WRITES={'attendance','book'}
FIELDS={
    'date':dict(format='date'),'week':dict(format='date'),
    'kind':dict(enum=['lesson','leave','noshow']),
    'units':dict(type='integer',minimum=1,maximum=2),
    'time':dict(description='HH:MM-HH:MM'),
    'teacher':dict(enum=['red','orange','yellow','green','cyan','blue','purple']),
    'start':dict(description='HH:MM'),'end':dict(description='HH:MM'),
    'client_id':dict(format='uuid')
}


def schema(name):
    keys=TOOLS[name][2].split()
    return dict(type='object',required=keys,additionalProperties=False,
                properties={k:{'type':'string',**FIELDS.get(k,{})} for k in keys})


def spec(url,names):
    paths={}
    for name in names:
        paths['/ai/'+name]={'post':dict(operationId='coda_'+name,summary=TOOLS[name][0],
           parameters=[{'in':'header','name':'Origin','required':True,
                         'schema':{'type':'string','enum':[url],'default':url}}],
           requestBody=dict(required=True,content={'application/json':{'schema':schema(name)}}),
           responses={'200':dict(description='课达结果')})}
    return dict(openapi='3.1.0',info=dict(title='课达',version='1.0.0'),servers=[dict(url=url)],
                paths=paths,security=[dict(local=[])],
                components=dict(securitySchemes=dict(local=dict(type='apiKey',name='X-Pair-Secret',**{'in':'header'}))))


def booking(h, headers, args):
    try:
        day = datetime.date.fromisoformat(args['date'])
    except ValueError:
        return 400, {}
    monday = (day - datetime.timedelta(days=day.weekday())).isoformat()
    with contextlib.closing(h.server.connect()) as conn:
        conn.request('GET','/v1/schedule?week='+monday,headers=headers)
        res = conn.getresponse()
        if res.status != 200:
            return res.status, {}
        week = json.loads(res.read())['data']
    if week['revision'] != args['revision']:
        return 409, {}
    student = args['student'].strip()
    for row in week['courses']:
        dual = row.get('dual') or {}
        if (row['date'] == args['date'] and row['start'] < args['end'] and args['start'] < row['end']
                and (student in row['students'] or args['teacher'] in (row['teacher'],dual.get('left'),dual.get('right')) or 'both' in dual.values())):
            return 409, {}
    if any(r['id']==args['client_id'] for r in week['changes']):
        return 409, {}
    item = dict(type='add',id=args['client_id'],students=[student],day='周'+'一二三四五六日'[day.weekday()],
                start=args['start'],end=args['end'],teacher=args['teacher'],units=args['units'])
    return 200, dict(week=monday, revision=week['revision'], ops=week['changes']+[item])


class State:
    """Only short-lived pairing secrets and drafts. No persistent credentials."""
    def __init__(self):
        self.lock=threading.Lock()
        self.claims={}
        self.drafts={}

    def expire(self):
        for table in (self.claims,self.drafts):
            for k in list(table):
                if table[k]['expires']<=time.monotonic():
                    del table[k]


def upstream(h,headers,path,body=None):
    with contextlib.closing(h.server.connect()) as conn:
        conn.request('GET' if body is None else 'POST','/v1/'+path,
                     None if body is None else json.dumps(body).encode(),headers)
        res=conn.getresponse()
        obj=json.loads(res.read())
        return res.status,obj['data'] if set(obj)=={'ok','data'} else obj


def denied(code=403):
    return code,dict(error='连接无效或权限不足')


def web(h,headers,me,status,op,args):
    state=h.server.ai
    owner=me['no']
    manager=me['role'] in ('admin','desktop')
    if me['role']=='view':
        return denied()
    if op=='create':
        label=args.get('name')
        if not isinstance(label,str) or not re.fullmatch(r'[\w .·-]{1,22}',label.strip()):
            return 400,dict(error='请填写 1 至 22 个字的连接名称')
        name=f"AI · {owner} · {label.strip()}"
        code,r=upstream(h,headers,'pair/request',dict(name=name))
        if code!=200:
            return code,r
        if manager:
            code,result=upstream(h,headers,'pair/decide',dict(rid=r['rid'],decision='view'))
            if code!=200:
                return code,result
        with state.lock:
            state.expire()
            state.claims[r['rid']]=dict(owner=owner,secret=r['secret'],expires=time.monotonic()+600)
        return 200,dict(rid=r['rid'],code=r['code'])
    if op=='claim':
        rid=args.get('rid')
        with state.lock:
            state.expire()
            req=state.claims.get(str(rid))
            if not req or req['owner']!=owner:
                return denied()
            code,r=upstream(h,{'X-Pair-Secret':req['secret']},'pair/request/'+str(rid))
            if code!=200 or r.get('status')!='waiting':
                del state.claims[rid]
            if code!=200 or r.get('status') not in ('approved','waiting'):
                return 409,dict(error='申请未通过或已过期')
            if r['status']=='approved' and r.get('role')!='view':
                return 403,dict(error='AI 必须授权为只能看，请管理员撤销并重新申请')
            return 200,r
    active={d['no']:d['name'] for d in status['paired'] if d['role']=='view' and
            d['name'].startswith('AI · ' if manager else f'AI · {owner} · ')}
    with state.lock:
        state.expire()
        if op=='list':
            return 200,dict(devices=[dict(no=k,name=v) for k,v in active.items()],
                            drafts=[dict(id=k,source=active[d['device']],args=d['args'])
                                    for k,d in state.drafts.items() if d['device'] in active])
        if op not in ('approve','reject'):
            return denied()
        key=str(args.get('id'))
        d=state.drafts.get(key)
        if not d or d['device'] not in active:
            return 409,dict(error='申请已处理、过期或连接已撤销')
        del state.drafts[key]
    if op=='reject':
        return 200,dict(ok=True)
    # Consume once, and only use the confirming teacher's session to write.
    body=d['args']
    if d['action']=='book':
        code,body=booking(h,headers,body)
        if code!=200:
            return code,dict(error='课表已变动或时段冲突，请重新查课')
    return upstream(h,headers,TOOLS[d['action']][1],body)


def call(h,headers,me,status,name,args):
    if name not in TOOLS or not isinstance(args,dict):
        return 400,dict(error='未知工具或参数错误')
    fields=schema(name)
    if set(args)!=set(fields['required']):
        return 400,dict(error='请按工具定义填写参数')
    for k,v in args.items():
        f=fields['properties'][k]
        if f['type']=='integer':
            valid=type(v) is int and f['minimum']<=v<=f['maximum']
        else:
            valid=isinstance(v,str) and 0<len(v)<=200 and v.strip()==v and v.isprintable()
        if not valid or ('enum' in f and v not in f['enum']):
            return 400,dict(error='参数错误 '+k)
    if name=='status':
        return 200,dict(device=me['no'],role='view',writes='需老师在课达确认',version=status['version'])
    if name not in WRITES:
        return upstream(h,headers,TOOLS[name][1]+'?'+urlencode(args))
    try:
        uuid.UUID(args['client_id'])
        datetime.date.fromisoformat(args['date'])
        slot=args['time'] if name=='attendance' else args['start']+'-'+args['end']
        if not re.fullmatch(r'[0-2]\d:[0-5]\d-[0-2]\d:[0-5]\d',slot) or slot[:5]>=slot[6:] or slot[6:]>'24:00':
            raise ValueError()
    except ValueError:
        return 400,dict(error='请核对操作编号、日期和时段')
    if name=='book':
        code,_=booking(h,headers,args)
        if code!=200:
            return code,dict(error='课表版本或时间冲突')
    state=h.server.ai
    with state.lock:
        state.expire()
        mine={k:v for k,v in state.drafts.items() if v['device']==me['no']}
        for key,d in mine.items():
            if d['args']['client_id']==args['client_id']:
                if d['args']!=args or name!=d['action']:
                    return 409,dict(error='同一操作编号的内容已变化')
                break
        else:
            if len(mine)>=12:
                return 429,dict(error='请先处理待确认事项')
            key=secrets.token_hex(16)
            state.drafts[key]=dict(device=me['no'],action=name,args=args,expires=time.monotonic()+600)
    return 200,dict(pending=key,message='尚未写入。请老师在 10 分钟内到教务 → 设置 → 连接 AI 核对确认。')


def mcp(h,headers,me,status,msg):
    reply=dict(jsonrpc='2.0',id=msg.get('id'))
    method=msg.get('method')
    p=msg.get('params',{})
    if msg.get('jsonrpc')!='2.0' or not isinstance(method,str) or not isinstance(p,dict):
        reply['error']=dict(code=-32600,message='Invalid Request')
    elif 'id' not in msg:
        return 202,None
    elif method=='initialize':
        version=p.get('protocolVersion')
        reply['result']=dict(protocolVersion=version if version in ('2025-03-26','2025-06-18','2025-11-25') else '2025-06-18',
                             serverInfo=dict(name='coda',version='1.0.0'),capabilities=dict(tools={}))
    elif method=='ping':
        reply['result']={}
    elif method=='tools/list':
        reply['result']=dict(tools=[dict(name='coda_'+k,description=v[0],inputSchema=schema(k),
                                         annotations=dict(readOnlyHint=k not in WRITES)) for k,v in TOOLS.items()])
    elif method=='tools/call' and str(p.get('name')).startswith('coda_'):
        code,data=call(h,headers,me,status,p['name'][5:],p.get('arguments',{}))
        reply['result']=dict(isError=code!=200,content=[dict(type='text',text=json.dumps(data,ensure_ascii=False))])
    else:
        reply['error']=dict(code=-32601,message='Method not found')
    return 200,reply


def handle(h):
    def send(code,obj):
        return h.reply(code,b'' if obj is None else json.dumps(obj).encode())
    if h.path=='/openapi.json' and h.command=='GET':
        return send(200,spec(h.server.origin,TOOLS))
    if h.command!='POST':
        return send(405,{})
    size=h.headers.get('Content-Length','')
    if not re.fullmatch('[0-9]{1,5}',size) or h.headers.get_content_type()!='application/json':
        return send(400,{})
    try:
        args=json.loads(h.rfile.read(int(size)))
    except (ValueError,RecursionError):
        return send(400,{})
    if not isinstance(args,dict):
        return send(400,{})
    browser=h.path.startswith('/v1/ai/')
    if browser:
        if h.headers.get('X-Coda-Web')!='1' or h.headers.get('Sec-Fetch-Site','same-origin')!='same-origin':
            return send(*denied())
        cookie=SimpleCookie()
        cookie.load(h.headers.get('Cookie',''))
        token=cookie.get('__Host-coda')
        key=token.value if token else ''
    else:
        if h.headers.get('Cookie') or h.headers.get('X-Coda-Web'):
            return send(*denied())
        key=h.headers.get('X-Pair-Secret','')
    if not re.fullmatch('[a-f0-9]{64}',key):
        return send(*denied(401))
    headers={'Authorization':'Bearer '+key,'Content-Type':'application/json'}
    code,status=upstream(h,headers,'status')
    if code!=200:
        return send(*denied(code))
    me=next((d for d in status['paired'] if d['no']==status['phone']),None)
    if not me:
        return send(*denied())
    if browser:
        return send(*web(h,headers,me,status,h.path[7:],args))
    if me['role']!='view' or not me['name'].startswith('AI · '):
        return send(*denied())
    if h.path=='/mcp':
        return send(*mcp(h,headers,me,status,args))
    return send(*call(h,headers,me,status,h.path[4:],args))

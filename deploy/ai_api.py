"""课达工具白名单。Web、HTTP 与 MCP 共用设备授权和业务逻辑。"""
import contextlib
import datetime
import json
import re
from urllib.parse import urlencode

# 工具名、说明、后端路径、必填参数、可选参数
TOOLS = {
    'status': ('只查连接和自己的权限', 'status', '', ''),
    'today': ('按北京时间查当天课程', 'today', 'date', ''),
    'week': ('查周课表，week 填周一', 'schedule', 'week', ''),
    'balance': ('查一名学生的余额', 'hours/balance', 'student', ''),
    'history': ('查一名学生的课时流水', 'hours/history', 'student', ''),
    'notes': ('查指定学生当天的上课内容', 'records', 'student date', ''),
    'book': ('单次约课，不扣课时。先查 week，确认学生、老师、时间无冲突，老师明确同意后传该周 revision',
             'schedule/week-set', 'student date start end teacher units revision client_id', ''),
    'attendance': ('老师确认后记上课、请假或旷课。同一笔重试必须沿用 client_id',
                   'hours/record', 'student date kind time units client_id', 'course teacher note'),
    'payment': ('老师确认后记缴费。同一笔重试必须沿用 client_id',
                'hours/record', 'student date count client_id', 'money note'),
    'save_note': ('老师确认后替换当日课堂文字。先查原文，保留已有内容',
                  'records/set', 'student date body', ''),
}
WRITES = {'book', 'attendance', 'payment', 'save_note'}
FIELDS = {
    'date': dict(format='date'), 'week': dict(format='date'),
    'kind': dict(enum=['lesson','leave','noshow']),
    'start': dict(description='HH:MM'), 'end': dict(description='HH:MM'),
    'teacher': dict(enum=['red','orange','yellow','green','cyan','blue','purple']),
    'revision': dict(description='coda_week 返回的 revision，不可猜测'),
    'time': dict(description='HH:MM-HH:MM'),
    'units': dict(type='integer', minimum=1, maximum=2),
    'count': dict(type='integer', minimum=1, maximum=500),
    'money': dict(type='number', minimum=0),
    'client_id': dict(description='本次操作唯一的 UUID，重试不变'),
}


def schema(name):
    _, _, required, optional = TOOLS[name]
    fields = {k: {'type':'string', **FIELDS.get(k,{})} for k in (required+' '+optional).split()}
    return dict(type='object', properties=fields, required=required.split(), additionalProperties=False)


def spec(origin):
    paths = {}
    for name, (summary, *_) in TOOLS.items():
        paths['/ai/'+name] = {'post': {
            'operationId': 'coda_'+name, 'summary': summary, 'x-openai-isConsequential': name in WRITES,
            'requestBody': {'required':True, 'content':{'application/json':{'schema':schema(name)}}},
            'responses': {'200':{'description':'课达结果','content':{'application/json':{'schema':{'type':'object','additionalProperties':True}}}}}
        }}
    return {'openapi':'3.1.0','info':{'title':'Coda 课达','version':'1.0.0'},
            'servers':[{'url':origin}], 'paths':paths, 'security':[{'device':[]}],
            'components':{'securitySchemes':{'device':{'type':'http','scheme':'bearer'}}}}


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


def handle(h):
    if h.path == '/openapi.json' and h.command == 'GET':
        return h.reply(200, json.dumps(spec(h.server.origin)).encode())
    if h.command != 'POST' or h.headers.get('Cookie') or h.headers.get('Origin'):
        return h.reply(403,b'{}')
    size = h.headers.get('Content-Length','')
    if not re.fullmatch('[0-9]{1,5}',size) or h.headers.get_content_type()!='application/json':
        return h.reply(400,b'{}')
    try:
        args = json.loads(h.rfile.read(int(size)))
    except ValueError:
        return h.reply(400,b'{}')
    if not isinstance(args,dict):
        return h.reply(400,b'{}')
    name = h.path[4:]
    headers = {'Content-Type':'application/json'}
    method = 'POST'
    if name == 'request' and set(args)=={'name'} and isinstance(args['name'],str):
        path = 'pair/request'
        args = {'name':'AI · '+args['name']}
    elif name == 'claim' and re.fullmatch('[a-zA-Z0-9_-]{1,64}',str(args.get('rid',''))) and re.fullmatch('[a-zA-Z0-9_-]{1,64}',str(args.get('secret',''))):
        method, path = 'GET', 'pair/request/'+str(args['rid'])
        headers['X-Pair-Secret'] = str(args['secret'])
    elif name in TOOLS:
        auth = h.headers.get('Authorization','')
        if not re.fullmatch('Bearer [a-f0-9]{64}',auth):
            return h.reply(401,b'{}')
        headers['Authorization'] = auth
        _, path, required, optional = TOOLS[name]
        if set(args)-set((required+' '+optional).split()) or any(k not in args for k in required.split()):
            return h.reply(400,b'{}')
        for key, value in args.items():
            kind = FIELDS.get(key,{}).get('type','string')
            if type(value) not in {'string':(str,), 'integer':(int,), 'number':(int,float)}[kind] or (isinstance(value,str) and not value.strip()):
                return h.reply(400,b'{}')
        if name=='attendance' and args['kind'] not in FIELDS['kind']['enum']:
            return h.reply(400,b'{}')
        if name=='book':
            status, args = booking(h,headers,args)
            if status != 200:
                return h.reply(status,b'{}')
        if name=='payment':
            args['kind']='payment'
        if name not in WRITES:
            method = 'GET'
            if args:
                path += '?'+urlencode(args)
    else:
        return h.reply(404,b'{}')
    with contextlib.closing(h.server.connect()) as conn:
        conn.request(method, '/v1/'+path, json.dumps(args).encode() if method=='POST' else None, headers)
        res = conn.getresponse()
        raw = res.read()
        if res.status==200 and name=='status':
            obj = json.loads(raw)
            role = next((d['role'] for d in obj['paired'] if d['no']==obj['phone']),None)
            raw = json.dumps(dict(ok=True,device=obj['phone'],role=role,version=obj['version'])).encode()
        return h.reply(res.status,raw)

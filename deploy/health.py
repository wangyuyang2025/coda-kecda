import http.client
import os
from urllib.parse import urlsplit

for port,path,status in [(18779,'/openapi.json',200),(18782,'/v1/status',401)]:
    c=http.client.HTTPConnection('127.0.0.1',port,timeout=2)
    c.request('GET',path,headers={'Host':urlsplit(os.environ['CODA_ORIGIN']).netloc})
    r=c.getresponse()
    if r.status!=status:
        raise SystemExit(f'{port}: {r.status}')
    c.close()

"""独立课达入口。数据与代码分开，默认只在本机开放。"""
import argparse
import os
from pathlib import Path
import re
import ssl
import sys
import threading
from urllib.parse import urlsplit

import native_web as web
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import core
import server


def run(data, origin, port):
    endpoint = urlsplit(origin)
    if not (origin == f'http://127.0.0.1:{port}' or
            re.fullmatch(r'https://[a-z0-9.-]+(:[0-9]+)?', origin) and endpoint.hostname):
        raise SystemExit('请指定完整的 HTTPS 站点地址，不带路径或末尾斜线')
    import lessons
    lessons._beijing()
    backend = server.make_server(data, '127.0.0.1', 0, real=True)
    pem = (data / 'tls/server.crt').read_text()
    pin = ssl.PEM_cert_to_DER_cert(pem)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.load_verify_locations(cadata=pem)

    def connect():
        conn = web.Pinned('127.0.0.1', backend.server_port, timeout=45, context=ctx)
        conn.pin = pin
        return conn

    with backend, web.build(port, origin, data / 'spool', connect) as gateway:
        threading.Thread(target=backend.serve_forever, daemon=True).start()
        threading.Thread(target=web.expire, args=(gateway,), daemon=True).start()
        print(origin, flush=True)
        try:
            gateway.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            backend.shutdown()


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='start', choices=['init', 'start', 'requests', 'approve', 'backup'])
    parser.add_argument('--origin')
    parser.add_argument('--port', type=int, default=18779)
    parser.add_argument('--rid')
    parser.add_argument('--code', help='首次管理设备的六位申请码')
    parser.add_argument('--role', choices=['admin', 'full', 'view', 'deny'])
    args = parser.parse_args()
    data = Path(os.environ.get('CODA_HOME', '~/.coda-web')).expanduser().resolve()
    os.environ['LESSONS_DATA'] = str(data)
    if args.action == 'init' or (args.action=='start' and not data.exists()):
        if data.exists() and any(data.iterdir()):
            raise SystemExit('目录非空，未初始化。已有实例请用 start')
        data.mkdir(parents=True, exist_ok=True, mode=0o700)
        core.connect(create=True).close()
        print('已创建空账本', data)
        if args.action=='init':
            return
    if not core.db_path().is_file():
        raise SystemExit('未找到独立账本，请核对 CODA_HOME 或先运行 init')
    if args.action == 'start':
        run(data, args.origin or f'http://127.0.0.1:{args.port}', args.port)
        return
    if args.action=='approve' and args.code:
        import pairing
        from contextlib import closing
        with closing(core.connect()) as db:
            matched = [r for r in pairing.open_requests(db) if r['code']==args.code]
        if len(matched)!=1:
            raise SystemExit('找不到唯一的有效申请，请核对申请码')
        args.rid = matched[0]['rid']
        if not args.role:
            raise SystemExit('请指定 --role admin、full、view 或 deny')
        print('设备', matched[0]['name'], '权限', args.role)
        if input('确认请键入 yes  ') != 'yes':
            return
    if args.action == 'approve' and not (args.rid and args.role):
        parser.error('需要 --rid 和 --role')
    commands = {'requests': ['pair', 'requests'], 'backup': ['backup'],
                'approve': ['pair', 'decide', '--rid', args.rid, '--decision', args.role]}
    import subprocess
    sys.exit(subprocess.call([sys.executable, '-B', str(Path(core.__file__).with_name('lessons.py')),
                              *commands[args.action]]))


if __name__ == '__main__':
    main()

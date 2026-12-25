from __future__ import annotations

# 新课达服务网络小工具：来源地址判断、自签证书、证书指纹、本机局域网地址、日志轮转。只用标准库。

import hashlib
import ipaddress
import logging
import logging.handlers
import socket
import ssl
import subprocess
from pathlib import Path
from typing import List, Optional

OPENSSL = "/usr/bin/openssl"

_ALLOWED = [ipaddress.ip_network(x) for x in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "::1/128", "fe80::/10", "fc00::/7")]


def is_allowed_source(addr: str) -> bool:
    """只认本机和私网来源：127/8、::1、10/8、172.16/12、192.168/16、169.254/16、fe80::/10、fc00::/7。
    ::ffff:a.b.c.d 先还原再判；100.64/10、公网、文档段等一律不认。不用 is_private。"""
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == n.version and ip in n for n in _ALLOWED)


def lan_ip() -> str:
    """本机在局域网里的地址（不发包）；找不到就 127.0.0.1。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def cert_paths(tls_dir: Path):
    return tls_dir / "server.crt", tls_dir / "server.key"


def ensure_cert(tls_dir: Path, ip: Optional[str] = None) -> bool:
    """证书不在就用 /usr/bin/openssl 生成一次（10 年，SAN：localhost、127.0.0.1、当前局域网地址）。返回是否新生成。"""
    crt, key = cert_paths(tls_dir)
    if crt.exists() and key.exists():
        return False
    tls_dir.mkdir(parents=True, exist_ok=True)
    if not Path(OPENSSL).exists():
        import sys
        sys.path.append(str(Path(__file__).resolve().parents[1]/'mac/程序'))
        import 跨平台
        public, private = 跨平台.self_signed('Coda Backend')
        跨平台.write_private(key,private)
        crt.write_text(public,encoding='ascii')
        return True
    ip = ip or lan_ip()
    san = "DNS:localhost,IP:127.0.0.1" + (f",IP:{ip}" if ip != "127.0.0.1" else "")
    r = subprocess.run([OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                        "-subj", "/CN=bedrock-lessons", "-addext", f"subjectAltName={san}",
                        "-keyout", str(key), "-out", str(crt)], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("生成证书失败：" + (r.stderr or r.stdout).strip()[-300:])
    key.chmod(0o600)
    return True


def fingerprint(crt: Path) -> str:
    """证书 SHA-256 指纹（小写十六进制，对 DER）。"""
    der = ssl.PEM_cert_to_DER_cert(Path(crt).read_text())
    return hashlib.sha256(der).hexdigest()


def server_context(tls_dir: Path) -> ssl.SSLContext:
    crt, key = cert_paths(tls_dir)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.options |= ssl.OP_NO_TLSv1 | ssl.OP_NO_TLSv1_1
    ctx.load_cert_chain(str(crt), str(key))
    return ctx


def make_logger(log_dir: Path, name: str = "lessons.serve") -> logging.Logger:
    """日志写 logs/serve.log，超过 10 MB 轮转、留 3 份。"""
    log_dir.mkdir(parents=True, exist_ok=True)
    lg = logging.getLogger(name + ":" + str(log_dir))
    lg.setLevel(logging.INFO)
    lg.propagate = False
    if not lg.handlers:
        h = logging.handlers.RotatingFileHandler(log_dir / "serve.log", maxBytes=10 * 1024 * 1024,
                                                 backupCount=3, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        lg.addHandler(h)
    return lg

# 网页部署、维护与恢复

[首页](../README.md) · [日常使用](../使用指南.md) · [连接 AI](../连接AI.md)

```text
电脑浏览器 ─┐
手机浏览器 ─┼─ 自有 HTTPS 地址 → 课达网页服务 → 同机课达后端 → 同一份账本和附件
AI 连接器 ──┘
```

## 本机运行

Mac 或 Linux，Python 3.9 以上，需 sqlite3、ssl、时区数据库和支持 req -addext 的 /usr/bin/openssl。Ubuntu 可安装 python3、openssl、tzdata、ca-certificates。Windows 使用启动课达.bat，或用 py -3 替代 python3。请使用专门的普通系统用户。网页服务只用 Python 标准库。

在包含 coda.py 的目录按[命令启动](../README.md#用命令启动)启动、审批。页面等待约 3 秒后自动进入。第一台建议用本机 Chrome 或 Edge 普通窗口。不要在公共电脑保存授权。Ctrl+C 停止。下次用同一账号运行 `python3 coda.py`。第一次初始化会拒绝覆盖非空目录。若事先创建了空文件夹，可手动运行 `python3 coda.py init`。

- 默认数据路径是 `~/.coda-web`。要改位置，在启动、批准和备份的**每个终端**先执行 `export CODA_HOME="$HOME/StudioData"`。使用同一绝对路径，放在代码目录和云同步目录之外。不要让两个进程同时管理同一实例。
- 端口冲突时用 `python3 coda.py --port 19179`，浏览器地址也换成相同端口。127.0.0.1 只供本机使用。避免在同一浏览器配置下给不同账本使用相同主机名，Cookie 不按端口隔离。
- 没有管理设备时用 `python3 coda.py requests` 核对申请。按首页命令审批，角色可选 admin、full、view、deny。仅在受信任的主机终端操作。后续设备在网页「教务」审批。

## 让手机访问同一套课达

同一 Wi-Fi 优先使用[局域网二维码和离线安装](../手机和离线.md)。下文适用于有域名和服务器、需要在工作室以外联网访问的用户。

需要一台持续在线的主机、自己的域名和 HTTPS 入口。已有实例请停掉本机启动命令，保持系统用户和数据目录不变。将下方域名替换成自己的。服务始终只监听本机，勿直接对公网开放内部端口。

```sh
python3 coda.py --origin https://lessons.example.org
```

同机部署时，域名解析到服务器，使用 Caddy 的站点配置如下。确保服务器可接收 80 和 443 端口的访问。重载站点配置后，浏览器应能通过受信任的 HTTPS 打开申请页。

```caddyfile
lessons.example.org {
    reverse_proxy 127.0.0.1:18779
}
```

课达放在家里、已有公网服务器时，可在家中主机使用 frpc，把课达 127.0.0.1:18779 转发到公网服务器仅本机可访问的端口，再由该服务器的 Caddy 反代。以下示例使用独立的 frp 实例。配置文件仅给服务用户读写。通过服务管理器注入同一份随机 FRP_TOKEN，使用有效证书校验隧道服务端，防火墙限制控制端口来源。

```toml
# 公网服务器 frps.toml
bindPort = 7000
proxyBindAddr = "127.0.0.1"
auth.method = "token"
auth.token = "{{ .Envs.FRP_TOKEN }}"
transport.tls.force = true
transport.tls.certFile = "/etc/frp/server.crt"
transport.tls.keyFile = "/etc/frp/server.key"
```

```toml
# 课达主机 frpc.toml
serverAddr = "tunnel.example.org"
serverPort = 7000
auth.method = "token"
auth.token = "{{ .Envs.FRP_TOKEN }}"
transport.tls.enable = true
transport.tls.trustedCaFile = "/etc/frp/ca.crt"
transport.tls.serverName = "tunnel.example.org"
[[proxies]]
name = "coda"
type = "tcp"
localIP = "127.0.0.1"
localPort = 18779
remotePort = 18779
```

先在服务器运行 `frps -c frps.toml`，再在课达主机运行 `frpc -c frpc.toml`。服务端证书应匹配 tunnel.example.org，客户端 ca.crt 来自签发该证书的可信 CA。请用自己的证书路径。已有隧道不要重写共享配置。对访问入口设置限流和访问范围，不记录请求体、Cookie、认证头或完整查询参数。

HTTPS 地址须与 --origin 完全一致，不带末尾斜线，不挂子路径。保留 Host、Origin、Authorization 和 Cookie。切换域名后先在电脑重新批准管理设备，再让手机打开同一网址并独立申请「只能看」。在手机「课程」和电脑比对同一周，再用「课时」核对一名学生的余额。AI 也用这个 HTTPS 地址。浏览器有限时授权，清理网站数据、换浏览器或过期后可能需要重新批准。

## 长期开机

可在 Linux 用 systemd 管理。假设专用用户 coda、项目在 /opt/coda、已用该用户初始化 /home/coda/.coda-web。按实际修改下列内容，保存为 /etc/systemd/system/coda.service。先停手工进程。

```ini
[Unit]
Description=Coda lessons
After=network.target
[Service]
User=coda
WorkingDirectory=/opt/coda
Environment=CODA_HOME=/home/coda/.coda-web
ExecStart=/usr/bin/python3 /opt/coda/coda.py --origin https://lessons.example.org
Restart=on-failure
UMask=0077
[Install]
WantedBy=multi-user.target
```

执行 `sudo systemctl daemon-reload`、`sudo systemctl enable --now coda`，再用 `systemctl status coda` 核对。Mac 可保持启动终端运行，避免休眠。公网入口和隧道也需持续运行。

## 备份和迁移

- `python3 coda.py backup` 生成数据库快照到数据目录的 backups。需要每天备份时，在同一用户的定时任务中每天运行一次，如 `0 4 * * * cd /opt/coda && /usr/bin/python3 coda.py backup`。默认保留 30 份，缺少系统废纸篓命令时旧快照保留，需检查容量。
- 快照不含附件。迁移或升级前，暂停所有设备写入，等待上传队列清空，停服务，将整个数据目录连同附件、证书、授权状态安全保存到另一块受控磁盘。不要只取正在写入的 db 文件。用原用户、原数据路径和新版程序重启，核对课表、流水、余额和附件。
- 恢复先停服务，保留现状，在独立目录恢复一致的完整副本。若只回退数据库，先核对快照时间、后续流水与附件差异，把独立副本内原有 lessons.db、同名 -wal 和 -shm 一起移出，再把快照放成 lessons.db。用独立浏览器配置、独立端口验证，确认后再切换。旧快照可能恢复曾撤销的设备，联网前重新检查授权。

## 排错和验收

403 先核对访问域名和权限，401 核对设备授权，409 重新读当周课表和流水，507 检查磁盘和上传暂存。写入超时先查记录。恢复时若出现空名单，先核对启动账号与 CODA_HOME，暂停写入。代码自测用 `python3 -B -m unittest discover -s 测试工作流`，跨时区测试用 `TZ=America/Los_Angeles node 测试工作流/beijing.cjs`。只使用临时账本。

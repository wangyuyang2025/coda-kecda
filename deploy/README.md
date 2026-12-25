# 部署同一套课达

从仓库根目录运行命令。需要 Docker Compose v2、BuildKit 和 Linux AMD64 容器。Apple 芯片使用 Docker Desktop 的 AMD64 模拟。构建阶段会下载按摘要固定的 Rattle 源码、第三方预编译编译器和 Bazel，并从源码检查标准库和课务程序。建议为构建准备至少 10 GB 可用内存和充足磁盘空间。首次编译可能需要很久，升级时保留 Docker 构建缓存。

## 本机

默认只发布到 127.0.0.1 的 18779 端口。前端、API 和 MCP 使用相同的地址。启动和首次批准见[首页](../README.md)。`docker compose ps` 查看健康状态，`docker compose logs --tail 30 coda` 查看启动错误。关闭网页不会停服，用 `docker compose stop` 停止，`docker compose start` 重新启动。重新启动会清空尚未确认的 AI 申请。

## 选择入口

在仓库根目录新建 .env，填写对浏览器可见的唯一站点地址。不要加路径或末尾的斜线。每次修改后运行 `docker compose up -d --wait`。改变地址会改变浏览器的授权和离线存储空间，先在原地址上传待核对项，保留原管理设备。如尚未授权，直接在最终地址申请。

已有管理员但切换域名后没有设备能登录时，站点所有者可在新地址申请，再从服务器终端执行 `docker compose exec coda python deploy/service.py recover-admin`。核实是自己发起的申请后键入 RECOVER，再输入该页面的六位码。旧设备授权仍然有效，请检查已连设备并撤销不再使用的授权。

| 场景 | .env 示例 | 访问方法 |
| --- | --- | --- |
| 仅电脑 | 无需 .env | http://127.0.0.1:18779 |
| 局域网 | CODA_ORIGIN=https://192.168.1.50 | 同一 Wi-Fi 下访问该 HTTPS 地址 |
| 租用服务器或已有反代 | CODA_ORIGIN=https://class.example.org | 使用自己的域名 |

### 局域网

给电脑保留稳定的局域网地址，将示例 IP 换成实际地址。在这台主机安装 Caddy，使用下方 Caddyfile。保持 Docker 端口只绑定回环。只允许可信局域网访问代理的 443 端口，不在路由器上做端口转发。

```caddyfile
{
    skip_install_trust
    default_sni 192.168.1.50
}
https://192.168.1.50 {
    tls internal
    reverse_proxy 127.0.0.1:18779
}
```

以 `caddy run --config Caddyfile` 运行，长期使用请配置为系统服务。default_sni 和站点 IP 都要换成实际地址。把同一 Caddy 实例数据目录 pki/authorities/local/root.crt 安全传给需要访问的电脑和手机，核对指纹后安装并信任。iPhone 还要在「设置 → 通用 → 关于本机 → 证书信任设置」启用完全信任。妥善保护本地 CA 私钥，切勿传输私钥。也可使用自己有可信证书的域名并将局域网 DNS 指向电脑。不要跳过浏览器证书警告。

### 租用服务器

选 Linux x86-64 主机，域名解析到该机。上传代码和 .env，运行首页的启动命令。小内存主机可以在有足够内存的电脑上执行 `docker build --platform linux/amd64 -t coda-local:1 .`，用 `docker save -o coda-image.tar coda-local:1` 导出镜像后通过可信通道传输。在服务器执行 `docker load -i coda-image.tar`，在 compose.yaml 的 coda 下把 `build: .` 改为 `image: coda-local:1`，执行 `docker compose up -d --no-build --wait`。镜像不含账本。

同一主机的 Caddy 可用下方配置自动申请证书，确保公网可访问 80、443。不要把 Docker 管理端口、数据库、18779 或 18782 暴露到公网。首次在自己电脑打开域名申请，在服务器终端执行批准命令。授权后用另一台设备测试。

```caddyfile
class.example.org {
    reverse_proxy 127.0.0.1:18779
}
```

已有 Nginx 可在自己的 HTTPS server 内使用下方配置。保留客户端原始 Host、Origin 和 X-Pair-Secret，避免记录 Cookie、请求头和正文。禁止缓存登录态和业务 API。代理在另一台机器时使用私有隧道回到服务机回环端口，容器内的 localhost 指向代理容器自身。

```nginx
location / {
    proxy_pass http://127.0.0.1:18779;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_http_version 1.1;
    proxy_read_timeout 90s;
    client_max_body_size 8m;
    proxy_buffering off;
}
```

## 验收、备份和升级

- 站点下的 /openapi.json 应显示本站地址和 8 个接口。403 先检查 Host、Origin、端口及 .env。手机无法连接时检查证书、同一网络和防火墙。只有 localhost 与 127.0.0.1 的本机环境可在 HTTP 下享受浏览器安全上下文，本项目的本机入口固定使用 127.0.0.1。
- 首次使用虚构学生验证报名、排课、记课、撤销，重启后核对流水。每个实例只运行一个副本。不要执行清卷操作，固定 Compose 项目名和目录。切换项目名会创建另一个卷。
- 备份前核对离线队列和待确认申请，停止写入。以下命令在 macOS/Linux 执行，备份放在仓库外受保护的目录。备份含设备授权和附件，请限制访问。用 `docker compose start` 恢复服务。

```sh
umask 077
docker compose stop
docker compose run --rm --no-deps -T --entrypoint tar coda -C /data -czf - . > "../ledger-$(date +%Y%m%d-%H%M%S).tar.gz"
docker compose start
```

恢复先用新项目和空卷。将备份改为实际路径，确认新项目名未使用。恢复后在独立地址、原地址停写的情况下核对学生、课时、附件和授权。不要覆盖有数据的卷。

```sh
docker compose -p coda_restore run --rm --no-deps -T --entrypoint sh coda -c 'test -z "$(ls -A /data)" && tar -xzf - -C /data' < ../ledger.tar.gz
```

升级时保留 .env、项目名和卷，备份后在原目录更新代码，执行 `docker compose up -d --build --wait`。恢复测试通过再决定是否停用旧实例。此版不附带私人隧道、Mac 定时任务、原生签课表识别或个人收件台。备份和域名续期由部署者管理。

## 维护和验证

唯一的课务实现放在 runtime/src，构建目标是 //runtime:lesson。SQLite 与文件适配器在 runtime，空账本来自 empty.sql。网页资源在 web，设备授权和 AI 网关在 deploy。不要把个人站点、编译好的内核、数据库、日志或设备密钥打进镜像或提交到仓库。

- Dockerfile 从固定的 [Rattle 源码](https://github.com/anthropics/rattle/tree/3237c1496bb7566637d2bacf51c67d8c984d4e56) 与 [第三方编译器构建](https://github.com/aarondcarr/rattle-automata/releases/tag/build-3237c1496) 编译课务代码。更新工具时同时核对来源、版本、许可证和文件摘要。checked=off 表示不复用外部证明结果。不要将构建缓存或编译器放入运行镜像。
- 修改数据库结构时同时提供既有卷升级路径、空库初始化和回退测试。只改变 empty.sql 不会更新已有账本。
- 回归测试在独立的临时容器里创建虚构学生。安装 Node.js 22 或更高版本、playwright-core 和 Chrome，留空本机 28779 端口。执行以下命令。测试包括首次授权、MCP、API、草稿去重与拒绝、撤销密钥、断网重开、冲突保护和扣课后回读。预期冲突返回 409，最终输出 PASS。

```sh
docker build --platform linux/amd64 -t coda-check .
sh tests/run.sh coda-check
```

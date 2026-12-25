# 课达 · Coda

音乐老师的排课、签到、课时和课堂记录。电脑和手机打开同一个网站，AI 通过 MCP 或 HTTP API 申请操作。每套部署从空账本开始，资料保存在自己的 Docker 数据卷里。课程使用北京时间。

```text
电脑 / 手机 / AI
      ↓   本机回环，或通过 HTTPS 反向代理
网页和 AI 网关（Python）
      ↓   容器内回环
Rattle 课务服务 ⇄ SQLite 与附件适配器 ⇄ ledger 数据卷
```

只维护这一套后端和网页。不同部署只改变访问入口。参考 Mini 正式版，将原来分布在宿主机和容器的程序装在一个容器内。无需安装原生客户端，也不依赖作者的域名、隧道或个人引擎。

## 第一次打开

1. 安装并启动 Docker Desktop，Linux 可用 Docker Engine 和 Compose v2。下载 [源码 ZIP](https://github.com/wangyuyang2025/coda-kecda/archive/refs/heads/main.zip) 并解压到固定目录。
2. Mac 双击「启动课达.command」，Windows 双击「启动课达.bat」。首次需要联网构建 Rattle，耗时较长。系统限制脚本时，请在解压目录执行下方命令。
3. 浏览器打开 [本机课达](http://127.0.0.1:18779)，点「申请使用」。保持页面打开，把这台设备显示的六位码输入启动窗口。以后由管理设备在教务审批。

```sh
docker compose up -d --build --wait
# 打开网页、申请使用后执行
docker compose exec coda python deploy/service.py approve
```

| 想做什么 | 说明 |
| --- | --- |
| 在家里接手机、用租用服务器、接已有域名 | [部署、反代、备份和升级](deploy/README.md) |
| 报名、排课、扣课和撤销 | [老师使用指南](使用指南.md) |
| 添加到主屏幕、断网记课 | [手机和离线](手机和离线.md) |
| 让自己的 AI 查询或申请记课 | [连接 AI](连接AI.md) · [可复制的提示词](AI提示词.md) |

**已有用户先看这里。** 旧 Python 服务和原生客户端已退出当前发行目录。新容器不会自动导入旧账本。请保留原目录、设备权限和附件，先验证空实例，切换前单独做迁移和对账。不要让两套服务写同一个目录。新建空账本不代表旧记录丢失。

源码按 [PolyForm Noncommercial 1.0.0](LICENSE) 公开，限非商业用途，商业用途需另获许可。构建工具、第三方库各自遵循其许可证。

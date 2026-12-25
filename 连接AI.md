# 让 WorkBuddy 和其他 AI 随时连接课达

[首页](README.md) · [复制提示词](AI提示词.md) · [手机访问](deploy/README.md#让手机访问同一套课达)

已有学生、余额和课表就继续用原实例。用浏览器访问课达地址后加 `/openapi.json`，应看到 Coda 和 /ai/status。若返回 404，请先检查版本和代理。不要另建空账本。连接前请确认允许所选 AI 平台处理相关学生信息。

## 从课达里连接

1. 管理设备打开「教务 → 连接 AI」，核对地址，点「复制连接说明」。内容不含授权密钥或学生资料。粘贴给自己的 AI。
2. 支持本地 MCP 的桌面助手需要 uv 和系统凭据库。若平台要求手动添加，在同一个弹窗展开「MCP 和 API 设置」复制 MCP 配置。配置使用固定版本的课达连接脚本，首次下载需要联网。
3. 让 AI 调用 coda_status。把它返回的设备名和六位码与「教务」中的申请逐一比对，选择「只能看」或「能记账」。再查一次 coda_status，确认已返回设备编号和权限。只看见申请码仍在等待批准。
4. 需要 OpenAPI 的平台可从同一处复制导入地址及获取密钥的命令，按下文说明完成密钥配置。不能把 OpenAPI 地址当作远程 MCP 地址。仅支持远程 MCP 或纯聊天的平台无法靠粘贴说明直接连接。

只在自己的电脑运行本地命令。不要向 AI 发送终端中的凭据。接入后如需断开，请在「教务 → 已连的设备」撤销对应授权。

## WorkBuddy 首次连接

可以直接把[第一段提示词](AI提示词.md#连接已有课达)发给 AI。手动操作如下。

1. 在运行 WorkBuddy 的电脑上保存本仓库的 [connect.py](connect.py)。另一台电脑只需这一个文件和 [uv](https://docs.astral.sh/uv/)，无需复制课达数据。将文件留在固定目录，在该目录打开终端。
2. 运行下面一条命令。课达就在本机时可把网址换成 `http://127.0.0.1:18779`。首次运行需要联网安装连接器依赖，凭据保存在系统钥匙串或凭据管理器。

```sh
uv run --script connect.py https://lessons.example.org WorkBuddy
```

3. 在课达管理网页「教务 → 待审批的设备」核对 **AI · WorkBuddy** 和六位码。只查课就选「只能看」，需要扣课或约课选「能记账」。AI 申请不能批成管理员。批准后终端输出设备编号、权限和一段不含密钥的 JSON。
4. 在 WorkBuddy「专家·技能·连接器 → 连接器」添加自定义 MCP 连接器，命名为「课达」。选择本地 stdio。支持 JSON 时合并输出的 coda 项，保留已有连接器；表单模式把 command 填到命令，args 每项按原顺序填入参数。保存并启用。请用同一系统账户，保持脚本路径不变。参考 [WorkBuddy 连接器说明](https://www.codebuddy.cn/docs/workbuddy/From-Beginner-to-Expert-Guide/Function-Description/Connector)。
5. 新开对话说「用课达的 coda_status 检查连接，只告诉我设备编号和权限」。再新开一个对话查今天课程。两次设备编号一致即可。若新任务没看到工具，在输入框「＋ → 连接器」启用课达。无需再次发送安装提示或提供密钥。课达是自定义连接器，需要在每台电脑分别配置。

没有 uv 时，可在独立 Python 3.9+ 环境安装 `python3 -m pip install keyring pyperclip`，再用 `python3 connect.py 地址 WorkBuddy`。Linux 桌面需已解锁的系统密钥服务。没有安全凭据库时不要改用明文文件。在支持安全注入环境变量的部署中，MCP 模式也可由平台保管 CODA_TOKEN。

## 其他平台

- **支持本地 MCP**。将 WorkBuddy 改成平台名称，重复一次申请，使用输出配置。脚本通过标准输入输出提供工具，不要求平台支持浏览器自动操作。
- **支持 OpenAPI 和 Bearer**。先在可信电脑用独立名称运行 `uv run --script connect.py https://lessons.example.org 云端助手 --copy`。批准后 30 秒内将剪贴板内容粘贴到受信任平台的密钥栏，认证类型选 Bearer。导入 `https://lessons.example.org/openapi.json`，用 coda_status 测试。只在没有剪贴板同步及历史记录的私人电脑上使用该选项。不要把密钥粘贴到提示词、终端参数或 JSON 配置。云端平台必须能访问此 HTTPS 站点。
- **自建 HTTP 工具**。向 `/ai/status` 发 POST，Content-Type 为 application/json，正文为 `{}`，Authorization 由平台注入 Bearer 凭据。参数见本站 OpenAPI。只支持聊天或只支持远程 MCP、不能调用 HTTP 工具的平台无法直接使用本地 stdio 配置。

## 连接成功后

| 工具 | 行为 |
| --- | --- |
| coda_status | 返回本设备编号、权限、版本 |
| coda_today、coda_week | 按北京时间查指定日期和周一开始的一周 |
| coda_balance、coda_history、coda_notes | 按学生查询余额、流水和指定日期的课堂文字 |
| coda_book | 给已有学生约一节单次课，只修改指定周。先查 week 获取 revision，约课本身不扣课 |
| coda_attendance | 记上课、请假或旷课 |
| coda_payment | 记缴费课时和可选金额 |
| coda_save_note | 替换该生当天的上课内容，先读取原文 |

「能记账」允许工具直接写入。**需要每笔都确认时，请在 AI 平台开启写工具调用前询问**。提示词无法强制拦截写入。做不到且不希望自动写时只授「只能看」。改固定课表、撤销、删除、学生报名和设备审批请在网页完成。

同一笔缴费或考勤沿用同一 client_id，新的一笔另用 UUID。超时先回读，不盲目重试。约课碰到旧版本或冲突会返回 409，重新查周课表并请老师确认。只读设备写入返回 403。撤销后返回 401。

## 停用或换权限

先在「教务 → 已连的设备」撤销对应 AI，再在原命令末尾加 `--forget` 清理本机保存的凭据。在平台移除连接器或密钥。换权限时重新申请。不要共享管理员浏览器的 Cookie。若换了网址，先停用旧授权，按新地址连接同一个实例。

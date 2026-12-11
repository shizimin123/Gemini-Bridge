# 服务器直连部署方案（dev 分支）

> 状态：实施中 · 分支 `dev`（基于 main @ v0.2.2）· 日期：2026-12-11
> 目标：Gemini 网页版**直连公网服务器**上的本服务，对注册项目目录进行日常开发，彻底废弃 Cloudflare Quick Tunnel。

## 1. 背景与决策

原架构将 MCP 服务跑在个人电脑上，用免费 Quick Tunnel 对外暴露——那是为「无公网 IP 的家用机」设计的弯路。
本服务器自身即是公网主机（80/443 直接可达），数据面改用 `serve --origin` + nginx TLS 反代。

**授权决策（用户于 2026-12-11 确认）：**

| 决策项 | 结论 |
|---|---|
| read / write / delete / push / command | **全部 allow**，不做逐次审批 |
| 已注册任务（run_task） | allow |
| power（关机/挂起整机） | **deny**，且 serve 不加 `--enable-power`，工具不注册 |
| 插件（web / godot） | 不安装，policy plugins 为空 |

**风险承认与止损三件套**（放弃逐次审批的前提）：

1. `run_command` 以当前运行用户执行任意 shell，无命令白名单兜底；文件工具的硬编码禁区（`~/.ssh` 等）仍然生效，但命令类不经过路径守卫；
2. 目标项目目录全程保持 Git 干净、勤提交，这是唯一的「撤销键」；
3. 审计留痕照常生效：每一笔调用记录在 `control.sqlite3` 的 `activity` 表，事后可查。

随时可用 `gemini-bridge policy <project> --write ask ...` 一键降权回「逐次审批」模式（见 §7）。

## 2. 目标架构

```
Gemini 云端 ──HTTPS──> nginx :443（TLS 终止）──> 127.0.0.1:47645（gemini-bridge serve）
                                                      │
                                      /path/to/your-project（已注册项目）
```

- MCP 服务**保持只监听 127.0.0.1**，公网面积收敛为 nginx 上一个标准 443 站点；
- 认证不变：OAuth 2.1 + PKCE，仅允许 Google 官方回调域；首次配对需在服务器终端执行 `approve`；
- 数据面的完整性防护原样保留：sha256 乐观锁、原子落盘（临时文件 + os.replace）、CRLF/权限位保留、路径守卫；
- 控制面变化：审批链路不再使用（全 allow），权限初始化由本分支新增的 CLI 子命令完成。

## 3. 前置环境要求

| 项 | 要求说明 |
|---|---|
| nginx | 已安装并监听 80/443，支持 HTTP/1.1 反向代理与禁缓冲 |
| TLS 证书 | Let's Encrypt 或其他受信任 HTTPS 证书（可配合 certbot 自动续期） |
| DNS | 独立子域（如 `gb.example.com`）需配置 A 记录指向服务器，或复用既有 HTTPS 域名 |
| Python | 3.11 及以上版本，支持 `venv` 创建虚拟环境 |
| 端口 | 本机回环端口 `47645` 空闲（仅监听 `127.0.0.1`，不对外开放） |
| 防火墙 / 安全组 | 仅开放 80/443，禁止对公网放行 `47645` |
| 仓库权限 | 仓库目录与状态目录归属运行服务的普通非 root 用户 |

## 4. 本分支代码改造

新增三个 CLI 子命令（`backend/gemini_bridge/cli.py`，均不需要服务在运行，但需要 `runtime.json` 存在，即至少启动过一次 serve）：

```text
gemini-bridge connections                     # 列出已配对的 Gemini 连接
gemini-bridge allow-all <project> [-y]        # 全授权：read/write/delete/push/command/tasks=allow, power=deny
gemini-bridge policy <project> [选项]          # 精细降权（任一类别设 allow/ask/deny）
    --read/--write/--delete/--push/--power MODE
    --command-mode MODE [--command-prefixes npm,git]
    --tasks-mode MODE
    --connection CID                          # 只作用于单个连接（默认作用于全部）
```

实现要点：

- 策略写入复用 `Store.save()`（带 revision 乐观锁与字段校验），不绕过任何校验；
- 保存前先 `Store.sync_links(origin, links)`，把 `OwnerAuth.connections()` 的真实连接同步进 `current_links` 表（`save()` 要求 `connectionId` 已存在于该表，这是原服务端 `Permissions.sync_links()` 的等价逻辑）；
- revision 读取与 `save()` 分两个事务执行，避免 SQLite 自锁；
- 插件能力键从 `store.catalog()` 读取，服务从未运行或目录缺失时回退为「无插件、命令可用」；
- 单元测试 `backend/tests/test_policy_cli.py` 覆盖：allow-all 全字段断言、policy 继承上一版本默认值、未知项目/未知连接拒绝；`scripts/check.py` 的 `unittest discover` 自动收录。

### 4.1 远程监控模式与灵动岛适配（`/monitor/*`）

为在服务器直连部署下保留本地浏览器的灵动岛实时观测体验（工具流光、当前调用摘要、历史记录与命令输出、一键 `@` 激活、停止运行中远程命令），同时不向公网暴露权限/审批/工作区写接口，新增：

- **后端（`backend/gemini_bridge/monitor.py`、`service.py`、`cli.py`）**：
  - 默认关闭；仅在 `gemini-bridge serve --enable-monitor`（或 `GEMINI_BRIDGE_MONITOR=1`）时注册路由；
  - 256 位随机密钥保存在 `~/.local/state/gemini-bridge/monitor_token.json`，由 `gemini-bridge monitor-token [--rotate]` 查看或轮换（轮换实时生效，无需重启）；
  - 仅注册 4 个受 Bearer Token 保护的端点（鉴权失败返回 `404` + `Cache-Control: no-store`）：
    - `GET /monitor/dashboard`（下发 `mode: "remote-monitor"` 与只读能力标志）
    - `GET /monitor/activity`（分页活动日志，自动脱敏 Bearer/token/password/私钥）
    - `GET /monitor/approvals`（只读待审详情，自动脱敏）
    - `POST /monitor/calls/{call_id}/stop`（通过 `asyncio.to_thread` 非阻塞终止正在运行的 `stoppable` 命令）
- **浏览器扩展（`extension/`）**：
  - 清单新增 `optional_host_permissions: ["https://*/*"]`，保存远程地址时仅向浏览器动态申请该单一域名权限；
  - 扩展侧边栏顶部新增「连接模式（本机服务 / 远程监控）」配置与连通性测试，Token 仅由扩展后台使用、绝不注入网页上下文；
  - 进入 `remote-monitor` 模式后，灵动岛保持停泊、流光、实时摘要、记录抽屉、`@` 激活与停止命令可用；权限修改、审批按钮、添加/删除工作区与打开本地路径按钮均保留展示并统一置灰禁用。

nginx 监控路由（置于现有 443 `server {}` 内，限流区放在 `http {}`）：

```nginx
# http {} 块
limit_req_zone $binary_remote_addr zone=gb_monitor_read:10m rate=5r/s;
limit_req_zone $binary_remote_addr zone=gb_monitor_stop:10m rate=1r/s;

# 443 server {} 块
location ~ ^/monitor/calls/[0-9a-f]{32}/stop$ {
    limit_except POST { deny all; }
    limit_req zone=gb_monitor_stop burst=3 nodelay;
    client_max_body_size 1k;

    proxy_pass http://127.0.0.1:47645;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Connection "";
    proxy_buffering off;
}

location ^~ /monitor/ {
    limit_except GET { deny all; }
    limit_req zone=gb_monitor_read burst=10 nodelay;

    proxy_pass http://127.0.0.1:47645;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header Connection "";
    proxy_buffering off;
}
```

## 5. 部署步骤

```bash
# 0) 仓库归属：sudo chown -R <user>:<user> /path/to/Gemini-Bridge
# 1) 后端环境
python3 -m venv ~/venvs/gb
~/venvs/gb/bin/pip install -e /path/to/Gemini-Bridge/backend
# 2) 注册项目（项目名默认取目录名）
~/venvs/gb/bin/gemini-bridge add /path/to/your-project
# 3) 域名（二选一）
#    a. 加 A 记录 gb.example.com → <SERVER_IP>，然后：
#       sudo certbot certonly --webroot -w /var/www/html -d gb.example.com
#    b. 复用既有域名 existing.example.com，在既有 443 server 内加 /mcp、/owner、/upload、
#       /download、/healthz 与 OAuth 发现路径反代 127.0.0.1:47645（无需新证书、无需 DNS 操作）
# 4) nginx：反代配置（见下）
sudo nginx -t && sudo systemctl reload nginx
# 5) 常驻服务（systemd user 级）
mkdir -p ~/.config/systemd/user
#    写入 gemini-bridge.service（ExecStart=... serve --origin https://<域名> [--enable-monitor]）
systemctl --user daemon-reload && systemctl --user enable --now gemini-bridge
sudo loginctl enable-linger <user>
# 6) Gemini 侧配对
#    网页添加自定义连接应用，粘贴 https://<域名>/mcp
#    首次弹审批页 → 服务器终端：~/venvs/gb/bin/gemini-bridge approve <配对码>
# 7) 授权（本分支新增）
~/venvs/gb/bin/gemini-bridge connections       # 应能看到 1 条连接
~/venvs/gb/bin/gemini-bridge allow-all <project> -y
```

**方案 b 补充（共享域名必配）**：与既有站点共享域名时，除 `/mcp`、`/owner/`、`/upload/`、`/download/`、`/healthz` 外，
**必须**同时反代 OAuth 2.1 发现与端点路径，否则 Gemini 报「Gemini 不支持此 MCP 服务器使用的身份验证方法」：
`/.well-known/oauth-authorization-server`（正则同时覆盖 `oauth-protected-resource`）、`= /authorize`、`= /token`、`= /register`、`= /revoke`。
均指向 `127.0.0.1:47645`。GET 探测的预期响应：发现文档 200；authorize 400（缺参数）；token/register/revoke 405（仅接受 POST）。

nginx 关键配置（独立 server 块方案 a；streamable HTTP 需禁缓冲）：

```nginx
server {
    listen 443 ssl http2;
    server_name gb.example.com;            # 方案 b 时为 existing.example.com + 路由分支
    ssl_certificate     /etc/letsencrypt/live/gb.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/gb.example.com/privkey.pem;
    location / {
        proxy_pass http://127.0.0.1:47645;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header Connection "";
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }
}
```

**验收清单**：

1. `curl -s https://<域名>/healthz` 返回 `ready`；
2. Gemini 配对成功，新聊天中 `@` 可选择本地连接；
3. 令 Gemini `file_access_scope` → 正常返回已注册项目信息（read 通）；
4. 令 Gemini `write_file` 新建测试文件 → **无需审批直接成功**，文件内容正确（全 allow 生效）；
5. `run_command` 跑 `git -C /path/to/your-project status` → 正常返回；
6. 令 Gemini 尝试 `shutdown_pc` → 工具不存在（power 未注册）。

## 6. 任务规划

| # | 任务 | 内容 | 状态 |
|---|---|---|---|
| T1 | 仓库准备 | 调整目录归属，建 dev 分支 | 完成 |
| T2 | 计划文档 | docs/server-direct-deploy.md（本文件） | 完成 |
| T3 | CLI 开发 | connections / policy / allow-all 三子命令 | 完成 |
| T4 | 单元测试 | test_policy_cli.py + unittest 全绿 | 完成 |
| T5 | 后端环境 | venv + pip install -e | 完成 |
| T6 | 域名与证书 | DNS A 记录 / 复用既有域名，certbot | 完成（方案 b：复用既有域名） |
| T7 | nginx 反代 | 独立 server 块或路径路由 + healthz 验证 | 完成 |
| T8 | 常驻服务 | systemd user 单元 + linger + serve 启动 | 完成 |
| T9 | 项目注册与配对 | add /path/to/your-project；在 Gemini 侧完成 OAuth 并执行 approve | 待人工操作 |
| T10 | 授权与验收 | allow-all `<project>`；执行 §5 验收清单 1–6 | 待 T9 |

> T6–T8 若 DNS 尚未加记录，可先用方案 b（复用既有域名）打通全链路，之后再切独立子域（改 nginx + origin 重启即可，需重新配对）。

## 7. 安全预案与回滚

| 场景 | 操作 |
|---|---|
| 临时降权（回到逐次审批） | `gemini-bridge policy <project> --read allow --write ask --delete ask --push ask --command-mode ask --tasks-mode ask` |
| 彻底断开外部访问 | `systemctl --user stop gemini-bridge`（或移除 nginx 路由后 reload） |
| 代码回退 | `git checkout main`（dev 仅为新增 CLI 与可选监控模块，无侵入改动）；或 revert 对应提交 |
| 配对重来 | `rm -rf ~/.local/state/gemini-bridge`（连策略一起重置，需重新配对 + allow-all） |
| 查审计记录 | `sqlite3 ~/.local/state/gemini-bridge/control.sqlite3 'select * from activity order by created desc limit 20'` |
| 敏感目录自检 | 状态目录 `chmod 700`；确认不在 Git/备份盘同步范围内 |

## 8. 约束与红线

- uvicorn 始终绑定 127.0.0.1，**不得**改为 0.0.0.0；安全组不得为 47645 开放入站；
- serve 不得加 `--enable-power`；
- 状态目录（`~/.local/state/gemini-bridge`）含配对凭证与控制数据库，权限 0700，禁止外发；
- 若服务器同时承载其他既有站点，改 nginx 前必须 `nginx -t`，只增不改既有站点行为；
- 请勿将包含真实服务器 IP、私有域名、令牌或密钥的配置文件提交到公开仓库。

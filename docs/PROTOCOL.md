# Gemini Bridge 通用开源版前后端协议与插件契约（v1）

本文件定义 **Gemini Bridge 开源通用版** 的浏览器扩展（`extension/`）与本机服务/原生宿主（`backend/`、`plugins/`）之间的唯一契约。

---

## 1. 统一身份与安全边界

- **产品名称**：`Gemini Bridge`
- **Native Messaging Host 名称**：`com.geminibridge.host`
- **Firefox 扩展 ID**：`gemini-bridge@geminibridge.local`
- **Chromium 固定扩展 ID**：`emacdnjklablpggjeffmmnmjpfdjieal`（由 `extension/manifest.chromium.json` 内固定公钥推导，安装脚本自动预注册）
- **网页作用域**：仅限 `https://gemini.google.com/*`（`all_frames: false`），绝不申请 `<all_urls>`。
- **本机控制面**：所有权限修改与审批决议均**仅通过本机 Native Messaging** 到达 `native_host.py`，绝不暴露公网 HTTP 控制接口。
- **默认监听**：本机 MCP 服务仅监听 `127.0.0.1`（默认端口 `47645`，可通过 `GEMINI_BRIDGE_PORT` 覆盖）；公网 HTTPS 访问通过用户显式启动的临时隧道（Cloudflare Quick Tunnel，遇 429 或不可用时自动降级到 `localhost.run` SSH 隧道，亦可通过 `--tunnel-provider` 指定）、Cloudflare Named Tunnel 固定域名隧道或自带反向代理接入。
- **零私有残留**：仓库内严禁包含个人 IP、域名、路径、密钥、凭证，以及任何私有部署的历史旧名。

---

## 2. Native Messaging v1 协议（Firefox + Chromium 通用）

扩展侧通过 `browser.runtime.sendNativeMessage("com.geminibridge.host", req)`（Firefox）或 `chrome.runtime.sendNativeMessage("com.geminibridge.host", req)`（Chrome / Edge / Brave）调用本机宿主。

- 请求信封：`{ "v": 1, "op": "<op>", ...fields }`
- 成功响应：`{ "v": 1, "ok": true, "data": ... }`
- 错误响应：`{ "v": 1, "ok": false, "error": { "code": "<string>", "message": "<string>" } }`

### 2.1 `dashboard.get`
请求：`{ "v": 1, "op": "dashboard.get" }`。可选 `"chatPath": "/app/<chat_id>"` 为当前 Gemini 聊天的路径（须以 `/` 开头）；传入时，`chatSessions` 除最近 50 条外，还包含当前连接中路径完全匹配的已登记会话（去重，不含凭证），确保即使该聊天超出最近 50 条或经历过跨隧道重绑也能同步；旧版宿主若未支持该字段会返回 `invalid_request`，前端自动回退无参请求。

响应 `data`：
```json
{
  "service": {
    "state": "ready",
    "version": "0.2.3",
    "port": 47645,
    "origin": "https://example.trycloudflare.com"
  },
  "projects": [
    {
      "id": "my-project",
      "path": "/path/to/my-project",
      "tasks": ["test", "lint"],
      "isDefault": true
    }
  ],
  "registry": "ready",
  "enforcement": "active",
  "mode": "local",
  "capabilities": {
    "command": true,
    "workspaceAdd": true,
    "workspacePick": true,
    "workspaceRemove": true,
    "pathReveal": true,
    "fileCards": true,
    "sessionTickets": true,
    "sessionTicketPromote": true,
    "sessionModes": true,
    "sessionProjects": true,
    "ownerNoteScopes": true,
    "uiLanguage": true
  },
  "uiLanguage": {
    "pref": "auto",
    "effective": "en",
    "supported": ["en", "zh-CN"]
  },
  "plugins": [
    {
      "id": "godot",
      "name": "Godot 试玩与诊断",
      "description": "在隔离窗口启动游戏、截屏、录动图与场景诊断",
      "permissionKey": "godot",
      "risk": "normal"
    }
  ],
  "ownerNotes": [
    {
      "id": "a1b2c3d4e5f60718",
      "cid": "conn_xxx",
      "text": "先检查测试结果",
      "mode": "note",
      "from": "owner",
      "scope": "session",
      "sessionPath": "/app/chat-a",
      "status": "queued",
      "createdAt": "2026-12-01T00:00:00.000+00:00",
      "deliveredAt": null,
      "deliveredTool": null
    }
  ],
  "chatSessions": [
    {
      "cid": "conn_xxx",
      "path": "/app/chat-a",
      "mode": "inherit",
      "project": "my-project",
      "revision": 1
    }
  ],
  "connections": [
    { "id": "conn_xxx", "label": "Gemini · 78b697bb" }
  ],
  "policies": [
    {
      "projectId": "my-project",
      "revision": 1,
      "policy": {
        "connectionId": "conn_xxx",
        "read": "allow",
        "write": "ask",
        "delete": "ask",
        "push": "deny",
        "power": "deny",
        "command": "ask",
        "commandAllowPrefixes": ["npm", "pytest"],
        "tasks": { "test": "allow", "lint": "ask" },
        "plugins": { "godot": "ask" }
      }
    }
  ],
  "pendingCount": 0,
  "activeCalls": [],
  "lastToolCall": null
}
```

> 说明：
> - 核心未安装任何插件时，`plugins` 为空数组 `[]`，每条策略的 `policy.plugins` 为 `{}`；前端自动不显示任何 Godot 或其他插件专属开关。
> - `service.origin`、`service.version`、`service.port` 为可选信息字段，未启动或离线时可省略或为 `null`。
> - `ownerNotes` 返回当前实例最近 10 条中途插话与脚本回执记录（离线时为 `[]`）；`chatSessions` 返回当前活跃连接下已登记的非草稿聊天会话（不含凭证；默认按最新返回最多 50 条，传入 `chatPath` 时确保该聊天被纳入其中）。

- `activeCalls` 为正在执行的 MCP 工具，按开始时间从新到旧。每项为 `{id,action,projectId,startedAt,stoppable?,approvalId?,sessionPath?}`；当该调用为可由本机立即中断的执行（如 `run_command` / `run_task`）时设置 `stoppable: true`。通过审批启动的作业带上对应的 `approvalId`，审批卡用它匹配停止目标。后台作业直到退出才移出列表。
- `lastToolCall` 为最近结束的 MCP 工具调用，形如 `{id,action,projectId,status,createdAt,sessionPath?}`，`createdAt` 为结束时间。一次调用从执行中转为最近调用时沿用同一个 ID。等待审批、未执行的拒绝、审批状态查询与撤销、控制台保存权限均不计为工具执行。离线时是 `[]` 和 `null`；旧宿主可能省略字段。
- `sessionPath` 是该调用绑定的会话路径。草稿转正时，已有调用也会更新为正式路径。页内灵动岛用它过滤执行状态，缺省时兼容原有显示；侧边栏和桌面伴侣仍监控全部调用。
- `uiLanguage` 为本机统一的界面语言状态（持久化在状态目录 `ui_prefs.json`），浏览器扩展与桌面伴侣共享同一配置源。可通过 `prefs.setLanguage`（`{"v": 1, "op": "prefs.setLanguage", "lang": "auto" | "en" | "zh-CN"}`）在服务在线或离线时更新。

### 2.2 `policy.save`
请求：
```json
{
  "v": 1,
  "op": "policy.save",
  "projectId": "my-project",
  "revision": 1,
  "policy": {
    "connectionId": "conn_xxx",
    "read": "allow",
    "write": "ask",
    "delete": "ask",
    "push": "deny",
    "power": "deny",
    "tasks": { "test": "allow", "lint": "ask" },
    "plugins": { "godot": "ask" }
  }
}
```
- 所有权限值严格为 `"allow" | "ask" | "deny"`。
- `tasks` 仅允许包含该项目已登记的任务名；`plugins` 仅允许包含当前已加载插件声明的 `permissionKey`。
- 版本不匹配时返回 `error.code === "revision_conflict"`。
- 响应 `data`：`{ "projectId", "revision", "policy" }`。

### 2.3 `approvals.list`
请求：`{ "v": 1, "op": "approvals.list" }`（可选 `"cursor"` 分页）

响应 `data`：
```json
{
  "items": [
    {
      "id": "apr_xxx",
      "connectionId": "conn_xxx",
      "source": "Gemini · 78b697bb",
      "action": "apply_patch",
      "actionLabel": "局部修改文件（补丁）",
      "risk": "normal",
      "projectId": "my-project",
      "targets": ["/path/to/file.py"],
      "diff": "--- a/file.py\n+++ b/file.py\n...",
      "impact": "修改 1 个文件（+2 / -1 行）",
      "allowOptions": [{"decision":"allow_all","label":"允许全部"}],
      "createdAt": "2026-12-01T00:00:00Z",
      "expiresAt": "2026-12-01T00:05:00Z",
      "status": "pending"
    }
  ],
  "nextCursor": null
}
```
- `actionLabel` 与 `risk`（`"normal" | "high"`）为可选字段，缺省时前端按 `action` 自动映射。
- 待审卡的 `allowOptions` 列出「允许一次」和「拒绝」以外可用的持久放行选项。若只有会话要求逐次审批，列表为空。为空或旧后端未提供时，前端只显示单次放行和拒绝。

### 2.4 `approvals.decide`
请求：`{ "v": 1, "op": "approvals.decide", "id": "apr_xxx", "decision": "allow_once" | "allow_similar" | "allow_all" | "deny" | "cancel" }`
- `allow_similar`（仅用于可安全提取单一命令前缀的 `run_command` 审批）：在同一 SQLite 事务内批准当前请求，并将该命令前缀（如 `"npm"`）加入项目策略的 `commandAllowPrefixes`（保持 `command: "ask"`），使同版本其他旧待审请求变为 `stale`。若审批属于含管道/串联/子 shell 的复合命令，后端不提供 `allow_similar` 选项（仅允许 `allow_once` 或 `allow_all`）。
- `allow_all` 在同一 SQLite 事务内批准当前请求并把对应的权限键（含 `command`、插件权限键或单个任务名）设为 `allow`，同时使同版本其他旧待审请求变为 `stale`；高危权限仍独立隔离。
- 常见错误码：`already_decided`、`revision_conflict`、`approval_refresh_required`。

> `approvals.list` 中每条 `run_command` 待审批项可附带可选字段：
> - `command`（字符串，原始命令文本，前端用于代码块高亮展示）
> - `cwd`（字符串，执行目录）
> - 命令持久放行选项示例：`[{"decision":"allow_similar","label":"允许同类 (npm)","prefix":"npm"},{"decision":"allow_all","label":"允许所有命令"}]`。仅在两个选项都可用时显示切换按钮。

### 2.5 `activity.list`
请求：`{ "v": 1, "op": "activity.list", "cursor": null }`

响应 `data`：`{ "items": [...], "nextCursor": "<string|null>" }`

### 2.6 `calls.stop`
请求：`{ "v": 1, "op": "calls.stop", "id": "<activeCall.id>" }`
- 仅经由本机 Native Messaging 控制面触发，用于用户在 Gemini 网页点击停止无响应时，直接从灵动岛一键终止正在本机执行的命令（及其整棵子进程树）。
- 响应 `data`：`{ "id": "<activeCall.id>", "stopped": true, "status": "interrupted" }`；若调用已结束则返回 `already_finished` 或 `not_found`。

### 2.7 `projects.add`
请求：`{ "v": 1, "op": "projects.add", "path": "/workspace/demo", "name": "demo", "makeDefault": false }`
- 仅通过本机 Native Messaging 控制面调用，且只允许在扩展界面中由用户明确提交表单触发；前端先检查 `dashboard.get` 的 `capabilities.workspaceAdd === true`，扩展方法为 `addWorkspace(path, name = "", makeDefault = false)`。
- `path` 必须为本机已有、非受保护目录的绝对路径；`name` 为空时由服务端自动生成 ID；首个工作区自动成为默认项。
- 重复提交相同目录返回已有项；对已有项指定 `makeDefault: true` 会将其更新为默认目录。登记本身**不写权限策略、不自动授予任何新权限**。
- 成功响应 `data`：`{ "id": "<string>", "path": "<string>", "tasks": ["..."], "isDefault": <boolean> }`，此时目录已落盘并可用于 MCP 调用，前端立即刷新总览并选中该项。
- 常见错误码：不存在/受保护/非绝对路径返回 `invalid_path`；无效简称返回 `invalid_name`；名称占用/目录重叠/达到 64 个上限返回 `project_conflict`；宿主离线返回 `unavailable`。

#### 2.7.1 `projects.remove`
请求：`{ "v": 1, "op": "projects.remove", "projectId": "demo" }`
- 仅通过本机 Native Messaging 控制面调用，且只允许在扩展或桌面伴侣界面中由用户二次确认后触发；前端先检查 `dashboard.get` 的 `capabilities.workspaceRemove === true`，扩展方法为 `removeWorkspace(projectId)`。
- 仅从已登记工作区白名单中移除该项目，**绝不删除磁盘上的任何真实目录与文件**；同时在事务内将该项目未决审批标记为 `stale` 并清除其权限策略记录。若移除的是当前默认工作区，自动将剩余首个工作区设为新默认项（无剩余项时为 `null`）。
- 成功响应 `data`：`{ "removedId": "<string>", "defaultProjectId": "<string|null>", "projectsCount": <number> }`。
- 常见错误码：名称格式非法返回 `invalid_name`；项目不存在返回 `not_found`；基础配置受保护或磁盘配置已外部修改返回 `project_conflict`；宿主离线返回 `unavailable`。

#### 2.7.2 `projects.pick`
请求：`{ "v": 1, "op": "projects.pick", "initialPath": "/workspace" }`（`initialPath` 可选）
- 仅通过本机 Native Messaging 控制面调用；前端先检查 `dashboard.get` 的 `capabilities.workspacePick === true`。
- 唤起操作系统原生文件夹选择对话框，仅返回用户选中的目录绝对路径，**不会自动写入工作区白名单**（由前端填入表单并经用户确认后再提交 `projects.add`）。
- 成功响应 `data`：`{ "path": "<selected_abs_path|null>", "cancelled": <boolean> }`（用户取消选择时 `path` 为 `null` 且 `cancelled` 为 `true`）。
- 常见错误码：`initialPath` 格式非法返回 `invalid_path`；当前桌面环境无可用目录选择器或宿主离线返回 `unavailable`。

### 2.8 `path.reveal`
请求：`{ "v": 1, "op": "path.reveal", "path": "/workspace/demo/src/app.py", "projectId": "demo" }`（`projectId` 可选）
- 仅通过本机 Native Messaging 控制面调用，绝不暴露给 MCP 工具，仅允许用户在网页回复中主动点击本机路径按钮时触发；前端先检查 `dashboard.get` 的 `capabilities.pathReveal === true`，扩展方法为 `revealPath(path, projectId = null)`。
- `path` 支持本机绝对路径，也支持配合 `projectId`（缺省用默认工作区）解析的相对路径；必须为本机已存在的普通文件或目录，拒绝空串、NUL 字符、协议 URL（如 `file://` / `http://`）以及受保护的 Bridge 状态/凭据目录。
- **边界约束**：开源版及常规模式下仅允许定位已登记工作区范围内的路径（规范化解析符号链接后校验）；现役版若当前连接已开启账号级访问，可放行该系统账号可访问的普通已有路径，但仍屏蔽 Bridge 自身凭据与状态目录。
- **仅定位、绝不执行**：本操作只打开系统文件管理器并选中目标（绝不直接启动/执行文件或脚本）：
  - Linux：文件优先通过 `org.freedesktop.FileManager1.ShowItems` 在文件管理器中高亮定位，失败时退回 `xdg-open` 打开其父目录；目录直接打开该目录；
  - Windows：文件通过 `SHOpenFolderAndSelectItems` 按完整 Shell 项目标识高亮选中，目录通过 `Shell.Application.Explore` 打开；路径以 Unicode 值传递，逗号、空格均保留。
  - 启动文件管理器后立即返回，不阻塞原生通道响应。
- 成功响应 `data`：`{ "path": "<resolved_abs_path>", "kind": "file" | "directory", "revealed": true }`。
- 常见错误码：格式非法/受保护路径返回 `invalid_path`；目标不存在返回 `not_found`；超出允许工作区范围返回 `outside_workspace`；宿主离线或桌面环境无法唤起文件管理器返回 `unavailable`。

#### 2.8.1 `fileCards.resolve` 与 `fileCards.reveal`
- 请求：
  - 校验：`{ "v": 1, "op": "fileCards.resolve", "fileRef": "gbf_<32位小写十六进制>", "chatPath": "/app/<chat_id>" }`
  - 定位：`{ "v": 1, "op": "fileCards.reveal", "fileRef": "gbf_<32位小写十六进制>", "chatPath": "/app/<chat_id>" }`
- 仅在 `dashboard.get` 声明 `capabilities.fileCards === true` 时启用。`fileRef` 由本机 MCP 工具返回结果颁布，绑定当前聊天会话路径 `chatPath`（前端必须取当前 Gemini 标签页的 `location.pathname`，绝不采信模型输出的路径）。
- 前端仅识别已生成完毕的 Gemini 回复中首行为 `GB_FILES_V1`、其余为严格 JSON `{"files":[{"label":"...","fileRef":"gbf_<32位小写十六进制>"}]}`（1–8 条且 `fileRef` 不重复）的独立代码块；全部条目通过 `fileCards.resolve` 后才原地隐藏该代码块并渲染文件卡片，任意失败均保留原文、不猜路径、不回退旧版正文路径扫描。
- 仅在真实用户点击卡片时用相同 `{ fileRef, chatPath }` 调用 `fileCards.reveal`；定位行为与 `path.reveal` 一致（仅在文件管理器中高亮选中，绝不执行）。
- `fileCards.resolve` 成功响应 `data`：`{ "path": "<resolved_abs_path>", "kind": "file" | "directory" }`；`fileCards.reveal` 成功响应 `data`：`{ "path": "<resolved_abs_path>", "kind": "file" | "directory", "revealed": true }`。

---

### 2.9 会话凭证与手动发送

宿主声明 `capabilities.sessionTickets` 后，扩展通过本机 `session.ticket` 请求登记或查询当前聊天的会话凭证：

```json
{ "v": 1, "op": "session.ticket", "cid": "conn_xxx", "path": "/app/<chat_id>", "draftToken": "GB-4F8A-9C2E-1B7D", "lookupOnly": false, "promoteOnly": false }
```

- `draftToken`（字符串）、`lookupOnly`（布尔值，默认 `false`）与 `promoteOnly`（布尔值，默认 `false`）均为可选字段（`lookupOnly` 与 `promoteOnly` 互斥）。
- **只读查询（`lookupOnly: true`）**：仅查询 `(cid, path)` 是否已登记凭证；已登记时返回 `{ "sessionToken", "mode", "project", "revision" }`，未登记时返回 `{ "sessionToken": null }`，**不**创建新会话、不触发重绑，也不会将该连接切入强制凭证校验模式。
- **安全只升级（`promoteOnly: true`，需声明 `capabilities.sessionTicketPromote`）**：供扩展自动自愈使用。仅当 `(cid, path)` 已登记或 `draftToken` 命中本地库中可安全升级的 `draft:*` / 断线可重绑会话时才升级并同步迁移 `active_tool_calls`/`last_tool_calls`，返回 `{ "sessionToken", "mode", "project", "revision", "promoted": true | false }`；绝不签发新凭证、不劫持其他正式聊天，也不因未命中而抛错（未命中返回 `{ "sessionToken": null, "promoted": false }`）。
- **签发与重复领取**：正常调用（`lookupOnly: false`）返回 `{ "sessionToken", "mode", "project", "revision" }`，重复领取返回原值。新凭证采用 `GB-XXXX-XXXX-XXXX` 短码（每个 `X` 为一位大写十六进制字符）；已登记的 UUIDv4 凭证继续有效。
- **草稿转正**：新聊天先用独立的 `draft:<uuid>` 登记，跳转正式聊天路径后携带首条用户消息里的原 `draftToken` 认领，后端同步将 `chat_path`（及进行中/最近工具调用的 `chat_path`）迁移为正式路径。
- **跨隧道重启重绑与本地库重置恢复**：
  - 当临时隧道重启并重新配对产生新 Gemini 连接 `cid` 后，对旧聊天携带原消息中的 `draftToken`（匹配相同正式 `chat_path` 或草稿）调用 `session.ticket`，后端会将原会话记录（含原 `sessionToken`、会话 `mode` 与已绑定的 `project`）重绑到新连接；
  - 若旧聊天未携带 `draftToken`，但本地库存在同一正式 `chat_path` 且归属已断开旧 Gemini 连接的历史会话，后端同样自动将其重绑到当前新连接并沿用原凭证与设置；
  - 若传入的 `draftToken` 在本地数据库中已不存在（例如重置状态目录或重装后），在正式聊天路径的 Gemini 连接上后端会直接签发一条新的服务端凭证，避免旧聊天陷入凭证死锁。

点「激活」时，扩展把连接器、会话编号和原正文排成多行草稿，由用户检查后亲自发送。以下首行代表选中的连接器：

```text
@Gemini Bridge
会话编号：GB-4F8A-9C2E-1B7D

请查看本机项目。
```

单独点「填入凭证」时，扩展将编号另起一行追加到已有草稿。扩展也能识别旧消息抬头 `[Gemini Bridge · session_token=<凭证>]`。

连接首次登记会话后，每次 MCP 工具调用（含审批查询和取消）都须将编号原样传入 `session_id` 参数（`tools/list` 已将 `session_id` 列入 `required`；尚未登记任何会话的连接传空字符串 `""` 或省略均可放行）。后端兼容旧参数 `session_token`；两者同时提供时优先使用 `session_id`。已绑定会话的工具返回均会附带 `_session_id`（审批后台落库不写入该字段），方便长上下文对话连续沿用。凭证须属于当前已认证连接；缺少或无效时本次工具不执行，并在区分缺传与无效错误中优先引导核对上下文/`_session_id` 重试或由用户点「填入凭证」后重试。尚未登记任何会话的连接仍可省略或传空凭证。

宿主声明 `capabilities.sessionModes` 后，`dashboard.get` 会返回当前连接已登记的 `chatSessions`（`[{ cid, path, mode, project, revision }]`，不含凭证），本机界面可通过 `session.mode`（`{ "v": 1, "op": "session.mode", "cid", "path", "mode" }`）为指定会话设置收紧模式：
- `inherit`（默认）：完全沿用 `(cid, project)` 项目权限；
- `readonly`：仅放行只读操作（`read`），写/删/推送/命令/电源/非只读插件直接拒绝；
- `ask`：将项目策略中的非只读 `allow` 降级为 `ask`，保持项目明确 `deny` 不提权；
- `disabled`：暂停本会话全部本机工具（仅保留审批查询/取消）。
修改会话模式会递增会话 `revision`，并自动失效该会话名下待审批请求，不影响同一连接的其他并发会话。

宿主声明 `capabilities.sessionProjects` 后，本机界面可通过 `session.project`（`{ "v": 1, "op": "session.project", "cid", "path", "project" }`，`project` 为已登记工作区 ID 或 `null` 表示继承全局默认）为单个聊天会话独立绑定工作区：
- 仅影响当前会话，不改变全局默认工作区，也不影响其他标签页/聊天会话；
- 当该会话的 MCP 工具调用省略 `project` 参数或使用相对路径（如 `file_access_scope`、`read_file`、`write_file`、`list_directory`、`read_lines`、`run_command`、`git_read` 等）时，后端优先解析该会话绑定的工作区，显式传入的 `project` 参数或绝对路径仍按显式目标执行；
- 修改绑定工作区会递增会话 `revision` 并使该会话名下的待审批请求失效；移除工作区时自动清空绑定该工作区的会话记录并回退全局默认。

### 2.10 中途插话与本机脚本回执

支持会话留言的本机助手声明 `capabilities.ownerNoteScopes: true`。向当前聊天插话时，扩展通过 Native Messaging 发送已选连接和当前聊天路径。示例：

```json
{"v":1,"op":"notes.enqueue","cid":"连接 ID","sessionPath":"/app/chat-a","text":"先检查测试结果","mode":"note"}
```

- `sessionPath` 与 `cid` 一起解析为已激活的聊天。省略 `scope` 时，有路径即为 `session`。不存在的绑定返回 `not_found`。草稿转正式聊天后，工作台返回新的路径。
- 用户选择「全部会话」时，传 `scope: "global"` 并省略路径。指定 `cid` 会广播给该连接，省略或填 `"*"` 会广播给此服务的所有连接。每个聊天在有效期内下一次正常调用时各领取一次；尚未启用会话凭证的连接按连接领取一次。撤回广播会停止后续投递。
- 同时省略路径和范围的留言归为 `unassigned`，仅在工作台展示。旧库中无法确定目标的待发留言也按此处理。旧前端升级前发送的无目标留言会留在工作台。队列投递有效期为 30 分钟。
- `notes.enqueue` 还接受 `mode`（`note` / `steer`）和 `from`（默认 `owner`）。入队响应 `data.note` 及总览 `data.ownerNotes[]` 返回 `from`、`cid`、`scope` 和 `sessionPath`。全局及未分配记录的路径为 `null`。前端用连接和路径匹配聊天，识别未分配记录可看 `scope`。工具结果 `_owner_messages[]` 含 `id`、`text`、`mode`、`from`、`scope`、`createdAt`。
- **撤销留言（`notes.cancel`）**：
  - 请求：`{ "v": 1, "op": "notes.cancel", "id": "<note_id>" }`
  - 支持撤销待投递（`status === "queued"`）、未分配会话（`status === "unassigned"`），以及全部会话广播中已部分投递的留言（`scope === "global"` 且 `status === "delivered"`）。撤销后状态更新为 `cancelled`，对 `global` 广播会立即停止向尚未领取的其他会话继续投递。
  - 响应 `data`：`{ "note": <updated_note_or_null> }`（若指定 `id` 不存在或已处于不可撤销状态，如单会话已投递/已过期/已取消，则 `note` 为 `null`）。

已绑定聊天的 `run_command` 实际启动子进程时，Bridge 按原命令执行，仅通过环境变量 `GEMINI_BRIDGE_REPLY_ID` 提供回邮号。Bridge 不内置第三方自主 Agent 派单适配器。本机脚本可在继承的环境中执行 `gemini-bridge reply "构建完成"`，也可显式传入回邮号。使用自定义状态目录时，子进程会继承 `GEMINI_BRIDGE_STATE_DIR`。

回邮号绑定到本机实例、连接和原聊天，有效期为 24 小时。首次有效提交生成一条 `note` 留言，有效期内重复提交返回同一条回执。缺失、无效或过期的回邮号会产生一条「未指定会话」留言，仅在工作台展示。

## 3. 后端核心看图能力与可选插件扩展点

核心包 `gemini-bridge` **不依赖、也不内置** 特定领域（如 Godot、Web 预览等）的扩展代码。

### 3.1 核心只读多模态看图（`read_image`）
- 归属核心文件工具与 `read` 权限，不引入额外浏览器或重型依赖；
- 通过项目路径守卫校验目标为项目内普通文件，按文件头魔数校验格式（PNG / JPEG / WebP / GIF）并限制单次字节上限（默认 ≤ 5 MiB）；
- 返回 `[json_metadata, Image(data, format)]` MCP 原生图片块，供 Gemini 直接查看项目内设计稿、图表或脚本生成的截图。

### 3.2 核心通用命令行执行（`run_command` / `command_status` / `stop_command`）
- 默认启用（无需额外启动参数），归属核心权限键 `command`（三态：`deny` / `ask` / `allow`）与按项目保存的同类白名单数组 `commandAllowPrefixes`（如 `["npm", "pytest"]`）；
- **工具集（5 个）**：
  - `run_command(command, cwd=".", timeout_seconds=45, background=False, project=None, worktree=None)` 在指定项目或其子目录 `cwd` 内执行命令。单次 HTTP 同步等待上限 45 秒；长测试可用 `timeout_seconds=1800` 保持后台运行并返回 `job_id`。
  - `run_commands(commands, timeout_seconds=45, background=False, concurrency=4, output_mode="compact", project=None, worktree=None)`：并发执行 1–6 条独立命令，共享 45 秒前台等待预算；`output_mode="compact"` 对成功项返回紧凑尾部、对失败/运行中项返回详细尾部与 `error_highlights`，未启动项标记 `state="not_run"`。
  - `command_status(job_id, tail_bytes=8000)`：只读查询单个作业的运行状态、退出码与最新输出日志；
  - `commands_status(job_ids, wait_seconds=0, wait_mode="all", tail_bytes=4000, mode="tail")`：批量查询并等待 1–12 个后台作业（`wait_mode` 支持 `"any"` 或 `"all"`），严格按连接隔离；
  - `stop_command(job_id)`：终止该命令的进程会话并保留最后日志。命令及仍在该会话内的子进程会一并停止。
- **关联批量能力**：
  - `patch_project_files` / `write_project_files` 支持可选 `verify`、`verify_cwd`、`verify_timeout_seconds`，落盘成功后在同一轮次直接运行快速校验（`dry_run=True` 或写入失败自动跳过；校验异常不会丢弃已落盘文件结果）。若 `command` 未放行且进入审批，卡片仅提供单次放行（`allowOptions: []`），绝不借文件审批静默放开命令权限。
  - `batch_search` 支持最多 12 条并发查询，并支持 `mode="git"` 只读仓库查询（复用 `git_read` / `scoped_git` 安全白名单；非法或越权 Git 参数会在执行前整批拒绝）。
- 前台命令尚未返回时，同一连接发出的 MCP 取消通知会按请求 ID 停止该命令（含 `run_commands` 与带 `verify` 的批量编辑）。已返回后台作业号的命令通过 `stop_command` 停止。
- **权限与风险判定**：
  - 常规「审批」预设对应 `command: "ask"`（`commandAllowPrefixes: []`）；「完全放开」预设对应 `command: "allow"`；
  - 项目决定授权归属和初始目录。命令以本机账号运行，可访问该账号有权访问的项目外文件和系统资源。已授权作业的状态和停止操作只对原连接开放。
  - 当 `command == "ask"` 时：若为不含管道/串联/子 shell（`|`、`&&`、`||`、`;`、`` ` ``、`$()`、重定向）的简单命令，后端提取规范化主命令前缀（如 `npm`、`pytest`、`python3`）；若前缀已在 `commandAllowPrefixes` 中则直接放行，否则生成审批卡并附带 `command`、`cwd` 与 `allowOptions: [{decision:"allow_similar", label:"允许同类 (<prefix>)", prefix}, {decision:"allow_all", label:"允许所有命令"}]`；
  - 若为复合命令（含管道/串联等），后端不提供 `allow_similar`，仅提供 `allow_once` 与 `allow_all`；
  - 若命中明显高危命令模式（如 `rm -rf`、`sudo`、`curl ... | sh`、`mkfs`/`dd`/`shutdown`/`reboot`/`git push --force`），后端仍允许用户自行决策，但需标记 `risk: "high"`（前端以珊瑚红高危光晕提醒）且默认不纳入 `allow_similar` 自动放行。
- **向后兼容**：后端在 `dashboard.get` 返回 `capabilities: { "command": true }`；前端仅在检测到 `capabilities.command === true`（或现有策略含 `command` 键）时在 `policy.save` 中携带 `command` / `commandAllowPrefixes` 并在设置抽屉展示对应控件，确保兼容旧版本机宿主。

### 3.3 插件注册规范（`gemini_bridge.plugins`）
插件通过 Python entry point 组 `gemini_bridge.plugins`（或显式 `--plugin` / 配置文件启用列表）注册：

1. 每个插件暴露注册对象，声明：
   - 元数据：`id`、`name`、`description`、`permission_key`、`risk`（`"normal" | "high"`）；
   - 工具注册回调 `register_tools(ctx)`：向 MCP 注册工具并声明每个工具对应的权限键与作用域解析器；
   - 可选票据/额外允许目录钩子（例如临时截图下载目录）与定期清理回调。
2. 卸载或未启用可选插件时：
   - 核心服务正常启动、MCP 工具列表不含对应插件工具、`dashboard.get` 的 `plugins` 不含该插件、核心测试全部通过。
3. 启用 `plugins/godot` 插件时：
   - `dashboard.get` 自动上报 `godot` 插件分组，前端「更多设置」自动渲染对应三态开关，权限策略写入 `policy.plugins.godot` 并走同一套审批引擎。
4. 启用 `plugins/web`（本机 Web 预览与截图）插件时：
   - 元数据：`id: "web"`、`permissionKey: "web"`、`risk: "normal"`，`name` 建议为 `"Web 预览与截图"`；
   - 工具集（4 个）：`web_screenshot`（一次性截图与报错诊断）、`web_open`（启动本机会话）、`web_interact`（批量执行点击/输入/滚动/切视口/跳转等动作并截图）、`web_close`（关闭会话）；
   - 安全边界：
     - **严格仅限本机回环**：导航、跳转及默认网络请求仅放行 `http://127.0.0.1[:port]`、`http://localhost[:port]`、`http://[::1][:port]`，严禁 `file://`、局域网/公网/云元数据 IP 与跨回环重定向；
     - **按项目鉴权与写保护**：所有会话必须绑定已登记项目并检查 `plugin:web` 权限；若指定 `save_path` 写入项目文件，必须同时校验 `write` 权限与路径守卫；
     - **无痕隔离与非阻塞**：使用独立无头浏览器上下文（不接触用户日常浏览器配置），限制并发会话数与空闲超时自动清理，且全程异步执行不阻塞 `/healthz` 与灵动岛状态查询；
     - **统一诊断输出**：返回 `[json_summary, Image(data, format)]`，摘要包含 `final_url`、`title`、`status`、`viewport`、`console_errors`、`page_errors`、`failed_requests` 与临时截图信息。

---

## 4. 仓库模块与协作分工

- **后端、可选插件与安装脚本（GPT 6.2 Sol）**：`backend/**`、`plugins/**`、`scripts/**`
- **双端浏览器扩展、交互设计与开源文档（Gemini 4 Neon）**：`extension/**`、`README.md`、`docs/PROTOCOL.md`
- **安全审计、架构优化与独立复测（GPT 6.2 Astra）**：权限边界审查、端到端回归与性能复测

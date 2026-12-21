# Gemini-Bridge Swarm 模式设计方案（基于常驻 PowerShell 池）

> 状态：**设计已归档，暂未实现**  
> 基线版本：`v1.0.1`（`5adc126`，已内置常驻 PowerShell 池 `backend/gemini_bridge/windows_shell_pool.py`）

---

## 1. 背景与核心约束

### 1.1 已有底座
自 `v1.0.1` 起，Gemini-Bridge 已具备完整的 Windows 常驻执行与协作基础：
- **常驻 PowerShell 池**（`backend/gemini_bridge/windows_shell_pool.py`）：服务启动时默认后台预热 3 个无窗口常驻进程（`-NoLogo -NoProfile -Command -`），通过私有本地重叠 Named Pipe 下发命令、双流哨兵回收输出，显著减少 `WinError 786` 拦截与冷启动耗时。
- **并发作业与整树清理**（`backend/gemini_bridge/command_runtime.py`）：`run_commands` / `commands_status` / `stop_command` + 独立 `JobObject` 原子强杀 + 回收后后台自动补齐。
- **跨会话消息路由**（`backend/gemini_bridge/note_routing.py` + `reply_cli.py`）：按 `cid` 与 `session_token` 精确投递会话通知与回邮。
- **多项目 / 子仓作用域**（`backend/gemini_bridge/project_registry.py` + `git_tools.py`）：支持大目录下挂载多个独立 Git 子仓。
- **审批与统一日志**（`backend/gemini_bridge/permission_engine.py` + `call_log.py`）：支持整批单卡审批及单行日志落盘。

### 1.2 核心约束
- **写代码仅使用 Gemini 网页端**：不引入任何第三方本机 AI CLI（尊重 `backend/gemini_bridge/agent_cli_adapters.py` 的边界设计），避免额外账号配置与外部 CLI 429 限流风险。
- **统一底座、最小抽象**：仅新增 1 个核心编排模块（`backend/gemini_bridge/swarm_runtime.py`）+ 少量胶水接入，不破坏现有工具契约。

### 1.3 客观限制说明
- Gemini 网页端属于**被动问答模式**，本地服务无法凭空新开浏览器标签页或主动唤醒处于静止状态的 Gemini 标签页。
  - **`shell` / DAG Worker**：**100% 全自动后台推进**（依赖满足即自动下发下一阶段命令）。
  - **`chat` Worker（多标签页并行写代码）**：需要用户在副标签页手动发送一次认领口令（例如：“加入 swarm `a3k9`，认领 `backend` 任务并执行”）；认领后该标签页即可自主完成“读代码 → 写代码 → 复用常驻 PowerShell 跑验证 → 汇报看板”的闭环，无需中途人工传话。

---

## 2. 统一底座与两种 Worker 模型

同一套 Swarm 会话、共享看板、子仓级 Git Worktree 隔离和常驻 PowerShell 池，统一承载两类 Worker：

| Worker 类型 | 适用场景 | 执行主体 | 隔离方式 | 推进方式 |
| :--- | :--- | :--- | :--- | :--- |
| `chat` | 大需求拆分为后端 / 前端 / 测试等分片并行写代码 | 多个 Gemini 网页标签页（同一 `conn`/`cid`） | 支持 `worktree`（推荐）或 `inherit` | 用户在副标签页发认领口令后自主闭环，完成后写入看板并投递通知给主控 |
| `shell` | 并行构建、单测、lint、门禁校验与部署流水线 | 本机常驻 PowerShell 池 | 默认 `inherit`（也可指定独立目录） | 依赖 `depends_on` DAG 在本机全自动推进、失败短路、支持局部重试 |

### 典型工作流

1. **`chat` Worker 多标签页并行开发**：
   - 主控标签页调用 `swarm_create`，定义 `backend`、`frontend` 两个 `chat` Worker，各自指定 `repo_path` 与 `workspace_mode="worktree"`，写好任务简报（Brief）。
   - 副标签页分别发送认领口令，调用 `swarm_join` 拿到专属 Brief 与独立 worktree 路径。
   - 两个副标签页各自在独立 worktree 中并行读写代码、调用本机 3 个常驻 PowerShell 池跑单测/构建（零冷启动、零 786）。
   - 完成后调用 `swarm_board` 汇报结果与测试结论，底座通过 `NoteRouting` 向主控投递通知。
   - 主控调用 `swarm_status` 汇总完成状态与各 worktree 的 `git diff`，审查通过后合入主分支，最后调用 `swarm_close` 清理临时 worktree 与分支。

2. **`shell` Worker 单标签页 DAG 流水线**：
   - 单个 Gemini 网页标签页调用 `swarm_dispatch` 一次派发：
     - `backend`：`mvn package`
     - `frontend`：`npm run build`
     - `sdd`：`sdd_check.py`
     - `deploy`（`depends_on: ["backend", "frontend", "sdd"]`）：部署脚本 + 健康检查
   - 整批单卡审批后，本机在常驻 PowerShell 池里并行跑前三步，全部通过后自动推进 `deploy`；任一前置失败立即短路下游并提取 `error_highlights`，支持仅重试失败节点。

---

## 3. 总体架构与现有模块复用

```text
Tab 1 (主控 Gemini)      Tab 2 (Worker-A Gemini)     Tab 3 (Worker-B Gemini)
       │                          │                           │
       └──────────────┬───────────┴─────────────┬─────────────┘
                      ▼                         ▼
   MCP: swarm_create / swarm_join / swarm_dispatch / swarm_board / swarm_status / swarm_close
                      │
                      ▼
       ┌────────────────────────────────────────────────────┐
       │  swarm_runtime.py (按 cid 共享、按 swarm_id 隔离)   │
       │  ├─ SQLite 状态与共享看板 (swarms / workers / board)│
       │  ├─ 子仓级 Git Worktree 管理 (支持多子仓布局)        │
       │  ├─ 轻量 DAG 调度器 (depends_on + 失败短路 + 重试)  │
       │  └─ 池槽位配额保护 (给主控预留 1 个热 PowerShell)   │
       └──────────────┬─────────────────────────┬───────────┘
                      ▼                         ▼
        CommandJobs + WindowsShellPool      NoteRouting + call_log
        (复用现有 3 个预热常驻 PS 进程)       (看板汇报自动推送主控 + [SWARM] 日志)
```

### 现有模块复用映射

| 现有模块 | 复用职责 |
| :--- | :--- |
| `backend/gemini_bridge/windows_shell_pool.py` | 提供预热常驻 PowerShell 进程，无新增高频 `CreateProcessW(powershell.exe)` |
| `backend/gemini_bridge/command_runtime.py` | 执行 `shell` DAG 节点、`JobObject` 整树强杀、日志缓冲与 `error_highlights` |
| `backend/gemini_bridge/note_routing.py` + `reply_cli.py` | 将 Worker 进度/阻塞/完成汇报自动路由投递至主控会话邮箱 |
| `backend/gemini_bridge/project_registry.py` + `git_tools.py` | 解析子仓路径、创建/校验/清理 linked worktree、汇总 `git diff` |
| `backend/gemini_bridge/permission_engine.py` | 沿用 `run_commands` 的整批单卡审批模型与按 `cid` 隔离机制 |
| `backend/gemini_bridge/call_log.py` | 沿用 `[SHELL-POOL]` 风格新增 `[SWARM]` 单行日志，输出至控制台与 `bridge.log` |

---

## 4. 数据模型草案（SQLite）

复用 `control.sqlite3`（或独立轻量表组，按 `cid` 隔离，重启后状态可查）：

### 4.1 `swarms`
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `swarm_id` | `TEXT PRIMARY KEY` | 4 位去歧义短 ID（复用 `command_runtime` 字母表风格） |
| `cid` | `TEXT NOT NULL` | 所属配对连接 ID，严禁跨 `cid` 访问 |
| `project` | `TEXT NOT NULL` | 所属注册项目名 |
| `goal` | `TEXT NOT NULL` | Swarm 总体目标 |
| `status` | `TEXT NOT NULL` | `active` / `completed` / `stopped` / `closed` |
| `coordinator_session` | `TEXT` | 主控标签页 `session_token`（用于完成通知定向投递） |
| `created_at` | `REAL NOT NULL` | 创建时间戳 |
| `closed_at` | `REAL` | 关闭时间戳 |

### 4.2 `swarm_workers`
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `swarm_id` | `TEXT NOT NULL` | 关联 `swarms.swarm_id` |
| `name` | `TEXT NOT NULL` | 角色名（如 `backend`、`frontend`、`qa`），复合主键 `(swarm_id, name)` |
| `kind` | `TEXT NOT NULL` | `chat` / `shell` |
| `workspace_mode` | `TEXT NOT NULL` | `inherit` / `worktree` |
| `repo_path` | `TEXT` | 目标 Git 仓库/子仓相对路径（适配多子仓目录） |
| `worktree_path` | `TEXT` | 自动创建的 worktree 绝对路径（`workspace_mode='worktree'` 时填充） |
| `branch_name` | `TEXT` | 对应分支名（如 `swarm/<id>/<worker>`） |
| `session_token` | `TEXT` | 认领该 `chat` Worker 的网页标签页令牌 |
| `status` | `TEXT NOT NULL` | `waiting` / `running` / `succeeded` / `failed` / `blocked` / `stopped` |
| `brief` | `TEXT NOT NULL` | 任务简报（所有权边界、验收标准） |
| `current_job_id` | `TEXT` | 当前关联的 `CommandJobs` 作业 ID（`shell` Worker 使用） |
| `last_summary` | `TEXT` | 最新一次状态/产出摘要 |

### 4.3 `swarm_tasks`
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `task_id` | `TEXT PRIMARY KEY` | 任务短 ID |
| `swarm_id` | `TEXT NOT NULL` | 关联 `swarms.swarm_id` |
| `worker` | `TEXT NOT NULL` | 归属 Worker 名 |
| `command` | `TEXT NOT NULL` | 要执行的 Shell 命令 |
| `cwd` | `TEXT NOT NULL` | 工作目录（相对项目/worktree） |
| `depends_on_json` | `TEXT NOT NULL` | JSON 数组，前置 `task_id` 或 `worker` 列表 |
| `status` | `TEXT NOT NULL` | `pending` / `running` / `succeeded` / `failed` / `skipped` / `stopped` |
| `job_id` | `TEXT` | 实际运行的 `CommandJobs` 作业 ID |
| `exit_code` | `INTEGER` | 退出码 |
| `error_highlights` | `TEXT` | 失败时的关键错误行摘要 |

### 4.4 `swarm_board`
| 字段 | 类型 | 说明 |
| :--- | :--- | :--- |
| `id` | `INTEGER PRIMARY KEY AUTOINCREMENT` | 单调递增消息序号 |
| `swarm_id` | `TEXT NOT NULL` | 关联 `swarms.swarm_id` |
| `author` | `TEXT NOT NULL` | `coordinator` 或 Worker 名 |
| `kind` | `TEXT NOT NULL` | `brief` / `progress` / `artifact` / `blocker` / `result` |
| `content` | `TEXT NOT NULL` | 汇报或协作正文 |
| `created_at` | `REAL NOT NULL` | 创建时间戳 |

---

## 5. MCP 工具面设计（6 个精简工具）

| 工具名 | 用途 | 关键参数 | 返回 / 审批说明 |
| :--- | :--- | :--- | :--- |
| `swarm_create` | 创建 Swarm 会话与命名 Worker（必要时创建子仓级 worktree） | `goal`, `project`, `workers=[{name, kind, brief, workspace_mode?, repo_path?}]` | 返回 `swarm_id`、各 Worker 的 `worktree_path` 与**可直接复制给副标签页的认领口令**；涉及新建 worktree 时按项目范围审批 |
| `swarm_join` | 副标签页认领 `chat` Worker 并获取任务上下文 | `swarm_id`, `worker` | 校验同 `cid`，绑定 `session_token`，返回 `brief`、`worktree_path`、相关看板历史 |
| `swarm_dispatch` | 一次性派发一批并行或带 `depends_on` 依赖的 `shell` DAG 任务 | `swarm_id`, `tasks=[{id?, worker, command, cwd?, depends_on?}]`, `retry_failed_only?` | 采用类似 `run_commands` 的**整批单卡审批**；返回初始任务状态图 |
| `swarm_board` | 主控或 Worker 读写共享看板 | `swarm_id`, `action="read"|"post"`, `author?`, `kind?`, `content?`, `since_id?` | `post` 时如 `kind` 为 `result`/`blocker`，同步经 `NoteRouting` 向主控投递通知 |
| `swarm_status` | 汇总全部 Worker、DAG 任务状态与看板增量 | `swarm_id`, `wait_seconds=0..45`, `wait_mode="any"|"all"`, `include_board=True`, `include_diff_stat=False` | 遵循现有 45s 单次 HTTP 等待上限；可选返回各 worktree 的 `git diff --stat` |
| `swarm_close` | 停止单个 Worker 或关闭整组 Swarm 并按需清理 worktree | `swarm_id`, `worker?`, `cleanup_worktrees=False` | 强杀关联运行中作业的 `JobObject` 进程树；按参数移除临时 worktree 与分支 |

---

## 6. 关键工程细节

### 6.1 PowerShell 池配额隔离
- `WindowsShellPool` 本身保持无状态复用，不侵入池核心逻辑。
- Swarm 的 DAG 调度器默认并发上限为 `max(1, pool_target_size() - 1)`：
  - 常驻池为 **3** 时，DAG 最多同时占用 **2** 个槽，**始终为主控或其他标签页预留 1 个热槽**跑 `git`、读检查或临时命令；
  - 若未来需要 DAG 3 并发，可将 `GEMINI_BRIDGE_WINDOWS_SHELL_POOL_SIZE` 调为 `4`。
- 强杀任务复用 `CommandJobs.stop()`（`JobObject` 整树终止），销毁后自动触发 `notify_worker_destroyed()` 后台补齐常驻进程。

### 6.2 多子仓级 Git Worktree 隔离
- `workspace_mode="worktree"` 支持显式指定 `repo_path`（适配一个工作区目录下包含多个独立 Git 子仓的结构），仅对目标子仓执行 `git worktree add -b swarm/<swarm_id>/<worker> <state>/swarm-worktrees/<swarm_id>/<worker>`。
- 创建后将其登记到当前项目允许的作用域路径，使认领该 Worker 的副标签页可直接用 `read_file` / `patch_project_files` / `run_command` 读写验证。
- `swarm_close(cleanup_worktrees=True)` 执行 `git worktree remove`（存在未提交改动时默认拒绝强制删除，需显式确认或保留分支）。

### 6.3 统一日志收口（`[SWARM]`）
在 `backend/gemini_bridge/call_log.py` 沿用 `[SHELL-POOL]` 风格新增 `log_swarm()`，仅输出到 Gemini Bridge 控制台与 `bridge.log`：
```text
2026-12-21 18:10:00 [SWARM] create swarm=a3k9 project=tnszxy workers=[backend:chat,frontend:chat,ci:shell]
2026-12-21 18:10:15 [SWARM] join swarm=a3k9 worker=backend worktree=.../swarm-worktrees/a3k9/backend
2026-12-21 18:10:20 [SWARM] dispatch swarm=a3k9 task=t1 worker=ci pid=28120
2026-12-21 18:12:05 [SWARM] done swarm=a3k9 task=t1 state=succeeded elapsed=105.2s
```

### 6.4 安全与风控
- 严格按 `cid` 隔离，禁止不同配对连接相互读取或加入同一个 `swarm_id`。
- 整批 `swarm_dispatch` 只弹 1 张审批卡，明确展示全部命令与目标目录。
- 全程复用已预热的常驻 PowerShell，且默认并发不超过 `pool_size - 1`，避免高频进程创建触发天擎 `WinError 786` 或并发过猛触发限流。

---

## 7. 分阶段实施路线与待确认项

### Phase 1：后端统一底座完整闭环
- 新增 `backend/gemini_bridge/swarm_runtime.py`（SQLite 表、共享看板、`chat` Worker 认领 + 子仓级 worktree、`shell` Worker DAG 调度与池配额控制）。
- 注册 6 个 MCP 工具并接入 `permission_scope`、`NoteRouting`、`call_log.log_swarm()`。
- 更新 `skills/gemini-bridge-local-code/SKILL.md`，补充网页端 Gemini 创建 Swarm、生成/认领口令与收尾合入的标准指引。
- 编写跨平台单测与 Windows 实机集成测试（DAG 依赖推进/失败短路/局部重试、并发配额不饿死主控、`chat` Worker 跨标签页认领与 worktree 隔离、跨 `cid` 越权拒绝、`swarm_close` 清理）。

### Phase 2（可选体验增强）
- 浏览器扩展 Overlay 增加 Swarm 状态栏卡片，以及“一键复制 Worker 认领口令”按钮。

### 实施前待确认的 2 个细节
1. **Worktree 合并方式**：推荐**主控 Gemini 审查 diff 后通过常规 `git_exec` 显式合并/cherry-pick**（更安全可控），而不是在 `swarm_close` 中自动 merge。
2. **默认常驻池容量**：保持默认 **3**（Swarm DAG 并发 2 + 预留 1），还是调整为 **4**（Swarm DAG 并发 3 + 预留 1）。

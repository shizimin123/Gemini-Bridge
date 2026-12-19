---
name: gemini-bridge-local-code
description: >-
  当用户提到本地代码、本机项目目录、本地文件、本地 Git 仓库，或要求查看、搜索、修改自己电脑上的项目文件及运行本地构建/测试命令时触发（Use whenever the user asks to inspect, read, search, edit, diff, build, test, or run commands on local code, local files, a local project directory, or a local Git repository）. 优先使用已连接的 Gemini Bridge（或用户配对时自定义的本地代码 MCP），而不是云端沙箱或临时工作区。
---

# Gemini Bridge 本地代码协作指引

凡涉及用户电脑上的**本地代码、本机项目目录、本地文件、本地 Git 仓库或本地项目命令**，优先通过已连接的 **Gemini Bridge**（若用户在客户端中配对时起了其他连接名，请使用对应连接）提供的 MCP 工具访问，不要默认改用云端沙箱或凭空猜测本机内容。

## 触发信号

出现以下任一意图时，直接走本机 MCP：

- 查看或梳理本地代码、目录结构、文档、配置或图片；
- 搜索本地项目中的文件名或代码关键词；
- 查看本机 Git 状态、分支、提交日志、Diff 或执行 Git 操作；
- 修改本机项目文件、新建脚本或应用代码补丁；
- 在本机项目目录中运行测试、构建、开发服务或预设任务。

## 推荐调用顺序

1. **先确认范围**：每次新对话首次访问或切换项目时，先调用 `file_access_scope` 获取当前聊天生效的本机项目目录（若当前聊天已在灵动岛绑定独立工作区，则以该会话绑定目录为准，否则为全局默认目录）、已登记工作区列表、Git 分支、未提交改动、项目说明文件和可用预设任务。
2. **携带会话编号（`session_id`）**：用户在本聊天提供「会话编号」（例如 `GB-XXXX-XXXX-XXXX`）后，后续每次 MCP 工具调用（包括 `approval_status` 查询与取消）都须原样填入 `session_id` 参数；若工具提示缺少或无效会话编号，请用户点击灵动岛「填入凭证」并发送后再重试。
3. **只读探查优先合并**：多关键词检索、文件名查找及只读 Git 调研（`mode="git"`）优先合并进单次 `batch_search`（最多 12 条并行查清，避免串行调用 `search_files` / `git_read`）；大文件先批量用 `file_outline` 获取类与方法行号，读 2 个及以上文件优先用 `read_project_files`（单文件再用 `read_lines` / `read_file`）。
4. **精准修改与编辑后同轮校验**：单文件修改优先用 `apply_patch`（传入读取得到的 `expected_sha256`），新建或整文件写入用 `write_file`；涉及 2 个及以上文件时优先合并进 `patch_project_files` 或 `write_project_files`，若修改后需要立刻跑单测/构建/类型检查，直接传入可选 `verify` 参数在同一轮内完成校验。
5. **并发命令执行**：单条命令用 `run_command` / `run_task`；需要跑 2 条及以上独立检查/构建/测试命令时，优先用 `run_commands` 一次并发执行（默认紧凑输出 `output_mode="compact"`），多个后台任务用 `commands_status(job_ids=..., wait_mode="any"|"all")` 统一等待，单作业用 `command_status`，必要时调用 `stop_command` 停止。
6. **清晰配合本机审批**：若写文件、删除、Git 变更或运行命令返回 `status="pending"`，先简明说明将修改哪个本机项目路径或执行哪条命令，请用户在本机 Gemini Bridge 审批卡片中确认，再凭返回的请求 ID 调用 `approval_status` 获取结果。

## 多项目与路径边界

- **按聊天独立绑定工作区**：用户在灵动岛为当前聊天选择工作区后，省略 `project` 参数或使用相对路径的调用会自动指向该会话绑定的工作区，不改变全局默认工作区，也不影响其他聊天标签页。
- 如果用户提到其他已登记项目，在支持 `project` 参数的工具中显式传入对应项目名，或使用已放行目录的绝对路径。
- 如果目标目录尚未登记被边界拦截，告知用户可在灵动岛「添加工作区」或运行 `gemini-bridge add <目录路径>` 登记后再继续。

## 表达约定

- 向用户说明操作时，使用“访问本地代码”“修改本机项目文件”“在项目目录运行命令”等准确、克制的表述，动手修改前先说明改动范围。
- **在 Gemini 网页聊天中展示文件卡片（`GB_FILES_V1`）**：当成功的本机文件工具返回顶层 `file_cards` / `file_card_reply` 且包含与本次回答直接相关的文件时，正文保持自然可读、直接写普通文件名即可，**不要**再为了旧版点击定位按钮而把本机路径包在行内反引号里；在回答末尾追加**一个**独立的 `GB_FILES_V1` 代码块。优先直接原样复制工具返回的 `file_card_reply.block`；若只选取子集，须原样复制对应的 `fileRef`（最多 8 条且不重复，严禁编造 `fileRef`、填入路径或为失败调用添加卡片）；若无相关文件则省略整个代码块：

```text
GB_FILES_V1
{"files":[{"label":"文件名","fileRef":"<原样复制工具返回的 fileRef>"}]}
```

- **非 Gemini 网页聊天客户端**（如独立 MCP 客户端）中提及、读取、修改或新生成本机文件或目录时，再将完整本机路径以行内代码单独写出，不要拼接 `file://` 链接。

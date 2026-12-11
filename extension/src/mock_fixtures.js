// 本地设计预览数据与交互式 Mock（仅用于非扩展网页预览，正式扩展包不打包本文件）

export const SCENARIOS = [
  { id: "pending", label: "待审批（通用核心 · 无插件）" },
  { id: "remote_monitor", label: "远程监控模式（只读 + 停止命令）" },
  { id: "single_workspace", label: "单工作区（可添加第二个）" },
  { id: "with_godot_plugin", label: "待审批（已装 Godot 插件）" },
  { id: "host_missing", label: "首次未安装（新手引导）" },
  { id: "offline", label: "服务离线" },
  { id: "empty", label: "空项目列表（0 工作区）" },
  { id: "denied", label: "已拒绝" },
  { id: "expired", label: "已过期 / 失效" },
  { id: "not_installed", label: "后端未接拦截" },
  { id: "conflict", label: "保存冲突演示" },
];

const MINUTE = 60 * 1000;

function isoOffset(msOffset) {
  return new Date(Date.now() + msOffset).toISOString();
}

function makeErr(code, message) {
  const err = new Error(message);
  err.code = code;
  return err;
}

function clone(value) {
  return JSON.parse(JSON.stringify(value));
}

function buildScenarioState(scenarioId) {
  const withGodot = scenarioId === "with_godot_plugin";

  const baseConnections = [
    { id: "conn_gemini_web", label: "Gemini 网页版（主连接）" },
    { id: "conn_gemini_alt", label: "Gemini 备用连接" },
  ];

  const installedPlugins = withGodot
    ? [
        {
          id: "godot",
          name: "Godot 试玩与诊断",
          description: "在隔离窗口启动游戏、截屏、录动图与场景诊断（可选插件）",
          permissionKey: "godot",
          risk: "normal",
        },
      ]
    : [];

  const baseProjects = [
    {
      id: "acme-web",
      path: "/workspace/acme-web",
      tasks: ["test", "lint", "build"],
      isDefault: true,
    },
    {
      id: "api-service",
      path: "/workspace/api-service",
      tasks: ["pytest", "typecheck"],
      isDefault: false,
    },
  ];

  const basePolicies = [
    {
      projectId: "acme-web",
      revision: 3,
      policy: {
        connectionId: "conn_gemini_web",
        read: "allow",
        write: "ask",
        delete: "ask",
        push: "deny",
        power: "deny",
        command: "ask",
        commandAllowPrefixes: ["pytest"],
        tasks: {
          test: "allow",
          lint: "allow",
          build: "ask",
        },
        plugins: withGodot ? { godot: "ask" } : {},
      },
    },
    {
      projectId: "api-service",
      revision: 1,
      policy: {
        connectionId: "conn_gemini_web",
        read: "allow",
        write: "deny",
        delete: "deny",
        push: "deny",
        power: "deny",
        command: "deny",
        commandAllowPrefixes: [],
        tasks: {
          pytest: "ask",
          typecheck: "allow",
        },
        plugins: withGodot ? { godot: "deny" } : {},
      },
    },
  ];

  const sampleDiff = [
    "--- a/src/components/SearchBar.tsx",
    "+++ b/src/components/SearchBar.tsx",
    "@@ -42,7 +42,7 @@ export function SearchBar({ onSearch }: Props) {",
    '   const [query, setQuery] = useState("");',
    "   const handleSubmit = (e: FormEvent) => {",
    "     e.preventDefault();",
    '-    onSearch(query);',
    '+    onSearch(query.trim());',
    "   };",
  ].join("\n");

  const pendingApprovals = [
    {
      id: "apr_019g_cmd",
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      action: "run_command",
      actionLabel: "运行命令行",
      risk: "normal",
      projectId: "acme-web",
      command: "npm run dev -- --port 5173",
      cwd: "/workspace/acme-web",
      targets: ["/workspace/acme-web"],
      allowOptions: [
        { decision: "allow_similar", label: "允许同类 (npm)", hint: "仅本项目内自动放行 npm 命令", prefix: "npm" },
        { decision: "allow_all", label: "允许所有命令", hint: "本项目内所有命令行自动放行" },
      ],
      diff: null,
      impact: "在项目根目录启动本地开发服务器（端口 5173）",
      createdAt: isoOffset(-12 * 1000),
      expiresAt: isoOffset(4 * MINUTE + 48 * 1000),
      status: "pending",
    },
    {
      id: "apr_019f_patch",
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      action: "apply_patch",
      actionLabel: "局部修改文件（补丁）",
      risk: "normal",
      projectId: "acme-web",
      targets: ["/workspace/acme-web/src/components/SearchBar.tsx"],
      allowOptions: [{ decision: "allow_all", label: "允许全部", hint: "本项目内自动允许写入" }],
      diff: sampleDiff,
      impact: "修改 1 个源码文件（+1 / -1 行），提交搜索前自动去除首尾空白",
      createdAt: isoOffset(-35 * 1000),
      expiresAt: isoOffset(4 * MINUTE + 25 * 1000),
      status: "pending",
    },
    {
      id: "apr_019e_del",
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      action: "delete_file",
      actionLabel: "删除文件（移入回收站）",
      risk: "high",
      projectId: "acme-web",
      targets: ["/workspace/acme-web/scripts/tmp_debug.ts"],
      allowOptions: [{ decision: "allow_all", label: "允许全部", hint: "本项目内自动允许删除" }],
      diff: null,
      impact: "将 1 个临时调试脚本移入系统回收站（可还原）",
      createdAt: isoOffset(-95 * 1000),
      expiresAt: isoOffset(3 * MINUTE + 25 * 1000),
      status: "pending",
    },
  ];

  const baseActivities = [
    {
      id: "act_105",
      approvalId: null,
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      projectId: "acme-web",
      action: "run_task",
      actionLabel: "运行项目预设任务",
      status: "succeeded",
      createdAt: isoOffset(-3 * MINUTE),
      summary: "单元测试（test）运行完成，48/48 项全部通过",
      log: "[10:12:04] npm test -> 48 passed, 0 failed (3.6s)",
    },
    {
      id: "act_104",
      approvalId: null,
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      projectId: "api-service",
      action: "write_file",
      actionLabel: "写入文件",
      status: "denied",
      createdAt: isoOffset(-15 * MINUTE),
      summary: "写入被本机策略直接拦截（当前项目写入策略为禁止）",
      log: null,
    },
    {
      id: "act_103",
      approvalId: null,
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      projectId: "acme-web",
      action: "read_lines",
      actionLabel: "按行读取代码",
      status: "succeeded",
      createdAt: isoOffset(-26 * MINUTE),
      summary: "按行读取 /workspace/acme-web/src/components/SearchBar.tsx（第 1–80 行）",
      log: null,
    },
    {
      id: "act_102",
      approvalId: null,
      connectionId: "conn_gemini_web",
      source: "Gemini 网页版（主连接）",
      projectId: "acme-web",
      action: "run_task",
      actionLabel: "运行项目预设任务",
      status: "succeeded",
      createdAt: isoOffset(-40 * MINUTE),
      summary: "代码检查（lint）通过，无告警",
      log: "eslint src/: 0 errors, 0 warnings",
    },
  ];

  if (scenarioId === "remote_monitor") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.2.2", port: 47645, origin: "https://gb.example.test" },
        registry: "ready",
        capabilities: {
          command: true,
          stopCall: true,
          policyEdit: false,
          approvalDecide: false,
          workspaceAdd: false,
          workspaceRemove: false,
          workspacePick: false,
          pathReveal: false,
          fileCards: false,
          ownerNotes: false,
          sessionTickets: false,
          sessionModes: false,
          uiLanguage: true,
        },
        projects: baseProjects,
        plugins: [],
        enforcement: "active",
        connections: [baseConnections[0]],
        policies: basePolicies,
        pendingCount: pendingApprovals.length,
        activeCalls: [
          {
            id: "a1b2c3d4e5f60718293a4b5c6d7e8f90",
            action: "run_command",
            projectId: "acme-web",
            startedAt: isoOffset(-15 * 1000),
            summary: "npm run build",
            stoppable: true,
          },
        ],
        lastToolCall: null,
        ownerNotes: [],
        chatSessions: [],
        mode: "remote-monitor",
      },
      approvals: pendingApprovals,
      activities: baseActivities,
    };
  }

  if (scenarioId === "host_missing") {
    return {
      failTransport: true,
      failCode: "host_not_installed",
      conflictNextSave: false,
      dashboard: null,
      approvals: [],
      activities: [],
    };
  }

  if (scenarioId === "empty") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.1.0", port: 47645 },
        registry: "ready",
        capabilities: { command: true, workspaceAdd: true, workspacePick: true, workspaceRemove: true, pathReveal: true },
        projects: [],
        plugins: [],
        enforcement: "active",
        connections: [baseConnections[0]],
        policies: [],
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [],
      activities: [],
    };
  }

  if (scenarioId === "single_workspace") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.1.0", port: 47645 },
        registry: "ready",
        capabilities: { command: true, workspaceAdd: true, workspacePick: true, workspaceRemove: true, pathReveal: true },
        projects: [baseProjects[0]],
        plugins: [],
        enforcement: "active",
        connections: [baseConnections[0]],
        policies: [basePolicies[0]],
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [],
      activities: baseActivities.slice(0, 2),
    };
  }

  if (scenarioId === "offline") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "offline", version: "0.1.0", port: 47645 },
        registry: "unavailable",
        projects: [],
        plugins: [],
        enforcement: "not_installed",
        connections: [],
        policies: [],
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [],
      activities: [],
    };
  }

  if (scenarioId === "denied") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.1.0", port: 47645 },
        registry: "ready",
        projects: baseProjects,
        plugins: [],
        enforcement: "active",
        connections: baseConnections,
        policies: basePolicies,
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [
        {
          id: "apr_denied_1",
          connectionId: "conn_gemini_web",
          source: "Gemini 网页版（主连接）",
          action: "git_exec",
          actionLabel: "执行 Git 变更 / 推送",
          risk: "high",
          projectId: "acme-web",
          targets: ["/workspace/acme-web"],
          diff: null,
          impact: "git push origin main — 尝试推送 2 个本地提交（已由用户拒绝，未执行）",
          createdAt: isoOffset(-4 * MINUTE),
          expiresAt: isoOffset(1 * MINUTE),
          status: "denied",
        },
      ],
      activities: [
        {
          id: "act_denied_1",
          approvalId: "apr_denied_1",
          connectionId: "conn_gemini_web",
          source: "Gemini 网页版（主连接）",
          projectId: "acme-web",
          action: "git_exec",
          actionLabel: "执行 Git 变更 / 推送",
          status: "denied",
          createdAt: isoOffset(-3 * MINUTE),
          summary: "推送请求被用户拒绝，远端与本地均无变动",
          log: "approval apr_denied_1 rejected by local user",
        },
        ...baseActivities,
      ],
    };
  }

  if (scenarioId === "expired") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.1.0", port: 47645 },
        registry: "ready",
        projects: baseProjects,
        plugins: [],
        enforcement: "active",
        connections: baseConnections,
        policies: basePolicies,
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [
        {
          id: "apr_expired_1",
          connectionId: "conn_gemini_web",
          source: "Gemini 网页版（主连接）",
          action: "apply_patch",
          actionLabel: "局部修改文件（补丁）",
          risk: "normal",
          projectId: "acme-web",
          targets: ["/workspace/acme-web/src/components/SearchBar.tsx"],
          diff: sampleDiff,
          impact: "等待确认超时，审批已过期，文件未被修改",
          createdAt: isoOffset(-12 * MINUTE),
          expiresAt: isoOffset(-2 * MINUTE),
          status: "expired",
        },
      ],
      activities: baseActivities,
    };
  }

  if (scenarioId === "not_installed") {
    return {
      failTransport: false,
      conflictNextSave: false,
      dashboard: {
        service: { state: "ready", version: "0.1.0", port: 47645 },
        registry: "ready",
        projects: baseProjects,
        plugins: [],
        enforcement: "not_installed",
        connections: [baseConnections[0]],
        policies: [],
        pendingCount: 0,
        mode: "preview",
      },
      approvals: [],
      activities: [],
    };
  }

  return {
    failTransport: false,
    conflictNextSave: scenarioId === "conflict",
    dashboard: {
      service: { state: "ready", version: "0.1.0", port: 47645 },
      registry: "ready",
      capabilities: { command: true, workspaceAdd: true, workspacePick: true, workspaceRemove: true, pathReveal: true },
      projects: baseProjects,
      plugins: installedPlugins,
      enforcement: "active",
      connections: baseConnections,
      policies: basePolicies,
      pendingCount: pendingApprovals.length,
      mode: "preview",
    },
    approvals: pendingApprovals,
    activities: baseActivities,
  };
}

export class MockWorkbenchBackend {
  constructor(initialScenario = "pending") {
    this.scenarioId = initialScenario;
    this.state = buildScenarioState(initialScenario);
    this.pendingTimers = [];
  }

  setScenario(scenarioId) {
    this.clearTimers();
    this.scenarioId = scenarioId;
    this.state = buildScenarioState(scenarioId);
  }

  clearTimers() {
    for (const t of this.pendingTimers) clearTimeout(t);
    this.pendingTimers = [];
  }

  _checkTransport() {
    if (this.state.failTransport) {
      throw makeErr(
        this.state.failCode || "native_disconnected",
        "未检测到本机 Gemini Bridge 通信助手（预览模拟首次未安装状态）"
      );
    }
  }

  _recountPending() {
    if (!this.state.dashboard) return;
    const now = Date.now();
    for (const item of this.state.approvals) {
      if (item.status === "pending" && Date.parse(item.expiresAt) <= now) {
        item.status = "expired";
      }
    }
    this.state.dashboard.pendingCount = this.state.approvals.filter(
      (item) => item.status === "pending"
    ).length;
  }

  async getDashboard() {
    await new Promise((r) => setTimeout(r, 110));
    this._checkTransport();
    this._recountPending();
    if (this.state.dashboard && !Array.isArray(this.state.dashboard.ownerNotes)) {
      this.state.dashboard.ownerNotes = [];
    }
    if (this.state.dashboard && !Array.isArray(this.state.dashboard.chatSessions)) {
      this.state.dashboard.chatSessions = [];
    }
    return clone(this.state.dashboard);
  }

  async setSessionMode(cid, path, mode) {
    await new Promise((r) => setTimeout(r, 80));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    if (!["inherit", "readonly", "ask", "disabled"].includes(mode)) {
      throw makeErr("invalid_request", "无效的会话权限参数。");
    }
    if (!Array.isArray(dash.chatSessions)) dash.chatSessions = [];
    const existing = dash.chatSessions.find((s) => s.cid === cid && s.path === path);
    if (!existing) {
      throw makeErr("not_found", "当前会话尚未登记凭证，请先点「填入凭证」。");
    }
    existing.mode = mode;
    existing.revision = (existing.revision || 1) + 1;
    return clone(existing);
  }

  async enqueueNote(text, mode = "note", cid = "*") {
    await new Promise((r) => setTimeout(r, 90));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    const cleanText = String(text ?? "");
    const cleanCid = String(cid ?? "*").trim();
    if (!cleanText.trim() || !cleanCid) {
      throw makeErr("invalid_request", "Expected non-empty note text and connection ID.");
    }
    if (mode !== "note" && mode !== "steer") {
      throw makeErr("invalid_request", "Unknown owner note mode.");
    }
    if (!Array.isArray(dash.ownerNotes)) dash.ownerNotes = [];
    const note = {
      id: `note_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`,
      cid: cleanCid,
      text: cleanText,
      mode,
      status: "queued",
      createdAt: new Date().toISOString(),
      deliveredAt: null,
      deliveredTool: null,
    };
    dash.ownerNotes.unshift(note);
    dash.ownerNotes = dash.ownerNotes.slice(0, 10);
    return { note: clone(note) };
  }

  async cancelNote(id) {
    await new Promise((r) => setTimeout(r, 90));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    if (!Array.isArray(dash.ownerNotes)) dash.ownerNotes = [];
    const found = dash.ownerNotes.find((n) => n.id === id && n.status === "queued");
    if (!found) return { note: null };
    found.status = "cancelled";
    return { note: clone(found) };
  }

  async saveProjectPolicy(projectId, policy, revision) {
    await new Promise((r) => setTimeout(r, 200));
    this._checkTransport();
    if (this.state.dashboard.enforcement !== "active") {
      throw makeErr("not_installed", "后端尚未接入权限拦截，当前仅支持界面预览");
    }
    const list = this.state.dashboard.policies;
    const idx = list.findIndex(
      (p) => p.projectId === projectId && p.policy.connectionId === policy.connectionId
    );
    const currentRev = idx >= 0 ? list[idx].revision : 0;

    if (this.state.conflictNextSave) {
      this.state.conflictNextSave = false;
      if (idx >= 0) list[idx].revision = currentRev + 1;
      throw makeErr("revision_conflict", "权限配置已被其他窗口更新，请刷新最新配置后再保存");
    }

    if (revision !== currentRev) {
      throw makeErr("revision_conflict", `版本不匹配（当前最新为 v${currentRev}，提交为 v${revision}）`);
    }

    const nextRevision = currentRev + 1;
    const entry = { projectId, revision: nextRevision, policy: clone(policy) };
    if (idx >= 0) list[idx] = entry;
    else list.push(entry);

    this.state.activities.unshift({
      id: `act_pol_${Date.now()}`,
      approvalId: null,
      connectionId: policy.connectionId,
      source: "Gemini Bridge",
      projectId,
      action: "policy.save",
      actionLabel: "保存权限配置",
      status: "succeeded",
      createdAt: new Date().toISOString(),
      summary: `已更新项目「${projectId}」权限规则（版本 v${nextRevision}）`,
      log: JSON.stringify(policy, null, 2),
    });

    return clone(entry);
  }

  async listApprovals() {
    await new Promise((r) => setTimeout(r, 90));
    this._checkTransport();
    this._recountPending();
    return { items: clone(this.state.approvals) };
  }

  async decideApproval(id, decision) {
    await new Promise((r) => setTimeout(r, 180));
    this._checkTransport();
    this._recountPending();
    const item = this.state.approvals.find((x) => x.id === id);
    if (!item) throw makeErr("not_found", "未找到该审批请求");
    if (item.status !== "pending") {
      throw makeErr("already_decided", `该请求状态已是「${item.status}」，无法重复操作`);
    }

    if (decision === "deny") {
      item.status = "denied";
      this._recountPending();
      this.state.activities.unshift({
        id: `act_dec_${Date.now()}`,
        approvalId: item.id,
        connectionId: item.connectionId,
        source: item.source,
        projectId: item.projectId,
        action: item.action,
        actionLabel: item.actionLabel,
        status: "denied",
        createdAt: new Date().toISOString(),
        summary: `已拒绝 ${item.targets.join(", ")} 的操作请求，未做改动`,
        log: `decision=deny, approvalId=${item.id}`,
      });
      return clone(item);
    }

    if (decision === "cancel") {
      item.status = "cancelled";
      this._recountPending();
      return clone(item);
    }

    if (decision === "allow_once" || decision === "allow_similar" || decision === "allow_all") {
      if (decision === "allow_similar" || decision === "allow_all") {
        const permKeyMap = {
          read_file: ["read"],
          read_image: ["read"],
          read_lines: ["read"],
          read_project_files: ["read"],
          search_files: ["read"],
          write_file: ["write"],
          apply_patch: ["write"],
          create_directory: ["write"],
          move_file: ["write", "delete"],
          delete_file: ["delete"],
          git_exec: ["push"],
          run_command: ["command"],
          shutdown_pc: ["power"],
          suspend_pc: ["power"],
        };
        const keys = permKeyMap[item.action] ?? ["write"];
        const list = this.state.dashboard.policies;
        const entry = list.find(
          (p) => p.projectId === item.projectId && p.policy.connectionId === item.connectionId
        );
        if (entry) {
          if (decision === "allow_similar" && item.action === "run_command") {
            const opt = (item.allowOptions ?? []).find((o) => o.decision === "allow_similar");
            const prefix = opt?.prefix || String(item.command || "").trim().split(/\s+/)[0];
            if (prefix) {
              const cur = Array.isArray(entry.policy.commandAllowPrefixes) ? entry.policy.commandAllowPrefixes : [];
              if (!cur.includes(prefix)) entry.policy.commandAllowPrefixes = [...cur, prefix];
              entry.revision += 1;
            }
          } else {
            for (const k of keys) entry.policy[k] = "allow";
            entry.revision += 1;
          }
        }
      }

      item.status = "running";
      this._recountPending();
      const timer = setTimeout(() => {
        if (item.status === "running") {
          item.status = "succeeded";
          const modeLabel =
            decision === "allow_all"
              ? "已按允许全部放行执行"
              : decision === "allow_similar"
                ? "已按允许同类放行执行"
                : "已按单次放行执行";
          this.state.activities.unshift({
            id: `act_exec_${Date.now()}`,
            approvalId: item.id,
            connectionId: item.connectionId,
            source: item.source,
            projectId: item.projectId,
            action: item.action,
            actionLabel: item.actionLabel,
            status: "succeeded",
            createdAt: new Date().toISOString(),
            summary: `${modeLabel}：${item.command || item.targets.join(", ")}`,
            log: `approvalId=${item.id}\ndecision=${decision}\nresult=applied cleanly`,
          });
        }
      }, 1400);
      this.pendingTimers.push(timer);
      return clone(item);
    }

    throw makeErr("invalid_decision", `不支持的审批决定：${decision}`);
  }

  async listActivity(cursor = null) {
    await new Promise((r) => setTimeout(r, 90));
    this._checkTransport();
    const pageSize = 3;
    const offset = cursor ? Math.max(0, Number.parseInt(cursor, 10) || 0) : 0;
    const slice = this.state.activities.slice(offset, offset + pageSize);
    const nextOffset = offset + slice.length;
    const nextCursor = nextOffset < this.state.activities.length ? String(nextOffset) : null;
    return { items: clone(slice), nextCursor };
  }

  async pickWorkspaceDirectory(initialPath = "") {
    await new Promise((r) => setTimeout(r, 120));
    this._checkTransport();
    const cleaned = String(initialPath ?? "").trim();
    return { path: cleaned || "/workspace/picked-project", cancelled: false };
  }

  async addWorkspace(rawPath, rawName = "", makeDefault = false) {
    await new Promise((r) => setTimeout(r, 150));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    const normalizedPath = String(rawPath ?? "").trim().replace(/[\\/]+$/, "") || String(rawPath ?? "").trim();
    const isAbsolute = /^(\/|[a-zA-Z]:[\\/])/.test(normalizedPath);
    if (!normalizedPath || !isAbsolute) {
      throw makeErr("invalid_path", "请提供本机已有目录的绝对路径（如 /workspace/my-app 或 D:\\projects\\my-app）。");
    }
    const existingByPath = dash.projects.find((p) => p.path === normalizedPath);
    if (existingByPath) {
      if (makeDefault) {
        for (const p of dash.projects) p.isDefault = p.id === existingByPath.id;
      }
      return clone(existingByPath);
    }
    let id = String(rawName ?? "").trim();
    if (!id) {
      const parts = normalizedPath.split(/[\\/]/).filter(Boolean);
      id = parts[parts.length - 1] || "workspace";
    }
    if (!/^[a-zA-Z0-9._-]{1,64}$/.test(id)) {
      throw makeErr("invalid_name", "工作区名称仅支持 1-64 位字母、数字、点、横线或下划线。");
    }
    if (dash.projects.some((p) => p.id === id)) {
      throw makeErr("project_conflict", `工作区名称「${id}」已被其他目录占用，请更换名称。`);
    }
    const shouldDefault = Boolean(makeDefault) || dash.projects.length === 0;
    if (shouldDefault) {
      for (const p of dash.projects) p.isDefault = false;
    }
    const created = {
      id,
      path: normalizedPath,
      tasks: [],
      isDefault: shouldDefault,
    };
    dash.projects.push(created);
    this.state.activities.unshift({
      id: `act_ws_${Date.now()}`,
      approvalId: null,
      connectionId: dash.connections?.[0]?.id ?? "",
      source: "Gemini Bridge",
      projectId: id,
      action: "projects.add",
      actionLabel: "添加工作区",
      status: "succeeded",
      createdAt: new Date().toISOString(),
      summary: `已登记工作区「${id}」（${normalizedPath}），默认不自动授予新权限`,
      log: `path=${normalizedPath}\nisDefault=${shouldDefault}`,
    });
    return clone(created);
  }

  async removeWorkspace(rawProjectId) {
    await new Promise((r) => setTimeout(r, 120));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    const id = String(rawProjectId ?? "").trim();
    if (!id) {
      throw makeErr("invalid_project", "请指定要移除的工作区名称。");
    }
    const idx = dash.projects.findIndex((p) => p.id === id);
    if (idx < 0) {
      throw makeErr("unknown_project", `未找到工作区：${id}`);
    }
    const [removed] = dash.projects.splice(idx, 1);
    if (removed.isDefault && dash.projects.length > 0) {
      dash.projects[0].isDefault = true;
    }
    dash.policies = (dash.policies ?? []).filter((entry) => entry.projectId !== id);
    for (const item of this.state.approvals ?? []) {
      if (item.projectId === id && (item.status === "pending" || item.status === "approved")) {
        item.status = "stale";
      }
    }
    this._recountPending();
    this.state.activities.unshift({
      id: `act_ws_rm_${Date.now()}`,
      approvalId: null,
      connectionId: dash.connections?.[0]?.id ?? "",
      source: "Gemini Bridge",
      projectId: id,
      action: "projects.remove",
      actionLabel: "移除工作区",
      status: "succeeded",
      createdAt: new Date().toISOString(),
      summary: `已从列表移除工作区「${id}」（仅移除登记，本地目录未删除）`,
      log: `path=${removed.path}\nisDefault=${removed.isDefault}`,
    });
    return {
      removedId: id,
      defaultProjectId: dash.projects.find((p) => p.isDefault)?.id ?? dash.projects[0]?.id ?? null,
      projectsCount: dash.projects.length,
    };
  }

  async stopCall(callId) {
    await new Promise((r) => setTimeout(r, 80));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (dash && Array.isArray(dash.activeCalls)) {
      dash.activeCalls = dash.activeCalls.filter((c) => c.id !== callId);
    }
    return { id: callId, stopped: true, status: "interrupted" };
  }

  async revealPath(rawPath, projectId = null) {
    await new Promise((r) => setTimeout(r, 80));
    this._checkTransport();
    const dash = this.state.dashboard;
    if (!dash || dash.service?.state !== "ready") {
      throw makeErr("unavailable", "本机权限服务未就绪。");
    }
    const text = String(rawPath ?? "").trim();
    if (!text) {
      throw makeErr("invalid_path", "路径无效。");
    }
    const project =
      dash.projects.find((p) => p.id === projectId) ||
      dash.projects.find((p) => p.isDefault) ||
      dash.projects[0];
    const resolved = /^(\/|[a-zA-Z]:[\\/])/.test(text)
      ? text
      : project
        ? `${project.path.replace(/[\\/]+$/, "")}/${text.replace(/^\.[\\/]/, "")}`
        : "";
    if (!resolved) {
      throw makeErr("outside_workspace", "当前没有已登记工作区可用于解析相对路径。");
    }
    if (resolved.includes("missing")) {
      throw makeErr("not_found", `未找到目标路径：${resolved}`);
    }
    return {
      path: resolved,
      kind: /\.[a-zA-Z0-9]{1,10}$/.test(resolved) ? "file" : "directory",
      revealed: true,
    };
  }
}

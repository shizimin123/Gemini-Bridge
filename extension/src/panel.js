// Gemini Bridge 侧栏主控逻辑（Firefox sidebar_action 与 Chrome/Edge sidePanel 通用）

import {
  IS_DESKTOP,
  IS_EXTENSION,
  IS_LIVE,
  approveLink,
  cancelNote,
  copyDesktopText,
  decideApproval,
  enqueueNote,
  getDashboard,
  getDesktopInfo,
  getPreviewScenario,
  getPreviewScenarios,
  getRemoteConfig,
  listActivity,
  listApprovals,
  normalizeRemoteOrigin,
  onRemoteConfigChange,
  openSkillFolder,
  pickFolderAndAdd,
  removeWorkspace,
  restartDesktopService,
  rotateSecretUrl,
  saveProjectPolicy,
  setAlwaysOnTop,
  setLanguage,
  setPreviewScenario,
  setRemoteConfig,
  startDesktopService,
  stopCall,
  stopDesktopService,
  testRemoteConnection,
} from "./client.js";
import {
  applyDomI18n,
  getLang,
  getLangPref,
  loadCachedLangPref,
  onLangChange,
  setLangPref,
  syncLangFromDashboard,
  t,
} from "./i18n.js";
import {
  formatRemaining,
  renderActivityPanel,
  renderApprovalsPanel,
  renderOverviewPanel,
  renderPermissionsPanel,
} from "./renderers.js";

const $ = (id) => document.getElementById(id);

const TABS = ["approvals", "permissions", "overview", "activity"];
const THEME_CYCLE = ["auto", "light", "dark"];
const THEME_LABELS = { auto: "自动", light: "浅色", dark: "深色" };
const LANG_CYCLE = ["auto", "en", "zh-CN"];

function renderLangButton() {
  const btn = $("lang-toggle");
  const label = $("lang-label");
  if (!btn || !label) return;
  const pref = getLangPref();
  const shortText = t(`lang.short.${pref}`);
  const currentName = pref === "auto" ? `${t("lang.auto")} (${t(`lang.short.${getLang()}`)})` : pref === "en" ? "English" : "简体中文";
  label.textContent = shortText;
  btn.title = t("lang.toggleTitle", { current: currentName });
}

const state = {
  activeTab: "approvals",
  theme: "auto",
  loading: false,
  transportError: null,
  transportCode: null,
  dashboard: null,

  approvals: [],
  approvalsUnsupported: false,
  approvalsError: null,
  approvalFilter: "pending",
  decidingIds: new Set(),
  allowChoiceById: new Map(),
  allowMenuItemId: null,

  activities: [],
  activityNextCursor: null,
  activityUnsupported: false,
  activityError: null,
  loadingMoreActivity: false,
  expandedActivityIds: new Set(),

  selectedConnectionId: "",
  selectedProjectId: "",
  removingProjectConfirmId: null,
  removingProjectId: null,
  moreSettingsOpen: false,
  riskConfirm: null,
  policyDraft: null,
  policyBaseline: null,
  policyRevision: 0,
  policyDirty: false,
  policySaveState: "idle",
  policySaveMessage: "",
  policySaveCode: null,

  noteDraft: "",
  noteMode: "note",
  noteCid: "*",
  noteSubmitting: false,
  cancellingNoteIds: new Set(),

  desktopInfo: null,
  alwaysOnTop: false,
  desktopBarCollapsed: false,
  desktopFormInitialized: false,
  desktopFormDirty: false,
  desktopForm: {
    mode: "tunnel",
    authMode: "oauth",
    origin: "",
    tunnelToken: "",
    port: "",
  },
  desktopServiceBusy: false,
};

let pollTimer = null;
let liveSyncTimer = null;
let countdownTimer = null;
let toastTimer = null;

function showToast(message, tone = "info") {
  const toast = $("toast");
  toast.textContent = message;
  toast.dataset.tone = tone;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 3200);
}

function applyTheme(theme) {
  state.theme = theme;
  if (theme === "auto") {
    document.documentElement.removeAttribute("data-theme");
  } else {
    document.documentElement.setAttribute("data-theme", theme);
  }
  const label = t(`theme.${theme}`);
  const btn = $("theme-toggle");
  if (btn) {
    btn.title = t("topbar.themeTitle", { theme: label });
    btn.setAttribute("aria-label", t("topbar.themeTitle", { theme: label }));
  }
  const icon = $("theme-icon");
  if (icon) {
    icon.replaceChildren();
    const ns = "http://www.w3.org/2000/svg";
    const add = (tag, attrs) => {
      const node = document.createElementNS(ns, tag);
      for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
      icon.append(node);
    };
    if (theme === "dark") {
      add("path", { d: "M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z" });
    } else if (theme === "light") {
      add("circle", { cx: "12", cy: "12", r: "4" });
      add("path", {
        d: "M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41",
      });
    } else {
      add("circle", { cx: "12", cy: "12", r: "8" });
      add("path", { d: "M12 4a8 8 0 0 1 0 16Z", fill: "currentColor", stroke: "none" });
    }
  }
  try {
    localStorage.setItem("gemini_bridge_theme", theme);
  } catch {}
}

function sanitizeCommandPrefixes(list) {
  if (!Array.isArray(list)) return [];
  const seen = new Set();
  const out = [];
  for (const item of list) {
    if (typeof item !== "string") continue;
    const cleaned = item.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    out.push(cleaned);
  }
  return out;
}

function supportsCommandPolicy(dash, raw = null) {
  return Boolean(
    dash?.capabilities?.command ||
      (raw && typeof raw === "object" && Object.prototype.hasOwnProperty.call(raw, "command"))
  );
}

function defaultPolicy(connectionId, project, installedPlugins = [], withCommand = false) {
  const tasks = {};
  for (const name of project?.tasks ?? []) {
    tasks[name] = "deny";
  }
  const plugins = {};
  for (const pl of installedPlugins) {
    if (pl?.permissionKey) plugins[pl.permissionKey] = "deny";
  }
  const base = {
    connectionId,
    read: "deny",
    write: "deny",
    delete: "deny",
    push: "deny",
    power: "deny",
    tasks,
    plugins,
  };
  if (withCommand) {
    base.command = "deny";
    base.commandAllowPrefixes = [];
  }
  return base;
}

function normalizePolicy(raw, connectionId, project, installedPlugins = [], withCommand = false) {
  const includeCommand = withCommand || Boolean(raw && Object.prototype.hasOwnProperty.call(raw, "command"));
  const base = defaultPolicy(connectionId, project, installedPlugins, includeCommand);
  if (!raw) return base;
  const pick = (v) => (v === "allow" || v === "ask" || v === "deny" ? v : "deny");
  const allowedTasks = new Set(project?.tasks ?? []);
  const tasks = { ...base.tasks };
  if (raw.tasks && typeof raw.tasks === "object") {
    for (const [k, v] of Object.entries(raw.tasks)) {
      if (allowedTasks.has(k)) tasks[k] = pick(v);
    }
  }
  const allowedPlugins = new Set(installedPlugins.map((pl) => pl?.permissionKey).filter(Boolean));
  const plugins = { ...base.plugins };
  if (raw.plugins && typeof raw.plugins === "object") {
    for (const [k, v] of Object.entries(raw.plugins)) {
      if (allowedPlugins.has(k)) plugins[k] = pick(v);
    }
  }
  const normalized = {
    connectionId: raw.connectionId || connectionId,
    read: pick(raw.read),
    write: pick(raw.write),
    delete: pick(raw.delete),
    push: pick(raw.push),
    power: pick(raw.power),
    tasks,
    plugins,
  };
  if (includeCommand) {
    normalized.command = pick(raw.command);
    normalized.commandAllowPrefixes = sanitizeCommandPrefixes(raw.commandAllowPrefixes);
  }
  return normalized;
}

function syncPolicySelection(forceResetDraft = false) {
  const dash = state.dashboard;
  if (!dash) return;
  const installedPlugins = Array.isArray(dash.plugins) ? dash.plugins : [];

  if (dash.connections.length === 0) {
    state.selectedConnectionId = dash.enforcement === "active" ? "" : "preview";
  } else if (!dash.connections.some((c) => c.id === state.selectedConnectionId)) {
    state.selectedConnectionId = dash.connections[0].id;
  }

  if (dash.projects.length === 0) {
    state.selectedProjectId = "";
    state.policyDraft = null;
    state.policyBaseline = null;
    state.policyRevision = 0;
    state.policyDirty = false;
    return;
  }

  if (!dash.projects.some((p) => p.id === state.selectedProjectId)) {
    const defProj = dash.projects.find((p) => p.isDefault) ?? dash.projects[0];
    state.selectedProjectId = defProj.id;
  }

  const project = dash.projects.find((p) => p.id === state.selectedProjectId);
  const matched = dash.policies.find(
    (entry) =>
      entry.projectId === state.selectedProjectId &&
      entry.policy?.connectionId === state.selectedConnectionId
  );

  const withCommand = supportsCommandPolicy(dash, matched?.policy);
  const serverPolicy = normalizePolicy(matched?.policy, state.selectedConnectionId, project, installedPlugins, withCommand);
  const serverRevision = matched?.revision ?? 0;

  if (forceResetDraft || !state.policyDirty || !state.policyDraft) {
    state.policyBaseline = JSON.stringify(serverPolicy);
    state.policyDraft = JSON.parse(state.policyBaseline);
    state.policyRevision = serverRevision;
    state.policyDirty = false;
    if (state.policySaveState === "error") {
      state.policySaveState = "idle";
      state.policySaveMessage = "";
      state.policySaveCode = null;
    }
  }
}

function updateDirtyFlag() {
  state.policyDirty = JSON.stringify(state.policyDraft) !== state.policyBaseline;
}

function updateHeaderAndBanners() {
  const pill = $("service-pill");
  const label = $("service-label");
  const banner = $("global-banner");
  const callout = $("pending-callout");
  const badge = $("badge-approvals");

  if (state.transportError) {
    pill.dataset.state = "error";
    label.textContent = t("panel.disconnected");
    banner.hidden = true;
    callout.hidden = true;
    badge.hidden = true;
    return;
  }

  if (!state.dashboard) {
    pill.dataset.state = "loading";
    label.textContent = t("topbar.checking");
    banner.hidden = true;
    callout.hidden = true;
    badge.hidden = true;
    return;
  }

  const ready = state.dashboard.service?.state === "ready";
  const isRemote = state.dashboard.mode === "remote-monitor";
  pill.dataset.state = ready ? "ready" : "offline";
  label.textContent = ready ? (isRemote ? t("remote.onlineLabel") : t("panel.online")) : t("panel.offline");

  if (!ready) {
    banner.hidden = true;
  } else if (isRemote) {
    banner.dataset.tone = "info";
    banner.textContent = t("remote.readonlyBanner");
    banner.hidden = false;
  } else if (state.dashboard.enforcement === "not_installed") {
    banner.dataset.tone = "warn";
    banner.textContent = t("panel.readonlyBanner");
    banner.hidden = false;
  } else {
    banner.hidden = true;
  }

  const livePending = state.approvalsUnsupported
    ? state.dashboard.pendingCount
    : state.approvals.filter((x) => x.status === "pending").length;
  const liveRunning = state.approvals.filter((x) => x.status === "running").length;

  if (livePending > 0) {
    badge.textContent = String(livePending);
    badge.hidden = false;
  } else {
    badge.hidden = true;
  }

  if (livePending > 0 && state.activeTab !== "approvals") {
    $("pending-callout-text").textContent = t("panel.calloutPendingCount", { count: livePending });
    callout.hidden = false;
  } else if (liveRunning > 0 && state.activeTab !== "approvals") {
    $("pending-callout-text").textContent = t("panel.calloutRunningCount", { count: liveRunning });
    callout.hidden = false;
  } else {
    callout.hidden = true;
  }
}

function setActiveTab(tabName, moveFocus = false) {
  if (!TABS.includes(tabName)) return;
  const prevTab = state.activeTab;
  state.activeTab = tabName;
  if (prevTab !== tabName && (prevTab === "permissions" || tabName === "permissions")) {
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
  }
  for (const name of TABS) {
    const btn = $(`tab-${name}`);
    const panel = $(`panel-${name}`);
    const active = name === tabName;
    btn.setAttribute("aria-selected", String(active));
    btn.tabIndex = active ? 0 : -1;
    panel.hidden = !active;
    if (active && moveFocus) btn.focus();
  }
  if (tabName === "permissions") {
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  }
  updateHeaderAndBanners();
}

function ensureRunningPoll() {
  const hasRunning = state.approvals.some((item) => item.status === "running");
  if (hasRunning && !pollTimer) {
    pollTimer = setInterval(async () => {
      try {
        const [appRes, actRes, dash] = await Promise.all([
          listApprovals(),
          listActivity(null),
          getDashboard(),
        ]);
        state.dashboard = dash;
        state.approvals = appRes.items;
        state.approvalsUnsupported = Boolean(appRes.unsupported);
        state.activities = actRes.items;
        state.activityNextCursor = actRes.nextCursor;
        state.activityUnsupported = Boolean(actRes.unsupported);
        syncPolicySelection(false);
        renderAll();
        if (!state.approvals.some((item) => item.status === "running")) {
          clearInterval(pollTimer);
          pollTimer = null;
        }
      } catch {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    }, 1200);
  } else if (!hasRunning && pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

function startCountdownTicker() {
  if (countdownTimer) return;
  countdownTimer = setInterval(() => {
    const nodes = document.querySelectorAll("[data-countdown-for]");
    for (const node of nodes) {
      const expiresAt = node.getAttribute("data-expires-at");
      if (expiresAt) node.textContent = formatRemaining(expiresAt);
    }
  }, 1000);
}

const handlers = {
  onFilterApprovals(filter) {
    state.approvalFilter = filter;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onToggleAllowMenu(id) {
    state.allowMenuItemId = state.allowMenuItemId === id ? null : id;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onPickAllowOption(id, decision) {
    state.allowChoiceById.set(id, decision);
    state.allowMenuItemId = null;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  async onDecideApproval(id, decision) {
    if (state.decidingIds.has(id)) return;
    state.allowMenuItemId = null;
    state.decidingIds.add(id);
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      const updated = await decideApproval(id, decision);
      const idx = state.approvals.findIndex((item) => item.id === id);
      if (idx >= 0 && updated) state.approvals[idx] = updated;

      const [dash, appRes, actRes] = await Promise.all([
        getDashboard(),
        listApprovals().catch((err) => ({ items: state.approvals, error: err })),
        listActivity(null).catch((err) => ({ items: state.activities, nextCursor: state.activityNextCursor, error: err })),
      ]);
      state.dashboard = dash;
      if (Array.isArray(appRes.items)) state.approvals = appRes.items;
      state.activities = actRes.items ?? [];
      state.activityNextCursor = actRes.nextCursor ?? null;
      syncPolicySelection(decision === "allow_all" || decision === "allow_similar");
      renderAll();
      ensureRunningPoll();
    } catch (error) {
      if (error?.code === "already_decided" || error?.code === "revision_conflict") {
        showToast(error?.message || t("panel.approvalConflict"), "error");
        await refreshAll(false);
      } else {
        showToast(error?.message || t("panel.approvalDecideFailed"), "error");
      }
    } finally {
      state.decidingIds.delete(id);
      renderApprovalsPanel($("panel-approvals"), state, handlers);
    }
  },

  onSelectConnection(connectionId) {
    state.selectedConnectionId = connectionId;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    renderPermissionsPanel($("panel-permissions"), state, handlers);
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onSelectProject(projectId) {
    state.selectedProjectId = projectId;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onOpenProjectPermissions(projectId) {
    state.selectedProjectId = projectId;
    state.moreSettingsOpen = false;
    state.riskConfirm = null;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    syncPolicySelection(true);
    setActiveTab("permissions");
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onChangePolicyField(field, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft[field] = value;
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderPermissionsPanel($("panel-permissions"), state, handlers);
    if (refocus) focusCheckedRadio(field);
  },

  onChangeTaskPolicy(taskName, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft.tasks = { ...(state.policyDraft.tasks ?? {}), [taskName]: value };
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderPermissionsPanel($("panel-permissions"), state, handlers);
    if (refocus) focusCheckedRadio(taskName);
  },

  onChangePluginPolicy(permissionKey, value, refocus) {
    if (!state.policyDraft) return;
    state.policyDraft.plugins = { ...(state.policyDraft.plugins ?? {}), [permissionKey]: value };
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderPermissionsPanel($("panel-permissions"), state, handlers);
    if (refocus) {
      const pl = (state.dashboard?.plugins ?? []).find((x) => x.permissionKey === permissionKey);
      focusCheckedRadio(pl?.name || permissionKey);
    }
  },

  onRemoveCommandPrefix(prefix) {
    if (!state.policyDraft) return;
    state.policyDraft.commandAllowPrefixes = sanitizeCommandPrefixes(
      (state.policyDraft.commandAllowPrefixes ?? []).filter((p) => p !== prefix)
    );
    state.policySaveState = "idle";
    state.policySaveCode = null;
    updateDirtyFlag();
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onToggleMoreSettings() {
    state.moreSettingsOpen = !state.moreSettingsOpen;
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onRequestAutoAll() {
    state.riskConfirm = { checked: false };
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onCancelRiskConfirm() {
    state.riskConfirm = null;
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  onToggleRiskChecked(checked) {
    if (!state.riskConfirm) return;
    state.riskConfirm.checked = Boolean(checked);
  },

  async onConfirmAutoAll() {
    if (!state.riskConfirm?.checked) return;
    state.riskConfirm = null;
    const dash = state.dashboard;
    if (!dash || !state.selectedProjectId) return;
    const project = dash.projects.find((p) => p.id === state.selectedProjectId);
    const tasks = {};
    for (const t of project?.tasks ?? []) tasks[t] = "allow";
    const plugins = {};
    for (const pl of dash.plugins ?? []) {
      if (pl?.permissionKey) plugins[pl.permissionKey] = "allow";
    }
    const withCommand = supportsCommandPolicy(dash, state.policyDraft);
    state.policyDraft = {
      connectionId: state.selectedConnectionId,
      read: "allow",
      write: "allow",
      delete: "allow",
      push: "allow",
      power: "allow",
      ...(withCommand ? { command: "allow", commandAllowPrefixes: [] } : {}),
      tasks,
      plugins,
    };
    updateDirtyFlag();
    if (dash.enforcement !== "active") {
      showToast(t("panel.previewAutoAll"));
      renderPermissionsPanel($("panel-permissions"), state, handlers);
      return;
    }
    await handlers.onSavePolicy();
  },

  async onApplyApproveMode() {
    const dash = state.dashboard;
    if (!dash || !state.selectedProjectId) return;
    const project = dash.projects.find((p) => p.id === state.selectedProjectId);
    const tasks = {};
    for (const t of project?.tasks ?? []) tasks[t] = "ask";
    const plugins = {};
    for (const pl of dash.plugins ?? []) {
      if (pl?.permissionKey) plugins[pl.permissionKey] = "ask";
    }
    const withCommand = supportsCommandPolicy(dash, state.policyDraft);
    state.policyDraft = {
      connectionId: state.selectedConnectionId,
      read: "allow",
      write: "ask",
      delete: "ask",
      push: "ask",
      power: "ask",
      ...(withCommand ? { command: "ask", commandAllowPrefixes: [] } : {}),
      tasks,
      plugins,
    };
    updateDirtyFlag();
    if (dash.enforcement !== "active") {
      renderPermissionsPanel($("panel-permissions"), state, handlers);
      return;
    }
    await handlers.onSavePolicy();
  },

  onResetPolicyDraft() {
    if (!state.policyBaseline) return;
    state.policyDraft = JSON.parse(state.policyBaseline);
    state.policyDirty = false;
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    renderPermissionsPanel($("panel-permissions"), state, handlers);
  },

  async onSavePolicy() {
    if (!state.policyDraft || !state.selectedProjectId) return;
    state.policySaveState = "saving";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    renderPermissionsPanel($("panel-permissions"), state, handlers);

    try {
      const saved = await saveProjectPolicy(
        state.selectedProjectId,
        state.policyDraft,
        state.policyRevision
      );
      state.policyRevision = saved?.revision ?? state.policyRevision + 1;
      const savedPolicy = saved?.policy ?? state.policyDraft;
      state.policyBaseline = JSON.stringify(savedPolicy);
      state.policyDraft = JSON.parse(state.policyBaseline);
      state.policyDirty = false;
      state.policySaveState = "saved";

      const [dash, appRes, actRes] = await Promise.all([
        getDashboard(),
        listApprovals().catch((err) => ({ items: state.approvals, error: err })),
        listActivity(null).catch((err) => ({ items: state.activities, nextCursor: state.activityNextCursor, error: err })),
      ]);
      state.dashboard = dash;
      state.approvals = appRes.items ?? [];
      state.approvalsError = appRes.error ? (appRes.error.message || t("panel.fetchApprovalsFailed")) : null;
      state.activities = actRes.items ?? [];
      state.activityNextCursor = actRes.nextCursor ?? null;
      state.activityError = actRes.error ? (actRes.error.message || t("panel.fetchActivityFailed")) : null;
      syncPolicySelection(true);
      state.policySaveState = "saved";
      renderAll();
    } catch (error) {
      state.policySaveState = "error";
      state.policySaveCode = error?.code ?? null;
      if (error?.code === "revision_conflict") {
        state.policySaveMessage = t("panel.savePolicyConflict");
      } else {
        state.policySaveMessage = t("panel.savePolicyFailed", { reason: error?.message || t("panel.unknownError") });
      }
      renderPermissionsPanel($("panel-permissions"), state, handlers);
      showToast(state.policySaveMessage, "error");
    }
  },

  onToggleActivityLog(id, isOpen) {
    if (isOpen) state.expandedActivityIds.add(id);
    else state.expandedActivityIds.delete(id);
  },

  async onLoadMoreActivity() {
    if (!state.activityNextCursor || state.loadingMoreActivity) return;
    state.loadingMoreActivity = true;
    renderActivityPanel($("panel-activity"), state, handlers);
    try {
      const res = await listActivity(state.activityNextCursor);
      const seen = new Set(state.activities.map((a) => a.id));
      for (const item of res.items) {
        if (!seen.has(item.id)) state.activities.push(item);
      }
      state.activityNextCursor = res.nextCursor;
    } catch (error) {
      showToast(error?.message || t("panel.loadMoreActivityFailed"), "error");
    } finally {
      state.loadingMoreActivity = false;
      renderActivityPanel($("panel-activity"), state, handlers);
    }
  },

  onRefreshAll() {
    refreshAll(true);
  },

  onNoteDraftChange(text) {
    state.noteDraft = text;
  },

  onNoteModeChange(mode) {
    state.noteMode = mode === "steer" ? "steer" : "note";
    renderApprovalsPanel($("panel-approvals"), state, handlers);
  },

  onNoteCidChange(cid) {
    state.noteCid = cid || "*";
  },

  async onEnqueueNote() {
    const text = (state.noteDraft ?? "").trim();
    if (!text || state.noteSubmitting) return;
    state.noteSubmitting = true;
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      await enqueueNote(text, state.noteMode, state.noteCid || "*");
      state.noteDraft = "";
      showToast(state.noteMode === "steer" ? t("panel.noteSteerSent") : t("panel.noteQueued"));
      await refreshAll(false, true);
    } catch (error) {
      showToast(error?.message || t("panel.noteSendFailed"), "error");
    } finally {
      state.noteSubmitting = false;
      renderAll();
    }
  },

  async onCancelNote(noteId) {
    if (!noteId || state.cancellingNoteIds.has(noteId)) return;
    state.cancellingNoteIds.add(noteId);
    renderApprovalsPanel($("panel-approvals"), state, handlers);
    try {
      const res = await cancelNote(noteId);
      if (res?.note) {
        showToast(t("panel.noteCancelled"));
      } else {
        showToast(t("panel.noteAlreadyDelivered"));
      }
      await refreshAll(false, true);
    } catch (error) {
      showToast(error?.message || t("panel.noteCancelFailed"), "error");
    } finally {
      state.cancellingNoteIds.delete(noteId);
      renderAll();
    }
  },

  onRequestRemoveProject(projectId) {
    state.removingProjectConfirmId = projectId || null;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  onCancelRemoveProject() {
    state.removingProjectConfirmId = null;
    renderOverviewPanel($("panel-overview"), state, handlers);
  },

  async onConfirmRemoveProject(projectId) {
    const targetId = String(projectId ?? "").trim();
    if (!targetId || state.removingProjectId) return;
    state.removingProjectId = targetId;
    renderOverviewPanel($("panel-overview"), state, handlers);
    try {
      const res = await removeWorkspace(targetId);
      state.removingProjectConfirmId = null;
      state.removingProjectId = null;
      if (state.selectedProjectId === targetId) {
        state.selectedProjectId = typeof res?.defaultProjectId === "string" ? res.defaultProjectId : "";
      }
      await refreshAll(true);
      showToast(t("panel.workspaceRemoved", { id: targetId }));
    } catch (error) {
      state.removingProjectId = null;
      renderOverviewPanel($("panel-overview"), state, handlers);
      showToast(error?.message || t("panel.workspaceRemoveFailed"), "error");
    }
  },
};

function focusCheckedRadio(key) {
  const labelMap = {
    read: t("perm.readName"),
    write: t("perm.writeName"),
    command: t("perm.cmdName"),
    delete: t("perm.deleteName"),
    push: t("perm.pushName"),
    power: t("perm.powerName"),
  };
  const aria = t("tri.aria", { label: labelMap[key] ?? key });
  const group = document.querySelector(`[role="radiogroup"][aria-label="${CSS.escape(aria)}"]`);
  const checked = group?.querySelector('[role="radio"][aria-checked="true"]');
  checked?.focus();
}

const LIFECYCLE_LABELS = {
  stopped: "已停止",
  starting: "启动中…",
  running: "运行中",
  stopping: "停止中…",
  error: "启动失败",
};

function syncDesktopFormFromInfo(info, force = false) {
  if (!info?.prefs) return;
  if (state.desktopFormInitialized && state.desktopFormDirty && !force) return;
  state.desktopForm = {
    mode: info.prefs.mode === "serve" ? "serve" : "tunnel",
    authMode: info.prefs.authMode === "secret-url" ? "secret-url" : "oauth",
    origin: info.prefs.origin || "",
    tunnelToken: info.prefs.tunnelToken || "",
    port: info.prefs.port ? String(info.prefs.port) : "",
  };
  state.desktopFormInitialized = true;
  state.desktopFormDirty = false;
  const originEl = $("desktop-origin-input");
  const tokenEl = $("desktop-token-input");
  const portEl = $("desktop-port-input");
  if (originEl && document.activeElement !== originEl) originEl.value = state.desktopForm.origin;
  if (tokenEl && document.activeElement !== tokenEl) tokenEl.value = state.desktopForm.tunnelToken;
  if (portEl && document.activeElement !== portEl) portEl.value = state.desktopForm.port;
}

function readDesktopFormConfig() {
  const origin = ($("desktop-origin-input")?.value ?? state.desktopForm.origin ?? "").trim();
  const tunnelToken = ($("desktop-token-input")?.value ?? state.desktopForm.tunnelToken ?? "").trim();
  const portText = ($("desktop-port-input")?.value ?? state.desktopForm.port ?? "").trim();
  const portNum = portText ? Number.parseInt(portText, 10) : null;
  return {
    mode: state.desktopForm.mode,
    authMode: state.desktopForm.authMode,
    origin,
    tunnelToken,
    port: Number.isFinite(portNum) ? portNum : null,
  };
}

function renderDesktopBar() {
  const bar = $("desktop-bar");
  const pinBtn = $("pin-toggle");
  if (!bar) return;
  if (!IS_DESKTOP) {
    bar.hidden = true;
    if (pinBtn) pinBtn.hidden = true;
    return;
  }
  bar.hidden = false;
  if (pinBtn) {
    pinBtn.hidden = false;
    pinBtn.setAttribute("aria-pressed", String(Boolean(state.alwaysOnTop)));
    pinBtn.title = state.alwaysOnTop ? t("desktop.pinOnTitle") : t("desktop.pinOffTitle");
  }
  const info = state.desktopInfo;
  const controlsEl = $("desktop-service-controls");
  const lifecycleEl = $("desktop-lifecycle-badge");
  const startBtn = $("desktop-service-start");
  const stopSvcBtn = $("desktop-service-stop");
  const compatCheck = $("desktop-compat-auth");
  const rotateBtn = $("desktop-rotate-secret");
  const compatNote = $("desktop-compat-note");
  const modeTunnelBtn = $("desktop-mode-tunnel");
  const modeServeBtn = $("desktop-mode-serve");
  const endpointEl = $("desktop-endpoint");
  const copyBtn = $("desktop-copy-endpoint");
  const pairForm = $("desktop-pair-form");
  const hintEl = $("desktop-pair-hint");
  const stopBtn = $("desktop-stop-call");
  const skillBtn = $("desktop-open-skill");
  const bodyEl = $("desktop-bar-body");
  const toggleBtn = $("desktop-bar-toggle");
  const toggleLabelEl = $("desktop-bar-toggle-label");
  const summaryEl = $("desktop-collapse-summary");
  const pendingBadgeEl = $("desktop-collapse-pending");
  const quickCopyBtn = $("desktop-quick-copy");

  const lifecycle = info?.lifecycle || (state.dashboard?.service?.state === "ready" ? "running" : "stopped");
  const activeAuth = info?.authMode || state.desktopForm.authMode || "oauth";
  const isRunningOrStarting = lifecycle === "running" || lifecycle === "starting";
  const isCompatSelected = info?.canControlService
    ? state.desktopForm.authMode === "secret-url"
    : activeAuth === "secret-url";

  const collapsed = Boolean(state.desktopBarCollapsed);
  bar.dataset.collapsed = String(collapsed);
  if (bodyEl) {
    bodyEl.hidden = collapsed;
  }
  if (toggleBtn) {
    toggleBtn.setAttribute("aria-expanded", String(!collapsed));
    toggleBtn.title = collapsed ? t("desktop.collapseTitleExpand") : t("desktop.collapseTitle");
  }
  if (toggleLabelEl) {
    toggleLabelEl.textContent = collapsed ? t("desktop.expand") : t("desktop.collapse");
  }

  if (controlsEl) {
    controlsEl.hidden = !info?.canControlService;
  }
  if (modeTunnelBtn && modeServeBtn) {
    modeTunnelBtn.setAttribute("aria-checked", String(state.desktopForm.mode === "tunnel"));
    modeServeBtn.setAttribute("aria-checked", String(state.desktopForm.mode === "serve"));
  }
  if (compatCheck) {
    compatCheck.checked = state.desktopForm.authMode === "secret-url";
  }
  if (rotateBtn) {
    rotateBtn.hidden = !isCompatSelected && activeAuth !== "secret-url";
    rotateBtn.disabled = state.desktopServiceBusy;
  }
  if (compatNote) {
    compatNote.hidden = !isCompatSelected;
    if (isCompatSelected) {
      compatNote.textContent =
        isRunningOrStarting && activeAuth !== "secret-url"
          ? t("desktop.compatPendingRestart")
          : t("desktop.compatNote");
    }
  }
  const modeTag = info?.mode ? " · " + info.mode : "";
  const lifecycleKey = `desktop.lifecycle.${lifecycle}`;
  const lifecycleLabel = t(lifecycleKey) !== lifecycleKey ? t(lifecycleKey) : lifecycle;
  const lifecycleText = lifecycleLabel + (isRunningOrStarting ? modeTag : "");
  if (lifecycleEl) {
    lifecycleEl.dataset.state = lifecycle;
    lifecycleEl.textContent = lifecycleText;
  }
  if (summaryEl) {
    summaryEl.dataset.state = lifecycle;
    summaryEl.textContent = lifecycleText;
  }
  if (startBtn && stopSvcBtn) {
    startBtn.disabled = state.desktopServiceBusy || lifecycle === "starting" || lifecycle === "stopping";
    stopSvcBtn.disabled = state.desktopServiceBusy || lifecycle === "stopping";
    if (lifecycle === "running") {
      startBtn.textContent = state.desktopFormDirty ? t("desktop.applyAndRestart") : t("desktop.restart");
      stopSvcBtn.hidden = false;
    } else if (lifecycle === "starting") {
      startBtn.textContent = t("desktop.starting");
      stopSvcBtn.hidden = false;
    } else {
      startBtn.textContent = t("desktop.startMode", { mode: state.desktopForm.mode });
      stopSvcBtn.hidden = true;
    }
  }

  const endpoint = info?.mcpEndpoint || (state.dashboard?.service?.origin ? state.dashboard.service.origin + (info?.mcpPath || "/mcp") : "");
  if (endpointEl && copyBtn) {
    if (endpoint && lifecycle === "running") {
      endpointEl.textContent = endpoint;
      endpointEl.title = endpoint;
      copyBtn.disabled = false;
    } else if (info?.startupError && lifecycle === "error") {
      endpointEl.textContent = t("desktop.startFailedPrefix", { error: info.startupError });
      endpointEl.title = info.startupError;
      copyBtn.disabled = true;
    } else if (lifecycle === "starting") {
      endpointEl.textContent = state.desktopForm.mode === "tunnel" ? t("desktop.startingTunnel") : t("desktop.startingLocal");
      endpointEl.title = "";
      copyBtn.disabled = true;
    } else if (endpoint) {
      endpointEl.textContent = endpoint;
      endpointEl.title = endpoint;
      copyBtn.disabled = false;
    } else {
      endpointEl.textContent = t("desktop.stoppedSelectMode");
      endpointEl.title = "";
      copyBtn.disabled = true;
    }
  }
  const hasValidEndpoint = Boolean(
    endpoint && endpoint.startsWith("http") && lifecycle !== "starting" && lifecycle !== "error"
  );
  if (quickCopyBtn) {
    quickCopyBtn.hidden = !collapsed || !hasValidEndpoint;
  }
  if (pairForm) {
    pairForm.hidden = isCompatSelected;
  }
  const pendingLinks = !isCompatSelected && activeAuth === "oauth" ? Number(info?.pendingLinks ?? 0) : 0;
  if (pendingBadgeEl) {
    pendingBadgeEl.hidden = pendingLinks <= 0;
    pendingBadgeEl.textContent = t("desktop.pendingPairBadge", { count: pendingLinks });
  }
  if (hintEl) {
    if (pendingLinks > 0) {
      hintEl.hidden = false;
      hintEl.textContent = t("desktop.pendingPairHint", { count: pendingLinks });
    } else {
      hintEl.hidden = true;
      hintEl.textContent = "";
    }
  }
  if (skillBtn) {
    skillBtn.hidden = !info?.skillDir;
  }
  if (stopBtn) {
    const activeCalls = state.dashboard?.activeCalls ?? [];
    const runningCall = activeCalls.find((c) => c?.id);
    if (runningCall) {
      stopBtn.hidden = false;
      stopBtn.dataset.callId = runningCall.id;
      stopBtn.textContent = t("desktop.stopCallCount", { count: activeCalls.length });
    } else {
      stopBtn.hidden = true;
      delete stopBtn.dataset.callId;
    }
  }
}

function renderAll() {
  const activeEl = document.activeElement;
  const keepNoteFocus = activeEl?.dataset?.noteInput === "1";
  const selStart = keepNoteFocus ? activeEl.selectionStart : null;
  const selEnd = keepNoteFocus ? activeEl.selectionEnd : null;

  updateHeaderAndBanners();
  renderDesktopBar();
  renderApprovalsPanel($("panel-approvals"), state, handlers);
  renderPermissionsPanel($("panel-permissions"), state, handlers);
  renderOverviewPanel($("panel-overview"), state, handlers);
  renderActivityPanel($("panel-activity"), state, handlers);

  if (keepNoteFocus) {
    const nextInput = document.querySelector('[data-note-input="1"]');
    if (nextInput && !nextInput.disabled) {
      nextInput.focus();
      if (selStart !== null && selEnd !== null) {
        try {
          nextInput.setSelectionRange(selStart, selEnd);
        } catch {}
      }
    }
  }
}

async function refreshAll(resetDraft = false, silent = false) {
  if (state.loading) return;
  state.loading = true;
  if (!silent) {
    $("refresh-btn").disabled = true;
    $("service-pill").dataset.state = "loading";
    $("service-label").textContent = t("topbar.refreshing");
  }

  try {
    const [dash, deskInfo] = await Promise.all([
      getDashboard(),
      IS_DESKTOP ? getDesktopInfo().catch(() => null) : Promise.resolve(null),
    ]);
    if (deskInfo) {
      state.desktopInfo = deskInfo;
      if (typeof deskInfo.alwaysOnTop === "boolean") state.alwaysOnTop = deskInfo.alwaysOnTop;
      syncDesktopFormFromInfo(deskInfo, false);
    }
    if (dash?.uiLanguage) {
      syncLangFromDashboard(dash.uiLanguage);
    }
    state.dashboard = dash;
    state.transportError = null;
    state.transportCode = null;

    const [appRes, actRes] = await Promise.all([
      listApprovals().catch((err) => ({ items: [], error: err })),
      listActivity(null).catch((err) => ({ items: [], nextCursor: null, error: err })),
    ]);

    state.approvals = appRes.items ?? [];
    state.approvalsUnsupported = Boolean(appRes.unsupported);
    state.approvalsError =
      appRes.error && dash.enforcement === "active"
        ? appRes.error.message || t("panel.fetchApprovalsFailed")
        : null;
    const freshActivities = actRes.items ?? [];
    if (silent && state.activities.length > freshActivities.length && state.activeTab === "activity") {
      const seen = new Set(freshActivities.map((a) => a.id));
      state.activities = [...freshActivities, ...state.activities.filter((a) => !seen.has(a.id))];
    } else {
      state.activities = freshActivities;
      state.activityNextCursor = actRes.nextCursor ?? null;
    }
    state.activityUnsupported = Boolean(actRes.unsupported);
    state.activityError =
      actRes.error && dash.enforcement === "active"
        ? actRes.error.message || t("panel.fetchActivityFailed")
        : null;

    syncPolicySelection(resetDraft);
    ensureRunningPoll();
  } catch (error) {
    state.transportError = error?.message || t("panel.transportError");
    state.transportCode = error?.code || "transport";
    state.dashboard = null;
    state.approvals = [];
    state.activities = [];
    state.activityNextCursor = null;
  } finally {
    state.loading = false;
    if (!silent) $("refresh-btn").disabled = false;
    renderAll();
  }
}

function startLiveSync() {
  if (!IS_LIVE || liveSyncTimer) return;
  liveSyncTimer = setInterval(() => {
    if (
      (!IS_DESKTOP && document.hidden) ||
      state.loading ||
      state.decidingIds.size > 0 ||
      state.policySaveState === "saving"
    ) {
      return;
    }
    refreshAll(false, true);
  }, IS_DESKTOP ? 1800 : 3000);
}

async function setupPreviewBar() {
  const bar = $("preview-bar");
  if (IS_LIVE) {
    bar.hidden = true;
    return;
  }
  const scenarios = await getPreviewScenarios();
  const select = $("scenario-select");
  const current = getPreviewScenario();
  for (const sc of scenarios) {
    const opt = document.createElement("option");
    opt.value = sc.id;
    opt.textContent = sc.label;
    if (sc.id === current) opt.selected = true;
    select.append(opt);
  }
  select.addEventListener("change", async () => {
    await setPreviewScenario(select.value);
    state.policySaveState = "idle";
    state.policySaveMessage = "";
    state.policySaveCode = null;
    state.expandedActivityIds.clear();
    if (select.value === "denied" || select.value === "expired") {
      state.approvalFilter = "all";
      setActiveTab("approvals");
    } else if (select.value === "pending" || select.value === "with_godot_plugin") {
      state.approvalFilter = "pending";
      setActiveTab("approvals");
    } else if (select.value === "not_installed" || select.value === "conflict") {
      setActiveTab("permissions");
    } else if (select.value === "empty" || select.value === "offline" || select.value === "host_missing") {
      setActiveTab("overview");
    }
    await refreshAll(true);
  });
  bar.hidden = false;
}

function setupControls() {
  let savedTheme = "auto";
  try {
    const stored = localStorage.getItem("gemini_bridge_theme");
    if (THEME_CYCLE.includes(stored)) savedTheme = stored;
  } catch {}
  applyTheme(savedTheme);

  $("theme-toggle").addEventListener("click", () => {
    const idx = THEME_CYCLE.indexOf(state.theme);
    const next = THEME_CYCLE[(idx + 1) % THEME_CYCLE.length];
    applyTheme(next);
  });

  $("lang-toggle")?.addEventListener("click", async () => {
    const idx = LANG_CYCLE.indexOf(getLangPref());
    const next = LANG_CYCLE[(idx + 1) % LANG_CYCLE.length];
    setLangPref(next);
    applyDomI18n();
    renderLangButton();
    renderAll();
    const currentName = next === "auto" ? t("lang.auto") : next === "en" ? "English" : "简体中文";
    try {
      const res = await setLanguage(next);
      if (res?.uiLanguage) syncLangFromDashboard(res.uiLanguage);
      applyDomI18n();
      renderLangButton();
      renderAll();
      showToast(t("lang.saved", { current: currentName }));
    } catch (err) {
      showToast(err?.message || t("lang.saveFailed"), "error");
    }
  });

  onLangChange(() => {
    applyDomI18n();
    renderLangButton();
    renderAll();
  });
  loadCachedLangPref().then(() => {
    applyDomI18n();
    renderLangButton();
  });

  $("refresh-btn").addEventListener("click", () => refreshAll(false));
  $("pending-callout").addEventListener("click", () => setActiveTab("approvals", true));

  if (IS_DESKTOP) {
    try {
      state.desktopBarCollapsed = localStorage.getItem("gemini_bridge_desktop_bar_collapsed") === "1";
    } catch {}

    const toggleDesktopBar = () => {
      state.desktopBarCollapsed = !state.desktopBarCollapsed;
      try {
        localStorage.setItem("gemini_bridge_desktop_bar_collapsed", state.desktopBarCollapsed ? "1" : "0");
      } catch {}
      renderDesktopBar();
    };
    $("desktop-bar-toggle")?.addEventListener("click", toggleDesktopBar);
    $("desktop-bar-toggle-label")?.addEventListener("click", toggleDesktopBar);

    let pinBusy = false;
    $("pin-toggle")?.addEventListener("click", async () => {
      if (pinBusy) return;
      pinBusy = true;
      const next = !state.alwaysOnTop;
      try {
        const res = await setAlwaysOnTop(next);
        if (res?.ok !== false) {
          state.alwaysOnTop = Boolean(res?.alwaysOnTop ?? next);
          renderDesktopBar();
          showToast(state.alwaysOnTop ? t("desktop.pinEnabled") : t("desktop.pinDisabled"));
        } else {
          state.alwaysOnTop = Boolean(res?.alwaysOnTop ?? state.alwaysOnTop);
          renderDesktopBar();
          showToast(res?.error || t("desktop.pinFailed"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.pinFailed"), "error");
      } finally {
        pinBusy = false;
      }
    });

    const selectMode = (mode) => {
      state.desktopForm.mode = mode;
      state.desktopFormDirty = true;
      renderDesktopBar();
    };
    $("desktop-mode-tunnel")?.addEventListener("click", () => selectMode("tunnel"));
    $("desktop-mode-serve")?.addEventListener("click", () => selectMode("serve"));

    $("desktop-compat-auth")?.addEventListener("change", (event) => {
      state.desktopForm.authMode = event.target.checked ? "secret-url" : "oauth";
      state.desktopFormDirty = true;
      renderDesktopBar();
    });

    for (const inputId of ["desktop-origin-input", "desktop-token-input", "desktop-port-input"]) {
      $(inputId)?.addEventListener("input", () => {
        state.desktopFormDirty = true;
        renderDesktopBar();
      });
    }

    $("desktop-service-start")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      const portText = ($("desktop-port-input")?.value ?? "").trim();
      if (portText) {
        const parsedPort = Number.parseInt(portText, 10);
        if (!Number.isFinite(parsedPort) || parsedPort < 1024 || parsedPort > 65535) {
          showToast(t("desktop.portRangeError"), "error");
          return;
        }
      }
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const cfg = readDesktopFormConfig();
        const isRunning = state.desktopInfo?.lifecycle === "running" || state.desktopInfo?.lifecycle === "starting";
        const res = isRunning ? await restartDesktopService(cfg) : await startDesktopService(cfg);
        if (res?.ok) {
          state.desktopFormDirty = false;
          showToast(isRunning ? t("desktop.restartingService") : t("desktop.startingServiceMode", { mode: cfg.mode }));
          await refreshAll(true);
        } else {
          showToast(res?.error || t("desktop.startServiceFailed"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.startServiceFailed"), "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    $("desktop-service-stop")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const res = await stopDesktopService();
        if (res?.ok) {
          showToast(t("desktop.serviceStopped"));
          await refreshAll(true);
        } else {
          showToast(res?.error || t("desktop.stopServiceFailed"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.stopServiceFailed"), "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    $("desktop-rotate-secret")?.addEventListener("click", async () => {
      if (state.desktopServiceBusy) return;
      if (
        typeof globalThis.confirm === "function" &&
        !globalThis.confirm(t("desktop.rotateConfirm"))
      ) {
        return;
      }
      state.desktopServiceBusy = true;
      renderDesktopBar();
      try {
        const res = await rotateSecretUrl();
        if (res?.ok) {
          showToast(res.message || t("desktop.rotateDone"));
          await refreshAll(true);
        } else {
          showToast(res?.error || t("desktop.rotateFailed"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.rotateFailed"), "error");
      } finally {
        state.desktopServiceBusy = false;
        renderDesktopBar();
      }
    });

    const copyEndpointUrl = async () => {
      const endpoint = $("desktop-endpoint")?.textContent?.trim();
      if (!endpoint || !endpoint.startsWith("http")) return;
      const res = await copyDesktopText(endpoint);
      if (res?.ok) {
        showToast(t("desktop.copiedUrlGuide"));
      } else {
        try {
          await navigator.clipboard.writeText(endpoint);
          showToast(t("desktop.copiedUrl"));
        } catch {
          showToast(t("desktop.copyFailed"), "error");
        }
      }
    };
    $("desktop-copy-endpoint")?.addEventListener("click", copyEndpointUrl);
    $("desktop-quick-copy")?.addEventListener("click", (event) => {
      event.stopPropagation();
      copyEndpointUrl();
    });

    $("desktop-pair-form")?.addEventListener("submit", async (event) => {
      event.preventDefault();
      const input = $("desktop-pair-input");
      const raw = input?.value?.trim() ?? "";
      if (!raw) {
        showToast(t("desktop.pairEmpty"), "error");
        return;
      }
      const btn = $("desktop-pair-submit");
      if (btn) btn.disabled = true;
      try {
        const res = await approveLink(raw);
        if (res?.ok) {
          if (input) input.value = "";
          showToast(res.message || t("desktop.pairApproved"));
          await refreshAll(true);
        } else {
          showToast(res?.error || t("desktop.pairInvalid"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.pairFailed"), "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("desktop-add-folder")?.addEventListener("click", async () => {
      const btn = $("desktop-add-folder");
      if (btn) btn.disabled = true;
      try {
        const res = await pickFolderAndAdd();
        if (res?.cancelled) return;
        if (res?.ok) {
          showToast(t("desktop.folderAdded", { target: res.projectId || res.path }));
          await refreshAll(true);
          setActiveTab("permissions");
        } else {
          showToast(res?.error || t("desktop.folderAddFailed"), "error");
        }
      } catch (err) {
        showToast(err?.message || t("desktop.folderAddFailed"), "error");
      } finally {
        if (btn) btn.disabled = false;
      }
    });

    $("desktop-open-skill")?.addEventListener("click", async () => {
      const res = await openSkillFolder();
      if (!res?.ok) {
        showToast(res?.error || t("desktop.openSkillFailed"), "error");
      }
    });

    $("desktop-stop-call")?.addEventListener("click", async () => {
      const callId = $("desktop-stop-call")?.dataset?.callId;
      if (!callId) return;
      try {
        await stopCall(callId);
        showToast(t("desktop.stopCallSent"));
        await refreshAll(false);
      } catch (err) {
        showToast(err?.message || t("desktop.stopCallFailed"), "error");
      }
    });

    globalThis.__geminiBridgeDesktopFocusApprovals = () => {
      state.approvalFilter = "pending";
      setActiveTab("approvals");
      refreshAll(false, true);
    };

    globalThis.__geminiBridgeDesktopSyncPin = (pinned) => {
      state.alwaysOnTop = Boolean(pinned);
      renderDesktopBar();
    };
  }

  for (const name of TABS) {
    const btn = $(`tab-${name}`);
    btn.addEventListener("click", () => setActiveTab(name));
    btn.addEventListener("keydown", (event) => {
      const idx = TABS.indexOf(name);
      if (event.key === "ArrowRight") {
        event.preventDefault();
        setActiveTab(TABS[(idx + 1) % TABS.length], true);
      } else if (event.key === "ArrowLeft") {
        event.preventDefault();
        setActiveTab(TABS[(idx - 1 + TABS.length) % TABS.length], true);
      } else if (event.key === "Home") {
        event.preventDefault();
        setActiveTab(TABS[0], true);
      } else if (event.key === "End") {
        event.preventDefault();
        setActiveTab(TABS[TABS.length - 1], true);
      }
    });
  }

  document.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    const tag = event.target?.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (event.key === "r" || event.key === "R") {
      event.preventDefault();
      refreshAll(false);
    }
  });
}

async function requestOptionalOriginPermission(origin) {
  const perms = (globalThis.browser ?? globalThis.chrome)?.permissions;
  if (!perms?.request) return true;
  const pattern = `${origin}/*`;
  try {
    if (globalThis.browser?.permissions?.request) {
      return Boolean(await perms.request({ origins: [pattern] }));
    }
    return await new Promise((resolve) => {
      try {
        perms.request({ origins: [pattern] }, (granted) => {
          if (globalThis.chrome?.runtime?.lastError) return resolve(false);
          resolve(Boolean(granted));
        });
      } catch {
        resolve(false);
      }
    });
  } catch {
    return false;
  }
}

async function setupRemoteBar() {
  const bar = $("remote-bar");
  if (!bar) return;
  if (!IS_EXTENSION) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;

  const localBtn = $("remote-mode-local");
  const remoteBtn = $("remote-mode-remote");
  const form = $("remote-config-form");
  const originInput = $("remote-origin-input");
  const tokenInput = $("remote-token-input");
  const tokenToggle = $("remote-token-toggle");
  const testBtn = $("remote-test-btn");
  const saveBtn = $("remote-save-btn");
  const statusEl = $("remote-status-msg");

  let selectedMode = "local";
  let tokenVisible = false;

  const setStatus = (msg, tone = "info") => {
    if (!statusEl) return;
    if (!msg) {
      statusEl.hidden = true;
      statusEl.textContent = "";
      return;
    }
    statusEl.hidden = false;
    statusEl.dataset.tone = tone;
    statusEl.textContent = msg;
  };

  const applyModeUi = (mode) => {
    selectedMode = mode === "remote" ? "remote" : "local";
    localBtn?.setAttribute("aria-checked", String(selectedMode === "local"));
    remoteBtn?.setAttribute("aria-checked", String(selectedMode === "remote"));
    if (form) form.hidden = selectedMode !== "remote";
  };

  const loadConfig = async () => {
    const cfg = await getRemoteConfig();
    applyModeUi(cfg.transportMode);
    if (originInput) originInput.value = cfg.remoteOrigin || "";
    if (tokenInput) tokenInput.value = cfg.remoteToken || "";
  };

  await loadConfig();

  localBtn?.addEventListener("click", async () => {
    applyModeUi("local");
    setStatus("");
    try {
      await setRemoteConfig({ transportMode: "local" });
      showToast(t("remote.saved"));
      await refreshAll(true);
    } catch (err) {
      showToast(err?.message || "保存失败", "error");
    }
  });

  remoteBtn?.addEventListener("click", () => {
    applyModeUi("remote");
    setStatus("");
  });

  tokenToggle?.addEventListener("click", () => {
    tokenVisible = !tokenVisible;
    if (tokenInput) tokenInput.type = tokenVisible ? "text" : "password";
    tokenToggle.textContent = tokenVisible ? t("remote.tokenHide") : t("remote.tokenShow");
  });

  testBtn?.addEventListener("click", async () => {
    setStatus("");
    let origin = "";
    try {
      origin = normalizeRemoteOrigin(originInput?.value ?? "");
      if (!origin) throw new Error("请输入远程服务器 HTTPS 地址。");
    } catch (err) {
      setStatus(err.message, "error");
      return;
    }
    const granted = await requestOptionalOriginPermission(origin);
    if (!granted) {
      setStatus(t("remote.permDenied"), "error");
      return;
    }
    testBtn.disabled = true;
    testBtn.textContent = t("remote.testing");
    try {
      const res = await testRemoteConnection({
        remoteOrigin: origin,
        remoteToken: tokenInput?.value ?? "",
      });
      if (originInput) originInput.value = res.origin;
      setStatus(t("remote.testOk", { ms: res.latencyMs, count: res.projectsCount }), "ok");
    } catch (err) {
      setStatus(err?.message || "连接失败", "error");
    } finally {
      testBtn.disabled = false;
      testBtn.textContent = t("remote.testBtn");
    }
  });

  form?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setStatus("");
    let origin = "";
    try {
      origin = normalizeRemoteOrigin(originInput?.value ?? "");
      if (!origin) throw new Error("请输入远程服务器 HTTPS 地址。");
    } catch (err) {
      setStatus(err.message, "error");
      return;
    }
    const token = String(tokenInput?.value ?? "").trim();
    if (!token) {
      setStatus("请输入远程监控 Token。", "error");
      return;
    }
    const granted = await requestOptionalOriginPermission(origin);
    if (!granted) {
      setStatus(t("remote.permDenied"), "error");
      return;
    }
    if (saveBtn) {
      saveBtn.disabled = true;
      saveBtn.textContent = t("remote.saving");
    }
    try {
      await setRemoteConfig({
        transportMode: "remote",
        remoteOrigin: origin,
        remoteToken: token,
      });
      if (originInput) originInput.value = origin;
      showToast(t("remote.saved"));
      setStatus("");
      await refreshAll(true);
    } catch (err) {
      setStatus(err?.message || "保存失败", "error");
    } finally {
      if (saveBtn) {
        saveBtn.disabled = false;
        saveBtn.textContent = t("remote.saveBtn");
      }
    }
  });

  onRemoteConfigChange((cfg) => {
    applyModeUi(cfg.transportMode);
    if (originInput && document.activeElement !== originInput) originInput.value = cfg.remoteOrigin || "";
    if (tokenInput && document.activeElement !== tokenInput) tokenInput.value = cfg.remoteToken || "";
    refreshAll(true, true);
  });
}

setupControls();
Promise.all([setupPreviewBar(), setupRemoteBar()]).then(() => {
  startCountdownTicker();
  startLiveSync();
  refreshAll(true);
});

// 前端侧栏通信适配层（兼容 Firefox moz-extension:、Chrome/Edge chrome-extension: 与独立桌面伴侣）
// - 真实扩展与桌面伴侣内严格只走 ./api.js 本机通信，绝不静默回退到演示假数据；
// - 仅普通网页本地预览（http/file）动态加载 ./mock_fixtures.js，正式扩展包无需打包假数据。

import * as realApi from "./api.js";

const PROTO = globalThis.location?.protocol ?? "";
export const IS_EXTENSION = PROTO === "moz-extension:" || PROTO === "chrome-extension:";
export const IS_DESKTOP = !IS_EXTENSION && realApi.isDesktopApp();
export const IS_LIVE = IS_EXTENSION || IS_DESKTOP;

let mockPromise = null;
let mockInstance = null;
let previewScenarios = [];

async function ensureMock() {
  if (mockInstance) return mockInstance;
  if (!mockPromise) {
    mockPromise = import("./mock_fixtures.js").then((mod) => {
      previewScenarios = mod.SCENARIOS ?? [];
      mockInstance = new mod.MockWorkbenchBackend("pending");
      return mockInstance;
    });
  }
  return mockPromise;
}

export async function getPreviewScenarios() {
  if (IS_LIVE) return [];
  await ensureMock();
  return previewScenarios;
}

export function getPreviewScenario() {
  return mockInstance ? mockInstance.scenarioId : "pending";
}

export async function setPreviewScenario(scenarioId) {
  if (IS_LIVE) return;
  const mock = await ensureMock();
  mock.setScenario(scenarioId);
}

function normalizeDashboard(raw) {
  return {
    service: raw?.service ?? { state: "offline" },
    registry: raw?.registry ?? "unavailable",
    capabilities: raw?.capabilities ?? {},
    projects: Array.isArray(raw?.projects) ? raw.projects : [],
    plugins: Array.isArray(raw?.plugins) ? raw.plugins : [],
    enforcement: raw?.enforcement === "active" ? "active" : "not_installed",
    connections: Array.isArray(raw?.connections) ? raw.connections : [],
    policies: Array.isArray(raw?.policies) ? raw.policies : [],
    pendingCount: Number.isFinite(raw?.pendingCount) ? raw.pendingCount : 0,
    activeCalls: Array.isArray(raw?.activeCalls) ? raw.activeCalls : [],
    lastToolCall: raw?.lastToolCall ?? null,
    ownerNotes: Array.isArray(raw?.ownerNotes) ? raw.ownerNotes : [],
    chatSessions: Array.isArray(raw?.chatSessions) ? raw.chatSessions : [],
    uiLanguage: raw?.uiLanguage && typeof raw.uiLanguage === "object" ? raw.uiLanguage : null,
    mode: raw?.mode ?? (IS_LIVE ? "local" : "preview"),
  };
}

export async function getDashboard() {
  if (!IS_LIVE) return normalizeDashboard(await (await ensureMock()).getDashboard());
  return normalizeDashboard(await realApi.getDashboard());
}

export async function revealPath(path, projectId = null) {
  if (!IS_EXTENSION) throw Object.assign(new Error("预览模式没有本机文件管理器。"), { code: "unavailable" });
  return realApi.revealPath(path, projectId);
}

export async function pickWorkspaceDirectory(initialPath = "") {
  if (!IS_LIVE) return (await ensureMock()).pickWorkspaceDirectory(initialPath);
  return realApi.pickWorkspaceDirectory(initialPath);
}

export async function addWorkspace(path, name = "", makeDefault = false) {
  if (!IS_LIVE) return (await ensureMock()).addWorkspace(path, name, makeDefault);
  return realApi.addWorkspace(path, name, makeDefault);
}

export async function removeWorkspace(projectId) {
  if (!IS_LIVE) return (await ensureMock()).removeWorkspace(projectId);
  return realApi.removeWorkspace(projectId);
}

export async function saveProjectPolicy(projectId, policy, revision) {
  if (!IS_LIVE) return (await ensureMock()).saveProjectPolicy(projectId, policy, revision);
  return realApi.saveProjectPolicy(projectId, policy, revision);
}

export async function listApprovals() {
  if (!IS_LIVE) return (await ensureMock()).listApprovals();
  const res = await realApi.listApprovals();
  return { items: Array.isArray(res?.items) ? res.items : [] };
}

export async function decideApproval(id, decision) {
  if (!IS_LIVE) return (await ensureMock()).decideApproval(id, decision);
  return realApi.decideApproval(id, decision);
}

export async function stopCall(id) {
  if (!IS_LIVE) return { ok: true };
  return realApi.stopCall(id);
}

export async function enqueueNote(text, mode = "note", cid = "*") {
  if (!IS_LIVE) return (await ensureMock()).enqueueNote(text, mode, cid);
  return realApi.enqueueNote(text, mode, cid);
}

export async function cancelNote(id) {
  if (!IS_LIVE) return (await ensureMock()).cancelNote(id);
  return realApi.cancelNote(id);
}

export async function setSessionMode(cid, path, mode) {
  if (!IS_LIVE) return (await ensureMock()).setSessionMode(cid, path, mode);
  return realApi.setSessionMode(cid, path, mode);
}

export async function setLanguage(lang) {
  if (!IS_LIVE) {
    return {
      uiLanguage: {
        pref: String(lang ?? "auto"),
        effective: lang === "en" ? "en" : lang === "zh-CN" ? "zh-CN" : "en",
        supported: ["en", "zh-CN"],
      },
    };
  }
  return realApi.setLanguage(lang);
}

export async function listActivity(cursor = null) {
  if (!IS_LIVE) return (await ensureMock()).listActivity(cursor);
  const res = await realApi.listActivity(cursor);
  return {
    items: Array.isArray(res?.items) ? res.items : [],
    nextCursor: res?.nextCursor ?? null,
  };
}

export async function getDesktopInfo() {
  if (!IS_DESKTOP) return null;
  return realApi.getDesktopInfo();
}

export async function approveLink(rawCode) {
  if (!IS_DESKTOP) return { ok: false, error: "仅独立桌面伴侣支持此操作" };
  return realApi.approveLink(rawCode);
}

export async function pickFolderAndAdd() {
  if (!IS_DESKTOP) return { ok: false, cancelled: true };
  return realApi.pickFolderAndAdd();
}

export async function copyDesktopText(text) {
  if (!IS_DESKTOP) return { ok: false };
  return realApi.copyDesktopText(text);
}

export async function setAlwaysOnTop(enabled) {
  if (!IS_DESKTOP) return { ok: false };
  return realApi.setAlwaysOnTop(enabled);
}

export async function openSkillFolder() {
  if (!IS_DESKTOP) return { ok: false };
  return realApi.openSkillFolder();
}

export async function startDesktopService(config) {
  if (!IS_DESKTOP) return { ok: false, error: "仅独立桌面伴侣支持此操作" };
  return realApi.startDesktopService(config);
}

export async function stopDesktopService() {
  if (!IS_DESKTOP) return { ok: false, error: "仅独立桌面伴侣支持此操作" };
  return realApi.stopDesktopService();
}

export async function restartDesktopService(config) {
  if (!IS_DESKTOP) return { ok: false, error: "仅独立桌面伴侣支持此操作" };
  return realApi.restartDesktopService(config);
}

export async function rotateSecretUrl() {
  if (!IS_DESKTOP) return { ok: false, error: "仅独立桌面伴侣支持此操作" };
  return realApi.rotateSecretUrl();
}

export async function getRemoteConfig() {
  if (!IS_EXTENSION) return { transportMode: "local", remoteOrigin: "", remoteToken: "" };
  return realApi.getRemoteConfig();
}

export async function setRemoteConfig(next) {
  if (!IS_EXTENSION) return { transportMode: "local", remoteOrigin: "", remoteToken: "" };
  return realApi.setRemoteConfig(next);
}

export function onRemoteConfigChange(listener) {
  if (!IS_EXTENSION) return () => {};
  return realApi.onRemoteConfigChange(listener);
}

export function normalizeRemoteOrigin(raw) {
  return realApi.normalizeRemoteOrigin(raw);
}

export async function testRemoteConnection(params) {
  if (!IS_EXTENSION) {
    throw Object.assign(new Error("仅浏览器扩展支持测试远程监控连接。"), { code: "unavailable" });
  }
  return realApi.testRemoteConnection(params);
}

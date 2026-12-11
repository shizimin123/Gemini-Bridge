// 跨浏览器 Native Messaging v1 + 独立桌面伴侣同进程桥接客户端
// 兼容 Firefox browser.*、Chrome / Edge / Brave chrome.* 以及 pywebview 桌面伴侣

export const HOST = "com.geminibridge.host";
export const REMOTE_CONFIG_KEY = "gemini_bridge_remote_config_v1";

const DEFAULT_REMOTE_CONFIG = Object.freeze({
  transportMode: "local",
  remoteOrigin: "",
  remoteToken: "",
});

function getExtStorageArea() {
  return (globalThis.browser ?? globalThis.chrome)?.storage?.local ?? null;
}

export function normalizeRemoteOrigin(raw) {
  const text = String(raw ?? "").trim();
  if (!text) return "";
  let parsed;
  try {
    parsed = new URL(text);
  } catch {
    throw Object.assign(new Error("请输入有效的 https:// 服务器地址。"), { code: "invalid_origin" });
  }
  if (parsed.protocol !== "https:") {
    throw Object.assign(new Error("远程监控仅支持 HTTPS 地址（https://...）。"), { code: "invalid_origin" });
  }
  return parsed.origin;
}

export function sanitizeRemoteConfig(raw) {
  const obj = raw && typeof raw === "object" ? raw : {};
  const transportMode = obj.transportMode === "remote" ? "remote" : "local";
  let remoteOrigin = "";
  try {
    remoteOrigin = normalizeRemoteOrigin(obj.remoteOrigin ?? "");
  } catch {
    remoteOrigin = "";
  }
  const remoteToken = String(obj.remoteToken ?? "").trim();
  return { transportMode, remoteOrigin, remoteToken };
}

export async function getRemoteConfig() {
  if (isDesktopApp()) return { ...DEFAULT_REMOTE_CONFIG };
  const area = getExtStorageArea();
  if (!area) return { ...DEFAULT_REMOTE_CONFIG };
  try {
    if (globalThis.browser?.storage?.local?.get) {
      const res = await area.get(REMOTE_CONFIG_KEY);
      return sanitizeRemoteConfig(res?.[REMOTE_CONFIG_KEY]);
    }
    return await new Promise((resolve) => {
      try {
        area.get([REMOTE_CONFIG_KEY], (res) => {
          if (globalThis.chrome?.runtime?.lastError) return resolve({ ...DEFAULT_REMOTE_CONFIG });
          resolve(sanitizeRemoteConfig(res?.[REMOTE_CONFIG_KEY]));
        });
      } catch {
        resolve({ ...DEFAULT_REMOTE_CONFIG });
      }
    });
  } catch {
    return { ...DEFAULT_REMOTE_CONFIG };
  }
}

export async function setRemoteConfig(next) {
  const area = getExtStorageArea();
  const prev = await getRemoteConfig();
  const merged = {
    transportMode: next?.transportMode === "remote" ? "remote" : "local",
    remoteOrigin:
      next && Object.prototype.hasOwnProperty.call(next, "remoteOrigin")
        ? normalizeRemoteOrigin(next.remoteOrigin)
        : prev.remoteOrigin,
    remoteToken:
      next && Object.prototype.hasOwnProperty.call(next, "remoteToken")
        ? String(next.remoteToken ?? "").trim()
        : prev.remoteToken,
  };
  if (!area) return merged;
  const payload = { [REMOTE_CONFIG_KEY]: merged };
  if (globalThis.browser?.storage?.local?.set) {
    await area.set(payload);
    return merged;
  }
  await new Promise((resolve, reject) => {
    try {
      area.set(payload, () => {
        const lastErr = globalThis.chrome?.runtime?.lastError;
        if (lastErr) reject(new Error(lastErr.message));
        else resolve();
      });
    } catch (err) {
      reject(err);
    }
  });
  return merged;
}

export function onRemoteConfigChange(listener) {
  const onChanged = (globalThis.browser ?? globalThis.chrome)?.storage?.onChanged;
  if (!onChanged?.addListener) return () => {};
  const handler = (changes, areaName) => {
    if (areaName !== "local" || !Object.prototype.hasOwnProperty.call(changes, REMOTE_CONFIG_KEY)) return;
    listener(sanitizeRemoteConfig(changes[REMOTE_CONFIG_KEY]?.newValue));
  };
  onChanged.addListener(handler);
  return () => {
    try {
      onChanged.removeListener(handler);
    } catch {}
  };
}

async function fetchMonitorJson(origin, token, path, { method = "GET" } = {}) {
  const url = `${origin}${path}`;
  let resp;
  try {
    resp = await fetch(url, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: "application/json",
      },
      cache: "no-store",
      credentials: "omit",
    });
  } catch (err) {
    throw Object.assign(
      new Error("无法连接远程监控服务器，请检查网络、HTTPS 证书或是否已授予域名访问权限。"),
      { code: "remote_unreachable", cause: err }
    );
  }
  let body = null;
  try {
    body = await resp.json();
  } catch {
    body = null;
  }
  if (resp.status === 401 || resp.status === 403 || (resp.status === 404 && body?.v !== 1)) {
    throw Object.assign(
      new Error("远程监控未启用或 Token 无效，请检查服务端 --enable-monitor 与监控 Token。"),
      { code: "remote_auth_failed" }
    );
  }
  if (!resp.ok || body?.v !== 1 || body?.ok !== true) {
    throw Object.assign(
      new Error(body?.error?.message || `远程监控请求失败（HTTP ${resp.status}）`),
      { code: body?.error?.code || "remote_error" }
    );
  }
  return body.data;
}

export async function testRemoteConnection({ remoteOrigin, remoteToken }) {
  const origin = normalizeRemoteOrigin(remoteOrigin);
  const token = String(remoteToken ?? "").trim();
  if (!origin) {
    throw Object.assign(new Error("请输入远程服务器 HTTPS 地址。"), { code: "remote_not_configured" });
  }
  if (!token) {
    throw Object.assign(new Error("请输入远程监控 Token。"), { code: "remote_not_configured" });
  }
  const t0 = Date.now();
  const data = await fetchMonitorJson(origin, token, "/monitor/dashboard");
  return {
    ok: true,
    latencyMs: Math.max(0, Date.now() - t0),
    origin,
    version: data?.service?.version || "",
    projectsCount: Array.isArray(data?.projects) ? data.projects.length : 0,
  };
}

async function requestRemote(cfg, op, fields = {}) {
  if (op === "prefs.setLanguage") {
    const pref = String(fields?.lang ?? "auto");
    const effective = pref === "en" ? "en" : pref === "zh-CN" ? "zh-CN" : "zh-CN";
    return { uiLanguage: { pref, effective, supported: ["en", "zh-CN"] } };
  }
  if (!cfg.remoteOrigin || !cfg.remoteToken) {
    throw Object.assign(
      new Error("尚未配置远程监控地址或 Token，请点击扩展图标在侧边栏中填写。"),
      { code: "remote_not_configured" }
    );
  }
  if (op === "dashboard.get") {
    return fetchMonitorJson(cfg.remoteOrigin, cfg.remoteToken, "/monitor/dashboard");
  }
  if (op === "activity.list") {
    const q = fields?.cursor ? `?cursor=${encodeURIComponent(String(fields.cursor))}` : "";
    return fetchMonitorJson(cfg.remoteOrigin, cfg.remoteToken, `/monitor/activity${q}`);
  }
  if (op === "approvals.list") {
    const q = fields?.cursor ? `?cursor=${encodeURIComponent(String(fields.cursor))}` : "";
    return fetchMonitorJson(cfg.remoteOrigin, cfg.remoteToken, `/monitor/approvals${q}`);
  }
  if (op === "calls.stop") {
    const id = String(fields?.id ?? "").trim();
    if (!/^[0-9a-f]{32}$/.test(id)) {
      throw Object.assign(new Error("无效的调用 ID。"), { code: "invalid_request" });
    }
    return fetchMonitorJson(cfg.remoteOrigin, cfg.remoteToken, `/monitor/calls/${id}/stop`, { method: "POST" });
  }
  throw Object.assign(new Error("远程监控模式下已禁用此操作。"), { code: "remote_disabled" });
}

export function isDesktopApp() {
  try {
    const proto = globalThis.location?.protocol ?? "";
    if (proto === "moz-extension:" || proto === "chrome-extension:") return false;
    if (globalThis.__GEMINI_BRIDGE_DESKTOP__ === true) return true;
    if (typeof globalThis.pywebview?.api?.dispatch === "function") return true;
    const search = globalThis.location?.search ?? "";
    return new URLSearchParams(search).get("desktop") === "1";
  } catch {
    return false;
  }
}

function waitForDesktopApi(timeoutMs = 5000) {
  if (typeof globalThis.pywebview?.api?.dispatch === "function") {
    return Promise.resolve(globalThis.pywebview.api);
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (ok, val) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      globalThis.removeEventListener?.("pywebviewready", onReady);
      if (ok) resolve(val);
      else reject(val);
    };
    const onReady = () => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      }
    };
    const timer = setTimeout(() => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      } else {
        finish(
          false,
          Object.assign(new Error("桌面伴侣桥接尚未就绪，请稍后刷新重试。"), {
            code: "desktop_not_ready",
          })
        );
      }
    }, timeoutMs);
    globalThis.addEventListener?.("pywebviewready", onReady, { once: true });
  });
}

function classifyNativeError(rawMessage) {
  const text = String(rawMessage ?? "");
  const lower = text.toLowerCase();
  if (
    lower.includes("specified native messaging host not found") ||
    lower.includes("no such native application") ||
    lower.includes("native host has exited") ||
    lower.includes("access to the specified native messaging host is forbidden")
  ) {
    return {
      code: "host_not_installed",
      message: "未检测到本机 Gemini Bridge 通信助手（请先运行安装脚本并注册当前浏览器）。",
    };
  }
  return {
    code: "native_disconnected",
    message: text || "无法连接到本机 Gemini Bridge 助手。",
  };
}

async function sendNativeRaw(host, payload) {
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    return api.dispatch(payload);
  }
  if (globalThis.browser?.runtime?.sendNativeMessage) {
    return globalThis.browser.runtime.sendNativeMessage(host, payload).catch((err) => {
      const info = classifyNativeError(err?.message ?? err);
      throw Object.assign(new Error(info.message), { code: info.code });
    });
  }
  if (globalThis.chrome?.runtime?.sendNativeMessage) {
    return new Promise((resolve, reject) => {
      try {
        globalThis.chrome.runtime.sendNativeMessage(host, payload, (reply) => {
          const lastErr = globalThis.chrome.runtime.lastError;
          if (lastErr) {
            const info = classifyNativeError(lastErr.message);
            reject(Object.assign(new Error(info.message), { code: info.code }));
            return;
          }
          resolve(reply);
        });
      } catch (err) {
        const info = classifyNativeError(err?.message ?? err);
        reject(Object.assign(new Error(info.message), { code: info.code }));
      }
    });
  }
  return Promise.reject(
    Object.assign(new Error("当前浏览器环境未提供本机通信接口（nativeMessaging）。"), {
      code: "unavailable",
    })
  );
}

async function request(op, fields = {}) {
  if (!isDesktopApp()) {
    const remoteCfg = await getRemoteConfig();
    if (remoteCfg.transportMode === "remote") {
      return requestRemote(remoteCfg, op, fields);
    }
  }
  const reply = await sendNativeRaw(HOST, { v: 1, op, ...fields });
  if (reply?.v !== 1 || reply.ok !== true) {
    throw Object.assign(new Error(reply?.error?.message ?? "本机消息协议不匹配"), {
      code: reply?.error?.code ?? "protocol",
    });
  }
  return reply.data;
}

export const getDashboard = () => request("dashboard.get");

export const saveProjectPolicy = (projectId, policy, revision) =>
  request("policy.save", { projectId, policy, revision });

export async function listApprovals() {
  const items = [];
  let cursor = null;
  do {
    const page = await request("approvals.list", cursor ? { cursor } : {});
    items.push(...(page?.items ?? []));
    cursor = page?.nextCursor ?? null;
  } while (cursor);
  return { items };
}

export const decideApproval = (id, decision) => request("approvals.decide", { id, decision });

export const listActivity = (cursor = null) => request("activity.list", { cursor });

export const revealPath = (path, projectId = null) => request("path.reveal", { path, projectId });

export const resolveFileCard = (fileRef, chatPath) =>
  request("fileCards.resolve", { fileRef, chatPath });

export const revealFileCard = (fileRef, chatPath) =>
  request("fileCards.reveal", { fileRef, chatPath });

export const pickWorkspaceDirectory = (initialPath = "") =>
  request("projects.pick", initialPath ? { initialPath } : {});

export const addWorkspace = (path, name = "", makeDefault = false) =>
  request("projects.add", { path, name, makeDefault });

export async function removeWorkspace(projectId) {
  const pid = String(projectId ?? "").trim();
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    if (typeof api.remove_project === "function") {
      const reply = await api.remove_project(pid);
      if (!reply?.ok) {
        throw Object.assign(new Error(reply?.error || "移除工作区失败。"), {
          code: reply?.code || "remove_failed",
        });
      }
      return reply;
    }
  }
  return request("projects.remove", { projectId: pid });
}

export const stopCall = (id) => request("calls.stop", { id });

export const enqueueNote = (text, mode = "note", cid = "*", options = {}) =>
  request("notes.enqueue", {
    text,
    mode,
    cid,
    ...(options?.sessionPath ? { sessionPath: options.sessionPath } : {}),
    ...(options?.scope ? { scope: options.scope } : {}),
    ...(options?.from ? { from: options.from } : {}),
  });

export const cancelNote = (id) => request("notes.cancel", { id });

export const chatTicket = (cid, path, draftToken, lookupOnly = false) =>
  request("session.ticket", { cid, path, lookupOnly, ...(draftToken ? { draftToken } : {}) });

export const setSessionMode = (cid, path, mode) =>
  request("session.mode", { cid, path, mode });

export const setLanguage = (lang) =>
  request("prefs.setLanguage", { lang: String(lang ?? "auto") });

// 以下为独立桌面伴侣专属桥接调用（浏览器扩展环境不使用）
export async function getDesktopInfo() {
  const api = await waitForDesktopApi();
  return api.get_desktop_info();
}

export async function approveLink(rawCode) {
  const api = await waitForDesktopApi();
  return api.approve_link(String(rawCode ?? ""));
}

export async function pickFolderAndAdd() {
  const api = await waitForDesktopApi();
  return api.pick_folder_and_add();
}

export async function copyDesktopText(text) {
  const api = await waitForDesktopApi();
  return api.copy_text(String(text ?? ""));
}

export async function setAlwaysOnTop(enabled) {
  const api = await waitForDesktopApi();
  return api.set_always_on_top(Boolean(enabled));
}

export async function openSkillFolder() {
  const api = await waitForDesktopApi();
  return api.open_skill_folder();
}

export async function startDesktopService(config) {
  const api = await waitForDesktopApi();
  return api.start_service(config ?? null);
}

export async function stopDesktopService() {
  const api = await waitForDesktopApi();
  return api.stop_service();
}

export async function restartDesktopService(config) {
  const api = await waitForDesktopApi();
  return api.restart_service(config ?? null);
}

export async function rotateSecretUrl() {
  const api = await waitForDesktopApi();
  return api.rotate_secret_url();
}

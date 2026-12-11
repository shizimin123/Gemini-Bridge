// 跨浏览器 MV3 内容脚本入口：在 https://gemini.google.com/* 下按模块加载隔离的 Shadow DOM 控制台

(async () => {
  if (globalThis.__GEMINI_BRIDGE_OVERLAY_BOOTED__) return;
  globalThis.__GEMINI_BRIDGE_OVERLAY_BOOTED__ = true;

  const ext = globalThis.browser ?? globalThis.chrome;
  if (!ext?.runtime?.getURL) return;

  const CHANNEL = "gemini-bridge-v1";

  function sendRuntimeMessage(payload) {
    if (globalThis.browser?.runtime?.sendMessage) {
      return globalThis.browser.runtime.sendMessage(payload);
    }
    return new Promise((resolve, reject) => {
      try {
        globalThis.chrome.runtime.sendMessage(payload, (reply) => {
          const lastErr = globalThis.chrome.runtime.lastError;
          if (lastErr) {
            reject(Object.assign(new Error(lastErr.message || "扩展后台通信失败"), { code: "transport" }));
            return;
          }
          resolve(reply);
        });
      } catch (err) {
        reject(err);
      }
    });
  }

  async function sendOp(op, fields = {}) {
    const reply = await sendRuntimeMessage({ channel: CHANNEL, op, ...fields });
    if (!reply?.ok) {
      throw Object.assign(new Error(reply?.error?.message ?? "本机通信失败"), {
        code: reply?.error?.code ?? "transport",
      });
    }
    return reply.data;
  }

  // v0.1.4 一次性切至 v2 存储键，确保升级后所有用户（含旧版已开启用户）默认关闭自动跳过并重新知晓风险；
  // 用户再次手动开启后将持久保存至 v2 键，后续重启浏览器/服务均不会再次重置。
  const SKIP_KEY = "gemini_bridge_skip_web_consent_v2";
  const CONNECTOR_NAME_KEY = "gemini_bridge_connector_name";
  const DISMISSED_UPDATE_KEY = "gemini_bridge_dismissed_update_v1";
  const REMOTE_CONFIG_KEY = "gemini_bridge_remote_config_v1";

  function storageGetRaw(key, fallback) {
    const area = ext?.storage?.local;
    if (!area) return Promise.resolve(fallback);
    if (globalThis.browser?.storage?.local?.get) {
      return area.get(key).then((res) => (res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback)).catch(() => fallback);
    }
    return new Promise((resolve) => {
      try {
        area.get([key], (res) => {
          if (globalThis.chrome?.runtime?.lastError) return resolve(fallback);
          resolve(res && Object.prototype.hasOwnProperty.call(res, key) ? res[key] : fallback);
        });
      } catch {
        resolve(fallback);
      }
    });
  }

  function storageSetRaw(key, value) {
    const area = ext?.storage?.local;
    if (!area) return Promise.resolve();
    const payload = { [key]: value };
    if (globalThis.browser?.storage?.local?.set) {
      return area.set(payload).catch(() => {});
    }
    return new Promise((resolve) => {
      try {
        area.set(payload, () => resolve());
      } catch {
        resolve();
      }
    });
  }

  function storageOnChangeRaw(key, listener) {
    const onChanged = ext?.storage?.onChanged;
    if (!onChanged?.addListener) return () => {};
    const handler = (changes, areaName) => {
      if (areaName !== "local" || !Object.prototype.hasOwnProperty.call(changes, key)) return;
      listener(changes[key]?.newValue);
    };
    onChanged.addListener(handler);
    return () => {
      try {
        onChanged.removeListener(handler);
      } catch {}
    };
  }

  const transport = {
    mode: "extension",
    extensionId: ext.runtime.id || "",
    extensionVersion: ext.runtime.getManifest?.()?.version || "",
    browserKind: globalThis.location?.protocol === "https:" && !globalThis.browser ? "chromium" : "firefox",
    iconUrl: ext.runtime.getURL("icons/icon.svg"),
    defaultConnectorName: "Gemini Bridge",
    revealPath: async (path, projectId = null) => {
      if (!navigator.userActivation?.isActive) {
        throw Object.assign(new Error("请点击路径旁的打开位置按钮。"), { code: "invalid_request" });
      }
      return sendOp("path.reveal", { path, projectId });
    },
    resolveFileCard: (fileRef, chatPath) => sendOp("fileCards.resolve", { fileRef, chatPath }),
    revealFileCard: async (fileRef, chatPath) => {
      if (!navigator.userActivation?.isActive) {
        throw Object.assign(new Error("请点击文件卡片上的打开位置按钮。"), { code: "invalid_request" });
      }
      return sendOp("fileCards.reveal", { fileRef, chatPath });
    },
    pickWorkspaceDirectory: async (initialPath = "") => {
      if (!navigator.userActivation?.isActive) {
        throw Object.assign(new Error("请点击浏览按钮选择本机文件夹。"), { code: "invalid_request" });
      }
      return sendOp("projects.pick", initialPath ? { initialPath } : {});
    },
    addWorkspace: (path, name = "", makeDefault = false) => sendOp("projects.add", { path, name, makeDefault }),
    removeWorkspace: (projectId) => sendOp("projects.remove", { projectId }),
    getDashboard: () => sendOp("dashboard.get"),
    saveProjectPolicy: (projectId, policy, revision) =>
      sendOp("policy.save", { projectId, policy, revision }),
    listApprovals: () => sendOp("approvals.list"),
    decideApproval: (id, decision) => sendOp("approvals.decide", { id, decision }),
    listActivity: (cursor = null) => sendOp("activity.list", { cursor }),
    stopCall: (id) => sendOp("calls.stop", { id }),
    enqueueNote: (text, mode = "note", cid = "*", options = {}) =>
      sendOp("notes.enqueue", {
        text,
        mode,
        cid,
        ...(options?.sessionPath ? { sessionPath: options.sessionPath } : {}),
        ...(options?.scope ? { scope: options.scope } : {}),
        ...(options?.from ? { from: options.from } : {}),
      }),
    cancelNote: (id) => sendOp("notes.cancel", { id }),
    chatTicket: (cid, path, draftToken, lookupOnly = false) =>
      sendOp("session.ticket", { cid, path, lookupOnly, ...(draftToken ? {draftToken} : {}) }),
    setSessionMode: (cid, path, mode) => sendOp("session.mode", { cid, path, mode }),
    checkUpdate: (force = false) => sendOp("update.check", { force: Boolean(force) }),
    getDismissedUpdateVersion: () => storageGetRaw(DISMISSED_UPDATE_KEY, "").then((v) => String(v ?? "").trim()),
    setDismissedUpdateVersion: (value) => storageSetRaw(DISMISSED_UPDATE_KEY, String(value ?? "").trim()),
    openSidebar: () => sendOp("sidebar.open").catch(() => ({ opened: false })),
    setLanguage: (lang) => sendOp("prefs.setLanguage", { lang }),
    getSkipWebConsent: () => storageGetRaw(SKIP_KEY, false).then(Boolean),
    setSkipWebConsent: (value) => storageSetRaw(SKIP_KEY, Boolean(value)),
    onSkipWebConsentChange: (listener) => storageOnChangeRaw(SKIP_KEY, (v) => listener(Boolean(v))),
    getConnectorName: () => storageGetRaw(CONNECTOR_NAME_KEY, "").then((v) => String(v ?? "").trim()),
    setConnectorName: (value) => storageSetRaw(CONNECTOR_NAME_KEY, String(value ?? "").trim()),
    onConnectorNameChange: (listener) => storageOnChangeRaw(CONNECTOR_NAME_KEY, (v) => listener(String(v ?? "").trim())),
    getRemoteStatus: () => sendOp("remote.status"),
    onRemoteConfigChange: (listener) =>
      storageOnChangeRaw(REMOTE_CONFIG_KEY, (val) => {
        const obj = val && typeof val === "object" ? val : {};
        listener({
          transportMode: obj.transportMode === "remote" ? "remote" : "local",
          remoteOrigin: String(obj.remoteOrigin ?? ""),
        });
      }),
  };

  try {
    const mod = await (globalThis.browser?.runtime?.getURL
      ? import(browser.runtime.getURL("bridge_overlay.js"))
      : import(chrome.runtime.getURL("bridge_overlay.js")));
    mod.mountGeminiBridgeOverlay({ transport });
  } catch (err) {
    console.error("[Gemini Bridge] 挂载页内控制台失败：", err);
  }
})();

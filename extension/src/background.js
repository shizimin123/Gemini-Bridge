// 跨浏览器 MV3 后台代理（Firefox background.scripts 与 Chrome/Edge service_worker 通用）
// 安全边界：严格校验消息来自本扩展在 https://gemini.google.com 顶层帧内的内容脚本，仅白名单转发 v1 控制面操作。

import {
  addWorkspace,
  cancelNote,
  chatTicket,
  getRemoteConfig,
  pickWorkspaceDirectory,
  removeWorkspace,
  resolveFileCard,
  revealFileCard,
  revealPath,
  decideApproval,
  enqueueNote,
  getDashboard,
  listActivity,
  listApprovals,
  saveProjectPolicy,
  setLanguage,
  setSessionMode,
  stopCall,
} from "./api.js";

const ext = globalThis.browser ?? globalThis.chrome;
const CHANNEL = "gemini-bridge-v1";
const ALLOWED_ORIGIN = "https://gemini.google.com";
const REPO_SLUG = "Sword-New-New/Gemini-Bridge";
const REPO_URL = `https://github.com/${REPO_SLUG}`;
const RELEASES_URL = `${REPO_URL}/releases/latest`;
const LATEST_RELEASE_API = `https://api.github.com/repos/${REPO_SLUG}/releases/latest`;
const UPDATE_CACHE_KEY = "gemini_bridge_update_cache_v1";
const UPDATE_CACHE_TTL_MS = 6 * 60 * 60 * 1000;

function parseSemver(raw) {
  const cleaned = String(raw ?? "").trim().replace(/^v/i, "");
  const m = cleaned.match(/^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?/);
  if (!m) return null;
  return {
    major: Number(m[1] || 0),
    minor: Number(m[2] || 0),
    patch: Number(m[3] || 0),
    pre: m[4] || "",
  };
}

function compareSemver(a, b) {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  if (!pa || !pb) return 0;
  for (const key of ["major", "minor", "patch"]) {
    if (pa[key] !== pb[key]) return pa[key] > pb[key] ? 1 : -1;
  }
  if (!pa.pre && !pb.pre) return 0;
  if (!pa.pre) return 1;
  if (!pb.pre) return -1;
  return pa.pre === pb.pre ? 0 : pa.pre > pb.pre ? 1 : -1;
}

function extractReleaseSummary(body, fallbackName = "") {
  const lines = String(body ?? "").split(/\r?\n/);
  for (const rawLine of lines) {
    const line = rawLine
      .replace(/^#+\s*/, "")
      .replace(/^[-*]\s+/, "")
      .replace(/\[([^\]]+)\]\([^)]+\)/g, "$1")
      .replace(/[`*_]/g, "")
      .trim();
    if (line.length >= 4) return line.slice(0, 120);
  }
  return String(fallbackName ?? "").trim().slice(0, 120);
}

function readLocalCache(key) {
  const area = ext?.storage?.local;
  if (!area) return Promise.resolve(null);
  if (globalThis.browser?.storage?.local?.get) {
    return area.get(key).then((res) => res?.[key] ?? null).catch(() => null);
  }
  return new Promise((resolve) => {
    try {
      area.get([key], (res) => {
        if (globalThis.chrome?.runtime?.lastError) return resolve(null);
        resolve(res?.[key] ?? null);
      });
    } catch {
      resolve(null);
    }
  });
}

function writeLocalCache(key, value) {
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

async function checkRepoUpdate({ force = false } = {}) {
  const currentVersion = String(ext?.runtime?.getManifest?.()?.version ?? "0.0.0").trim();
  const now = Date.now();
  const cached = await readLocalCache(UPDATE_CACHE_KEY);
  if (
    !force &&
    cached &&
    typeof cached === "object" &&
    cached.currentVersion === currentVersion &&
    Number.isFinite(cached.checkedAt) &&
    now - cached.checkedAt < UPDATE_CACHE_TTL_MS
  ) {
    return { ...cached, cached: true };
  }

  try {
    const resp = await fetch(LATEST_RELEASE_API, {
      headers: { Accept: "application/vnd.github+json" },
      cache: "no-store",
    });
    if (!resp.ok) {
      throw new Error(resp.status === 403 ? "GitHub API 访问受限，请稍后再试" : `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    if (data?.draft || data?.prerelease) {
      const payload = {
        ok: true,
        currentVersion,
        latestVersion: currentVersion,
        hasUpdate: false,
        repoUrl: REPO_URL,
        releaseUrl: RELEASES_URL,
        releaseName: "",
        summary: "",
        publishedAt: "",
        checkedAt: now,
        cached: false,
      };
      await writeLocalCache(UPDATE_CACHE_KEY, payload);
      return payload;
    }
    const latestTag = String(data?.tag_name ?? "").trim();
    const latestVersion = latestTag.replace(/^v/i, "") || currentVersion;
    const hasUpdate = Boolean(latestTag && compareSemver(latestVersion, currentVersion) > 0);
    const releaseUrl =
      typeof data?.html_url === "string" && data.html_url.startsWith("https://github.com/")
        ? data.html_url
        : RELEASES_URL;
    const payload = {
      ok: true,
      currentVersion,
      latestVersion,
      latestTag: latestTag || `v${latestVersion}`,
      hasUpdate,
      repoUrl: REPO_URL,
      releaseUrl,
      releaseName: String(data?.name ?? "").trim(),
      summary: extractReleaseSummary(data?.body, data?.name),
      publishedAt: String(data?.published_at ?? "").trim(),
      checkedAt: now,
      cached: false,
    };
    await writeLocalCache(UPDATE_CACHE_KEY, payload);
    return payload;
  } catch (err) {
    return {
      ok: false,
      currentVersion,
      latestVersion: cached?.latestVersion ?? "",
      latestTag: cached?.latestTag ?? "",
      hasUpdate: Boolean(
        cached?.latestVersion && compareSemver(cached.latestVersion, currentVersion) > 0
      ),
      repoUrl: REPO_URL,
      releaseUrl: cached?.releaseUrl || RELEASES_URL,
      releaseName: cached?.releaseName ?? "",
      summary: cached?.summary ?? "",
      publishedAt: cached?.publishedAt ?? "",
      checkedAt: cached?.checkedAt ?? 0,
      error: err?.message || "无法连接 GitHub 检查更新",
      cached: false,
    };
  }
}

// Chrome / Edge：点击工具栏扩展图标时直接打开侧栏面板
try {
  ext?.sidePanel?.setPanelBehavior?.({ openPanelOnActionClick: true })?.catch?.(() => {});
} catch {}

function isAllowedSender(sender) {
  if (!sender || sender.id !== ext?.runtime?.id) return false;
  if (sender.frameId !== 0) return false;
  if (typeof sender.url !== "string") return false;
  try {
    return new URL(sender.url).origin === ALLOWED_ORIGIN;
  } catch {
    return false;
  }
}

async function handleOperation(message, sender) {
  const op = message?.op;
  switch (op) {
    case "dashboard.get":
      return getDashboard();
    case "path.reveal":
      return revealPath(message.path, message.projectId);
    case "fileCards.resolve":
      return resolveFileCard(message.fileRef, message.chatPath);
    case "fileCards.reveal":
      return revealFileCard(message.fileRef, message.chatPath);
    case "projects.pick":
      return pickWorkspaceDirectory(message.initialPath ?? "");
    case "projects.add":
      return addWorkspace(message.path, message.name, message.makeDefault);
    case "projects.remove":
      return removeWorkspace(message.projectId);
    case "policy.save":
      return saveProjectPolicy(message.projectId, message.policy, message.revision);
    case "approvals.list":
      return listApprovals();
    case "approvals.decide":
      return decideApproval(message.id, message.decision);
    case "activity.list":
      return listActivity(message.cursor ?? null);
    case "calls.stop":
      return stopCall(message.id);
    case "notes.enqueue":
      return enqueueNote(message.text, message.mode ?? "note", message.cid ?? "*", {
        sessionPath: message.sessionPath,
        scope: message.scope,
        from: message.from,
      });
    case "notes.cancel":
      return cancelNote(message.id);
    case "session.ticket":
      return chatTicket(message.cid, message.path, message.draftToken, message.lookupOnly);
    case "session.mode":
      return setSessionMode(message.cid, message.path, message.mode);
    case "prefs.setLanguage":
      return setLanguage(message.lang);
    case "remote.status": {
      const cfg = await getRemoteConfig();
      return {
        transportMode: cfg.transportMode,
        remoteOrigin: cfg.remoteOrigin,
        configured: Boolean(cfg.remoteOrigin && cfg.remoteToken),
      };
    }
    case "update.check":
      return checkRepoUpdate({ force: Boolean(message.force) });
    case "sidebar.open":
      if (ext?.sidebarAction?.open) {
        await ext.sidebarAction.open();
        return { opened: true };
      }
      if (ext?.sidePanel?.open && sender?.tab?.windowId !== undefined) {
        await ext.sidePanel.open({ windowId: sender.tab.windowId });
        return { opened: true };
      }
      return { opened: false };
    default:
      throw Object.assign(new Error(`未知操作：${String(op)}`), { code: "unsupported" });
  }
}

ext?.runtime?.onMessage?.addListener((message, sender, sendResponse) => {
  if (!message || message.channel !== CHANNEL) return false;
  if (!isAllowedSender(sender)) {
    sendResponse({
      ok: false,
      error: { code: "forbidden_origin", message: "仅允许在 Gemini 网页上下文调用 Gemini Bridge。" },
    });
    return false;
  }

  handleOperation(message, sender)
    .then((data) => sendResponse({ ok: true, data }))
    .catch((err) =>
      sendResponse({
        ok: false,
        error: {
          code: err?.code ?? "unknown",
          message: err?.message ?? String(err),
        },
      })
    );
  return true;
});

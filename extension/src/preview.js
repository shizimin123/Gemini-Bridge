// 本地预览页控制逻辑（独立外置模块，正式扩展包不打包本文件）

import { mountGeminiBridgeOverlay } from "./bridge_overlay.js";
import { MockWorkbenchBackend, SCENARIOS } from "./mock_fixtures.js";

const mock = new MockWorkbenchBackend("pending");

const transport = {
  mode: "preview",
  browserKind: "chromium",
  extensionId: "",
  iconUrl: "icons/icon.svg",
  getDashboard: (options = null) => mock.getDashboard(options),
  saveProjectPolicy: (projectId, policy, revision) =>
    mock.saveProjectPolicy(projectId, policy, revision),
  listApprovals: () => mock.listApprovals(),
  decideApproval: (id, decision) => mock.decideApproval(id, decision),
  listActivity: (cursor = null) => mock.listActivity(cursor),
  pickWorkspaceDirectory: (initialPath = "") => mock.pickWorkspaceDirectory(initialPath),
  addWorkspace: (path, name = "", makeDefault = false) => mock.addWorkspace(path, name, makeDefault),
  removeWorkspace: (projectId) => mock.removeWorkspace(projectId),
  stopCall: () => Promise.resolve({ ok: true }),
  revealPath: (path, projectId = null) => mock.revealPath(path, projectId),
  resolveFileCard: (fileRef) =>
    Promise.resolve({
      path: `/workspace/acme-web/${String(fileRef ?? "").replace(/^\/+/, "")}`,
      kind: "file",
    }),
  revealFileCard: (fileRef) => mock.revealPath(String(fileRef ?? ""), "acme-web"),
  enqueueNote: (text, mode = "note", cid = "*", options = {}) => mock.enqueueNote(text, mode, cid, options),
  cancelNote: (id) => mock.cancelNote(id),
  chatTicket: (cid, path, draftToken, lookupOnly = false, promoteOnly = false) =>
    Promise.resolve({
      sessionToken: promoteOnly ? null : draftToken || "preview-token-0001",
      ...(promoteOnly ? { promoted: false } : {}),
      cid,
      path,
      lookupOnly: Boolean(lookupOnly),
    }),
  setSessionMode: (cid, path, mode) => mock.setSessionMode(cid, path, mode),
  setSessionProject: (cid, path, project) => mock.setSessionProject(cid, path, project),
  setLanguage: (lang) =>
    Promise.resolve({
      uiLanguage: {
        pref: String(lang ?? "auto"),
        effective: lang === "en" ? "en" : lang === "zh-CN" ? "zh-CN" : "en",
        supported: ["en", "zh-CN"],
      },
    }),
  checkUpdate: () =>
    Promise.resolve({
      ok: true,
      currentVersion: "0.2.0",
      latestVersion: "0.2.0",
      hasUpdate: false,
      repoUrl: "https://github.com/Sword-New-New/Gemini-Bridge",
      releaseUrl: "https://github.com/Sword-New-New/Gemini-Bridge/releases/latest",
    }),
};

const overlay = mountGeminiBridgeOverlay({
  transport,
  theme: "dark",
  shadowMode: "open",
});

const scenarioSel = document.getElementById("scenario-select");
for (const sc of SCENARIOS) {
  const opt = document.createElement("option");
  opt.value = sc.id;
  opt.textContent = `场景：${sc.label}`;
  if (sc.id === "pending") opt.selected = true;
  scenarioSel.append(opt);
}

scenarioSel.addEventListener("change", () => {
  mock.setScenario(scenarioSel.value);
  overlay.refresh(true);
});

const viewChatBtn = document.getElementById("view-chat");
const viewHomeBtn = document.getElementById("view-home");
const chatView = document.getElementById("chat-view");
const homeView = document.getElementById("home-view");
const composerEl = document.querySelector(".composer-dock .gemini-composer");

function setView(mode) {
  const isChat = mode === "chat";
  chatView.hidden = !isChat;
  homeView.hidden = isChat;
  viewChatBtn.setAttribute("aria-pressed", String(isChat));
  viewHomeBtn.setAttribute("aria-pressed", String(!isChat));
  if (isChat) composerEl.setAttribute("data-gemini-bridge-composer", "1");
  else composerEl.removeAttribute("data-gemini-bridge-composer");
  overlay.refresh(false);
}

viewChatBtn.addEventListener("click", () => setView("chat"));
viewHomeBtn.addEventListener("click", () => setView("home"));

const chatCol = document.getElementById("chat-col");
let consentSeq = 0;
document.getElementById("spawn-consent").addEventListener("click", () => {
  setView("chat");
  consentSeq += 1;
  const card = document.createElement("div");
  card.className = "fake-web-consent";
  const sourceHeading = document.createElement("h3");
  sourceHeading.style.cssText = "margin:0;font-size:12px;font-weight:600;color:var(--muted);";
  sourceHeading.textContent = "Gemini Bridge";
  const title = document.createElement("div");
  title.className = "fake-web-consent-title";
  title.textContent = `Gemini 网页层确认（模拟 #${consentSeq}）：是否允许 Gemini Bridge 调用 read_project_files？`;
  const row = document.createElement("div");
  row.className = "fake-web-consent-btns";

  const makeBtn = (label, primary = false) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = primary ? "fake-web-btn primary" : "fake-web-btn";
    b.textContent = label;
    b.addEventListener("click", () => {
      title.textContent = `已选择「${label}」（网页层模拟卡片已处理）`;
      row.remove();
    });
    return b;
  };
  row.append(makeBtn("允许一次", true), makeBtn("始终允许"), makeBtn("不允许"));
  card.append(sourceHeading, title, row);
  chatCol.append(card);
  card.scrollIntoView({ behavior: "smooth", block: "end" });
  overlay.rescanConsent();
});

const themeBtn = document.getElementById("theme-btn");
let currentTheme = "dark";
themeBtn.addEventListener("click", () => {
  currentTheme = currentTheme === "dark" ? "light" : "dark";
  if (currentTheme === "light") document.documentElement.setAttribute("data-theme", "light");
  else document.documentElement.removeAttribute("data-theme");
  themeBtn.textContent = currentTheme === "dark" ? "深色" : "浅色";
  overlay.setTheme(currentTheme);
});

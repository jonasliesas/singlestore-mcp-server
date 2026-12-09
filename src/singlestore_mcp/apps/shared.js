// Shared helpers for all SingleStore MCP apps, built on the official
// @modelcontextprotocol/ext-apps `App` class (inlined before this script and
// published as globalThis.McpExtApps). Exposed as globalThis.S2.
const X = globalThis.McpExtApps;
const S2 = (globalThis.S2 = {});

S2.app = null;

// An uncaught error in an app shows as a banner in the page, not a blank view (apps run in sandboxed
// frames whose console the user can't see). Errors from the host connection itself are left alone.
function showPageError(err) {
  const msg = String(err?.stack || err?.message || err || "Unknown error");
  if (/ProtocolError|Method not found/.test(msg) && !S2.app) return;
  // Browsers report a resize that changes layout within the same frame this way; harmless, nothing broke.
  if (/^ResizeObserver loop/.test(msg)) return;
  let box = document.getElementById("s2-page-error");
  if (!box) {
    box = document.createElement("div");
    box.id = "s2-page-error";
    box.setAttribute("role", "alert");
    box.style.cssText = "position:fixed;left:8px;right:8px;bottom:8px;z-index:9999;background:#fff1f0;color:#a40e26;" +
      "border:1px solid #ffb3b8;border-radius:6px;padding:8px 10px;font:12px/1.4 system-ui,sans-serif;white-space:pre-wrap;max-height:40vh;overflow:auto";
    (document.body || document.documentElement).append(box);
  }
  box.textContent = `This view hit an error (build ${S2.build}): ${msg.slice(0, 1200)}`;
}
window.addEventListener("error", (e) => showPageError(e.error ?? e.message));
window.addEventListener("unhandledrejection", (e) => showPageError(e.reason));
// Short hash of this page's build (see _core.build_page); shown in tooltips.
S2.build = document.querySelector('meta[name="s2-build"]')?.content ?? "dev";

// Connect to the host. Handlers are installed before connecting because the
// host may deliver tool input/result immediately after initialization.
S2.connect = async function ({ name, onToolInput, onToolResult, onToolCancelled, onHostContext } = {}) {
  const app = new X.App({ name, version: "0.2.0" }, { availableDisplayModes: ["inline", "fullscreen"] }, { autoResize: true });
  const applyContext = (ctx) => {
    if (!ctx) return;
    if (ctx.theme) {
      X.applyDocumentTheme(ctx.theme);
      document.documentElement.style.colorScheme = ctx.theme;
    }
    if (ctx.styles?.variables) X.applyHostStyleVariables(ctx.styles.variables);
    if (ctx.styles?.css?.fonts) X.applyHostFonts(ctx.styles.css.fonts);
    if (ctx.displayMode) setDisplayMode(ctx.displayMode);
    if ("s2Presenter" in ctx) S2.presenter.set(Boolean(ctx.s2Presenter));
    onHostContext?.(ctx);
  };
  app.onhostcontextchanged = applyContext;
  if (onToolInput) app.ontoolinput = (p) => onToolInput(p?.arguments ?? {});
  if (onToolResult) app.ontoolresult = (result) => onToolResult(result);
  app.ontoolcancelled = (p) => onToolCancelled?.(p);
  app.onteardown = async () => ({});
  await app.connect(new X.PostMessageTransport(window.parent, window.parent));
  S2.app = app;
  if (S2.embedded()) document.documentElement.dataset.embedded = "";
  if (activeConn.listeners.size) S2.activeConnections();
  applyContext(app.getHostContext());
  S2.loadNameSettings();
  return app;
};

S2.resultText = function (result) {
  return (result?.content ?? [])
    .filter((c) => c.type === "text")
    .map((c) => c.text)
    .join("\n");
};

// structuredContent of a tool result; throws with the tool's error text on failure.
S2.resultData = function (result) {
  if (!result) throw new Error("Empty tool result");
  if (result.isError) {
    const text = S2.resultText(result).replace(/^Error executing tool [\w-]+: /, "");
    throw new Error(text || "Tool call failed");
  }
  return result.structuredContent ?? {};
};

// Call one of this server's tools through the host.
S2.callTool = async function (name, args = {}) {
  if (!S2.app) throw new Error("Not connected to host");
  return S2.resultData(await S2.app.callServerTool({ name, arguments: args }));
};

// A theme ("light" / "dark") on this page, as the host's theme is applied (Settings → Theme overrides the host's).
S2.applyTheme = function (theme) {
  if (theme !== "light" && theme !== "dark") return;
  X.applyDocumentTheme(theme);
  document.documentElement.style.colorScheme = theme;
};

S2.hostCan = (capability) => Boolean(S2.app?.getHostCapabilities?.()?.[capability]);

// ---- Display mode (inline / fullscreen) ----
// The current mode is mirrored on <html data-display-mode="..."> so app CSS
// can give fullscreen layouts more height. Set S2.onDisplayModeChange to
// re-render when it changes.
S2.displayMode = "inline";
S2.onDisplayModeChange = null;

function setDisplayMode(mode) {
  if (!mode || mode === S2.displayMode) return;
  S2.displayMode = mode;
  document.documentElement.dataset.displayMode = mode;
  S2.onDisplayModeChange?.(mode);
}

S2.canFullscreen = () => (S2.app?.getHostContext?.()?.availableDisplayModes ?? []).includes("fullscreen");

S2.toggleFullscreen = async function () {
  const want = S2.displayMode === "fullscreen" ? "inline" : "fullscreen";
  try {
    const res = await S2.app.requestDisplayMode({ mode: want });
    setDisplayMode(res?.mode ?? want);
  } catch (e) {
    S2.toast(`Couldn't switch display mode: ${e.message ?? e}`, "err");
  }
};

// True when running in the server's own full-window browser page.
S2.inBrowserView = () => S2.app?.getHostVersion?.()?.name === "singlestore-browser-view";

// ---- Embedded in the SingleStore Workspace ----
// The workspace hosts the apps as views; it owns the full-screen and
// browser buttons, tells views when they're hidden, and handles hand-offs
// between views (custom "s2-*" postMessages, only to/from the parent).
S2.embedded = () => S2.app?.getHostVersion?.()?.name === "singlestore-workspace";
let embeddedHidden = false;
S2.isHidden = () => document.hidden || embeddedHidden;
// Ask the workspace to switch view, e.g. S2.openView("sql", {sql, database, run: true}).
S2.openView = (view, args = {}) => window.parent.postMessage({ type: "s2-open-view", view, ...args }, "*");
window.addEventListener("message", (ev) => {
  if (ev.source !== window.parent || !S2.embedded()) return;
  const msg = ev.data;
  if (msg?.type === "s2-visibility") {
    const was = embeddedHidden;
    embeddedHidden = Boolean(msg.hidden);
    if (was && !embeddedHidden) window.dispatchEvent(new CustomEvent("s2:visible"));
  }
  else if (msg?.type === "s2-set-sql") window.dispatchEvent(new CustomEvent("s2:set-sql", { detail: msg }));
  else if (msg?.type === "s2-connection-changed") window.dispatchEvent(new CustomEvent("s2:connection-changed", { detail: msg }));
  else if (msg?.type === "s2-sas-connection-changed") window.dispatchEvent(new CustomEvent("s2:sas-connection-changed", { detail: msg }));
  else if (msg?.type === "s2-files-changed") window.dispatchEvent(new CustomEvent("s2:files-changed", { detail: msg.change }));
  else if (msg?.type === "s2-presenter") S2.presenter.set(Boolean(msg.on));
  else if (msg?.type === "s2-names") S2.presenter.configure(msg.names);
  // The cluster / SAS Viya answer again after a network break (the Workspace's connection-health line).
  else if (msg?.type === "s2-reconnected") window.dispatchEvent(new CustomEvent("s2:reconnected", { detail: msg }));
});

// "s2:visible": the view is shown again (Workspace view switch, or the browser tab), e.g. to re-read cheap state.
document.addEventListener("visibilitychange", () => { if (!document.hidden && !embeddedHidden) window.dispatchEvent(new CustomEvent("s2:visible")); });

// A file or folder was renamed or deleted in a file browser: {from, to (null when deleted), folder, version,
// old_version (a renamed SAS Viya file's new and old version)}, where from / to are what an editor keeps as its
// file's path (a local path, or a SAS Viya ref). This view hears it at once
// ("s2:files-changed"); in the Workspace the other views hear it through the workspace.
S2.filesChanged = (change) => {
  window.dispatchEvent(new CustomEvent("s2:files-changed", { detail: change }));
  if (S2.embedded()) window.parent.postMessage({ type: "s2-files-changed", change }, "*");
};
// Where `path` is after the change: the new path, "" when it was deleted, undefined when the change doesn't touch it
// (a folder's change applies to the files below it). Local Windows paths compare case-insensitively.
S2.movedPath = (path, change) => {
  if (!path || !change?.from) return undefined;
  const local = !/^sas-(content|server):\/\//.test(change.from);
  const win = local && /^([a-zA-Z]:[\\/]|\\\\)/.test(change.from);
  const norm = (p) => { let x = String(p); if (local) x = x.replace(/[\\/]+$/, ""); return win ? x.replace(/\//g, "\\").toLowerCase() : x; };
  const p = norm(path), o = norm(change.from);
  if (p === o) return change.to || "";
  const sep = win ? "\\" : "/";
  if (change.folder && p.startsWith(o + sep)) return change.to ? change.to.replace(/[\\/]+$/, "") + String(path).slice(o.length) : "";
  return undefined;
};

// Header button; null when the host doesn't offer fullscreen.
S2.fullscreenButton = function () {
  if (!S2.canFullscreen() || S2.inBrowserView() || S2.embedded()) return null;
  const full = S2.displayMode === "fullscreen";
  return S2.h("button", {
    class: "s2-btn ghost", onclick: () => S2.toggleFullscreen(),
    title: full ? "Exit full screen (Esc)" : "Full screen", "aria-label": full ? "Exit full screen" : "Full screen",
  }, full ? "⤡ Exit full screen" : "⤢ Full screen");
};

// The Clipboard API is often refused inside sandboxed app frames (the host has to delegate
// clipboard-write to every frame level), so fall back to selecting the text and execCommand("copy").
async function copyText(text, input) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    const temp = !input;
    try {
      if (temp) {
        input = Object.assign(document.createElement("textarea"), { value: text, readOnly: true });
        input.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0";
        document.body.append(input);
      }
      input.focus();
      input.select();
      return document.execCommand("copy");
    } catch {
      return false;
    } finally {
      if (temp) input?.remove();
    }
  }
}

// Copy text and say whether it worked.
S2.copy = async function (text, what = "Copied") {
  if (await copyText(text)) S2.toast(what, "ok");
  else S2.toast("Couldn't copy: select the text and press Ctrl+C", "err");
};

// Shown when the host won't open links: the URL stays on screen until closed.
function showLinkPanel(url) {
  document.getElementById("s2-linkpanel")?.remove();
  const input = S2.h("input", {
    class: "s2-input s2-mono", readOnly: true, value: url, "aria-label": "Browser link",
    onfocus: (e) => e.target.select(), onclick: (e) => e.target.select(),
  });
  const panel = S2.h("div", { id: "s2-linkpanel", class: "s2-linkpanel", role: "status" },
    S2.h("div", { class: "s2-linkpanel-text" }, "Claude can't open your browser from here. Open this link in your browser:"),
    S2.h("div", { class: "s2-linkpanel-row" },
      input,
      S2.h("button", { class: "s2-btn primary", onclick: async () =>
        S2.toast((await copyText(url, input)) ? "Link copied" : "Couldn't copy: select the link and press Ctrl+C", "") }, "Copy"),
      S2.h("button", { class: "s2-btn", title: "Post the link as a message in the chat, where you can click it",
        onclick: () => S2.sendPrompt(`Browser link for this view (open it in your browser): ${url}`, { studioChat: false }) }, "Put link in chat"),
      S2.h("button", { class: "s2-btn ghost", "aria-label": "Close", onclick: () => panel.remove() }, "✕")));
  document.body.prepend(panel);
  input.focus();
}

// Header button that reopens this app, with its current arguments, full-window
// in the user's browser. `getArgs` returns the tool arguments for the current view.
S2.openInBrowserButton = function (tool, getArgs) {
  if (!S2.app || S2.inBrowserView() || S2.embedded()) return null;
  return S2.h("button", {
    class: "s2-btn ghost", title: "Open this view full-window in your browser",
    onclick: async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        await S2.openAppInBrowser(tool, getArgs());
      } catch (err) {
        S2.toast(`Couldn't open in browser: ${err.message}`, "err");
      } finally {
        btn.disabled = false;
      }
    },
  }, "↗ Open in browser");
};

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && S2.displayMode === "fullscreen" && !e.defaultPrevented) S2.toggleFullscreen();
});

// Tab bars (I-4): in any role=tablist of button tabs, Left / Right move to the previous / next tab (wrapping),
// Home / End to the first / last, and activate it (a click, as the views expect). A view usually redraws its tab
// bar on a click, so the focus goes to the tab at the same place in the redrawn bar.
document.addEventListener("keydown", (e) => {
  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key) || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return;
  const tab = e.target?.closest?.('button[role="tab"]');
  const list = tab?.closest('[role="tablist"]');
  if (!list) return;
  const tabs = [...list.querySelectorAll('button[role="tab"]')].filter((t) => !t.disabled && t.getClientRects().length);
  const i = tabs.indexOf(tab);
  if (i < 0) return;
  const j = e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : (i + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
  e.preventDefault();
  const at = [...document.querySelectorAll('[role="tablist"]')].indexOf(list);
  tabs[j].focus();
  tabs[j].click();
  // The tab's content often loads and redraws the page a while later too (a slow cluster read): until the focus moves
  // elsewhere (a click, or focus outside a tab bar; at most 30 s), focus that drops to the page because its element
  // was replaced goes back to the selected tab of the same tab bar.
  const refocus = () => {
    const a = document.activeElement;
    if (a && a !== document.body && a.isConnected) return;
    const now = [...document.querySelectorAll('[role="tablist"]')][at];
    const again = [...(now?.querySelectorAll('button[role="tab"]') ?? [])];
    (again.find((t) => t.getAttribute("aria-selected") === "true") ?? again[j])?.focus({ preventScroll: true });
  };
  tabRefocus.observer?.disconnect();
  clearTimeout(tabRefocus.timer);
  tabRefocus.observer = new MutationObserver(refocus);
  tabRefocus.observer.observe(document.body, { childList: true, subtree: true });
  tabRefocus.timer = setTimeout(stopTabRefocus, 30000);
});
const tabRefocus = { observer: null, timer: null };
function stopTabRefocus() { tabRefocus.observer?.disconnect(); tabRefocus.observer = null; clearTimeout(tabRefocus.timer); }
document.addEventListener("pointerdown", stopTabRefocus, true);
document.addEventListener("focusin", (e) => { if (tabRefocus.observer && !e.target?.closest?.('[role="tablist"]')) stopTabRefocus(); }, true);

// Put a user message into the chat, e.g. "Explain this table" (every "Ask Claude" button).
// Inside Claude the host's chat takes it. Without a host chat (the Workspace window, the browser view) or when the
// host rejects it, the question goes to Studio's own Chat view instead (S2.askInStudioChat): the Workspace switches
// to the Chat, a browser view opens the Chat in a new tab, and it is sent there as the user's message.
// Returns true if the question went to a chat. `quiet` (callers with their own fallback, e.g. the in-app answer)
// only tries the host's chat, silently; `studioChat: false` doesn't fall back to the Chat view.
S2.sendPrompt = async function (text, { quiet = false, studioChat = true } = {}) {
  if (S2.app && !S2.inBrowserView()) {
    try {
      const res = await S2.app.sendMessage({ role: "user", content: [{ type: "text", text }] });
      if (!res?.isError) return true;
    } catch { /* no host chat here: below */ }
  }
  if (quiet) return false;
  if (!studioChat) { S2.toast("Couldn't send the message to the chat", "err"); return false; }
  return S2.askInStudioChat(text);
};

// The question to Studio's Chat view (Claude Code on the account and model of Settings > Assistant): the server
// checks that the Chat can answer now and keeps the question under an id (chat_handoff), the Chat view takes it and
// sends it. When it can't answer (no Claude Code, the account not set up, the LLM server not answering) the reason
// shows with a way to Settings - and nothing is sent.
S2.askInStudioChat = async function (text) {
  let id;
  try {
    ({ id } = await S2.callTool("chat_handoff", { text }));
  } catch (e) {
    chatUnavailable(String(e?.message ?? e).replace(/^Error executing tool [\w-]+:\s*/, ""));
    return false;
  }
  try {
    if (S2.embedded()) S2.openView("chat", { chat_handoff: id });
    else await S2.openAppInBrowser("studio_chat", { handoff: id });
    return true;
  } catch (e) {
    S2.toast(`Couldn't open the Chat: ${e?.message ?? e}`, "err");
    return false;
  }
};

S2.openSettings = () => (S2.embedded() ? S2.openView("settings") : S2.openAppInBrowser("studio_settings", {}).catch(() => {}));

function chatUnavailable(reason) {
  let close = null;
  const msg = S2.h("span", { class: "s2-chat-off" }, `Ask Claude isn't available: ${reason} `,
    S2.h("button", { class: "s2-btn ghost", style: { padding: "0 6px" }, title: "Settings > Assistant: the Claude account or LLM server",
      onclick: () => { close?.(); S2.openSettings(); } }, "Open Settings"));
  close = S2.toast(msg, "err");
}

// Open an app view (tool + arguments) full-window in the user's browser; if the
// host won't open links, show the link with Copy / "Put link in chat" instead.
S2.openAppInBrowser = async function (tool, args) {
  const clean = Object.fromEntries(Object.entries(args ?? {}).filter(([, v]) => v != null && v !== ""));
  const { url } = await S2.callTool("browser_link", { tool, arguments: clean });
  let opened = false;
  try { opened = !(await S2.app.openLink({ url }))?.isError; } catch { opened = false; }
  if (!opened) showLinkPanel(url);
};

// Tell the model what the user is currently looking at, without a chat message.
S2.updateModelContext = async function (text) {
  try {
    await S2.app.updateModelContext({ content: [{ type: "text", text }] });
  } catch {
    // Optional host feature; nothing to do if unsupported.
  }
};

// Save text as a file via the host (sandboxed iframes usually can't download directly).
S2.download = async function (filename, text, mimeType = "text/plain") {
  if (S2.hostCan("downloadFile")) {
    const res = await S2.app.downloadFile({
      contents: [{ type: "resource", resource: { uri: `file:///${filename}`, mimeType, text } }],
    });
    if (!res?.isError) return true;
  }
  try {
    const a = S2.h("a", { href: URL.createObjectURL(new Blob([text], { type: mimeType })), download: filename });
    document.body.append(a);
    a.click();
    a.remove();
    return true;
  } catch {
    S2.toast("This host doesn't allow file downloads", "err");
    return false;
  }
};

// Tiny DOM builder: S2.h("button", {class: "s2-btn", onclick}, "Label")
S2.h = function (tag, props, ...children) {
  const el = document.createElement(tag);
  let initialValue;
  for (const [key, value] of Object.entries(props ?? {})) {
    if (value == null || value === false) continue;
    // value is a property, set after the children: a <textarea> ignores a value attribute, and a <select>
    // can only take a value once its options are there.
    if (key === "value") initialValue = value;
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else if (key === "class") el.className = value;
    else if (key === "style" && typeof value === "object") Object.assign(el.style, value);
    else if (key === "dataset") Object.assign(el.dataset, value);
    else if (key in el && typeof value !== "string") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child == null || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  if (initialValue !== undefined) el.value = initialValue;
  return el;
};

S2.fmt = {
  number(n, digits = 0) {
    if (n == null || n === "") return "–";
    const v = Number(n);
    return Number.isFinite(v) ? v.toLocaleString(undefined, { maximumFractionDigits: digits }) : String(n);
  },
  bytes(n) {
    const v = Number(n);
    if (!Number.isFinite(v)) return "–";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let i = 0;
    let x = v;
    while (x >= 1024 && i < units.length - 1) { x /= 1024; i++; }
    return `${x.toFixed(x >= 10 || i === 0 ? 0 : 1)} ${units[i]}`;
  },
  duration(seconds) {
    const s = Number(seconds);
    if (!Number.isFinite(s)) return "–";
    if (s < 1) return `${Math.round(s * 1000)} ms`;
    if (s < 60) return `${s.toFixed(s < 10 ? 2 : 1)} s`;
    if (s < 3600) return `${Math.floor(s / 60)}m ${Math.round(s % 60)}s`;
    return `${Math.floor(s / 3600)}h ${Math.round((s % 3600) / 60)}m`;
  },
  // Accepts ISO strings (server-local, no zone), Date, or unix seconds.
  toDate(v) {
    if (v == null || v === "") return null;
    if (v instanceof Date) return v;
    if (typeof v === "number") return new Date(v * 1000);
    const d = new Date(v);
    return Number.isNaN(d.getTime()) ? null : d;
  },
  date(v) {
    const d = S2.fmt.toDate(v);
    return d ? d.toLocaleDateString(undefined, { dateStyle: "medium" }) : "–";
  },
  dateTime(v) {
    const d = S2.fmt.toDate(v);
    return d ? d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }) : "–";
  },
  relTime(v) {
    const d = S2.fmt.toDate(v);
    if (!d) return "–";
    const diff = (Date.now() - d.getTime()) / 1000;
    const abs = Math.abs(diff);
    const unit = abs < 60 ? ["second", 1] : abs < 3600 ? ["minute", 60] : abs < 86400 ? ["hour", 3600] : ["day", 86400];
    return new Intl.RelativeTimeFormat(undefined, { numeric: "auto" }).format(-Math.round(diff / unit[1]), unit[0]);
  },
};

// The toast container is there from the start, so screen readers announce the first message too.
function toastHost() {
  let host = document.getElementById("s2-toasts");
  if (!host && document.body) document.body.append((host = S2.h("div", { id: "s2-toasts", "aria-live": "polite" })));
  return host;
}
if (document.body) toastHost(); else document.addEventListener("DOMContentLoaded", toastHost);
// Info and success toasts hide after 3.5 s (the timer waits while the pointer is on them or a key is focused in them);
// errors stay until dismissed (I-2), so a message isn't gone before it's read. Every toast has a ✕. At most five at
// a time (the oldest goes). Errors say "Error:" in words, not only in red (A-5).
S2.toast = function (message, kind = "") {
  const host = toastHost();
  const sticky = kind === "err";
  let timer = null;
  const close = () => { clearTimeout(timer); el.remove(); };
  const arm = () => { clearTimeout(timer); if (!sticky) timer = setTimeout(close, 3500); };
  const el = S2.h("div", { class: `s2-toast ${kind}`, role: sticky ? "alert" : "status", onmouseenter: () => clearTimeout(timer), onmouseleave: arm,
    onfocusin: () => clearTimeout(timer), onfocusout: arm },
    sticky ? S2.h("span", { class: "s2-toast-kind" }, "Error: ") : null,
    S2.h("span", { class: "s2-toast-msg" }, message),
    S2.h("button", { class: "s2-toast-x", "aria-label": "Dismiss", title: "Dismiss", onclick: close }, "✕"));
  host.append(el);
  while (host.children.length > 5) host.firstElementChild.remove();
  arm();
  return close;
};

// A menu button ("Change ▾"): the items (buttons; null / false skipped) open in a small list under it. Up / Down move
// between them, Escape or a click elsewhere closes it (Escape puts the focus back on the button). Returns null when
// there are no items. The list is position: fixed, so a table's scroll box doesn't cut it off.
S2.menuButton = function (label, items, { title, cls = "", align = "right" } = {}) {
  items = items.flat(Infinity).filter(Boolean);
  if (!items.length) return null;
  const menu = S2.h("div", { class: "s2-menu", role: "menu", "aria-label": title ?? label, hidden: true });
  const btn = S2.h("button", { class: `s2-btn ${cls}`.trim(), "aria-haspopup": "menu", "aria-expanded": "false", title,
    onclick: (e) => { e.stopPropagation(); menu.hidden ? open() : close(); },
    onkeydown: (e) => { if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); open(e.key === "ArrowUp" ? -1 : 0); } } }, label, " ▾");
  for (const it of items) {
    it.setAttribute("role", "menuitem");
    it.classList.add("s2-menu-item");
    it.classList.remove("ghost");
    it.addEventListener("click", () => close(false));
    menu.append(it);
  }
  const live = () => [...menu.children].filter((x) => !x.disabled);
  menu.addEventListener("keydown", (e) => {
    const els = live(), i = els.indexOf(document.activeElement);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") { e.preventDefault(); els[(i + (e.key === "ArrowDown" ? 1 : -1) + els.length) % els.length]?.focus(); }
    else if (e.key === "Home" || e.key === "End") { e.preventDefault(); els[e.key === "Home" ? 0 : els.length - 1]?.focus(); }
    else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(true); }
    else if (e.key === "Tab") close(false);
  });
  const outside = (e) => { if (!wrap.contains(e.target)) close(false); };
  function open(at = 0) {
    if (!menu.hidden) { live().at(at)?.focus(); return; }
    menu.hidden = false;
    btn.setAttribute("aria-expanded", "true");
    // CSS zoom (presenter mode) scales the rectangle but also the fixed position: undo it once.
    const zoom = parseFloat(getComputedStyle(document.body).zoom) || 1;
    const r = btn.getBoundingClientRect(), m = menu.getBoundingClientRect();
    const below = r.bottom + m.height + 4 <= window.innerHeight || r.top < m.height;
    menu.style.top = `${(below ? r.bottom + 2 : r.top - m.height - 2) / zoom}px`;
    menu.style.left = `${Math.max(4, align === "right" ? r.right - m.width : r.left) / zoom}px`;
    document.addEventListener("pointerdown", outside, true);
    live().at(at)?.focus();
  }
  function close(focusBack) {
    if (menu.hidden) return;
    menu.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", outside, true);
    if (focusBack) btn.focus();
  }
  const wrap = S2.h("span", { class: "s2-menu-wrap" }, btn, menu);
  return wrap;
};

// A view's render() rebuilds its page. One landing between a button's mousedown and mouseup (an auto-refresh, or data
// arriving) replaces the button under the pointer, and the browser then fires no click: the click is lost. Wrapped
// with S2.holdWhilePressed, a render waits while a pointer button is down (at most 1.5 s) and the latest one runs right
// after the click. (Found in the Cluster Monitor: its flaky UI test was this race.)
const press = { down: false, at: 0, pending: new Map() };
document.addEventListener("pointerdown", () => { press.down = true; press.at = Date.now(); }, true);
function releasePress() {
  if (!press.down) return;
  press.down = false;
  const due = [...press.pending];
  press.pending.clear();
  for (const [fn, args] of due) setTimeout(() => fn(...args), 0);  // after this pointerup's click
}
for (const ev of ["pointerup", "pointercancel"]) document.addEventListener(ev, releasePress, true);
window.addEventListener("blur", releasePress);
S2.pressed = () => press.down && Date.now() - press.at < 1500;
S2.holdWhilePressed = (fn) => function held(...args) {
  if (S2.pressed()) { press.pending.set(fn, args); return; }
  press.pending.delete(fn);
  return fn.apply(this, args);
};

// Inline confirmation (window.confirm is blocked in sandboxed iframes).
// Temporarily replaces `anchor` with "message [Cancel] [Confirm]".
S2.confirmInline = function (anchor, message, confirmLabel = "Confirm") {
  return new Promise((resolve) => {
    const done = (answer) => { chip.replaceWith(anchor); resolve(answer); };
    const chip = S2.h("span", { class: "s2-confirm" }, message,
      S2.h("button", { class: "s2-btn ghost", onclick: () => done(false) }, "Cancel"),
      S2.h("button", { class: "s2-btn danger", onclick: () => done(true) }, confirmLabel));
    anchor.replaceWith(chip);
    chip.querySelector(".danger").focus();
  });
};

// One style for every destructive confirmation (drop, delete, kill, stop, clear): a modal dialog that says what will
// happen, optionally the SQL that will run, and for the worst cases a typed confirmation (``typed``: the name to type).
//   if (!(await S2.confirmDanger({ title: "Drop table x?", detail: "…", sql: "DROP TABLE x", confirmLabel: "Drop", typed: "x" }))) return;
// Resolves true only on the confirm button (Enter in the typed field counts when it matches); Escape, Cancel or a
// click outside resolve false. The focus starts on Cancel (on the field when a name must be typed), so a stray Enter
// never confirms. window.confirm is blocked in the sandboxed frames, so every view uses this.
S2.confirmDanger = function ({ title, detail = null, sql = null, confirmLabel = "Confirm", typed = null, note = null } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (answer) => {
      if (done) return;
      done = true;
      close();
      layer.remove();
      resolve(answer);
    };
    const ok = S2.h("button", { class: "s2-btn danger s2-danger-ok", disabled: Boolean(typed), onclick: () => finish(true) }, confirmLabel);
    const cancel = S2.h("button", { class: "s2-btn", onclick: () => finish(false) }, "Cancel");
    const input = typed ? S2.h("input", { class: "s2-input s2-mono", spellcheck: "false", autocomplete: "off", "aria-label": `Type ${typed} to confirm`,
      oninput: () => { ok.disabled = input.value.trim() !== String(typed); },
      onkeydown: (e) => { if (e.key === "Enter" && !ok.disabled) { e.preventDefault(); finish(true); } } }) : null;
    const panel = S2.h("div", { class: "s2-danger-dlg" },
      S2.h("h2", { class: "s2-modal-title" }, S2.h("span", { class: "s2-danger-mark", "aria-hidden": "true" }, "!"), title),
      detail ? S2.h("div", { class: "s2-danger-detail" }, detail) : null,
      sql ? S2.h("pre", { class: "s2-pre s2-danger-sql", "aria-label": "SQL that will run" }, sql) : null,
      note ? S2.h("div", { class: "s2-small s2-muted" }, note) : null,
      typed ? S2.h("label", { class: "s2-danger-typed" }, S2.h("span", {}, "Type ", S2.h("strong", { class: "s2-mono" }, String(typed)), " to confirm:"), input) : null,
      S2.h("div", { class: "s2-danger-btns" }, cancel, ok));
    const layer = S2.h("div", { class: "s2-danger-layer", onpointerdown: (e) => { if (e.target === layer) finish(false); } }, panel);
    document.body.append(layer);
    const close = S2.modal(panel, { label: title, onClose: () => finish(false), focus: () => input ?? cancel });
  });
};

// One line of text (a name) in the same kind of dialog: resolves the trimmed text, or null on Cancel / Escape / a click
// outside. ``check(text)`` returns why the text won't do (shown, OK disabled) or nothing.
//   const name = await S2.askText({ title: "New workload", label: "Name", value: "Monitor 10:42", confirmLabel: "Create" });
S2.askText = function ({ title, detail = null, label = "Name", value = "", confirmLabel = "OK", check = null } = {}) {
  return new Promise((resolve) => {
    let done = false;
    const finish = (answer) => {
      if (done) return;
      done = true;
      close();
      layer.remove();
      resolve(answer);
    };
    const why = S2.h("div", { class: "s2-small s2-muted", role: "status" });
    const problem = () => (input.value.trim() ? (check ? check(input.value.trim()) || "" : "") : "Type a name");
    const update = () => { const p = problem(); ok.disabled = Boolean(p); why.textContent = input.value.trim() ? p : ""; };
    const ok = S2.h("button", { class: "s2-btn primary s2-ask-ok", onclick: () => { if (!problem()) finish(input.value.trim()); } }, confirmLabel);
    const cancel = S2.h("button", { class: "s2-btn", onclick: () => finish(null) }, "Cancel");
    const input = S2.h("input", { class: "s2-input", value, spellcheck: "false", autocomplete: "off", "aria-label": label, oninput: update,
      onkeydown: (e) => { if (e.key === "Enter" && !problem()) { e.preventDefault(); finish(input.value.trim()); } } });
    const panel = S2.h("div", { class: "s2-danger-dlg s2-ask-dlg" },
      S2.h("h2", { class: "s2-modal-title" }, title),
      detail ? S2.h("div", { class: "s2-danger-detail" }, detail) : null,
      S2.h("label", {}, S2.h("span", {}, label), input), why,
      S2.h("div", { class: "s2-danger-btns" }, cancel, ok));
    const layer = S2.h("div", { class: "s2-danger-layer", onpointerdown: (e) => { if (e.target === layer) finish(null); } }, panel);
    document.body.append(layer);
    update();
    const close = S2.modal(panel, { label: title, onClose: () => finish(null), focus: () => { input.select(); return input; } });
  });
};

// ---- Row selection: one look and behaviour wherever rows can be ticked (Query History's lists and tests, the Cluster
// Monitor's Queries tab). A checkbox column at the far left (td / th "pick"; a click on it doesn't open the row), a
// header box that ticks every row shown (indeterminate when some are), picked rows highlighted (tr "picked", the
// caller's class), and S2.selectionBar above the table while anything is selected: "N selected", the view's actions,
// Clear. The view keeps the selection itself (across refreshes and re-renders) and acts only on the rows it shows.
S2.pickCell = function ({ checked = false, disabled = false, label, title, onchange }) {
  return S2.h("td", { class: "pick", onclick: (e) => e.stopPropagation() },
    S2.h("input", { type: "checkbox", checked, disabled, "aria-label": label, title, onchange: (e) => onchange(e.target.checked) }));
};
S2.pickAllBox = function ({ shown, picked, label = "Select all rows shown", title, onchange }) {
  const box = S2.h("input", { type: "checkbox", class: "s2-pick-box", checked: shown > 0 && picked >= shown, disabled: !shown,
    "aria-label": label, title: title ?? label, onchange: (e) => onchange(e.target.checked) });
  box.indeterminate = picked > 0 && picked < shown;
  return box;
};
S2.pickAllHead = (opts) => S2.h("th", { class: "pick" }, S2.pickAllBox(opts));
// actions: [{label, title, onclick, kind ("primary" | "danger"), disabled, why (said next to it while disabled), busy}]
S2.selectionBar = function ({ count, actions = [], onClear, label = "Actions on the selected rows", noun = "selected", cls = "", extra = null }) {
  if (!count) return null;
  const notes = [];
  const btns = actions.filter(Boolean).map((a) => {
    if (a.disabled && a.why) notes.push(a.why);
    return S2.h("button", { class: `s2-btn${a.kind ? ` ${a.kind}` : ""}`, disabled: Boolean(a.disabled || a.busy),
      title: (a.disabled && a.why) || a.title || "", onclick: (e) => { e.stopPropagation(); a.onclick(e); } },
      a.busy ? S2.h("span", { class: "s2-spinner" }) : null, a.label);
  });
  return S2.h("div", { class: `s2-selbar ${cls}`.trim(), role: "toolbar", "aria-label": label },
    S2.h("strong", { class: "s2-selbar-n" }, `${count} ${noun}`), extra, btns,
    notes.length ? S2.h("span", { class: "s2-selbar-note" }, notes.join(" ")) : null,
    S2.h("span", { class: "s2-spacer" }),
    onClear ? S2.h("button", { class: "s2-btn ghost", title: "Untick every row", onclick: onClear }, "Clear") : null);
};
// Open the Workload view on a workload: a Workspace view, or its own browser tab.
S2.openWorkload = (name) => (S2.embedded() ? S2.openView("workload", { select_workload: name }) : S2.openAppInBrowser("workload", { name }));
// "→ Workload" on selected statements (Query History, Cluster Monitor): asks for a name, the server makes the workload
// from the statements it holds (refs; plain reads with their values only) and says what it left out; then offers to
// open it. Resolves the tool's result, or null when cancelled.
const WORKLOAD_NAME = /^[\w][\w .-]{0,59}$/;
S2.workloadFromSelection = async function (refs, from) {
  const d = new Date(), p2 = (x) => String(x).padStart(2, "0");
  const name = await S2.askText({ title: `New workload of ${refs.length} statement${refs.length === 1 ? "" : "s"}`,
    detail: "Each plain read (SELECT / WITH with its values) runs 6 times a minute; change the rates and settings in the Workload view. "
      + "Plan cache text (^ / @ for the values), cut SQL, SAS EP calls and writes are left out. Nothing runs now.",
    label: "Workload name", value: `${from} ${d.getFullYear()}-${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}.${p2(d.getMinutes())}`,
    confirmLabel: "Create workload", check: (t) => (WORKLOAD_NAME.test(t) ? "" : "Name: 1-60 letters, digits, spaces, '.', '-' or '_'.") });
  if (!name) return null;
  const r = await S2.callTool("query_history_workload_create", { refs, name });
  const reasons = [...new Set((r.skipped ?? []).map((x) => x.reason))];
  S2.toast(S2.h("span", {}, `Workload «${r.workload}» saved with ${r.statements} statement${r.statements === 1 ? "" : "s"}`,
    r.skipped?.length ? ` (${r.skipped.length} left out: ${reasons.join("; ")})` : "", ". ",
    S2.h("button", { class: "s2-btn", onclick: () => S2.openWorkload(r.workload) }, "Open Workload")), "ok");
  return r;
};
// "-- …" header lines and the full SQL of each statement, for Copy of several (blank line between them).
S2.sqlWithHeads = (items) => items.map(({ head, sql }) => `${head ? `-- ${head.replace(/\s+/g, " ")}\n` : ""}${String(sql).trim().replace(/;\s*$/, "")};`).join("\n\n");

// ---- CSV export and "Ask Claude" for a table of data
// S2.toCsv(columns, rows): RFC 4180 text (CRLF, quotes doubled) with a BOM so Excel reads UTF-8; rows are objects
// keyed by column (or arrays). S2.exportCsvButton(name, get) and S2.tableActions({...}) give every data table the
// same two buttons: "Export CSV" (get() -> {columns, rows}; the file is <name>-<date time>.csv) and "Ask Claude"
// (the question with the first rows as CSV goes to the chat).
const csvField = (v) => {
  if (v == null) return "";
  const s = typeof v === "object" ? JSON.stringify(v) : String(v);
  return /[",\r\n]/.test(s) || /^\s|\s$/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};
S2.toCsv = function (columns, rows) {
  const lines = [columns.map(csvField).join(",")];
  for (const r of rows) lines.push(columns.map((c, i) => csvField(Array.isArray(r) ? r[i] : r[c])).join(","));
  return "﻿" + lines.join("\r\n") + "\r\n";
};
const fileStamp = () => new Date().toISOString().slice(0, 16).replace(/[T:]/g, "").replace(/-/g, "");
S2.exportCsv = function (name, columns, rows) {
  const safe = String(name || "export").replace(/[^\w.-]+/g, "_").slice(0, 80);
  return S2.download(`${safe}-${fileStamp()}.csv`, S2.toCsv(columns, rows), "text/csv");
};
S2.exportCsvButton = function (name, get, { title, label = "Export CSV" } = {}) {
  return S2.h("button", { class: "s2-btn s2-csv", title: title ?? "Save these rows as a CSV file",
    onclick: () => {
      const d = get();
      if (!d?.rows?.length) { S2.toast("Nothing to export"); return; }
      S2.exportCsv(typeof name === "function" ? name() : name, d.columns, d.rows);
    } }, label);
};
// The first rows of a table as CSV for a chat question (at most ``maxRows`` rows / ``maxChars`` characters).
S2.csvSample = function (columns, rows, { maxRows = 40, maxChars = 6000 } = {}) {
  let text = S2.toCsv(columns, rows.slice(0, maxRows)).replace(/^﻿/, "");
  if (text.length > maxChars) text = text.slice(0, maxChars) + "\n…";
  const more = rows.length > maxRows ? ` (first ${maxRows} of ${rows.length} rows)` : "";
  return { text, more };
};
// ``what``: what the table shows ("the Cluster Monitor's active queries"); ``question``: what to ask (default: explain
// it and point out anything unusual); ``get``: () -> {columns, rows}.
S2.askAboutTable = function (what, get, question = "Explain what it shows and point out anything unusual or worth acting on.") {
  const d = get();
  if (!d?.rows?.length) { S2.toast("No rows to ask about"); return; }
  const { text, more } = S2.csvSample(d.columns, d.rows);
  S2.sendPrompt(`In SAS SpeedyStore Studio I'm looking at ${what}${more}:\n\n\`\`\`csv\n${text.trim()}\n\`\`\`\n\n${question}`);
};
// The rows of a rendered table as shown (header cells and body cells as text; detail rows spanning the whole table and
// rows without cells are left out): for views whose tables are built straight from varied data.
S2.tableData = function (table) {
  const t = table?.tagName === "TABLE" ? table : table?.querySelector?.("table");
  if (!t) return { columns: [], rows: [] };
  const columns = [...(t.tHead?.rows[0]?.cells ?? [])].map((c) => c.innerText.trim());
  const rows = [...t.tBodies].flatMap((b) => [...b.rows])
    .filter((r) => r.cells.length && !(r.cells.length === 1 && r.cells[0].colSpan > 1))
    .map((r) => [...r.cells].map((c) => c.innerText.trim().replace(/\s*\n\s*/g, " ")));
  return { columns: columns.length ? columns : (rows[0] ?? []).map((_, i) => `Column ${i + 1}`), rows };
};
// Export CSV + Ask Claude for a rendered table (S2.tableData at click time), in a right-aligned bar above it.
S2.withTableActions = function (wrap, name, what, question) {
  if (!wrap) return wrap;
  return S2.h("div", {}, S2.h("div", { class: "s2-table-actions-bar" }, S2.tableActions({ name, what, question, get: () => S2.tableData(wrap) })), wrap);
};
S2.tableActions = function ({ name, what, get, question, csvTitle, askTitle } = {}) {
  return S2.h("span", { class: "s2-table-actions" },
    S2.exportCsvButton(name, get, { title: csvTitle }),
    S2.askClaudeButton({ title: askTitle ?? "Ask Claude about these rows (the question and the first rows go to the chat)",
      onclick: () => S2.askAboutTable(what, get, question) }));
};

// ---- Command palette key (Ctrl+K / Cmd+K): a view in the Workspace sends it to the shell, which owns the palette.
// The frames are sandboxed srcdoc iframes, so the key never reaches the shell's own listener while a view has focus.
window.addEventListener("keydown", (e) => {
  if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || e.key?.toLowerCase() !== "k") return;
  if (!S2.embedded()) return;
  e.preventDefault();
  e.stopPropagation();
  window.parent.postMessage({ type: "s2-palette" }, "*");
}, true);

// Status words in sentence case for badges ("BASE TABLE" -> "Base table", "OPEN" -> "Open"); mixed-case text stays.
S2.sentence = (text) => { const t = String(text ?? ""); return /^[A-Z][A-Z0-9 _-]*$/.test(t) ? t[0] + t.slice(1).toLowerCase().replace(/_/g, " ") : t; };

S2.errorBox = (err) => S2.h("div", { class: "s2-error" }, err?.message ?? String(err));

// The Workspace's SAS session (sas_prewarm), for the SAS views' header: "SAS session: starting… / ready / not
// signed in / unreachable". ``watch.refresh()`` asks the server (``getArgs()``: {connection, start}) and, while the
// session is starting, asks again every 2.5 s; ``onChange(status)`` redraws.
// ---- Where code runs: SingleStore, SAS Compute, CAS or Python on this computer.
// S2.engineChip(engine, connection): a labelled chip (icon + "SingleStore · prod"; "S2" on narrow widths, the full
// text in the tooltip). S2.runContent(engine, connection) is the inside of a Run button ("Run on SingleStore · prod"),
// S2.runningText(engine) the status line while it runs, S2.pushdownChip(verdict) what reached SingleStore.
const ICONS = {
  s2: '<ellipse cx="12" cy="5.5" rx="7.5" ry="2.8"/><path d="M4.5 5.5v13c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8v-13"/><path d="M4.5 12c0 1.6 3.4 2.8 7.5 2.8s7.5-1.2 7.5-2.8"/>',
  compute: '<rect x="3" y="4" width="18" height="12" rx="2"/><line x1="8" y1="20" x2="16" y2="20"/><line x1="12" y1="16" x2="12" y2="20"/>',
  cas: '<rect x="6.5" y="6.5" width="11" height="11" rx="1.5"/><path d="M9.5 2.5v4M14.5 2.5v4M9.5 17.5v4M14.5 17.5v4M2.5 9.5h4M2.5 14.5h4M17.5 9.5h4M17.5 14.5h4"/>',
  python: '<polyline points="5 16 10 11 5 6"/><line x1="12" y1="18" x2="19" y2="18"/>',
  sparkle: '<path d="M12 3l1.8 5.2L19 10l-5.2 1.8L12 17l-1.8-5.2L5 10l5.2-1.8z"/><path d="M19 15l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z"/>',
  present: '<rect x="3" y="4" width="18" height="12" rx="1.5"/><line x1="12" y1="16" x2="12" y2="20"/><line x1="8" y1="20" x2="16" y2="20"/><path d="M9 10l2 2 4-4"/>',
};
S2.icon = function (name) {
  const s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  s.setAttribute("viewBox", "0 0 24 24"); s.setAttribute("fill", "none"); s.setAttribute("stroke", "currentColor");
  s.setAttribute("stroke-width", "2"); s.setAttribute("stroke-linecap", "round"); s.setAttribute("stroke-linejoin", "round");
  s.setAttribute("aria-hidden", "true");
  s.innerHTML = ICONS[name] ?? ""; // static, trusted markup
  return s;
};
S2.ENGINES = {
  s2: { label: "SingleStore", short: "S2", prep: "on" },
  compute: { label: "SAS Compute", short: "Compute", prep: "in" },
  cas: { label: "CAS", short: "CAS", prep: "in" },
  python: { label: "Python (local)", short: "Python", prep: "in" },
};
// The engine a language runs in: SingleStore SQL on SingleStore; PROC SQL, FedSQL and plain SAS code in SAS Compute;
// FedSQL in CAS in CAS; notebook Python on this computer.
S2.engineOf = (lang) => (lang === "cas" ? "cas" : !lang || lang === "singlestore" || lang === "sql" ? "s2" : lang === "python" ? "python" : "compute");
S2.engineText = (engine, connection) => `${(S2.ENGINES[engine] ?? S2.ENGINES.s2).label}${connection ? ` · ${connection}` : ""}`;
S2.engineChip = function (engine, connection, { title, verb = "Runs" } = {}) {
  const e = S2.ENGINES[engine] ?? S2.ENGINES.s2;
  const full = `${verb} ${e.prep} ${e.label}${connection ? ` (connection ${connection})` : ""}`;
  return S2.h("span", { class: "s2-engine", "data-engine": engine in S2.ENGINES ? engine : "s2", "aria-label": full, title: title ?? full },
    S2.icon(engine), S2.h("span", { class: "long", "aria-hidden": "true" }, e.label, connection ? [" · ", S2.h("span", { class: "conn" }, connection)] : null),
    S2.h("span", { class: "short", "aria-hidden": "true" }, e.short));
};
S2.runText = (engine, connection) => `Run ${(S2.ENGINES[engine] ?? S2.ENGINES.s2).prep} ${S2.engineText(engine, connection)}`;
S2.runContent = function (engine, connection, verb = "Run") {
  const e = S2.ENGINES[engine] ?? S2.ENGINES.s2;
  return [S2.h("span", { class: "long" }, `${verb} ${e.prep} ${e.label}`, connection ? [" · ", S2.h("span", { class: "conn" }, connection)] : null),
    S2.h("span", { class: "short" }, `${verb} · ${e.short}`)];
};
S2.runningText = (engine) => { const e = S2.ENGINES[engine] ?? S2.ENGINES.s2; return `Running ${e.prep} ${e.label}…`; };
const PUSHDOWN = { full: "full", partly: "partial", pulled: "none" };
S2.pushdownChip = function (verdict) {
  if (!PUSHDOWN[verdict]) return null;
  return S2.h("span", { class: "s2-pushdown", "data-v": verdict,
    title: verdict === "full" ? "SingleStore did the work; SAS only received the result."
      : verdict === "partly" ? "Part of the work (e.g. the WHERE clause or the column list) ran in SingleStore; SAS did the rest."
      : "Only a plain table read reached SingleStore: the rows were read into SAS and processed there." },
    "→ pushed down to SingleStore: ", S2.h("b", {}, PUSHDOWN[verdict]));
};
// The active SingleStore and SAS Viya connections (names), read once per page and again after a switch.
// S2.onConnections(fn) calls fn({s2, viya}) now (when known) and after every change.
const activeConn = { s2: undefined, viya: undefined, loading: null, listeners: new Set() };
S2.activeConnections = function (force = false) {
  if (activeConn.loading && !force) return activeConn.loading;
  activeConn.loading = Promise.all([
    S2.callTool("connections_state", {}).then((r) => r.active ?? null).catch(() => null),
    S2.callTool("sas_connections_state", {}).then((r) => r.active ?? null).catch(() => null),
  ]).then(([s2, viya]) => {
    activeConn.s2 = s2; activeConn.viya = viya;
    for (const fn of activeConn.listeners) { try { fn(activeConn); } catch { /* a view's redraw */ } }
    return activeConn;
  });
  return activeConn.loading;
};
S2.onConnections = function (fn) {
  activeConn.listeners.add(fn);
  if (activeConn.s2 !== undefined) fn(activeConn); else if (S2.app) S2.activeConnections();
};
S2.connections = () => activeConn;
window.addEventListener("s2:connection-changed", () => { if (activeConn.loading) S2.activeConnections(true); });
window.addEventListener("s2:sas-connection-changed", () => { if (activeConn.loading) S2.activeConnections(true); });

// "Ask Claude": one name, one style and a small sparkle everywhere (the title says what is asked).
S2.askClaudeButton = function (props = {}, label = "Ask Claude") {
  const { class: cls, ...rest } = props;
  return S2.h("button", { ...rest, class: `s2-btn s2-ask${cls ? ` ${cls}` : ""}` }, S2.icon("sparkle"), label);
};

// A modal dialog over the page: role=dialog + aria-modal, focus moved into it (``focus``: an element or a function
// returning one; else its first field), Tab kept inside, Escape anywhere closes it (unless a field inside already
// handled the key: preventDefault). Returns close(), which also gives the focus back to where it was.
S2.modal = function (panel, { label, onClose, focus } = {}) {
  const before = document.activeElement;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "true");
  if (label) panel.setAttribute("aria-label", label);
  if (!panel.hasAttribute("tabindex")) panel.setAttribute("tabindex", "-1");
  const focusables = () => [...panel.querySelectorAll('button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])')]
    .filter((el) => !el.disabled && el.getClientRects().length > 0);
  const onKey = (e) => {
    if (e.key === "Escape" && !e.defaultPrevented) { e.preventDefault(); e.stopPropagation(); close(); onClose?.(); return; }
    if (e.key !== "Tab") return;
    const els = focusables();
    if (!els.length) { e.preventDefault(); panel.focus(); return; }
    const first = els[0], last = els[els.length - 1];
    if (!panel.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
  };
  // Focus that lands behind the dialog (a click on the page) comes back into it.
  const onFocus = (e) => { if (open && panel.isConnected && !panel.hidden && !panel.contains(e.target)) (focusables()[0] ?? panel).focus(); };
  document.addEventListener("keydown", onKey);
  document.addEventListener("focusin", onFocus);
  let open = true;
  function close() {
    if (!open) return;
    open = false;
    document.removeEventListener("keydown", onKey);
    document.removeEventListener("focusin", onFocus);
    panel.removeAttribute("aria-modal");
    panel.removeAttribute("role");
    if (before && before.isConnected && before !== document.body && typeof before.focus === "function") before.focus();
  }
  const first = () => { const el = typeof focus === "function" ? focus() : focus; (el ?? focusables().find((x) => x.matches("input, select")) ?? focusables()[0] ?? panel).focus(); };
  // The dialog's content may be drawn right after this call (a file browser): focus the panel now, the field next frame.
  panel.focus();
  requestAnimationFrame(() => { if (open && (document.activeElement === panel || !panel.contains(document.activeElement))) first(); });
  return close;
};

// ---- Presenter mode
// One switch in the Workspace (remembered per browser): bigger text (shared.css) and neutral stand-ins for
// identifying metadata in every view: connection names ("Connection A"), hosts and IPs ("host-1"), user names and
// e-mail addresses ("user1"), SAS Viya addresses ("viya-1"). The server hands out the labels (presenter_labels), so a
// value gets the same label in every view. Only the text on screen changes (text, tooltips, labels); the views' data
// and what they send stay real. Not masked: editors (the SQL and code you type) and query results, where only a cell
// that is exactly one of the known values is replaced. Form fields holding such a value are blurred until focused.
// Settings → Names on screen decides per kind (user / host / connection / viya): "presenter" (hidden in presenter mode),
// "always" (hidden also without it) or "never" (always shown in clear text). ``on`` = masking runs (some kind is
// hidden now); ``presenter`` = the Workspace's switch.
const pres = { on: false, presenter: false, hide: { user: "presenter", host: "presenter", connection: "presenter", viya: "presenter" },
  zoom: true, map: new Map(), re: null, pending: new Map(), timer: null, observer: null, ready: null,
  texts: new Map(), attrs: new Map(), fields: new Set() };
const hidden = (kind) => (pres.hide[kind] ?? "presenter") === "always" || (pres.presenter && (pres.hide[kind] ?? "presenter") !== "never");
const MASK_ATTRS = ["title", "aria-label", "placeholder", "alt"];
const NO_MASK = "script, style, textarea, .cm-editor, [data-s2-nomask]";
const RX_EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/g;
const RX_IP = /(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])/g;
const RX_FQDN = /(?<![\w.@-])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+\.(?:com|net|org|io|local|internal|cloud|corp|lan|intra|no|se|dk|fi|uk|de|fr|nl|eu|us|ca|au|ch|be|at|it|es|pl|biz|info|dev|app|ai)(?![\w-])/gi;
const PUBLIC_HOSTS = /(^|\.)(singlestore\.com|singlestore\.io|documentation\.sas\.com|support\.sas\.com|communities\.sas\.com|github\.com|microsoft\.com|python\.org|pypi\.org|jupyter\.org|anthropic\.com|claude\.ai)$/i;
const LOCAL_IP = /^(127\.0\.0\.1|0\.0\.0\.0|255\.255\.255\.255)$/;
// host:port where the host isn't a domain name (Kubernetes service names, short host names): "node-x.svc-y:3306".
const RX_HOSTPORT = /(?<![\w.@/-])([a-z0-9](?:[a-z0-9.-]*[a-z0-9])?)(?=:\d{2,5}(?!\d))/gi;
const IS_LABEL = /^(host|viya)-\d+$|^user\d+$/i;
const escRe = (t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
function presLabel(value, kind) {
  const k = pres.map.get(value.toLowerCase());
  if (k) return hidden(k.kind) ? k.label : value;
  if (!hidden(kind)) return value;
  pres.pending.set(value.toLowerCase(), { value, kind });
  clearTimeout(pres.timer);
  pres.timer = setTimeout(fetchLabels, 40);
  return "•••";
}
function maskString(s, exact) {
  if (!s || !/[A-Za-z0-9]/.test(s)) return s;
  if (exact) {
    const k = pres.map.get(s.trim().toLowerCase());
    return k && hidden(k.kind) ? s.replace(s.trim(), k.label) : s;
  }
  let out = pres.re ? s.replace(pres.re, (m) => { const k = pres.map.get(m.toLowerCase()); return k && hidden(k.kind) ? k.label : m; }) : s;
  out = out.replace(RX_EMAIL, (m) => presLabel(m, "user"));
  out = out.replace(RX_IP, (m) => (LOCAL_IP.test(m) ? m : presLabel(m, "host")));
  out = out.replace(RX_FQDN, (m) => (PUBLIC_HOSTS.test(m) ? m : presLabel(m, "host")));
  out = out.replace(RX_HOSTPORT, (m) => (IS_LABEL.test(m) || /^localhost$/i.test(m) || !/[.-]/.test(m) || !/[a-z]/i.test(m.replace(/^\d{4}-\d\d-\d\dT/i, "")) ? m : presLabel(m, "host")));
  return out;
}
function setHide(names) {
  if (!names) return;
  for (const k of Object.keys(pres.hide)) if (names[k]) pres.hide[k] = names[k];
  if ("presenter_zoom" in names) pres.zoom = Boolean(names.presenter_zoom);
}
function setLabels(items) {
  for (const x of items ?? []) pres.map.set(String(x.value).toLowerCase(), x);
  const terms = [...pres.map.values()].map((x) => x.value).sort((a, b) => b.length - a.length);
  // Whole words, where _ also separates: "db_jonas_1572b" names a user too.
  pres.re = terms.length ? new RegExp(`(?<![A-Za-z0-9])(?:${terms.map(escRe).join("|")})(?![A-Za-z0-9])`, "gi") : null;
}
async function fetchLabels() {
  const values = [...pres.pending.values()];
  pres.pending.clear();
  try { const r = await S2.callTool("presenter_labels", values.length ? { values } : {}); setHide(r.names); setLabels(r.labels); }
  catch { return; }
  if (pres.on) remaskAll();
}
const skipped = (el) => !el || Boolean(el.closest(NO_MASK));
function maskText(node) {
  const parent = node.parentElement;
  if (skipped(parent)) return;
  const rec = pres.texts.get(node);
  const orig = rec && node.data === rec.masked ? rec.orig : node.data;
  const masked = maskString(orig, Boolean(parent.closest("[data-s2-data]")));
  if (masked !== orig) {
    pres.texts.set(node, { orig, masked });
    if (node.data !== masked) node.data = masked;
  } else if (rec) pres.texts.delete(node);
}
function maskAttr(el, name) {
  const v = el.getAttribute(name);
  if (v == null || skipped(el)) return;
  let recs = pres.attrs.get(el);
  const rec = recs?.[name];
  const orig = rec && v === rec.masked ? rec.orig : v;
  const masked = maskString(orig, Boolean(el.closest("[data-s2-data]")));
  if (masked !== orig) {
    if (!recs) pres.attrs.set(el, (recs = {}));
    recs[name] = { orig, masked };
    if (v !== masked) el.setAttribute(name, masked);
  } else if (rec) delete recs[name];
}
function maskField(el) {
  if (el.closest(".cm-editor") || ["password", "checkbox", "radio", "number"].includes(el.type)) return;
  const v = el.value ?? "";
  const hit = Boolean(v) && maskString(v, false) !== v;
  el.classList.toggle("s2-masked-field", hit);
  if (hit) pres.fields.add(el); else pres.fields.delete(el);
}
function maskTree(root) {
  if (root.nodeType === Node.TEXT_NODE) { maskText(root); return; }
  if (root.nodeType !== Node.ELEMENT_NODE || root.closest(NO_MASK)) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_ELEMENT | NodeFilter.SHOW_TEXT, {
    acceptNode: (n) => (n.nodeType === Node.ELEMENT_NODE && n.matches(NO_MASK) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  for (let n = walker.currentNode; n; n = walker.nextNode()) {
    if (n.nodeType === Node.TEXT_NODE) { maskText(n); continue; }
    for (const a of MASK_ATTRS) if (n.hasAttribute(a)) maskAttr(n, a);
    if (n.tagName === "INPUT") maskField(n);
  }
}
function remaskAll() {
  for (const [node, rec] of [...pres.texts]) {
    if (!node.isConnected) { pres.texts.delete(node); continue; }
    if (node.data === rec.masked) { pres.texts.delete(node); node.data = rec.orig; }
  }
  for (const [el, recs] of [...pres.attrs]) {
    if (!el.isConnected) { pres.attrs.delete(el); continue; }
    for (const [name, rec] of Object.entries(recs)) if (el.getAttribute(name) === rec.masked) { delete recs[name]; el.setAttribute(name, rec.orig); }
  }
  if (document.body) maskTree(document.body);
}
function unmaskAll() {
  for (const [node, rec] of pres.texts) if (node.data === rec.masked) node.data = rec.orig;
  for (const [el, recs] of pres.attrs) for (const [name, rec] of Object.entries(recs)) if (el.getAttribute(name) === rec.masked) el.setAttribute(name, rec.orig);
  for (const el of pres.fields) el.classList.remove("s2-masked-field");
  pres.texts.clear(); pres.attrs.clear(); pres.fields.clear();
}
function onPresInput(e) { if (pres.on && e.target?.tagName === "INPUT") maskField(e.target); }
function onPresMutations(records) {
  for (const r of records) {
    if (r.type === "characterData") maskText(r.target);
    else if (r.type === "attributes") maskAttr(r.target, r.attributeName);
    else for (const n of r.addedNodes) maskTree(n);
  }
}
const anyHidden = () => Object.keys(pres.hide).some(hidden);
function startMasking() {
  const root = document.documentElement;
  pres.on = true;
  root.dataset.s2Masking = "";
  // Nothing identifying shows before the labels are in (one local call): the page is hidden until then.
  root.dataset.presenterLoading = "";
  const show = () => { delete root.dataset.presenterLoading; };
  const failsafe = setTimeout(show, 3000);
  pres.observer = new MutationObserver(onPresMutations);
  pres.observer.observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: MASK_ATTRS });
  document.addEventListener("input", onPresInput, true);
  if (document.body) maskTree(document.body);  // e-mails, IPs and host names at once
  pres.ready = (async () => {
    try { const r = await S2.callTool("presenter_labels", {}); setHide(r.names); setLabels(r.labels); } catch { /* e-mails, IPs and host names only */ }
    applyNames();
    if (pres.on) remaskAll();
    clearTimeout(failsafe); show();
  })();
}
function stopMasking() {
  const root = document.documentElement;
  pres.on = false;
  delete root.dataset.s2Masking;
  delete root.dataset.presenterLoading;
  pres.observer?.disconnect(); pres.observer = null;
  document.removeEventListener("input", onPresInput, true);
  unmaskAll();
  pres.ready = null;
}
// Masking follows the presenter switch and Settings → Names on screen; bigger text only in presenter mode.
function applyNames() {
  const root = document.documentElement;
  if (pres.presenter) root.dataset.presenter = ""; else delete root.dataset.presenter;
  if (pres.presenter && !pres.zoom) root.dataset.presenterNozoom = ""; else delete root.dataset.presenterNozoom;
  const want = anyHidden();
  if (want && !pres.on) startMasking();
  else if (!want && pres.on) stopMasking();
  else if (pres.on) { unmaskAll(); if (document.body) maskTree(document.body); }
}
S2.presenter = {
  get on() { return pres.on; },
  // What the screen shows for this text (the text itself when nothing is hidden).
  mask: (text) => (pres.on ? maskString(String(text ?? ""), false) : text),
  // Resolves once the labels are in and the page is masked.
  ready: () => pres.ready ?? Promise.resolve(),
  set(on) {
    on = Boolean(on);
    if (on === pres.presenter) return;
    pres.presenter = on;
    applyNames();
  },
  // Settings → Names on screen ({user, host, connection, viya: presenter | always | never, presenter_zoom}).
  configure(names) { setHide(names); applyNames(); },
};
// Names "always hidden" apply without presenter mode too: read the choice once the view is connected.
S2.loadNameSettings = async function () {
  try { const r = await S2.callTool("presenter_labels", { config_only: true }); S2.presenter.configure(r.names); } catch { /* defaults */ }
};

const SAS_SESSION = {
  starting: ["info", "starting…"], ready: ["ok", "ready"], idle: ["plain", "starts with the first run"],
  off: ["plain", "starts with the first run"], not_signed_in: ["warn", "not signed in"],
  unreachable: ["warn", "SAS Viya unreachable"], error: ["err", "couldn't start"],
};
S2.sasSessionBadge = function (st) {
  if (!st?.state) return null;
  let [kind, text] = SAS_SESSION[st.state] ?? ["plain", st.state];
  const secs = (ms) => `${Math.round(ms / 1000)} s`;
  // Starting: how long it has taken so far (a cold Compute session takes ~20 s), from the server's start time or,
  // when a view's own call starts the session, from when that call began.
  if (st.state === "starting" && st.started) text = `starting… ${Math.max(0, Math.round(Date.now() / 1000 - st.started))} s`;
  const title = st.state === "ready"
    ? `The SAS session${st.connection ? ` on ${st.connection}` : ""} is running${st.ms ? ` (started in the background in ${secs(st.ms)})` : ""}`
      + `${st.startup_errors ? `; the startup code had ${st.startup_errors} error(s)` : ""}.`
    : st.state === "starting" ? "Starting the SAS session in the background (SingleStore library and startup code included): the first run waits for it, not for a new one."
    : st.note || (st.state === "idle" || st.state === "off" ? "No SAS session yet: the first SAS run starts one." : "");
  return S2.h("span", { class: `s2-badge ${kind} s2-sas-session`, "data-state": st.state, title }, `SAS session: ${text}`);
};
// ``watch.busy(on)``: the view's own call is starting the session (loading the SAS libraries): the badge says
// "starting…" too, not "starts with the first run" next to the tree's "Starting the SAS session…" (C-3: one state
// for both). While starting, the badge's seconds tick every second.
S2.sasSessionWatch = function (getArgs, onChange) {
  let timer = null, tick = null, seq = 0, busySince = null, server = null;
  const watch = { status: null };
  const shown = () => {
    if (busySince && (!server || ["idle", "off", "starting"].includes(server.state)))
      return { ...(server ?? {}), state: "starting", started: server?.state === "starting" && server.started ? server.started : busySince };
    return server;
  };
  const show = () => {
    watch.status = shown();
    onChange(watch.status);
    clearInterval(tick); tick = null;
    if (watch.status?.state === "starting") tick = setInterval(() => { if (!S2.isHidden()) onChange(watch.status); }, 1000);
  };
  watch.refresh = async function () {
    clearTimeout(timer); timer = null;
    const mine = ++seq;
    let st = null;
    try { st = await S2.callTool("sas_prewarm", getArgs()); } catch { st = null; }
    if (mine !== seq) return;
    server = st;
    show();
    if (watch.status?.state === "starting") timer = setTimeout(() => watch.refresh(), 2500);
  };
  watch.busy = function (on) {
    busySince = on ? (busySince ?? Date.now() / 1000) : null;
    show();
    watch.refresh();
  };
  return watch;
};

S2.isNumericColumn = function (rows, col) {
  let seen = 0;
  for (const row of rows) {
    const v = row[col];
    if (v == null || v === "") continue;
    if (typeof v === "number") { seen++; continue; }
    if (typeof v === "string" && /^-?\d+(\.\d+)?([eE][+-]?\d+)?$/.test(v.trim())) { seen++; continue; }
    return false;
  }
  return seen > 0;
};

S2.cellText = (v) => (v == null ? "NULL" : typeof v === "object" ? JSON.stringify(v) : String(v));

// A query result's number as shown in a grid (V-5): the raw text with the locale's thousands separator (and decimal
// mark) put in, every digit kept (a BIGINT or DECIMAL beyond a double's precision stays exact). Copy and Export CSV use
// the raw value; the cell's title shows it too. ``group`` false leaves out the separators (years, ids).
let numParts = null;
S2.cellNumber = function (v, group = true) {
  const s = typeof v === "number" ? String(v) : String(v ?? "").trim();
  const m = /^(-?)(\d+)(\.\d+)?$/.exec(s);
  if (!m) return S2.cellText(v);
  if (!numParts) {
    const parts = new Intl.NumberFormat(undefined).formatToParts(12345.6);
    numParts = { group: parts.find((p) => p.type === "group")?.value ?? ",", decimal: parts.find((p) => p.type === "decimal")?.value ?? "." };
  }
  const int = group ? m[2].replace(/\B(?=(\d{3})+(?!\d))/g, numParts.group) : m[2];
  return `${m[1]}${int}${m[3] ? numParts.decimal + m[3].slice(1) : ""}`;
};
// Ctrl+C on a selection in a result grid copies the raw values (a cell's title holds its raw text when the cell shows
// a formatted number), tab-separated, without the "#" column; a selection inside one text cell copies as usual.
S2.rawCopy = function (container) {
  container.addEventListener("copy", (e) => {
    const sel = document.getSelection();
    if (!sel || sel.isCollapsed) return;
    const lines = [];
    let cells = 0, onlyText = true;
    for (const tr of container.querySelectorAll("tr")) {
      if (!sel.containsNode(tr, true)) continue;
      const tds = [...tr.children].filter((c) => !c.classList.contains("s2-rn") && !c.classList.contains("qg-rn") && sel.containsNode(c, true));
      if (!tds.length) continue;
      cells += tds.length;
      if (tds.some((c) => c.classList.contains("num"))) onlyText = false;
      lines.push(tds.map((c) => (c.tagName === "TH" ? c.firstChild?.textContent ?? c.textContent : c.getAttribute("title") ?? c.textContent)).join("\t"));
    }
    if (!lines.length || (cells === 1 && onlyText)) return;
    e.clipboardData.setData("text/plain", lines.join("\n"));
    e.preventDefault();
  });
  return container;
};
// Columns whose numbers read better without separators: years, ids, codes, keys, zip codes.
S2.plainNumberColumn = (name) => /(^|[_\s.])(id|year|yr|code|zip|key|port|pid|lsn)$|^(id|year|yr)|year$|Id$|ID$/.test(String(name));

// Basic sortable table. opts.onRowClick(row) optional; opts.render[col](value,row) optional.
// Query results: opts.rowNumbers adds a "#" column (the row's place as shown); opts.formatNumbers shows numeric
// columns with thousands separators (S2.cellNumber; the title keeps the raw value).
// For a result that arrives in pages: the returned element has appendRows(rows) (adds rows at the end, or
// re-sorts when sorted), and opts.beforeSort() (async, optional) runs before a sort, e.g. to load every row.
S2.dataTable = function (columns, rows, opts = {}) {
  rows = [...rows];
  const numeric = Object.fromEntries(columns.map((c) => [c, S2.isNumericColumn(rows, c)]));
  let sortCol = null;
  let sortDir = 1;
  const tbody = S2.h("tbody");
  const grouped = Object.fromEntries(columns.map((c) => [c, !S2.plainNumberColumn(c)]));
  const show = (col, v) => (opts.formatNumbers && numeric[col] && v != null && v !== "" ? S2.cellNumber(v, grouped[col]) : S2.cellText(v));
  const headCells = columns.map((col) =>
    S2.h("th", {
      class: `sortable${numeric[col] ? " num" : ""}`, title: col,
      onclick: async () => {
        if (opts.beforeSort) await opts.beforeSort();
        sortDir = sortCol === col ? -sortDir : 1; sortCol = col; draw();
      },
    }, col, S2.h("span", { class: "s2-sort" })));
  const compare = (a, b) => {
    const x = a[sortCol], y = b[sortCol];
    if (x == null && y == null) return 0;
    if (x == null) return 1;
    if (y == null) return -1;
    if (numeric[sortCol]) return (Number(x) - Number(y)) * sortDir;
    return String(x).localeCompare(String(y), undefined, { numeric: true }) * sortDir;
  };
  const tr = (row, i) => S2.h("tr", {
    style: opts.onRowClick ? { cursor: "pointer" } : null,
    onclick: opts.onRowClick ? () => opts.onRowClick(row) : null,
  }, opts.rowNumbers ? S2.h("td", { class: "num s2-rn", "aria-hidden": "true" }, String(i + 1)) : null, columns.map((col) => {
    const v = row[col];
    const custom = opts.render?.[col];
    return S2.h("td", { class: `${numeric[col] ? "num" : ""}${v == null ? " null" : ""}`, title: S2.cellText(v) },
      custom ? custom(v, row) : show(col, v));
  }));
  function draw() {
    const sorted = sortCol ? [...rows].sort(compare) : rows;
    headCells.forEach((th, i) => {
      th.querySelector(".s2-sort").textContent = columns[i] === sortCol ? (sortDir > 0 ? "▲" : "▼") : "";
    });
    tbody.replaceChildren(...sorted.map(tr));
  }
  draw();
  const rnHead = opts.rowNumbers ? S2.h("th", { class: "num s2-rn", title: "Row number" }, "#") : null;
  // opts.data: the rows are query results (presenter mode replaces only cells that are exactly a known value).
  const wrap = S2.h("div", { class: "s2-table-wrap", style: { maxHeight: opts.maxHeight ?? "420px" }, "data-s2-data": opts.data ? "" : null },
    S2.h("table", { class: "s2-table" }, S2.h("thead", {}, S2.h("tr", {}, rnHead, headCells)), tbody));
  wrap.appendRows = (more) => {
    if (!more?.length) return;
    const start = rows.length;
    rows.push(...more);
    if (sortCol) draw();
    else tbody.append(...more.map((row, i) => tr(row, start + i)));
  };
  wrap.rowCount = () => rows.length;
  if (opts.formatNumbers) S2.rawCopy(wrap);
  return wrap;
};

// File browser shared by the SQL Editor, the Notebook and the Security script basket: folders to
// navigate, shortcuts (SQL folder, Documents, Desktop, Downloads, Home) and
// the files of one kind. Server side: files_browse (folders inside the
// user's home folder and SINGLESTORE_MCP_FILE_ROOTS).
//   S2.fileBrowser(container, { kind: "sql"|"notebook", mode: "open"|"save",
//     start, name, onOpen(path, file), onSave(path, overwrite, listing) -> {exists}, onClose, extra: [buttons] })
// Other places (SAS Content / SAS Server, see S2.fileLocations) pass their own
//   list(path, showAll) -> listing (files_browse's shape), storageKey, showAll (an "All files" box),
//   mkdir(parent, name) (a "New folder" button) and empty (text for an empty folder).
// Rename / Delete (kind "sql" and "notebook", and SAS Viya listings, which say `manage`): one item at a time in
// the folder shown, deleting a folder only when it's empty and after typing its name; files_rename / files_delete
// or viya_files_rename / viya_files_delete. Afterwards S2.filesChanged tells the editors that have the file open
// ({from, to, folder}; opts.onChanged(result) too). opts.manage = false turns it off.
S2.fileBrowser = function (box, opts) {
  const { h } = S2;
  box.classList.add("s2-fb");
  const key = opts.storageKey ?? `s2-browse-${opts.kind}`;
  let listing = null, error = null, allFiles = false, loading = false;
  let folder = opts.start || (() => { try { return localStorage.getItem(key); } catch { return null; } })() || null;
  const filter = h("input", { class: "s2-input", type: "search", placeholder: "Filter…", "aria-label": "Filter", oninput: () => draw() });
  const nameInput = opts.mode === "save"
    ? h("input", { class: "s2-input", value: opts.name || "", spellcheck: false, "aria-label": "File name",
        onkeydown: (e) => { if (e.key === "Enter") save(false); if (e.key === "Escape") { e.preventDefault(); opts.onClose?.(); } } })
    : null;
  const message = h("div", { class: "row" });
  const ago = (t) => { const s = Date.now() / 1000 - t; return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 129600 ? `${Math.round(s / 3600)} h ago` : new Date(t * 1000).toLocaleDateString(); };
  const sep = () => (listing?.path?.includes("\\") ? "\\" : "/");
  const errText = (e) => String(e?.message ?? e).replace(/^Error executing tool [\w-]+:\s*/, "");
  const baseName = (p) => String(p ?? "").split(/[\\/]/).pop();
  const warn = (text, ...buttons) => message.replaceChildren(h("span", { class: "warn" }, text), ...buttons,
    h("button", { class: "s2-btn ghost", onclick: () => message.replaceChildren() }, buttons.length ? "Cancel" : "OK"));
  const canManage = () => Boolean(listing) && (opts.manage ?? (opts.list ? listing.manage === true : ["sql", "notebook"].includes(opts.kind)));

  // Only the latest navigation counts: a slower answer for a folder clicked earlier (e.g. My Folder, then a folder
  // in it before My Folder had loaded) must not replace the list afterwards.
  let navSeq = 0;
  async function go(path) {
    const mine = ++navSeq;
    loading = true;
    draw();
    try {
      const res = opts.list ? await opts.list(path, allFiles) : await S2.callTool("files_browse", { path, kind: opts.kind });
      if (mine !== navSeq) return;
      listing = res;
      folder = listing.path; error = null;
      try { localStorage.setItem(key, folder); } catch {}
    } catch (e) {
      if (mine !== navSeq) return;
      error = errText(e);
      if (!listing && path) return go(null);  // remembered folder gone: start at the SQL folder
    }
    loading = false;
    filter.value = "";
    draw();
  }
  function newFolder() {
    const input = h("input", { class: "s2-input", placeholder: "Folder name", spellcheck: false, "aria-label": "New folder name",
      onkeydown: (e) => { if (e.key === "Enter") create(); if (e.key === "Escape") { e.preventDefault(); message.replaceChildren(); } } });
    async function create() {
      const name = input.value.trim();
      if (!name || !listing) return;
      message.replaceChildren(h("span", { class: "s2-spinner" }), ` Creating ${name}…`);
      try {
        const res = await opts.mkdir(listing.path, name);
        message.replaceChildren();
        go(res?.path ?? listing.path);
      } catch (e) {
        message.replaceChildren(h("span", { class: "warn" }, `Couldn't create the folder: ${errText(e)}`));
      }
    }
    message.replaceChildren(input, h("button", { class: "s2-btn", onclick: create }, "Create folder"),
      h("button", { class: "s2-btn ghost", onclick: () => message.replaceChildren() }, "Cancel"));
    input.focus();
  }
  // Rename / Delete: the tool of the listing's location; a file's listed modified time lets the server refuse a
  // file changed since (conflict).
  function manageCall(op, item, extra = {}) {
    const viya = listing.location;
    const args = viya ? { location: viya, path: item.path, ...extra } : { path: item.path, kind: opts.kind, ...extra };
    if (!item.folder && item.modified) args.expected_modified = item.modified;
    return S2.callTool(viya ? `viya_files_${op}` : `files_${op}`, args);
  }
  function refused(res, item, verb) {
    const who = [res.modified_by && `by ${res.modified_by}`, res.modified && ago(res.modified)].filter(Boolean).join(", ");
    if (res.exists) warn(`${baseName(res.new_path)} already exists here: pick another name.`);
    else if (res.conflict) warn(`${item.name} changed since the list was read${who ? ` (${who})` : ""}: nothing ${verb}.`,
      h("button", { class: "s2-btn", onclick: () => { message.replaceChildren(); go(listing.path); } }, "Refresh"));
    else if (res.not_empty) warn(`${item.name} isn't empty: only empty folders can be deleted here.`);
    else message.replaceChildren();
  }
  function changed(res, text) {
    message.replaceChildren();
    S2.toast(text, "ok");
    S2.filesChanged({ from: res.from_ref, to: res.renamed ? res.to_ref : null, folder: Boolean(res.folder),
      ...(res.version ? { version: res.version, old_version: res.old_version } : {}) });
    opts.onChanged?.(res);
    go(listing.path);
  }
  function startRename(item) {
    const what = item.folder ? "folder" : "file";
    const input = h("input", { class: "s2-input", value: item.name, spellcheck: false, "aria-label": `New name for ${item.name}`,
      onkeydown: (e) => { if (e.key === "Enter") rename(); if (e.key === "Escape") { e.preventDefault(); message.replaceChildren(); } } });
    async function rename() {
      const name = input.value.trim();
      if (!name || name === item.name) { message.replaceChildren(); return; }
      message.replaceChildren(h("span", { class: "s2-spinner" }), ` Renaming ${item.name}…`);
      try {
        const res = await manageCall("rename", item, { new_name: name });
        if (res.renamed) changed(res, `Renamed ${item.name} to ${baseName(res.new_path)}`);
        else refused(res, item, "renamed");
      } catch (e) { warn(`Couldn't rename ${item.name}: ${errText(e)}`); }
    }
    message.replaceChildren(h("span", { class: "s2-small" }, `Rename ${what} ${item.name} to`), input,
      h("button", { class: "s2-btn primary", onclick: rename }, "Rename"),
      h("button", { class: "s2-btn ghost", onclick: () => message.replaceChildren() }, "Cancel"));
    input.focus();
    const dot = item.folder ? -1 : item.name.lastIndexOf(".");
    try { input.setSelectionRange(0, dot > 0 ? dot : item.name.length); } catch {}
  }
  function startDelete(item) {
    async function remove() {
      message.replaceChildren(h("span", { class: "s2-spinner" }), ` Deleting ${item.name}…`);
      try {
        const res = await manageCall("delete", item);
        if (res.deleted) changed(res, `Deleted ${item.name}`);
        else refused(res, item, "deleted");
      } catch (e) { warn(`Couldn't delete ${item.name}: ${errText(e)}`); }
    }
    const where = listing.label ? ` from ${listing.label}` : "";
    if (!item.folder) {
      const btn = h("button", { class: "s2-btn danger", onclick: remove }, "Delete");
      warn(`Delete ${item.name}${where}? This can't be undone.`, btn);
      btn.focus();
      return;
    }
    // A folder: type its name to confirm (and it must be empty).
    const btn = h("button", { class: "s2-btn danger", disabled: true, onclick: remove }, "Delete folder");
    const input = h("input", { class: "s2-input", spellcheck: false, placeholder: item.name, "aria-label": `Type ${item.name} to confirm`,
      oninput: () => { btn.disabled = input.value !== item.name; },
      onkeydown: (e) => { if (e.key === "Enter" && input.value === item.name) remove(); if (e.key === "Escape") { e.preventDefault(); message.replaceChildren(); } } });
    warn(`Delete the empty folder ${item.name}${where}? Type its name to confirm:`, input, btn);
    input.focus();
  }
  async function save(overwrite) {
    let name = nameInput.value.trim();
    if (!name) return;
    const base = listing.path.endsWith(sep()) ? listing.path : `${listing.path}${sep()}`;
    const full = /^([a-zA-Z]:[\/]|[\/])/.test(name) ? name : `${base}${name}`;
    message.replaceChildren(h("span", { class: "s2-spinner" }), " Saving…");
    try {
      const res = await opts.onSave(full, overwrite, listing);
      if (res?.exists) {
        message.replaceChildren(h("span", { class: "warn" }, `${name} already exists here.`),
          h("button", { class: "s2-btn", onclick: () => save(true) }, "Replace it"),
          h("button", { class: "s2-btn ghost", onclick: () => message.replaceChildren() }, "Pick another name"));
      } else message.replaceChildren();
    } catch (e) {
      message.replaceChildren(h("span", { class: "warn" }, `Couldn't save: ${errText(e)}`));
    }
  }
  function row(btn, item) {
    if (!canManage()) return btn;
    return h("div", { class: "s2-fb-row" }, btn, h("span", { class: "s2-fb-acts" },
      h("button", { class: "s2-btn ghost", title: `Rename ${item.name}`, "aria-label": `Rename ${item.name}`, onclick: () => startRename(item) }, "Rename"),
      h("button", { class: "s2-btn ghost danger", title: item.folder ? `Delete ${item.name} (only an empty folder)` : `Delete ${item.name}`,
        "aria-label": `Delete ${item.name}`, onclick: () => startDelete(item) }, "Delete")));
  }
  function draw() {
    // replaceChildren() detaches the filter and drops its focus: remember it (and the caret) and put it back,
    // so typing in the filter doesn't jump to the file name.
    const filterFocused = document.activeElement === filter;
    const caret = filterFocused ? filter.selectionStart : null;
    const q = filter.value.trim().toLowerCase();
    const match = (n) => !q || n.toLowerCase().includes(q);
    const items = [];
    if (listing?.parent) items.push(h("button", { class: "item", onclick: () => go(listing.parent) }, h("span", { class: "n" }, "↑ .."), h("span", { class: "m" }, "up")));
    for (const f of listing?.folders ?? []) if (match(f.name)) items.push(row(h("button", { class: "item", onclick: () => go(f.path) }, h("span", { class: "n" }, `📁 ${f.name}`), h("span", { class: "m" }, "")), { ...f, folder: true }));
    for (const f of listing?.files ?? []) if (match(f.name)) items.push(row(h("button", { class: "item",
      title: f.path,
      onclick: () => (opts.mode === "open" ? opts.onOpen(f.path, f) : (nameInput.value = f.name, nameInput.focus())),
      ondblclick: () => (opts.mode === "save" ? save(false) : null) },
      h("span", { class: "n" }, `${opts.kind === "notebook" ? "📓" : "📄"} ${f.name}`), h("span", { class: "m" }, [f.size != null ? S2.fmt.bytes(f.size) : null, f.modified ? ago(f.modified) : null].filter(Boolean).join(" · "))), f));
    const empty = opts.empty ?? `No ${opts.kind === "notebook" ? ".ipynb" : ".sql"} files or folders here`;
    if (!items.length) items.push(h("div", { class: "item m" }, error ?? (listing ? (q ? "Nothing matches" : allFiles ? "No files or folders here" : empty) : "Loading…")));
    const shortcuts = (listing?.shortcuts ?? []).map((s) => h("button", { class: `s2-btn ghost${s.path === listing?.path ? " primary" : ""}`, title: s.path, onclick: () => go(s.path) }, s.label));
    box.replaceChildren(...[
      h("div", { class: "row" }, h("strong", {}, opts.mode === "open" ? "Open" : "Save as"), ...shortcuts, ...(opts.mode === "open" ? opts.extra ?? [] : []), h("span", { class: "s2-spacer" }),
        h("button", { class: "s2-btn ghost", onclick: () => opts.onClose?.() }, opts.mode === "open" ? "Close" : "Cancel")),
      h("div", { class: "row" }, h("span", { class: "s2-muted", title: listing?.path ?? "", style: { fontFamily: "var(--s2-mono)", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", maxWidth: "60%" } }, listing?.path ?? "…"), filter,
        loading && listing ? h("span", { class: "s2-spinner", title: "Loading…" }) : null,
        opts.showAll ? h("label", { class: "s2-small", title: "Show every file, not only the ones this editor opens" },
          h("input", { type: "checkbox", checked: allFiles, onchange: (e) => { allFiles = e.target.checked; go(listing?.path ?? folder); } }), " All files") : null,
        opts.mkdir && listing ? h("button", { class: "s2-btn ghost", title: "Create a folder here", onclick: newFolder }, "New folder") : null),
      h("div", { class: "list" }, ...items),
      nameInput ? h("div", { class: "row" }, nameInput, h("button", { class: "s2-btn primary", onclick: () => save(false) }, "Save"), ...(opts.mode === "save" ? opts.extra ?? [] : [])) : null,
      error && listing ? h("div", { class: "row" }, h("span", { class: "warn" }, error)) : null,
      message].filter(Boolean));
    if (filterFocused) {
      filter.focus();
      try { filter.setSelectionRange(caret, caret); } catch {}
    } else if (nameInput && !box.contains(document.activeElement)) nameInput.focus();
  }
  draw();
  go(folder);
};

// Where a file lives: this computer, SAS Content or the SAS server (the active SAS Viya connection).
S2.FILE_LOCATIONS = [
  { id: "local", label: "This computer", title: "Files on this computer (the SQL folder and your user folder)" },
  { id: "content", label: "SAS Content", title: "SAS Content on the active SAS Viya connection: My Folder, Public and other folders you can see" },
  { id: "server", label: "SAS Server", title: "The SAS Compute server's file system (as in SAS Studio's SAS Server), through the Workspace's SAS session" },
];
// "content" / "server" for a SAS Viya file ref, else null; refPath: the path inside the location.
S2.viyaLocation = (p) => (/^sas-content:\/\//.test(p ?? "") ? "content" : /^sas-server:\/\//.test(p ?? "") ? "server" : null);
S2.refPath = (p) => String(p ?? "").replace(/^sas-(content|server):\/\/[^/]*/, "");

// Open / Save as with a location bar (This computer / SAS Content / SAS Server) above S2.fileBrowser, as in the SQL
// Editor. A file on Viya is named by its ref (sas-content://<connection>/<path>).
//   S2.fileLocations(container, { kind: "sql"|"notebook", mode: "open"|"save", name, start (path or ref of the open
//     file), onOpen(pathOrRef, file), onSave(pathOrRef, overwrite, location) -> {exists}, onClose, onChanged,
//     extra(location) -> [buttons] })
S2.fileLocations = function (box, opts) {
  const { h } = S2;
  const key = `s2-file-loc-${opts.kind}`;
  const dirOf = (p) => (p ? p.replace(/[\\/][^\\/]*$/, "") : null);
  const remembered = () => { try { return localStorage.getItem(key); } catch { return null; } };
  const startLoc = S2.viyaLocation(opts.start) ?? (opts.start ? "local" : null) ?? remembered() ?? "local";
  function show(loc) {
    if (!S2.FILE_LOCATIONS.some((l) => l.id === loc)) loc = "local";
    try { localStorage.setItem(key, loc); } catch {}
    const browser = h("div", { class: "s2-fb-browser" });
    const bar = h("div", { class: "row s2-fb-locs", role: "tablist", "aria-label": "Location" },
      S2.FILE_LOCATIONS.map((l) => h("button", { class: `s2-btn ghost${l.id === loc ? " primary" : ""}`, role: "tab", "aria-selected": String(l.id === loc),
        title: l.title, onclick: () => show(l.id) }, l.label)));
    box.replaceChildren(bar, browser);
    const extra = opts.extra?.(loc) ?? [];
    const common = { kind: opts.kind, mode: opts.mode, name: opts.name, onClose: opts.onClose, onChanged: opts.onChanged };
    if (loc === "local") {
      S2.fileBrowser(browser, { ...common, start: S2.viyaLocation(opts.start) ? null : dirOf(opts.start),
        onOpen: (path, f) => opts.onOpen(path, f), onSave: (path, overwrite) => opts.onSave(path, overwrite, "local"), extra });
      return;
    }
    const exts = opts.kind === "notebook" ? ".ipynb" : ".sql or .sas";
    S2.fileBrowser(browser, {
      ...common, storageKey: `s2-browse-viya-${loc}${opts.kind === "sql" ? "" : `-${opts.kind}`}`,
      start: S2.viyaLocation(opts.start) === loc ? dirOf(S2.refPath(opts.start)) : null,
      showAll: true, empty: `No ${exts} files or folders here`,
      list: (path, all) => S2.callTool("viya_files_browse", { location: loc, path, show_all: all, kind: opts.kind }),
      mkdir: opts.mode === "save" ? (parent, name) => S2.callTool("viya_files_mkdir", { location: loc, parent, name }) : null,
      onOpen: (path, f) => opts.onOpen(f?.ref ?? path, f),
      onSave: (path, overwrite, listing) => opts.onSave(listing.ref_prefix + path, overwrite, loc),
      extra: [...extra, ...(S2.embedded() ? [h("button", { class: "s2-btn ghost", title: "Sign in to SAS Viya or switch the active SAS Viya connection", onclick: () => S2.openView("connections") }, "Connections…")] : [])],
    });
  }
  show(startLoc);
};

// SQL scripts handed over, never run (the Security view's script basket, the Schema Explorer's reshard script):
// Copy SQL / Open in SQL Editor / Save as .sql… with the same wording and behaviour everywhere.
//   S2.scriptButtons((what) => …) -> the three buttons; what = "copy" | "open" | "save"
//   S2.openScriptInEditor(sql) -> a new SQL Editor tab holding the script (not run); throws on failure
//   S2.scriptSaveBox({ name, sql, onClose }) -> the file browser (This computer / SAS Content / SAS Server) in save
//     mode; an existing file is only replaced after "Replace it"
S2.scriptButtons = function (onAction) {
  const { h } = S2;
  return [
    h("button", { class: "s2-btn", onclick: () => onAction("copy"), title: "Copy the statements as a commented SQL script (nothing runs)" }, "Copy SQL"),
    h("button", { class: "s2-btn", onclick: () => onAction("open"), title: "Open the script in a new SQL Editor tab (it isn't run)" }, "Open in SQL Editor"),
    h("button", { class: "s2-btn", onclick: () => onAction("save"), title: "Save the script as a .sql file: on this computer, in SAS Content or on the SAS server" }, "Save as .sql…"),
  ];
};
S2.openScriptInEditor = async function (sql) {
  if (S2.embedded()) {
    S2.openView("sql:new", { sql });
    S2.toast("Script opened in a new SQL Editor tab: nothing ran", "ok");
    return;
  }
  const t = await S2.callTool("sql_editor_tab_new", {});
  await S2.callTool("sql_editor_save_draft", { tab_id: t.tab.id, sql, dirty: true, anchor: 0, head: 0 });
  await S2.openAppInBrowser("sql_editor", { view: "sql" });
};
S2.scriptSaveBox = function ({ name, sql, onClose, cls = "" }) {
  const box = S2.h("div", { class: `s2-files ${cls}`.trim(), role: "group", "aria-label": "Save the script as a .sql file" });
  S2.fileLocations(box, {
    kind: "sql", mode: "save", name, onClose,
    onSave: async (path, overwrite) => {
      const r = await S2.callTool("sql_editor_save_file", { name: path, sql, overwrite: Boolean(overwrite) });
      if (r.exists || r.conflict) return { ...r, exists: true };  // the browser asks "Replace it?"
      if (r.connection_mismatch) throw new Error(r.message);
      S2.toast(`Saved ${r.display ?? `${r.name} in ${r.folder ?? "the SQL folder"}`}`, "ok");
      onClose?.();
      return r;
    },
  });
  return box;
};

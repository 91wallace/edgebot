const BRIDGE_URL = "http://127.0.0.1:8766";
const POLL_ALARM = "edgebot-poll";
const CLIENT_ID = "edgebot-chrome-extension";
const RETRY_DELAY_MS = 3000;
const POLL_TIMEOUT_MS = 30000;

let polling = false;
let state = {
  status: "disconnected", // disconnected | connected | paused
  paused: false,
  lastCommand: null,
  lastError: null,
  connectedAt: null
};

async function loadSettings() {
  const stored = await chrome.storage.local.get(["paused"]);
  state.paused = Boolean(stored.paused);
  if (state.paused) {
    state.status = "paused";
  }
}

function broadcastStatus() {
  chrome.runtime.sendMessage({ type: "status_update", state }).catch(() => {});
  updateBadge();
}

function updateBadge() {
  const badgeMap = {
    connected: { text: "ON", color: "#16a34a" },
    paused: { text: "II", color: "#64748b" },
    disconnected: { text: "OFF", color: "#dc2626" }
  };
  const cfg = badgeMap[state.status] || badgeMap.disconnected;
  chrome.action.setBadgeText({ text: cfg.text }).catch(() => {});
  chrome.action.setBadgeBackgroundColor({ color: cfg.color }).catch(() => {});
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

async function postJSON(path, body) {
  const res = await fetch(`${BRIDGE_URL}${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body)
  });
  if (!res.ok && res.status !== 204) throw new Error(`HTTP ${res.status}`);
  return res;
}

async function handleCommandMessage(cmd) {
  state.lastCommand = { action: cmd.action, ts: new Date().toISOString() };
  broadcastStatus();
  if (state.paused) {
    await postJSON("/response", { id: cmd.id, ok: false, error: "Extensão pausada pelo usuário." });
    return;
  }
  try {
    const result = await executeAction(cmd.action, cmd.params || {});
    await postJSON("/response", { id: cmd.id, ok: true, result });
  } catch (err) {
    await postJSON("/response", {
      id: cmd.id,
      ok: false,
      error: err && err.message ? err.message : String(err)
    });
  }
}

// The extension initiates every exchange: it long-polls the local bridge for
// work instead of holding an open WebSocket. Nothing has to be "prepared"
// before a tool call; the command waits in the bridge queue for the next poll.
async function pollLoop() {
  if (polling) return;
  polling = true;
  await loadSettings();
  try {
    while (!state.paused) {
      try {
        state.status = "connected";
        if (!state.connectedAt) state.connectedAt = new Date().toISOString();
        broadcastStatus();
        const res = await fetch(`${BRIDGE_URL}/poll`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ clientId: CLIENT_ID }),
          signal: AbortSignal.timeout(POLL_TIMEOUT_MS)
        });
        state.lastError = null;
        if (res.status === 204) continue;
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        await handleCommandMessage(await res.json());
      } catch (err) {
        state.status = state.paused ? "paused" : "disconnected";
        state.connectedAt = null;
        state.lastError = "Ponte local indisponível. Tentando reconectar...";
        broadcastStatus();
        await sleep(RETRY_DELAY_MS);
      }
    }
  } finally {
    polling = false;
    state.status = state.paused ? "paused" : "disconnected";
    broadcastStatus();
  }
}

async function resolveTabId(tabId) {
  if (typeof tabId === "number") return tabId;
  const [activeTab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  if (!activeTab || typeof activeTab.id !== "number") {
    throw new Error("Nenhuma aba ativa encontrada.");
  }
  return activeTab.id;
}

async function runInTab(tabId, func, args = [], world = "ISOLATED") {
  const targetId = await resolveTabId(tabId);
  const results = await chrome.scripting.executeScript({
    target: { tabId: targetId },
    world,
    func,
    args
  });
  if (!results || !results.length) {
    throw new Error("Nenhum resultado retornado pela página.");
  }
  const first = results[0];
  if (first.error) {
    throw new Error(first.error.message || String(first.error));
  }
  return first.result;
}

async function executeAction(action, params) {
  switch (action) {
    case "list_tabs": {
      const tabs = await chrome.tabs.query({});
      return tabs.map((t) => ({
        id: t.id,
        windowId: t.windowId,
        index: t.index,
        url: t.url,
        title: t.title,
        active: t.active,
        pinned: t.pinned,
        status: t.status
      }));
    }

    case "get_active_tab": {
      const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
      if (!tab) return null;
      return {
        id: tab.id,
        windowId: tab.windowId,
        url: tab.url,
        title: tab.title,
        status: tab.status
      };
    }

    case "open_tab": {
      const url = params.url || "about:blank";
      const active = params.active !== false;
      const tab = await chrome.tabs.create({ url, active });
      return { id: tab.id, windowId: tab.windowId, url: tab.url, title: tab.title };
    }

    case "close_tab": {
      const tabId = await resolveTabId(params.tabId);
      await chrome.tabs.remove(tabId);
      return { closed: tabId };
    }

    case "activate_tab": {
      const tabId = await resolveTabId(params.tabId);
      const tab = await chrome.tabs.update(tabId, { active: true });
      if (tab.windowId) {
        await chrome.windows.update(tab.windowId, { focused: true });
      }
      return { id: tab.id, windowId: tab.windowId, url: tab.url, title: tab.title };
    }

    case "navigate": {
      if (!params.url) throw new Error("Parâmetro 'url' é obrigatório.");
      const tabId = await resolveTabId(params.tabId);
      const tab = await chrome.tabs.update(tabId, { url: params.url });
      return { id: tab.id, url: tab.url, status: tab.status };
    }

    case "reload_tab": {
      const tabId = await resolveTabId(params.tabId);
      await chrome.tabs.reload(tabId, { bypassCache: Boolean(params.bypassCache) });
      return { reloaded: tabId };
    }

    case "go_back": {
      const tabId = await resolveTabId(params.tabId);
      await chrome.tabs.goBack(tabId);
      return { tabId };
    }

    case "go_forward": {
      const tabId = await resolveTabId(params.tabId);
      await chrome.tabs.goForward(tabId);
      return { tabId };
    }

    case "capture_screenshot": {
      const tabId = await resolveTabId(params.tabId);
      const tab = await chrome.tabs.get(tabId);
      const dataUrl = await chrome.tabs.captureVisibleTab(tab.windowId, {
        format: params.format || "png"
      });
      return { dataUrl, tabId };
    }

    case "get_page_info": {
      return await runInTab(params.tabId, () => ({
        url: location.href,
        title: document.title,
        readyState: document.readyState,
        scrollX: window.scrollX,
        scrollY: window.scrollY,
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        scrollHeight: document.documentElement ? document.documentElement.scrollHeight : 0
      }));
    }

    case "get_dom": {
      const selector = params.selector || "body";
      const all = Boolean(params.all);
      const includeHtml = Boolean(params.includeHtml);
      const limit = Number(params.limit || 50);
      return await runInTab(params.tabId, (sel, fetchAll, withHtml, maxItems) => {
        const serialize = (el) => {
          const rect = el.getBoundingClientRect();
          const attrs = {};
          for (const attr of el.attributes) {
            attrs[attr.name] = attr.value;
          }
          const item = {
            tag: el.tagName.toLowerCase(),
            text: (el.innerText || el.textContent || "").trim().slice(0, 2000),
            value: "value" in el ? el.value : undefined,
            attributes: attrs,
            rect: { x: rect.x, y: rect.y, width: rect.width, height: rect.height }
          };
          if (withHtml) {
            item.html = el.outerHTML.slice(0, 10000);
          }
          return item;
        };

        if (fetchAll) {
          const nodes = Array.from(document.querySelectorAll(sel)).slice(0, maxItems);
          return nodes.map(serialize);
        }
        const el = document.querySelector(sel);
        return el ? serialize(el) : null;
      }, [selector, all, includeHtml, limit]);
    }

    case "click": {
      if (!params.selector) throw new Error("Parâmetro 'selector' é obrigatório.");
      return await runInTab(params.tabId, (sel) => {
        const el = document.querySelector(sel);
        if (!el) throw new Error(`Elemento não encontrado: ${sel}`);
        el.scrollIntoView({ behavior: "instant", block: "center", inline: "center" });
        el.focus?.();
        el.click();
        return { clicked: sel, tag: el.tagName.toLowerCase() };
      }, [params.selector]);
    }

    case "fill": {
      if (!params.selector) throw new Error("Parâmetro 'selector' é obrigatório.");
      const value = params.value ?? "";
      return await runInTab(params.tabId, (sel, val) => {
        const el = document.querySelector(sel);
        if (!el) throw new Error(`Elemento não encontrado: ${sel}`);
        el.scrollIntoView({ behavior: "instant", block: "center" });
        el.focus();

        if (el.isContentEditable) {
          el.textContent = String(val);
        } else {
          const proto = Object.getPrototypeOf(el);
          const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
          if (descriptor && descriptor.set) {
            descriptor.set.call(el, String(val));
          } else {
            el.value = String(val);
          }
        }
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
        return { filled: sel, length: String(val).length };
      }, [params.selector, value]);
    }

    case "select_option": {
      if (!params.selector) throw new Error("Parâmetro 'selector' é obrigatório.");
      return await runInTab(params.tabId, (sel, val) => {
        const el = document.querySelector(sel);
        if (!el || el.tagName.toLowerCase() !== "select") {
          throw new Error(`Select não encontrado: ${sel}`);
        }
        const target = String(val ?? "");
        let matched = false;
        for (const opt of el.options) {
          if (opt.value === target || opt.text.trim() === target) {
            el.value = opt.value;
            matched = true;
            break;
          }
        }
        if (!matched) throw new Error(`Opção '${target}' não encontrada em ${sel}`);
        el.dispatchEvent(new Event("change", { bubbles: true }));
        return { selected: el.value };
      }, [params.selector, params.value]);
    }

    case "scroll": {
      return await runInTab(params.tabId, (x, y, sel) => {
        if (sel) {
          const el = document.querySelector(sel);
          if (!el) throw new Error(`Elemento não encontrado: ${sel}`);
          el.scrollIntoView({ behavior: "smooth", block: "center" });
          return { scrolledTo: sel };
        }
        window.scrollBy(Number(x || 0), Number(y || 0));
        return { scrollX: window.scrollX, scrollY: window.scrollY };
      }, [params.x || 0, params.y || 0, params.selector || null]);
    }

    case "wait_for_selector": {
      if (!params.selector) throw new Error("Parâmetro 'selector' é obrigatório.");
      const timeoutMs = Number(params.timeoutMs || 10000);
      return await runInTab(params.tabId, (sel, timeout) => {
        return new Promise((resolve, reject) => {
          if (document.querySelector(sel)) {
            resolve({ found: true, selector: sel });
            return;
          }
          const start = Date.now();
          const timer = setInterval(() => {
            if (document.querySelector(sel)) {
              clearInterval(timer);
              resolve({ found: true, selector: sel });
            } else if (Date.now() - start >= timeout) {
              clearInterval(timer);
              reject(new Error(`Timeout aguardando seletor: ${sel}`));
            }
          }, 150);
        });
      }, [params.selector, timeoutMs]);
    }

    case "evaluate": {
      if (!params.script) throw new Error("Parâmetro 'script' é obrigatório.");
      const world = params.world === "ISOLATED" ? "ISOLATED" : "MAIN";
      return await runInTab(params.tabId, (code) => {
        // eslint-disable-next-line no-new-func
        const fn = new Function(`return (${code});`);
        const out = fn();
        return typeof out === "function" ? out() : out;
      }, [params.script], world);
    }

    default:
      throw new Error(`Ação desconhecida: ${action}`);
  }
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponseCb) => {
  if (message.type === "get_status") {
    sendResponseCb({ state });
    return false;
  }
  if (message.type === "save_settings") {
    chrome.storage.local.set({ paused: Boolean(message.paused) }).then(async () => {
      await loadSettings();
      if (state.paused) {
        state.status = "paused";
        broadcastStatus();
      } else {
        pollLoop();
      }
      sendResponseCb({ ok: true, state });
    });
    return true;
  }
  if (message.type === "reconnect") {
    loadSettings().then(() => {
      pollLoop();
      sendResponseCb({ ok: true, state });
    });
    return true;
  }
  return false;
});

chrome.alarms.create(POLL_ALARM, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === POLL_ALARM) {
    pollLoop();
  }
});

chrome.runtime.onStartup.addListener(() => pollLoop());
chrome.runtime.onInstalled.addListener(() => pollLoop());

pollLoop();

// The background script of the cabildo extension for Firefox. It connects to the local program
// `cabildo browser extension host` and runs its commands on the web pages in the tabs of the
// "cabildo" tab group, and on nothing else. This file is where that limit is enforced: the
// extension's permission covers every page.
//
// Firefox has no chrome.debugger, so a command runs as a script in the page (page.js).

const HOST = "dev.cabildo.firefox";
const GROUP = "cabildo";
const RETRY = "connect";
// The only pages an agent may use. This extension's own pages have every permission it has, and
// file: pages show the files of the computer.
const WEB = /^(https?:|about:blank([?#]|$))/;
// How long a script in a page may take. A dialog (alert, confirm) holds it until you close it.
const SCRIPT_MS = 45000;
const LOAD_MS = 30000;
const BACK_MS = 5000;
// The load another load replaced, as Firefox names it in webNavigation: NS_BINDING_ABORTED.
const REPLACED = /NS_BINDING_ABORTED|Error code 2152398850/;

let port = null;
let client = null; // the name of the browser server that is connected
let error = "";
let paused = false;
const parts = [];
let shared = new Set(); // tab ids of the group, as last reported

const ready = (async () => {
  paused = Boolean((await browser.storage.local.get("paused")).paused);
})();

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

// --- the connection ----------------------------------------------------------

async function connect() {
  await ready;
  if (port || paused) {
    return;
  }
  const next = browser.runtime.connectNative(HOST);
  port = next;
  error = "";
  next.onMessage.addListener(receive);
  next.onDisconnect.addListener(() => {
    error = next.error?.message ?? "";
    if (port === next) {
      port = null;
      setClient(null);
    }
  });
  badge();
}

function disconnect() {
  const old = port;
  port = null;
  old?.disconnect();
  setClient(null);
}

function post(message) {
  port?.postMessage(message);
}

function event(method, params) {
  if (client) {
    post({ type: "event", method, params });
  }
}

function badge() {
  browser.action.setBadgeText({ text: client ? "on" : "" });
  browser.action.setBadgeBackgroundColor({ color: "#1a7f37" });
}

function setClient(name) {
  client = name;
  shared = new Set();
  badge();
}

async function receive(message) {
  if (message.type === "part") {
    parts[message.index] = message.data;
    if (message.index === message.count - 1) {
      receive(JSON.parse(parts.splice(0).join("")));
    }
    return;
  }
  if (message.type === "client") {
    setClient(message.name);
    if (message.name) {
      await sync();
    }
    return;
  }
  const { id, method, params } = message;
  try {
    if (!client) {
      throw new Error("no agent is connected");
    }
    if (!Object.hasOwn(commands, method)) {
      throw new Error(`unknown command ${method}`);
    }
    post({ type: "result", id, result: await commands[method](params ?? {}) });
  } catch (failed) {
    post({ type: "error", id, error: String(failed?.message ?? failed) });
  }
}

// --- the shared tabs ---------------------------------------------------------

async function groups() {
  const found = await browser.tabGroups.query({});
  return found.filter((g) => g.title === GROUP);
}

async function groupTabs() {
  const found = [];
  for (const group of await groups()) {
    found.push(...(await browser.tabs.query({ groupId: group.id })));
  }
  return found;
}

function webAddress(url) {
  try {
    return WEB.test(new URL(url).href); // the parsed address: lower case scheme, no spaces
  } catch {
    return false;
  }
}

function usable(tab) {
  return Boolean(tab.url) && webAddress(tab.url);
}

/** The tabs of the group an agent may use. */
async function webTabs() {
  return (await groupTabs()).filter(usable);
}

/** The shared tab `tabId`. Every command on a tab starts here. */
async function allowed(tabId) {
  const tab = (await groupTabs()).find((t) => t.id === tabId);
  if (!tab) {
    throw new Error(`tab ${tabId} is not in the "${GROUP}" tab group`);
  }
  if (!usable(tab)) {
    throw new Error(`tab ${tabId} does not show a web page`);
  }
  return tab;
}

const told = (tab) => ({ id: tab.id, url: tab.url, title: tab.title ?? "" });

/** A window that holds shared tabs only, so a new tab covers none of yours; else null. */
async function agentWindow() {
  const found = await groups();
  const ids = new Set(found.map((g) => g.id));
  for (const { windowId } of found) {
    if ((await browser.tabs.query({ windowId })).every((t) => ids.has(t.groupId))) {
      return windowId;
    }
  }
  return null;
}

/** Move the tabs of every further group of a window into its first one. */
async function merge() {
  const first = new Map();
  for (const { id, windowId } of await groups()) {
    if (!first.has(windowId)) {
      first.set(windowId, id);
      continue;
    }
    const tabIds = (await browser.tabs.query({ groupId: id })).map((t) => t.id);
    if (tabIds.length > 0) {
      await browser.tabs.group({ tabIds, groupId: first.get(windowId) });
    }
  }
}

/** Report the tabs an agent gained or lost. */
let syncing = Promise.resolve();
function sync() {
  syncing = syncing.then(async () => {
    await merge();
    if (!client) {
      return;
    }
    const now = await webTabs();
    const ids = new Set(now.map((t) => t.id));
    for (const tabId of shared) {
      if (!ids.has(tabId)) {
        event("tab.removed", { tabId });
      }
    }
    for (const tab of now) {
      if (!shared.has(tab.id)) {
        event("tab.added", { tab: told(tab) });
        hook(tab.id);
      }
    }
    shared = ids;
  }).catch(() => {}); // a tab closed while we looked: the next event syncs again
  return syncing;
}

/** Put the tab in the group of its window. One at a time: two at once would each make a group. */
let sharing = Promise.resolve();
function share(tabId, windowId) {
  const joined = sharing.then(() => join(tabId, windowId));
  sharing = joined.catch(() => {});
  return joined.then(sync);
}

async function join(tabId, windowId) {
  const [group] = (await groups()).filter((g) => g.windowId === windowId);
  if (group) {
    await browser.tabs.group({ tabIds: tabId, groupId: group.id });
  } else {
    const groupId = await browser.tabs.group({ tabIds: tabId, createProperties: { windowId } });
    await browser.tabGroups.update(groupId, { title: GROUP, color: "green" });
  }
}

// --- scripts in the page -----------------------------------------------------

function within(ms, work, what) {
  return Promise.race([
    work,
    sleep(ms).then(() => {
      throw new Error(what);
    }),
  ]);
}

/** The result of one script in the top frame of the shared tab `tabId`. */
async function script(tabId, details) {
  await allowed(tabId); // again for each script: the tab may have moved
  const [reply] = await within(
    SCRIPT_MS,
    browser.scripting.executeScript({ target: { tabId }, ...details }),
    "the page did not answer. If it shows a dialog, close it in Firefox.",
  );
  if (reply?.error) {
    throw new Error(reply.error.message ?? String(reply.error));
  }
  return reply?.result;
}

/** One operation of page.js on the page of `tabId`. */
async function inPage(tabId, op, args) {
  if (!(await script(tabId, { func: () => Boolean(globalThis.cabildoPage) }))) {
    await script(tabId, { files: ["injected.js", "page.js"] });
  }
  const reply = await script(tabId, {
    func: (name, given) => globalThis.cabildoPage.run(name, given),
    args: [op, args],
  });
  if (!reply) {
    throw new Error("the page went away while the script ran");
  }
  if (reply.error !== undefined) {
    throw new Error(reply.error);
  }
  return reply.value;
}

/** Runs in the page, before its own scripts when it is early enough: report its console. */
function hookConsole() {
  if (globalThis.cabildoConsole) {
    return;
  }
  globalThis.cabildoConsole = true;
  const send = (level, text) =>
    browser.runtime.sendMessage({ type: "console", level, text }).catch(() => {});
  const words = (value) => {
    try {
      return typeof value === "string" ? value : (JSON.stringify(value) ?? String(value));
    } catch {
      return String(value);
    }
  };
  const page = window.wrappedJSObject;
  const levels = { log: "info", info: "info", warn: "warning", error: "error", debug: "debug" };
  for (const [name, level] of Object.entries(levels)) {
    const original = page.console[name];
    exportFunction(
      function (...args) {
        send(level, args.map(words).join(" "));
        return original.call(page.console, ...args);
      },
      page.console,
      { defineAs: name },
    );
  }
  window.addEventListener("error", (e) => send("error", e.message));
}

function hook(tabId) {
  browser.scripting
    .executeScript({ target: { tabId }, func: hookConsole, injectImmediately: true })
    .catch(() => {}); // a page no extension may script, or one that is already gone
}

/** Run `start`, then wait until the tab shows the page it moved to. */
async function moved(tabId, start, ms) {
  let settle;
  const arrived = new Promise((resolve, reject) => {
    settle = { resolve, reject };
  });
  const seen = (d) => d.tabId === tabId && d.frameId === 0 && settle.resolve(true);
  const failed = (d) => {
    if (d.tabId === tabId && d.frameId === 0 && !REPLACED.test(d.error)) {
      settle.reject(new Error(`the page did not load: ${d.error}`));
    }
  };
  const nav = browser.webNavigation;
  const events = [nav.onCommitted, nav.onHistoryStateUpdated, nav.onReferenceFragmentUpdated];
  events.forEach((e) => e.addListener(seen));
  nav.onErrorOccurred.addListener(failed);
  try {
    await start();
    if (await Promise.race([arrived, sleep(ms).then(() => false)])) {
      await loaded(tabId);
    }
  } finally {
    events.forEach((e) => e.removeListener(seen));
    nav.onErrorOccurred.removeListener(failed);
  }
}

async function loaded(tabId) {
  const end = Date.now() + LOAD_MS;
  while (Date.now() < end && (await browser.tabs.get(tabId)).status === "loading") {
    await sleep(100);
  }
}

// --- the commands ------------------------------------------------------------

const commands = {
  async info() {
    const { version } = await browser.runtime.getBrowserInfo();
    return { version };
  },

  async "tabs.list"() {
    return (await webTabs()).map(told);
  },

  /** A new tab of the group, in a window of shared tabs only, or in a new one. */
  async "tabs.create"({ url }) {
    const target = url || "about:blank";
    if (!webAddress(target)) {
      throw new Error(`only web pages can be opened, not ${target}`);
    }
    const properties = { url: target }; // without a url, Firefox opens its own start page
    const windowId = await agentWindow();
    let tab;
    if (windowId !== null) {
      tab = await browser.tabs.create({ ...properties, windowId });
    } else {
      const yours = await browser.windows.getLastFocused();
      const window = await browser.windows.create(properties);
      tab = window.tabs[0];
      await browser.windows.update(yours.id, { focused: true }).catch(() => {});
    }
    // A new tab shows about:blank until its page arrives.
    if (target !== "about:blank") {
      for (let i = 0; i < 100 && (await browser.tabs.get(tab.id)).url === "about:blank"; i++) {
        await sleep(100);
      }
    }
    await loaded(tab.id);
    await share(tab.id, tab.windowId);
    return told(await browser.tabs.get(tab.id));
  },

  async "tabs.close"({ tabId }) {
    await allowed(tabId);
    await browser.tabs.remove(tabId);
  },

  async "tabs.activate"({ tabId }) {
    await allowed(tabId);
    const tab = await browser.tabs.update(tabId, { active: true });
    await browser.windows.update(tab.windowId, { focused: true });
  },

  async "tab.navigate"({ tabId, url }) {
    await allowed(tabId);
    if (!webAddress(url)) {
      throw new Error(`only web pages can be opened, not ${url}`);
    }
    await moved(tabId, () => browser.tabs.update(tabId, { url }), LOAD_MS);
    return told(await browser.tabs.get(tabId));
  },

  async "tab.back"({ tabId }) {
    await allowed(tabId);
    // With no history, Firefox may refuse or do nothing: both leave the page as it is.
    await moved(tabId, () => browser.tabs.goBack(tabId).catch(() => {}), BACK_MS);
    return told(await browser.tabs.get(tabId));
  },

  async "page.run"({ tabId, op, args }) {
    const tab = await allowed(tabId);
    if (op === "snapshot" && tab.url.startsWith("about:blank")) {
      return { value: "", tab: told(tab) }; // no extension may script an empty new tab
    }
    const value = await inPage(tabId, op, args);
    if (["click", "press", "select", "check"].includes(op)) {
      await sleep(200); // let a navigation it started begin
      await loaded(tabId);
    }
    return { value, tab: told(await browser.tabs.get(tabId)) };
  },

  /** The agent's own function, in the page's world. A page's CSP can forbid it. */
  async "page.evaluate"({ tabId, source, target }) {
    const mark = target ? await inPage(tabId, "mark", { target }) : null;
    try {
      return await script(tabId, {
        world: "MAIN",
        func: async (code, id) => {
          const element = id ? document.querySelector(`[data-cabildo-target="${id}"]`) : undefined;
          element?.removeAttribute("data-cabildo-target");
          const made = (0, eval)(`(${code})`);
          const result = typeof made === "function" ? await made(element) : await made;
          return JSON.stringify(result ?? null, null, 2);
        },
        args: [source, mark],
      });
    } catch (failed) {
      if (/CSP|Content Security Policy/i.test(failed.message)) {
        throw new Error("this page's Content Security Policy forbids scripts from text");
      }
      throw failed;
    }
  },

  async "page.screenshot"({ tabId, format, full, target }) {
    await allowed(tabId);
    const options = { format };
    if (full || target) {
      options.rect = await inPage(tabId, "rect", { target });
    }
    const url = await browser.tabs.captureTab(tabId, options);
    return url.slice(url.indexOf(",") + 1);
  },
};

// --- Firefox's events --------------------------------------------------------

browser.webNavigation.onCommitted.addListener(({ tabId, frameId }) => {
  if (client && frameId === 0 && shared.has(tabId)) {
    hook(tabId);
    event("tab.navigated", { tabId });
  }
});
browser.webRequest.onCompleted.addListener(
  (d) => {
    if (client && shared.has(d.tabId)) {
      event("network", { line: `[${d.method}] ${d.url} => ${d.statusCode}` });
    }
  },
  { urls: ["<all_urls>"] },
);
browser.tabs.onUpdated.addListener(async (tabId, change, tab) => {
  if (change.groupId !== undefined || change.url !== undefined) {
    await sync();
  }
  if (shared.has(tabId) && (change.url !== undefined || change.title !== undefined)) {
    event("tab.updated", { tab: told(tab) });
  }
});
for (const changed of [
  browser.tabs.onCreated, // a tab opened from a shared one starts in the group
  browser.tabs.onRemoved,
  browser.tabs.onAttached,
  browser.tabGroups.onUpdated,
  browser.tabGroups.onRemoved,
]) {
  changed.addListener(() => sync());
}

// --- the popup and the page scripts ------------------------------------------

const requests = {
  async state() {},
  async share({ tabId }) {
    const tab = await browser.tabs.get(tabId);
    await share(tab.id, tab.windowId);
  },
  async unshare({ tabId }) {
    await browser.tabs.ungroup(tabId);
    await sync();
  },
  async pause({ value }) {
    paused = value;
    await browser.storage.local.set({ paused });
    if (paused) {
      disconnect();
    } else {
      await connect();
    }
  },
};

async function popup(message) {
  await ready;
  await requests[message.type](message);
  await connect();
  await sleep(150); // a refused connection reports its error a moment later
  const tabs = (await groupTabs()).map((tab) => ({ ...told(tab), usable: usable(tab) }));
  const [current] = await browser.tabs.query({ active: true, currentWindow: true });
  const share = Boolean(current && usable(current) && !tabs.some((t) => t.id === current.id));
  return { connected: Boolean(port), client, error, paused, tabs, share };
}

browser.runtime.onMessage.addListener((message, sender) => {
  if (sender.id !== browser.runtime.id) {
    return undefined;
  }
  if (message.type === "console") {
    if (sender.tab && shared.has(sender.tab.id)) {
      event("console", { level: message.level, text: String(message.text).slice(0, 10000) });
    }
    return undefined;
  }
  // The rest is for the popup only: its own page, not a script in a web page.
  const own = sender.url?.startsWith(browser.runtime.getURL(""));
  return own && Object.hasOwn(requests, message.type) ? popup(message) : undefined;
});

// --- start -------------------------------------------------------------------

browser.alarms.create(RETRY, { periodInMinutes: 0.5 });
browser.alarms.onAlarm.addListener(() => connect());
browser.runtime.onStartup.addListener(() => connect());
browser.runtime.onInstalled.addListener(() => connect());
connect();

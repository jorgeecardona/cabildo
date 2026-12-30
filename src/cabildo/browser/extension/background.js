// The service worker of the cabildo extension. It connects to the local program `cabildo browser
// extension host` and runs its commands on the web pages in the tabs of the tab groups named
// "cabildo: <project>", and on nothing else. A connected agent reaches the group of its own project
// only, so several projects work at once. This file is where that limit, the list of allowed DevTools commands and the
// removal of cookie headers are enforced.

const HOST = "dev.cabildo.chrome";
const GROUP = "cabildo";
const RETRY = "connect";

// DevTools domains a command may use in a shared tab. Network and Target are limited to the
// methods below: the others reach cookies of any site, or other tabs.
const DOMAINS = new Set(["Accessibility", "DOM", "Emulation", "Input", "Log", "Page", "Runtime"]);
const METHODS = new Set([
  "Network.disable",
  "Network.enable",
  "Network.getRequestPostData",
  "Network.getResponseBody",
  "Network.setBypassServiceWorker",
  "Network.setCacheDisabled",
  "Network.setExtraHTTPHeaders",
  "Network.setUserAgentOverride",
  "Target.getTargetInfo",
  "Target.setAutoAttach",
]);
// In an allowed domain, but they read or delete cookies of any site.
const REFUSED = new Set(["Page.deleteCookie", "Page.getCookies"]);
// The only pages an agent may use. This extension's own pages have every permission it has, and
// file: pages show the files of the computer.
const WEB = /^(https?:|data:|blob:https?:|about:blank([?#]|$))/;

let port = null;
// The connected browser servers by the number the host gave them: {id, name, project, shared}.
// `shared` is the tab ids of its group, as last reported.
const clients = new Map();
let error = "";
let paused = false;
const parts = [];
const attached = new Map(); // tab id with the debugger attached -> the client that attached it

const ready = (async () => {
  paused = Boolean((await chrome.storage.local.get("paused")).paused);
  // Chrome keeps the debugger attached when it stops this worker. Detaching fails, harmlessly,
  // for a tab another debugger holds.
  for (const target of await chrome.debugger.getTargets()) {
    if (target.attached && target.tabId) {
      await chrome.debugger.detach({ tabId: target.tabId }).catch(() => {});
    }
  }
})();

// --- the connection ----------------------------------------------------------

async function connect() {
  await ready;
  if (port || paused) {
    return;
  }
  const next = chrome.runtime.connectNative(HOST);
  port = next;
  error = "";
  // Without this the host lets in one browser server at a time, as for an older extension.
  next.postMessage({ type: "hello", several: true });
  next.onMessage.addListener(receive);
  next.onDisconnect.addListener(() => {
    error = chrome.runtime.lastError?.message ?? "";
    if (port === next) {
      port = null;
      dropClients();
    }
  });
  badge();
}

function disconnect() {
  const old = port;
  port = null;
  old?.disconnect();
  dropClients();
}

function post(message) {
  port?.postMessage(message);
}

/** `value` without cookie headers and cookie lists, for what Chrome reports about requests. */
function withoutCookies(value) {
  if (Array.isArray(value)) {
    return value.filter((v) => !/^(set-)?cookie$/i.test(v?.name ?? "")).map(withoutCookies);
  }
  if (!value || typeof value !== "object") {
    return value;
  }
  const kept = {};
  for (const [key, inner] of Object.entries(value)) {
    if (/^((set-)?cookie|(request)?headersText)$/i.test(key)) {
      continue;
    }
    kept[key] = /Cookies$/.test(key) && Array.isArray(inner) ? [] : withoutCookies(inner);
  }
  return kept;
}

function event(client, method, params) {
  if (clients.get(client?.id) === client) {
    post({ type: "event", client: client.id, method, params });
  }
}

function badge() {
  chrome.action.setBadgeText({ text: clients.size ? "on" : "" });
  chrome.action.setBadgeBackgroundColor({ color: "#1a7f37" });
}

function dropClient(id) {
  clients.delete(id);
  badge();
  for (const [tabId, owner] of attached) {
    if (owner.id === id) {
      detach(tabId);
    }
  }
}

function dropClients() {
  for (const id of [...clients.keys()]) {
    dropClient(id);
  }
}

async function receive(message) {
  if (message.type === "part") {
    parts[message.index] = message.data;
    if (message.index === message.count - 1) {
      receive(JSON.parse(parts.splice(0).join("")));
    }
    return;
  }
  // A host of an older cabildo gives no number and no project: it has one server at a time.
  if (message.type === "client") {
    const id = message.id ?? 0;
    if (!message.name) {
      dropClient(id);
      return;
    }
    const project = message.project ?? "";
    clients.set(id, { id, name: message.name, project, shared: new Set() });
    badge();
    await sync();
    return;
  }
  const { id, method, params } = message;
  try {
    const client = clients.get(message.client ?? 0);
    if (!client) {
      throw new Error("no agent is connected");
    }
    const run = commands[method];
    if (!run) {
      throw new Error(`unknown command ${method}`);
    }
    post({ type: "result", id, result: await run(params ?? {}, client) });
  } catch (failed) {
    post({ type: "error", id, error: String(failed?.message ?? failed) });
  }
}

// --- the shared tabs ---------------------------------------------------------

/** The title of the tab group of a project. */
function title(project) {
  return project ? `${GROUP}: ${project}` : GROUP;
}

/** Every group of agents, or the groups of one title. */
async function groups(named) {
  const found = await chrome.tabGroups.query({});
  return found.filter((g) =>
    named ? g.title === named : g.title === GROUP || g.title?.startsWith(`${GROUP}: `),
  );
}

async function groupTabs(named) {
  const found = [];
  for (const group of await groups(named)) {
    found.push(...(await chrome.tabs.query({ groupId: group.id })));
  }
  return found;
}

/**
 * Give a group with no project (made by hand, or shared while no agent was connected) to the
 * connected project. With several projects connected it stays: you did not say whose it is.
 */
async function adopt() {
  const projects = [...clients.values()].map((c) => c.project);
  if (projects.length !== 1 || !projects[0]) {
    return;
  }
  for (const group of await groups(GROUP)) {
    await chrome.tabGroups.update(group.id, { title: title(projects[0]) });
  }
}

function webAddress(url) {
  try {
    return WEB.test(new URL(url).href); // the parsed address: lower case scheme, no spaces
  } catch {
    return false;
  }
}

/** Whether the tab shows a web page, and is not on its way to something else. */
function usable(tab) {
  const urls = [tab.url, tab.pendingUrl].filter(Boolean);
  return urls.length > 0 && urls.every(webAddress);
}

/** The tabs of a group an agent may use. */
async function webTabs(client) {
  return (await groupTabs(title(client.project))).filter(usable);
}

async function allowed(client, tabId) {
  const named = title(client.project);
  const tab = (await groupTabs(named)).find((t) => t.id === tabId);
  if (!tab) {
    throw new Error(`tab ${tabId} is not in the "${named}" tab group`);
  }
  if (!usable(tab)) {
    throw new Error(`tab ${tabId} does not show a web page`);
  }
}

/** A window that holds tabs of this project's group only, so a new tab covers no other; else null. */
async function agentWindow(client) {
  const found = await groups(title(client.project));
  const ids = new Set(found.map((g) => g.id));
  for (const { windowId } of found) {
    if ((await chrome.tabs.query({ windowId })).every((t) => ids.has(t.groupId))) {
      return windowId;
    }
  }
  return null;
}

/** Whether every tab of the window is shared: a window that is the agents' own. */
async function agentOnly(windowId) {
  const ids = new Set((await groups()).map((g) => g.id));
  return (await chrome.tabs.query({ windowId })).every((t) => ids.has(t.groupId));
}

/** Move the tabs of every further group of a window with the same title into its first one. */
async function merge() {
  const first = new Map();
  for (const { id, windowId, title: named } of await groups()) {
    const key = `${windowId} ${named}`;
    if (!first.has(key)) {
      first.set(key, id);
      continue;
    }
    const tabIds = (await chrome.tabs.query({ groupId: id })).map((t) => t.id);
    if (tabIds.length > 0) {
      await chrome.tabs.group({ tabIds, groupId: first.get(key) });
    }
  }
}

/** Report the tabs each agent gained or lost, and let go of the lost ones. */
let syncing = Promise.resolve();
function sync() {
  syncing = syncing.then(async () => {
    await adopt();
    await merge();
    const gained = [];
    // Every loss first: a tab that moved to another project is free before that one attaches.
    for (const client of clients.values()) {
      const now = new Set((await webTabs(client)).map((t) => t.id));
      for (const tabId of client.shared) {
        if (!now.has(tabId)) {
          await detach(tabId);
          event(client, "tab.removed", { tabId });
        }
      }
      for (const tabId of now) {
        if (!client.shared.has(tabId)) {
          gained.push([client, tabId]);
        }
      }
      client.shared = now;
    }
    for (const [client, tabId] of gained) {
      event(client, "tab.added", { tabId });
    }
  }).catch(() => {}); // a tab closed while we looked: the next event syncs again
  return syncing;
}

/** Put the tab in its group of the window. One at a time: two at once would each make a group. */
let sharing = Promise.resolve();
function share(tabId, windowId, named = GROUP) {
  const joined = sharing.then(() => join(tabId, windowId, named));
  sharing = joined.catch(() => {});
  return joined.then(sync);
}

async function join(tabId, windowId, named) {
  const [group] = (await groups(named)).filter((g) => g.windowId === windowId);
  if (group) {
    await chrome.tabs.group({ tabIds: tabId, groupId: group.id });
  } else {
    const groupId = await chrome.tabs.group({ tabIds: tabId, createProperties: { windowId } });
    await chrome.tabGroups.update(groupId, { title: named, color: "green" });
  }
}

async function detach(tabId) {
  if (attached.delete(tabId)) {
    await chrome.debugger.detach({ tabId }).catch(() => {});
  }
}

// --- the commands ------------------------------------------------------------

const commands = {
  async info() {
    const version = /Chrome\/([\d.]+)/.exec(navigator.userAgent)?.[1] ?? "0";
    // fileAccess: the person turned on "Allow access to file URLs". Chrome shows that setting
    // only because the manifest names file: as an optional host. Nothing asks for that host.
    const fileAccess = await chrome.extension.isAllowedFileSchemeAccess();
    const extension = chrome.runtime.getManifest().version;
    return { version, userAgent: navigator.userAgent, extension, fileAccess };
  },

  async "tabs.list"(_params, client) {
    return (await webTabs(client)).map((t) => t.id);
  },

  /** A new tab of the project's group, in its own window, or in a new one behind yours. */
  async "tabs.create"({ url }, client) {
    const target = url || "about:blank";
    if (!webAddress(target)) {
      throw new Error(`only web pages can be opened, not ${target}`);
    }
    const windowId = await agentWindow(client);
    let tab;
    if (windowId !== null) {
      tab = await chrome.tabs.create({ url: target, windowId });
    } else {
      const window = await chrome.windows.create({ url: target, focused: false });
      tab = window.tabs[0];
    }
    await share(tab.id, tab.windowId, title(client.project));
    return tab.id;
  },

  /** How Chrome shows each shared tab, to tell an agent why a page is not drawn. */
  async "tabs.views"(_params, client) {
    const views = [];
    for (const tab of await webTabs(client)) {
      const win = await chrome.windows.get(tab.windowId);
      views.push({
        tabId: tab.id,
        url: tab.url,
        active: tab.active,
        windowState: win.state,
        windowFocused: win.focused,
        agentWindow: await agentOnly(tab.windowId),
      });
    }
    return views;
  },

  async "tabs.close"({ tabId }, client) {
    await allowed(client, tabId);
    await chrome.tabs.remove(tabId);
  },

  async "tabs.activate"({ tabId }, client) {
    await allowed(client, tabId);
    const tab = await chrome.tabs.update(tabId, { active: true });
    await chrome.windows.update(tab.windowId, { focused: true });
  },

  async "cdp.attach"({ tabId }, client) {
    await allowed(client, tabId);
    if (!attached.has(tabId)) {
      await chrome.debugger.attach({ tabId }, "1.3");
      attached.set(tabId, client);
      if (clients.get(client.id) !== client) {
        await detach(tabId); // the agent left, or you turned the switch off, while we attached
        throw new Error("no agent is connected");
      }
    }
    return chrome.debugger.sendCommand({ tabId }, "Target.getTargetInfo");
  },

  async "cdp.send"({ tabId, sessionId, method, params }, client) {
    const domain = method.split(".")[0];
    if (REFUSED.has(method) || !(DOMAINS.has(domain) || METHODS.has(method))) {
      throw new Error(`${method} is not allowed in your Chrome`);
    }
    await allowed(client, tabId);
    const target = sessionId ? { tabId, sessionId } : { tabId };
    if (method === "Page.navigate" && !webAddress(params.url)) {
      throw new Error(`only web pages can be opened, not ${params.url}`);
    }
    if (method === "Page.navigateToHistoryEntry") {
      const history = await chrome.debugger.sendCommand(target, "Page.getNavigationHistory");
      const entry = history.entries.find((e) => e.id === params.entryId);
      if (!entry || !webAddress(entry.url)) {
        throw new Error("that history entry is not a web page");
      }
    }
    return chrome.debugger.sendCommand(target, method, params);
  },
};

// --- Chrome's events ---------------------------------------------------------

/** Let go of a tab and tell the agent. A later sync reports it again if it may be used. */
async function drop(tabId) {
  const client = attached.get(tabId);
  client?.shared.delete(tabId);
  await detach(tabId);
  event(client, "tab.removed", { tabId });
}

chrome.debugger.onEvent.addListener((source, method, params) => {
  if (!attached.has(source.tabId)) {
    return;
  }
  // A page can also leave the web by going back in its history, which no command shows.
  if (method === "Page.frameNavigated" && !source.sessionId && !params.frame.parentId) {
    if (!webAddress(params.frame.unreachableUrl ?? params.frame.url)) {
      drop(source.tabId);
      return;
    }
  }
  const safe = method.startsWith("Network.") ? withoutCookies(params) : params;
  const { tabId, sessionId } = source;
  event(attached.get(tabId), "cdp.event", { tabId, sessionId, method, params: safe });
});
// The person pressed "Cancel" on Chrome's debugging bar, or Chrome detached the tab.
chrome.debugger.onDetach.addListener((source, reason) => {
  const client = attached.get(source.tabId);
  if (!attached.delete(source.tabId)) {
    return;
  }
  client?.shared.delete(source.tabId);
  event(client, "tab.removed", { tabId: source.tabId });
  if (reason === "canceled_by_user") {
    requests.pause({ value: true }); // "Cancel" means stop: turn the switch off
  } else {
    sync();
  }
});
chrome.tabs.onUpdated.addListener((_id, change) => {
  if (change.groupId !== undefined || change.url !== undefined) {
    sync();
  }
});
for (const changed of [
  chrome.tabs.onCreated, // a tab opened from a shared one starts in the group
  chrome.tabs.onRemoved,
  chrome.tabs.onAttached,
  chrome.tabGroups.onUpdated,
  chrome.tabGroups.onRemoved,
]) {
  changed.addListener(() => sync());
}

// --- the popup ---------------------------------------------------------------

const requests = {
  async state() {},
  async share({ tabId, project }) {
    const tab = await chrome.tabs.get(tabId);
    const connected = [...clients.values()].map((c) => c.project);
    // The popup names a project when several are connected.
    const owner = connected.includes(project) ? project : connected.length === 1 ? connected[0] : "";
    await share(tab.id, tab.windowId, title(owner));
  },
  async unshare({ tabId }) {
    await chrome.tabs.ungroup(tabId);
    await sync();
  },
  async pause({ value }) {
    paused = value;
    await chrome.storage.local.set({ paused });
    if (paused) {
      disconnect();
    } else {
      await connect();
    }
  },
};

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id || !requests[message.type]) {
    return false;
  }
  (async () => {
    await ready;
    await requests[message.type](message);
    await connect();
    // A refused connection reports its error a moment later.
    await new Promise((done) => setTimeout(done, 150));
    const tabs = [];
    for (const group of await groups()) {
      for (const tab of await chrome.tabs.query({ groupId: group.id })) {
        const project = group.title.slice(GROUP.length + 2);
        tabs.push({ id: tab.id, title: tab.title, url: tab.url, usable: usable(tab), project });
      }
    }
    const [current] = await chrome.tabs.query({ active: true, currentWindow: true });
    const share = Boolean(current && usable(current) && !tabs.some((t) => t.id === current.id));
    const client = [...clients.values()].map((c) => c.name).join(", ");
    const projects = [...clients.values()].map((c) => c.project);
    reply({ connected: Boolean(port), client, projects, error, paused, tabs, share });
  })();
  return true;
});

// --- start -------------------------------------------------------------------

// While connected, the open port keeps this worker running. The alarm retries after a
// disconnect, and wakes the worker when Chrome stopped it.
chrome.alarms.create(RETRY, { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => connect());
chrome.runtime.onStartup.addListener(() => connect());
chrome.runtime.onInstalled.addListener(() => connect());
connect();

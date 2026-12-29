"""The extensions keep one "cabildo" tab group per window (BROWSER-7).

``background.js`` runs in node with a fake browser API whose calls answer a moment later, as the
real ones do.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from nodejs_wheel import node

SOURCE = Path(__file__).parents[1] / "src" / "cabildo" / "browser"

FAKE = """
const vm = require("node:vm");
const tabs = [1, 2, 3, 4].map((id) => ({ id, windowId: 1, groupId: -1, url: "https://a.test/" }));
const groups = [];
const later = (value) => new Promise((done) => setTimeout(() => done(value), 5));
const api = {
  tabs: {
    query: (q) => later(tabs.filter((t) => q.groupId === undefined || t.groupId === q.groupId)),
    group: async ({ tabIds, groupId, createProperties }) => {
      await later();
      if (groupId === undefined) {
        groupId = 100 + groups.length;
        groups.push({ id: groupId, windowId: createProperties.windowId, title: "" });
      }
      for (const t of tabs) if ([tabIds].flat().includes(t.id)) t.groupId = groupId;
      return groupId;
    },
  },
  tabGroups: {
    query: () => later(groups.filter((g) => tabs.some((t) => t.groupId === g.id))),
    update: async (id, change) => Object.assign(groups.find((g) => g.id === id), change),
  },
  storage: { local: { get: () => later({ paused: true }), set: () => later() } },
  debugger: { getTargets: () => later([]) },
};
// Every other part of the API accepts any call and does nothing.
const anything = (real) =>
  new Proxy(real, {
    get: (target, name) => {
      if (name === "then") return undefined;
      if (!(name in target)) target[name] = anything(function () {});
      else if (typeof target[name] === "object") return anything(target[name]);
      return target[name];
    },
    apply: (target, self, args) => Reflect.apply(target, self, args),
  });
const fake = anything(api);
const context = vm.createContext({ chrome: fake, browser: fake, setTimeout, URL, navigator: {} });
vm.runInContext(require("node:fs").readFileSync(process.argv[1], "utf8"), context);
const titles = () => [...new Set(tabs.map((t) => t.groupId))];
"""


def _run(extension: str, scenario: str) -> list[int]:
    done = node(
        [
            "-e",
            f"{FAKE}\n(async () => {{ {scenario} }})();",
            str(SOURCE / extension / "background.js"),
        ],
        return_completed_process=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize("extension", ["extension", "firefox"])
def test_tabs_shared_at_once_join_one_group(extension):
    scenario = """
      await Promise.all(tabs.map((t) => context.share(t.id, 1)));
      console.log(JSON.stringify(titles()));
    """
    assert _run(extension, scenario) == [100]


@pytest.mark.parametrize("extension", ["extension", "firefox"])
def test_sync_merges_the_groups_of_one_window(extension):
    scenario = """
      for (const t of tabs) {
        const id = await fake.tabs.group({ tabIds: t.id, createProperties: { windowId: 1 } });
        await fake.tabGroups.update(id, { title: "cabildo" });
      }
      await context.sync();
      console.log(JSON.stringify(titles()));
    """
    assert _run(extension, scenario) == [100]

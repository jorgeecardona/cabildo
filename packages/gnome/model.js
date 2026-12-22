// SPDX-License-Identifier: GPL-2.0-or-later
// What the menu shows, and how cabildo is run. No Shell imports, so tests run it with gjs.

import GLib from 'gi://GLib';

const WORKTREES = '/.claude/worktrees/';
const STATE = {waiting: 'waiting', working: 'working', alive: 'idle'};
const ORDER = ['waiting', 'working', 'idle'];

// cabildo's folder, by the same rule as store.home() in Python.
function cabildoHome() {
    const set = GLib.getenv('CABILDO_HOME') || GLib.getenv('AGENT_CHAT_HOME');
    if (set)
        return set;
    const current = GLib.build_filenamev([GLib.get_home_dir(), '.cabildo']);
    const legacy = GLib.build_filenamev([GLib.get_home_dir(), '.agent-chat']);
    const test = GLib.FileTest.EXISTS;
    return !GLib.file_test(current, test) && GLib.file_test(legacy, test) ? legacy : current;
}

// The argv of `cabildo panel`, or null when cabildo is not found. The Python that runs the
// daemon comes first: the PATH of gnome-shell often lacks the virtualenv. `-P` keeps Python
// from importing a `cabildo` folder of the current directory.
export function panelArgv() {
    const panel = ['panel', '--cwd', GLib.get_home_dir(), '--scope', 'all'];
    try {
        const [, bytes] = GLib.file_get_contents(
            GLib.build_filenamev([cabildoHome(), 'daemon.json']));
        const {exe} = JSON.parse(new TextDecoder().decode(bytes));
        if (typeof exe === 'string' && GLib.file_test(exe, GLib.FileTest.IS_EXECUTABLE))
            return [exe, '-P', '-m', 'cabildo.cli', ...panel];
    } catch {
        // No daemon has run here: fall through to PATH.
    }
    const found = GLib.find_program_in_path('cabildo');
    return found ? [found, ...panel] : null;
}

// The running agents of a frame, one group per project. A git worktree made by Claude counts
// as its project. Projects and agents that wait for a person come first.
export function groups(frame) {
    const projects = new Map();
    for (const item of frame.items) {
        if (!item.mark)
            continue;
        const project = item.dir.split(WORKTREES)[0];
        if (!projects.has(project))
            projects.set(project, []);
        projects.get(project).push({
            name: item.agent || item.title,
            title: item.agent ? item.title : '',
            roles: item.roles,
            state: STATE[item.mark],
        });
    }
    const rank = agent => ORDER.indexOf(agent.state);
    return [...projects]
        .map(([project, agents]) => ({project, agents: agents.sort((a, b) => rank(a) - rank(b))}))
        .sort((a, b) => rank(a.agents[0]) - rank(b.agents[0]) ||
            a.project.localeCompare(b.project));
}

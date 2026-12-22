// SPDX-License-Identifier: GPL-2.0-or-later
// Run by tests/test_gnome_extension.py: `gjs -m check.js <case> [argument]`, prints JSON.

import GLib from 'gi://GLib';
import system from 'system';

import {PanelFeed} from '../feed.js';
import {groups, panelArgv} from '../model.js';

const [name, argument] = system.programArgs;

if (name === 'groups') {
    const [, bytes] = GLib.file_get_contents(argument);
    print(JSON.stringify(groups(JSON.parse(new TextDecoder().decode(bytes)))));
} else if (name === 'argv') {
    print(JSON.stringify(panelArgv()));
} else if (name === 'feed') {
    // `argument` is a program that stands in for cabildo. Stop at its first frame.
    const loop = new GLib.MainLoop(null, false);
    let seen = null;
    const feed = new PanelFeed(() => [argument], frame => {
        seen = frame;
        feed.stop();
        loop.quit();
    }, () => loop.quit());
    feed.start();
    loop.run();
    print(JSON.stringify(seen));
}

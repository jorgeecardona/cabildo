// SPDX-License-Identifier: GPL-2.0-or-later
// A top-bar menu of the running agents of every project. It only shows them.

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import St from 'gi://St';

import {Extension} from 'resource:///org/gnome/shell/extensions/extension.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PanelMenu from 'resource:///org/gnome/shell/ui/panelMenu.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import {PanelFeed} from './feed.js';
import {groups, panelArgv} from './model.js';

export default class CabildoExtension extends Extension {
    enable() {
        this._button = new PanelMenu.Button(0.5, this.metadata.name, false);
        this._button.add_child(new St.Icon({
            gicon: Gio.icon_new_for_string(`${this.path}/icons/cabildo-symbolic.svg`),
            style_class: 'system-status-icon',
            y_align: Clutter.ActorAlign.CENTER,
        }));

        this._list = new PopupMenu.PopupMenuSection();
        const scroll = new St.ScrollView({
            style_class: 'cabildo-scroll',
            hscrollbar_policy: St.PolicyType.NEVER,
        });
        scroll.add_child(this._list.actor);
        this._button.menu.box.add_child(scroll);
        this._say('Reading…');

        this._feed = new PanelFeed(panelArgv,
            frame => this._show(frame),
            reason => this._say(reason));
        this._openId = this._button.menu.connect('open-state-changed',
            (_menu, open) => this._feed.setVisible(open));
        Main.panel.addToStatusArea(this.uuid, this._button);
        this._feed.start();
    }

    disable() {
        this._feed.stop();
        this._feed = null;
        this._button.menu.disconnect(this._openId);
        this._list.destroy();
        this._list = null;
        this._button.destroy();
        this._button = null;
    }

    _say(text) {
        this._list.removeAll();
        this._list.addMenuItem(new PopupMenu.PopupMenuItem(text, {reactive: false}));
    }

    _show(frame) {
        // The first frames of a process have no list yet: keep what is shown.
        if (frame.reading)
            return;
        const found = groups(frame);
        if (!found.length) {
            this._say('No agent is running');
            return;
        }
        this._list.removeAll();
        for (const {project, agents} of found) {
            this._list.addMenuItem(new PopupMenu.PopupSeparatorMenuItem(project));
            for (const agent of agents) {
                const roles = agent.roles.length ? ` (${agent.roles.join(', ')})` : '';
                const title = agent.title ? ` · ${agent.title.slice(0, 50)}` : '';
                this._list.addMenuItem(new PopupMenu.PopupMenuItem(
                    `${agent.state}  ${agent.name}${roles}${title}`, {reactive: false}));
            }
        }
    }
}

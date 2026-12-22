// SPDX-License-Identifier: GPL-2.0-or-later
// One `cabildo panel` process: its frames in, `visible` out. No Shell imports.

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

export class PanelFeed {
    // `argv` returns the command, or null when cabildo is not found.
    constructor(argv, onFrame, onGone, retrySeconds = 10) {
        this._argv = argv;
        this._onFrame = onFrame;
        this._onGone = onGone;
        this._retrySeconds = retrySeconds;
        this._visible = false;
        this._proc = null;
        this._cancellable = null;
        this._retry = 0;
    }

    start() {
        const argv = this._argv();
        if (!argv) {
            this._gone('cabildo not found: install it, then run `cabildo service install`');
            return;
        }
        try {
            const launcher = new Gio.SubprocessLauncher({
                flags: Gio.SubprocessFlags.STDIN_PIPE | Gio.SubprocessFlags.STDOUT_PIPE |
                    Gio.SubprocessFlags.STDERR_SILENCE,
            });
            launcher.set_cwd(GLib.get_home_dir());
            this._proc = launcher.spawnv(argv);
        } catch (error) {
            this._gone(error.message);
            return;
        }
        this._cancellable = new Gio.Cancellable();
        this._read(new Gio.DataInputStream({base_stream: this._proc.get_stdout_pipe()}),
            this._cancellable);
        this.setVisible(this._visible);
    }

    // While not visible, `cabildo panel` stops reading, so it uses no CPU.
    setVisible(visible) {
        this._visible = visible;
        const line = `${JSON.stringify({cmd: 'visible', visible})}\n`;
        try {
            this._proc?.get_stdin_pipe().write_all(new TextEncoder().encode(line), null);
        } catch {
            // The process ended: the read reports it.
        }
    }

    stop() {
        if (this._retry)
            GLib.source_remove(this._retry);
        this._retry = 0;
        this._cancellable?.cancel();
        this._cancellable = null;
        this._proc?.force_exit();
        this._proc = null;
    }

    _read(stream, cancellable) {
        stream.read_line_async(GLib.PRIORITY_DEFAULT, cancellable, (source, result) => {
            let line = null;
            try {
                [line] = source.read_line_finish_utf8(result);
            } catch {
                // Cancelled by stop(), or a broken pipe.
            }
            if (cancellable.is_cancelled())
                return;
            if (line === null) {
                this.stop();
                this._gone('cabildo panel ended: run `cabildo panel --once` to see why');
                return;
            }
            let message = null;
            try {
                message = JSON.parse(line);
            } catch {
                // Not one of ours.
            }
            if (message?.type === 'frame')
                this._onFrame(message);
            this._read(stream, cancellable);
        });
    }

    _gone(reason) {
        this._onGone(reason);
        this._retry = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, this._retrySeconds, () => {
            this._retry = 0;
            this.start();
            return GLib.SOURCE_REMOVE;
        });
    }
}

# cabildo for GNOME Shell

A top-bar menu that shows the running Claude Code agents of every project. It shows only: it has
no actions. It needs cabildo installed on the same machine.

Install from this folder, then log out and in:

```bash
gnome-extensions pack --extra-source=feed.js --extra-source=model.js --extra-source=icons \
    --extra-source=LICENSE --force --out-dir=/tmp .
gnome-extensions install --force /tmp/cabildo@cardona-oss.gitlab.io.shell-extension.zip
```

```bash
gnome-extensions enable cabildo@cardona-oss.gitlab.io
```

How it finds cabildo: the Python in `~/.cabildo/daemon.json` (the daemon writes it), else
`cabildo` on the PATH of gnome-shell, which often lacks a virtualenv.

The files here are GPL-2.0-or-later (`LICENSE`), as extensions.gnome.org requires.

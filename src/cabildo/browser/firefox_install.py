"""The local side of the Firefox extension, as ``cabildo browser extension install`` writes it.

It writes the same three things as for Chrome (``chrome_install``): the extension's files, a script
Firefox starts, and the native messaging manifest that allows this extension, and no other, to
start the script.

The extension's files are put together at install: the Firefox sources, the popup and icons of the
Chrome extension, and ``injected.js``, which is Playwright's page script taken from the installed
Playwright package (Apache-2.0).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import playwright

from cabildo import store
from cabildo.browser import chrome_host, chrome_install

EXTENSION_ID = "cabildo@cardona-oss.gitlab.io"  # "gecko.id" of firefox/manifest.json
SOURCE = Path(__file__).parent / "firefox"
SHARED = ("popup.html", "popup.css", "popup.js")  # the same files as in the Chrome extension
# Reads the string literal that holds the page script out of Playwright's bundle.
_EXTRACT = r"""
const fs = require("fs");
const path = require("path");
const lib = path.join(process.argv[1], "package", "lib");
const files = ["coreBundle.js", "generated/injectedScriptSource.js",
  "server/injected/injectedScriptSource.js"];
function pageScript() {
  for (const name of files) {
    const file = path.join(lib, name);
    if (!fs.existsSync(file)) continue;
    const text = fs.readFileSync(file, "utf8");
    const at = Math.max(0, text.indexOf("injectedScriptSource.ts"));
    // The first "source = '...'" after that name: one literal, to the end of its line.
    const found = /\bsource\d* = '/.exec(text.slice(at));
    if (!found) continue;
    const start = at + found.index + found[0].length - 1;
    const literal = text.slice(start, text.indexOf("\n", start)).trim().replace(/;$/, "");
    const source = (0, eval)(literal);
    if (source.includes("var InjectedScript = class")) return source;
  }
  return null;
}
// No process.exit: it would cut off what a pipe has not taken yet.
const source = pageScript();
if (source === null) process.exitCode = 1;
else process.stdout.write(source);
"""
_OPTIONS = {
    "isUnderTest": False,
    "sdkLanguage": "python",
    "testIdAttributeName": "data-testid",
    "stableRafCount": 1,
    "browserName": "firefox",
    "shouldPrependErrorPrefix": False,
    "isUtilityWorld": True,
    "customEngines": [],
    "frameSeq": 0,
}


class PageScriptError(RuntimeError):
    """The installed Playwright holds no page script where this version of cabildo looks."""


def manifest_dir(home: Path | None = None, platform: str = sys.platform) -> Path | None:
    """Where Firefox looks for this user's native messaging manifests; None without Firefox."""
    home = home or Path.home()
    if platform == "darwin":
        support = home / "Library" / "Application Support"
        if not (support / "Firefox").is_dir():
            return None
        return support / "Mozilla" / "NativeMessagingHosts"
    # Firefox 147 and later keeps new profiles under ~/.config, and reads the manifests of ~/.
    if not ((home / ".mozilla").is_dir() or (home / ".config" / "mozilla").is_dir()):
        return None
    return home / ".mozilla" / "native-messaging-hosts"


def page_script() -> str:
    """``injected.js``: Playwright's page script, made once per page as ``cabildoInjected``.

    Raises:
        PageScriptError: the installed Playwright has no page script this code can find.
    """
    driver = Path(playwright.__file__).parent / "driver"
    node = driver / ("node.exe" if sys.platform == "win32" else "node")
    done = subprocess.run(
        [str(node), "-e", _EXTRACT, str(driver)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if done.returncode:
        msg = f"no page script found in the Playwright of {driver}: {done.stderr.strip()}"
        raise PageScriptError(msg)
    return (
        "// Playwright's page script, Copyright (c) Microsoft Corporation, Apache License 2.0.\n"
        "globalThis.cabildoInjected ??= (() => {\n"
        "const module = {};\n"
        f"{done.stdout}\n"
        f"return new (module.exports.InjectedScript())(globalThis, {json.dumps(_OPTIONS)});\n"
        "})();\n"
        "void 0;\n"
    )


def build(directory: Path) -> Path:
    """Put the extension's files into ``directory``, for Firefox to load."""
    script = page_script()  # first: nothing is written when it fails
    shutil.copytree(SOURCE, directory, dirs_exist_ok=True)
    for name in SHARED:
        shutil.copyfile(chrome_install.SOURCE / name, directory / name)
    shutil.copytree(chrome_install.SOURCE / "icons", directory / "icons", dirs_exist_ok=True)
    (directory / "injected.js").write_text(script, encoding="utf-8")
    return directory


def install(manifests: Path, python: str = sys.executable) -> chrome_install.Installed:
    """Write the extension, the host script and the manifest into the folder ``manifests``."""
    root = chrome_host.socket_dir(chrome_host.FIREFOX)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    extension = build(root / "extension")
    script = root / "host"
    script.write_text(
        chrome_install.host_script(python, store.home(), "--firefox"), encoding="utf-8"
    )
    script.chmod(0o700)
    manifest = {
        "name": chrome_host.FIREFOX.host_name,
        "description": "cabildo: lets its Firefox extension talk to local agents",
        "path": str(script),
        "type": "stdio",
        "allowed_extensions": [EXTENSION_ID],
    }
    path = manifests / f"{chrome_host.FIREFOX.host_name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return chrome_install.Installed(extension, (path,))


def status() -> list[str]:
    """The Firefox lines of ``cabildo browser extension status``; empty without Firefox."""
    directory = manifest_dir()
    if directory is None:
        return []
    path = directory / f"{chrome_host.FIREFOX.host_name}.json"
    if not path.is_file():
        return ["Firefox: not installed: run `cabildo browser extension install`"]
    hosts = chrome_install.running_hosts(chrome_host.socket_dir(chrome_host.FIREFOX))
    state = (
        f"connected: {hosts} Firefox"
        if hosts
        else "not connected: load the extension in Firefox, or open its popup to see why"
    )
    return [f"manifest: {path}", state]

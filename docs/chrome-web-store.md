# Publish the Chrome extension

The GitLab job `chrome-extension` builds `cabildo-chrome.zip` on `main` and, when its variables
are set, uploads each new version to the Chrome Web Store and submits it for review.

To release a version, raise `version` in `src/cabildo/browser/extension/manifest.json` and push.
Build the zip yourself with:

```bash
uv run --no-project scripts/chrome_store.py package
```

## The store item

The item is [`hejanomgpadlklndbdpialjmdabpboel`](https://chromewebstore.google.com/detail/cabildo/hejanomgpadlklndbdpialjmdabpboel). The manifest's `key` is the public key the store
gave it, and `EXTENSION_ID` in `browser/chrome_install.py` is its ID, so a copy loaded from the
repo and a copy from the store connect the same way.

The first version was uploaded by hand: the API cannot create an item. Before the first review,
fill the tabs of the [dashboard](https://chrome.google.com/webstore/devconsole) with the texts
below, then submit.

## Publish from CI, once

1. In the [Google Cloud console](https://console.cloud.google.com), enable the
   **Chrome Web Store API** in a project, create a service account with no roles, and create a
   JSON key for it.
2. In the dashboard, under **Account**, add the service account's email.
3. In GitLab, under Settings, CI/CD, Variables, add with environment `chrome-web-store`,
   protected:

| Key | Type | Value |
|---|---|---|
| `CWS_SERVICE_ACCOUNT` | File | the JSON key |
| `CWS_PUBLISHER_ID` | Variable | publisher ID, from the dashboard's Account page |
| `CWS_ITEM_ID` | Variable | the item ID |

Google's guide:
[service accounts](https://developer.chrome.com/docs/webstore/service-accounts).

## Store listing tab

- Category: Developer Tools. Language: English.
- Icon: `src/cabildo/browser/extension/icons/128.png`.
- Screenshot: `store/chrome/screenshot.png`.
- Homepage URL: `https://gitlab.com/cardona-oss/cabildo`.
- Support URL: `https://gitlab.com/cardona-oss/cabildo/-/work_items`. The store refuses
  `/-/issues`, which answers 404 without sign-in.
- Description:

```text
cabildo lets the coding agents on your computer use the tabs you choose, in your own Chrome,
with the sites you are already signed in to.

Agents reach only the web pages in the "cabildo" tab groups, one for each project. Press "Share this tab" in the
popup to add one, turn the switch off to stop every agent, or press Cancel on Chrome's
debugging bar.

It needs the free, open source cabildo program on the same computer (Linux or macOS):
  uv tool install cabildo
  cabildo browser extension install

The extension talks only to that program, over Chrome's native messaging.
Source code and documentation: https://gitlab.com/cardona-oss/cabildo
```

## Privacy tab

Single purpose:

```text
Let the cabildo agents on the user's computer read and operate the web pages in the tabs the user
shares, in the tab groups named "cabildo", one for each project.
```

Permission justifications:

| Permission | Text |
|---|---|
| `debugger` | Reads and operates the pages of shared tabs (click, type, screenshot) through the DevTools Protocol. Commands are limited to a fixed list and to tabs of the "cabildo" group. |
| `nativeMessaging` | Connects to the cabildo program on the user's computer, the only party the extension talks to. |
| `tabs` | Reads the address and title of shared tabs, to refuse pages that are not web pages and to list them in the popup. |
| `tabGroups` | Finds the "cabildo" tab group, which is how the user chooses the shared tabs. |
| `storage` | Stores whether the user turned the extension off. |
| `alarms` | Connects again after the local program restarts. |
| host `file:///*` (optional) | Never requested. It makes Chrome show "Allow access to file URLs" for the extension. With that setting on, Chrome lets the extension give a file input a local file by its path, which an upload over 50 MB needs. The extension refuses to open `file:` pages. |

Remote code, when the form asks: yes. The reason:

```text
Through the chrome.debugger API only, the local cabildo program of the user sends DevTools
commands, including JavaScript to evaluate in pages of shared tabs. The extension itself loads
and evaluates no remote code.
```

Data usage: select **Authentication information**, **Web history**, **User activity** and
**Website content**: the extension passes a page's requests to cabildo, with their bodies and
headers other than cookie headers. Then read the [privacy policy](chrome-extension-privacy.md)
and select the three certifications: they are yours.

Privacy policy URL: `https://cardona-oss.gitlab.io/cabildo/chrome-extension-privacy/`

## Test instructions tab

```text
The extension needs a local program. On Linux or macOS:
1. uv tool install cabildo
2. cabildo browser extension install
3. Reload the extension. Its popup says "Connected".
4. Press "Share this tab" on any web page. To drive it, add the MCP server
   "cabildo browser serve --chrome" to an MCP client.
```

Review can take longer for extensions with the `debugger` permission, and Google can refuse it.

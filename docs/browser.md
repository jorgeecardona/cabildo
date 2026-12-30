# The agent browser

Run `cabildo browser` to see and manage the browser that your agents use. Every agent session
starts its own visible Chrome, so these commands show what is running and keep it healthy.

## Commands

```bash
cabildo browser status
```

Lists the browser servers and the Chrome processes under them, with age and memory. Also shows
whether the saved login is empty or old.

```bash
cabildo browser reap --dry-run
cabildo browser reap
```

Stops the servers whose Claude session is gone, and Chrome processes that lost their server.
`--dry-run` only lists them. `--all` also stops servers of live sessions, except the one that runs
the command; add `--include-mine` to stop that one too.

```bash
cabildo browser login
```

Opens the profile that holds your logins in plain Chrome, with no automation flag, so Google
sign-in works. Log into your sites, then close the window. A second window then opens and closes
by itself: it reads the cookies. They go to the storage-state file with mode 600, and new agent
browsers start from it. Running agent browsers add the new cookies on their next tool call.

The file is `--storage-state` of the `cabildo-browser` entry, or
`~/.claude/mcp-servers/playwright/storage-state.json` when there is none. To save somewhere else,
pass `--storage-state PATH` to `cabildo browser login`.

A login that an agent browser makes can be kept too. After you log in in that window (two-step
verification included), the agent calls `browser_save_logins(["splitwise.com"])`. Only cookies of
the named domains are merged into the file, under a lock, so browsers that run at the same time
do not overwrite each other. The first page result of a server also says when the file is missing,
empty or older than 30 days.

```bash
cabildo browser doctor
```

Reads the `cabildo-browser` entry in `~/.claude.json` and exits 1 if it breaks a rule:

- `--isolated` must be set, so no two agents share a profile lock.
- `--user-data-dir` must not be set.
- Nothing may turn headless on: not `--headless`, not an environment variable, not a config file.

## Use cabildo as the browser server

`cabildo browser serve` is an MCP server built on the Python Playwright package. To use it, set
the `cabildo-browser` entry in `~/.claude.json` to:

```json
{
  "command": "cabildo",
  "args": ["browser", "serve", "--isolated", "--storage-state", "/home/you/.claude/mcp-servers/playwright/storage-state.json"]
}
```

The server starts Chrome on the first tool call. It has no headless mode: `--headless` and
`--user-data-dir` are refused.

It offers these tools: `browser_navigate`, `browser_navigate_back`, `browser_snapshot`,
`browser_click`, `browser_type`, `browser_fill_form`, `browser_press_key`, `browser_hover`,
`browser_select_option`, `browser_take_screenshot`, `browser_evaluate`, `browser_wait_for`,
`browser_tabs`, `browser_console_messages`, `browser_network_requests`, `browser_handle_dialog`,
`browser_file_upload`, `browser_resize`, `browser_login`, `browser_save_logins` and
`browser_close`. Parameter names are snake_case, for
example `double_click` and `full_page`.

Not available yet: `browser_drag`, `browser_drop`, `browser_find`, `browser_network_request` and
`browser_run_code_unsafe`.

## Pick a screen size

By default `cabildo browser serve` opens Chrome at 1280x800. Pass `--size` to use a different
size at launch. The browser window and viewport are both set to that size.

```bash
cabildo browser serve --size iphone-15
cabildo browser serve --size laptop-14
cabildo browser serve --size 1440x900
```

Run `cabildo browser sizes` to see the full list:

```text
laptops:
  laptop-13              1470x956    13-inch MacBook Air
  laptop-14              1512x982    14-inch MacBook Pro
  laptop-15              1536x864    15.6-inch Windows laptop (125% scaling)
  laptop-16              1728x1117   16-inch MacBook Pro

phones:
  iphone-se              375x667     iPhone SE (3rd gen)
  iphone-15              393x659     iPhone 15
  iphone-15-pro-max      430x739     iPhone 15 Pro Max
  pixel-7                412x839     Pixel 7
  galaxy-s23             360x780     Galaxy S23 / S24

tablets:
  ipad-mini              768x1024    iPad Mini
  ipad                   768x1024    iPad
  ipad-pro-11            834x1194    iPad Pro 11
  ipad-pro-13            1024x1366   iPad Pro 13

desktop:
  default                1280x800    Default (current window size)
  desktop                1920x1080   Desktop 1080p
  wide                   2560x1440   Wide 1440p
```

Short aliases: `phone` (iphone-15), `tablet` (ipad), `laptop` (laptop-14).

Append `-landscape` to any phone or tablet name to swap width and height:

```bash
cabildo browser serve --size ipad-landscape
```

Pass `WIDTHxHEIGHT` for a custom size not in the list:

```bash
cabildo browser serve --size 1920x1200
```

Agents can also resize the viewport mid-session with `browser_resize`:

```
browser_resize(size="iphone-15")
browser_resize(size="iphone-15-landscape")
browser_resize(width=1280, height=800)
```

Note: `--chrome` and `--firefox` drive your own browser window and ignore `--size`. `browser_resize`
is also refused on those modes.

## Use your own Chrome

The cabildo extension lets agents use tabs of the Chrome you already work in, with your logins.
No browser is started, and no network port is opened for Chrome.

1. Install the local side:

    ```bash
    cabildo browser extension install
    ```

2. In Chrome, add [cabildo from the Chrome Web Store](https://chromewebstore.google.com/detail/cabildo/hejanomgpadlklndbdpialjmdabpboel).

3. Give agents the tools, as the `cabildo-chrome` server:

    ```bash
    claude mcp add --scope user cabildo-chrome -- cabildo browser serve --chrome
    ```

To run the extension of your installed cabildo instead of the store copy, open
`chrome://extensions`, turn on **Developer mode**, press **Load unpacked** and pick the folder
that step 1 printed. Both copies have the same ID, so remove one before you add the other.

The tools have the same names as those of `cabildo-browser`. Agents open their tabs in a green
tab group named `cabildo: <project>`. Each project has its own group and its own window, so
several projects use your Chrome at the same time.

To share a tab you already have open, open it, click the extension's icon and press
**Share this tab**, or drag it into a project's group. With several projects connected, pick the
project in the list above the button. To stop, press `×` beside the tab in the popup.

A group named `cabildo`, with no project, goes to the connected project when there is only one.

### What an agent can reach

The extension checks these on every command. Chrome itself does not: the extension's `debugger`
permission covers every tab.

- Tabs: only those of its project's group, `cabildo: <project>`. It cannot reach the group of
  another project. Any group with that name counts, also one you made for something else, or one
  Chrome synced from another computer. A link opened from a shared tab joins the group.
- Pages: web pages only. `file:`, `chrome:` and extension pages are refused.
- Sites: any, in those tabs. An agent can open your bank in a shared tab, and you are signed in
  there.
- Cookies: the DevTools commands that read them are refused, and cookie headers are removed from
  what Chrome reports about requests. A script in a shared tab reads what the page can read.
- Files: `browser_file_upload` can give a page any file your user can read.
  To upload more than 50 MB in one call, open `chrome://extensions`, then Details of the cabildo
  extension, and turn on "Allow access to file URLs". Chrome then reads the file by its path.
  The setting is there from version 0.0.2 of the extension. With it off, cabildo copies the files
  into the page: 50 MB in total at most, about one second for each MB. The setting does not let
  an agent open `file:` pages: the extension refuses them.
- Other extensions: a script an agent runs in a shared tab can also run where another extension's
  scripts run in that page, such as a password manager's.
- Programs: any program that runs as your user can connect to the extension, not only cabildo.

To stop agents, turn the switch in the popup off. Chrome shows a "started debugging this browser"
bar while an agent is connected; its **Cancel** button turns the switch off too.

`cabildo browser extension status` says whether it is installed and connected. The popup shows
why it is not connected.

### How it connects

```mermaid
flowchart LR
    A[cabildo browser serve --chrome] -- Unix socket --> H[cabildo browser extension host]
    H -- native messaging --> E[extension] -- chrome.debugger --> T[tabs of the group]
```

Chrome starts the host when the extension connects. The socket is
`~/.cabildo/chrome/host-<pid>.sock`, readable by your user only. Playwright, in the browser
server, connects to a WebSocket on a random local port and path for that one process.

### When a tab stops answering

A tool call on your Chrome ends with an error after 60 seconds without an answer. The error names
the part that is stuck and says what to do:

| Stuck part | What it means | What to do if the next call fails too |
|---|---|---|
| the extension's host | Chrome closed, or the extension was reloaded or switched off | Open the popup: it says why |
| the extension | Its worker, or the host, did not answer a check | Press its reload button in `chrome://extensions` |
| Chrome's debugger for a tab | The extension answers, the tab does not | Close the tab and share the page in a new one |
| the page in a tab | Chrome answers for the tab, the page does not | Close what Chrome shows over the page, or reload it |

After the error cabildo leaves your Chrome, and the next call connects again.

Steps that have their own limit add it to the 60 seconds:

- `browser_wait_for`: its `time`, and 30 seconds for each of `text` and `text_gone`.
- `browser_fill_form` and `browser_type` with `submit`: 30 seconds for each action after the first.
- A Cloudflare check that waits for you: 120 seconds.
- `browser_login`: the time 1Password takes is not counted.

A `browser_evaluate` function that runs longer than 60 seconds is cut. Use `browser_wait_for` to
wait for a page.

### Busy Chrome, hidden windows and the log

Use this when agents report "the browser is in use" or a click or screenshot that does not end.

- **Busy.** A second agent of the same project waits for the first one to let go, up to
  `wait_seconds` (90). It then gets the name of the holder.
- **Idle.** An agent lets go of your Chrome after `idle_release_seconds` (300) with no tool call.
  Its next call connects again, and its first answer says that tab numbers may have changed.
  Set `idle_release_seconds = 0` to never let go.
- **Hidden window.** Chrome draws a page only while a person could see it. A click or screenshot
  on a minimized or covered window can wait until the call's deadline. The error then says if the
  window is minimized or the tab is behind another one. Bring the window forward, or ask the agent
  to use `browser_evaluate`. Needs the extension 0.0.3: press **Reload** beside it in
  `chrome://extensions`.
- **Log.** `~/.cabildo/browser.log` has one JSON line for each tool error, stuck call, wait,
  refusal and idle release, with the window state of the tab. It moves to `browser.log.1` at 1 MB.

Both times are in `~/.cabildo/config.toml`, in seconds:

```toml
[browser]
wait_seconds = 90
idle_release_seconds = 300
```

### A site refuses the browser

When a site answers a tab with HTTP 403 or 429, or Stripe refuses a payment, you get a desktop
notification at once. The agent's next answer says to stop, and the tab is yours to finish by
hand. In your Chrome the agent also lets go of the tab. Firefox has no such report yet.

cabildo does not hide from site checks. With the extension connected, a page can see that input
from `browser_type` with no `slowly` arrives with no key presses, and that Chrome's debugging bar
makes the window's content shorter. `navigator.webdriver` stays false.

### Limits

- One agent of a project uses your Chrome at a time. A second one of that project waits up to 90
  seconds, then is told who holds it (see [Busy Chrome](#busy-chrome-hidden-windows-and-the-log)).
- One Chrome profile at a time. With the extension on in two, agents are told to turn one off.
- Linux and macOS. Chrome and Chromium, version 125 or later.
- `browser_resize` and `browser_save_logins` are refused: it is your window, with your logins.
- After `browser_navigate_back`, a snapshot can miss the content of a frame from another site.
  Navigate to the page again to see it.
- Several projects at once need the extension 0.0.5. With an older one, one agent uses your
  Chrome at a time. Firefox is still one agent at a time.
- Two repositories with the same folder name share one group and take turns.
- Unpacked copy: after you upgrade cabildo, run `cabildo browser extension install` again and
  press the reload button of the extension in `chrome://extensions`. Chrome updates the store copy
  itself.

## Use your own Firefox

The same extension idea, for the Firefox you already work in. It needs Firefox 139 or later and
is tested with 153 ESR on Linux. It is not on addons.mozilla.org yet.

1. Install the local side. It also writes the extension's files:

    ```bash
    cabildo browser extension install
    ```

2. In Firefox, open `about:debugging#/runtime/this-firefox`, press **Load Temporary Add-on** and
   pick `~/.cabildo/firefox/extension/manifest.json`. Firefox removes it when it closes: load it
   again after a restart.

3. Give agents the tools, as the `cabildo-firefox` server:

    ```bash
    claude mcp add --scope user cabildo-firefox -- cabildo browser serve --firefox
    ```

Sharing tabs, the popup and the limits work as in Chrome, with one tab group named `cabildo`:
agents reach only the web pages of that group, one agent and one Firefox profile at a time. The extension's
badge shows `on` while an agent is connected. Firefox shows no other bar.

### What differs from Chrome

Firefox has no `debugger` permission, so the tools run as scripts in the page.

| Tool or case | In Firefox |
|---|---|
| Clicks and key presses | Made by a script (`event.isTrusted` is false). A site can ignore them. Typed text is trusted |
| `browser_evaluate` | Refused on a page whose Content Security Policy forbids scripts from text |
| Dialogs (`alert`, `confirm`) | No tool can answer them. Close them in Firefox |
| Frames | Only the page itself: the content of an `iframe` is not in the snapshot |
| `browser_hover` | Fires the mouse events; `:hover` styles do not apply |
| Console messages | Those written while a page starts to load can be missed |
| Network requests | Method, address and status |

`browser_file_upload` can give a page any file your user can read, and a script in a shared tab
can do what the page can do, as you.

The snapshot, its element refs and the selectors come from Playwright's own page script, which
`install` copies from the installed Playwright. Run `install` again after you upgrade cabildo, and
press **Reload** beside the extension in `about:debugging`.

## Passkeys kept in 1Password

Use this to let agents sign in to a site with a passkey. Each site needs a new passkey, made once
by the agent browser. Passkeys you already saved in 1Password cannot be used: 1Password gives no
tool access to them.

Set up, once:

1. Create a service account that can **read and write** one vault (see
   [Limit what cabildo can read](#limit-what-cabildo-can-read)). A read-only service account
   cannot be edited: create a new one and revoke the old one.
2. If `op` can read several vaults, name the vault in `~/.cabildo/config.toml`:

   ```toml
   [browser.passkey]
   vault = "cabildo"
   ```

Add a passkey, once per site:

1. Ask the agent to add a passkey for the site. It signs in and opens the security settings.
2. It calls `browser_passkey_register`, clicks the site's button that adds a passkey, and calls
   `browser_passkey_save`.

Sign in: the agent opens the sign-in page, calls `browser_passkey_login`, and clicks the site's
passkey button.

How it works:

- Chrome's virtual authenticator holds the key in one tab. Chrome refuses a page that asks to sign
  for another site, and page script cannot read the private key.
- Each passkey is a Secure Note tagged `cabildo-passkey`, with the page's origin as its website
  URL. The private key is in a concealed field. It reaches `op` on stdin, never on a command line,
  and no tool returns it.
- `browser_passkey_login` loads only a passkey whose website URL is the page's origin (`https`, or
  `http://localhost`). The authenticator is removed when the tab leaves that origin.
- `browser_passkey_register` first creates and deletes a test item (`cabildo write test`), so a
  site gets no passkey that cannot be stored. 1Password keeps the deleted item in Recently Deleted.
- Chrome only: not with `--chrome` or `--firefox` (your own browser).

Know before you use it:

- An agent that can call `browser_passkey_login` signs in to that site without asking you.
- Any program that has the service account token can read the private keys in that vault, and can
  change or delete its items.
- To remove a passkey, delete it on the site, then delete the item in 1Password.

## Log in from 1Password

Use this when a saved login has expired. The agent calls `browser_login`, and the server fills the
form from 1Password. The password never reaches the agent.

1. Install `op`.
2. Limit what cabildo can read. Without this step it can read every vault of your account (see
   the next section).
3. Give each Login item the website URL of its site. That URL is what ties the item to a page.

The agent calls `browser_login(username_target, password_target)` on the
login page. The server lists your Login items (`op item list`) and uses the one whose website URL
has the page's origin: same `https`, host and port. The targets are refs from `browser_snapshot`.
Set `submit` to press Enter in the last field.

If several items match, the answer lists them (title and vault). The agent calls again with
`site` set to one title. A title only picks among items already matched to the page.

### Limit what cabildo can read

Use a 1Password service account that can read one vault. Cabildo then lists and reads only that
vault. 1Password enforces the limit, not cabildo.

1. On 1Password.com, create a service account at
   `start.1password.com/developer-tools/infrastructure-secrets/serviceaccount/`.
2. Turn off "can create vaults". Give it read access to one vault, for example `cabildo`, and
   put the logins for agents in that vault. A service account cannot be given your Personal,
   Private, Employee or default Shared vault.
3. Save the token in a vault that the service account cannot read. The token is shown once.
4. Add it to `~/.config/cabildo/env` and make the file private:

   ```bash
   chmod 600 ~/.config/cabildo/env
   ```

   ```text
   OP_SERVICE_ACCOUNT_TOKEN=ops_...
   ```

The file follows `$XDG_CONFIG_HOME`. A variable of the same name in the environment of the
process wins. If the line is empty, is an `op://` reference, or the file can be read by others,
cabildo refuses to call `op`. It never falls back to your full account.

A service account cannot be edited later. To change its vaults, create a new one and revoke the
old one.

Agents that run `op` in a shell are not limited by this file. For them, also turn off Settings >
Developer > Integrate with 1Password CLI in the 1Password app, and do not export the token.

### Pin a login

Optional: pin a login in `~/.cabildo/config.toml`. A table for the page's origin wins over an
item, and lets you name the fields:

```toml
[browser.login.github]
origin   = "https://github.com"
username = "op://Cabildo/GitHub/username"
password = "op://Cabildo/GitHub/password"
otp      = "op://Cabildo/GitHub/one-time password?attribute=otp"
```

`otp` is optional. The file is read only from `~/.cabildo/config.toml`, never from a repo. With
`site = "github"` the agent picks a table by name.

Every target is optional. A site that asks for the one-time code on a second page needs a second
call with only the code: `browser_login(otp_target=...)`. A site that asks for the password
on its own page needs a call with only `password_target`. Each call is checked as in the rules
below. A login found without a table reads `username`, `password` and `one-time password` from the
item.

Rules the server enforces:

- The page must be on the login's origin exactly (the table's `origin`, or the item's website URL):
  same scheme, host and port. Otherwise nothing is read and nothing is filled.
- Each field must be in a document on that origin. A frame from another origin is refused.
- The password goes only into a password field.
- The password and the code are hidden in every tool result until the page navigates. While they
  are in the page, `browser_evaluate` is refused.
- The agent can name a site or an item title. It cannot pass an `op://` reference of its own.

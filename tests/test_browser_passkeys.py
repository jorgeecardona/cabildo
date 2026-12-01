"""Passkeys: stored in one 1Password vault, loaded only on their origin, never shown."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cabildo import config, onepassword
from cabildo.browser import passkeys, server
from cabildo.mcp_stdio import McpServer

SITE = "https://github.com"
KEY = "TUlHSEFnRUFNQk1HQnlxR1NNNDlBZ0VHQ0NxR1NNNDlBd0VI"  # a made-up value
VAULT = onepassword.Vault("v" * 26, "cabildo")
RAW = {
    "credentialId": "Y3JlZA==",
    "isResidentCredential": True,
    "rpId": "github.com",
    "privateKey": KEY,
    "userHandle": "AQID",
    "userName": "octo",
    "signCount": 1,
    "backupEligibility": True,
    "backupState": False,
}


class Vaults:
    """1Password as a dict of item templates."""

    def __init__(self, vaults: list[onepassword.Vault] | None = None) -> None:
        self.vaults = [VAULT] if vaults is None else vaults
        self.items: dict[str, dict[str, Any]] = {}
        self.deleted: list[str] = []
        self.read: list[str] = []
        self.refuse = ""
        self.made = 0

    def store(self, vault: str = "") -> passkeys.Store:
        return passkeys.Store(
            vault=vault,
            list_vaults=lambda: self.vaults,
            list_tagged=self.list_tagged,
            fields=self.fields,
            create_item=self.create,
            delete_item=self.delete,
        )

    def create(self, _vault: str, template: dict[str, Any], *, hide: Any = ()) -> str:
        if self.refuse:
            raise onepassword.OpError(self.refuse)
        self.made += 1
        key = f"item{self.made}"
        self.items[key] = template
        return key

    def delete(self, _vault: str, item: str) -> None:
        self.deleted.append(item)
        del self.items[item]

    def list_tagged(self, vault: str, tag: str) -> list[onepassword.Item]:
        return [
            onepassword.Item(key, t["title"], vault, "cabildo", tuple(u["href"] for u in t["urls"]))
            for key, t in self.items.items()
            if tag in t.get("tags", [])
        ]

    def fields(self, _vault: str, item: str) -> dict[str, onepassword.Secret]:
        self.read.append(item)
        return {f["label"]: onepassword.Secret(f["value"]) for f in self.items[item]["fields"]}


class DevTools:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any] | None]] = []
        self.credentials: list[dict[str, Any]] = []
        self.listeners: dict[str, Callable[[Any], None]] = {}
        self.detached = False
        self.refuse_load = False

    def on(self, event: str, f: Callable[[Any], None]) -> None:
        self.listeners[event] = f

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append((method, params))
        if method == "WebAuthn.addVirtualAuthenticator":
            return {"authenticatorId": "a1"}
        if method == "WebAuthn.getCredentials":
            return {"credentials": self.credentials}
        if method == "WebAuthn.addCredential":
            if self.refuse_load:
                msg = f"Protocol error: bad credential {params}"
                raise RuntimeError(msg)
            assert params
            self.credentials.append(params["credential"])
        return {}

    async def detach(self) -> None:
        self.detached = True

    def site_creates(self, raw: dict[str, Any] = RAW) -> None:
        self.credentials.append(raw)
        self.listeners["WebAuthn.credentialAdded"]({"authenticatorId": "a1", "credential": raw})


class Page:
    def __init__(self, url: str = f"{SITE}/settings") -> None:
        self.url = url
        self.sessions: list[DevTools] = []
        self.context = self

    async def new_cdp_session(self, _page: object) -> DevTools:
        self.sessions.append(DevTools())
        return self.sessions[-1]


def stored(vaults: Vaults, origin: str = SITE, raw: dict[str, Any] = RAW) -> str:
    where = passkeys.allowed_origin(origin)
    return vaults.store().add(passkeys.Passkey.from_chrome(raw), where)


def test_the_template_keeps_the_key_concealed_and_reads_back() -> None:
    made = passkeys.Passkey.from_chrome(RAW)
    item: Any = passkeys.template(made, passkeys.allowed_origin(f"{SITE}/x?y=1"))
    assert item["title"] == "cabildo passkey: github.com (octo)"
    assert item["category"] == "SECURE_NOTE"  # never a Login, which browser_login would fill
    assert item["urls"] == [{"href": SITE}]
    key, data = item["fields"]
    assert (key["type"], key["value"]) == ("CONCEALED", KEY)
    assert KEY not in data["value"]
    back = passkeys.from_fields(
        {f["label"]: onepassword.Secret(f["value"]) for f in item["fields"]}
    )
    assert back == made
    assert KEY not in repr(back)


@pytest.mark.parametrize("found", [{}, {"credential": "x", "private key": "y"}])
def test_an_item_that_is_no_passkey_is_refused(found: dict[str, str]) -> None:
    with pytest.raises(passkeys.PasskeyError):
        passkeys.from_fields({k: onepassword.Secret(v) for k, v in found.items()})


def test_the_sign_count_only_goes_up() -> None:
    assert passkeys.next_sign_count(1, now=1000.5) == 1000
    assert passkeys.next_sign_count(2000, now=1000.0) == 2000


@pytest.mark.parametrize("url", ["http://github.com", "about:blank", "http://127.0.0.1:8000"])
def test_passkeys_need_https_or_localhost(url: str) -> None:
    with pytest.raises(passkeys.PasskeyError):
        passkeys.allowed_origin(url)


def test_localhost_is_allowed_over_http() -> None:
    assert str(passkeys.allowed_origin("http://localhost:3000/a")) == "http://localhost:3000"


def test_the_vault_is_the_only_one_or_the_configured_one() -> None:
    two = [VAULT, onepassword.Vault("w" * 26, "Personal")]
    assert Vaults().store().vault_id() == VAULT.id
    assert Vaults(two).store("Personal").vault_id() == "w" * 26
    for store in (Vaults(two).store(), Vaults(two).store("nope"), Vaults([]).store()):
        with pytest.raises(passkeys.PasskeyError, match="cannot choose"):
            store.vault_id()


def test_the_write_check_leaves_nothing_behind() -> None:
    vaults = Vaults()
    vaults.store().check_write()
    assert vaults.items == {}
    assert vaults.deleted == ["item1"]


def test_find_reads_only_the_item_of_the_page_origin() -> None:
    vaults = Vaults()
    stored(vaults, "https://evil.test")
    title = stored(vaults)
    found, key = vaults.store().find(f"{SITE}/login")
    assert (found, key.credential_id) == (title, RAW["credentialId"])
    assert vaults.read == ["item2"]
    for url in ("https://github.com.evil.test", "https://sub.github.com"):
        with pytest.raises(passkeys.PasskeyError, match="no passkey"):
            vaults.store().find(url)
    assert vaults.read == ["item2"]


def test_find_asks_which_when_several_match() -> None:
    vaults = Vaults()
    stored(vaults)
    second = stored(vaults, raw={**RAW, "userName": "other"})
    with pytest.raises(passkeys.PasskeyError, match="several"):
        vaults.store().find(SITE)
    assert vaults.store().find(SITE, second.upper())[0] == second


def test_register_stores_the_passkey_when_the_site_creates_it() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        tabs = passkeys.Tabs(store=vaults.store())
        assert "ready" in await tabs.register(page)
        page.sessions[0].site_creates()
        answer = await tabs.save()
        assert answer == "stored in 1Password: cabildo passkey: github.com (octo)"
        assert KEY not in answer
        assert await tabs.save() == "no new passkey since the last call"
        assert await tabs.close() == ""
        assert len(vaults.items) == 1  # stored once, though both the event and the list had it
        assert page.sessions[0].detached

    asyncio.run(go())


def test_register_is_refused_before_the_site_is_touched_without_write_access() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        vaults.refuse = "Permission: (101)"
        with pytest.raises(onepassword.OpError):
            await passkeys.Tabs(store=vaults.store()).register(page)
        assert page.sessions == []

    asyncio.run(go())


def test_a_failed_store_is_tried_again() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        tabs = passkeys.Tabs(store=vaults.store())
        await tabs.register(page)
        vaults.refuse = "network down"
        page.sessions[0].site_creates()
        answer = await tabs.save()
        assert answer.startswith("refused: 1 new passkey(s) not stored: network down")
        vaults.refuse = ""
        assert (await tabs.save()).startswith("stored in 1Password")

    asyncio.run(go())


def test_close_warns_about_a_passkey_that_is_lost() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        tabs = passkeys.Tabs(store=vaults.store())
        await tabs.register(page)
        vaults.refuse = "network down"
        page.sessions[0].site_creates()
        warning = await tabs.close()
        assert "https://github.com" in warning
        assert "lost" in warning
        assert KEY not in warning

    asyncio.run(go())


def test_leaving_the_origin_removes_the_authenticator() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        stored(vaults)
        tabs = passkeys.Tabs(store=vaults.store())
        await tabs.login(page)
        tabs.navigated(page, f"{SITE}/home")
        assert not page.sessions[0].detached
        tabs.navigated(page, "https://evil.test/")
        await tabs.close()
        assert page.sessions[0].detached

    asyncio.run(go())


def test_login_loads_with_a_higher_count_and_stores_nothing() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        stored(vaults)
        tabs = passkeys.Tabs(store=vaults.store())
        answer = await tabs.login(page)
        assert KEY not in answer
        loaded = page.sessions[0].credentials[0]
        assert loaded["privateKey"] == KEY
        assert loaded["signCount"] > RAW["signCount"]
        assert loaded["backupEligibility"] is True
        assert "stored" not in await tabs.save()
        await tabs.close()
        assert len(vaults.items) == 1

    asyncio.run(go())


def test_a_page_that_moved_while_op_waited_gets_no_key() -> None:
    async def go() -> None:
        vaults, page = Vaults(), Page()
        stored(vaults)
        real = vaults.fields

        def moved(vault: str, item: str) -> dict[str, onepassword.Secret]:
            page.url = "http://evil.test/"
            return real(vault, item)

        vaults.fields = moved  # type: ignore[method-assign]
        with pytest.raises(passkeys.PasskeyError):
            await passkeys.Tabs(store=vaults.store()).login(page)
        assert page.sessions == []

    asyncio.run(go())


def test_a_page_that_moved_while_the_key_was_loaded_loses_it_again() -> None:
    class Moving(Page):
        async def new_cdp_session(self, _page: object) -> DevTools:
            devtools = await super().new_cdp_session(_page)
            self.url = "https://evil.test/"
            return devtools

    async def go() -> None:
        vaults, page = Vaults(), Moving()
        stored(vaults)
        tabs = passkeys.Tabs(store=vaults.store())
        with pytest.raises(passkeys.PasskeyError, match="removed again"):
            await tabs.login(page)
        await tabs.close()
        assert page.sessions[0].detached

    asyncio.run(go())


def test_a_protocol_error_never_shows_the_key() -> None:
    async def go() -> None:
        devtools = DevTools()
        devtools.refuse_load = True
        made = await passkeys.Authenticator.attach(devtools)
        with pytest.raises(passkeys.PasskeyError) as err:
            await made.load(passkeys.Passkey.from_chrome(RAW))
        assert KEY not in str(err.value)
        assert err.value.__suppress_context__

    asyncio.run(go())


class FakeSession(server.Session):
    fake: Page

    async def page(self) -> Any:
        return self.fake


def tool(vaults: Vaults, tmp_path: Path) -> tuple[FakeSession, McpServer]:
    session = FakeSession(output_dir=tmp_path, keys=passkeys.Tabs(store=vaults.store()))
    session.fake = Page()
    return session, server.build(session)


def call(mcp: McpServer, name: str) -> str:
    out = asyncio.run(mcp.call_tool(name, {}))
    blocks = out[0] if isinstance(out, tuple) else out
    return blocks[0].text  # type: ignore[union-attr]


def test_the_tools_answer_with_refusals_not_errors(tmp_path: Path) -> None:
    vaults = Vaults()
    _session, mcp = tool(vaults, tmp_path)
    assert call(mcp, "browser_passkey_login").startswith("refused: no passkey")
    vaults.refuse = "Permission: (101)"
    assert call(mcp, "browser_passkey_register") == "refused: 1Password: Permission: (101)"


def test_the_tools_refuse_your_own_browser(tmp_path: Path) -> None:
    vaults = Vaults()
    stored(vaults)
    session, mcp = tool(vaults, tmp_path)
    session.own = "chrome"
    for name in ("register", "save", "login"):
        assert call(mcp, f"browser_passkey_{name}").startswith("refused: this is your own Chrome")
    assert session.fake.sessions == []
    assert vaults.read == []


def test_only_the_machine_wide_config_chooses_the_vault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "config.toml"
    monkeypatch.setattr(config, "_global_path", lambda: path)
    assert config.browser_passkey_vault() == ""
    path.write_text('[browser.passkey]\nvault = "agents"\n')
    assert config.browser_passkey_vault() == "agents"

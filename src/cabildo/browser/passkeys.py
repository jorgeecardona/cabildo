"""Passkeys of the agent browser: made and used by Chrome, kept in 1Password.

Chrome's virtual authenticator (DevTools ``WebAuthn``) holds a software passkey in one tab.
Chrome checks the site as for any passkey: a page cannot sign for another site, and page script
cannot read the private key. Playwright's ``context.credentials`` is not used: its page script
signs for whatever origin the page claims.

Each passkey is one Secure Note in one vault, tagged ``cabildo-passkey``, with the page's origin
as its website URL. The note holds the private key in a concealed field and the rest as JSON.
These passkeys are cabildo's own. 1Password gives no tool access to the passkeys you saved in it.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Protocol

from cabildo import onepassword
from cabildo.browser import credentials
from cabildo.onepassword import Item, Secret, Vault

TAG = "cabildo-passkey"
_KEY_FIELD = "private key"
_DATA_FIELD = "credential"
_PROBE_TITLE = "cabildo write test (safe to delete)"
_LOCAL = ("http", "localhost")
_AUTHENTICATOR = {
    "protocol": "ctap2",
    "transport": "internal",
    "hasResidentKey": True,
    "hasUserVerification": True,
    "isUserVerified": True,
    "automaticPresenceSimulation": True,
}


class PasskeyError(RuntimeError):
    """A passkey cannot be made, stored or loaded. The message holds no secret."""


@dataclass(frozen=True)
class Passkey:
    """One passkey as Chrome gives it. ``credential_id`` and ``user_handle`` are base64."""

    credential_id: str
    rp_id: str
    user_handle: str
    user_name: str
    private_key: Secret
    sign_count: int
    resident: bool
    backup_eligible: bool
    backup_state: bool

    @classmethod
    def from_chrome(cls, raw: Mapping[str, Any]) -> Passkey:
        """The ``Passkey`` of a DevTools ``WebAuthn.Credential``."""
        return cls(
            credential_id=raw["credentialId"],
            rp_id=raw.get("rpId", ""),
            user_handle=raw.get("userHandle", ""),
            user_name=raw.get("userName", ""),
            private_key=Secret(raw["privateKey"]),
            sign_count=int(raw.get("signCount", 0)),
            resident=bool(raw.get("isResidentCredential")),
            backup_eligible=bool(raw.get("backupEligibility")),
            backup_state=bool(raw.get("backupState")),
        )

    def to_chrome(self, sign_count: int) -> dict[str, Any]:
        """The DevTools ``WebAuthn.Credential`` that loads this passkey."""
        raw: dict[str, Any] = {
            "credentialId": self.credential_id,
            "isResidentCredential": self.resident,
            "rpId": self.rp_id,
            "privateKey": self.private_key.reveal(),
            "signCount": sign_count,
            "backupEligibility": self.backup_eligible,
            "backupState": self.backup_state,
        }
        if self.user_handle:
            raw["userHandle"] = self.user_handle
        if self.user_name:
            raw["userName"] = raw["userDisplayName"] = self.user_name
        return raw


def next_sign_count(stored: int, now: float | None = None) -> int:
    """A signature counter above every earlier one, with nothing written back.

    A site may refuse a counter that goes down. The time in seconds only goes up.
    """
    return max(stored, int(time.time() if now is None else now))


def allowed_origin(url: str) -> credentials.Origin:
    """The origin of ``url`` when a passkey may be used there: ``https``, or ``localhost``.

    Raises:
        PasskeyError: for any other page.
    """
    here = credentials.origin_of(url)
    if here is None or not (here.scheme == "https" or (here.scheme, here.host) == _LOCAL):
        msg = "passkeys need an https page (or http://localhost)"
        raise PasskeyError(msg)
    return here


def template(passkey: Passkey, origin: credentials.Origin) -> dict[str, object]:
    """The 1Password item that stores ``passkey``."""
    who = f" ({passkey.user_name})" if passkey.user_name else ""
    data = {
        "credential_id": passkey.credential_id,
        "rp_id": passkey.rp_id,
        "user_handle": passkey.user_handle,
        "user_name": passkey.user_name,
        "sign_count": passkey.sign_count,
        "resident": passkey.resident,
        "backup_eligible": passkey.backup_eligible,
        "backup_state": passkey.backup_state,
    }
    return {
        "title": f"cabildo passkey: {origin.host}{who}",
        "category": "SECURE_NOTE",
        "tags": [TAG],
        "urls": [{"href": str(origin)}],
        "fields": [
            {"id": "key", "label": _KEY_FIELD, "type": "CONCEALED",
             "value": passkey.private_key.reveal()},
            {"id": "data", "label": _DATA_FIELD, "type": "STRING", "value": json.dumps(data)},
        ],
    }  # fmt: skip


def from_fields(found: Mapping[str, Secret]) -> Passkey:
    """The ``Passkey`` stored in the fields of an item.

    Raises:
        PasskeyError: when a field is missing or unreadable.
    """
    try:
        data = json.loads(found[_DATA_FIELD].reveal())
        return Passkey(private_key=found[_KEY_FIELD], **data)
    except (KeyError, TypeError, ValueError):
        msg = "the 1Password item is not a cabildo passkey"
        raise PasskeyError(msg) from None


@dataclass(frozen=True)
class Store:
    """The passkeys in one vault.

    ``vault`` is a vault name or id; empty means the only vault ``op`` can read.
    """

    vault: str = ""
    list_vaults: Callable[[], list[Vault]] = onepassword.list_vaults
    list_tagged: Callable[[str, str], list[Item]] = onepassword.list_tagged
    fields: Callable[[str, str], dict[str, Secret]] = onepassword.fields
    create_item: Callable[..., str] = onepassword.create_item
    delete_item: Callable[[str, str], None] = onepassword.delete_item

    def vault_id(self) -> str:
        """The id of the vault that holds the passkeys.

        Raises:
            PasskeyError: when no vault matches, or several could be meant.
            OpError: when ``op`` fails.
        """
        seen = self.list_vaults()
        if self.vault:
            seen = [v for v in seen if self.vault in (v.id, v.name)]
        if len(seen) == 1:
            return seen[0].id
        names = ", ".join(v.name for v in seen) or "none"
        msg = (
            f"cannot choose the passkey vault (found: {names}). "
            "Set [browser.passkey] vault in ~/.cabildo/config.toml"
        )
        raise PasskeyError(msg)

    def check_write(self) -> None:
        """Create and delete a test item, so a site gets no passkey that cannot be stored.

        Raises:
            PasskeyError: as for ``vault_id``.
            OpError: when the item cannot be created or deleted.
        """
        vault = self.vault_id()
        item = self.create_item(vault, {"title": _PROBE_TITLE, "category": "SECURE_NOTE"})
        self.delete_item(vault, item)

    def add(self, passkey: Passkey, origin: credentials.Origin) -> str:
        """Store ``passkey`` and return the item's title.

        Raises:
            PasskeyError: as for ``vault_id``.
            OpError: when the item cannot be created.
        """
        item = template(passkey, origin)
        self.create_item(self.vault_id(), item, hide=(passkey.private_key.reveal(),))
        return str(item["title"])

    def find(self, url: str, title: str | None = None) -> tuple[str, Passkey]:
        """The title and passkey of the one item whose website is the origin of ``url``.

        Only that item's fields are read.

        Raises:
            PasskeyError: when none matches, or several do and ``title`` does not pick one.
            OpError: when ``op`` fails.
        """
        here = allowed_origin(url)
        vault = self.vault_id()
        found = [
            i
            for i in self.list_tagged(vault, TAG)
            if any(credentials.origin_of(u) == here for u in i.urls)
        ]
        if title:
            found = [i for i in found if i.title.casefold() == title.casefold()]
        if not found:
            what = f"called {title!r} " if title else ""
            msg = f"no passkey {what}is stored for {here}"
            raise PasskeyError(msg)
        if len(found) > 1:
            names = "; ".join(sorted(i.title for i in found))
            msg = f"several passkeys are stored for {here}: {names}. Give site=<title>"
            raise PasskeyError(msg)
        return found[0].title, from_fields(self.fields(vault, found[0].id))


class DevTools(Protocol):
    """The part of Playwright's ``CDPSession`` that is used."""

    async def send(self, method: str, params: dict[str, Any] | None = None) -> Any: ...

    def on(self, event: str, f: Callable[[Any], None]) -> Any: ...

    async def detach(self) -> None: ...


@dataclass(frozen=True)
class Authenticator:
    """Chrome's virtual authenticator on one tab. It lasts until ``detach``."""

    devtools: DevTools
    id: str

    @classmethod
    async def attach(
        cls, devtools: DevTools, on_added: Callable[[Passkey], None] | None = None
    ) -> Authenticator:
        """Add the authenticator. ``on_added`` is called when the site makes a passkey."""
        if on_added is not None:
            devtools.on(
                "WebAuthn.credentialAdded",
                lambda event: on_added(Passkey.from_chrome(event["credential"])),
            )
        await devtools.send("WebAuthn.enable")
        added = await devtools.send("WebAuthn.addVirtualAuthenticator", {"options": _AUTHENTICATOR})
        return cls(devtools, added["authenticatorId"])

    async def load(self, passkey: Passkey) -> None:
        """Put a stored passkey in the authenticator."""
        credential = passkey.to_chrome(next_sign_count(passkey.sign_count))
        try:
            await self.devtools.send(
                "WebAuthn.addCredential", {"authenticatorId": self.id, "credential": credential}
            )
        except Exception:  # its message may repeat the parameters, which hold the key
            msg = "Chrome refused the stored passkey"
            raise PasskeyError(msg) from None

    async def passkeys(self) -> Sequence[Passkey]:
        """The passkeys it holds."""
        found = await self.devtools.send("WebAuthn.getCredentials", {"authenticatorId": self.id})
        return [Passkey.from_chrome(raw) for raw in found["credentials"]]

    async def detach(self) -> None:
        """Remove the authenticator and its passkeys from the tab."""
        await self.devtools.send(
            "WebAuthn.removeVirtualAuthenticator", {"authenticatorId": self.id}
        )
        await self.devtools.send("WebAuthn.disable")
        await self.devtools.detach()


class Tab(Protocol):
    """The part of Playwright's ``Page`` that is used. It must be hashable."""

    @property
    def url(self) -> str: ...

    @property
    def context(self) -> Any: ...


@dataclass(frozen=True)
class _Attached:
    authenticator: Authenticator
    origin: credentials.Origin
    registering: bool


@dataclass(frozen=True)
class _Unstored:
    passkey: Passkey
    origin: credentials.Origin


@dataclass
class Tabs:
    """The authenticators of one browser, at most one per tab.

    An authenticator stays only while its tab is on the origin it was added for. A new passkey is
    stored as soon as Chrome reports it. A passkey that could not be stored is kept in memory and
    tried again by ``save`` and ``close``.
    """

    store: Store = field(default_factory=Store)
    _open: dict[Tab, _Attached] = field(default_factory=dict)
    _unstored: dict[str, _Unstored] = field(default_factory=dict)  # by credential id
    _known: set[str] = field(default_factory=set)  # stored or loaded: never stored again
    _stored: list[str] = field(default_factory=list)  # titles not yet told to the agent
    _problem: str = ""
    _writing: asyncio.Lock = field(default_factory=asyncio.Lock)
    _tasks: set[asyncio.Task[None]] = field(default_factory=set)

    async def register(self, page: Tab) -> str:
        """Get ``page`` ready to create a passkey. The write access is tested first.

        Raises:
            PasskeyError: when the page cannot use passkeys or no vault can be chosen.
            OpError: when the vault cannot be written.
        """
        origin = allowed_origin(page.url)
        await asyncio.to_thread(self.store.check_write)
        await self._attach(page, origin, registering=True)
        return (
            f"ready for a new passkey on {origin}. Use the site's button that adds a passkey, "
            "then call browser_passkey_save."
        )

    async def login(self, page: Tab, title: str | None = None) -> str:
        """Load the stored passkey of the page's origin into ``page``.

        Raises:
            PasskeyError: when no single passkey matches the page.
            OpError: when 1Password cannot be read.
        """
        found, passkey = await asyncio.to_thread(self.store.find, page.url, title)
        # op can wait on a human, so the page may have moved by now: check it again.
        origin = allowed_origin(page.url)
        attached = await self._attach(page, origin, registering=False)
        self._known.add(passkey.credential_id)
        await attached.authenticator.load(passkey)
        if credentials.origin_of(page.url) != origin:  # it moved before it was watched
            self.navigated(page, page.url)
            msg = f"the page left {origin} while the passkey was loaded; it was removed again"
            raise PasskeyError(msg)
        return f"loaded {found}. Use the site's button that signs in with a passkey."

    async def save(self) -> str:
        """Store any new passkey not stored yet, and say what happened since the last call."""
        for attached in list(self._open.values()):
            await self._collect(attached)
        await self._flush()
        told, self._stored = self._stored, []
        parts = [f"stored in 1Password: {', '.join(told)}"] if told else []
        if self._unstored:
            parts.append(
                f"refused: {len(self._unstored)} new passkey(s) not stored: {self._problem}. "
                "Fix it and call browser_passkey_save again before you close the browser."
            )
        return ". ".join(parts) or "no new passkey since the last call"

    def navigated(self, page: Tab, url: str) -> None:
        """Remove the authenticator of ``page`` when its top frame leaves the origin."""
        attached = self._open.get(page)
        if attached is not None and credentials.origin_of(url) != attached.origin:
            del self._open[page]
            self._spawn(self._remove(attached))

    async def close(self) -> str:
        """Remove every authenticator. Returns a warning when a new passkey is lost, else ""."""
        while self._open:
            await self._remove(self._open.popitem()[1])
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._flush()
        lost = list(self._unstored.values())
        self._unstored.clear()
        if not lost:
            return ""
        where = ", ".join(sorted({str(u.origin) for u in lost}))
        return (
            f"warning: {len(lost)} new passkey(s) for {where} could not be stored and are lost "
            f"({self._problem}). Ask the human to delete them on the site."
        )

    async def _attach(
        self, page: Tab, origin: credentials.Origin, *, registering: bool
    ) -> _Attached:
        old = self._open.pop(page, None)
        if old is not None:
            await self._remove(old)

        def added(passkey: Passkey) -> None:
            if registering and passkey.credential_id not in self._known:
                self._unstored[passkey.credential_id] = _Unstored(passkey, origin)
                self._spawn(self._flush())

        devtools = await page.context.new_cdp_session(page)
        authenticator = await Authenticator.attach(devtools, added)
        attached = self._open[page] = _Attached(authenticator, origin, registering)
        return attached

    async def _collect(self, attached: _Attached) -> None:
        """Queue the new passkeys of a tab that registers, in case an event was missed."""
        if not attached.registering:
            return
        with suppress(Exception):  # the tab may be closed; its events were queued already
            for passkey in await attached.authenticator.passkeys():
                if passkey.credential_id not in self._known:
                    self._unstored[passkey.credential_id] = _Unstored(passkey, attached.origin)

    async def _remove(self, attached: _Attached) -> None:
        await self._collect(attached)
        with suppress(Exception):  # the tab may be closed, which removes it too
            await attached.authenticator.detach()
        await self._flush()

    async def _flush(self) -> None:
        async with self._writing:
            for key, item in list(self._unstored.items()):
                try:
                    title = await asyncio.to_thread(self.store.add, item.passkey, item.origin)
                except (PasskeyError, onepassword.OpError) as exc:
                    self._problem = str(exc)
                    return
                del self._unstored[key]
                self._known.add(key)
                self._stored.append(title)

    def _spawn(self, work: Any) -> None:
        task = asyncio.get_running_loop().create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

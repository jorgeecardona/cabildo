"""``export --with-keys`` must not copy the LAN identity: two laptops with one node id and one
key cannot pair or sync. The new laptop makes its own identity, and connects again.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from cabildo import move, pair
from tests.test_move import Machine, _export, _import, _members, _write, old  # noqa: F401


def _lan_files(machine: Machine) -> None:
    lan = machine.home / ".cabildo" / "lan"
    _write(lan / "node.key", "PRIVATE KEY")
    _write(lan / "node.crt", "CERT")
    _write(lan / "node.json", '{"node": "old-node"}')
    _write(lan / "peers.json", "[]")
    _write(machine.home / ".cabildo" / "lan.json", '{"node": "old-node"}')


@pytest.mark.parametrize("with_keys", [False, True])
def test_export_never_copies_the_lan_identity(old: Machine, with_keys: bool) -> None:  # noqa: F811
    _lan_files(old)
    members = _members(_export(old, with_keys=with_keys))
    assert not [name for name in members if name.startswith(("cabildo/lan/", "cabildo/lan.json"))]
    assert b"PRIVATE KEY" not in b"".join(members.values())


def test_the_export_says_the_lan_identity_stays_behind(old: Machine) -> None:  # noqa: F811
    _lan_files(old)
    out = move.export(old.setup, io.BytesIO(), with_keys=True)
    assert any("LAN identity of this laptop stays here" in n for n in out.notes)


def test_import_skips_the_lan_identity_of_an_older_export(
    old: Machine,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An archive made before this rule still holds ``node.key``: import must not write it."""
    real = move._setup_entries

    def with_identity(setup, with_keys, tmp, notes):
        entries, transcripts, without = real(setup, with_keys, tmp, notes)
        entries += [
            move.Entry("cabildo/lan/node.key", data=b"PRIVATE KEY"),
            move.Entry("cabildo/lan/node.json", data=b'{"node": "old-node"}'),
            move.Entry("cabildo/lan.json", data=b'{"node": "old-node"}'),
        ]
        return entries, transcripts, without

    monkeypatch.setattr(move, "_setup_entries", with_identity)
    data = _export(old, with_keys=True)
    assert "cabildo/lan/node.key" in _members(data)  # the archive does hold it

    new = Machine((tmp_path / "new").resolve())
    new.home.mkdir()
    done = _import(data, new)
    lan = new.home / ".cabildo" / "lan"
    assert not (lan / "node.key").exists() and not (lan / "node.json").exists()
    assert not (new.home / ".cabildo" / "lan.json").exists()
    assert any("LAN identity of the old laptop" in n for n in done.notes)

    # the new laptop makes its own identity on first use
    monkeypatch.setenv("CABILDO_HOME", str(new.home / ".cabildo"))
    mine = pair.load_identity()
    if mine is None:
        pytest.skip("needs openssl")
    assert mine.node != "old-node" and (lan / "node.key").read_text() != "PRIVATE KEY"

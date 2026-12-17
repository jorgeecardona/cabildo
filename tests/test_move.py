"""``cabildo export`` / ``cabildo import`` (MOVE-1 to MOVE-5)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from cabildo import cli, move, store
from cabildo.workspace.sessions import encode_cwd

TOKEN = "glpat-SECRET-1234567890"  # noqa: S105


@dataclass(frozen=True)
class Machine:
    """A setup laid out like a home folder, with two project folders in it."""

    home: Path

    @property
    def math(self) -> Path:
        return self.home / "stuff" / "math"

    @property
    def other(self) -> Path:
        return self.home / "stuff" / "other"

    @property
    def setup(self) -> move.Setup:
        return move.Setup.at(self.home)

    def transcripts(self, folder: Path) -> Path:
        return self.home / ".claude" / "projects" / encode_cwd(str(folder))


def _line(cwd: Path, text: str) -> str:
    return json.dumps(
        {"type": "user", "cwd": str(cwd), "message": {"content": text}}, separators=(",", ":")
    )


def _bus(home: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CABILDO_HOME", str(home / ".cabildo"))
    return store.connect()


def _session(conn, sid: str, cwd: Path) -> None:
    conn.execute(
        "INSERT INTO sessions(session_id, handle, cwd, status, claude_pid, created_at, "
        "last_seen_at) VALUES (?,?,?,'active',4242,1,1)",
        (sid, f"h-{sid}", str(cwd)),
    )
    conn.execute(
        "INSERT INTO messages(created_at, from_session, topic, body, guid) VALUES (1,?,?,?,?)",
        (sid, "general", f"hello from {sid}", f"guid-{sid}"),
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    m = Machine((tmp_path / "old").resolve())
    conn = _bus(m.home, monkeypatch)
    for sid, folder in (("s-math", m.math), ("s-other", m.other)):
        folder.mkdir(parents=True)
        _write(m.transcripts(folder) / f"{sid}.jsonl", _line(folder, f"work in {sid}") + "\n")
        _session(conn, sid, folder)
    conn.execute(
        "INSERT INTO intents(created_at, from_session, action, params, status) "
        "VALUES (1,'s-math','push','{}','pending')"
    )
    conn.commit()
    conn.close()
    _write(m.transcripts(m.math) / "memory" / "MEMORY.md", "- math memory\n")
    _write(
        m.home / ".claude" / "history.jsonl",
        "".join(
            json.dumps({"display": d, "timestamp": i, "project": str(p), "sessionId": s}) + "\n"
            for i, (d, p, s) in enumerate((("add", m.math, "s-math"), ("sing", m.other, "s-other")))
        ),
    )
    _write(
        m.home / ".local" / "share" / "workspace" / "meta.json",
        json.dumps({"s-math": {"label": "Bessel"}, "s-other": {"label": "Songs"}}),
    )
    _write(
        m.home / ".cabildo" / "config.toml",
        f'[project.math.remote]\ntoken = "{TOKEN}"\n'
        '[browser.login.pypi]\npassword = "op://vault/pypi/password"\n',
    )
    _write(m.home / ".cabildo" / "cloud.json", json.dumps({"token": TOKEN, "base": "b"}))
    _write(m.home / ".config" / "cabildo" / "env", f"CABILDO_TOKEN={TOKEN}\n")
    _write(m.home / ".cabildo" / "gate-worktrees" / "x" / "big", "not exported")
    _write(m.home / ".cabildo" / "chrome" / "profile", "not exported")
    return m


def _export(machine: Machine, **kwargs) -> bytes:
    out = io.BytesIO()
    move.export(machine.setup, out, **kwargs)
    return out.getvalue()


def _import(data: bytes, machine: Machine, **kwargs) -> move.Imported:
    with move.reading(io.BytesIO(data)) as stream:
        return move.receive(stream, machine.setup, **kwargs)


def _members(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return {
            m.name: fh.read() for m in tar if m.isreg() and (fh := tar.extractfile(m)) is not None
        }


def _rows(home: Path, sql: str) -> list[tuple]:
    import sqlite3

    conn = sqlite3.connect(home / ".cabildo" / "chat.db")
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_a_setup_arrives_whole_under_the_new_home(old: Machine, tmp_path: Path) -> None:
    new = Machine((tmp_path / "new").resolve())
    _import(_export(old), new)

    transcript = new.transcripts(new.math) / "s-math.jsonl"
    assert json.loads(transcript.read_text())["cwd"] == str(new.math)
    assert (new.transcripts(new.math) / "memory" / "MEMORY.md").read_text() == "- math memory\n"
    assert _rows(new.home, "SELECT cwd, status, claude_pid FROM sessions ORDER BY session_id") == [
        (str(new.math), "ended", None),
        (str(new.other), "ended", None),
    ]
    assert _rows(new.home, "SELECT count(*) FROM messages") == [(2,)]
    history = (new.home / ".claude" / "history.jsonl").read_text().splitlines()
    assert [json.loads(h)["project"] for h in history] == [str(new.math), str(new.other)]
    meta = json.loads((new.home / ".local" / "share" / "workspace" / "meta.json").read_text())
    assert meta["s-math"]["label"] == "Bessel"
    assert not (new.home / ".cabildo" / "gate-worktrees").exists()
    assert not (new.home / ".cabildo" / "chrome").exists()


def test_a_queued_action_of_the_old_machine_does_not_run(old: Machine, tmp_path: Path) -> None:
    new = Machine((tmp_path / "new").resolve())
    _import(_export(old), new)

    assert _rows(new.home, "SELECT status FROM intents") == [("expired",)]


def test_import_changes_nothing_that_is_there(old: Machine, tmp_path: Path, monkeypatch) -> None:
    new = Machine((tmp_path / "new").resolve())
    data = _export(old)
    _import(data, new)
    memory = _write(new.transcripts(new.math) / "memory" / "MEMORY.md", "- newer\n")
    config = _write(new.home / ".cabildo" / "config.toml", "[health]\npresence = true\n")
    conn = _bus(new.home, monkeypatch)
    conn.execute("UPDATE sessions SET handle='mine' WHERE session_id='s-math'")
    conn.commit()
    conn.close()

    done = _import(data, new)

    assert memory.read_text() == "- newer\n"
    assert config.read_text() == "[health]\npresence = true\n"
    assert set(done.kept) == {str(memory), str(config)}
    assert _rows(new.home, "SELECT handle FROM sessions WHERE session_id='s-math'") == [("mine",)]
    assert _rows(new.home, "SELECT count(*) FROM messages") == [(2,)]
    assert _rows(new.home, "SELECT count(*) FROM intents") == [(1,)]


def test_an_existing_bus_gets_the_rows_it_does_not_have(
    old: Machine, tmp_path: Path, monkeypatch
) -> None:
    new = Machine((tmp_path / "new").resolve())
    conn = _bus(new.home, monkeypatch)
    _session(conn, "s-new", new.math)  # takes message id 1, as one of the old ones does
    conn.commit()
    conn.close()

    _import(_export(old), new)

    bodies = _rows(new.home, "SELECT body FROM messages ORDER BY id")
    assert bodies == [("hello from s-new",), ("hello from s-math",), ("hello from s-other",)]


def test_force_replaces_what_differs(old: Machine, tmp_path: Path) -> None:
    new = Machine((tmp_path / "new").resolve())
    memory = _write(new.transcripts(new.math) / "memory" / "MEMORY.md", "- newer\n")

    done = _import(_export(old), new, force=True)

    assert memory.read_text() == "- math memory\n"
    assert done.replaced == 1


def test_force_keeps_a_config_whose_keys_were_taken_out(old: Machine, tmp_path: Path) -> None:
    new = Machine((tmp_path / "new").resolve())
    mine = _write(new.home / ".cabildo" / "cloud.json", json.dumps({"token": "keep-me"}))

    _import(_export(old), new, force=True)

    assert json.loads(mine.read_text()) == {"token": "keep-me"}


def test_export_holds_no_keys(old: Machine) -> None:
    members = _members(_export(old))

    for name, content in members.items():
        assert TOKEN.encode() not in content, name
    assert "config/cabildo/env" not in members
    assert b"op://vault/pypi/password" in members["cabildo/config.toml"]
    assert json.loads(members["cabildo/cloud.json"]) == {"base": "b"}


def test_with_keys_includes_them(old: Machine) -> None:
    members = _members(_export(old, with_keys=True))

    assert TOKEN.encode() in members["config/cabildo/env"]
    assert TOKEN.encode() in members["cabildo/config.toml"]
    assert TOKEN.encode() in members["cabildo/cloud.json"]


def test_export_pipes_into_import(old: Machine, tmp_path: Path) -> None:
    (tmp_path / "new").mkdir()
    env = {k: v for k, v in os.environ.items() if k != "CABILDO_HOME"}
    cabildo = [sys.executable, "-m", "cabildo.cli"]

    with subprocess.Popen(
        [*cabildo, f"--chdir={old.home}", "export"], stdout=subprocess.PIPE, env=env
    ) as export:
        done = subprocess.run(
            [*cabildo, f"--chdir={tmp_path / 'new'}", "import"],
            stdin=export.stdout,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    assert (export.returncode, done.returncode) == (0, 0), done.stderr
    new = Machine((tmp_path / "new").resolve())
    assert (new.transcripts(new.math) / "s-math.jsonl").exists()


def test_one_folder_goes_into_the_folder_that_is_there(
    old: Machine, tmp_path: Path, monkeypatch
) -> None:
    # a folder below math that no longer exists, known only by its memory
    gone = old.math / "02-bessel"
    _write(old.transcripts(gone) / "memory" / "radiant.md", "- radiant\n")
    data = _export(old, folder=old.math)
    assert not any("s-other" in name for name in _members(data))
    assert b"hello from s-other" not in _members(data)["cabildo/chat.db"]

    new = Machine((tmp_path / "laptop").resolve())
    conn = _bus(new.home, monkeypatch)
    _session(conn, "s-new", new.home)
    conn.commit()
    conn.close()
    there = new.home / "documents" / "math"
    there.mkdir(parents=True)

    _import(data, new, folder=there)

    assert json.loads((new.transcripts(there) / "s-math.jsonl").read_text())["cwd"] == str(there)
    assert (new.transcripts(there / "02-bessel") / "memory" / "radiant.md").exists()
    assert _rows(new.home, "SELECT session_id FROM sessions ORDER BY 1") == [
        ("s-math",),
        ("s-new",),
    ]
    history = (new.home / ".claude" / "history.jsonl").read_text().splitlines()
    assert [(h["display"], h["project"]) for h in map(json.loads, history)] == [("add", str(there))]


def test_chdir_on_a_project_folder_exports_that_folder(
    old: Machine, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("CABILDO_HOME", str(old.home / ".cabildo"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(old.home / ".claude"))
    out = tmp_path / "math.tar.gz"

    assert cli.main([f"--chdir={old.math}", "export", "--file", str(out)]) == 0

    manifest = json.loads(_members(out.read_bytes())["manifest.json"])
    assert (manifest["kind"], manifest["folder"]) == ("folder", str(old.math))
    assert out.stat().st_mode & 0o077 == 0


def test_a_cut_short_export_is_refused(old: Machine, tmp_path: Path) -> None:
    data = _export(old)

    with pytest.raises(move.MoveError, match="export again"):
        _import(data[: len(data) // 2], Machine(tmp_path / "new"))


def test_a_member_cannot_leave_the_setup(tmp_path: Path) -> None:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, content in (
            (
                "manifest.json",
                json.dumps(
                    {"format": 1, "kind": "setup", "home": "/h", "with_keys": False}
                ).encode(),
            ),
            ("claude/../../escaped", b"x"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))

    with pytest.raises(move.MoveError, match="must not"):
        _import(out.getvalue(), Machine(tmp_path / "new"))
    assert not (tmp_path / "escaped").exists()

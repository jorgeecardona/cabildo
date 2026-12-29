"""The GNOME Shell extension in ``packages/gnome``. Its JavaScript runs here with ``gjs``."""

import json
import os
import shutil
import subprocess
import sys
import zipfile
from dataclasses import asdict, fields
from pathlib import Path

import pytest

from cabildo.workspace import agents, panel

ROOT = Path(__file__).parent.parent / "packages" / "gnome"
needs_gjs = pytest.mark.skipif(shutil.which("gjs") is None, reason="gjs is not installed")


def _gjs(env: dict[str, str], *args: str) -> object:
    done = subprocess.run(
        ["gjs", "-m", str(ROOT / "test" / "check.js"), *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(done.stdout)


def _item(directory: str, mark: agents.State, agent: str) -> panel.Item:
    return panel.Item(id=agent, title=f"title of {agent}", dir=directory, mark=mark, agent=agent)


@needs_gjs
def test_menu_groups_running_agents_of_every_project(tmp_path: Path) -> None:
    frame = panel.Frame(
        scope="all",
        folder="~",
        items=(
            _item("~/b", "idle", "idle-one"),
            _item("~/b/.claude/worktrees/agent-1", "working", "worker"),
            _item("~/a", "waiting", "asker"),
            _item("~/c", "ended", "ended"),
        ),
    )
    path = tmp_path / "frame.json"
    path.write_text(json.dumps(asdict(frame)))

    found = _gjs({}, "groups", str(path))

    assert isinstance(found, list)
    assert [(g["project"], [a["name"] for a in g["agents"]]) for g in found] == [
        ("~/a", ["asker"]),
        ("~/b", ["worker", "idle-one"]),
    ]


def test_menu_reads_fields_that_the_panel_sends() -> None:
    names = {f.name for f in fields(panel.Item)}
    assert {"mark", "dir", "agent", "title", "roles"} <= names
    assert "reading" in {f.name for f in fields(panel.Frame)}


@needs_gjs
def test_cabildo_is_found_without_it_on_path(tmp_path: Path) -> None:
    (tmp_path / "daemon.json").write_text(json.dumps({"exe": sys.executable}))

    argv = _gjs({"CABILDO_HOME": str(tmp_path)}, "argv")

    assert isinstance(argv, list)
    assert argv[:5] == [sys.executable, "-P", "-m", "cabildo.cli", "panel"]
    assert argv[-2:] == ["--scope", "all"]


@needs_gjs
def test_feed_reads_a_frame_from_the_process(tmp_path: Path) -> None:
    fake = tmp_path / "panel"
    fake.write_text('#!/bin/sh\necho "not json"\necho \'{"type":"frame","items":[]}\'\ncat\n')
    fake.chmod(0o755)

    assert _gjs({}, "feed", str(fake)) == {"type": "frame", "items": []}


@pytest.mark.skipif(shutil.which("gnome-extensions") is None, reason="needs gnome-extensions")
def test_extension_packs_for_the_extensions_site(tmp_path: Path) -> None:
    sources = ("feed.js", "model.js", "icons", "LICENSE")
    subprocess.run(
        [
            "gnome-extensions",
            "pack",
            *(f"--extra-source={s}" for s in sources),
            f"--out-dir={tmp_path}",
            str(ROOT),
        ],
        check=True,
        timeout=60,
    )

    meta = json.loads((ROOT / "metadata.json").read_text())
    with zipfile.ZipFile(tmp_path / f"{meta['uuid']}.shell-extension.zip") as z:
        packed = set(z.namelist())
    assert {"extension.js", "feed.js", "model.js", "metadata.json", "stylesheet.css"} <= packed
    assert {"icons/cabildo-symbolic.svg", "LICENSE"} <= packed
    assert not any(name.startswith("test/") for name in packed)
    assert meta["shell-version"] == ["48", "51"]
    assert meta["url"]
    assert not {"version", "session-modes"} & meta.keys()
    assert "force_exit()" in (ROOT / "feed.js").read_text()

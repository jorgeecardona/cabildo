"""Paths that change when an export is imported somewhere else.

Claude Code keeps the transcripts of a folder under ``projects/<name>``, where the name is the
folder's real path with every non-alphanumeric character as ``-``. Importing into another path
therefore renames that directory and the ``cwd`` in its transcript lines.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from .workspace.sessions import encode_cwd


def under(path: str, root: str) -> bool:
    """True when ``path`` is ``root`` or below it."""
    return path == root or path.startswith(root.rstrip("/") + "/")


@dataclass(frozen=True)
class Move:
    """One folder that has another path on the machine importing."""

    old: str
    new: str


@dataclass(frozen=True)
class Remap:
    """The moved folders of one import. Empty when every path stays."""

    moves: tuple[Move, ...] = ()

    @classmethod
    def of(cls, *pairs: tuple[str, str]) -> Remap:
        """The moves of ``pairs`` (old, new), without those that change nothing."""
        return cls(tuple(dict.fromkeys(Move(a, b) for a, b in pairs if a and a != b)))

    def path(self, value: str) -> str:
        """``value`` with its moved folder replaced; unchanged when it is under none."""
        for m in self.moves:
            if under(value, m.old):
                return m.new + value[len(m.old) :]
        return value

    def folder_name(self, name: str, cwd: str | None) -> str:
        """The transcript directory name of ``name`` after the move.

        ``cwd`` is the folder the name was made from, when a transcript says it. Without it the
        start of the name is replaced, which is all a name allows.
        """
        if cwd is not None:
            new = self.path(cwd)
            return name if new == cwd else encode_cwd(new)
        for m in self.moves:
            old = encode_cwd(m.old)
            if name == old or name.startswith(old + "-"):
                return encode_cwd(m.new) + name[len(old) :]
        return name

    def transcript_line(self, line: bytes) -> bytes:
        """A transcript line with the moved folder in its ``cwd``. Other text is history."""
        for m in self.moves:
            old = json.dumps(m.old, ensure_ascii=False)[1:-1].encode()
            new = json.dumps(m.new, ensure_ascii=False)[1:-1].encode()
            for end in (b'"', b"/"):
                line = line.replace(b'"cwd":"' + old + end, b'"cwd":"' + new + end)
        return line

"""``cabildo export`` and ``cabildo import``: move a setup to another machine as one stream.

The stream is a gzipped tar: a manifest, the files, and an end mark. A file's name starts with
the area it belongs to (``cabildo``, ``claude``, ``config``, ``data``), so the importing machine
puts it in its own directory of that area. An export holds either a whole setup or the
conversations and history of one folder.

An export is an allow list: what is not named here (gate worktrees, browser profiles, the files
of your projects) is never in it.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import os
import shutil
import tarfile
import tempfile
import time
from collections.abc import Generator, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import IO, Any

from . import __version__, move_db, move_secrets, names_file, store
from .move_paths import Remap, under
from .workspace import sessions as ws
from .workspace import xdgdirs

FORMAT = 1
AREAS = ("cabildo", "claude", "config", "data")
MANIFEST = "manifest.json"
END = "end"

_DATABASES = ("cabildo/chat.db", "cabildo/metrics.db")
_HISTORY = "claude/history.jsonl"
_SIDECAR = "data/workspace/meta.json"
_PROJECTS = "claude/projects/"
_SKIP_SUFFIXES = (".lock", ".tmp", ".sock")


class MoveError(Exception):
    """An export or import cannot be done; the message says why."""


@dataclass(frozen=True)
class Setup:
    """Where the files of one setup are."""

    home: Path
    cabildo: Path
    claude: Path
    config: Path  # XDG config home
    data: Path  # XDG data home

    @classmethod
    def current(cls) -> Setup:
        """The setup this process uses (``CABILDO_HOME``, ``CLAUDE_CONFIG_DIR``, XDG)."""
        return cls(
            Path.home().resolve(),
            store.home(),
            ws.config_dir(),
            xdgdirs.config_home(),
            xdgdirs.data_home(),
        )

    @classmethod
    def at(cls, folder: Path) -> Setup:
        """A setup laid out like a home folder, under ``folder``."""
        folder = folder.resolve()
        return cls(
            folder,
            folder / ".cabildo",
            folder / ".claude",
            folder / ".config",
            folder / ".local" / "share",
        )

    def root(self, area: str) -> Path:
        return {
            "cabildo": self.cabildo,
            "claude": self.claude,
            "config": self.config,
            "data": self.data,
        }[area]


def is_setup_folder(folder: Path) -> bool:
    """True when ``folder`` is laid out like a home with a setup, not a project folder."""
    return (folder / ".cabildo" / "chat.db").is_file() or (folder / ".claude" / "projects").is_dir()


@dataclass(frozen=True)
class Manifest:
    """The first member of an export: what it is and where its paths came from."""

    kind: str  # "setup" or "folder"
    home: str
    with_keys: bool
    folder: str = ""  # kind "folder": its real path
    folder_given: str = ""  # and the path as typed, which may go through a symlink
    transcripts: dict[str, str] = field(default_factory=dict)  # directory name -> its cwd
    without_keys: tuple[str, ...] = ()  # members that had a key taken out
    version: str = __version__
    created_at: float = 0.0
    format: int = FORMAT


@dataclass(frozen=True)
class Entry:
    """One member to write: a file, bytes made for the export, or a link between transcripts."""

    name: str
    source: Path | None = None
    data: bytes = b""
    link: str = ""  # a symlink's target, relative to claude/projects


@dataclass(frozen=True)
class Exported:
    """What an export wrote."""

    files: int
    bytes: int
    notes: tuple[str, ...]


@dataclass
class Imported:
    """What an import did with the files of the stream."""

    added: int = 0
    same: int = 0
    replaced: int = 0
    kept: list[str] = field(default_factory=list)  # there already and different: not touched
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def _files(root: Path, name: str) -> Iterator[Entry]:
    """The files under ``root`` as members under ``name``. Links between folders are not followed."""
    if root.is_file():
        yield Entry(name, source=root)
        return
    for base, dirs, files in os.walk(root):
        dirs.sort()
        rel = Path(base).relative_to(root)
        for f in sorted(files):
            path = Path(base) / f
            if f.endswith(_SKIP_SUFFIXES) or not path.is_file():
                continue
            yield Entry(str(PurePosixPath(name) / rel.as_posix() / f), source=path)


def _transcript_files(projects: Path, directory: str) -> Iterator[Entry]:
    """One transcript directory. A link to another transcript stays a link."""
    real_projects = projects.resolve()
    for base, dirs, files in os.walk(projects / directory):
        dirs.sort()
        rel = Path(base).relative_to(projects).as_posix()
        for f in sorted([*files, *(d for d in dirs if (Path(base) / d).is_symlink())]):
            path = Path(base) / f
            name = f"{_PROJECTS}{rel}/{f}"
            if path.is_symlink():
                target = path.resolve()
                if target.is_relative_to(real_projects) and target.exists():
                    yield Entry(name, link=target.relative_to(real_projects).as_posix())
                elif target.is_file():
                    yield Entry(name, source=target)
            elif path.is_file() and not f.endswith(_SKIP_SUFFIXES):
                yield Entry(name, source=path)


def transcript_cwd(directory: Path) -> str | None:
    """The working folder a transcript directory is named after, read from its transcripts."""
    for path in sorted(directory.glob("*.jsonl")):
        try:
            with path.open("rb") as fh:
                for _, line in zip(range(500), fh, strict=False):
                    if b'"cwd"' not in line:
                        continue
                    try:
                        cwd = json.loads(line).get("cwd")
                    except (ValueError, AttributeError):
                        continue
                    if isinstance(cwd, str) and ws.encode_cwd(cwd) == directory.name:
                        return cwd
        except OSError:
            continue
    return None


def transcript_dirs(setup: Setup, roots: tuple[str, ...] = ()) -> dict[str, str]:
    """The transcript directories of ``setup`` with their ``cwd`` ("" when unknown).

    With ``roots`` (the real and the typed path of one folder) only those of the folder and the
    folders below it.
    """
    projects = setup.claude / "projects"
    found: dict[str, str] = {}
    if not projects.is_dir():
        return found
    for directory in sorted(projects.iterdir()):
        if not directory.is_dir():
            continue
        cwd = transcript_cwd(directory)
        if roots:
            inside = cwd or _cwd_from_name(directory.name, roots)
            if inside is None or not any(under(inside, r) for r in roots):
                continue
            if cwd is None and ws.encode_cwd(inside) != directory.name:
                inside = None  # the folder is gone: rename by the start of the name
            cwd = inside
        found[directory.name] = cwd or ""
    return found


def _cwd_from_name(name: str, roots: tuple[str, ...]) -> str | None:
    """The folder of a directory with no transcript (only memory), when it is inside ``roots``."""
    for root in roots:
        encoded = ws.encode_cwd(root)
        if name == encoded:
            return root
        if name.startswith(encoded + "-"):
            folders = ws.folder_dirs(name)
            if not folders:
                return root  # a folder below this one that is gone: its memory goes along
            for folder in folders:
                if under(folder, root):
                    return folder
    return None


def _history_of(path: Path, roots: tuple[str, ...]) -> bytes:
    out = []
    with path.open("rb") as fh:
        for line in fh:
            try:
                project = json.loads(line).get("project")
            except (ValueError, AttributeError):
                continue
            if isinstance(project, str) and any(under(project, r) for r in roots):
                out.append(line if line.endswith(b"\n") else line + b"\n")
    return b"".join(out)


# The LAN identity (node id, key, certificate, paired laptops) never travels: a copy would
# give two laptops one identity, and neither could pair or sync.
_LAN_NOTE = "left out {path}: the LAN identity of this laptop stays here; the new one makes its own"
_LAN_MEMBERS = (("cabildo", "lan.json"), ("cabildo", "lan"))
_LAN_SKIPPED = (
    "left out the LAN identity of the old laptop (an export made with older keys had it): this "
    "laptop made its own. Connect the laptops again: `cabildo connect HOST`"
)


def _setup_entries(
    setup: Setup, with_keys: bool, tmp: Path, notes: list[str]
) -> tuple[list[Entry], dict[str, str], list[str]]:
    entries: list[Entry] = []
    without_keys: list[str] = []

    def settings(path: Path, name: str, clean: Any) -> None:
        if not path.is_file():
            return
        if with_keys:
            entries.append(Entry(name, source=path))
            return
        text = path.read_text(encoding="utf-8", errors="replace")
        cleaned = clean(text)
        if cleaned is None:
            notes.append(f"left out {path}: its keys cannot be taken out (use --with-keys)")
            return
        if cleaned != text and name.endswith(".toml"):
            without_keys.append(name)
            notes.append(f"keys emptied in {path}")
        elif name.endswith(".json") and json.loads(cleaned) != json.loads(text):
            without_keys.append(name)
            notes.append(f"keys removed from {path}")
        entries.append(Entry(name, data=cleaned.encode()))

    home = setup.cabildo
    for name in ("chat.db", "metrics.db"):
        if (home / name).is_file():
            move_db.copy(home / name, tmp / name)
            entries.append(Entry(f"cabildo/{name}", source=tmp / name))
    settings(home / "config.toml", "cabildo/config.toml", move_secrets.toml_without_keys)
    settings(home / "cloud.json", "cabildo/cloud.json", move_secrets.json_without_keys)
    for name in ("agenda", "minutes"):
        entries += _files(home / name, f"cabildo/{name}")
    settings(
        setup.config / "workspace" / "config.toml",
        "config/workspace/config.toml",
        move_secrets.toml_without_keys,
    )
    keys = [
        (setup.config / "cabildo", "config/cabildo"),
        (home / "gitlab-token", "cabildo/gitlab-token"),
    ]
    for path in (home / "lan.json", home / "lan"):
        if path.exists():
            notes.append(_LAN_NOTE.format(path=path))
    for path, name in keys:
        if not path.exists():
            continue
        if with_keys:
            entries += _files(path, name)
        else:
            notes.append(f"left out {path}: it holds keys (use --with-keys)")

    transcripts = transcript_dirs(setup)
    for directory in transcripts:
        entries += _transcript_files(setup.claude / "projects", directory)
    if (setup.claude / "history.jsonl").is_file():
        entries.append(Entry(_HISTORY, source=setup.claude / "history.jsonl"))
    ours = setup.data / xdgdirs.APP
    if (ours / "meta.json").is_file():
        entries.append(Entry(_SIDECAR, source=ours / "meta.json"))
    entries += _files(ours / "exports", f"data/{xdgdirs.APP}/exports")
    return entries, transcripts, without_keys


def _folder_entries(
    setup: Setup, roots: tuple[str, ...], tmp: Path
) -> tuple[list[Entry], dict[str, str]]:
    transcripts = transcript_dirs(setup, roots)
    projects = setup.claude / "projects"
    entries: list[Entry] = []
    for directory in transcripts:
        entries += _transcript_files(projects, directory)
    ids = {p.stem for d in transcripts for p in (projects / d).glob("*.jsonl")}

    history = setup.claude / "history.jsonl"
    if history.is_file() and (lines := _history_of(history, roots)):
        entries.append(Entry(_HISTORY, data=lines))
    if (setup.cabildo / "chat.db").is_file():
        move_db.copy(setup.cabildo / "chat.db", tmp / "chat.db")
        move_db.keep_folder(tmp / "chat.db", roots, ids)
        entries.append(Entry("cabildo/chat.db", source=tmp / "chat.db"))
    meta = {
        key: m
        for key, m in ws.read_meta(setup.data / xdgdirs.APP / "meta.json").items()
        if key in ids or ids.intersection(m.combined_from)
    }
    if meta:
        entries.append(Entry(_SIDECAR, data=names_file.render_meta(meta).encode()))
    return entries, transcripts


class _Exactly(io.RawIOBase):
    """Read ``size`` bytes of a file that may change while it is read."""

    def __init__(self, fh: IO[bytes], size: int) -> None:
        self._fh = fh
        self._left = size

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        n = self._left if n < 0 else min(n, self._left)
        data = self._fh.read(n)
        data += b"\n" * (n - len(data))
        self._left -= n
        return data


def _add_bytes(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = int(time.time())
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


def _add(tar: tarfile.TarFile, entry: Entry) -> int:
    """Write one member. Returns its size; 0 for a file that went away meanwhile."""
    if entry.link:
        info = tarfile.TarInfo(entry.name)
        info.type = tarfile.SYMTYPE
        info.linkname = entry.link
        tar.addfile(info)
        return 0
    if entry.source is None:
        _add_bytes(tar, entry.name, entry.data)
        return len(entry.data)
    try:
        fh = entry.source.open("rb")
    except FileNotFoundError:
        return 0
    with fh:
        stat = os.fstat(fh.fileno())
        info = tarfile.TarInfo(entry.name)
        info.size = stat.st_size
        info.mtime = stat.st_mtime
        info.mode = stat.st_mode & 0o777
        tar.addfile(info, _Exactly(fh, stat.st_size))
    return stat.st_size


def export(
    setup: Setup, out: IO[bytes], *, folder: Path | None = None, with_keys: bool = False
) -> Exported:
    """Write ``setup``, or the conversations and history of ``folder``, to ``out``.

    Raises:
        MoveError: there is nothing to export.
    """
    notes: list[str] = []
    with tempfile.TemporaryDirectory(prefix="cabildo-export-") as scratch:
        tmp = Path(scratch)
        common: dict[str, Any] = {
            "home": str(setup.home),
            "with_keys": with_keys,
            "created_at": time.time(),
        }
        if folder is None:
            entries, transcripts, without_keys = _setup_entries(setup, with_keys, tmp, notes)
            manifest = Manifest(
                "setup", transcripts=transcripts, without_keys=tuple(without_keys), **common
            )
            if not entries:
                raise MoveError(f"nothing to export: no setup under {setup.home}")
        else:
            real, given = str(folder.resolve()), os.path.abspath(folder)
            roots = tuple(dict.fromkeys([real, given]))
            entries, transcripts = _folder_entries(setup, roots, tmp)
            manifest = Manifest(
                "folder", folder=real, folder_given=given, transcripts=transcripts, **common
            )
            if not transcripts:
                raise MoveError(f"nothing to export: no conversations of {real}")
        total = 0
        # level 1: the transcripts are gigabytes, and higher levels take minutes for little
        with (
            gzip.GzipFile(fileobj=out, mode="wb", compresslevel=1) as gz,
            # not tarfile.open: it takes no copybufsize, and 16 KB copies make gigabytes slow
            tarfile.TarFile(
                fileobj=gz, mode="w", format=tarfile.PAX_FORMAT, copybufsize=1 << 20
            ) as tar,
        ):
            _add_bytes(tar, MANIFEST, json.dumps(asdict(manifest)).encode())
            for entry in entries:
                total += _add(tar, entry)
            _add_bytes(tar, END, b"")
    return Exported(len(entries), total, tuple(notes))


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Stream:
    """An export being read: its manifest, then the members after it."""

    manifest: Manifest
    tar: tarfile.TarFile


@contextlib.contextmanager
def reading(source: IO[bytes]) -> Generator[Stream]:
    """Open an export and read its manifest.

    Raises:
        MoveError: the input is not a cabildo export, is from a newer cabildo, or is cut short.
    """
    try:
        with tarfile.open(fileobj=source, mode="r|gz") as tar:
            first = tar.next()
            if first is None or first.name != MANIFEST:
                raise MoveError("the input is not a cabildo export")
            fh = tar.extractfile(first)
            raw = json.loads(fh.read() if fh else b"")
            if raw.get("format") != FORMAT:
                raise MoveError(
                    f"the export has format {raw.get('format')} and this cabildo reads {FORMAT}: "
                    "upgrade cabildo"
                )
            raw["without_keys"] = tuple(raw.get("without_keys", ()))
            yield Stream(Manifest(**raw), tar)
    except (tarfile.TarError, EOFError, gzip.BadGzipFile, ValueError, TypeError) as exc:
        raise MoveError(f"the export cannot be read ({exc}): export again") from exc


def _parts(name: str) -> tuple[str, ...]:
    """The parts of a member name. A name that could leave its area is refused."""
    path = PurePosixPath(name)
    if (
        path.is_absolute()
        or ".." in path.parts
        or len(path.parts) < 2
        or path.parts[0] not in AREAS
    ):
        raise MoveError(f"the export names a file it must not: {name!r}")
    return path.parts


def receive(
    stream: Stream, setup: Setup, *, folder: Path | None = None, force: bool = False
) -> Imported:
    """Put the files of an export in ``setup``. Nothing that is there is changed without ``force``.

    ``folder`` is where the conversations of a one-folder export go. Databases, prompt history and
    conversation titles are merged: rows and lines that are missing are added.

    Raises:
        MoveError: the export is cut short, or a member is not allowed.
    """
    manifest = stream.manifest
    if manifest.kind == "folder":
        if folder is None:
            raise MoveError("this export is one folder: say which folder it goes into")
        target = str(folder.resolve())
        remap = Remap.of((manifest.folder, target), (manifest.folder_given, target))
    else:
        remap = Remap.of((manifest.home, str(setup.home)))
    done = Imported()
    setup.cabildo.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=setup.cabildo) as scratch:
        tmp = Path(scratch)
        held: dict[str, Path] = {}  # members that are merged after everything has arrived
        ended = False
        for member in stream.tar:
            if member.name == MANIFEST:
                continue
            if member.name == END:
                ended = True
                continue
            parts = _parts(member.name)
            if parts[:2] in _LAN_MEMBERS:
                if _LAN_SKIPPED not in done.notes:
                    done.notes.append(_LAN_SKIPPED)
                continue
            if member.name in (*_DATABASES, _HISTORY, _SIDECAR):
                held[member.name] = tmp / parts[-1]
                _extract(stream.tar, member, held[member.name])
                continue
            _place(stream.tar, member, parts, setup, manifest, remap, force, done)
        if not ended:
            raise MoveError("the export is cut short: export again (files already written stay)")
        _merge(held, setup, manifest, remap, force, done)
    return done


def _extract(tar: tarfile.TarFile, member: tarfile.TarInfo, dest: Path) -> None:
    fh = tar.extractfile(member)
    if fh is None:
        raise MoveError(f"the export holds something that is not a file: {member.name!r}")
    with dest.open("wb") as out:
        shutil.copyfileobj(fh, out, 1 << 20)
    os.chmod(dest, 0o600)


def _destination(
    parts: tuple[str, ...], setup: Setup, manifest: Manifest, remap: Remap
) -> tuple[Path, bool]:
    """Where a member goes, and whether it is in a transcript directory."""
    area, rest = parts[0], list(parts[1:])
    transcript = area == "claude" and rest[0] == "projects" and len(rest) > 2
    if transcript:
        cwd = manifest.transcripts.get(rest[1]) or None
        rest[1] = remap.folder_name(rest[1], cwd)
    return setup.root(area).joinpath(*rest), transcript


def _same(a: Path, b: Path) -> bool:
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and os.readlink(a) == os.readlink(b)
    if not b.is_file() or a.stat().st_size != b.stat().st_size:
        return False
    with a.open("rb") as x, b.open("rb") as y:
        while chunk := x.read(1 << 20):
            if chunk != y.read(len(chunk)):
                return False
    return True


def _place(
    tar: tarfile.TarFile,
    member: tarfile.TarInfo,
    parts: tuple[str, ...],
    setup: Setup,
    manifest: Manifest,
    remap: Remap,
    force: bool,
    done: Imported,
) -> None:
    dest, transcript = _destination(parts, setup, manifest, remap)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    new = dest.with_name(f".{dest.name}.import-{os.getpid()}")
    try:
        if member.issym():
            if not transcript:
                raise MoveError(f"the export holds a link outside the transcripts: {member.name!r}")
            link = _parts(_PROJECTS + member.linkname)
            os.symlink(_destination(link, setup, manifest, remap)[0], new)
        elif transcript and remap.moves and dest.suffix == ".jsonl":
            fh = tar.extractfile(member)
            if fh is None:
                raise MoveError(f"the export holds something that is not a file: {member.name!r}")
            with new.open("wb") as out:
                for line in fh:
                    out.write(remap.transcript_line(line))
        else:
            _extract(tar, member, new)
            if member.name == "cabildo/cloud.json" and remap.moves:
                _move_roots(new, remap)
        if not member.issym():
            os.chmod(new, member.mode & 0o777)
            os.utime(new, (member.mtime, member.mtime))
        if not os.path.lexists(dest):
            os.replace(new, dest)
            done.added += 1
        elif _same(new, dest):
            done.same += 1
        elif force and member.name not in manifest.without_keys:
            os.replace(new, dest)
            done.replaced += 1
        else:
            done.kept.append(str(dest))
    finally:
        with contextlib.suppress(FileNotFoundError):
            new.unlink()


def _move_roots(path: Path, remap: Remap) -> None:
    """The project folders listed in ``cloud.json``."""
    doc = json.loads(path.read_text(encoding="utf-8"))
    for project in doc.get("projects", {}).values():
        if isinstance(project, dict) and isinstance(project.get("roots"), list):
            project["roots"] = [remap.path(r) for r in project["roots"]]
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


def _merge(
    held: dict[str, Path],
    setup: Setup,
    manifest: Manifest,
    remap: Remap,
    force: bool,
    done: Imported,
) -> None:
    for name in _DATABASES:
        source = held.get(name)
        if source is None:
            continue
        dest = setup.root("cabildo") / PurePosixPath(name).name
        bus = dest.name == "chat.db"
        if bus:
            try:
                move_db.fit_to_machine(source, remap)
            except store.SchemaTooNew as exc:
                raise MoveError(str(exc)) from exc
        if not dest.exists():
            for tail in ("-wal", "-shm"):  # left of a database that is gone
                Path(f"{dest}{tail}").unlink(missing_ok=True)
            os.replace(source, dest)
            done.added += 1
        elif force and manifest.kind == "setup":
            move_db.replace(source, dest)
            done.replaced += 1
        elif _same(source, dest):
            done.same += 1
        elif bus:
            rows = move_db.merge(source, dest)
            done.notes.append(f"{dest}: {rows} row(s) added, none changed")
        else:
            done.kept.append(str(dest))
    if _HISTORY in held:
        added = _merge_history(held[_HISTORY], setup.claude / "history.jsonl", remap)
        done.notes.append(f"{setup.claude / 'history.jsonl'}: {added} prompt(s) added")
    if _SIDECAR in held:
        path = setup.data / xdgdirs.APP / "meta.json"
        filled, kept = names_file.merge_meta(path, ws.read_meta(held[_SIDECAR]), force=force)
        done.notes.append(f"{path}: {filled} title/group/tag entr(ies) set, {kept} kept")


def _history_key(line: bytes) -> tuple[object, ...]:
    try:
        row = json.loads(line)
        return (row.get("sessionId"), row.get("timestamp"), row.get("display"))
    except (ValueError, AttributeError):
        return (line.strip(),)


def _merge_history(source: Path, dest: Path, remap: Remap) -> int:
    """Add the missing prompts to Claude's history, oldest first. Returns how many."""
    old = dest.read_bytes().splitlines(keepends=True) if dest.exists() else []
    seen = {_history_key(line) for line in old}
    new: list[bytes] = []
    with source.open("rb") as fh:
        for line in fh:
            if not line.strip() or _history_key(line) in seen:
                continue
            seen.add(_history_key(line))
            if remap.moves:
                with contextlib.suppress(ValueError, AttributeError):
                    row = json.loads(line)
                    if isinstance(row.get("project"), str):
                        row["project"] = remap.path(row["project"])
                        line = json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode()
            new.append(line.rstrip(b"\n") + b"\n")
    if not new:
        return 0

    def when(line: bytes) -> float:
        try:
            return float(json.loads(line).get("timestamp", 0))
        except (ValueError, TypeError, AttributeError):
            return 0.0

    if old and not old[-1].endswith(b"\n"):
        old[-1] += b"\n"
    tmp = dest.with_name(f".{dest.name}.import-{os.getpid()}")
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp.write_bytes(b"".join(sorted([*old, *new], key=when)))
    os.chmod(tmp, 0o600)
    os.replace(tmp, dest)
    return len(new)

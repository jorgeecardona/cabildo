"""``who_knows``: find who can answer a question, from what agents already said and decided.

An agent that meets a question outside its project asks here first. The answer is the projects
(and the agents in them) whose own records match the words of the question, ranked, with the
evidence and how to reach them. No model runs: it is full-text search (SQLite FTS5) over records
the bus already keeps.

The index is the table ``know_docs``, one row per thing an agent decided, noted, was asked, or
sent, with the project it belongs to. ``know_fts`` searches its text. Both are made on first use
and brought up to date by every call, from a cursor per source, so a search never reads the
sources again. Nothing here changes a source table.

Where an agent may look is the bus's own rule (``visible``): in its project and the projects
linked to it, the answer has the agents and the matching text. In any other project it has the
project, its description, its roles and how many records matched, and never their text.
"""

from __future__ import annotations

import re
import sqlite3
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import cloud, config, store

HALF_LIFE_DAYS = 60.0  # a record counts half as much for each this many days of age
KEEP_DAYS = 180.0  # older records are not indexed
WEIGHT: Mapping[str, float] = {
    "role": 4.0,  # what a session says it is for
    "decision": 3.0,
    "minutes": 3.0,
    "claim": 2.0,
    "note": 2.0,
    "prompt": 1.0,  # what the human asked in that project
    "message": 1.0,  # what an agent sent to another
}
_BATCH = 5000
_CLIP = 600  # characters indexed from one record
_SHOW = 160  # characters of a record shown as evidence
_TOP_DOCS = 8  # records that make up the score of a project or an agent
_MIN_WORDS = 1
_SHORT = 25  # a prompt or message shorter than this is "go", "yes", "thanks"
ROUTE_MARK = "cabildo route:"  # a message made by ``router.brief`` starts with this
_NOISE = (
    ROUTE_MARK,
    "You were started by",  # the first message of a sibling (``siblings.brief``)
    "The cabildo-push plugin",
    "cabildo:",
    "<",
    "[Request interrupted",
    "Caveat:",
    "This session is being continued",  # the summary a compacted session starts with
    "Base directory for this skill",
)
_STOP = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "do",
        "does",
        "for",
        "from",
        "how",
        "i",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "the",
        "to",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "with",
        "you",
        "your",
    }
)
_TABLES = ("know_docs", "know_cursor", "know_fts")


class KnowsError(RuntimeError):
    """The search cannot run, or the question has no word to search."""


@dataclass(frozen=True)
class Evidence:
    """One record that matched. ``text`` is empty when the project is not visible to the asker."""

    kind: str
    ts: float
    text: str


@dataclass(frozen=True)
class Agent:
    """A session whose records matched, in a project the asker may see."""

    session_id: str
    name: str
    role: str
    active: bool
    last_seen: float
    matches: int


@dataclass(frozen=True)
class Match:
    """A project that may know the answer."""

    project: str
    score: float
    reach: str  # "your project", "linked" or "request_access"
    description: str
    roles: tuple[str, ...]
    counts: Mapping[str, int]
    agents: tuple[Agent, ...]
    evidence: tuple[Evidence, ...]

    def as_dict(self, now: float) -> dict[str, Any]:
        """The match as the MCP tool returns it."""
        return {
            "project": self.project,
            "reach": self.reach,
            "description": self.description,
            "roles": list(self.roles),
            "matched": dict(self.counts),
            "agents": [
                {
                    "session_id": a.session_id,
                    "name": a.name,
                    "role": a.role,
                    "active": a.active,
                    "last_seen_ago_s": round(now - a.last_seen),
                    "matches": a.matches,
                }
                for a in self.agents
            ],
            "evidence": [
                {"kind": e.kind, "days_ago": round((now - e.ts) / 86400, 1), "text": e.text}
                for e in self.evidence
            ],
        }


def words(question: str) -> list[str]:
    """The words of ``question`` worth searching: lower case, no stop words, no repeats."""
    seen: dict[str, None] = {}
    for word in re.findall(r"\w+", question.lower()):
        if len(word) >= 2 and word not in _STOP:
            seen.setdefault(word)
    return list(seen)


def _ensure(conn: sqlite3.Connection) -> None:
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'know_%'")}
    if all(t in have for t in _TABLES):
        return
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS know_docs (
                id          INTEGER PRIMARY KEY,
                src         TEXT NOT NULL,
                session_id  TEXT,
                project     TEXT NOT NULL,       -- lower case, as the bus compares projects
                ts          REAL NOT NULL,
                text        TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS know_cursor (
                src   TEXT PRIMARY KEY,
                last  INTEGER NOT NULL           -- the last source rowid indexed
            );
            CREATE VIRTUAL TABLE IF NOT EXISTS know_fts USING fts5(
                text, content='know_docs', content_rowid='id',
                tokenize='porter unicode61 remove_diacritics 2'
            );
            """
        )
    except sqlite3.OperationalError as exc:
        msg = f"who_knows needs SQLite with FTS5 ({exc})"
        raise KnowsError(msg) from exc


# The rows of each source after a rowid: rid, sid, project, ts, text. ``:last`` and ``:n`` bind.
_SOURCES: Mapping[str, str] = {
    "decision": (
        "SELECT rowid rid, session_id sid, project_name project, created_at ts, "
        "title || '. ' || COALESCE(body,'') || ' ' || COALESCE(tags,'') || ' ' || "
        "COALESCE(refs,'') text FROM decisions WHERE rowid > :last ORDER BY rowid LIMIT :n"
    ),
    "minutes": (
        "SELECT rowid rid, session_id sid, project_name project, created_at ts, "
        "title || '. ' || body text FROM session_minutes "
        "WHERE rowid > :last ORDER BY rowid LIMIT :n"
    ),
    "note": (
        "SELECT rowid rid, session_id sid, project_name project, created_at ts, text "
        "FROM session_notes WHERE rowid > :last ORDER BY rowid LIMIT :n"
    ),
    "prompt": (
        "SELECT rowid rid, session_id sid, project_name project, ts, body text "
        "FROM transcript_messages WHERE role='user' AND rowid > :last ORDER BY rowid LIMIT :n"
    ),
    "message": (
        "SELECT m.rowid rid, m.from_session sid, COALESCE(s.project_name, m.project) project, "
        "m.created_at ts, m.body text FROM messages m "
        "LEFT JOIN sessions s ON s.session_id = m.from_session "
        "WHERE m.rowid > :last AND m.auto = 0 AND m.from_session <> 'daemon' "
        "ORDER BY m.rowid LIMIT :n"
    ),
}


def _worth_indexing(kind: str, text: str) -> bool:
    if kind in ("prompt", "message"):
        return len(text) >= _SHORT and not text.startswith(_NOISE)
    return bool(text)


def _add(
    conn: sqlite3.Connection, kind: str, sid: str | None, project: str, ts: float, text: str
) -> None:
    cur = conn.execute(
        "INSERT INTO know_docs(src, session_id, project, ts, text) VALUES(?,?,?,?,?)",
        (kind, sid, project, ts, text),
    )
    conn.execute("INSERT INTO know_fts(rowid, text) VALUES(?,?)", (cur.lastrowid, text))


def _pull(conn: sqlite3.Connection, kind: str, now: float) -> None:
    """Index the rows of one source that came after its cursor."""
    row = conn.execute("SELECT last FROM know_cursor WHERE src=?", (kind,)).fetchone()
    last = row[0] if row else 0
    oldest = now - KEEP_DAYS * 86400
    while True:
        rows = conn.execute(_SOURCES[kind], {"last": last, "n": _BATCH}).fetchall()
        for r in rows:
            project = (r["project"] or "").strip().lower()
            text = " ".join((r["text"] or "").split())[:_CLIP]
            if project and (r["ts"] or 0) >= oldest and _worth_indexing(kind, text):
                _add(conn, kind, r["sid"], project, r["ts"] or now, text)
        if rows:
            last = rows[-1]["rid"]
        if len(rows) < _BATCH:
            break
    conn.execute("INSERT OR REPLACE INTO know_cursor(src, last) VALUES(?,?)", (kind, last))


def _live(conn: sqlite3.Connection, now: float) -> None:
    """Index what is true now, which has no history: each session's role and the live claims."""
    for doc_id, text in conn.execute(
        "SELECT id, text FROM know_docs WHERE src IN ('role','claim')"
    ).fetchall():
        conn.execute(
            "INSERT INTO know_fts(know_fts, rowid, text) VALUES('delete',?,?)", (doc_id, text)
        )
    conn.execute("DELETE FROM know_docs WHERE src IN ('role','claim')")
    for r in conn.execute(
        "SELECT session_id, project_name, role, responsibilities, last_seen_at FROM sessions "
        "WHERE COALESCE(project_name,'') <> '' AND COALESCE(role,'') <> ''"
    ).fetchall():
        text = f"{r['role']}. {r['responsibilities'] or ''}".strip()
        _add(
            conn,
            "role",
            r["session_id"],
            r["project_name"].strip().lower(),
            r["last_seen_at"],
            text,
        )
    for r in conn.execute(
        "SELECT resource, note, holder_session, project, acquired_at FROM claims WHERE expires_at > ?",
        (now,),
    ).fetchall():
        project = cloud.project_key(r["project"])
        if project:
            _add(
                conn,
                "claim",
                r["holder_session"],
                project,
                r["acquired_at"],
                f"{r['resource']} {r['note'] or ''}",
            )


def sync(conn: sqlite3.Connection, now: float | None = None) -> None:
    """Bring the index up to date. Two callers at once take turns, so no row is indexed twice."""
    _ensure(conn)
    now = time.time() if now is None else now
    conn.execute("BEGIN IMMEDIATE")
    try:
        for kind in _SOURCES:
            _pull(conn, kind, now)
        _live(conn, now)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _description(conn: sqlite3.Connection, project: str, *, readme: bool) -> str:
    """What the project is, in one line: ``description`` of its ``.cabildo/config.toml``, else
    (with ``readme``) the first paragraph of its README. "" when it has neither.

    A README is written for readers of the project, so it is only shown to agents that may read
    the project. ``description`` is written to be shown, so every agent sees it.
    """
    roots = [Path(p) for p in cloud.project_registry().get(project, {}).get("roots", [])]
    roots += [
        Path(r["cwd"])
        for r in conn.execute(
            "SELECT cwd FROM sessions WHERE lower(project_name)=? AND cwd IS NOT NULL "
            "ORDER BY last_seen_at DESC LIMIT 3",
            (project,),
        )
    ]
    for root in roots:
        stated = config._read(root / ".cabildo" / "config.toml").get("description")
        if isinstance(stated, str) and stated.strip():
            return stated.strip()[:200]
        if not readme:
            continue
        try:
            lines = (root / "README.md").read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        if lines and lines[0].strip() == "---":  # front matter
            lines = lines[
                next((i for i, x in enumerate(lines[1:], 1) if x.strip() == "---"), 0) + 1 :
            ]
        paragraph: list[str] = []
        for line in lines:
            plain = line.strip()
            if plain.startswith(("#", "[![", "<", "---", "```")):
                if paragraph:
                    break
                continue
            if not plain:
                if paragraph:
                    break
                continue
            paragraph.append(plain)
        if paragraph:
            return re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", " ".join(paragraph))[:200]
    return ""


@dataclass(frozen=True)
class _Hit:
    kind: str
    sid: str | None
    project: str
    ts: float
    text: str
    score: float


def _hits(
    conn: sqlite3.Connection, found: Sequence[str], now: float, before: float | None = None
) -> list[_Hit]:
    query = " OR ".join(f'"{w}"' for w in found)
    # Roles and claims describe the present, so a search about the past leaves them out.
    only_past = " AND d.ts < ? AND d.src NOT IN ('role','claim')" if before is not None else ""
    args = (query, before) if before is not None else (query,)
    rows = conn.execute(
        "SELECT d.src, d.session_id, d.project, d.ts, d.text, bm25(know_fts) AS rank "
        "FROM know_fts JOIN know_docs d ON d.id = know_fts.rowid "
        f"WHERE know_fts MATCH ?{only_past} ORDER BY rank LIMIT 400",
        args,
    ).fetchall()
    return [
        _Hit(
            r["src"],
            r["session_id"],
            r["project"],
            r["ts"],
            r["text"],
            -r["rank"]
            * WEIGHT[r["src"]]
            * 0.5 ** (max(0.0, now - r["ts"]) / 86400 / HALF_LIFE_DAYS),
        )
        for r in rows
    ]


def _total(hits: Sequence[_Hit]) -> float:
    return sum(sorted((h.score for h in hits), reverse=True)[:_TOP_DOCS])


def _agents(
    conn: sqlite3.Connection, hits: Sequence[_Hit], me: str | None, now: float
) -> tuple[Agent, ...]:
    by_agent: dict[str, list[_Hit]] = {}
    for h in hits:
        if h.sid and h.sid != me:
            by_agent.setdefault(h.sid, []).append(h)
    found: list[tuple[float, Agent]] = []
    for sid, mine in by_agent.items():
        row = store.get_session(conn, sid)
        if row is None:
            continue
        active = row["status"] == "active" and now - row["last_seen_at"] <= store.ACTIVE_WINDOW
        found.append(
            (
                _total(mine),
                Agent(
                    sid,
                    store.display_name(row),
                    row["role"] or "",
                    active,
                    row["last_seen_at"],
                    len(mine),
                ),
            )
        )
    found.sort(key=lambda p: (-p[0], p[1].name))
    return tuple(a for _, a in found[:3])


def search(
    conn: sqlite3.Connection,
    question: str,
    *,
    home: str | None,
    visible: set[str] | None,
    me: str | None = None,
    limit: int = 5,
    now: float | None = None,
    before: float | None = None,
) -> list[Match]:
    """The projects most likely to know the answer to ``question``, best first.

    Args:
        home: the asker's project, lower case.
        visible: the projects the asker may read (its own and the linked ones). None means no
            limit, for an asker with no project identity.
        me: the asker's session, left out of the agents.
        before: when set, only records older than this count, and the age of a record is taken
            from this time. It answers "what would the search have said then", for a replay.

    Raises:
        KnowsError: when the question has no word to search, or SQLite has no FTS5.
    """
    found = words(question)
    if len(found) < _MIN_WORDS:
        msg = "give a few words about what you need to know"
        raise KnowsError(msg)
    now = time.time() if now is None else now
    sync(conn, now)
    by_project: dict[str, list[_Hit]] = {}
    for h in _hits(conn, found, now if before is None else before, before):
        by_project.setdefault(h.project, []).append(h)
    ranked = sorted(by_project.items(), key=lambda kv: -_total(kv[1]))[:limit]
    out: list[Match] = []
    for project, hits in ranked:
        seen = visible is None or project in visible
        counts: dict[str, int] = {}
        for h in hits:
            counts[h.kind] = counts.get(h.kind, 0) + 1
        best = sorted(hits, key=lambda h: -h.score)[:3]
        roles = sorted(
            {
                r[0]
                for r in conn.execute(
                    "SELECT role FROM sessions WHERE status='active' AND lower(project_name)=? "
                    "AND COALESCE(role,'') <> ''",
                    (project,),
                )
            }
        )
        out.append(
            Match(
                project=project,
                score=_total(hits),
                reach="your project" if project == home else "linked" if seen else "request_access",
                description=_description(conn, project, readme=seen),
                roles=tuple(roles),
                counts=counts,
                agents=_agents(conn, hits, me, now) if seen else (),
                evidence=tuple(
                    Evidence(h.kind, h.ts, h.text[:_SHOW] if seen else "") for h in best
                ),
            )
        )
    return out

"""SQLite-backed shared store for the cabildo IPC bus.

One DB file (default ~/.cabildo/chat.db) is shared by every Claude Code
session's MCP subprocess *and* by the hook scripts. WAL mode + a busy timeout
keep concurrent readers/writers from tripping over each other at this volume.

Everything is plain functions over a connection; no ORM, no globals beyond the
resolved paths. `time.time()` floats are used for all timestamps.
"""

from __future__ import annotations

import contextlib
import dataclasses
import enum
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from . import __version__, names


# --------------------------------------------------------------------------- #
# Intent priority
# --------------------------------------------------------------------------- #
class Priority(enum.IntEnum):
    """Queue priority levels for intents.

    An agent may set LOW or NORMAL. HIGH requires the caller's role to allow it
    (``[roles.<role>] max_priority = "high"`` in the machine config). URGENT is
    for a person only, set via ``bump_intent_priority``.
    """

    LOW = -1
    NORMAL = 0
    HIGH = 1
    URGENT = 2


_PRIORITY_NAMES: dict[str, Priority] = {p.name.lower(): p for p in Priority}


def parse_priority(s: str) -> Priority:
    """Parse a priority name (low|normal|high|urgent) to a Priority value.

    Raises ValueError for unknown names.
    """
    try:
        return _PRIORITY_NAMES[s.lower()]
    except KeyError:
        names_str = "|".join(_PRIORITY_NAMES)
        raise ValueError(f"unknown priority {s!r}; use {names_str}") from None


# --------------------------------------------------------------------------- #
# Paths / config
# --------------------------------------------------------------------------- #
def home() -> Path:
    env = os.environ.get("CABILDO_HOME") or os.environ.get("AGENT_CHAT_HOME")
    if env:
        return Path(env)
    p = Path(os.path.expanduser("~/.cabildo"))
    legacy = Path(os.path.expanduser("~/.agent-chat"))
    # Pre-rename bus: keep using it until the installer moves it, so history
    # and live sessions don't split across two databases.
    if not p.exists() and legacy.exists():
        return legacy
    return p


def db_path() -> Path:
    return home() / "chat.db"


DEFAULT_TOPIC = "general"
# A session is considered "active" if seen within this many seconds.
ACTIVE_WINDOW = 30 * 60
# Seen more recently than this = actively working (a tool call refreshes
# last_seen every few seconds via the hooks). Between this and ACTIVE_WINDOW is
# idle; past ACTIVE_WINDOW is stale and a reaper will retire it.
WORKING_WINDOW = 90

# The human's identity on the bus: a stable pseudo-session, so agents can address
# him exactly like they address each other.
HUMAN_SESSION = "human:jorge"
HUMAN_HANDLE = "jorge"


SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id    TEXT PRIMARY KEY,
    handle        TEXT,
    cwd           TEXT,
    project       TEXT,
    project_name  TEXT,
    -- claude_pid is the Claude-specific rendezvous key: the owning `claude`
    -- process the SessionStart hook and the MCP server both descend from. It
    -- stays for the Claude PID walk and for memory attribution (procs.py). For
    -- the generic, client-independent lifecycle use owner_pid below.
    claude_pid    INTEGER,
    -- Which agent runtime owns this session: 'claude', 'codex', ... Lets one
    -- local bus hold sessions from different clients without confusing their
    -- identities. Defaults to 'claude' (the only client whose ancestry the PID
    -- rendezvous recognizes unaided; every pre-existing row was a Claude row).
    client        TEXT NOT NULL DEFAULT 'claude',
    -- The OS pid whose death retires this session, independent of client. For
    -- claude it mirrors claude_pid; for other clients it is the client process
    -- the MCP server is a child of. reap_dead_sessions keys on this. NULL for
    -- pseudo-sessions with no owning process (the human, the daemon).
    owner_pid     INTEGER,
    -- Set for spawned agents via CABILDO_TAG in the environment. The PID
    -- rendezvous guesses; a tag is told. Both the SessionStart hook and the MCP
    -- server inherit the same env from the same `claude`, so they agree by
    -- construction instead of by inference.
    tag           TEXT,
    -- The model this session is running (e.g. claude-opus-4-8), when known. It is
    -- an agent-card field: peers read it via list_agents to route by capability
    -- (ask the stronger model to review). Filled from the transcript during
    -- `record` ingest; NULL until a model is observed or for clients not recorded.
    model         TEXT,
    -- Agent-card capability label: the function this session is playing on the
    -- bus (e.g. 'reviewer', 'architect'). Like `model`, peers read it via
    -- list_agents to route by capability, but a role is *declared*, not observed:
    -- the model tells you how strong an agent is, the role tells you what it is
    -- for. May be one of the project's configured roster names (config `roles`)
    -- or a freehand string; either way the responsibilities live alongside it.
    role          TEXT,
    -- Free text describing what this role is accountable for. Defaults to the
    -- roster entry's text when `role` names a configured role and none is given.
    responsibilities TEXT,
    status        TEXT NOT NULL DEFAULT 'active',   -- active | ended
    created_at    REAL NOT NULL,
    last_seen_at  REAL NOT NULL,
    -- Last time the wall-clock timeline line was injected into this session (see
    -- notify.timeline_text). A throttle, not presence: hooks have no timer, so
    -- the line rides the next hook event and this stamp is what keeps it to one
    -- per interval rather than one per tool call.
    time_injected_at REAL,
    -- Last time the Stop hook fired the one-shot heartbeat nudge for this session
    -- (see notify.heartbeat_reason). Separate from time_injected_at so the
    -- mid-turn timeline line and the at-idle nudge keep independent cadences.
    heartbeat_at REAL,
    -- Last time the prompt hook warned this session that its context is large
    -- (see notify.context_text), so the warning repeats once per interval, not per turn.
    context_warned_at REAL,
    -- Out of tokens: Claude Code rejected a turn with a rate limit (StopFailure hook).
    -- `quota_kind` is the limit that hit (five_hour | seven_day | unknown) and
    -- `quota_resets_at` is when it lifts (epoch s, 0 if unknown). The session is OUT
    -- while quota_kind is set and quota_resets_at is 0 or in the future.
    quota_kind TEXT,
    quota_resets_at REAL,
    -- Human-readable display label shown in the workspace panel and list_agents.
    -- Written by the daemon from spawns/role data, or by sessions_rename (source='person').
    -- Never synced to peers via LAN/WAN.
    label TEXT,
    -- Who set the label: 'person' | 'spawn' | 'role' | 'prompt'.  'person' is never overwritten.
    label_source TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_pid ON sessions(claude_pid);
CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project);
-- idx_sessions_tag and idx_sessions_owner_pid are created in _migrate(), not
-- here: on an existing database the CREATE TABLE above is a no-op, so indexing
-- a freshly-added column from this script throws "no such column" before the
-- migration has a chance to add it.

CREATE TABLE IF NOT EXISTS topics (
    name        TEXT PRIMARY KEY,
    project     TEXT,                 -- non-null for auto per-project channels
    created_by  TEXT,
    created_at  REAL NOT NULL,
    -- 1 => a private room: a listen/send grant is required to join or post.
    -- 0 (default) => open-join, today's #general model. A proj:<name> channel
    -- stays gated by project identity, not by this flag.
    gated       INTEGER NOT NULL DEFAULT 0,
    -- Which paired machines receive the channel's posts (docs/channels.md):
    -- 'local' never leaves this machine, 'project' goes to a peer with an agent
    -- in `project` (or in [lan] share), 'shared' goes to every paired peer.
    scope       TEXT NOT NULL DEFAULT 'local',
    folder      TEXT                  -- the workspace folder of a folder channel
);

CREATE TABLE IF NOT EXISTS subscriptions (
    session_id  TEXT NOT NULL,
    topic       TEXT NOT NULL,
    joined_at   REAL NOT NULL,
    -- 'joined' (join_topic), 'project' or 'folder' (derived from the session row)
    how         TEXT NOT NULL DEFAULT 'joined',
    PRIMARY KEY (session_id, topic)
);

CREATE TABLE IF NOT EXISTS messages (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL NOT NULL,
    from_session  TEXT NOT NULL,
    from_handle   TEXT,
    topic         TEXT,               -- set => channel message
    to_session    TEXT,               -- set => direct message
    -- set => a question addressed to a role (lowercase), not to one session. Any
    -- active holder of the role sees it until a reply_to row answers it.
    to_role       TEXT,
    -- guid of the question this message answers. A guid, not a local id: local
    -- ids differ per machine, a guid survives LAN/WAN sync.
    reply_to      TEXT,
    project       TEXT,
    body          TEXT NOT NULL,
    urgent        INTEGER NOT NULL DEFAULT 0,
    -- 'local'  => born on this machine.
    -- 'lan'    => pulled from a peer over the LAN (see lan.py).
    -- 'wan'    => pulled from an explicit remote peer over a tunnel (see wan.py).
    provenance    TEXT NOT NULL DEFAULT 'local',
    -- 1 => posted by a hook, not written by an agent (e.g. "subagent finished").
    -- A notice like that is history, not a request: it never wakes anyone.
    auto          INTEGER NOT NULL DEFAULT 0,
    -- A globally-unique id minted at the row's birth, stable across machines.
    -- The autoincrement `id` is only meaningful on the machine that generated
    -- it; `guid` is what lets two peers dedup the same message instead of
    -- re-inserting it, so a message that hops A->B->C merges once. Unique index
    -- lives in _migrate (added to existing rows there too).
    guid          TEXT,
    -- When THIS machine stored the row. created_at is the sender's clock, which a
    -- paired machine may run seconds apart; deliver-after-join compares this one.
    received_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_messages_topic ON messages(topic);
CREATE INDEX IF NOT EXISTS idx_messages_to ON messages(to_session);

CREATE TABLE IF NOT EXISTS reads (
    message_id  INTEGER NOT NULL,
    session_id  TEXT NOT NULL,
    read_at     REAL NOT NULL,
    PRIMARY KEY (message_id, session_id)
);

-- Mid-turn delivery receipts: messages a hook already surfaced into a session's
-- context. Delivery is NOT read — the agent still has to `read` them; this
-- table only stops the PostToolUse hook re-injecting the same message on every
-- subsequent tool call.
CREATE TABLE IF NOT EXISTS deliveries (
    message_id    INTEGER NOT NULL,
    session_id    TEXT NOT NULL,
    delivered_at  REAL NOT NULL,
    whole         INTEGER NOT NULL DEFAULT 0,  -- shown in full: read when the turn ends
    PRIMARY KEY (message_id, session_id)
);

-- Advisory leases: the coordination primitive (e.g. resource='push:<project>').
CREATE TABLE IF NOT EXISTS claims (
    resource        TEXT PRIMARY KEY,
    holder_session  TEXT NOT NULL,
    holder_handle   TEXT,
    project         TEXT,
    note            TEXT,
    acquired_at     REAL NOT NULL,
    expires_at      REAL NOT NULL
);

-- Claims held on paired laptops, as their last pull said (D-5). They only inform: nothing
-- reads this table to refuse, and no row of it is ever copied into `claims`.
CREATE TABLE IF NOT EXISTS remote_claims (
    node            TEXT NOT NULL,
    project_key     TEXT NOT NULL,
    resource        TEXT NOT NULL,
    laptop          TEXT NOT NULL,
    holder          TEXT NOT NULL,
    note            TEXT,
    expires_at      REAL NOT NULL,
    PRIMARY KEY (node, project_key, resource)
);

-- Control plane. Deliberately NOT chat: agents ask for an action by inserting a
-- structured row, and the daemon executes it. Natural language never reaches the
-- trust path, so the same request always means the same thing.
CREATE TABLE IF NOT EXISTS intents (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL NOT NULL,
    from_session  TEXT NOT NULL,
    from_handle   TEXT,
    project       TEXT,
    action        TEXT NOT NULL,
    params        TEXT NOT NULL,                   -- JSON object
    status        TEXT NOT NULL DEFAULT 'pending', -- pending|running|done|failed|rejected|expired
    attempts      INTEGER NOT NULL DEFAULT 0,
    worker        TEXT,                            -- daemon instance that took it
    started_at    REAL,
    finished_at   REAL,
    result        TEXT,                            -- JSON object
    lane          TEXT,                            -- intents of one lane run one at a time
    priority      INTEGER NOT NULL DEFAULT 0,     -- -1 low, 0 normal, 1 high, 2 urgent
    priority_by   TEXT,                           -- session id or 'person' that last set it
    priority_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_intents_status ON intents(status, id);

-- Spawn ledger: one row per agent the daemon launched. This is the birth
-- certificate — who asked (parentage), what for, and what became of it. It
-- lives in the DB and not in daemon memory because a restarted daemon must
-- still see the agents its predecessor launched, or every cap and depth limit
-- resets to zero on restart. `tag` is the identity handed to the child via
-- CABILDO_TAG before the child exists; `session_id` is backfilled when the
-- child's SessionStart hook registers carrying that tag.
CREATE TABLE IF NOT EXISTS spawns (
    tag            TEXT PRIMARY KEY,
    parent_session TEXT NOT NULL,
    role           TEXT NOT NULL,
    task           TEXT NOT NULL,
    model          TEXT,                              -- NULL = claude's default
    depth          INTEGER NOT NULL DEFAULT 1,        -- human/terminal parent = 0
    pid            INTEGER,
    worktree       TEXT,
    branch         TEXT,
    log            TEXT,
    session_id     TEXT,
    status         TEXT NOT NULL DEFAULT 'launched',  -- launched|registered|dead|ended
    created_at     REAL NOT NULL,
    ended_at       REAL
);
CREATE INDEX IF NOT EXISTS idx_spawns_parent ON spawns(parent_session);
CREATE INDEX IF NOT EXISTS idx_spawns_session ON spawns(session_id);
CREATE INDEX IF NOT EXISTS idx_spawns_status ON spawns(status);

-- hook_metrics lives in its own file, metrics.db (cabildo.metrics).

-- Machine-wide conditions: "RAM is at 4%", "these processes are orphaned", "CI
-- is down, nobody push". Deliberately NOT messages. A message is an event — it
-- happened, and it stays happened. A condition is a STATE, and three things
-- follow from that which the messages table cannot do:
--
--   * it reaches sessions that did not exist when it was raised. Channel unread
--     starts at join, on purpose (a fresh agent must not inherit a backlog), so
--     a message about memory pressure is invisible to exactly the session most
--     likely to make it worse — the one about to start.
--   * it is announced once per episode, not once per tool call, no matter how
--     long it lasts.
--   * it can be retracted. Injecting "RAM CRITICAL" into an agent an hour after
--     the machine recovered is worse than having said nothing.
--
-- Keyed by (host, key): the bus is a shared filesystem, and one laptop's memory
-- pressure is not news on another.
CREATE TABLE IF NOT EXISTS prompt_waits (
    session_id TEXT PRIMARY KEY,        -- the session that waits at a permission prompt
    detail     TEXT NOT NULL,           -- the tool and its main argument
    since      REAL NOT NULL,
    told_at    REAL                     -- when the daemon reported it, NULL before
);

CREATE TABLE IF NOT EXISTS conditions (
    host        TEXT NOT NULL,
    key         TEXT NOT NULL,          -- 'mem' | 'orphans' | whatever a producer names
    state       TEXT NOT NULL DEFAULT 'raised',   -- raised | cleared
    level       TEXT NOT NULL,          -- info | warn | critical
    headline    TEXT NOT NULL,          -- one line, injected verbatim
    advice      TEXT,                   -- what an agent should DO about it
    -- JSON payload. A `by_session` map in here is rendered per-agent, which is
    -- what turns ambient anxiety into "YOU are holding 8 GB": the producer does
    -- the /proc work once for the whole fleet, and each hook pays one lookup.
    data        TEXT,
    source      TEXT,                   -- who raised it: daemon:<host>, @jorge
    -- Bumped whenever the news changes (raised, escalated, de-escalated,
    -- cleared) and never otherwise. Delivery is keyed off it: you hear each
    -- episode once, and a condition that merely persists stays silent.
    episode     INTEGER NOT NULL DEFAULT 1,
    raised_at   REAL NOT NULL,          -- onset of the current episode
    updated_at  REAL NOT NULL,
    -- A producer that dies must not leave an alarm ringing forever, so a
    -- condition fades unless something keeps refreshing it. Expiry is silent:
    -- we stopped looking, which is not the same as the machine recovering, and
    -- we will not tell agents it recovered.
    expires_at  REAL NOT NULL,
    PRIMARY KEY (host, key)
);

CREATE TABLE IF NOT EXISTS condition_deliveries (
    host          TEXT NOT NULL,
    key           TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    episode       INTEGER NOT NULL,
    delivered_at  REAL NOT NULL,
    PRIMARY KEY (host, key, session_id)
);

-- Conversation turns, distilled from each client's transcript into cabildo's own
-- store so minutes/search/analytics work off one DB instead of the per-client
-- transcript files. Opt-in only: the daemon writes here solely when started with
-- --save-messages AND the turn's project has [record] messages = true. `uuid` is
-- the transcript entry's own id, so re-ingesting a file (rotation, overlap) is an
-- INSERT OR IGNORE no-op. Only user/assistant text is stored; tool traffic and
-- hook/meta lines are dropped. These rows stay on the machine that recorded them.
CREATE TABLE IF NOT EXISTS transcript_messages (
    session_id    TEXT NOT NULL,
    uuid          TEXT NOT NULL,
    ts            REAL,
    role          TEXT NOT NULL,                     -- user | assistant
    model         TEXT,                              -- assistant model id; NULL for user
    client        TEXT NOT NULL DEFAULT 'claude',
    project       TEXT,
    project_name  TEXT,
    body          TEXT NOT NULL,
    PRIMARY KEY (session_id, uuid)
);
CREATE INDEX IF NOT EXISTS idx_tmsg_project ON transcript_messages(project_name, ts);
CREATE INDEX IF NOT EXISTS idx_tmsg_session ON transcript_messages(session_id, ts);

-- Friction: a user turn where the human corrected, repeated, or complained about the tools.
-- Written by ``cabildo friction scan`` (friction.py); personal content is never stored.
CREATE TABLE IF NOT EXISTS friction (
    session_id    TEXT NOT NULL,
    uuid          TEXT NOT NULL,
    ts            REAL,
    project_name  TEXT,
    kind          TEXT NOT NULL,   -- correction | repeat | broken | missing | slow | other
    area          TEXT NOT NULL,   -- the tool or file it is about, e.g. "cabildo daemon"
    summary       TEXT NOT NULL,   -- one line: what went wrong, in tool terms
    quote         TEXT NOT NULL,   -- the human's words, clipped
    PRIMARY KEY (session_id, uuid)
);
CREATE INDEX IF NOT EXISTS idx_friction_area ON friction(area, ts);
-- The ts of the newest user turn the friction scan has classified.
CREATE TABLE IF NOT EXISTS friction_cursor (id INTEGER PRIMARY KEY CHECK (id = 1), ts REAL NOT NULL);

-- A change to the setup, proposed from friction (improve.py). One row per proposal.
CREATE TABLE IF NOT EXISTS proposals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  REAL NOT NULL,
    title       TEXT NOT NULL,   -- one line, shown in the popup title
    pattern     TEXT NOT NULL,   -- the recurring friction, in tool terms
    target      TEXT NOT NULL,   -- the file or component to change
    change      TEXT NOT NULL,   -- what to change, concrete enough to apply
    evidence    TEXT NOT NULL,   -- JSON list of [session_id, uuid] friction keys
    review      TEXT,            -- the reviewer's verdict and reasons
    status      TEXT NOT NULL DEFAULT 'proposed'
                -- proposed | rejected-by-review | approved | rejected | applied
);

-- Per-session byte offset into the transcript file, so each ingest pass reads
-- only the new tail. Restart-safe: transcripts are append-only, so the offset is
-- a stable cursor (transcript.session_messages handles truncation/rotation).
CREATE TABLE IF NOT EXISTS ingest_cursors (
    session_id    TEXT PRIMARY KEY,
    byte_offset   INTEGER NOT NULL DEFAULT 0,
    updated_at    REAL NOT NULL
);

-- Durable decisions, separate from chat. Chat scrolls away and dies with a
-- session's context; a decision (why we chose X, what we rejected, a constraint,
-- a warning) is the coordination memory that must outlive any one agent's
-- window, so a peer coming in cold can `read_decisions` instead of re-deriving it. Kept
-- deliberately apart from `messages` so the log of what-was-decided is not buried
-- in the log of what-was-said.
CREATE TABLE IF NOT EXISTS decisions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL NOT NULL,
    session_id    TEXT,
    handle        TEXT,
    project       TEXT,
    project_name  TEXT,
    kind          TEXT NOT NULL DEFAULT 'decision',  -- decision | fact | constraint | warning
    title         TEXT NOT NULL,
    body          TEXT,
    refs          TEXT,                              -- files/commit the decision touches
    tags          TEXT                               -- freeform, for filtering
);
CREATE INDEX IF NOT EXISTS idx_decisions_project ON decisions(project_name, created_at);

-- Session minutes (issue #31): the written record of a session, left at its end by the
-- session or by the human. Append-only: an edit is a new row with the same guid and rev+1,
-- so the original stays. session_id NULL means minutes of the project, not of one session.
CREATE TABLE IF NOT EXISTS session_minutes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guid          TEXT NOT NULL,
    rev           INTEGER NOT NULL DEFAULT 1,
    created_at    REAL NOT NULL,
    session_id    TEXT,
    author        TEXT NOT NULL,                     -- the writing agent's handle, or 'human'
    project       TEXT,
    project_name  TEXT,
    title         TEXT NOT NULL,
    body          TEXT NOT NULL,
    decision_ids  TEXT,                              -- comma-separated ids of decisions it cites
    tags          TEXT,
    UNIQUE(guid, rev)
);
CREATE INDEX IF NOT EXISTS idx_session_minutes_project
    ON session_minutes(project_name, created_at);

-- Session notes (issue #34): loose ends scoped to the SESSION that raised them,
-- not the whole project. Jorge opens many topics in one session and some get
-- lost; an agent adds a note when a topic starts, and `/wrap-up` lists this
-- session's open notes and triages them (finish now / hand off / park) rather
-- than re-reading a long, maybe-summarised conversation. A note is mutable:
-- `state` moves open -> done (finished here) or open -> parked (promoted to a
-- project issue / agenda item, recorded in `parked_ref`), so a session can be
-- closed once all of its notes are done or parked.
--
--   type       : topic | need | bug | idea | unfinished
--   state      : open | done | parked
--   parked_ref : where a parked note went (issue file name, agenda item, MR…)
CREATE TABLE IF NOT EXISTS session_notes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    session_id    TEXT,
    handle        TEXT,
    project       TEXT,
    project_name  TEXT,
    type          TEXT NOT NULL DEFAULT 'topic',
    text          TEXT NOT NULL,
    state         TEXT NOT NULL DEFAULT 'open',
    parked_ref    TEXT,
    source        TEXT NOT NULL DEFAULT 'agent'   -- agent (note_add) | human (cabildo notes add)
);
CREATE INDEX IF NOT EXISTS idx_session_notes_session ON session_notes(session_id, state, id);

-- Cross-project consent (issue #26). A grant is one DIRECTIONAL, SCOPED row:
-- project `grantee` may, with `capability`, reach `resource`. It is the unit of
-- deliberate interaction on an otherwise isolated bus — discovery (the
-- directory) never implies delivery, a grant does. A `cabildo project --link`
-- is the coarse mutual case (kept in cloud.json); these rows add the fine,
-- directional, per-resource cases a link cannot express, plus the
-- request->decide lifecycle.
--
--   grantee       : project name that receives access
--   resource_kind : 'project' | 'topic' | 'agent'
--   resource      : a project name, a topic name, or a session id
--   capability    : 'listen' (subscribe/read) | 'send' (post/DM)
--   status        : 'requested' | 'granted' | 'denied' | 'revoked'
--
-- One row per (grantee, resource_kind, resource, capability): a re-request or a
-- re-grant updates the same row rather than piling up history.
CREATE TABLE IF NOT EXISTS grants (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    grantee       TEXT NOT NULL,
    resource_kind TEXT NOT NULL,
    resource      TEXT NOT NULL,
    capability    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'requested',
    requested_by  TEXT,                    -- session id that asked
    decided_by    TEXT,                    -- session id / human that decided
    note          TEXT,
    created_at    REAL NOT NULL,
    decided_at    REAL,
    UNIQUE (grantee, resource_kind, resource, capability)
);
CREATE INDEX IF NOT EXISTS idx_grants_grantee ON grants(grantee, status);
CREATE INDEX IF NOT EXISTS idx_grants_resource ON grants(resource_kind, resource, status);

-- The sessions of each conversation (lifetime_store.py is the only writer, LIFE-1). A row with
-- no ``ended_at`` is the one open session of its conversation.
CREATE TABLE IF NOT EXISTS life_sessions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation TEXT NOT NULL,          -- what ``claude --resume`` takes
    state        TEXT NOT NULL,
    holds_role   INTEGER NOT NULL DEFAULT 0,
    pid          INTEGER NOT NULL DEFAULT 0,
    started_at   REAL NOT NULL,
    ended_at     REAL,
    role         TEXT NOT NULL DEFAULT '',
    waits_for    TEXT NOT NULL DEFAULT '',  -- the prompt on screen, while ``waiting``
    waits_since  REAL,
    told_at      REAL,                      -- when someone was told about that prompt
    interrupted_at REAL,                    -- Esc with no prompt since, not yet reported
    stuck_at     REAL                       -- no hook for too long, reported once (LIFE-3)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_life_open ON life_sessions(conversation)
    WHERE ended_at IS NULL;
-- The processes that run an open session, as their hooks reported them. More than one row for
-- a conversation is a person's second ``claude --resume``.
-- The version each running MCP server loaded, written by the server when it starts (doctor).
CREATE TABLE IF NOT EXISTS mcp_servers (
    pid     INTEGER NOT NULL,
    start   TEXT NOT NULL,           -- procs.start_id: a reused pid does not match
    version TEXT NOT NULL,
    PRIMARY KEY (pid, start)
);
CREATE TABLE IF NOT EXISTS life_processes (
    conversation TEXT NOT NULL,
    pid          INTEGER NOT NULL,
    start        TEXT NOT NULL,      -- procs.start_id: a reused pid does not match
    seen_at      REAL NOT NULL,
    warned       INTEGER NOT NULL DEFAULT 0,  -- told about the other process
    PRIMARY KEY (conversation, pid)
);
CREATE TABLE IF NOT EXISTS conversations (
    conversation  TEXT PRIMARY KEY,
    do_not_resume INTEGER NOT NULL,
    creator       TEXT NOT NULL DEFAULT '',  -- the agent that created it, '' the operator (LIFE-2)
    keep          INTEGER NOT NULL DEFAULT 0,  -- cabildo does not end it for its creator (GC-5)
    deleted_at    REAL
);

-- The sessions in use (in_use.py): what a workspace resumes after a shutdown. ``ended`` marks
-- one that a person ended on purpose.
CREATE TABLE IF NOT EXISTS in_use (
    session_id TEXT PRIMARY KEY,       -- what ``claude --resume`` takes
    cwd        TEXT NOT NULL,
    project    TEXT NOT NULL,          -- the main checkout of the repo
    role       TEXT NOT NULL,
    pid        INTEGER NOT NULL,       -- the Claude process last seen
    seen_at    REAL NOT NULL,
    ended      INTEGER NOT NULL
);

-- The attention engine's schedule inputs: the lines the human sets for the
-- fleet to wind down against (the "I stop at 23:00" of the slot-machine issue).
-- Durable because the nudge is computed from this row at a session's next tool
-- call, not pushed by a producer, so a bare `cabildo stop 23:00` steers every
-- session even with no daemon up.
--
--   scope   : 'global' (the whole machine's fleet) | a project path (one repo)
--   kind    : 'stop' (a hard line for the day) | 'block' (a bounded break; later)
--   line_at : the wall-clock moment a session is steered TOWARD — the stop time,
--             or a block's start. ends_at bounds a block; NULL for a stop.
--   active  : 0 retires a line (superseded by a newer stop for the same scope,
--             or cleared by hand) without deleting the history.
-- GitLab connector (gitlab.py). `ci_cursors` is the poller's "updated_after"
-- per repo; `ci_events` holds each reported pipeline once, so a restart or an
-- overlapping poll never reports the same failure twice.
-- Workspaces: folders the workspace app was opened in. A session whose cwd is
-- the folder or below it joins the room `ws:<name>-<hash>`, and sharing a room
-- is what lets two agents of different projects DM and wake each other. The
-- row outlives the app: it says "this folder is a workspace", not "the app runs".
CREATE TABLE IF NOT EXISTS workspaces (
    path        TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    last_seen   REAL NOT NULL
);

-- Tag audit: one row for each tag added to or removed from a conversation. The sidecar file
-- keeps only the current tags; this table keeps who changed what and when, and is never
-- updated. `session_ids` is the JSON list of the conversation's ids at that moment (Claude
-- continues a conversation under a new id), so a tag follows the agent across a continue.
CREATE TABLE IF NOT EXISTS session_tags (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           REAL NOT NULL,
    meta_key     TEXT NOT NULL,
    session_ids  TEXT NOT NULL,
    tag          TEXT NOT NULL,
    op           TEXT NOT NULL CHECK (op IN ('add', 'remove')),
    by_session   TEXT                         -- the bus session that did it; NULL for a person
);
CREATE INDEX IF NOT EXISTS idx_session_tags_key ON session_tags(meta_key, id);

-- Restart log: one row for each time a session was asked to restart. `status` is `running`
-- while the worker kills the old session and starts the new one, then `done` or `failed`
-- (`detail` says why). The log also counts restarts per role, so a loop is stopped.
CREATE TABLE IF NOT EXISTS restarts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    at           REAL NOT NULL,
    project      TEXT NOT NULL,
    role         TEXT NOT NULL,
    old_session  TEXT NOT NULL,
    by_session   TEXT NOT NULL,               -- the session that asked; the same as old_session
                                              -- when a session restarts itself
    note         TEXT NOT NULL DEFAULT '',    -- what the new session is told to do first
    status       TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    detail       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_restarts_role ON restarts(project, role, at);

-- Goals: what a role works on now. Keyed by the role, not the session, so a goal stays across
-- /clear and restart. A role has one open or blocked goal at a time. `done_when` is text that a
-- reader checks; cabildo never runs it. `budget_usd` and `warned_at` are not used yet.
CREATE TABLE IF NOT EXISTS goals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project     TEXT NOT NULL,
    role        TEXT NOT NULL,
    outcome     TEXT NOT NULL,
    done_when   TEXT NOT NULL,
    set_by      TEXT NOT NULL,                -- a role key, or 'person' for the command line
    set_at      REAL NOT NULL,
    state       TEXT NOT NULL DEFAULT 'open'
                CHECK (state IN ('open', 'blocked', 'done', 'dropped')),
    state_at    REAL NOT NULL,
    result      TEXT NOT NULL DEFAULT '',
    budget_usd  REAL NOT NULL DEFAULT 0,
    warned_at   REAL NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_goals_current
    ON goals(project, role) WHERE state IN ('open', 'blocked');

CREATE TABLE IF NOT EXISTS ci_cursors (
    repo   TEXT PRIMARY KEY,                -- "<host>/<path>"
    since  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ci_events (
    repo         TEXT NOT NULL,
    pipeline_id  INTEGER NOT NULL,
    status       TEXT NOT NULL,
    reported_at  REAL NOT NULL,
    PRIMARY KEY (repo, pipeline_id, status)
);

-- An agent that called `intent_wait` already gets the outcome of that intent, so the daemon's
-- report of it must not wake the agent again. `waiting` until the wait returns, then `done`
-- (the agent has the outcome) or `timeout`. `until` ends a wait whose process died.
CREATE TABLE IF NOT EXISTS intent_waits (
    intent_id   INTEGER NOT NULL,
    session_id  TEXT NOT NULL,
    state       TEXT NOT NULL,
    until       REAL NOT NULL,
    PRIMARY KEY (intent_id, session_id)
);

-- Events that outside sources posted to a feed (feeds.py). Raw events stay here: only the digest
-- the daemon builds from them is a message. The same text within the feed's dedupe window is one
-- row with a count. A row with key '__overflow__' counts the events dropped past the row cap.
CREATE TABLE IF NOT EXISTS feed_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    project      TEXT NOT NULL,
    feed         TEXT NOT NULL,
    key          TEXT NOT NULL,
    text         TEXT NOT NULL,
    first_at     REAL NOT NULL,
    last_at      REAL NOT NULL,
    count        INTEGER NOT NULL DEFAULT 1,
    urgent       INTEGER NOT NULL DEFAULT 0,
    delivered_at REAL
);
CREATE INDEX IF NOT EXISTS idx_feed_events_open ON feed_events(project, feed, delivered_at);

-- Calls to a tool that a role offers (role_tools.py). The arguments are kept until the call ends,
-- then dropped: the row keeps their size and a hash. status: queued | waiting_person | running |
-- done | failed | refused.
CREATE TABLE IF NOT EXISTS tool_requests (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    guid          TEXT NOT NULL,
    at            REAL NOT NULL,
    caller_session TEXT NOT NULL,
    caller_role   TEXT NOT NULL,
    project       TEXT NOT NULL,
    role          TEXT NOT NULL,
    tool          TEXT NOT NULL,
    backend       TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'queued',
    args          TEXT,
    args_chars    INTEGER NOT NULL DEFAULT 0,
    args_hash     TEXT NOT NULL DEFAULT '',
    result        TEXT,
    result_chars  INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    usd           REAL,
    started_at    REAL,
    ended_at      REAL
);
CREATE INDEX IF NOT EXISTS idx_tool_requests_status ON tool_requests(status, id);
CREATE INDEX IF NOT EXISTS idx_tool_requests_day ON tool_requests(role, tool, at);

CREATE TABLE IF NOT EXISTS schedule (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    host        TEXT NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'global',
    kind        TEXT NOT NULL DEFAULT 'stop',
    label       TEXT,
    line_at     REAL NOT NULL,
    ends_at     REAL,
    created_by  TEXT,
    created_at  REAL NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_schedule_active ON schedule(host, active, line_at);

-- Per-session wind-down delivery receipts. `step` is the highest escalation
-- step this session has already been shown for this line (1=heads-up, 2=land-it,
-- 3=past-the-line); a session hears each step at most once, and a line that
-- merely persists in the same step stays silent — the same once-per-episode
-- discipline the conditions channel uses, keyed to the step instead.
CREATE TABLE IF NOT EXISTS schedule_deliveries (
    schedule_id   INTEGER NOT NULL,
    session_id    TEXT NOT NULL,
    step          INTEGER NOT NULL,
    delivered_at  REAL NOT NULL,
    PRIMARY KEY (schedule_id, session_id)
);

-- Scheduled prompts (crons.py). The cabildo-push mod writes a row when the model
-- calls CronCreate or ScheduleWakeup, and fires it into session_id when due.
--   kind         : 'cron' (cron is a 5-field expression) | 'wakeup' (one-shot)
--   next_fire_at : epoch seconds; a recurring row moves forward after each fire
CREATE TABLE IF NOT EXISTS crons (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id     TEXT NOT NULL,
    project        TEXT,
    kind           TEXT NOT NULL DEFAULT 'cron',
    cron           TEXT,
    prompt         TEXT NOT NULL,
    recurring      INTEGER NOT NULL DEFAULT 1,
    next_fire_at   REAL NOT NULL,
    created_at     REAL NOT NULL,
    last_fired_at  REAL,
    fire_count     INTEGER NOT NULL DEFAULT 0,
    reason         TEXT
);
CREATE INDEX IF NOT EXISTS idx_crons_due ON crons(session_id, next_fire_at);

-- Every fetched percent of a subscription limit. The workspace's own history keeps only recent
-- samples in the runtime directory; fitting and backtesting a forecast need all past windows.
CREATE TABLE IF NOT EXISTS plan_samples (
    account    TEXT NOT NULL,                   -- hash of the Claude config dir
    limit_key  TEXT NOT NULL,                   -- 'five_hour' or 'seven_day'
    at         REAL NOT NULL,
    percent    REAL NOT NULL,
    resets_at  REAL NOT NULL,                   -- 0 when the API gave no readable reset time
    PRIMARY KEY (account, limit_key, at)
);

-- One row per API message. Claude Code writes one transcript line per content block, each with
-- the message's usage, and a resumed session can repeat lines in another file, so summing lines
-- counts a message many times. `session_id` is the parent session for a subagent's messages.
-- One row per minute while [health] presence is on: was the human at the computer.
CREATE TABLE IF NOT EXISTS presence (
    minute   INTEGER PRIMARY KEY,               -- minutes since the epoch
    present  INTEGER NOT NULL                   -- 1 there, 0 away
);

-- The protected-time reminders already shown: one per window and day.
CREATE TABLE IF NOT EXISTS reminded (
    day     TEXT NOT NULL,
    window  TEXT NOT NULL,
    PRIMARY KEY (day, window)
);

CREATE TABLE IF NOT EXISTS usage_messages (
    message_id   TEXT PRIMARY KEY,
    ts           REAL NOT NULL,
    session_id   TEXT NOT NULL,
    agent_id     TEXT,                          -- NULL for the session's main agent
    project      TEXT NOT NULL,                 -- the transcript folder's name
    model        TEXT NOT NULL,
    input        INTEGER NOT NULL,
    output       INTEGER NOT NULL,
    cache_read   INTEGER NOT NULL,
    cache_write  INTEGER NOT NULL,        -- every cache write, both durations
    -- The 1-hour share of cache_write, and whether the reply ran in fast mode. Both are
    -- priced differently from the default, so a total that lumps them in is wrong; both
    -- default to 0, which is what every row written before this column says anyway.
    cache_write_1h INTEGER NOT NULL DEFAULT 0,
    fast         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_usage_messages_ts ON usage_messages(ts);
CREATE INDEX IF NOT EXISTS idx_usage_messages_session ON usage_messages(session_id);

-- One row per reply the gateway served: the tokens each upstream was used for.
CREATE TABLE IF NOT EXISTS gateway_usage (
    ts             REAL NOT NULL,
    upstream       TEXT NOT NULL,             -- the name in [gateway.upstream.<name>]
    model          TEXT NOT NULL,             -- the id the client asked for
    input          INTEGER NOT NULL,
    output         INTEGER NOT NULL,
    cache_read     INTEGER NOT NULL,
    cache_write    INTEGER NOT NULL,          -- every cache write, both durations
    cache_write_1h INTEGER NOT NULL,
    fast           INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gateway_usage_ts ON gateway_usage(ts);

-- How far each transcript file has been read into usage_messages.
CREATE TABLE IF NOT EXISTS usage_cursors (
    path         TEXT PRIMARY KEY,
    byte_offset  INTEGER NOT NULL
);

-- One UTC day of cost as the organization's cost API reports it: the whole organization,
-- not this machine, and only as complete as that API's data horizon. A day is `final`
-- once the horizon has passed its end, after which it is never fetched again.
CREATE TABLE IF NOT EXISTS billed_days (
    day          TEXT PRIMARY KEY,          -- YYYY-MM-DD, the bucket's UTC start
    dollars      REAL NOT NULL,
    final        INTEGER NOT NULL,
    fetched_at   REAL NOT NULL
);

-- When the cost API was last asked, and when it may be asked again. One row.
CREATE TABLE IF NOT EXISTS billed_state (
    id           INTEGER PRIMARY KEY CHECK (id = 1),
    last_ok      REAL NOT NULL DEFAULT 0,   -- a successful fetch
    next_try     REAL NOT NULL DEFAULT 0,   -- backoff: no request before this
    step         REAL NOT NULL DEFAULT 0,   -- the wait that produced next_try
    refreshed_at REAL NOT NULL DEFAULT 0,   -- the API's data horizon, as of last_ok
    error        TEXT NOT NULL DEFAULT ''   -- why the last attempt failed; '' when it did not
);
"""


# --------------------------------------------------------------------------- #
# Connection
# --------------------------------------------------------------------------- #
def connect(*, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the shared bus DB in WAL mode. ``check_same_thread=False`` is for the
    broker, which owns one connection and serialises access to it across its accept
    threads with its own lock; every other caller keeps the safe default.
    """
    p = db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p), timeout=10.0, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    _set_up(conn)
    return conn


# What SQLite answers while another connection sets up the same database. The next try succeeds.
_SET_UP_RACES = ("database is locked", "duplicate column name")

# The version of the schema this code writes, kept in the database file as ``PRAGMA user_version``.
# Raise it by one in the commit that changes ``SCHEMA`` or ``_migrate``: a database at this
# version skips both, so a change without a bump never reaches a database that already has one.
# tests/test_schema_version.py fails when they change and this number does not.
SCHEMA_VERSION = 21
FEED_MARK = "📡 feed"  # a daemon digest of outside events starts with this (feeds.py)


# The oldest ``SCHEMA_VERSION`` that can still read a database this code writes. Keep it while a
# change is additive (a new column or table); raise it to ``SCHEMA_VERSION`` for a rename, a
# dropped column, or a changed meaning. An older process then keeps working through additive
# upgrades instead of failing on every call.
SCHEMA_MIN_READER = 7


class SchemaTooNew(sqlite3.DatabaseError):
    """The database needs a newer cabildo than this one.

    A ``sqlite3.Error``, so the callers that keep going when the bus cannot be read keep going.
    """


def _stamp(conn: sqlite3.Connection) -> None:
    """Record ``SCHEMA_VERSION`` and the oldest reader in the file, never lowering what another
    process set.

    The oldest reader is in ``PRAGMA application_id``. A file that has none (0) is read as
    "needs the version it carries", which is what code before this field assumed.
    """
    conn.execute("BEGIN IMMEDIATE")
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    if conn.execute("PRAGMA application_id").fetchone()[0] < SCHEMA_MIN_READER:
        conn.execute(f"PRAGMA application_id = {SCHEMA_MIN_READER}")
    conn.commit()


def _oldest_reader(conn: sqlite3.Connection, found: int) -> int:
    """The lowest ``SCHEMA_VERSION`` that may read this file: its stamp, else its own version."""
    return conn.execute("PRAGMA application_id").fetchone()[0] or found


def _set_up(conn: sqlite3.Connection, wait_s: float = 2.0) -> None:
    """Put the database in WAL mode and bring its schema up to date.

    A database at ``SCHEMA_VERSION`` is used as it is: opening it takes no write lock. A
    database below it (a new file reads 0) gets ``SCHEMA`` and ``_migrate``, then the version.

    Connections that open a new or old database together collide (#67): SQLite refuses the
    change to WAL at once, without the busy timeout, and two of them add the same column.
    Every step is safe to repeat, because a failed migration is rolled back as a whole. A
    collision is retried for up to ``wait_s``, which is short: the per-tool hooks have 5 s.

    A database at a higher version is used as it is when its oldest reader (``SCHEMA_MIN_READER``
    of the code that wrote it) is not above ``SCHEMA_VERSION``: an additive change leaves older
    processes working.

    Raises:
        SchemaTooNew: the database needs a newer cabildo than this one. Nothing is changed, so an
            older cabildo never reads a column that a newer one renamed.
    """
    end = time.monotonic() + wait_s
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            found = conn.execute("PRAGMA user_version").fetchone()[0]
            if _oldest_reader(conn, found) > SCHEMA_VERSION:
                msg = (
                    f"the bus database is at schema {found} and needs a cabildo that reads "
                    f"schema {_oldest_reader(conn, found)}, but this one reads {SCHEMA_VERSION} "
                    f"(version {__version__}). Upgrade cabildo, then retry."
                )
                raise SchemaTooNew(msg)
            if found < SCHEMA_VERSION:
                conn.executescript(SCHEMA)
                _migrate(conn)
                _stamp(conn)
        except sqlite3.OperationalError as exc:
            if not any(race in str(exc) for race in _SET_UP_RACES) or time.monotonic() >= end:
                raise
            conn.rollback()
            time.sleep(0.01)
        else:
            return


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns to tables that already exist, and perform guarded renames.

    CREATE TABLE IF NOT EXISTS is a no-op against a live database, so a new
    column in SCHEMA silently never appears on anyone's actual bus — the schema
    would claim a shape the file doesn't have. Mostly additive; one guarded
    rename (facts→decisions, messages.origin→provenance) is included.

    It runs in one deferred transaction: a database that needs no change takes no write
    lock, and a change is committed whole, so a new column never stays without its backfill.
    """
    conn.execute("BEGIN")
    have = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)")}
    have_sessions = set(have)
    if "tag" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN tag TEXT")
    if "client" not in have:
        # NOT NULL DEFAULT backfills every existing row to 'claude' in place:
        # before this migration the bus only ever held Claude sessions.
        conn.execute("ALTER TABLE sessions ADD COLUMN client TEXT NOT NULL DEFAULT 'claude'")
    if "model" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN model TEXT")
    if "role" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN role TEXT")
    if "responsibilities" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN responsibilities TEXT")
    if "time_injected_at" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN time_injected_at REAL")
    if "heartbeat_at" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN heartbeat_at REAL")
    if "context_warned_at" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN context_warned_at REAL")
    if "wrote_at" not in have:
        # When the session last ran a tool that writes files (#56). Existing rows are
        # backfilled to "wrote when last seen", so the guard treats today's sessions as it did
        # before; a session that starts after this only counts once it writes.
        conn.execute("ALTER TABLE sessions ADD COLUMN wrote_at REAL")
        conn.execute("UPDATE sessions SET wrote_at=last_seen_at")
    if "owner_pid" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN owner_pid INTEGER")
        # One-time backfill, right after the column appears: every pre-existing
        # session's lifecycle was owned by its claude_pid, so the generic
        # owner_pid path sees exactly the identity the old claude_pid path saw.
        # Guarded by the "not in have" check so it runs once, not on every open;
        # a fresh DB has no rows and this is a harmless no-op there.
        conn.execute("UPDATE sessions SET owner_pid=claude_pid WHERE owner_pid IS NULL")
    if "label" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN label TEXT")
    if "label_source" not in have:
        conn.execute("ALTER TABLE sessions ADD COLUMN label_source TEXT")
    # Unconditional: the columns now exist either way (fresh via SCHEMA, old via
    # the ALTERs above), and this is the only place it is safe to index them.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_tag ON sessions(tag)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sessions_owner_pid ON sessions(owner_pid)")

    have = {r["name"] for r in conn.execute("PRAGMA table_info(intents)")}
    if "lane" not in have:
        conn.execute("ALTER TABLE intents ADD COLUMN lane TEXT")
    if "priority" not in have:
        conn.execute("ALTER TABLE intents ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    if "priority_by" not in have:
        conn.execute("ALTER TABLE intents ADD COLUMN priority_by TEXT")
    if "priority_at" not in have:
        conn.execute("ALTER TABLE intents ADD COLUMN priority_at REAL")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_intents_pending ON intents(status, priority DESC, id)"
    )

    have = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    if "origin" in have and "provenance" not in have:
        conn.execute("ALTER TABLE messages RENAME COLUMN origin TO provenance")
    elif "provenance" not in have:
        conn.execute("ALTER TABLE messages ADD COLUMN provenance TEXT NOT NULL DEFAULT 'local'")
    # Re-fetch after potential rename so guid check sees the current columns.
    have = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    if "guid" not in have:
        conn.execute("ALTER TABLE messages ADD COLUMN guid TEXT")
        # Backfill every pre-existing row with a stable guid so cross-machine
        # dedup has something to key on for history, not just new messages. One
        # time, guarded by "not in have"; a fresh DB has no rows and skips it.
        for r in conn.execute("SELECT id FROM messages WHERE guid IS NULL").fetchall():
            conn.execute("UPDATE messages SET guid=? WHERE id=?", (uuid.uuid4().hex, r["id"]))
    if "received_at" not in have:
        conn.execute("ALTER TABLE messages ADD COLUMN received_at REAL")
    # Unconditional (fresh via SCHEMA, old via the ALTER above): the only safe
    # place to index the column. UNIQUE is what makes post_message idempotent by
    # guid; SQLite treats NULLs as distinct, so it tolerates any un-backfilled row.
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_guid ON messages(guid)")

    # Rename the facts table to decisions (one-time, guarded).
    tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "facts" in tables and "decisions" not in tables:
        conn.execute("ALTER TABLE facts RENAME TO decisions")

    # topics.gated: new column on an existing table (issue #26). Default 0 keeps
    # every existing topic open-join; the grants layer gates only what is flagged.
    have = {r["name"] for r in conn.execute("PRAGMA table_info(topics)")}
    if "gated" not in have:
        conn.execute("ALTER TABLE topics ADD COLUMN gated INTEGER NOT NULL DEFAULT 0")
    if "scope" not in have:
        # One-time backfill from the old name prefixes. Other channels synced to
        # every paired peer before, so they stay 'shared'; #general and workspace
        # channels become 'local' ([chat] share_general turns #general back on).
        conn.execute("ALTER TABLE topics ADD COLUMN scope TEXT NOT NULL DEFAULT 'local'")
        conn.execute(
            "UPDATE topics SET scope='project', project=COALESCE(project, substr(name, 6)) "
            "WHERE name LIKE 'proj:%'"
        )
        conn.execute(
            "UPDATE topics SET scope='shared' "
            "WHERE name NOT LIKE 'proj:%' AND name NOT LIKE 'ws:%' AND name<>?",
            (DEFAULT_TOPIC,),
        )
    if "folder" not in have:
        conn.execute("ALTER TABLE topics ADD COLUMN folder TEXT")
    have_subs = {r["name"] for r in conn.execute("PRAGMA table_info(subscriptions)")}
    if "how" not in have_subs:
        conn.execute("ALTER TABLE subscriptions ADD COLUMN how TEXT NOT NULL DEFAULT 'joined'")
        conn.execute("UPDATE subscriptions SET how='project' WHERE topic LIKE 'proj:%'")
        conn.execute("UPDATE subscriptions SET how='folder' WHERE topic LIKE 'ws:%'")

    have_messages = {r["name"] for r in conn.execute("PRAGMA table_info(messages)")}
    if "to_role" not in have_messages:
        conn.execute("ALTER TABLE messages ADD COLUMN to_role TEXT")
    if "reply_to" not in have_messages:
        conn.execute("ALTER TABLE messages ADD COLUMN reply_to TEXT")
    if "auto" not in have_messages:
        conn.execute("ALTER TABLE messages ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_to_role ON messages(to_role)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_reply_to ON messages(reply_to)")
    have_deliveries = {r["name"] for r in conn.execute("PRAGMA table_info(deliveries)")}
    if "whole" not in have_deliveries:
        conn.execute("ALTER TABLE deliveries ADD COLUMN whole INTEGER NOT NULL DEFAULT 0")

    if "quota_kind" not in have_sessions:
        conn.execute("ALTER TABLE sessions ADD COLUMN quota_kind TEXT")
        conn.execute("ALTER TABLE sessions ADD COLUMN quota_resets_at REAL")
    have_notes = {r["name"] for r in conn.execute("PRAGMA table_info(session_notes)")}
    if "source" not in have_notes:
        conn.execute("ALTER TABLE session_notes ADD COLUMN source TEXT NOT NULL DEFAULT 'agent'")

    # The two columns a dollar figure needs that a plain token count does not. Rows written
    # before them read as 0, which is what they were: Claude Code wrote 5-minute cache
    # entries at standard speed, so the default is the truth for them, not a placeholder.
    have_usage = {r["name"] for r in conn.execute("PRAGMA table_info(usage_messages)")}
    if "cache_write_1h" not in have_usage:
        conn.execute(
            "ALTER TABLE usage_messages ADD COLUMN cache_write_1h INTEGER NOT NULL DEFAULT 0"
        )
    if "fast" not in have_usage:
        conn.execute("ALTER TABLE usage_messages ADD COLUMN fast INTEGER NOT NULL DEFAULT 0")

    conn.commit()

    life = {r["name"] for r in conn.execute("PRAGMA table_info(life_sessions)")}
    for column, kind in (
        ("role", "TEXT NOT NULL DEFAULT ''"),
        ("waits_for", "TEXT NOT NULL DEFAULT ''"),
        ("waits_since", "REAL"),
        ("told_at", "REAL"),
        ("interrupted_at", "REAL"),
        ("stuck_at", "REAL"),
    ):
        if column not in life:
            conn.execute(f"ALTER TABLE life_sessions ADD COLUMN {column} {kind}")
    from . import lifetime_store  # here: lifetime_store's imports come back to this module

    lifetime_store.import_in_use(conn)
    tree = {r["name"] for r in conn.execute("PRAGMA table_info(conversations)")}
    if "creator" not in tree:
        for column, kind in (
            ("creator", "TEXT NOT NULL DEFAULT ''"),
            ("keep", "INTEGER NOT NULL DEFAULT 0"),
            ("deleted_at", "REAL"),
        ):
            conn.execute(f"ALTER TABLE conversations ADD COLUMN {column} {kind}")
        lifetime_store.import_spawns(conn)
    conn.commit()


def _now() -> float:
    return time.time()


def log_tag_change(
    conn: sqlite3.Connection,
    meta_key: str,
    session_ids: Sequence[str],
    tag: str,
    op: Literal["add", "remove"],
    by_session: str | None = None,
) -> None:
    """Append one tag change to the audit table."""
    conn.execute(
        "INSERT INTO session_tags(at, meta_key, session_ids, tag, op, by_session) "
        "VALUES (?,?,?,?,?,?)",
        (time.time(), meta_key, json.dumps(list(session_ids)), tag, op, by_session),
    )
    conn.commit()


RESTART_WINDOW = 3600.0  # seconds counted by ``restarts_since``
RESTART_STALE = 300.0  # a restart still ``running`` after this long is taken as failed


def log_restart(
    conn: sqlite3.Connection, project: str, role: str, old_session: str, by_session: str, note: str
) -> int:
    """Append a restart in state ``running`` and return its id."""
    cur = conn.execute(
        "INSERT INTO restarts(at, project, role, old_session, by_session, note) "
        "VALUES (?,?,?,?,?,?)",
        (time.time(), role_key(project), role_key(role), old_session, by_session, note),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def finish_restart(
    conn: sqlite3.Connection, restart_id: int, status: str, detail: str = ""
) -> None:
    """Mark a restart ``done`` or ``failed``."""
    conn.execute("UPDATE restarts SET status=?, detail=? WHERE id=?", (status, detail, restart_id))
    conn.commit()


def restarts_since(
    conn: sqlite3.Connection, project: str, role: str, now: float | None = None
) -> int:
    """How many restarts of a role were asked for in the last ``RESTART_WINDOW`` seconds."""
    since = (time.time() if now is None else now) - RESTART_WINDOW
    return conn.execute(
        "SELECT COUNT(*) FROM restarts WHERE project=? AND role=? AND at>=?",
        (role_key(project), role_key(role), since),
    ).fetchone()[0]


def restarting(conn: sqlite3.Connection, project: str, now: float | None = None) -> set[str]:
    """The roles of a project with a restart in progress: the new session is not started yet."""
    since = (time.time() if now is None else now) - RESTART_STALE
    return {
        r["role"]
        for r in conn.execute(
            "SELECT DISTINCT role FROM restarts WHERE project=? AND status='running' AND at>=?",
            (role_key(project), since),
        )
    }


def tags_of(conn: sqlite3.Connection, session_id: str) -> frozenset[str]:
    """The tags a session holds now, lower case, replayed from the audit table.

    A conversation continued under a new id keeps its tags: the match is on any id of the chain.
    """
    state: dict[str, bool] = {}
    for r in conn.execute(
        "SELECT tag, op FROM session_tags WHERE session_ids LIKE ? ORDER BY id",
        (f'%"{session_id}"%',),
    ):
        state[r["tag"].casefold()] = r["op"] == "add"
    return frozenset(t for t, on in state.items() if on)


def role_key(role: str) -> str:
    """The form of a role that questions compare on: spaces trimmed, ASCII letters
    lowercased. It mirrors SQLite ``lower(trim(x))`` exactly, so the Python and
    SQL sides of a role match never disagree on non-ASCII letters or tabs.
    """
    return "".join(c.lower() if c.isascii() else c for c in role.strip(" "))


def tag_roles(conn: sqlite3.Connection, session_id: str) -> dict[str, str]:
    """The roles a session holds by tag: each tag that names a ``[roles]`` entry, or an instance
    of one (``researcher:onebit`` for a role that sets ``per``).

    Maps the role key to the roster text. Reads the config only when the session has tags.
    """
    tags = tags_of(conn, session_id)
    if not tags:
        return {}
    from . import config

    row = get_session(conn, session_id)
    if row is None:
        return {}
    out: dict[str, str] = {}
    for key in sorted(role_key(t) for t in tags):
        spec = config.resolve_role(key, row["cwd"], row["project_name"])
        if spec is not None:
            out[key] = spec.text
    return out


def held_roles(conn: sqlite3.Connection, session_id: str) -> frozenset[str]:
    """Every role a session holds, as role keys: the one set by ``set_role`` plus the tags that
    name a ``[roles]`` entry.
    """
    row = get_session(conn, session_id)
    held = set(tag_roles(conn, session_id))
    if row is not None and row["role"] and role_key(row["role"]):
        held.add(role_key(row["role"]))
    return frozenset(held)


def dest_label(m: dict[str, Any]) -> str:
    """Where a message was addressed: ``DM``, ``role:<role>`` or ``#<topic>``."""
    if m.get("to_session"):
        return "DM"
    if m.get("to_role"):
        return f"role:{m['to_role']}"
    return f"#{m['topic']}"


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
Scope = Literal["local", "project", "shared"]
SCOPES: tuple[Scope, ...] = ("local", "project", "shared")


@dataclasses.dataclass(frozen=True)
class Channel:
    """One row of ``topics``: where messages go, and which paired machines get them."""

    name: str
    scope: Scope
    project: str | None  # the project key; set when ``scope`` is ``project``
    gated: bool
    folder: str | None = None


def implied_scope(name: str) -> tuple[Scope, str | None]:
    """The scope and project key a channel named ``name`` gets when nothing else says.

    Only a ``proj:<name>`` channel gets ``project``; every other name is ``local``.
    """
    if name.startswith("proj:"):
        return "project", name[len("proj:") :].strip().lower() or None
    return "local", None


def ensure_topic(
    conn: sqlite3.Connection,
    name: str,
    project: str | None = None,
    created_by: str | None = None,
    *,
    scope: Scope = "local",
    folder: str | None = None,
) -> None:
    """Create the channel ``name`` if it is missing. An existing row is left as it is."""
    conn.execute(
        "INSERT OR IGNORE INTO topics(name, project, created_by, created_at, scope, folder) "
        "VALUES (?,?,?,?,?,?)",
        (name, project, created_by, _now(), scope, folder),
    )


def channel(conn: sqlite3.Connection, name: str) -> Channel | None:
    """The channel ``name``, or None when no such row exists."""
    r = conn.execute(
        "SELECT name, scope, project, gated, folder FROM topics WHERE name=?", (name,)
    ).fetchone()
    if r is None:
        return None
    scope = r["scope"] if r["scope"] in SCOPES else "local"
    return Channel(r["name"], scope, r["project"], bool(r["gated"]), r["folder"])


def subscribe(conn: sqlite3.Connection, session_id: str, topic: str, how: str = "joined") -> None:
    conn.execute(
        "INSERT OR IGNORE INTO subscriptions(session_id, topic, joined_at, how) VALUES (?,?,?,?)",
        (session_id, topic, _now(), how),
    )


def unsubscribe(conn: sqlite3.Connection, session_id: str, topic: str) -> None:
    conn.execute("DELETE FROM subscriptions WHERE session_id=? AND topic=?", (session_id, topic))


def project_topic(project_name: str) -> str:
    return f"proj:{project_name}"


def register_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    cwd: str | None = None,
    project: str | None = None,
    project_name: str | None = None,
    claude_pid: int | None = None,
    tag: str | None = None,
    client: str | None = None,
    owner_pid: int | None = None,
) -> None:
    """Idempotent upsert of a session + its default subscriptions. Called from
    the SessionStart hook (authoritative session_id) and, defensively, from the
    MCP server. Only overwrites columns we were actually given.

    `client` names the owning agent runtime ('claude', 'codex', ...) and
    `owner_pid` the OS pid whose death retires the session. When `owner_pid` is
    not given it mirrors `claude_pid`, so existing Claude callers (the hooks)
    get the generic lifecycle for free without passing anything new. `client`
    left None preserves an existing row's value (a re-register never downgrades
    a 'codex' row to 'claude') and defaults to 'claude' only on first insert.
    """
    now = _now()
    if owner_pid is None:
        owner_pid = claude_pid
    row = conn.execute(
        "SELECT session_id, project_name FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    old_pname = (row["project_name"] if row else None) or None
    if row is None:
        conn.execute(
            "INSERT INTO sessions(session_id, cwd, project, project_name, claude_pid, "
            "tag, client, owner_pid, status, created_at, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?, 'active', ?, ?)",
            (
                session_id,
                cwd,
                project,
                project_name,
                claude_pid,
                tag,
                client or "claude",
                owner_pid,
                now,
                now,
            ),
        )
    else:
        conn.execute(
            "UPDATE sessions SET "
            "cwd=COALESCE(?,cwd), project=COALESCE(?,project), "
            "project_name=COALESCE(?,project_name), claude_pid=COALESCE(?,claude_pid), "
            "tag=COALESCE(?,tag), client=COALESCE(?,client), owner_pid=COALESCE(?,owner_pid), "
            "status='active', last_seen_at=? WHERE session_id=?",
            (cwd, project, project_name, claude_pid, tag, client, owner_pid, now, session_id),
        )
    if tag:
        # Close the loop with the spawn ledger: the daemon recorded this tag
        # before the child existed; the child's registration is what proves the
        # launch actually became an agent.
        conn.execute(
            "UPDATE spawns SET session_id=?, status='registered' "
            "WHERE tag=? AND session_id IS NULL",
            (session_id, tag),
        )
    _sync_derived_memberships(conn, session_id, cwd, old_pname, project_name or old_pname)
    conn.commit()


def _sync_derived_memberships(
    conn: sqlite3.Connection,
    session_id: str,
    cwd: str | None,
    old_pname: str | None,
    new_pname: str | None,
) -> None:
    """Recompute the channels a session is in because of its session row.

    These are the ``general`` room, its ``project`` channel, and the ``folder``
    channel of each workspace that contains its cwd. A channel the session joined
    with ``join_topic`` (``how='joined'``) is never touched here.
    """
    # An agent's home is its OWN project channel (isolation by default) plus one
    # chatroom, #general, which every session joins: the project channel is for
    # the repo, the room is for the swarm, across projects. [chat] room renames
    # it; an empty room turns the auto-join off.
    ensure_topic(conn, DEFAULT_TOPIC)  # keep the room available to join
    _join_room(conn, session_id)
    _join_workspaces(conn, session_id)
    # Reconcile a project change: a reused session that moved to a new project
    # must stop delivering into its former proj: channel (issue #26, leak #3).
    if old_pname and new_pname and old_pname.strip().lower() != new_pname.strip().lower():
        unsubscribe(conn, session_id, project_topic(old_pname))
    if new_pname:
        # A catch-all name (self/tmp/a home dir) marked `[project.<name>].isolated`
        # gets NO shared room — agents there are DM-only (issue #26, leak #2).
        try:
            from . import config

            isolated = config.project_isolated_setting(cwd, new_pname)
            if isolated is None:  # not decided in config: a folder that is no project is isolated
                from .context import is_catch_all

                row = conn.execute(
                    "SELECT project FROM sessions WHERE session_id=?", (session_id,)
                ).fetchone()
                isolated = is_catch_all(row["project"] if row else None)
        except Exception:  # config is advisory; its failure must not block a session
            isolated = False
        pt = project_topic(new_pname)
        if isolated:
            unsubscribe(conn, session_id, pt)
        else:
            key = new_pname.strip().lower()
            ensure_topic(conn, pt, project=key, created_by=session_id, scope="project")
            subscribe(conn, session_id, pt, how="project")


def _join_room(conn: sqlite3.Connection, session_id: str) -> None:
    """Put a session in the chatroom. Best-effort: it never blocks a session starting.
    Isolated projects join too: a catch-all folder like a home directory is exactly
    where the room is the only way to be reached.
    """
    try:
        from . import config

        name = config.chat_room()
        if name:
            ensure_topic(conn, name, created_by=session_id)
            # The config decides, every time: flipping [chat] share_general applies
            # at the next session start without a migration.
            share = "share" if config.share_general() else "unshare"
            with contextlib.suppress(ImportError):  # only the scope needs musil (REL-13)
                from . import rooms

                rooms.apply(conn, name, share, now=_now())
            subscribe(conn, session_id, name)
    except Exception:
        pass


def workspace_topic(path: str) -> str:
    """The room of the workspace at ``path``: its folder name plus a short hash of
    the full path, so two folders both named ``api`` stay two rooms.
    """
    name = "".join(c if c.isalnum() or c in "-_." else "-" for c in os.path.basename(path))
    digest = hashlib.sha1(path.encode()).hexdigest()[:6]  # noqa: S324 - a name, not security
    return f"ws:{name or 'root'}-{digest}"


def _contains(folder: str, cwd: str) -> bool:
    return cwd == folder or cwd.startswith(folder.rstrip("/") + "/")


def _join_workspaces(conn: sqlite3.Connection, session_id: str) -> None:
    """Join every workspace room whose folder contains this session's cwd.

    All of them, not only the innermost: that is what the app's "subfolders"
    scope shows. A paired machine's session is skipped (its cwd is another
    machine's, and the pairing is already the consent).
    """
    row = conn.execute(
        "SELECT cwd, client FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if row is None or not row["cwd"] or str(row["client"] or "").startswith(REMOTE_PREFIX):
        return
    cwd = os.path.realpath(str(row["cwd"]))
    # A session that moved out of a workspace folder leaves its folder channel.
    conn.execute("DELETE FROM subscriptions WHERE session_id=? AND how='folder'", (session_id,))
    for w in conn.execute("SELECT path FROM workspaces").fetchall():
        if _contains(w["path"], cwd):
            topic = workspace_topic(w["path"])
            ensure_topic(conn, topic, created_by=session_id, folder=w["path"])
            subscribe(conn, session_id, topic, how="folder")


def register_workspace(conn: sqlite3.Connection, path: str) -> str:
    """Record ``path`` as a workspace and put its running sessions in its room.

    Returns the room name. Called by the workspace app when it starts.
    """
    path = os.path.realpath(path)
    now = _now()
    conn.execute(
        "INSERT INTO workspaces(path, created_at, last_seen) VALUES (?,?,?) "
        "ON CONFLICT(path) DO UPDATE SET last_seen=excluded.last_seen",
        (path, now, now),
    )
    ensure_topic(conn, workspace_topic(path), folder=path)
    for r in conn.execute(
        "SELECT session_id FROM sessions WHERE status='active' AND last_seen_at>=?",
        (now - ACTIVE_WINDOW,),
    ).fetchall():
        _join_workspaces(conn, r["session_id"])
    conn.commit()
    return workspace_topic(path)


def forget_workspace(conn: sqlite3.Connection, path: str) -> bool:
    """Drop the workspace at ``path`` and empty its room. False if it was not one."""
    path = os.path.realpath(path)
    cur = conn.execute("DELETE FROM workspaces WHERE path=?", (path,))
    conn.execute("DELETE FROM subscriptions WHERE topic=?", (workspace_topic(path),))
    conn.commit()
    return cur.rowcount == 1


def join_room_all(conn: sqlite3.Connection) -> int:
    """Subscribe this machine's live sessions to the chatroom, so sessions that were
    open before an upgrade are in it. Returns how many sessions were subscribed.
    """
    rows = conn.execute(
        "SELECT session_id FROM sessions WHERE status='active' AND owner_pid IS NOT NULL "
        "AND client NOT LIKE ? AND last_seen_at>=?",
        (REMOTE_PREFIX + "%", _now() - ACTIVE_WINDOW),
    ).fetchall()
    for r in rows:
        _join_room(conn, r["session_id"])
    conn.commit()
    return len(rows)


def put_mcp_server(conn: sqlite3.Connection, pid: int, start: str, version: str) -> None:
    """Record the version that the MCP server ``pid`` runs."""
    conn.execute("DELETE FROM mcp_servers WHERE pid=?", (pid,))
    conn.execute(
        "INSERT INTO mcp_servers (pid, start, version) VALUES (?,?,?)", (pid, start, version)
    )
    conn.commit()


def mcp_server_version(conn: sqlite3.Connection, pid: int, start: str) -> str:
    """The version the MCP server ``pid`` wrote, or ``""``."""
    row = conn.execute(
        "SELECT version FROM mcp_servers WHERE pid=? AND start=?", (pid, start)
    ).fetchone()
    return row["version"] if row else ""


def touch(conn: sqlite3.Connection, session_id: str, cwd: str | None = None) -> None:
    """Mark the session live. ``cwd``, when the hook has it, refreshes the stored folder, so
    a session that ``cd``-ed out of a checkout stops counting as sharing it (#54).
    """
    conn.execute(
        "UPDATE sessions SET last_seen_at=?, status='active', cwd=COALESCE(?,cwd) "
        "WHERE session_id=?",
        (_now(), cwd, session_id),
    )
    conn.commit()


def mark_wrote(conn: sqlite3.Connection, session_id: str) -> None:
    """Record that the session just ran a tool that writes files. Until it does, the shared
    checkout guard does not count it as someone whose work a git command could reach (#56).
    """
    conn.execute("UPDATE sessions SET wrote_at=? WHERE session_id=?", (_now(), session_id))
    conn.commit()


def _throttle_due(conn: sqlite3.Connection, session_id: str, column: str, interval: float) -> bool:
    """Shared check-and-set behind the per-session time throttles. True if at least
    ``interval`` seconds have passed since ``column`` was last stamped for this
    session, writing ``now`` into it when so. The caller acts iff this returns True,
    so the stamp and the action can't drift apart.

    An unknown session, or ``interval`` <= 0, returns False without stamping — the
    first is nothing to key on, the second is the feature's "off" setting. ``column``
    is a fixed internal identifier, never caller input, so it is safe to interpolate.
    """
    if interval <= 0:
        return False
    row = conn.execute(
        f"SELECT {column} FROM sessions WHERE session_id=?", (session_id,)
    ).fetchone()
    if row is None:
        return False
    now = _now()
    last = row[column]
    if last is not None and now - last < interval:
        return False
    conn.execute(f"UPDATE sessions SET {column}=? WHERE session_id=?", (now, session_id))
    conn.commit()
    return True


def timeline_due(conn: sqlite3.Connection, session_id: str, interval: float) -> bool:
    """True (once per ``interval``) when the mid-turn wall-clock timeline line is
    due for this session; see notify.timeline_text. Stamps ``time_injected_at``.
    """
    return _throttle_due(conn, session_id, "time_injected_at", interval)


def heartbeat_due(conn: sqlite3.Connection, session_id: str, interval: float) -> bool:
    """True (once per ``interval``) when the at-idle Stop-hook heartbeat nudge is
    due for this session; see notify.heartbeat_reason. Stamps ``heartbeat_at``.
    """
    return _throttle_due(conn, session_id, "heartbeat_at", interval)


def context_warning_due(conn: sqlite3.Connection, session_id: str, interval: float) -> bool:
    """True (once per ``interval``) when the large-context warning is due for this session; see
    notify.context_text. Stamps ``context_warned_at``.
    """
    return _throttle_due(conn, session_id, "context_warned_at", interval)


def end_session(conn: sqlite3.Connection, session_id: str) -> None:
    conn.execute(
        "UPDATE sessions SET status='ended', last_seen_at=? WHERE session_id=?",
        (_now(), session_id),
    )
    # Drop this session's advisory claims so nothing it held blocks others.
    conn.execute("DELETE FROM claims WHERE holder_session=?", (session_id,))
    # A spawned agent that ends cleanly closes its ledger row, freeing its slot
    # under the fleet cap without waiting for a PID liveness sweep.
    conn.execute(
        "UPDATE spawns SET status='ended', ended_at=? "
        "WHERE session_id=? AND status IN ('launched','registered')",
        (_now(), session_id),
    )
    conn.commit()


def set_handle(conn: sqlite3.Connection, session_id: str, handle: str) -> None:
    conn.execute(
        "UPDATE sessions SET handle=?, last_seen_at=? WHERE session_id=?",
        (handle, _now(), session_id),
    )
    conn.commit()


def write_role(
    conn: sqlite3.Connection,
    session_id: str,
    role: str | None,
    responsibilities: str | None = None,
) -> None:
    """Write a role on the bus row and on the open session. The caller commits."""
    from . import lifetime_store  # here: lifetime_store's imports come back to this module

    conn.execute(
        "UPDATE sessions SET role=?, responsibilities=?, last_seen_at=? WHERE session_id=?",
        (role, responsibilities if role else None, _now(), session_id),
    )
    lifetime_store.put_role(conn, session_id, role)


def set_role(
    conn: sqlite3.Connection,
    session_id: str,
    role: str | None,
    responsibilities: str | None = None,
) -> None:
    """Set (or clear) this session's role and its responsibilities, with no limit check.
    Passing role=None clears both. Callers resolve the roster default for
    `responsibilities` before calling; this writes exactly what it is given.
    Use ``take_role`` for a role that may be full.
    """
    write_role(conn, session_id, role, responsibilities)
    conn.commit()


def _linked(conn: sqlite3.Connection, a: str, b: str) -> bool:
    """Whether two session ids are one conversation, by a tag row that names both."""
    return (
        conn.execute(
            "SELECT 1 FROM session_tags WHERE session_ids LIKE ? AND session_ids LIKE ? LIMIT 1",
            (f'%"{a}"%', f'%"{b}"%'),
        ).fetchone()
        is not None
    )


def in_group(r: sqlite3.Row, group: str, key: str) -> bool:
    """Whether session ``r`` is below ``group`` and takes ``key`` from the config file there.

    ``group`` is the folder of the config file that writes a role (``Role.group``). A session of
    another project counts with it when its folder is below ``group`` and its own role of that name
    comes from the same file, so a role a parent folder writes has one count for the whole tree.
    """
    from . import config

    cwd = os.path.realpath(r["cwd"] or "")
    if not group or not (cwd == group or cwd.startswith(group.rstrip("/") + "/")):
        return False
    spec = config.resolve_role(key, cwd, r["project_name"])
    return spec is not None and spec.group == group


def _seated_roles(conn: sqlite3.Connection, r: sqlite3.Row, now: float) -> frozenset[str]:
    """The roles that count against ``max`` for session ``r``: none when it does not run."""
    from . import lifetime_store  # here: lifetime_store's imports come back to this module

    sid = r["session_id"]
    seen_lately = r["status"] == "active" and r["last_seen_at"] >= now - ACTIVE_WINDOW
    life = lifetime_store.latest(conn, sid)
    if life is None:
        up, role = seen_lately, r["role"]
    else:
        role = life["role"]
        up = life["ended_at"] is None and (
            lifetime_store.process_runs(conn, life, r["client"]) if life["pid"] else seen_lately
        )
    if not up:
        return frozenset()
    held = set(tag_roles(conn, sid))
    if role and role_key(role):
        held.add(role_key(role))
    return frozenset(held)


def role_holders(
    conn: sqlite3.Connection,
    role: str,
    project_name: str,
    ids: Iterable[str] = (),
    group: str = "",
) -> list[sqlite3.Row]:
    """Running sessions on this machine that hold ``role`` in a project, one per conversation.

    The role is the one on the open session in ``life_sessions``, however long the session has
    been quiet. A session with no row there (no hooks) counts while it was seen lately, with
    the role the bus has. An ended session holds none (LIFE-1).

    A session in ``ids``, or in the same conversation as one, is left out: it is the one asking.
    With ``group`` (``Role.group``), sessions of other projects below that folder count too when
    they take the role from the same config file.
    """
    key, project = role_key(role), role_key(project_name)
    mine = set(ids)
    out: list[sqlite3.Row] = []
    now = _now()
    for r in conn.execute(
        "SELECT * FROM sessions WHERE status='active' OR session_id IN "
        "(SELECT conversation FROM life_sessions WHERE ended_at IS NULL) "
        "ORDER BY last_seen_at DESC"
    ).fetchall():
        sid = r["session_id"]
        if str(r["client"] or "").startswith(REMOTE_PREFIX) or (
            role_key(r["project_name"] or "") != project and not in_group(r, group, key)
        ):
            continue
        if sid in mine or any(_linked(conn, sid, m) for m in mine):
            continue
        if key not in _seated_roles(conn, r, now) or any(
            _linked(conn, sid, o["session_id"]) for o in out
        ):
            continue
        out.append(r)
    return out


def role_refusal(
    conn: sqlite3.Connection,
    role: str,
    cwd: str | None,
    project_name: str | None,
    ids: Iterable[str] = (),
) -> str | None:
    """Why the conversation ``ids`` may not take ``role``, or None when it may.

    A role refuses only when ``[roles]`` gives it a ``max`` and that many other live
    conversations already hold it.
    """
    from . import config

    spec = config.resolve_role(role, cwd, project_name)
    if spec is None or spec.max == 0 or not project_name:
        return None
    holders = role_holders(conn, role, project_name, ids, spec.group)
    if len(holders) < spec.max:
        return None
    names = ", ".join(display_name(h) for h in holders)
    return (
        f"role '{spec.name}' is full ({spec.max}), held by {names}. "
        "Ask the holder to give it up, or have a person tag you."
    )


CLEAR_WINDOW = 600.0  # seconds: the session that /clear replaced was seen this recently


def replaced_session(
    conn: sqlite3.Connection, session_id: str, claude_pid: int, now: float | None = None
) -> sqlite3.Row | None:
    """The session that held a role in the same Claude process just before ``session_id``.

    ``/clear`` gives the same process a new session id and links the two nowhere else, so the
    process id is the link. A process id that is 0 (unknown) links nothing.
    """
    if claude_pid <= 0:
        return None
    return conn.execute(
        "SELECT * FROM sessions WHERE claude_pid=? AND session_id<>? AND COALESCE(role,'')<>'' "
        "AND last_seen_at >= ? ORDER BY last_seen_at DESC LIMIT 1",
        (claude_pid, session_id, (_now() if now is None else now) - CLEAR_WINDOW),
    ).fetchone()


def take_role(
    conn: sqlite3.Connection,
    session_id: str,
    role: str,
    responsibilities: str | None = None,
) -> str | None:
    """Give a session a role, unless the role is full. Returns the refusal, or None when taken.

    The check and the write share one write transaction, so two sessions taking a
    singleton at once cannot both win (``role_seats``).
    """
    from . import role_seats  # here: it imports musil (REL-13)

    return role_seats.take(conn, session_id, role, responsibilities)


def role_instances(
    conn: sqlite3.Connection, name: str, project_name: str, group: str = ""
) -> list[str]:
    """The keys ``name:value`` that live sessions of a project hold, sorted.

    Only sessions seen lately count, as in ``role_holders``, which also says what ``group`` adds.
    """
    prefix, project = role_key(name) + ":", role_key(project_name)
    found = {
        k
        for r in active_sessions(conn)
        if role_key(r["project_name"] or "") == project or in_group(r, group, role_key(name))
        for k in held_roles(conn, r["session_id"])
        if k.startswith(prefix)
    }
    return sorted(found)


def agents_with_role(
    conn: sqlite3.Connection, role: str, project: str | None = None, exclude: str | None = None
) -> list[sqlite3.Row]:
    """Active sessions that hold `role` (case-insensitive), by ``set_role`` or by a
    tag that names it, most recently seen first. The routing primitive: 'who on the bus owns this?'.
    """
    key = role_key(role)
    return [
        r
        for r in active_sessions(conn, project=project, exclude=exclude)
        if key in held_roles(conn, r["session_id"])
    ]


def post_to_role_holders(
    conn: sqlite3.Connection,
    role: str,
    *,
    from_session: str,
    from_handle: str | None,
    body: str,
    project: str | None,
    urgent: bool,
    may_reach: Callable[[sqlite3.Row], bool],
) -> list[tuple[sqlite3.Row, int]]:
    """Send one DM to every active session that holds ``role``, in one write transaction.

    Nobody can change a role between the read of the holders and the last DM, so no DM goes
    to a session that dropped the role. The sender is left out, and so is a session that
    ``may_reach`` refuses. Returns each recipient with the id of its message.
    """
    conn.commit()  # BEGIN fails inside a transaction
    conn.execute("BEGIN IMMEDIATE")
    try:
        sent = [
            (
                r,
                post_message(
                    conn,
                    from_session=from_session,
                    from_handle=from_handle,
                    body=body,
                    to_session=r["session_id"],
                    project=project,
                    urgent=urgent,
                    commit=False,
                ),
            )
            for r in agents_with_role(conn, role, exclude=from_session)
            if may_reach(r)
        ]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return sent


def get_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()


def session_has_process(conn: sqlite3.Connection, session_id: str) -> bool | None:
    """Return whether a session has a live Claude process.

    Returns None for remote sessions (client starts with REMOTE_PREFIX) and
    pseudo-sessions (owner_pid is None). Returns True or False for local sessions.
    """
    row = get_session(conn, session_id)
    if row is None:
        return None
    if str(row["client"] or "").startswith(REMOTE_PREFIX) or row["owner_pid"] is None:
        return None
    from . import procs  # local: avoid circular import at module level

    claude_pid = row["claude_pid"]
    return procs._alive(int(claude_pid)) if claude_pid else False


def session_for_tag(conn: sqlite3.Connection, tag: str) -> str | None:
    """Resolve identity from the env tag a spawned agent was born with. Exact,
    unlike the PID walk: a spawned `claude -p` is not a terminal's descendant,
    and the ancestor search happily finds somebody else's claude.
    """
    if not tag:
        return None
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE tag=? ORDER BY last_seen_at DESC LIMIT 1",
        (tag,),
    ).fetchone()
    return row["session_id"] if row else None


def session_for_pid(conn: sqlite3.Connection, claude_pid: int) -> str | None:
    """Reverse the rendezvous: given the resolved claude PID, return the
    session_id the SessionStart hook bound to it (most-recently-seen wins).

    The bus row names one process, so ``life_processes`` is read first: a conversation that two
    processes run is found by each of them. A temporary ``pid-`` row, made before the hook ran,
    never wins over the row of the conversation.
    """
    if not claude_pid:
        return None
    from . import lifetime_store  # here: lifetime_store's imports come back to this module

    if recorded := lifetime_store.run_by(conn, claude_pid):
        return recorded
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE claude_pid=? "
        "ORDER BY session_id LIKE 'pid-%', last_seen_at DESC LIMIT 1",
        (claude_pid,),
    ).fetchone()
    return row["session_id"] if row else None


def session_for_owner(conn: sqlite3.Connection, owner_pid: int, client: str) -> str | None:
    """Client-independent rendezvous: the most-recently-seen active session of
    `client` owned by `owner_pid`.

    Weaker than the Claude PID walk or an explicit CABILDO_SESSION_ID: a host
    process shared by several sessions (multiple Codex threads in one process)
    is ambiguous by owner pid alone, so this returns the freshest one and is
    only used as a last resort before minting a provisional id. Scoped to a
    single `client` so a reused pid can never fuse a Claude and a Codex session.
    """
    if not owner_pid:
        return None
    row = conn.execute(
        "SELECT session_id FROM sessions WHERE owner_pid=? AND client=? AND status='active' "
        "ORDER BY last_seen_at DESC LIMIT 1",
        (owner_pid, client),
    ).fetchone()
    return row["session_id"] if row else None


# --------------------------------------------------------------------------- #
# Remote sessions: agents on a paired machine (see lan.Service). Stored as
# sessions rows with client='lan:<node>' and no pid, so the reaper, ``_me`` and
# the guard skip them, while list_agents and send resolve them unchanged.
# --------------------------------------------------------------------------- #
REMOTE_PREFIX = "lan:"
_REMOTE_COLS = ("session_id", "handle", "project_name", "model", "role", "last_seen_at")


def export_sessions(conn: sqlite3.Connection, exclude: set[str]) -> list[dict[str, Any]]:
    """This machine's own live agents, for a paired peer. Never re-exports remote
    rows, and leaves out projects in ``exclude``.
    """
    cutoff = _now() - ACTIVE_WINDOW
    rows = conn.execute(
        f"SELECT {', '.join(_REMOTE_COLS)} FROM sessions WHERE status='active' "
        "AND last_seen_at>=? AND client NOT LIKE ? AND owner_pid IS NOT NULL",
        (cutoff, REMOTE_PREFIX + "%"),
    ).fetchall()
    return [dict(r) for r in rows if (r["project_name"] or "").lower() not in exclude]


def replace_remote_sessions(conn: sqlite3.Connection, node: str, rows: list[dict[str, Any]]) -> int:
    """Make ``node``'s remote rows exactly ``rows``. A local row with the same id is
    never touched. Returns how many rows were stored.
    """
    client = REMOTE_PREFIX + node
    conn.execute("DELETE FROM sessions WHERE client=?", (client,))
    n = 0
    for r in rows:
        sid, name = str(r.get("session_id") or ""), r.get("project_name")
        if not sid:
            continue
        # list_agents filters on the local project path: borrow it from a local
        # session of the same project, so remote agents show up by default.
        local = conn.execute(
            "SELECT project FROM sessions WHERE project_name=? AND client NOT LIKE ? "
            "AND project IS NOT NULL ORDER BY last_seen_at DESC LIMIT 1",
            (name, REMOTE_PREFIX + "%"),
        ).fetchone()
        seen = float(r.get("last_seen_at") or _now())
        cur = conn.execute(
            "INSERT OR IGNORE INTO sessions(session_id, handle, project, project_name, "
            "client, model, role, status, created_at, last_seen_at) "
            "VALUES (?,?,?,?,?,?,?,'active',?,?)",
            (
                sid,
                r.get("handle"),
                local["project"] if local else None,
                name,
                client,
                r.get("model"),
                r.get("role"),
                seen,
                seen,
            ),
        )
        n += cur.rowcount
    conn.commit()
    return n


def prune_remote_sessions(conn: sqlite3.Connection) -> int:
    """Delete remote rows not seen for ``ACTIVE_WINDOW`` (the peer stopped answering)."""
    cur = conn.execute(
        "DELETE FROM sessions WHERE client LIKE ? AND last_seen_at<?",
        (REMOTE_PREFIX + "%", _now() - ACTIVE_WINDOW),
    )
    conn.commit()
    return cur.rowcount


def active_sessions(
    conn: sqlite3.Connection,
    project: str | None = None,
    exclude: str | None = None,
    window: float | None = None,
) -> list[sqlite3.Row]:
    cutoff = _now() - (window if window is not None else ACTIVE_WINDOW)
    q = "SELECT * FROM sessions WHERE status='active' AND last_seen_at>=?"
    args: list[Any] = [cutoff]
    if project:
        q += " AND project=?"
        args.append(project)
    if exclude:
        q += " AND session_id!=?"
        args.append(exclude)
    q += " ORDER BY last_seen_at DESC"
    return conn.execute(q, args).fetchall()


def presence_state(row: sqlite3.Row | None, now: float | None = None) -> str:
    """Derived presence for a session from status + last_seen_at: working (a tool
    call pushed very recently), idle (active but quiet), stale (past the active
    window, a reaper will retire it), or ended. Richer than online/offline, and
    free: last_seen_at is refreshed by every hook, so no new state machine.
    """
    if row is None:
        return "unknown"
    if row["status"] == "ended":
        return "ended"
    now = _now() if now is None else now
    age = now - (row["last_seen_at"] or 0)
    if age <= WORKING_WINDOW:
        return "working"
    if age <= ACTIVE_WINDOW:
        return "idle"
    return "stale"


def sessions_since(conn: sqlite3.Connection, since: float) -> list[sqlite3.Row]:
    """Every session seen at or after `since`, active or ended. The transcript
    ingest walks these: an ended session still has a tail to capture (its last
    turns push after Stop), so this is not limited to active ones.
    """
    return conn.execute(
        "SELECT * FROM sessions WHERE last_seen_at>=? ORDER BY last_seen_at DESC",
        [since],
    ).fetchall()


def set_session_model(conn: sqlite3.Connection, session_id: str, model: str) -> None:
    """Record the model a session is running (an agent-card field). No-op when
    unchanged, so the common ingest path does not churn the row.
    """
    conn.execute(
        "UPDATE sessions SET model=? WHERE session_id=? AND (model IS NULL OR model!=?)",
        [model, session_id, model],
    )
    conn.commit()


def add_decision(
    conn: sqlite3.Connection,
    *,
    title: str,
    body: str | None = None,
    kind: str = "decision",
    refs: str | None = None,
    tags: str | None = None,
    session_id: str | None = None,
    handle: str | None = None,
    project: str | None = None,
    project_name: str | None = None,
) -> int:
    """Record a durable decision and return its id."""
    cur = conn.execute(
        "INSERT INTO decisions (created_at, session_id, handle, project, project_name, "
        "kind, title, body, refs, tags) VALUES (?,?,?,?,?,?,?,?,?,?)",
        [_now(), session_id, handle, project, project_name, kind, title, body, refs, tags],
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def list_decisions(
    conn: sqlite3.Connection,
    *,
    project_name: str | None = None,
    kind: str | None = None,
    query: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Durable decisions, newest first. `query` matches a substring in the title,
    body, refs or tags, so `read_decisions("auth")` returns what was decided about auth.
    """
    q = "SELECT * FROM decisions WHERE 1=1"
    args: list[Any] = []
    if project_name:
        q += " AND project_name=?"
        args.append(project_name)
    if kind:
        q += " AND kind=?"
        args.append(kind)
    if query:
        q += " AND (title LIKE ? OR body LIKE ? OR refs LIKE ? OR tags LIKE ?)"
        args += [f"%{query}%"] * 4
    q += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in conn.execute(q, args)]


def add_minutes(
    conn: sqlite3.Connection,
    *,
    title: str,
    body: str,
    author: str,
    session_id: str | None = None,
    project: str | None = None,
    project_name: str | None = None,
    decision_ids: str | None = None,
    tags: str | None = None,
    revises: str | None = None,
) -> dict[str, Any]:
    """Leave the minutes of a session and return the stored row.

    ``revises`` is the guid of earlier minutes: the new row keeps that guid with the next
    ``rev`` and, unless given, its session and project. The earlier revisions stay. Raises
    ``ValueError`` when no minutes have that guid.
    """
    guid = revises or uuid.uuid4().hex
    rev = 1
    if revises:
        prev = conn.execute(
            "SELECT * FROM session_minutes WHERE guid=? ORDER BY rev DESC LIMIT 1", (revises,)
        ).fetchone()
        if prev is None:
            msg = f"no minutes with guid {revises}"
            raise ValueError(msg)
        rev = int(prev["rev"]) + 1
        session_id = session_id or prev["session_id"]
        project = project or prev["project"]
        project_name = project_name or prev["project_name"]
    cur = conn.execute(
        "INSERT INTO session_minutes (guid, rev, created_at, session_id, author, project, "
        "project_name, title, body, decision_ids, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [guid, rev, _now(), session_id, author, project, project_name, title, body]
        + [decision_ids, tags],
    )
    conn.commit()
    row = conn.execute("SELECT * FROM session_minutes WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def list_minutes(
    conn: sqlite3.Connection,
    *,
    project_name: str | None = None,
    session_id: str | None = None,
    since: float | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """The newest revision of each minutes record, newest first."""
    q = "SELECT * FROM session_minutes WHERE id IN (SELECT MAX(id) FROM session_minutes GROUP BY guid)"
    args: list[Any] = []
    if project_name:
        q += " AND project_name=?"
        args.append(project_name)
    if session_id:
        q += " AND session_id=?"
        args.append(session_id)
    if since is not None:
        q += " AND created_at>=?"
        args.append(since)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, int(limit)))
    return [dict(r) for r in conn.execute(q, args)]


def get_minutes(
    conn: sqlite3.Connection, ref: str, rev: int | None = None
) -> dict[str, Any] | None:
    """Minutes by row id or guid. A guid gives its newest revision unless ``rev`` is set.

    The result carries ``revisions``: every rev number that exists for that guid.
    """
    row = None
    if ref.isdigit():
        row = conn.execute("SELECT * FROM session_minutes WHERE id=?", (int(ref),)).fetchone()
    if row is None:
        q = "SELECT * FROM session_minutes WHERE guid=?"
        args: list[Any] = [ref]
        if rev is not None:
            q += " AND rev=?"
            args.append(rev)
        row = conn.execute(q + " ORDER BY rev DESC LIMIT 1", args).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["revisions"] = [
        int(r["rev"])
        for r in conn.execute(
            "SELECT rev FROM session_minutes WHERE guid=? ORDER BY rev", (out["guid"],)
        )
    ]
    return out


# Session notes (issue #34). The vocabularies live here so the store, the MCP
# tools and the CLI all validate against one source.
NOTE_TYPES = ("topic", "need", "bug", "idea", "unfinished")
NOTE_STATES = ("open", "done", "parked")


def add_note(
    conn: sqlite3.Connection,
    *,
    text: str,
    type: str = "topic",
    session_id: str | None = None,
    handle: str | None = None,
    project: str | None = None,
    project_name: str | None = None,
    source: str = "agent",
) -> int:
    """Record a session note (a loose end) and return its id. An unknown `type`
    falls back to 'topic'; a new note is always 'open'. `source` is 'human' for a
    note the user typed with no model call, else 'agent'.
    """
    note_type = type if type in NOTE_TYPES else "topic"
    now = _now()
    cur = conn.execute(
        "INSERT INTO session_notes (created_at, updated_at, session_id, handle, project, "
        "project_name, type, text, state, parked_ref, source) "
        "VALUES (?,?,?,?,?,?,?,?,'open',NULL,?)",
        [now, now, session_id, handle, project, project_name, note_type, text, source],
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def list_notes(
    conn: sqlite3.Connection,
    *,
    session_id: str | None = None,
    project_name: str | None = None,
    state: str | None = None,
    type: str | None = None,
    source: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Session notes, OLDEST first — the order the loose ends arose, which is how
    `/wrap-up` wants to walk them. Filter by `session_id` (one session's notes),
    `project_name`, `state` (open/done/parked) and `type`.
    """
    q = "SELECT * FROM session_notes WHERE 1=1"
    args: list[Any] = []
    if session_id:
        q += " AND session_id=?"
        args.append(session_id)
    if project_name:
        q += " AND project_name=?"
        args.append(project_name)
    if state:
        q += " AND state=?"
        args.append(state)
    if type:
        q += " AND type=?"
        args.append(type)
    if source:
        q += " AND source=?"
        args.append(source)
    q += " ORDER BY id ASC LIMIT ?"
    args.append(int(limit))
    return [dict(r) for r in conn.execute(q, args)]


def set_note_state(
    conn: sqlite3.Connection,
    note_id: int,
    *,
    state: str,
    parked_ref: str | None = None,
) -> dict[str, Any] | None:
    """Move a note to `state` (open/done/parked), stamping `updated_at` and, when
    parking, `parked_ref` (where it went). Returns the updated row, or None if no
    note has that id or `state` is not a known state.
    """
    if state not in NOTE_STATES:
        return None
    cur = conn.execute(
        "UPDATE session_notes SET state=?, parked_ref=?, updated_at=? WHERE id=?",
        [state, parked_ref, _now(), note_id],
    )
    conn.commit()
    if not cur.rowcount:
        return None
    row = conn.execute("SELECT * FROM session_notes WHERE id=?", [note_id]).fetchone()
    return dict(row) if row else None


# Out of tokens. The StopFailure hook marks a session; it is OUT until the limit
# lifts. Nothing polls: `quota_out` compares the stored reset time to the clock.
QUOTA_KINDS = ("five_hour", "seven_day", "unknown")


def mark_out_of_tokens(
    conn: sqlite3.Connection, session_id: str, *, kind: str, resets_at: float
) -> None:
    """Mark a session OUT: a rate limit of `kind` rejected its turn and lifts at
    `resets_at` (epoch seconds, 0 if unknown). An unknown `kind` is stored as 'unknown'.
    """
    conn.execute(
        "UPDATE sessions SET quota_kind=?, quota_resets_at=? WHERE session_id=?",
        [kind if kind in QUOTA_KINDS else "unknown", float(resets_at), session_id],
    )
    conn.commit()


def clear_out_of_tokens(conn: sqlite3.Connection, session_id: str) -> None:
    """Clear the OUT mark: a turn completed, so the limit is no longer blocking."""
    conn.execute(
        "UPDATE sessions SET quota_kind=NULL, quota_resets_at=NULL "
        "WHERE session_id=? AND quota_kind IS NOT NULL",
        [session_id],
    )
    conn.commit()


def quota_out(conn: sqlite3.Connection, session_id: str) -> dict[str, Any] | None:
    """``{"kind", "resets_at"}`` while the session is OUT, else None. A mark whose
    reset time has passed no longer counts. A mark with no reset time (0) stays until a
    turn completes.
    """
    row = conn.execute(
        "SELECT quota_kind, quota_resets_at FROM sessions WHERE session_id=?", [session_id]
    ).fetchone()
    if not row or not row["quota_kind"]:
        return None
    resets_at = float(row["quota_resets_at"] or 0)
    if resets_at and resets_at <= _now():
        return None
    return {"kind": row["quota_kind"], "resets_at": resets_at}


def get_ingest_cursor(conn: sqlite3.Connection, session_id: str) -> int:
    row = conn.execute(
        "SELECT byte_offset FROM ingest_cursors WHERE session_id=?", [session_id]
    ).fetchone()
    return int(row["byte_offset"]) if row else 0


def set_ingest_cursor(conn: sqlite3.Connection, session_id: str, byte_offset: int) -> None:
    conn.execute(
        "INSERT INTO ingest_cursors (session_id, byte_offset, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(session_id) DO UPDATE SET byte_offset=excluded.byte_offset, "
        "updated_at=excluded.updated_at",
        [session_id, byte_offset, _now()],
    )
    conn.commit()


def record_transcript_messages(
    conn: sqlite3.Connection,
    session_id: str,
    rows: list[dict[str, Any]],
    *,
    client: str = "claude",
    project: str | None = None,
    project_name: str | None = None,
) -> int:
    """Persist conversation turns. Each row is {uuid, role, text, ts, model}.
    INSERT OR IGNORE keyed on (session_id, uuid), so re-ingesting a transcript
    never double-writes. Returns how many new rows pushed.
    """
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO transcript_messages "
        "(session_id, uuid, ts, role, model, client, project, project_name, body) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [
            (
                session_id,
                r["uuid"],
                r.get("ts"),
                r["role"],
                r.get("model"),
                client,
                project,
                project_name,
                r["text"],
            )
            for r in rows
            if r.get("uuid") and r.get("role") and r.get("text")
        ],
    )
    conn.commit()
    return conn.total_changes - before


def query_transcript_messages(
    conn: sqlite3.Connection,
    *,
    project_name: str | None = None,
    session_id: str | None = None,
    role: str | None = None,
    grep: str | None = None,
    since: float | None = None,
    limit: int = 50,
) -> list[sqlite3.Row]:
    """Recorded turns, newest first, filtered by any combination of project,
    session, role, a substring in the body, and a time floor. `limit` caps it.
    """
    q = "SELECT session_id, ts, role, model, client, project_name, body FROM transcript_messages WHERE 1=1"
    args: list[Any] = []
    if project_name:
        q += " AND project_name=?"
        args.append(project_name)
    if session_id:
        q += " AND session_id=?"
        args.append(session_id)
    if role:
        q += " AND role=?"
        args.append(role)
    if grep:
        q += " AND body LIKE ?"
        args.append(f"%{grep}%")
    if since is not None:
        q += " AND ts>=?"
        args.append(since)
    q += " ORDER BY ts DESC LIMIT ?"
    args.append(int(limit))
    return conn.execute(q, args).fetchall()


def transcript_messages_between(
    conn: sqlite3.Connection, project_name: str | None, start: float, end: float
) -> list[sqlite3.Row]:
    """Every recorded turn for a project whose ts is in [start, end), grouped by
    session and then in time order — the shape a day's minutes render from.
    """
    return conn.execute(
        "SELECT session_id, ts, role, model, body FROM transcript_messages "
        "WHERE project_name=? AND ts>=? AND ts<? ORDER BY session_id, ts",
        [project_name, start, end],
    ).fetchall()


def display_name(row: sqlite3.Row | None, session_id: str | None = None) -> str:
    """Human label for a session: @handle if set, else its robot codename.

    The codename (BENDER-8F) is a deterministic function of the session_id, so
    it doubles as the id — and it's what replaced the old bland session_id[:8].
    """
    if row is not None:
        if row["handle"]:
            return f"@{row['handle']}"
        session_id = row["session_id"]
    return names.robot_name(session_id)


def display_label(row: sqlite3.Row | dict[str, object]) -> str:
    """Display label for a session row: the stored label, or empty string.

    The label is written by the daemon or by sessions_rename. Returns an empty
    string when no label has been computed yet.
    """
    v = row["label"] if isinstance(row, sqlite3.Row) else row.get("label")
    return str(v) if v else ""


def session_for_robot_name(conn: sqlite3.Connection, name: str) -> str | None:
    """Reverse a robot codename (BENDER-8F) back to its session_id.

    Deterministic names mean no lookup table: recompute the name over active
    sessions and match case-insensitively. Most-recently-seen wins on the
    (rare) collision, mirroring the short-id resolver.
    """
    want = name.lstrip("@").upper()
    for r in conn.execute(
        "SELECT session_id FROM sessions WHERE status='active' ORDER BY last_seen_at DESC"
    ):
        if names.robot_name(r["session_id"]).upper() == want:
            return r["session_id"]
    return None


def ended_session(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """The newest ended session that ``name`` names: its handle, robot name, id or id prefix."""
    want = name.lstrip("@").lower()
    for r in conn.execute("SELECT * FROM sessions WHERE status='ended' ORDER BY last_seen_at DESC"):
        sid = str(r["session_id"])
        if want in (sid.lower(), str(r["handle"] or "").lower(), names.robot_name(sid).lower()) or (
            len(want) >= 4 and sid.lower().startswith(want)
        ):
            return r
    return None


def ended_text(row: sqlite3.Row, name: str) -> str:
    """What a sender is told about a recipient that has ended (BUS-7)."""
    minutes = max(0, int((_now() - float(row["last_seen_at"])) / 60))
    ago = f"{minutes} min" if minutes < 60 else f"{round(minutes / 60)} h"
    return f"'{name}' ended {ago} ago. Wake it? Send again with wake=true to resume it."


def request_wake(
    conn: sqlite3.Connection,
    from_session: str,
    from_handle: str | None,
    project: str | None,
    to_session: str,
    message_id: int,
) -> int:
    """Ask the daemon to resume ``to_session`` so it reads ``message_id``. Returns the intent id."""
    return request_intent(
        conn,
        from_session=from_session,
        from_handle=from_handle,
        project=project,
        action="wake",
        params={
            "session_id": to_session,
            "message_id": message_id,
            "_from_session": from_session,
            "_from_handle": from_handle,
            "_project": project,
        },
        priority=0,
        priority_by=None,
    )


def subscriptions_of(conn: sqlite3.Connection, session_id: str) -> list[str]:
    return [
        r["topic"]
        for r in conn.execute("SELECT topic FROM subscriptions WHERE session_id=?", (session_id,))
    ]


# --------------------------------------------------------------------------- #
# Messages
# --------------------------------------------------------------------------- #
def post_message(
    conn: sqlite3.Connection,
    *,
    from_session: str,
    from_handle: str | None,
    body: str,
    topic: str | None = None,
    to_session: str | None = None,
    to_role: str | None = None,
    reply_to: str | None = None,
    project: str | None = None,
    urgent: bool = False,
    provenance: str = "local",
    guid: str | None = None,
    created_at: float | None = None,
    auto: bool = False,
    commit: bool = True,
) -> int:
    """Insert a message and return its local id.

    ``auto`` marks a notice a hook posted on its own; it never wakes a session.
    ``commit=False`` leaves the row in the caller's transaction.

    Exactly one of ``topic`` / ``to_session`` / ``to_role`` addresses it. A
    ``to_role`` message is a question for whoever holds that role (see
    ``cabildo.questions``). ``reply_to`` is the guid of the question a message
    answers; it rides on a normal DM.

    `guid` is the global identity; a fresh one is minted for a locally-born
    message, but the LAN and WAN transports pass the original so the same message
    is not re-inserted on another machine. Insert is idempotent
    by guid (ON CONFLICT DO NOTHING) — a second post of the same guid returns the
    existing row's id instead of a duplicate. `created_at` is likewise preserved
    across a hop so ordering and merge stay consistent everywhere.
    """
    if sum(x is not None for x in (topic, to_session, to_role)) != 1:
        raise ValueError("exactly one of topic / to_session / to_role must be set")
    if to_role is not None:
        to_role = role_key(to_role)
        if not to_role:
            raise ValueError("to_role is empty")
    guid = guid or uuid.uuid4().hex
    ts = _now() if created_at is None else created_at
    cur = conn.execute(
        "INSERT INTO messages(created_at, from_session, from_handle, topic, to_session, "
        "to_role, reply_to, project, body, urgent, provenance, guid, received_at, auto) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(guid) DO NOTHING",
        (
            ts,
            from_session,
            from_handle,
            topic,
            to_session,
            to_role,
            reply_to,
            project,
            body,
            1 if urgent else 0,
            provenance,
            guid,
            _now(),
            1 if auto else 0,
        ),
    )
    if commit:
        conn.commit()
    if cur.rowcount == 0:  # guid already present — return the existing row's id
        row = conn.execute("SELECT id FROM messages WHERE guid=?", (guid,)).fetchone()
        return int(row["id"]) if row else 0
    return int(cur.lastrowid or 0)


def _inbox_where(conn: sqlite3.Connection, session_id: str) -> tuple[str, list[Any]]:
    """SQL predicate for 'messages addressed to me': DMs to me, or channel
    messages posted to a topic I'm subscribed to *after I joined it*. Never my
    own messages.

    The joined_at bound is what keeps a fresh session from inheriting a
    channel's entire backlog as unread: subscribing to #proj:paas with 100
    prior messages must not hand the new agent 100 unread (~50k tokens of
    context) the moment it starts. A DM is always yours regardless of timing.

    A question addressed to a role I hold is also mine, while no reply_to row answers
    it. A role is held by ``set_role`` or by a tag that names a ``[roles]`` entry. It is
    matched at read time, so a session that takes the role later inherits the open
    questions. Same project only: a question's ``project`` is the
    project key (a name), not a path, because paths differ between machines.
    """
    held = sorted(held_roles(conn, session_id))
    marks = ",".join("?" * len(held)) or "NULL"
    return (
        "(m.to_session=? OR EXISTS (SELECT 1 FROM subscriptions s "
        "WHERE s.session_id=? AND s.topic=m.topic AND COALESCE(m.received_at, m.created_at) >= s.joined_at) "
        f"OR (m.to_role IN ({marks}) AND EXISTS (SELECT 1 FROM sessions me "
        "WHERE me.session_id=? AND lower(trim(me.project_name))=m.project) "
        "AND NOT EXISTS (SELECT 1 FROM messages a WHERE a.reply_to=m.guid))) "
        "AND m.from_session!=?",
        [session_id, session_id, *held, session_id, session_id],
    )


def inbox(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    unread_only: bool = True,
    limit: int = 50,
) -> list[dict[str, Any]]:
    where, args = _inbox_where(conn, session_id)
    q = (
        "SELECT m.*, r.read_at AS read_at FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=? "
        f"WHERE {where}"
    )
    args = [session_id, *args]
    if unread_only:
        q += " AND r.read_at IS NULL"
    q += " ORDER BY m.created_at ASC LIMIT ?"
    args.append(limit)
    return [_msg_dict(r) for r in conn.execute(q, args)]


def inbox_after(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    after_id: int = 0,
    urgent_only: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Inbox messages with ``id > after_id``, oldest first — the cursor feed a
    push-delivery poller drains.

    Same addressed-to-me predicate as `inbox`, but keyed on the monotonic
    ``id`` instead of read-state or a time window, so a poller never double-
    sees a row and never misses one (gap-free by construction). Read-state
    rides on each row (``read``) for the caller to gate on, but does not
    filter here: the cursor is the poller's own "have I noticed this row yet"
    pointer, independent of the `reads` table.
    """
    where, args = _inbox_where(conn, session_id)
    q = (
        "SELECT m.*, r.read_at AS read_at FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=? "
        f"WHERE {where} AND m.id > ?"
    )
    args = [session_id, *args, after_id]
    if urgent_only:
        q += " AND m.urgent=1"
    q += " ORDER BY m.id ASC LIMIT ?"
    args.append(limit)
    return [_msg_dict(r) for r in conn.execute(q, args)]


def max_message_id(conn: sqlite3.Connection) -> int:
    """The newest message id on the bus, or 0 when there are none. A poller
    seeds its cursor here so it wakes on what arrives *after* it starts, not on
    the whole backlog.
    """
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM messages").fetchone()["m"])


def inbox_count(conn: sqlite3.Connection, session_id: str, *, unread_only: bool = True) -> int:
    """How many messages the inbox would return with no limit. Lets a capped
    `inbox` say how much it is holding back instead of just "there is more".
    """
    where, args = _inbox_where(conn, session_id)
    q = (
        "SELECT COUNT(*) AS n FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=? "
        f"WHERE {where}"
    )
    if unread_only:
        q += " AND r.read_at IS NULL"
    return int(conn.execute(q, [session_id, *args]).fetchone()["n"])


def unread_summary(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Compact aggregate used by the notification hooks."""
    rows = inbox(conn, session_id, unread_only=True, limit=200)
    by_sender: dict[str, int] = {}
    by_topic: dict[str, int] = {}
    dm = 0
    asks = 0
    urgent = 0
    for m in rows:
        if m["urgent"]:
            urgent += 1
        if m["to_session"]:
            dm += 1
        if m["to_role"]:
            asks += 1
        if m["topic"]:
            by_topic[m["topic"]] = by_topic.get(m["topic"], 0) + 1
        s = m["from_display"]
        by_sender[s] = by_sender.get(s, 0) + 1
    return {
        "count": len(rows),
        "dm": dm,
        "questions": asks,
        "urgent": urgent,
        "by_sender": by_sender,
        "by_topic": by_topic,
    }


def get_message(
    conn: sqlite3.Connection, session_id: str, message_id: int
) -> dict[str, Any] | None:
    """Full record of a single message, but only if it is actually in this
    session's inbox. This is the companion to the previews `inbox` returns: the
    agent reads compact previews, then fetches the full body of the one it cares
    about by id — instead of every full body flooding context up front.
    """
    where, args = _inbox_where(conn, session_id)
    row = conn.execute(
        "SELECT m.*, r.read_at AS read_at FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=? "
        f"WHERE {where} AND m.id=?",
        [session_id, *args, message_id],
    ).fetchone()
    return _msg_dict(row) if row else None


def mark_read(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    message_ids: Iterable[int] | None = None,
    topic: str | None = None,
    all_unread: bool = False,
) -> int:
    """Explicitly mark messages read. Returns number newly marked. Only ever
    marks messages that are actually in this session's inbox.
    """
    where, args = _inbox_where(conn, session_id)
    q = f"SELECT m.id FROM messages m WHERE {where}"
    if message_ids is not None:
        ids = list(message_ids)
        if not ids:
            return 0
        q += f" AND m.id IN ({','.join('?' * len(ids))})"
        args += ids
    elif topic is not None:
        q += " AND m.topic=?"
        args.append(topic)
    elif not all_unread:
        return 0
    target = [r["id"] for r in conn.execute(q, args)]
    now = _now()
    n = 0
    for mid in target:
        cur = conn.execute(
            "INSERT OR IGNORE INTO reads(message_id, session_id, read_at) VALUES (?,?,?)",
            (mid, session_id, now),
        )
        n += cur.rowcount
    conn.commit()
    return n


def undelivered_urgent(
    conn: sqlite3.Connection, session_id: str, *, limit: int = 10
) -> list[dict[str, Any]]:
    """Unread URGENT messages that no mid-turn hook has surfaced yet. The
    PostToolUse hook injects these once and records them in `deliveries`.
    """
    where, args = _inbox_where(conn, session_id)
    q = (
        "SELECT m.*, r.read_at AS read_at FROM messages m "
        "LEFT JOIN reads r ON r.message_id=m.id AND r.session_id=? "
        "LEFT JOIN deliveries d ON d.message_id=m.id AND d.session_id=? "
        f"WHERE {where} AND m.urgent=1 AND r.read_at IS NULL "
        "AND d.delivered_at IS NULL ORDER BY m.created_at ASC LIMIT ?"
    )
    return [_msg_dict(r) for r in conn.execute(q, [session_id, session_id, *args, limit])]


def mark_delivered(
    conn: sqlite3.Connection, session_id: str, message_ids: Iterable[int], *, whole: bool = False
) -> None:
    """Record that a hook showed these messages. ``whole`` ones become read by ``mark_shown``."""
    now = _now()
    conn.executemany(
        "INSERT INTO deliveries(message_id, session_id, delivered_at, whole) VALUES (?,?,?,?) "
        "ON CONFLICT(message_id, session_id) DO UPDATE SET whole=max(whole, excluded.whole)",
        [(mid, session_id, now, int(whole)) for mid in message_ids],
    )
    conn.commit()


def mark_shown(conn: sqlite3.Connection, session_id: str) -> None:
    """Mark read the messages a hook showed in full. Call at the end of a turn (BUS-5)."""
    conn.execute(
        "INSERT OR IGNORE INTO reads(message_id, session_id, read_at) "
        "SELECT message_id, session_id, ? FROM deliveries WHERE session_id=? AND whole=1",
        (_now(), session_id),
    )
    conn.commit()


def mark_pipeline_read(conn: sqlite3.Connection, session_id: str, sha: str) -> None:
    """Mark read the daemon's reports on the pipeline of ``sha``: ``ci_wait`` returned it."""
    conn.execute(
        "INSERT OR IGNORE INTO reads(message_id, session_id, read_at) "
        "SELECT id, ?, ? FROM messages WHERE to_session=? AND from_session='daemon' "
        "AND (body LIKE ? OR body LIKE ?)",
        (
            session_id,
            _now(),
            session_id,
            f"✅ pipeline passed for {sha[:12]}:%",
            f"❌ pipeline % for {sha[:12]}:%",
        ),
    )
    conn.commit()


def history(
    conn: sqlite3.Connection,
    *,
    topic: str | None = None,
    between: tuple[str, str] | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Browse a conversation regardless of read state. `between` is an ordered
    pair of session_ids for a DM thread.
    """
    if topic is not None:
        rows = conn.execute(
            "SELECT * FROM messages WHERE topic=? ORDER BY created_at DESC LIMIT ?",
            (topic, limit),
        ).fetchall()
    elif between is not None:
        a, b = between
        rows = conn.execute(
            "SELECT * FROM messages WHERE (from_session=? AND to_session=?) "
            "OR (from_session=? AND to_session=?) ORDER BY created_at DESC LIMIT ?",
            (a, b, b, a, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM messages ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [_msg_dict(r) for r in reversed(rows)]


def _msg_dict(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["urgent"] = bool(d.get("urgent"))
    d["from_display"] = (
        f"@{r['from_handle']}" if r["from_handle"] else names.robot_name(r["from_session"])
    )
    d["read"] = ("read_at" in d) and d.get("read_at") is not None
    return d


# --------------------------------------------------------------------------- #
# Topics
# --------------------------------------------------------------------------- #
def list_topics(
    conn: sqlite3.Connection,
    *,
    session: str | None = None,
    prefix: str | None = None,
    project: str | None = None,
    include_unused: bool = True,
    min_messages: int = 0,
    recent_first: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Topics with subscriber and message counts, by name.

    With no arguments, every topic. ``include_unused=False`` keeps the topics that have a message
    or that ``session`` subscribes to, which drops the per-project channels nobody ever posted
    in (#47). ``recent_first`` orders by the newest message instead of by name.
    """
    where: list[str] = []
    args: list[Any] = []
    if prefix:
        where.append("t.name LIKE ? ESCAPE '\\'")
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        args.append(escaped + "%")
    if project:
        where.append("t.project=?")
        args.append(project)
    if min_messages > 0:
        where.append("(SELECT COUNT(*) FROM messages m WHERE m.topic=t.name) >= ?")
        args.append(min_messages)
    if not include_unused:
        mine = "EXISTS(SELECT 1 FROM subscriptions s WHERE s.topic=t.name AND s.session_id=?)"
        where.append(f"(EXISTS(SELECT 1 FROM messages m WHERE m.topic=t.name) OR {mine})")
        args.append(session or "")
    order = (
        "(SELECT MAX(m.id) FROM messages m WHERE m.topic=t.name) IS NULL, "
        "(SELECT MAX(m.id) FROM messages m WHERE m.topic=t.name) DESC, t.name"
        if recent_first
        else "t.name"
    )
    sql = (
        "SELECT t.name, t.project, t.gated, t.scope, t.folder, "
        "(SELECT COUNT(*) FROM subscriptions s WHERE s.topic=t.name) AS subscribers, "
        "(SELECT COUNT(*) FROM messages m WHERE m.topic=t.name) AS messages FROM topics t"
    )
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += f" ORDER BY {order}"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        args += [max(1, limit), max(0, offset)]
    out = [dict(r) for r in conn.execute(sql, args).fetchall()]
    for r in out:
        r["gated"] = bool(r["gated"])
    return out


def set_topic_gated(conn: sqlite3.Connection, topic: str, gated: bool = True) -> None:
    """Mark a topic private (gated=1, a listen/send grant required to join/post)
    or open (gated=0). Ensures the topic exists first.
    """
    ensure_topic(conn, topic)
    conn.execute("UPDATE topics SET gated=? WHERE name=?", (1 if gated else 0, topic))
    conn.commit()


def set_topic_scope(conn: sqlite3.Connection, topic: str, scope: Scope) -> None:
    """Set which paired machines receive ``topic``'s posts. Ensures the topic exists first."""
    from . import rooms

    if scope not in SCOPES:
        raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
    ensure_topic(conn, topic)
    if scope == "project":  # the name decides this one; rooms.MODEL has no such scope
        conn.execute("UPDATE topics SET scope=? WHERE name=?", (scope, topic))
    else:
        rooms.apply(conn, topic, "share" if scope == "shared" else "unshare", now=_now())
    conn.commit()


def topic_is_gated(conn: sqlite3.Connection, topic: str) -> bool:
    row = conn.execute("SELECT gated FROM topics WHERE name=?", (topic,)).fetchone()
    return bool(row["gated"]) if row else False


# --------------------------------------------------------------------------- #
# Grants (cross-project consent) + directory (discovery) — issue #26
# --------------------------------------------------------------------------- #
GRANT_CAPS = ("listen", "send")


def _norm_grant_resource(kind: str, resource: str) -> str:
    """Project and topic names are case-insensitive; a session id (agent) is
    opaque and kept verbatim.
    """
    r = (resource or "").strip()
    if kind == "project" and "/" in r:
        r = os.path.basename(r.rstrip("/"))  # a path names its project by the folder (#52)
    return r.lower() if kind in ("project", "topic") else r


def get_grant(conn: sqlite3.Connection, grant_id: int) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM grants WHERE id=?", (grant_id,)).fetchone()
    return dict(row) if row else None


def has_grant(
    conn: sqlite3.Connection,
    grantee: str,
    resource_kind: str,
    resource: str,
    capability: str,
    session: str | None = None,
) -> bool:
    """True iff a GRANTED row lets `grantee` reach `resource` with `capability`.

    A row also counts when ``session`` is the session that asked for it: the grant was
    approved for that agent, and it keeps working after the agent moves to another project
    (#52). A resource stored as a path matches by its folder name.
    """
    grantee = (grantee or "").strip().lower()
    resource = _norm_grant_resource(resource_kind, resource)
    rows = conn.execute(
        "SELECT grantee, resource, requested_by FROM grants WHERE resource_kind=? "
        "AND capability=? AND status='granted'",
        (resource_kind, capability),
    ).fetchall()
    return any(
        _norm_grant_resource(resource_kind, r["resource"]) == resource
        and (r["grantee"] == grantee or (session is not None and r["requested_by"] == session))
        for r in rows
    )


def _reach_ok(
    conn: sqlite3.Connection,
    mine: str | None,
    target: str | None,
    capability: str,
    session: str | None = None,
) -> bool:
    """Whether a session in project `mine` may reach project `target` with
    `capability` ('listen'|'send'): your own project, a linked peer, or a
    granted directional row. A session with no project identity is unrestricted.
    """
    m = (mine or "").strip().lower()
    t = (target or "").strip().lower()
    if not m or not t or m == t:
        return True
    try:
        from . import cloud

        if t in cloud.peers_visible(m):
            return True
    except Exception:
        pass
    return has_grant(conn, m, "project", t, capability, session)


def _proj_topic(topic: str | None) -> str | None:
    t = (topic or "").lstrip("#").strip()
    return t[len("proj:") :].strip().lower() if t.startswith("proj:") else None


def share_a_room(conn: sqlite3.Connection, a: str, b: str) -> bool:
    """Whether two sessions are both in the same chatroom (any topic that is not a
    ``proj:`` channel). Joining a room is opting in to talk, so a DM between two
    members needs no project link or grant.
    """
    row = conn.execute(
        "SELECT 1 FROM subscriptions x JOIN subscriptions y ON x.topic=y.topic "
        "WHERE x.session_id=? AND y.session_id=? AND x.topic NOT LIKE 'proj:%' LIMIT 1",
        (a, b),
    ).fetchone()
    return row is not None


def consent_error(
    conn: sqlite3.Connection,
    sid: str,
    *,
    to_session: str | None = None,
    topic: str | None = None,
) -> str | None:
    """The cross-project consent + gated-topic check (issue #26), shared by the
    MCP `send` tool and the `cabildo send` CLI so the CLI cannot bypass it.
    Returns a refusal message, or None when the send is allowed.
    """
    row = get_session(conn, sid)
    mine = row["project_name"] if row else None
    if to_session is not None:
        trow = get_session(conn, to_session)
        tname = (trow["project_name"] if trow else None) or ""
        # A paired machine's agent is reachable from anywhere: the pairing is the
        # consent, and its project name means nothing on this machine.
        if trow is not None and str(trow["client"] or "").startswith(REMOTE_PREFIX):
            return None
        if share_a_room(conn, sid, to_session):
            return None
        if not _reach_ok(conn, mine, tname, "send", sid):
            return (
                f"'{to_session}' is on project '{tname.strip().lower()}', not reachable "
                f"from yours ('{(mine or '').strip().lower()}') — request_access for a grant, "
                f"or link the projects"
            )
        return None
    pj = _proj_topic(topic)
    if pj is not None:
        if not _reach_ok(conn, mine, pj, "send", sid):
            return (
                f"#{topic} is project '{pj}'s channel, not reachable from yours "
                f"('{(mine or '').strip().lower()}') — request_access for a grant, "
                f"or link the projects"
            )
        return None
    if topic and topic_is_gated(conn, topic) and (mine or "").strip():
        subscribed = topic in subscriptions_of(conn, sid)
        if not subscribed and not has_grant(
            conn, (mine or "").strip().lower(), "topic", topic, "send"
        ):
            return f"#{topic} is a gated topic — request_access for a 'send' grant"
    return None


def list_grants(
    conn: sqlite3.Connection,
    *,
    grantee: str | None = None,
    resource_kind: str | None = None,
    resource: str | None = None,
    status: str | None = None,
    requested_by: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Grant rows, newest first, narrowed by any of grantee/kind/resource/status."""
    where: list[str] = []
    args: list[Any] = []
    if grantee is not None:
        where.append("grantee=?")
        args.append(grantee.strip().lower())
    if resource_kind is not None:
        where.append("resource_kind=?")
        args.append(resource_kind)
    if resource is not None and resource_kind is not None and resource_kind != "project":
        where.append("resource=?")
        args.append(_norm_grant_resource(resource_kind, resource))
    if requested_by is not None:
        where.append("requested_by=?")
        args.append(requested_by)
    if status is not None:
        where.append("status=?")
        args.append(status)
    sql = "SELECT * FROM grants"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, limit))
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    if resource is not None and resource_kind == "project":
        want = _norm_grant_resource("project", resource)  # a stored path matches by folder (#52)
        rows = [r for r in rows if _norm_grant_resource("project", r["resource"]) == want]
    return rows


def directory(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Read-only roster of the projects active on the bus: each project's name,
    its active-agent count, and the roles present. No message content and no
    channel contents — this is discovery, not delivery, so any agent may read it
    without a grant.
    """
    rows = conn.execute(
        "SELECT project_name AS project, COUNT(*) AS agents, "
        "GROUP_CONCAT(DISTINCT role) AS roles "
        "FROM sessions WHERE status='active' AND COALESCE(project_name,'')<>'' "
        "GROUP BY lower(project_name) ORDER BY agents DESC, project_name"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        roles = sorted({x for x in (r["roles"] or "").split(",") if x})
        out.append({"project": r["project"], "agents": r["agents"], "roles": roles})
    return out


# --------------------------------------------------------------------------- #
# Claims (advisory leases)
# --------------------------------------------------------------------------- #
def acquire_claim(
    conn: sqlite3.Connection,
    *,
    resource: str,
    holder_session: str,
    holder_handle: str | None,
    project: str | None,
    ttl_seconds: float,
    note: str | None,
) -> dict[str, Any]:
    """Try to take an exclusive lease on `resource`. Succeeds if free, expired,
    or already held by us (in which case the lease is refreshed).

    A holder on a paired laptop never refuses it. A taken claim then carries
    ``held_elsewhere`` and ``warning`` (D-5).
    """
    from musil.machine import Refused

    from . import claims

    while True:
        now = _now()
        claim = claims.ClaimRow(
            conn,
            resource,
            holder_session,
            now=now,
            ttl_seconds=ttl_seconds,
            handle=holder_handle,
            project=project,
            note=note,
        )
        try:
            claims.apply(claim, "acquire")
        except Refused:
            row = conn.execute("SELECT * FROM claims WHERE resource=?", (resource,)).fetchone()
            if row is None:
                continue  # released since the refusal
            return {
                "ok": False,
                "resource": resource,
                "held_by": display_name(
                    get_session(conn, row["holder_session"]), row["holder_session"]
                ),
                "held_by_session": row["holder_session"],
                "note": row["note"],
                "expires_in": round(row["expires_at"] - now, 1),
            }
        taken = {"ok": True, "resource": resource, "expires_in": round(ttl_seconds, 1)}
        return taken | _elsewhere(conn, project, resource)


def _elsewhere(conn: sqlite3.Connection, project: str | None, resource: str) -> dict[str, Any]:
    """The warning for ``resource`` held on paired laptops, or an empty dict."""
    from . import cloud

    if not project:
        return {}
    others = list_remote_claims(conn, project_key=cloud.project_key(project), resource=resource)
    if not others:
        return {}
    named = "; ".join(
        f"{o['holder']} on {o['laptop']}, {o['expires_in']:.0f}s left" for o in others
    )
    return {
        "held_elsewhere": others,
        "warning": f"{resource} is also held: {named}. This does not block you. Ask them first.",
    }


def export_claims(conn: sqlite3.Connection, projects: frozenset[str]) -> list[dict[str, Any]]:
    """The live claims of this laptop in ``projects`` (project keys), for a paired laptop.

    Each carries the seconds left, not an expiry time: two laptops' clocks can differ.
    """
    from . import cloud

    out = []
    for claim in list_claims(conn):
        key = cloud.project_key(claim["project"]) if claim["project"] else ""
        if key in projects:
            out.append(
                {
                    "project_key": key,
                    "resource": claim["resource"],
                    "holder": claim["holder"],
                    "note": claim["note"],
                    "expires_in": claim["expires_in"],
                }
            )
    return out


def replace_remote_claims(
    conn: sqlite3.Connection, node: str, laptop: str, rows: list[dict[str, Any]]
) -> None:
    """Make ``node``'s rows of ``remote_claims`` exactly ``rows``. Malformed rows are skipped."""
    conn.execute("DELETE FROM remote_claims WHERE node=?", (node,))
    now = _now()
    for r in rows:
        key, resource, left = r.get("project_key"), r.get("resource"), r.get("expires_in")
        if not key or not resource or not isinstance(left, int | float) or left <= 0:
            continue
        conn.execute(
            "INSERT OR REPLACE INTO remote_claims(node, project_key, resource, laptop, holder, "
            "note, expires_at) VALUES (?,?,?,?,?,?,?)",
            (
                node,
                str(key),
                str(resource),
                laptop,
                str(r.get("holder") or "an agent"),
                r.get("note"),
                now + left,
            ),
        )
    conn.commit()


def list_remote_claims(
    conn: sqlite3.Connection, *, project_key: str | None = None, resource: str | None = None
) -> list[dict[str, Any]]:
    """The claims of paired laptops that have not run out, with the seconds left."""
    now = _now()
    q = "SELECT * FROM remote_claims WHERE expires_at>?"
    args: list[Any] = [now]
    if project_key:
        q += " AND project_key=?"
        args.append(project_key)
    if resource:
        q += " AND resource=?"
        args.append(resource)
    q += " ORDER BY laptop, resource"
    return [
        {
            "resource": r["resource"],
            "project": r["project_key"],
            "laptop": r["laptop"],
            "holder": r["holder"],
            "note": r["note"],
            "expires_in": round(r["expires_at"] - now, 1),
        }
        for r in conn.execute(q, args)
    ]


def prune_remote_claims(conn: sqlite3.Connection, paired: set[str]) -> None:
    """Delete the rows that ran out, and those of laptops not in ``paired``."""
    conn.execute("DELETE FROM remote_claims WHERE expires_at<=?", (_now(),))
    for (node,) in conn.execute("SELECT DISTINCT node FROM remote_claims").fetchall():
        if node not in paired:
            conn.execute("DELETE FROM remote_claims WHERE node=?", (node,))
    conn.commit()


def release_claim(conn: sqlite3.Connection, *, resource: str, holder_session: str) -> bool:
    """Delete the claim of ``resource``. False when ``holder_session`` does not hold it."""
    from musil.machine import Refused

    from . import claims

    try:
        claims.apply(claims.ClaimRow(conn, resource, holder_session, now=_now()), "release")
    except Refused:
        return False
    return True


# --------------------------------------------------------------------------- #
# Spawns (the lineage ledger)
# --------------------------------------------------------------------------- #
def record_spawn(
    conn: sqlite3.Connection,
    *,
    tag: str,
    parent_session: str,
    role: str,
    task: str,
    model: str | None = None,
    depth: int = 1,
    pid: int | None = None,
    worktree: str | None = None,
    branch: str | None = None,
    log: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO spawns(tag, parent_session, role, task, model, depth, pid, "
        "worktree, branch, log, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (tag, parent_session, role, task, model, depth, pid, worktree, branch, log, _now()),
    )
    conn.commit()


def set_spawn_pid(conn: sqlite3.Connection, tag: str, pid: int) -> None:
    conn.execute("UPDATE spawns SET pid=? WHERE tag=?", (pid, tag))
    conn.commit()


def mark_spawn_dead(conn: sqlite3.Connection, tag: str) -> None:
    conn.execute(
        "UPDATE spawns SET status='dead', ended_at=? "
        "WHERE tag=? AND status IN ('launched','registered')",
        (_now(), tag),
    )
    conn.commit()


def spawn_index(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """``session_id -> its spawn record`` (role, parent_session, depth, status), so
    a caller can mark which live sessions are spawned sub-agents and how deep. Only
    rows whose session has registered (session_id backfilled); latest row wins when
    a session_id recurs (a reused worktree).
    """
    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT session_id, parent_session, role, depth, status FROM spawns "
        "WHERE session_id IS NOT NULL ORDER BY created_at"
    ):
        out[r["session_id"]] = dict(r)
    return out


def live_spawns(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Rows that claim to be running. Claim only — callers who need the truth
    must check the PID (see actions._reconcile_live).
    """
    return conn.execute(
        "SELECT * FROM spawns WHERE status IN ('launched','registered') ORDER BY created_at"
    ).fetchall()


def list_spawns(conn: sqlite3.Connection, *, limit: int = 30) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM spawns ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    out = []
    for r in reversed(rows):
        d = dict(r)
        d["parent_display"] = display_name(
            get_session(conn, r["parent_session"]), r["parent_session"]
        )
        d["agent_display"] = (
            display_name(get_session(conn, r["session_id"]), r["session_id"])
            if r["session_id"]
            else None
        )
        out.append(d)
    return out


# --------------------------------------------------------------------------- #
# Intents (the control plane)
# --------------------------------------------------------------------------- #
def _git_common_dir(cwd: str) -> str | None:
    """Return the absolute git common dir of ``cwd``, shared by all its worktrees."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() or None if out.returncode == 0 else None


def intent_lane(action: str, project: str | None, params: dict[str, Any]) -> str:
    """Return the lane an intent runs in; one lane runs one intent at a time.

    A push's lane is the git repo it pushes from, not the project name: two
    pinned packages of one monorepo, and agent worktrees of one repo, share a
    working tree or a remote branch, so their pushes must not run together.
    Every other action shares one lane: spawn checks a single ``max_agents`` cap.
    """
    if action == "pair":
        return "lan"  # waits up to 20 s for a beacon; must not hold up spawn
    if action != "push":
        return "*"
    cwd = params.get("cwd")
    repo = _git_common_dir(str(cwd)) if cwd else None
    return f"push:{repo or project or ''}"


def request_intent(
    conn: sqlite3.Connection,
    *,
    from_session: str,
    from_handle: str | None,
    project: str | None,
    action: str,
    params: dict[str, Any],
    priority: int = 0,
    priority_by: str | None = None,
) -> int:
    """Insert a pending intent and return its id.

    ``priority`` is a ``Priority`` value (default ``NORMAL`` = 0). ``priority_by``
    is the session id or ``'person'`` that set the priority; leave it None for the
    default.
    """
    now = _now()
    priority_at = now if (priority != 0 or priority_by is not None) else None
    cur = conn.execute(
        "INSERT INTO intents(created_at, from_session, from_handle, project, action, "
        "params, lane, priority, priority_by, priority_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            now,
            from_session,
            from_handle,
            project,
            action,
            json.dumps(params),
            intent_lane(action, project, params),
            priority,
            priority_by,
            priority_at,
        ),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def take_next_intent(
    conn: sqlite3.Connection, worker: str, max_gates: int = 2
) -> dict[str, Any] | None:
    """Atomically claim the highest-priority pending intent whose lane has nothing running.

    Priority ordering: priority score (priority + age bonus capped at 1.0) DESC, then
    lowest id. Age bonus: ``MIN(1.0, age_s / aging_s)`` lifts a waiting item at most one
    level. A push is only claimed when fewer than ``max_gates`` pushes are running.

    The claim is one UPDATE (``intents.claim``): two workers cannot take the same row, nor can
    two rows of the same lane run at the same time. When another worker was first, the next
    row is picked.
    """
    from . import config, intents

    now = _now()
    aging_s = config.push_aging_s()
    while True:
        row = conn.execute(
            "SELECT p.id FROM intents p WHERE p.status='pending' AND NOT EXISTS ("
            "SELECT 1 FROM intents r WHERE r.status='running' "
            f"AND {intents.LANE.format(t='r')} = {intents.LANE.format(t='p')}) "
            "AND (p.action != 'push' OR "
            "(SELECT COUNT(*) FROM intents WHERE status='running' AND action='push') < ?) "
            "ORDER BY (p.priority + MIN(1.0, (? - p.created_at) / ?)) DESC, p.id LIMIT 1",
            (max_gates, now, aging_s),
        ).fetchone()
        if row is None:
            return None
        if intents.claim(conn, int(row[0]), worker=worker, max_gates=max_gates, now=now):
            return get_intent(conn, int(row[0]))


@dataclasses.dataclass(frozen=True)
class IntentPosition:
    """Where an intent sits in its lane's queue.

    ``ahead`` is the number of pending intents in the same lane that order before
    this one (higher score or same score with a lower id), plus the running one if
    there is one.

    ``running_id`` is the id of the intent currently running in this lane, or None.

    ``eta_s`` is an estimate of how long this intent will wait, based on the median
    gate time of the last 5 finished pushes in this lane. None when there is no
    history.
    """

    ahead: int
    running_id: int | None
    eta_s: float | None


def intent_position(conn: sqlite3.Connection, intent_id: int) -> IntentPosition | None:
    """Position of a pending intent in its lane's queue.

    Returns None when the intent does not exist or is not pending.
    """
    from . import intents

    row = conn.execute(
        "SELECT id, lane, action, project, priority, created_at, status FROM intents WHERE id=?",
        (intent_id,),
    ).fetchone()
    if row is None or row["status"] != "pending":
        return None

    now = _now()
    from . import config

    aging_s = config.push_aging_s()
    lane = row["lane"] or ("push:" + (row["project"] or "") if row["action"] == "push" else "*")

    # Use intents.LANE expression to match take_next_intent lane logic.
    lane_expr = intents.LANE.format(t="p")

    # Score of this intent.
    this_score = row["priority"] + min(1.0, (now - row["created_at"]) / aging_s)

    # Count pending intents that order strictly before this one.
    # "before" means higher score, or same score and lower id.
    ahead_pending = conn.execute(
        f"SELECT COUNT(*) FROM intents p WHERE p.status='pending' AND p.id != ? "
        f"AND {lane_expr} = ? "
        "AND ((p.priority + MIN(1.0, (? - p.created_at) / ?)) > ? "
        "   OR ((p.priority + MIN(1.0, (? - p.created_at) / ?)) = ? AND p.id < ?))",
        (
            intent_id,
            lane,
            now,
            aging_s,
            this_score,
            now,
            aging_s,
            this_score,
            intent_id,
        ),
    ).fetchone()[0]

    # Running intent in this lane.
    running_row = conn.execute(
        f"SELECT id, started_at FROM intents p WHERE p.status='running' "
        f"AND {lane_expr} = ? LIMIT 1",
        (lane,),
    ).fetchone()

    running_id = int(running_row["id"]) if running_row else None

    # Count total ahead: pending before + 1 for running if any.
    ahead = ahead_pending + (1 if running_id is not None else 0)

    # ETA: median of last 5 finished push durations in this lane.
    eta_s: float | None = None
    if row["action"] == "push":
        durations = conn.execute(
            f"SELECT finished_at - started_at FROM intents p "
            f"WHERE p.status='done' AND p.action='push' AND {lane_expr} = ? "
            "AND started_at IS NOT NULL AND finished_at IS NOT NULL "
            "ORDER BY finished_at DESC LIMIT 5",
            (lane,),
        ).fetchall()
        if durations:
            vals = sorted(d[0] for d in durations)
            median = vals[len(vals) // 2]
            remaining = 0.0
            if running_row and running_row["started_at"]:
                elapsed = now - running_row["started_at"]
                remaining = max(0.0, median - elapsed)
            # ahead_pending pushes waiting + remaining time of current running.
            eta_s = ahead_pending * median + remaining

    return IntentPosition(ahead=ahead, running_id=running_id, eta_s=eta_s)


def bump_intent_priority(
    conn: sqlite3.Connection,
    intent_id: int,
    priority: Priority,
    by: str,
) -> dict[str, Any]:
    """Set the priority of a pending intent.

    ``by`` should be ``'person'`` for a human or a session id for an agent.
    Raises ValueError when the intent does not exist or is not pending.
    Returns a dict with the updated intent and a ``behind`` key when the lane
    has a running intent (e.g. ``"behind #3 (running 2.5 min)"``).
    """
    from . import intents

    row = get_intent(conn, intent_id)
    if row is None:
        raise ValueError(f"intent #{intent_id} not found")
    if row["status"] != "pending":
        raise ValueError(f"intent #{intent_id} is {row['status']!r}, not pending")

    now = _now()
    conn.execute(
        "UPDATE intents SET priority=?, priority_by=?, priority_at=? WHERE id=?",
        (int(priority), by, now, intent_id),
    )
    conn.commit()

    # Check for a running intent in the same lane.
    lane = row.get("lane") or (
        "push:" + (row.get("project") or "") if row["action"] == "push" else "*"
    )
    lane_expr = intents.LANE.format(t="p")
    running = conn.execute(
        f"SELECT id, started_at FROM intents p WHERE p.status='running' "
        f"AND {lane_expr} = ? LIMIT 1",
        (lane,),
    ).fetchone()

    _row = get_intent(conn, intent_id)
    updated: dict[str, Any] = dict(_row) if _row is not None else {}
    if running:
        elapsed = now - (running["started_at"] or now)
        updated["behind"] = f"behind #{running['id']} (running {elapsed / 60:.1f} min)"

    return updated


def finish_intent(
    conn: sqlite3.Connection,
    intent_id: int,
    *,
    status: str,
    result: dict[str, Any],
) -> bool:
    """End a pending or running intent. Returns False, and changes nothing, when it has
    already ended: the reaper failed it first and told the requester (#65).
    """
    # 'expired' is its own terminal state, not a flavour of 'failed': nothing was
    # attempted, so nothing failed, and a retry-on-failure reader must be able to
    # tell those apart. 'dry_run' (the daemon isn't pushing) and 'unverified' (the
    # remote couldn't be checked) are likewise distinct from a real 'done' so
    # `done` always means "pushed on the remote" (issue #15).
    from . import intents

    if status not in intents.ENDED:
        raise ValueError(f"bad terminal status {status!r}")
    return intents.end(conn, intent_id, status, result=result, now=_now())


def intent_dict(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    d["params"] = json.loads(d["params"]) if d["params"] else {}
    d["result"] = json.loads(d["result"]) if d["result"] else None
    return d


def get_intent(conn: sqlite3.Connection, intent_id: int) -> dict[str, Any] | None:
    """The intent with this id, or None."""
    return intent_dict(conn.execute("SELECT * FROM intents WHERE id=?", (intent_id,)).fetchone())


def list_intents(
    conn: sqlite3.Connection, *, status: str | None = None, limit: int = 30
) -> list[dict[str, Any]]:
    q = "SELECT * FROM intents"
    a: list[Any] = []
    if status:
        q += " WHERE status=?"
        a.append(status)
    q += " ORDER BY id DESC LIMIT ?"
    a.append(limit)
    out = [intent_dict(r) for r in conn.execute(q, a)]
    return [d for d in out if d is not None]


def _pid_alive(pid: int) -> bool:
    """True if `pid` names a live process. PermissionError means it exists but
    isn't ours (still alive); ProcessLookupError / bad pid means gone.
    """
    if not pid or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def reap_dead_sessions(conn: sqlite3.Connection, is_alive=None) -> int:
    """Mark 'active' sessions ended when their owning process is gone.

    The SessionEnd hook is the clean path, but a killed terminal or crashed
    client never fires it, leaving zombie 'active' rows that accumulate unread
    forever and clutter list_agents (74 rows, ~48 'active', ~5 truly running as
    of this writing). Liveness keys on owner_pid — the client-independent owning
    process — falling back to claude_pid for any pre-migration row not yet
    rewritten (owner_pid was backfilled from claude_pid, so the two agree for
    Claude). A session whose owning pid no longer resolves to a live process is
    ended via end_session (which also releases its claims and closes its spawn
    rows). Under-reaps by design: a recycled PID that now belongs to some other
    live process just isn't reaped, which is the safe direction. Sessions with
    no recorded pid (the human, the daemon) are left to last_seen aging.
    """
    from . import lifetime_store  # here: lifetime_store's imports come back to this module

    alive = is_alive or _pid_alive
    rows = conn.execute(
        "SELECT session_id, owner_pid, claude_pid, last_seen_at FROM sessions WHERE status='active'"
    ).fetchall()
    reaped = 0
    for r in rows:
        pid = r["owner_pid"] or r["claude_pid"]
        if pid and not alive(pid):
            # a resume that has not registered yet: this row and its process are the old ones
            if lifetime_store.starting_since(conn, r["session_id"]) > (r["last_seen_at"] or 0):
                continue
            with contextlib.suppress(ImportError):  # a wrong musil does not stop it (REL-13)
                if not lifetime_store.exited(conn, r["session_id"], int(pid)):
                    continue  # another process runs the conversation (P-6)
            end_session(conn, r["session_id"])
            reaped += 1
    return reaped


def ci_cursor(conn: sqlite3.Connection, repo: str) -> float | None:
    """The GitLab poller's last ``updated_after`` for ``repo``, or None if never polled."""
    row = conn.execute("SELECT since FROM ci_cursors WHERE repo=?", (repo,)).fetchone()
    return float(row["since"]) if row else None


def set_ci_cursor(conn: sqlite3.Connection, repo: str, since: float) -> None:
    """Store the GitLab poller's cursor for ``repo``."""
    conn.execute(
        "INSERT INTO ci_cursors(repo, since) VALUES(?,?) "
        "ON CONFLICT(repo) DO UPDATE SET since=excluded.since",
        (repo, since),
    )
    conn.commit()


def record_ci_event(conn: sqlite3.Connection, repo: str, pipeline_id: int, status: str) -> bool:
    """Record a reported pipeline state. False when it was already reported."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO ci_events(repo, pipeline_id, status, reported_at) VALUES(?,?,?,?)",
        (repo, pipeline_id, status, _now()),
    )
    conn.commit()
    return cur.rowcount == 1


def begin_intent_wait(
    conn: sqlite3.Connection, session_id: str, intent_id: int, *, limit_s: float
) -> None:
    """Record that ``session_id`` is waiting for ``intent_id`` for at most ``limit_s`` seconds."""
    conn.execute(
        "INSERT INTO intent_waits(intent_id, session_id, state, until) VALUES(?,?,'waiting',?) "
        "ON CONFLICT(intent_id, session_id) DO UPDATE SET state='waiting', until=excluded.until",
        (intent_id, session_id, _now() + limit_s),
    )
    conn.commit()


def end_intent_wait(
    conn: sqlite3.Connection, session_id: str, intent_id: int, *, done: bool
) -> None:
    """Record how a wait ended: ``done`` when the agent got the outcome of the intent."""
    conn.execute(
        "UPDATE intent_waits SET state=? WHERE intent_id=? AND session_id=?",
        ("done" if done else "timeout", intent_id, session_id),
    )
    conn.commit()


def intent_wait_covers(conn: sqlite3.Connection, session_id: str, intent_id: int) -> bool:
    """True when ``session_id`` is waiting for ``intent_id`` or already has its outcome."""
    row = conn.execute(
        "SELECT state, until FROM intent_waits WHERE intent_id=? AND session_id=?",
        (intent_id, session_id),
    ).fetchone()
    return row is not None and (
        row["state"] == "done" or (row["state"] == "waiting" and row["until"] > _now())
    )


_INTENT_REPORT = re.compile(r"^(?:⌛|✅|⚠️|❌) intent #(\d+) `")


def intent_report_id(body: str) -> int | None:
    """The intent id in the first line of a daemon report ("✅ intent #12 `push` → done")."""
    m = _INTENT_REPORT.match(body)
    return int(m.group(1)) if m else None


def intent_report_ids(conn: sqlite3.Connection, session_id: str, intent_id: int) -> list[int]:
    """Ids of the daemon reports of ``intent_id`` sent to ``session_id``."""
    rows = conn.execute(
        "SELECT id, body FROM messages WHERE from_session='daemon' AND to_session=? "
        "AND body LIKE ?",
        (session_id, f"%intent #{intent_id} `%"),
    )
    return [int(r["id"]) for r in rows if intent_report_id(str(r["body"])) == intent_id]


def push_step_times(conn: sqlite3.Connection, since: float) -> dict[str, list[float]]:
    """Seconds spent in each step of the pushes that finished since a timestamp, by step name.

    A push from before steps carried their time has none, and adds nothing.
    """
    out: dict[str, list[float]] = {}
    rows = conn.execute(
        "SELECT result FROM intents WHERE action='push' AND finished_at >= ? AND result IS NOT NULL",
        (since,),
    )
    for r in rows:
        try:
            steps = json.loads(r["result"]).get("steps") or []
        except (ValueError, AttributeError):
            continue
        for s in steps:
            if isinstance(s, dict) and isinstance(s.get("s"), int | float) and s.get("step"):
                out.setdefault(str(s["step"]), []).append(float(s["s"]))
    return out


def count_pending_intents(conn: sqlite3.Connection, *, older_than: float = 0.0) -> int:
    """How many intents are waiting — all of them, or only those queued more than
    `older_than` seconds ago. The daemon says this out loud at startup: a backlog
    it is about to refuse is worth one line, and a backlog it is about to RUN is
    worth even more.
    """
    q = "SELECT COUNT(*) AS n FROM intents WHERE status='pending'"
    a: list[Any] = []
    if older_than:
        q += " AND created_at < ?"
        a.append(_now() - older_than)
    return int(conn.execute(q, a).fetchone()["n"])


PUSH_ATTEMPTS = 3  # a push that stops the daemon every time must not run for ever


def reap_stale_intents(
    conn: sqlite3.Connection,
    older_than: float,
    *,
    worker: str | None = None,
    alive: Sequence[str] = (),
) -> list[dict[str, Any]]:
    """A daemon killed mid-action leaves rows stuck in 'running' forever. Fail
    them loudly rather than leaving a queue that silently never drains: a stuck
    row blocks every later intent of its lane. A push goes back in the queue instead, until it
    has been started ``PUSH_ATTEMPTS`` times (REL-12). Returns the intents it failed.

    With ``worker``, fail that worker's running rows whatever their age (a
    daemon exiting with actions it will never finish). Without it, the rows of the
    ``alive`` workers are left alone however old: a push can run longer than any age limit.
    """
    from . import intents

    if worker is not None:
        where, args = "status='running' AND worker=?", (worker,)
    else:
        where, args = "status='running' AND started_at < ?", (_now() - older_than,)
        if alive:
            where += f" AND COALESCE(worker, '') NOT IN ({','.join('?' * len(alive))})"
            args = (*args, *alive)
    ids = []
    for row in conn.execute(
        f"SELECT id, action, attempts FROM intents WHERE {where}", args
    ).fetchall():
        if row["action"] == "push" and row["attempts"] < PUSH_ATTEMPTS:
            intents.requeue(conn, int(row["id"]), now=_now())
        else:
            ids.append(int(row["id"]))
    error = {"error": "daemon died while running this intent"}
    return [
        d
        for i in ids
        if intents.reap(conn, i, result=error, now=_now()) and (d := get_intent(conn, i))
    ]


def list_claims(conn: sqlite3.Connection, *, project: str | None = None) -> list[dict[str, Any]]:
    now = _now()
    q = "SELECT * FROM claims WHERE expires_at>?"
    args: list[Any] = [now]
    if project:
        q += " AND project=?"
        args.append(project)
    q += " ORDER BY acquired_at"
    out = []
    for r in conn.execute(q, args):
        d = dict(r)
        d["holder"] = display_name(get_session(conn, r["holder_session"]), r["holder_session"])
        d["expires_in"] = round(r["expires_at"] - now, 1)
        out.append(d)
    return out


def file_pattern_matches(pattern: str, candidates: list[str]) -> bool:
    """Does a file:<pattern> claim cover any of these paths? A pattern ending in
    "/" is a directory-prefix claim covering the whole subtree; anything else is
    an fnmatch glob or an exact path. Shared by the edit guard and the pusher so
    both agree on what a claim locks.
    """
    from fnmatch import fnmatch

    if pattern.endswith("/"):
        base = pattern.rstrip("/")
        return any(c == base or c.startswith(pattern) for c in candidates)
    return any(fnmatch(c, pattern) for c in candidates)


def file_claim_holders(
    conn: sqlite3.Connection,
    project: str | None,
    files: list[str],
    *,
    exclude_session: str | None = None,
) -> list[dict[str, Any]]:
    """Active file claims (held by anyone but exclude_session) that overlap any of
    `files` (repo-relative paths). Used to tell a pusher whose in-flight work its
    rebase conflict collides with, so it knows whom to coordinate with.
    """
    now = _now()
    hits: list[dict[str, Any]] = []
    q = "SELECT * FROM claims WHERE resource LIKE 'file:%' AND expires_at>?"
    args: list[Any] = [now]
    if project:
        q += " AND project=?"
        args.append(project)
    for r in conn.execute(q, args):
        if exclude_session and r["holder_session"] == exclude_session:
            continue
        pattern = r["resource"][len("file:") :]
        hit = next((f for f in files if file_pattern_matches(pattern, [f])), None)
        if hit:
            hits.append(
                {
                    "resource": r["resource"],
                    "file": hit,
                    "holder": display_name(
                        get_session(conn, r["holder_session"]), r["holder_session"]
                    ),
                }
            )
    return hits


# --------------------------------------------------------------------------- #
# Conditions — machine-wide state every session on the host should know about
# --------------------------------------------------------------------------- #
CONDITION_LEVELS = ("info", "warn", "critical")
# How long a raise stands without a refresh. Producers re-raise on their sweep;
# four sweeps of silence is a dead producer, not a persistent condition.
CONDITION_TTL = 300.0
# How long a cleared condition lingers so the all-clear can reach the sessions
# that heard the raise. They only collect it on their next tool call, and an
# agent can easily spend half an hour on one.
CLEARED_GRACE = 1800.0
# An expired row refreshed at the same level is the same episode continuing —
# unless it has been dark so long that we plainly stopped watching, in which
# case what we know about the interval is nothing, and the honest move is to
# announce it again.
_LOST_AFTER = 60.0


def hostname() -> str:
    return socket.gethostname() or "localhost"


def _level_rank(level: str) -> int:
    try:
        return CONDITION_LEVELS.index(level)
    except ValueError:
        return 0


def _condition_dict(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    try:
        d["data"] = json.loads(r["data"]) if r["data"] else {}
    except (TypeError, ValueError):
        d["data"] = {}
    d["age"] = round(_now() - r["raised_at"], 1)
    return d


def raise_condition(
    conn: sqlite3.Connection,
    *,
    key: str,
    level: str = "warn",
    headline: str,
    advice: str | None = None,
    data: dict[str, Any] | None = None,
    source: str | None = None,
    host: str | None = None,
    ttl_seconds: float = CONDITION_TTL,
) -> dict[str, Any]:
    """Raise or refresh a condition. Returns the row, with `announced` telling
    the caller whether this is news (a new episode) or a heartbeat.

    Refreshing an unchanged condition is deliberately silent — a producer
    sampling every 30 seconds must not re-announce "RAM is low" 120 times an
    hour. The level *changing* is the news, in either direction: an agent told
    to stop starting builds is owed the update when it drops back to a warning.
    """
    host = host or hostname()
    now = _now()
    row = conn.execute("SELECT * FROM conditions WHERE host=? AND key=?", (host, key)).fetchone()

    lost = bool(row) and row["expires_at"] < now - _LOST_AFTER
    fresh = row is None or row["state"] != "raised" or lost
    announced = fresh or (row is not None and row["level"] != level)
    episode = (row["episode"] + 1) if (row and announced) else (row["episode"] if row else 1)
    # `not fresh` already implies row is not None (fresh includes `row is None`), but the
    # type checker can't narrow through the intermediate bool — guard row explicitly.
    raised_at = row["raised_at"] if (row is not None and not fresh) else now

    conn.execute(
        "INSERT INTO conditions(host, key, state, level, headline, advice, data, "
        "source, episode, raised_at, updated_at, expires_at) "
        "VALUES (?,?,'raised',?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(host, key) DO UPDATE SET "
        "state='raised', level=excluded.level, headline=excluded.headline, "
        "advice=excluded.advice, data=excluded.data, source=excluded.source, "
        "episode=excluded.episode, raised_at=excluded.raised_at, "
        "updated_at=excluded.updated_at, expires_at=excluded.expires_at",
        (
            host,
            key,
            level,
            headline,
            advice,
            json.dumps(data) if data else None,
            source,
            episode,
            raised_at,
            now,
            now + ttl_seconds,
        ),
    )
    conn.commit()
    out = _condition_dict(
        conn.execute("SELECT * FROM conditions WHERE host=? AND key=?", (host, key)).fetchone()
    )
    out["announced"] = announced
    return out


def clear_condition(
    conn: sqlite3.Connection,
    *,
    key: str,
    headline: str | None = None,
    host: str | None = None,
    source: str | None = None,
) -> bool:
    """Retract a condition. False if it wasn't raised.

    The row is kept, cleared, for CLEARED_GRACE — that is what lets the all-clear
    be delivered. Only sessions that were told about the raise get told about the
    recovery; announcing good news about a problem you never heard of is noise.
    """
    host = host or hostname()
    now = _now()
    row = conn.execute(
        "SELECT * FROM conditions WHERE host=? AND key=? AND state='raised'",
        (host, key),
    ).fetchone()
    if row is None:
        return False
    conn.execute(
        "UPDATE conditions SET state='cleared', level='info', headline=?, "
        "advice=NULL, data=NULL, source=COALESCE(?, source), episode=episode+1, "
        "updated_at=?, expires_at=? WHERE host=? AND key=?",
        (headline or f"{key}: recovered", source, now, now + CLEARED_GRACE, host, key),
    )
    conn.commit()
    return True


def active_conditions(
    conn: sqlite3.Connection, *, host: str | None = None, include_cleared: bool = False
) -> list[dict[str, Any]]:
    """Conditions currently in force on this host, worst first."""
    host = host or hostname()
    q = "SELECT * FROM conditions WHERE host=? AND expires_at>?"
    if not include_cleared:
        q += " AND state='raised'"
    rows = [_condition_dict(r) for r in conn.execute(q, (host, _now()))]
    rows.sort(key=lambda d: (-_level_rank(d["level"]), d["raised_at"]))
    return rows


def undelivered_conditions(
    conn: sqlite3.Connection, session_id: str, *, host: str | None = None
) -> list[dict[str, Any]]:
    """Condition episodes this session has not been shown yet.

    The `d.episode IS NOT NULL` guard on cleared rows is what keeps a fresh
    session from being handed the tail end of a story it never heard: you are
    only told a condition recovered if you were told it existed.
    """
    host = host or hostname()
    rows = conn.execute(
        "SELECT c.* FROM conditions c "
        "LEFT JOIN condition_deliveries d "
        "  ON d.host=c.host AND d.key=c.key AND d.session_id=? "
        "WHERE c.host=? AND c.expires_at>? "
        "  AND (d.episode IS NULL OR d.episode < c.episode) "
        "  AND (c.state='raised' OR d.episode IS NOT NULL)",
        (session_id, host, _now()),
    ).fetchall()
    out = [_condition_dict(r) for r in rows]
    out.sort(key=lambda d: (-_level_rank(d["level"]), d["raised_at"]))
    return out


def mark_conditions_delivered(
    conn: sqlite3.Connection, session_id: str, conditions: Iterable[dict[str, Any]]
) -> None:
    now = _now()
    conn.executemany(
        "INSERT INTO condition_deliveries(host, key, session_id, episode, delivered_at) "
        "VALUES (?,?,?,?,?) ON CONFLICT(host, key, session_id) DO UPDATE SET "
        "episode=excluded.episode, delivered_at=excluded.delivered_at",
        [(c["host"], c["key"], session_id, c["episode"], now) for c in conditions],
    )
    conn.commit()


CLAIM_KEEP_S = 24 * 3600


def prune_claims(conn: sqlite3.Connection, keep_s: float = CLAIM_KEEP_S) -> int:
    """Delete claims that expired more than ``keep_s`` seconds ago. Returns how many.

    An expired claim is already free to take and is not listed, so the row only fills the table.
    """
    cur = conn.execute("DELETE FROM claims WHERE expires_at<?", (_now() - keep_s,))
    conn.commit()
    return cur.rowcount


def prune_conditions(conn: sqlite3.Connection) -> int:
    """Drop conditions past their expiry, and delivery receipts for conditions
    that no longer exist. Called on the producer's sweep.
    """
    cur = conn.execute("DELETE FROM conditions WHERE expires_at<?", (_now(),))
    conn.execute(
        "DELETE FROM condition_deliveries WHERE NOT EXISTS "
        "(SELECT 1 FROM conditions c WHERE c.host=condition_deliveries.host "
        " AND c.key=condition_deliveries.key)"
    )
    conn.commit()
    return cur.rowcount


# --------------------------------------------------------------------------- #
# Schedule / wind-down (the attention engine's stop lines)
# --------------------------------------------------------------------------- #
# How long after its line a stop stays in force. A stop at 23:00 keeps nudging
# "you're past your stop" into the small hours if the human works on; the next
# day's stop supersedes it, but absent that we stop honouring a line this long
# past it so a forgotten stop doesn't haunt tomorrow morning.
SCHEDULE_STALE_AFTER = 8 * 3600.0


def set_stop(
    conn: sqlite3.Connection,
    *,
    line_at: float,
    scope: str = "global",
    created_by: str | None = None,
    host: str | None = None,
) -> dict[str, Any]:
    """Set the stop line for ``scope`` on this host, retiring any prior active
    stop for the same scope (one line per scope — a new one replaces it rather
    than stacking). Returns the new row.
    """
    host = host or hostname()
    now = _now()
    conn.execute(
        "UPDATE schedule SET active=0 WHERE host=? AND scope=? AND kind='stop' AND active=1",
        (host, scope),
    )
    cur = conn.execute(
        "INSERT INTO schedule(host, scope, kind, label, line_at, ends_at, created_by, "
        "created_at, active) VALUES (?,?,'stop',NULL,?,NULL,?,?,1)",
        (host, scope, line_at, created_by, now),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM schedule WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def clear_stops(
    conn: sqlite3.Connection, *, scope: str | None = None, host: str | None = None
) -> int:
    """Retire active stop lines on this host, optionally only for one ``scope``.
    Returns how many were retired.
    """
    host = host or hostname()
    q = "UPDATE schedule SET active=0 WHERE host=? AND kind='stop' AND active=1"
    params: list[Any] = [host]
    if scope is not None:
        q += " AND scope=?"
        params.append(scope)
    cur = conn.execute(q, params)
    conn.commit()
    return cur.rowcount


def active_stops(conn: sqlite3.Connection, *, host: str | None = None) -> list[dict[str, Any]]:
    """Active, non-stale stop lines on this host, soonest line first."""
    host = host or hostname()
    now = _now()
    rows = conn.execute(
        "SELECT * FROM schedule WHERE host=? AND kind='stop' AND active=1 "
        "AND line_at > ? ORDER BY line_at ASC",
        (host, now - SCHEDULE_STALE_AFTER),
    ).fetchall()
    return [dict(r) for r in rows]


def governing_stop(
    conn: sqlite3.Connection, session_id: str, *, host: str | None = None
) -> dict[str, Any] | None:
    """The stop line a given session is steered by: the soonest active line
    whose scope is ``global`` or matches the session's own project. None when no
    line governs it — which is most of the time, so the nudge stays silent.
    """
    me = get_session(conn, session_id)
    project = me["project"] if me else None
    for row in active_stops(conn, host=host):
        if row["scope"] == "global" or (project and row["scope"] == project):
            return row
    return None


def winddown_due(conn: sqlite3.Connection, schedule_id: int, session_id: str, step: int) -> bool:
    """True if ``step`` is a NEW escalation step for this session on this line
    (strictly past the highest it has been shown), recording it when so. Step 0
    (outside the window) is never due. The record-on-true keeps the stamp and the
    nudge from drifting apart, exactly like ``_throttle_due``.
    """
    if step <= 0:
        return False
    row = conn.execute(
        "SELECT step FROM schedule_deliveries WHERE schedule_id=? AND session_id=?",
        (schedule_id, session_id),
    ).fetchone()
    if row is not None and row["step"] >= step:
        return False
    conn.execute(
        "INSERT INTO schedule_deliveries(schedule_id, session_id, step, delivered_at) "
        "VALUES (?,?,?,?) ON CONFLICT(schedule_id, session_id) DO UPDATE SET "
        "step=excluded.step, delivered_at=excluded.delivered_at",
        (schedule_id, session_id, step, _now()),
    )
    conn.commit()
    return True


# --------------------------------------------------------------------------- #
# Subscription limit samples
# --------------------------------------------------------------------------- #
def add_plan_sample(
    conn: sqlite3.Connection,
    account: str,
    limit_key: str,
    at: float,
    percent: float,
    resets_at: float,
) -> None:
    """Record one fetched percent of a limit. A repeat of the same ``at`` is ignored."""
    with conn:
        conn.execute(
            "INSERT OR IGNORE INTO plan_samples (account, limit_key, at, percent, resets_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (account, limit_key, at, percent, resets_at),
        )


def plan_samples(conn: sqlite3.Connection, account: str, limit_key: str) -> list[sqlite3.Row]:
    """All samples of one account's limit, oldest first."""
    return conn.execute(
        "SELECT at, percent, resets_at FROM plan_samples "
        "WHERE account = ? AND limit_key = ? ORDER BY at",
        (account, limit_key),
    ).fetchall()

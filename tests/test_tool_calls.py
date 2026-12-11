"""Every MCP tool call is a row in metrics.db: the tool, the time and how it ended, no arguments."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from cabildo import metrics
from cabildo.mcp_stdio import Call, McpServer, ToolError

NOW = 1_800_000_000.0
DAY = 86400.0


def _server(seen: list[Call]) -> McpServer:
    mcp = McpServer("t", on_call=seen.append)

    @mcp.tool()
    def fine(secret: str = "") -> dict:
        return {"ok": True, "echo": secret}

    @mcp.tool()
    def refuses() -> dict:
        return {"ok": False, "error": "no"}

    @mcp.tool()
    def breaks() -> str:
        msg = "boom"
        raise KeyError(msg)

    @mcp.tool()
    def needs(count: int) -> str:
        return str(count)

    return mcp


def _call(mcp: McpServer, name: str, args: dict | None = None):
    return asyncio.run(mcp.call_tool(name, args))


def test_a_good_call_is_observed_with_its_time():
    seen: list[Call] = []
    _call(_server(seen), "fine", {"secret": "hunter2"})
    (call,) = seen
    assert (call.server, call.tool, call.ok, call.error) == ("t", "fine", True, "")
    assert call.ms >= 0.0


def test_a_tool_that_answers_ok_false_is_an_error():
    seen: list[Call] = []
    _call(_server(seen), "refuses")
    assert (seen[0].ok, seen[0].error) == (False, "ok=false")


def test_a_tool_that_raises_is_an_error_named_by_its_class():
    seen: list[Call] = []
    with pytest.raises(ToolError):
        _call(_server(seen), "breaks")
    assert (seen[0].ok, seen[0].error) == (False, "KeyError")


def test_wrong_arguments_are_an_error_of_their_own():
    seen: list[Call] = []
    with pytest.raises(ToolError):
        _call(_server(seen), "needs", {"count": "many"})
    assert seen[0].error == "invalid arguments"


def test_a_call_to_no_tool_is_not_observed():
    seen: list[Call] = []
    with pytest.raises(Exception, match="Unknown tool"):
        _call(_server(seen), "nope")
    assert seen == []


def test_a_failing_observer_does_not_fail_the_call():
    def broken(_call: Call) -> None:
        raise RuntimeError

    mcp = McpServer("t", on_call=broken)

    @mcp.tool()
    def one() -> str:
        return "1"

    assert [b.__dict__ for b in _call(mcp, "one")] == [{"type": "text", "text": "1"}]


def test_a_recorded_call_is_a_row_without_arguments(home):
    metrics.record_call(Call("cabildo", "send", 12.5, False, "ok=false"))
    conn = metrics.connect()
    try:
        row = conn.execute("SELECT * FROM tool_calls").fetchone()
    finally:
        conn.close()
    assert (row["server"], row["tool"], row["ms"], row["ok"], row["error"]) == (
        "cabildo",
        "send",
        12.5,
        0,
        "ok=false",
    )
    assert set(row.keys()) == {"id", "at", "server", "tool", "ms", "ok", "error", "session_id"}


def test_recording_follows_the_metrics_file_of_the_moment(home, tmp_path, monkeypatch):
    metrics.record_call(Call("s", "a", 1.0, True))
    other = tmp_path / "other"
    monkeypatch.setenv("CABILDO_HOME", str(other))
    metrics.record_call(Call("s", "b", 1.0, True))
    conn = sqlite3.connect(other / "metrics.db")
    assert [r[0] for r in conn.execute("SELECT tool FROM tool_calls")] == ["b"]
    conn.close()


def test_a_failure_to_write_is_swallowed(home, monkeypatch):
    def broken(**_k: object) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(metrics, "connect", broken)
    monkeypatch.setattr(metrics, "_calls", None)
    metrics.record_call(Call("s", "a", 1.0, True))


def test_the_summary_counts_calls_errors_and_the_95th_percentile(home):
    conn = metrics.connect()
    for i in range(1, 101):
        conn.execute(
            "INSERT INTO tool_calls(at, server, tool, ms, ok, error) VALUES (?,?,?,?,?,?)",
            (NOW, "cabildo", "send", float(i), int(i % 10 != 0), "" if i % 10 else "ok=false"),
        )
    conn.execute(
        "INSERT INTO tool_calls(at, server, tool, ms, ok) VALUES (?, 'cabildo', 'inbox', 2, 1)",
        (NOW,),
    )
    conn.commit()
    top, second = metrics.tool_summary(conn, 0.0)
    assert (top["tool"], top["calls"], top["errors"], top["p95_ms"]) == ("send", 100, 10, 95.0)
    assert (second["tool"], second["calls"]) == ("inbox", 1)
    conn.close()


def test_prune_deletes_old_calls(home):
    conn = metrics.connect()
    for at in (NOW - 40 * DAY, NOW - DAY):
        conn.execute(
            "INSERT INTO tool_calls(at, server, tool, ms, ok) VALUES (?, 's', 't', 1, 1)", (at,)
        )
    conn.commit()
    metrics.prune(conn, NOW)
    assert [r[0] for r in conn.execute("SELECT at FROM tool_calls")] == [NOW - DAY]
    conn.close()


def test_cost_lists_the_tools_called_and_the_tools_never_called(
    home, capsys, monkeypatch, tmp_path
):
    from cabildo import cli, mcp_server, transcript

    monkeypatch.setattr(transcript, "transcript_root", lambda: tmp_path / "no-transcripts")
    metrics.record_call(Call("cabildo", "send", 3.0, True))
    metrics.record_call(Call("cabildo", "send", 4.0, False, "ok=false"))
    assert cli.main(["cost", "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert "MCP tool calls" in out and "recording since" in out
    assert "send" in out
    total = len(mcp_server.mcp._tools)
    assert f"never called ({total - 1} of {total})" in out

"""rooms.py: the project and topics of a session, read from the bus DB."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from cabildo import names, store
from cabildo.workspace import rooms
from cabildo.workspace.rooms import NO_ROOMS, Rooms


def register(session_id: str, project_name: str, *topics: str) -> None:
    conn = store.connect()
    store.register_session(conn, session_id, project_name=project_name)
    for topic in topics:
        store.ensure_topic(conn, topic)
        store.subscribe(conn, session_id, topic)
    conn.commit()
    conn.close()


def test_load_returns_project_and_sorted_topics_of_a_registered_session() -> None:
    register("s1", "cabildo", "proj:cabildo", "general", "design")
    found = rooms.load(["s1"])
    assert found["s1"] == Rooms(
        project="cabildo",
        topics=("design", "general", "proj:cabildo"),
        scopes=(("proj:cabildo", "project"),),
        agent=names.robot_name("s1"),
    )


def test_load_leaves_out_a_session_the_bus_does_not_know() -> None:
    register("s1", "cabildo")
    assert set(rooms.load(["s1", "unknown"])) == {"s1"}


def test_load_is_empty_when_there_is_no_bus_db(bus_home: Path) -> None:
    assert not bus_home.exists()
    assert rooms.load(["s1"]) == {}
    assert not bus_home.exists()  # reading never creates the DB


def test_load_with_no_ids_does_not_open_the_db(bus_home: Path) -> None:
    assert rooms.load([]) == {}
    assert not bus_home.exists()


def test_label_shows_each_topic_with_a_hash_and_nothing_for_no_rooms() -> None:
    assert rooms.label(Rooms("cabildo", ("general", "proj:cabildo"))) == "#general #proj:cabildo"
    assert rooms.label(NO_ROOMS) == ""


def test_the_panel_row_shows_the_rooms_on_its_third_line(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("Fix the login bug"))
    register("s1", "cabildo", "general", "proj:cabildo")
    [row] = sessions.build_rows(None)
    assert row.rooms == NO_ROOMS  # build_rows reads transcripts only; the app joins the bus

    [joined] = sessions.attach_rooms([row])
    text = SwitcherApp._session_text(joined, 100)
    first, _where, third, fourth = text.plain.split("\n")
    assert "Fix the login bug" in first
    assert third == f"@{names.robot_name('s1')} +2"
    assert fourth == "no role"


def test_the_panel_row_without_a_bus_entry_has_no_rooms_text(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("Fix the login bug"))
    [row] = sessions.build_rows(None)
    assert "#" not in SwitcherApp._session_text(row, 80).plain


def test_the_lines_never_exceed_the_width_and_keep_the_rooms(transcript) -> None:
    from dataclasses import replace

    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("Fix the login bug", branch="main"))
    [row] = sessions.build_rows(None)
    topics = ("alpha", "beta", "general", "gamma", "proj:cabildo")
    for width in (14, 30, 40, 80):
        for n in (0, 2, 5):
            r = replace(row, rooms=Rooms("cabildo", topics[:n]))
            lines = SwitcherApp._session_text(r, width).plain.split("\n")[1:]
            assert all(len(line) <= width for line in lines), (width, n, lines)
            assert len(lines) == (2 if n else 1), (width, n, lines)
            if n:
                assert lines[1].startswith("#"), (width, n, lines)


def test_short_path_with_no_room_returns_at_most_an_ellipsis() -> None:
    from cabildo.workspace.modeline import short_path

    assert short_path("/a/long/path", 1) == "…"
    assert short_path("/a/long/path", 0) == ""
    assert short_path("/a/long/path", -3) == ""


def test_load_handles_more_ids_than_sqlite_allows_in_one_query() -> None:
    register("s1", "cabildo", "general")
    ids = [f"x{i}" for i in range(1500)] + ["s1"]
    assert set(rooms.load(ids)) == {"s1"}


def test_label_shows_the_scope_of_a_topic_that_leaves_the_machine() -> None:
    r = Rooms("cabildo", ("general", "lan"), (("lan", "shared"),))
    assert rooms.label(r) == "#general #lan(shared)"


def test_label_leaves_out_the_project_scope_of_a_proj_topic() -> None:
    r = Rooms("cabildo", ("general", "proj:cabildo"), (("proj:cabildo", "project"),))
    assert rooms.label(r) == "#general #proj:cabildo"


def test_session_row_shows_the_agent_name_before_the_rooms(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    register("s1", "cabildo", "general")
    transcript("s1", user("Fix the login bug", branch="main"))
    [row] = sessions.attach_rooms(sessions.build_rows(None))
    lines = SwitcherApp._session_text(row, 80).plain.split("\n")
    assert lines[-2].startswith(f"@{names.robot_name('s1')} +")


# --------------------------------------------------------------------------- #
# Roles: the fourth line of an agent's row
# --------------------------------------------------------------------------- #
def test_load_reads_the_roles_a_session_holds_by_set_role_and_by_tag(monkeypatch) -> None:
    from cabildo import config

    monkeypatch.setattr(
        config,
        "role_specs",
        lambda *a, **k: {
            "pm": config.Role("pm", "Needs."),
            "backend": config.Role("backend", "Src."),
        },
    )
    register("s1", "cabildo")
    register("s2", "cabildo")
    conn = store.connect()
    store.set_role(conn, "s1", "Reviewer", None)
    store.log_tag_change(conn, "k", ["s1"], "pm", "add")
    store.log_tag_change(conn, "k2", ["s2"], "wip", "add")  # a tag that is not a role
    conn.close()
    found = rooms.load(["s1", "s2"])
    assert found["s1"].roles == ("pm", "reviewer")
    assert found["s2"].roles == ()


def test_the_row_of_an_agent_shows_each_role_and_the_one_without_says_so(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import ROLE_STYLE, SwitcherApp

    register("s1", "cabildo", "general")
    conn = store.connect()
    store.set_role(conn, "s1", "pm", None)
    conn.close()
    transcript("s1", user("Plan the work", branch="main"))
    [row] = sessions.attach_rooms(sessions.build_rows(None))
    text = SwitcherApp._session_text(row, 80)
    assert text.plain.split("\n")[-1].strip() == "pm"
    assert any(span.style == ROLE_STYLE for span in text.spans)
    bare = replace(row, rooms=replace(row.rooms, roles=()))
    assert SwitcherApp._session_text(bare, 80).plain.split("\n")[-1] == "no role"


def test_a_row_that_is_not_on_the_bus_has_no_role_line(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("Plan the work"))
    [row] = sessions.build_rows(None)
    assert len(SwitcherApp._session_text(row, 80).plain.split("\n")) == 2


def test_the_role_line_never_runs_past_the_width(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("Plan the work", branch="main"))
    [row] = sessions.build_rows(None)
    many = replace(row, rooms=Rooms("cabildo", (), agent="a", roles=("backend", "reviewer", "pm")))
    for width in (10, 20, 80):
        last = SwitcherApp._session_text(many, width).plain.split("\n")[-1]
        assert len(last) <= width, (width, last)


def test_load_names_the_held_roles_whose_preferred_model_is_not_the_one_running(
    monkeypatch,
) -> None:
    from cabildo import config

    specs = {
        "pm": config.Role("pm", model="opus"),
        "backend": config.Role("backend", model="sonnet"),
        "docs": config.Role("docs"),
    }
    monkeypatch.setattr(config, "role_specs", lambda *a, **k: dict(specs))
    monkeypatch.setattr(config, "roles", lambda *a, **k: {n: r.text for n, r in specs.items()})
    register("s1", "cabildo")
    register("s2", "cabildo")
    conn = store.connect()
    store.set_session_model(conn, "s1", "claude-sonnet-5-5")
    store.set_session_model(conn, "s2", "claude-opus-5-5")
    for sid in ("s1", "s2"):
        for role in ("pm", "backend", "docs"):
            store.log_tag_change(conn, f"{sid}-{role}", [sid], role, "add")
    conn.close()
    found = rooms.load(["s1", "s2"])
    assert found["s1"].off_model == (("pm", "opus"),)
    assert found["s2"].off_model == (("backend", "sonnet"),)


def test_the_row_marks_a_role_on_another_model_with_the_model_it_wants(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import OFF_MODEL_STYLE, ROLE_STYLE, SwitcherApp

    transcript("s1", user("Plan the work", branch="main"))
    [row] = sessions.build_rows(None)
    r = Rooms("cabildo", (), agent="a", roles=("backend", "pm"), off_model=(("pm", "opus"),))
    text = SwitcherApp._session_text(replace(row, rooms=r), 80)
    assert text.plain.split("\n")[-1].split() == ["backend", "pm", "wants", "opus"]
    styles = [span.style for span in text.spans]
    assert ROLE_STYLE in styles and OFF_MODEL_STYLE in styles


def test_the_role_badge_strips_a_per_instance_slug_to_its_base_role(transcript) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import ROLE_STYLE, SwitcherApp

    transcript("s1", user("work", branch="main"))
    [row] = sessions.build_rows(None)
    r = Rooms("cabildo", (), agent="a", roles=("staff-engineer:15-12-2026-task-name",))
    text = SwitcherApp._session_text(replace(row, rooms=r), 80)
    last = text.plain.split("\n")[-1]
    assert "staff-engineer" in last
    assert "15-12-2026" not in last
    assert ":" not in last
    assert any(span.style == ROLE_STYLE for span in text.spans)


def test_the_role_badge_shows_a_per_instance_base_role_once_when_multiple_instances_exist(
    transcript,
) -> None:
    from lines import user

    from cabildo.workspace import sessions
    from cabildo.workspace.app import SwitcherApp

    transcript("s1", user("work", branch="main"))
    [row] = sessions.build_rows(None)
    r = Rooms("cabildo", (), agent="a", roles=("eng:task1", "eng:task2"))
    text = SwitcherApp._session_text(replace(row, rooms=r), 80)
    last = text.plain.split("\n")[-1]
    assert last.count("eng") == 1


def test_creator_is_set_only_for_a_conversation_an_agent_created() -> None:
    register("mine", "cabildo")
    register("theirs", "cabildo")
    conn = store.connect()
    conn.execute(
        "INSERT INTO conversations (conversation, do_not_resume, creator) VALUES (?, 0, ?)",
        ("theirs", "robot-1"),
    )
    conn.execute("INSERT INTO conversations (conversation, do_not_resume) VALUES ('mine', 0)")
    conn.commit()
    conn.close()

    assert rooms.load_creators(["mine", "theirs", "unknown"]) == {"theirs": "robot-1"}

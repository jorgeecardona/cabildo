"""who_knows: ranks the projects that match a question, and shows text only where it may."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest

from cabildo import knows, store
from cabildo import mcp_server as srv
from tests.conftest import make_session

DAY = 86400.0


def decision(
    conn: Any, project: str, title: str, body: str = "", *, days: float = 1, sid: str = "s1"
) -> None:
    conn.execute(
        "INSERT INTO decisions(created_at, session_id, project_name, title, body) VALUES(?,?,?,?,?)",
        (time.time() - days * DAY, sid, project, title, body),
    )
    conn.commit()


def prompt(
    conn: Any, project: str, text: str, *, days: float = 1, sid: str = "s1", uuid: str | None = None
) -> None:
    conn.execute(
        "INSERT INTO transcript_messages(session_id, uuid, ts, role, project_name, body) VALUES(?,?,?,?,?,?)",
        (sid, uuid or f"u{time.monotonic_ns()}", time.time() - days * DAY, "user", project, text),
    )
    conn.commit()


def ask(
    conn: Any, question: str, *, home: str = "alpha", visible: set[str] | None = None, **kw: Any
) -> list[knows.Match]:
    return knows.search(conn, question, home=home, visible=visible, **kw)


def test_the_words_of_a_question_skip_filler_and_repeats() -> None:
    assert knows.words("How do we retry the Stripe webhook, stripe?") == [
        "retry",
        "stripe",
        "webhook",
    ]
    assert knows.words("a an the") == []


def test_the_project_with_the_decision_ranks_before_the_one_that_only_was_asked(conn: Any) -> None:
    decision(conn, "billing", "Retry Stripe webhooks with backoff", "Five tries over one hour.")
    prompt(conn, "web", "can you look at the stripe webhook page in the dashboard please")
    found = ask(conn, "stripe webhook retries", visible={"billing", "web", "alpha"})
    assert [m.project for m in found] == ["billing", "web"]
    assert dict(found[0].counts) == {"decision": 1}
    assert found[0].evidence[0].kind == "decision"


def test_an_old_record_counts_less_than_a_new_one(conn: Any) -> None:
    decision(conn, "old", "Kafka consumer groups are named by team", days=170)
    decision(conn, "new", "Kafka consumer groups are named by team", days=2)
    found = ask(conn, "kafka consumer groups", visible=None)
    assert [m.project for m in found] == ["new", "old"]
    assert found[0].score > 4 * found[1].score


def test_a_record_older_than_the_keep_window_is_not_indexed(conn: Any) -> None:
    decision(conn, "ancient", "Kafka consumer groups", days=knows.KEEP_DAYS + 5)
    assert ask(conn, "kafka consumer groups", visible=None) == []


@pytest.mark.parametrize(
    "text",
    [
        "go",
        "thanks, that looks right",
        "The cabildo-push plugin sent a message: stripe webhook retries are 1 held message",
        "This session is being continued from a previous conversation about stripe webhook retries",
        "<command-name>stripe webhook retries and more words here</command-name>",
    ],
)
def test_acknowledgements_and_plugin_text_are_not_indexed(conn: Any, text: str) -> None:
    prompt(conn, "noise", text)
    assert ask(conn, "stripe webhook retries", visible=None) == []


def test_messages_of_the_daemon_and_automatic_messages_are_not_indexed(conn: Any) -> None:
    for sender, auto in (("daemon", 0), ("s1", 1)):
        conn.execute(
            "INSERT INTO messages(created_at, from_session, project, body, auto) VALUES(?,?,?,?,?)",
            (time.time(), sender, "alpha", "stripe webhook retries are green everywhere", auto),
        )
    conn.commit()
    assert ask(conn, "stripe webhook retries", visible=None) == []


def test_a_project_the_asker_cannot_see_shows_counts_and_no_text(conn: Any) -> None:
    make_session(conn, "s1", project="/r/secret", project_name="secret", handle="spy")
    decision(conn, "secret", "Our Stripe webhook secret rotates monthly", "see vault item 42")
    found = ask(conn, "stripe webhook", home="alpha", visible={"alpha"})
    (match,) = found
    assert match.reach == "request_access"
    assert dict(match.counts) == {"decision": 1}
    assert match.agents == ()
    assert [e.text for e in match.evidence] == [""]
    assert "vault" not in str(match.as_dict(time.time()))


def test_a_visible_project_shows_the_agents_and_the_matching_text(conn: Any) -> None:
    make_session(conn, "s1", project="/r/billing", project_name="billing", handle="payer")
    decision(conn, "billing", "Stripe webhooks retry five times", sid="s1")
    (match,) = ask(conn, "stripe webhook", home="alpha", visible={"alpha", "billing"})
    assert match.reach == "linked"
    assert [a.name for a in match.agents] == ["@payer"]
    assert match.agents[0].active
    assert "retry five times" in match.evidence[0].text


def test_the_asker_is_not_in_the_agents_and_its_own_project_says_so(conn: Any) -> None:
    make_session(conn, "me", project="/r/alpha", project_name="alpha", handle="asker")
    make_session(conn, "peer", project="/r/alpha", project_name="alpha", handle="peer")
    decision(conn, "alpha", "Stripe webhook idempotency keys", sid="me")
    decision(conn, "alpha", "Stripe webhook signature check", sid="peer")
    (match,) = ask(conn, "stripe webhook", home="alpha", visible={"alpha"}, me="me")
    assert match.reach == "your project"
    assert [a.name for a in match.agents] == ["@peer"]


def test_a_role_and_its_responsibilities_make_a_session_findable_and_follow_changes(
    conn: Any,
) -> None:
    make_session(conn, "s1", project="/r/ops", project_name="ops", handle="ops1")
    conn.execute(
        "UPDATE sessions SET role='release manager', responsibilities='tags and PyPI' WHERE session_id='s1'"
    )
    conn.commit()
    (match,) = ask(conn, "who handles pypi releases", visible=None)
    assert match.project == "ops"
    assert dict(match.counts) == {"role": 1}
    conn.execute(
        "UPDATE sessions SET role='tester', responsibilities='flaky tests' WHERE session_id='s1'"
    )
    conn.commit()
    assert ask(conn, "pypi", visible=None) == []
    assert [m.project for m in ask(conn, "flaky tests", visible=None)] == ["ops"]


def test_syncing_again_adds_only_what_is_new(conn: Any) -> None:
    decision(conn, "billing", "Stripe webhook retries")
    knows.sync(conn)
    first = conn.execute("SELECT count(*) FROM know_docs").fetchone()[0]
    knows.sync(conn)
    assert conn.execute("SELECT count(*) FROM know_docs").fetchone()[0] == first == 1
    decision(conn, "billing", "Stripe webhook signatures")
    knows.sync(conn)
    assert conn.execute("SELECT count(*) FROM know_docs").fetchone()[0] == 2


@pytest.mark.parametrize(
    "question", ['"', "stripe*", "NEAR(a b)", "a AND OR", "x'; DROP TABLE decisions; --", "(("]
)
def test_odd_characters_in_a_question_never_break_the_search(conn: Any, question: str) -> None:
    decision(conn, "billing", "Stripe webhook retries")
    try:
        ask(conn, question, visible=None)
    except knows.KnowsError:
        pass  # no word left to search
    assert conn.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1


def test_a_question_with_no_word_is_refused(conn: Any) -> None:
    with pytest.raises(knows.KnowsError, match="few words"):
        ask(conn, "the a of", visible=None)


def test_the_description_is_the_config_value_or_the_readme_for_agents_that_may_read(
    conn: Any, tmp_path: Path
) -> None:
    root = tmp_path / "billing"
    (root / ".cabildo").mkdir(parents=True)
    (root / "README.md").write_text(
        "---\ntitle: x\n---\n# Billing\n\nCharges cards and sends invoices.\n\nMore.\n"
    )
    make_session(conn, "s1", project=str(root), project_name="billing")
    decision(conn, "billing", "Stripe webhook retries")
    seen = ask(conn, "stripe", visible={"alpha", "billing"})[0]
    hidden = ask(conn, "stripe", visible={"alpha"})[0]
    assert seen.description == "Charges cards and sends invoices."
    assert hidden.description == ""  # a README is not written to be shown to everyone
    (root / ".cabildo" / "config.toml").write_text('description = "Cards and invoices."\n')
    assert ask(conn, "stripe", visible={"alpha"})[0].description == "Cards and invoices."


def test_the_tool_answers_with_the_bus_rules_and_never_raises(
    conn: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    make_session(conn, "me", project="/r/alpha", project_name="alpha", handle="asker")
    make_session(conn, "s1", project="/r/billing", project_name="billing", handle="payer")
    decision(conn, "billing", "Stripe webhooks retry five times", sid="s1")
    monkeypatch.setattr(srv, "_me", lambda _conn: "me")
    monkeypatch.setattr(srv, "_visible_projects", lambda _conn, _sid: {"alpha"})
    (answer,) = srv.who_knows("stripe webhook")
    assert answer["project"] == "billing"
    assert answer["reach"] == "request_access"
    assert answer["agents"] == []
    assert srv.who_knows("the a") == [{"error": "give a few words about what you need to know"}]
    assert store.get_session(conn, "me") is not None


def test_a_search_before_a_time_ignores_later_records_and_the_present() -> None:
    conn = store.connect()
    make_session(conn, "s1", project="/repo/alpha", project_name="alpha")
    prompt(conn, "alpha", "migrate the invoice export to the new ledger", days=10)
    prompt(conn, "alpha", "migrate the invoice export again after the ledger change", days=1)
    cut = time.time() - 5 * DAY
    found = ask(conn, "invoice export ledger", before=cut)
    assert [m.project for m in found] == ["alpha"]
    assert found[0].counts == {"prompt": 1}
    assert ask(conn, "invoice export ledger", before=time.time() - 20 * DAY) == []

"""A browser server's place at the native messaging host, and the code that runs it (LIFE-1)."""

from __future__ import annotations

import io
import socket

import pytest

pytest.importorskip("musil")  # Python >=3.12
from musil import check

from cabildo.browser import chrome_host, slot_model


def test_the_slot_model_holds() -> None:
    result = check(slot_model.MODEL)
    assert result.ok, result


@pytest.mark.parametrize(("several", "other_gets_in"), [(True, True), (False, False)])
def test_the_host_keeps_one_server_for_each_project(several: bool, other_gets_in: bool) -> None:
    host = chrome_host.Host(io.BytesIO())
    host._several = several
    ends = [socket.socketpair() for _ in range(3)]
    mine, again, other = (
        chrome_host._Slot(host, chrome_host._Client(pair[0], name, project))
        for pair, name, project in zip(ends, ("a", "b", "c"), ("p", "p", "q"), strict=True)
    )
    try:
        assert mine.step("connect")
        assert not again.step("connect")
        assert other.step("connect") is other_gets_in
        assert mine.step("leave")
        assert not mine.step("leave")
    finally:
        for pair in ends:
            for end in pair:
                end.close()

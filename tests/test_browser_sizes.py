"""Tests for ``cabildo.browser.sizes`` and the CLI wiring of ``browser serve --size``."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from cabildo.browser.sizes import DEFAULT_SIZE, GROUPS, SIZES, Size, parse

# ---------------------------------------------------------------------------
# parse: preset names
# ---------------------------------------------------------------------------


def test_parse_default_returns_1280x800() -> None:
    s = parse("default")
    assert s.width == 1280
    assert s.height == 800


def test_parse_iphone15() -> None:
    s = parse("iphone-15")
    assert s.width == 393
    assert s.height == 659


def test_parse_case_insensitive() -> None:
    assert parse("iPhone-15") == parse("iphone-15")
    assert parse("LAPTOP-14") == parse("laptop-14")


def test_parse_alias_phone() -> None:
    assert parse("phone") == parse("iphone-15")


def test_parse_alias_tablet() -> None:
    assert parse("tablet") == parse("ipad")


def test_parse_alias_laptop() -> None:
    assert parse("laptop") == parse("laptop-14")


def test_all_named_presets_parse() -> None:
    for s in SIZES:
        result = parse(s.name)
        assert result.width == s.width
        assert result.height == s.height


# ---------------------------------------------------------------------------
# parse: landscape suffix
# ---------------------------------------------------------------------------


def test_landscape_swaps_width_height() -> None:
    portrait = parse("iphone-15")
    landscape = parse("iphone-15-landscape")
    assert landscape.width == portrait.height
    assert landscape.height == portrait.width
    assert landscape.name == "iphone-15-landscape"


def test_ipad_landscape() -> None:
    portrait = parse("ipad")
    landscape = parse("ipad-landscape")
    assert landscape.width == portrait.height
    assert landscape.height == portrait.width


def test_laptop_does_not_support_landscape() -> None:
    # Laptops are not in the phone/tablet group.
    with pytest.raises(ValueError, match="unknown size"):
        parse("laptop-14-landscape")


# ---------------------------------------------------------------------------
# parse: WIDTHxHEIGHT
# ---------------------------------------------------------------------------


def test_parse_explicit_dimensions() -> None:
    s = parse("1280x800")
    assert s.width == 1280
    assert s.height == 800
    assert s.name == "1280x800"


def test_parse_minimum_dimensions() -> None:
    s = parse("200x200")
    assert s.width == 200


def test_parse_maximum_dimensions() -> None:
    s = parse("7680x4320")
    assert s.width == 7680


def test_parse_dimensions_too_small() -> None:
    with pytest.raises(ValueError, match="between 200 and 7680"):
        parse("100x800")


def test_parse_dimensions_too_large() -> None:
    with pytest.raises(ValueError, match="between 200 and 7680"):
        parse("7681x1080")


# ---------------------------------------------------------------------------
# parse: bad input lists presets
# ---------------------------------------------------------------------------


def test_bad_name_lists_presets() -> None:
    with pytest.raises(ValueError) as exc_info:
        parse("not-a-preset")
    msg = str(exc_info.value)
    assert "iphone-15" in msg
    assert "laptop-14" in msg
    assert "desktop" in msg


def test_prefix_not_accepted() -> None:
    # A unique prefix like "iphone" is not a valid name.
    with pytest.raises(ValueError, match="unknown size"):
        parse("iphone")


# ---------------------------------------------------------------------------
# SIZES and GROUPS structure
# ---------------------------------------------------------------------------


def test_default_size_constant() -> None:
    assert DEFAULT_SIZE.width == 1280
    assert DEFAULT_SIZE.height == 800
    assert DEFAULT_SIZE.name == "default"


def test_all_sizes_are_frozen() -> None:
    for s in SIZES:
        assert isinstance(s, Size)
        with pytest.raises((AttributeError, TypeError)):
            s.width = 0  # type: ignore[misc]


def test_groups_cover_all_sizes() -> None:
    grouped = {s for group in GROUPS.values() for s in group}
    assert set(SIZES) == grouped


# ---------------------------------------------------------------------------
# CLI: cabildo browser sizes (output, no browser opened)
# ---------------------------------------------------------------------------


def test_cli_browser_sizes_prints_table(capsys: pytest.CaptureFixture[str]) -> None:
    from cabildo import cli

    result = cli.main(["browser", "sizes"])
    assert result == 0
    out = capsys.readouterr().out
    assert "iphone-15" in out
    assert "laptop-14" in out
    assert "desktop" in out
    assert "393" in out  # iphone-15 width


# ---------------------------------------------------------------------------
# CLI: cabildo browser serve --size (parse + reject, no browser opened)
# ---------------------------------------------------------------------------


def test_cli_serve_bad_size_exits_nonzero(capsys: pytest.CaptureFixture[str]) -> None:
    from cabildo import cli

    result = cli.main(["browser", "serve", "--size", "not-a-valid-size"])
    assert result != 0
    err = capsys.readouterr().err
    assert "not-a-valid-size" in err or "unknown size" in err


def test_cli_serve_valid_size_builds_session() -> None:
    from cabildo import cli
    from cabildo.browser.sizes import parse

    # Patch serve so no browser opens.
    launched: list[object] = []

    def fake_serve(session: object) -> int:
        launched.append(session)
        return 0

    with patch("cabildo.browser.server.serve", side_effect=fake_serve):
        result = cli.main(["browser", "serve", "--size", "iphone-15"])

    assert result == 0
    assert len(launched) == 1
    session = launched[0]
    assert hasattr(session, "size")
    assert session.size == parse("iphone-15")  # type: ignore[union-attr]

"""Bad numbers, dates and verdict lists are one-line usage errors, never a traceback and never a
quiet empty result. A fuzz run with depth 0 tries zero mutants and would read as "no bypasses"."""

from __future__ import annotations

import pytest

from hook_gauntlet.cli import main

from .conftest import EXAMPLES, NAIVE

HISTORY = str(EXAMPLES / "history")


def usage_error(capsys: pytest.CaptureFixture[str], *argv: str) -> str:
    with pytest.raises(SystemExit) as exc:
        main(list(argv))
    assert exc.value.code == 2
    return capsys.readouterr().err


@pytest.mark.parametrize("argv, fragment", [
    (("fuzz", "--depth", "0"), "depth must be at least 1"),
    (("fuzz", "--depth", "-1"), "depth must be at least 1"),
    (("fuzz", "--show", "-1"), "show must be at least 0"),
    (("test", "x.toml", "--depth", "0"), "depth must be at least 1"),
    (("replay", "--timeout", "0"), "finite number above 0"),
    (("replay", "--timeout", "-5"), "finite number above 0"),
    (("replay", "--timeout", "nan"), "finite number above 0"),
    (("replay", "--timeout", "soon"), "not a number"),
    (("replay", "--limit", "0"), "limit must be at least 1"),
    (("replay", "--limit", "-1"), "limit must be at least 1"),
    (("replay", "--top", "-3"), "top must be at least 0"),
    (("replay", "-j", "-2"), "jobs must be at least 0"),
    (("replay", "--since", "garbage"), "not a date"),
    (("replay", "--show", "4"), "not a verdict"),
    (("replay", "--show", "deny,block"), "'block' is not a verdict"),
])
def test_bad_argument_is_a_usage_error(capsys: pytest.CaptureFixture[str], argv: tuple[str, ...],
                                       fragment: str) -> None:
    err = usage_error(capsys, *argv, "--hook", NAIVE)
    assert fragment in err
    assert "Traceback" not in err


def test_show_accepts_a_verdict_list(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["replay", "--history", HISTORY, "--hook", NAIVE, "--show", "deny"])
    out = capsys.readouterr().out
    assert rc in (0, 1)
    assert "DENIED" in out


def test_since_date_still_filters(capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(["replay", "--history", HISTORY, "--hook", NAIVE, "--since", "2999-01-01"])
    assert rc == 2  # an empty corpus is an error, not a clean bill of health
    assert "corpus is empty" in capsys.readouterr().err

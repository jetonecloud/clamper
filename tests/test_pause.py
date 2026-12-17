"""A pause: what may be one, which record decides, and how it is stored."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from clamper.core.ledger import Ledger, MemoryLedger
from clamper.core.pause import (
    Pause,
    PauseError,
    new_pause,
    new_resume,
    parse_duration,
    state_at,
)

NOW = datetime(2026, 11, 13, 15, 30, tzinfo=UTC)
DAY = timedelta(hours=24)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("90m", timedelta(minutes=90)),
        ("24h", DAY),
        (" 3D ", timedelta(days=3)),
        ("31d", timedelta(days=31)),
    ],
)
def test_durations(text: str, expected: timedelta) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "24", "0h", "-1h", "1.5h", "1w", "forever", "32d", "999999d"])
def test_what_is_not_a_duration(text: str) -> None:
    with pytest.raises(PauseError):
        parse_duration(text)


def test_a_pause_ends_by_itself() -> None:
    pause = new_pause(DAY, actor="ops", now=NOW)
    assert state_at((pause,), NOW).active == pause
    assert state_at((pause,), NOW + DAY - timedelta(seconds=1)).active == pause
    assert state_at((pause,), NOW + DAY).active is None
    assert state_at((pause,), NOW + DAY).error is None


def test_no_record_is_no_pause() -> None:
    assert state_at((), NOW).active is None


def test_the_longest_pause_is_accepted_whatever_the_microseconds() -> None:
    now = NOW + timedelta(microseconds=999_999)
    assert state_at((new_pause(timedelta(days=31), actor="ops", now=now),), now).active


@pytest.mark.parametrize(
    ("changes", "why"),
    [
        ({"until": "2036-01-01T00:00:00+00:00"}, "longer than 31 days"),
        (
            {"created_at": "2035-12-31T00:00:00+00:00", "until": "2036-01-01T00:00:00+00:00"},
            "in the future",
        ),
        ({"until": "next tuesday"}, "could not be read"),
        ({"until": "2026-11-14T00:00:00"}, "could not be read"),
        ({"created_at": ""}, "could not be read"),
    ],
)
def test_a_record_that_does_not_add_up_pauses_nothing(changes: dict[str, str], why: str) -> None:
    """Whoever can write to the table must not be able to switch enforcement
    off for good, or quietly."""
    forged = replace(new_pause(DAY, actor="ops", now=NOW), **changes)  # type: ignore[arg-type]
    state = state_at((forged,), NOW)
    assert state.active is None
    assert why in (state.error or "")


def test_a_long_reason_is_refused() -> None:
    with pytest.raises(PauseError, match="201 characters"):
        new_pause(DAY, actor="ops", reason="x" * 201)


# --- storage ------------------------------------------------------------


@pytest.fixture(params=["dynamodb", "memory"])
def store(request: pytest.FixtureRequest) -> Ledger | MemoryLedger:
    if request.param == "memory":
        return MemoryLedger()
    found: Ledger = request.getfixturevalue("ledger")
    return found


def test_the_newest_record_decides_and_none_is_lost(store: Ledger | MemoryLedger) -> None:
    """Pause, resume and pause again within one second, which is what a
    script does."""
    first = new_pause(DAY, actor="ops", reason="month-end run", now=NOW)
    store.record_pause(first)
    assert state_at(store.pauses(), NOW).active == first

    resume = new_resume(actor="ops", now=NOW + timedelta(microseconds=1))
    store.record_pause(resume)
    assert state_at(store.pauses(), NOW).active is None

    second = new_pause(DAY, actor="ops", now=NOW + timedelta(microseconds=2))
    store.record_pause(second)
    assert state_at(store.pauses(), NOW).active == second
    assert store.pauses() == (second, resume, first)


def test_a_pause_is_not_a_clamp_run(store: Ledger | MemoryLedger) -> None:
    store.record_pause(new_pause(DAY, actor="ops"))
    assert store.active() == ()
    assert store.pending() == ()
    assert store.history() == ()


def test_a_record_with_missing_fields_still_loads() -> None:
    assert Pause.from_item({}).is_resume

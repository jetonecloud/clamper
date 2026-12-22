"""Putting things back when a budget period ends.

A limit with `release: period-end` stops things for the rest of the period it
was breached in, and no longer. When the budget has started again from zero,
the enforcer releases what that limit's clamps stopped, through the same
`release()` a person uses: the same checks, the same recorded values, the
same actuator.

Starting things unattended deserves as much care as stopping them, so an
entry is put back only when all of this holds:

- **Every limit that caused the clamp asks for it**, in the config now. A
  clamp caused by a manual limit as well, or by one since removed from
  `clamper.yml`, waits for a person.
- **The period each of them was breached in is over.** Monthly and daily
  together means the month.
- **Every limit is known to be under its thresholds**, not only those. The
  next step of the same run would stop it again otherwise. This is also what
  makes a late Budgets refresh safe: right after midnight the figure can
  still be yesterday's, and then nothing moves until it is today's.
- **No other clamp still holds the resource.**
- **The clamp has had time to finish.** A database stopped at 23:58 is still
  stopping at midnight, and a start would be refused.

A resource somebody changed since the clamp is left alone, as in any release.
That, and anything else that needs a person, is told once and written on the
ledger entry rather than sent again at every run.

Importable inside a Lambda.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from clamper.core.actions import Registry
from clamper.core.actuator import Actuator
from clamper.core.config import Config
from clamper.core.decide import Decision
from clamper.core.ledger import (
    CLAMP_ID,
    CODE_ALREADY_BACK,
    Clamp,
    Entry,
    LedgerStore,
)
from clamper.core.release import (
    OUTCOME_CONFLICT,
    OUTCOME_FAILED,
    OUTCOME_GONE,
    OUTCOME_UNRESTORABLE,
    ReleaseOutcome,
    closing_result,
    outcome_line,
    release,
)
from clamper.core.report import model

#: How long after a clamp the stop may still be in progress. RDS takes
#: minutes, and an hour is well past that.
SETTLE = timedelta(hours=1)

CODE_CONFLICT = "ReleaseConflict"
CODE_UNRESTORABLE = "Unrestorable"


@dataclass(frozen=True)
class PutBack:
    """What a run put back, and what it could not."""

    done: tuple[model.Line, ...] = ()
    not_done: tuple[model.Line, ...] = ()
    #: Whether any of it is news. A conflict told yesterday is not.
    news: bool = False


def releases_at(clamp: Clamp, config: Config) -> datetime | None:
    """The earliest moment the enforcer may put this clamp back by itself.

    `None` when it never will: a limit that caused it is released by hand or
    is no longer configured, it was a dry run, or its record does not read.
    """
    if clamp.dry_run:
        return None
    try:
        created = datetime.fromisoformat(clamp.created_at)
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    ends: list[datetime] = []
    for limit_id in clamp.limit_id.split(","):
        limit = config.limit(limit_id)
        if limit is None or not limit.releases_itself:
            return None
        ends.append(limit.period_end(created))
    return max(*ends, created + SETTLE)


def due(ledger: LedgerStore, config: Config, moment: datetime) -> tuple[Entry, ...]:
    """Every active entry whose clamp may be put back by now."""
    if not any(limit.releases_itself for limit in config.limits):
        return ()

    when: dict[str, datetime | None] = {}
    held: dict[str, list[Entry]] = {}
    for entry in ledger.active():
        if entry.clamp_id not in when:
            # Checked here because the ledger is untrusted and `clamp()`
            # raises on a bad id, which would abort the whole run.
            header = ledger.clamp(entry.clamp_id) if CLAMP_ID.match(entry.clamp_id) else None
            when[entry.clamp_id] = releases_at(header, config) if header else None
        held.setdefault(entry.target.key, []).append(entry)

    out: list[Entry] = []
    for entries in held.values():
        times = [when[entry.clamp_id] for entry in entries]
        if all(at is not None and at <= moment for at in times):
            # Clamped twice, because somebody started it in between: the
            # newest clamp recorded how it was last. The older entry is then
            # found already back, or in conflict, by the next run.
            out.append(max(entries, key=lambda entry: (entry.created_at, entry.clamp_id)))
    return tuple(out)


def held_by(decisions: Iterable[Decision]) -> str | None:
    """Why nothing may be put back now, or `None`."""
    decided = tuple(decisions)
    reasons = []
    if over := [item.limit.id for item in decided if item.breached]:
        reasons.append(f"{', '.join(over)} {'is' if len(over) == 1 else 'are'} over")
    if unknown := [item.limit.id for item in decided if item.unknown]:
        reasons.append(f"the spend for {', '.join(unknown)} could not be read")
    return " and ".join(reasons) or None


def put_back(
    entries: Iterable[Entry],
    *,
    live_state: Callable[[Entry], Mapping[str, Any] | None],
    ledger: LedgerStore,
    actuator: Actuator,
    registry: Registry,
) -> PutBack:
    """Release entries `due()` returned. Never with `force`."""
    done: list[model.Line] = []
    not_done: list[model.Line] = []
    news = False
    before = tuple(entries)
    outcomes = release(
        before, live_state=live_state, ledger=ledger, actuator=actuator, registry=registry
    )
    for entry, outcome in zip(before, outcomes, strict=True):
        if outcome.released:
            line = outcome_line(outcome)
            done.append(replace(line, detail=f"its budget period ended; {line.detail}"))
            news = True
            continue
        settled, is_news = _not_released(entry, outcome, ledger)
        not_done.append(settled)
        news = news or is_news
    return PutBack(tuple(done), tuple(not_done), news)


def _not_released(
    entry: Entry, outcome: ReleaseOutcome, ledger: LedgerStore
) -> tuple[model.Line, bool]:
    """The line, and whether it is news. `entry` is as it was before the run,
    so its error code says what somebody was last told."""
    line = outcome_line(outcome)
    command = f"clamper release {entry.clamp_id} --target {entry.target.target_id}"

    if outcome.outcome == OUTCOME_CONFLICT:
        if dict(outcome.live_state or {}) == dict(entry.previous_state):
            # Somebody, or AWS after seven days, got there first. Nothing is
            # wrong and nothing is left to do, so the entry is closed. Not as
            # released: Clamper did not put it back.
            detail = "already back to how it was before the clamp, so there was nothing to do"
            closed = closing_result(entry, code=CODE_ALREADY_BACK, message=detail)
            ledger.mark_released(entry, closed)
            return replace(line, status=model.SKIPPED, detail=detail), False
        detail = (
            f"its budget period ended, but it was changed since the clamp, so it was left "
            f"alone. To restore what was recorded anyway: `{command} --force`"
        )
        return replace(line, detail=detail), _note(entry, CODE_CONFLICT, detail, ledger)

    if outcome.outcome == OUTCOME_UNRESTORABLE:
        return line, _note(entry, CODE_UNRESTORABLE, outcome.detail, ledger)

    if outcome.outcome == OUTCOME_FAILED:
        detail = f"{outcome.detail}. The next run tries again, or: `{command}`"
        return replace(line, detail=detail), entry.error_code != outcome.entry.error_code

    # Gone closes the entry, so it is told once. An unreadable resource is
    # tried again at the next run and is not news by itself.
    return line, outcome.outcome == OUTCOME_GONE


def _note(entry: Entry, code: str, message: str, ledger: LedgerStore) -> bool:
    """Write the problem down. True the first time."""
    if entry.error_code == code:
        return False
    ledger.note_problem(entry, code, message)
    return True


__all__ = ["SETTLE", "PutBack", "due", "held_by", "put_back", "releases_at"]

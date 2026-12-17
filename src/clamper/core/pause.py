"""A pause: for a limited time, the enforcer stops nothing.

It exists because of what happens after a release. Somebody puts a system
back while the account is still over its limit, and the next scheduled run
finds the same limit breached and the same resources opted in, and stops them
again. Without a pause the only ways out are a redeploy with a higher limit
or a protect tag on every resource, neither of which is a thing to do at 3am.

Three rules keep it from becoming a way to switch Clamper off and forget:

- **It always ends.** There is no open-ended pause, and `MAX_PAUSE` is the
  longest one. After it the enforcer picks up where the spend is.
- **It is recorded and never erased.** A pause, and the resume that ends one
  early, are both appended to the ledger. The newest record decides.
- **One that does not add up is ignored, out loud.** The ledger is untrusted
  input, so a record longer than the maximum or dated in the future does not
  pause anything: the run enforces, and reports the record as an error.

Importable inside a Lambda.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

#: One budget period. Long enough to see out any month, short enough that a
#: forgotten pause costs one month and not every month after it.
MAX_PAUSE = timedelta(days=31)

#: How far ahead a record may be dated: two machines' clocks, not a forgery.
CLOCK_SKEW = timedelta(minutes=5)

REASON_LIMIT = 200

_DURATION = re.compile(r"^([1-9]\d{0,5})([mhd])$")
_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


class PauseError(ValueError):
    """The duration or reason somebody typed is not usable."""


@dataclass(frozen=True)
class Pause:
    """One record: a pause, or with `until` empty, the end of one."""

    created_at: str
    actor: str
    #: When enforcement starts again. `None` is a resume.
    until: str | None = None
    reason: str = ""

    @property
    def is_resume(self) -> bool:
        return self.until is None

    @property
    def summary(self) -> str:
        text = f"enforcement is paused until {self.until}, by {self.actor}"
        return f"{text}: {self.reason}" if self.reason else text

    def to_item(self) -> dict[str, Any]:
        return {
            "kind": "pause",
            "created_at": self.created_at,
            "actor": self.actor,
            "until": self.until,
            "reason": self.reason,
        }

    @classmethod
    def from_item(cls, item: Mapping[str, Any]) -> Pause:
        until = item.get("until")
        return cls(
            created_at=str(item.get("created_at") or ""),
            actor=str(item.get("actor") or "unknown"),
            until=None if until is None else str(until),
            reason=str(item.get("reason") or ""),
        )


@dataclass(frozen=True)
class PauseState:
    """Whether enforcement is paused now, and if the record made sense."""

    active: Pause | None = None
    error: str | None = None


def parse_duration(text: str) -> timedelta:
    """`90m`, `24h` or `3d`."""
    match = _DURATION.match(text.strip().lower())
    if match is None:
        raise PauseError(f"{text!r} is not a duration. Write 90m, 24h or 3d.")
    length = timedelta(**{_UNITS[match[2]]: int(match[1])})
    if length > MAX_PAUSE:
        raise PauseError(
            f"{text} is longer than the {MAX_PAUSE.days} days a pause may last. To change "
            f"the limit for good, change amount_usd in clamper.yml and deploy."
        )
    return length


def new_pause(
    length: timedelta, *, actor: str, reason: str = "", now: datetime | None = None
) -> Pause:
    moment = now or datetime.now(UTC)
    reason = reason.strip()
    if len(reason) > REASON_LIMIT:
        raise PauseError(f"the reason is {len(reason)} characters; {REASON_LIMIT} is the most.")
    return Pause(
        created_at=_stamp(moment),
        actor=actor,
        # Whole seconds: this one is read by people.
        until=(moment + length).isoformat(timespec="seconds"),
        reason=reason,
    )


def new_resume(*, actor: str, now: datetime | None = None) -> Pause:
    return Pause(created_at=_stamp(now or datetime.now(UTC)), actor=actor)


def state_at(records: Iterable[Pause], moment: datetime) -> PauseState:
    """Decide from the newest record. `records` is newest first."""
    latest = next(iter(records), None)
    if latest is None or latest.until is None:
        return PauseState()
    try:
        created = datetime.fromisoformat(latest.created_at)
        until = datetime.fromisoformat(latest.until)
        too_long = until - created > MAX_PAUSE
        too_new = created - moment > CLOCK_SKEW
        ended = until <= moment
    except (ValueError, TypeError):
        # TypeError: a timestamp with no zone, compared with one that has it.
        return PauseState(error=_ignored("its dates could not be read"))
    if too_long:
        return PauseState(error=_ignored(f"it is longer than {MAX_PAUSE.days} days"))
    if too_new:
        return PauseState(error=_ignored("it is dated in the future"))
    return PauseState() if ended else PauseState(active=latest)


def _ignored(why: str) -> str:
    return f"the newest pause in the ledger was ignored because {why}. Enforcement is not paused"


def _stamp(moment: datetime) -> str:
    """Microseconds, because this is the sort key: a pause and a resume in
    the same second have to stay in the order they happened."""
    return moment.isoformat(timespec="microseconds")


__all__ = [
    "MAX_PAUSE",
    "Pause",
    "PauseError",
    "PauseState",
    "new_pause",
    "new_resume",
    "parse_duration",
    "state_at",
]

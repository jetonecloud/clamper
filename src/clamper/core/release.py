"""Putting things back: the inverse of a clamp, from the ledger.

`clamper release <clamp-id>` and `clamper release --all` both end up here.
Everything a release needs comes from the ledger entry — never from
rediscovering the resource, because a release built from what the resource
looks like *now* restores it to what it looks like now, which is not a
release.

The order of checks for one entry, and why each is there:

1. **It is active.** Only a `clamped` entry, or one whose last release AWS
   refused, has something to restore. A `failed` or `dry-run` entry never
   stopped anything, and releasing one would start a resource Clamper never
   stopped.
2. **Its identifiers have the declared shape.** A ledger entry is untrusted
   input — the threat model covers somebody with write access to the table
   — so the target id is checked against the action's `identifier_pattern`
   and the region against the region shape before any call is built.
3. **The resource still exists.** A deleted resource is reported as gone and
   the entry is closed as `release-failed`. Never as released: a resource
   that no longer exists is not one that was put back.
4. **Nobody changed it since.** The live state is compared with
   `applied_state`, what Clamper set it to. If they differ, somebody has
   touched it by hand since the clamp, and the entry is reported as a
   **conflict** and left alone. `--force` restores anyway and the outcome
   says that it overrode a conflict.
5. **The recorded values are sane.** The handler validates them as it builds
   the parameters; a value it refuses makes the entry unrestorable, with the
   reason, rather than reaching AWS.

Then the call goes through the actuator like every other write, and the
ledger records the outcome. A failed release stays visible as
`release-failed` rather than reverting to `clamped`, and can be tried again.

Importable inside a Lambda.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from clamper.core.actions import Registry, UnknownAction, load_registry
from clamper.core.actuator import Actuator, Call, Result
from clamper.core.config import MODE_DRY_RUN, MODE_ENFORCE, PERIOD_DAILY, REGION
from clamper.core.decide import Decision
from clamper.core.ledger import CODE_GONE, Entry, LedgerStore
from clamper.core.pause import Pause
from clamper.core.report import lines, model
from clamper.core.resources import handler_for

OUTCOME_RELEASED = "released"
OUTCOME_WOULD_RELEASE = "would-release"
OUTCOME_FAILED = "release-failed"
OUTCOME_CONFLICT = "conflict"
OUTCOME_GONE = "gone"
OUTCOME_UNRESTORABLE = "unrestorable"
OUTCOME_NOT_ACTIVE = "not-active"
OUTCOME_ERROR = "error"

#: Outcomes that leave a resource still stopped and need a person. Any of
#: these makes the exit code 2.
NEEDS_ATTENTION = frozenset(
    {OUTCOME_FAILED, OUTCOME_CONFLICT, OUTCOME_GONE, OUTCOME_UNRESTORABLE, OUTCOME_ERROR}
)


@dataclass(frozen=True)
class ReleaseOutcome:
    """What happened to one ledger entry when somebody asked to release it."""

    entry: Entry
    outcome: str
    detail: str
    #: True when `--force` restored over a detected conflict. Always said
    #: out loud in every output, because it means a hand-made change was
    #: overwritten.
    forced: bool = False
    live_state: Mapping[str, Any] | None = None

    @property
    def released(self) -> bool:
        return self.outcome == OUTCOME_RELEASED

    @property
    def needs_attention(self) -> bool:
        return self.outcome in NEEDS_ATTENTION


def release(
    entries: Iterable[Entry],
    *,
    live_state: Callable[[Entry], Mapping[str, Any] | None],
    ledger: LedgerStore,
    actuator: Actuator,
    force: bool = False,
    registry: Registry | None = None,
) -> tuple[ReleaseOutcome, ...]:
    """Release every entry, one at a time, and report each.

    One entry that cannot be released never stops the others: a release run
    is most often somebody trying to bring a whole system back, and stopping
    at the first awkward entry would leave it half-restored.
    """
    registry = registry if registry is not None else load_registry()
    return tuple(
        _release_one(
            entry,
            live_state=live_state,
            ledger=ledger,
            actuator=actuator,
            force=force,
            registry=registry,
        )
        for entry in entries
    )


def _release_one(
    entry: Entry,
    *,
    live_state: Callable[[Entry], Mapping[str, Any] | None],
    ledger: LedgerStore,
    actuator: Actuator,
    force: bool,
    registry: Registry,
) -> ReleaseOutcome:
    # 1. Active.
    if not entry.active:
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_NOT_ACTIVE,
            detail=f"status is {entry.status}; only a clamped entry has something to restore",
        )

    # 2. Shape.
    try:
        action = registry.get(entry.target.action_id)
    except UnknownAction:
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_UNRESTORABLE,
            detail=(
                f"action {entry.target.action_id!r} is not declared in this version of "
                f"Clamper, so there is no release it is allowed to make"
            ),
        )
    if not action.valid_identifier(entry.target.target_id):
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_UNRESTORABLE,
            detail=(
                f"the recorded id {entry.target.target_id!r} does not have the shape of "
                f"a {action.title} id. Clamper will not build a call from it"
            ),
        )
    if not REGION.match(entry.target.region):
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_UNRESTORABLE,
            detail=f"the recorded region {entry.target.region!r} is not a region name",
        )

    handler = handler_for(action)

    # 3 and 4. Exists, and unchanged since the clamp.
    try:
        live = live_state(entry)
    except (ClientError, BotoCoreError) as exc:
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_ERROR,
            detail=f"could not read the resource's current state: {_describe(exc)}",
        )

    if live is None:
        # Closed as release-failed so it stops appearing as active, unless
        # this is a dry run, which writes nothing at all.
        closed = (
            entry
            if actuator.dry_run
            else ledger.mark_released(
                entry,
                closing_result(
                    entry,
                    code=CODE_GONE,
                    message="the resource no longer exists; nothing to restore",
                ),
            )
        )
        return ReleaseOutcome(
            entry=closed,
            outcome=OUTCOME_GONE,
            detail="the resource no longer exists, so there is nothing to restore",
        )

    conflict = dict(live) != dict(entry.applied_state)
    if conflict and not force:
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_CONFLICT,
            detail=(
                f"changed since the clamp: Clamper set {_state(entry.applied_state)}, it is "
                f"now {_state(live)}. Somebody changed it by hand, so it was left alone. "
                f"Re-run with --force to restore {_state(entry.previous_state)} anyway"
            ),
            live_state=live,
        )

    # 5. Sane recorded values.
    try:
        phase = handler.release_phase(entry)
        params = handler.release_params(entry)
    except ValueError as exc:
        return ReleaseOutcome(
            entry=entry, outcome=OUTCOME_UNRESTORABLE, detail=str(exc), live_state=live
        )

    result = actuator.invoke(
        Call(
            action_id=action.id,
            phase=phase,
            params=params,
            target_id=entry.target.target_id,
            region=entry.target.region,
        )
    )

    if result.dry_run:
        # Nothing is written. A dry-run release recorded as anything would
        # make the ledger claim something happened that did not.
        return ReleaseOutcome(
            entry=entry,
            outcome=OUTCOME_WOULD_RELEASE,
            detail=f"would restore {_state(entry.previous_state)}",
            forced=conflict,
            live_state=live,
        )

    marked = ledger.mark_released(entry, result)
    if result.performed:
        detail = f"restored {_state(entry.previous_state)}"
        if conflict:
            detail += f" (overrode a conflict: it was {_state(live)})"
        return ReleaseOutcome(
            entry=marked,
            outcome=OUTCOME_RELEASED,
            detail=detail,
            forced=conflict,
            live_state=live,
        )
    return ReleaseOutcome(
        entry=marked,
        outcome=OUTCOME_FAILED,
        detail=result.summary,
        forced=conflict,
        live_state=live,
    )


def closing_result(entry: Entry, *, code: str, message: str) -> Result:
    """A failed `Result` for an outcome Clamper determined without a call.

    Used to close an entry whose resource is gone, or already back. There is deliberately no
    way to build a successful one: a synthetic success would be a release
    nobody performed.
    """
    return Result(
        call=Call(
            action_id=entry.target.action_id,
            phase="release",
            params={},
            target_id=entry.target.target_id,
            region=entry.target.region,
        ),
        ok=False,
        error_code=code,
        error_message=message,
    )


def _state(state: Mapping[str, Any]) -> str:
    if not state:
        return "(nothing recorded)"
    return ", ".join(
        f"{key}={'none' if value is None else value}" for key, value in sorted(state.items())
    )


def _describe(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
        return f"{error.get('Code') or 'ClientError'} - {error.get('Message') or ''}".strip()
    return str(exc)


def stays_released(
    decisions: Iterable[Decision], pause: Pause | None, *, now: datetime | None = None
) -> str | None:
    """Whether the next run will undo this release, in a sentence.

    `None` when there is nothing to say: every limit is known to be under its
    thresholds. A release does not change the spend, so over a limit the
    next run finds the same breach and stops the same resources.

    A daily limit is the exception that ends by itself: its spend goes back
    to zero at midnight UTC. When every breached limit is daily, the
    sentence says when, and the pause it suggests lasts until then rather
    than a day that would run well into tomorrow's enforcement.
    """
    moment = now or datetime.now(UTC)
    if pause is not None:
        return (
            f"Enforcement is paused until {pause.until}. If a limit is still breached then, "
            f"the next run stops what is opted in again."
        )
    decided = tuple(decisions)
    breached = [item.limit.id for item in decided if item.breached]
    over = [item.limit for item in decided if item.breached]
    if over and all(limit.period == PERIOD_DAILY for limit in over):
        reset = max(limit.period_end(moment) for limit in over)
        hours = max(1, -(-int((reset - moment).total_seconds()) // 3600))
        return (
            f"STILL OVER: {', '.join(breached)}, until the daily budget resets at "
            f"{reset:%H:%M} UTC, in about {hours}h. The enforcer's next run before then will "
            f"stop what it covers again. To keep it running until the reset: "
            f"`clamper pause --for {hours}h`."
        )
    if breached:
        return (
            f"STILL OVER: {', '.join(breached)}. The enforcer's next run will stop what it "
            f"covers again. To keep it running: `clamper pause --for 24h`, or raise the limit "
            f"and deploy."
        )
    unknown = [item.limit.id for item in decided if item.unknown]
    if unknown:
        return (
            f"The spend for {', '.join(unknown)} could not be read. If it is still over, the "
            f"enforcer's next run will stop what it covers again; `clamper pause --for 24h` "
            f"prevents that."
        )
    return None


# --- the report ---------------------------------------------------------

#: Release outcome -> report line status. `not-active` is a skip: nothing
#: was there to restore, and that is not a hole in anything.
_LINE_STATUS = {
    OUTCOME_RELEASED: "released",
    OUTCOME_WOULD_RELEASE: "would-release",
    OUTCOME_FAILED: "release-failed",
    OUTCOME_CONFLICT: "conflict",
    OUTCOME_GONE: "gone",
    OUTCOME_UNRESTORABLE: "unrestorable",
    OUTCOME_NOT_ACTIVE: "skipped",
    OUTCOME_ERROR: "error",
}


def outcome_line(item: ReleaseOutcome) -> model.Line:
    detail = item.detail
    if item.forced and item.outcome == OUTCOME_WOULD_RELEASE:
        detail += " (over a conflict, because of --force)"
    return replace(lines.from_entry(item.entry, status=_LINE_STATUS[item.outcome]), detail=detail)


def release_report(
    outcomes: Iterable[ReleaseOutcome],
    *,
    stack_name: str,
    dry_run: bool,
    actor: str = "",
    account: str | None = None,
) -> model.Report:
    """One `Report` for a release run, so it renders like everything else.

    The mode is the release's own `--dry-run`, not the config's. Release is
    a person putting things back on purpose; a config in `dry-run` must not
    leave somebody unable to undo a clamp made while it was in `enforce`.
    """
    items = tuple(outcomes)
    acted: list[model.Line] = []
    not_acted: list[model.Line] = []
    for item in items:
        line = outcome_line(item)
        if item.outcome in {OUTCOME_RELEASED, OUTCOME_WOULD_RELEASE}:
            acted.append(line)
        else:
            not_acted.append(line)
    notes: list[str] = []
    if any(item.outcome == OUTCOME_CONFLICT for item in items):
        notes.append(
            "A conflict means somebody changed the resource by hand after the clamp. It was "
            "left as it is and is still recorded as clamped. Check it, then re-run with "
            "--force to restore the recorded state anyway."
        )
    if any(item.forced and item.released for item in items):
        notes.append("--force overrode at least one conflict. Each one is marked above.")
    return model.Report(
        kind=model.KIND_RELEASE,
        stack_name=stack_name,
        mode=MODE_DRY_RUN if dry_run else MODE_ENFORCE,
        actor=actor,
        account=account,
        acted=model.ordered(acted),
        not_acted=model.ordered(not_acted),
        notes=tuple(notes),
    )

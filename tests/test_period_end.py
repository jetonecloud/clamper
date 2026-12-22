"""`release: period-end`: the enforcer puts back what a period's clamp stopped.

The whole run against moto, as in test_enforcer.py. The clock is passed in,
so a day ends when a test says so.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from support import REGION
from test_enforcer import MANAGED, state_of
from test_resource_ec2 import launch
from test_resource_rds import make_instance

from clamper.core import period_end
from clamper.core.actions import load_registry
from clamper.core.actuator import Actuator, Call, Result
from clamper.core.budgets import Spend
from clamper.core.config import Config, Limit, loads
from clamper.core.discover import discover
from clamper.core.ledger import (
    STATUS_CLAMPED,
    STATUS_RELEASE_FAILED,
    STATUS_RELEASED,
    Clamp,
    Ledger,
    MemoryLedger,
)
from clamper.core.pause import new_pause
from clamper.core.report import model
from clamper.core.resources import live_state_reader
from clamper.core.targets import SelfIdentity
from clamper.enforcer.run import TRIGGER_SCHEDULE, Outcome, reconcile

TODAY = datetime(2026, 12, 21, 15, tzinfo=UTC)
TOMORROW = datetime(2026, 12, 22, 3, tzinfo=UTC)

BURN = "  - {id: burn, amount_usd: 100, period: daily, release: period-end}\n"
MONTH = "  - {id: month, amount_usd: 1000}\n"
MONTH_AUTO = "  - {id: month, amount_usd: 1000, release: period-end}\n"


def config(limits: str = BURN, mode: str = "enforce") -> Config:
    return loads(f"version: 1\nmode: {mode}\nregions: [{REGION}]\nlimits:\n{limits}")


def run(
    clients: Any,
    spend: dict[str, float | None],
    now: datetime,
    ledger: Any,
    cfg: Config | None = None,
    actuator: Any = None,
) -> Outcome:
    chosen = cfg or config()

    def read(limit: Limit) -> Spend:
        amount = spend[limit.id]
        error = "nope" if amount is None else None
        return Spend(limit=limit, budget_name=limit.id, actual=amount, error=error)

    return reconcile(
        chosen,
        actuator=actuator or Actuator(clients, dry_run=chosen.dry_run),
        ledger=ledger,
        identity=SelfIdentity("clamper"),
        read_spend=read,
        find=lambda actions: discover(clients, actions, chosen.regions),
        live_state=live_state_reader(clients, load_registry()),
        actor="test",
        trigger=TRIGGER_SCHEDULE,
        now=now,
    )


@pytest.fixture()
def clamped(clients_moto: Any, moto_ec2: Any) -> tuple[str, MemoryLedger]:
    """An instance the daily limit stopped today."""
    instance = launch(moto_ec2, tags=MANAGED)
    ledger = MemoryLedger()
    outcome = run(clients_moto, {"burn": 150.0}, TODAY, ledger)
    assert outcome.report.stopped_count == 1
    assert outcome.report.releases_at == "2026-12-22T00:00:00+00:00"
    return instance, ledger


# --- when it happens ----------------------------------------------------


def test_what_a_daily_limit_stopped_is_put_back_the_next_day(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    instance, ledger = clamped
    outcome = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)

    assert state_of(moto_ec2, instance) == "running"
    (line,) = outcome.report.acted
    assert line.status == model.RELEASED
    assert "budget period ended" in line.detail
    assert outcome.notify is True
    assert outcome.report.exit_code == model.EXIT_OK
    assert ledger.active() == ()

    again = run(clients_moto, {"burn": 9.0}, TOMORROW + timedelta(hours=6), ledger)
    assert (again.report.acted, again.notify) == ((), False)


def test_nothing_is_put_back_before_the_period_ends(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    """Even with the spend back under, as after a credit or a raised limit."""
    instance, ledger = clamped
    outcome = run(clients_moto, {"burn": 4.0}, TODAY + timedelta(hours=6), ledger)
    assert state_of(moto_ec2, instance) == "stopped"
    assert outcome.report.acted == ()


@pytest.mark.parametrize(
    ("spend", "why"),
    [(150.0, "burn is over"), (None, "the spend for burn could not be read")],
)
def test_a_budget_not_known_to_be_under_holds_it(
    clients_moto: Any, moto_ec2: Any, clamped: Any, spend: float | None, why: str
) -> None:
    """Just after midnight Budgets can still report yesterday."""
    instance, ledger = clamped
    outcome = run(clients_moto, {"burn": spend}, TOMORROW, ledger)
    assert state_of(moto_ec2, instance) == "stopped"
    (note,) = [item for item in outcome.report.notes if "not put back yet" in item]
    assert "1 resource stopped" in note and why in note


def test_another_limit_over_holds_it_too(clients_moto: Any, moto_ec2: Any, clamped: Any) -> None:
    """The next step of the same run would stop it again."""
    instance, ledger = clamped
    run(clients_moto, {"burn": 4.0, "month": 1200.0}, TOMORROW, ledger, config(BURN + MONTH))
    assert state_of(moto_ec2, instance) == "stopped"


def test_a_clamp_a_manual_limit_shares_waits_for_a_person(clients_moto: Any, moto_ec2: Any) -> None:
    instance = launch(moto_ec2, tags=MANAGED)
    ledger, cfg = MemoryLedger(), config(BURN + MONTH)
    run(clients_moto, {"burn": 150.0, "month": 1200.0}, TODAY, ledger, cfg)
    later = TODAY + timedelta(days=60)
    run(clients_moto, {"burn": 1.0, "month": 1.0}, later, ledger, cfg)
    assert state_of(moto_ec2, instance) == "stopped"


def test_dry_run_and_the_manual_default_put_nothing_back(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    instance, ledger = clamped
    manual = config("  - {id: burn, amount_usd: 100, period: daily}\n")
    for cfg in (config(mode="dry-run"), manual):
        outcome = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger, cfg)
        assert outcome.report.acted == ()
    assert state_of(moto_ec2, instance) == "stopped"


def test_a_pause_does_not_keep_things_stopped(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    instance, ledger = clamped
    ledger.record_pause(new_pause(timedelta(days=2), actor="ops", now=TODAY))
    run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)
    assert state_of(moto_ec2, instance) == "running"


def _header(limit_id: str, created_at: str, mode: str = "enforce") -> Clamp:
    return Clamp("c", created_at, mode, "test", limit_id, 100.0, 150.0, "over")


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (_header("burn", "2026-12-21T15:00:00+00:00"), datetime(2026, 12, 22, tzinfo=UTC)),
        # The longest period of those that caused it.
        (_header("burn,month", "2026-12-21T15:00:00+00:00"), datetime(2027, 1, 1, tzinfo=UTC)),
        # Still stopping at midnight.
        (_header("burn", "2026-12-21T23:50:00+00:00"), datetime(2026, 12, 22, 0, 50, tzinfo=UTC)),
        (_header("burn", "2026-12-21T15:00:00+00:00", "dry-run"), None),
        (_header("burn,removed", "2026-12-21T15:00:00+00:00"), None),
        (_header("", "2026-12-21T15:00:00+00:00"), None),
        (_header("burn", "yesterday"), None),
    ],
)
def test_when_a_clamp_may_be_put_back(header: Clamp, expected: datetime | None) -> None:
    assert period_end.releases_at(header, config(BURN + MONTH_AUTO)) == expected


# --- what it leaves alone -----------------------------------------------


def test_one_already_started_by_hand_is_closed_quietly(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    instance, ledger = clamped
    moto_ec2.start_instances(InstanceIds=[instance])
    outcome = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)

    (line,) = outcome.report.not_acted
    assert line.status == model.SKIPPED and "already back" in line.detail
    assert (outcome.notify, outcome.report.exit_code) == (False, model.EXIT_OK)
    assert ledger.active() == ()


def test_a_changed_resource_is_left_alone_and_told_once(
    clients_moto: Any, moto_autoscaling: Any, moto_ec2: Any
) -> None:
    from test_resource_asg import make_group

    make_group(moto_autoscaling, moto_ec2, "web", tags=MANAGED)
    ledger = MemoryLedger()
    run(clients_moto, {"burn": 150.0}, TODAY, ledger)
    moto_autoscaling.update_auto_scaling_group(AutoScalingGroupName="web", DesiredCapacity=1)

    first = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)
    second = run(clients_moto, {"burn": 9.0}, TOMORROW + timedelta(hours=6), ledger)

    for outcome in (first, second):
        (line,) = outcome.report.not_acted
        assert line.status == model.CONFLICT
        assert "--target web --force" in line.detail
        assert outcome.report.exit_code == model.EXIT_ATTENTION
    assert (first.notify, second.notify) == (True, False)
    # A person can still release it.
    assert [entry.status for entry in ledger.active()] == [STATUS_CLAMPED]


def test_a_refused_start_is_tried_again_and_told_once(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    class Throttled:
        dry_run = False

        def invoke(self, call: Call) -> Result:
            return Result(call=call, ok=False, error_code="Throttling", error_message="slow down")

    instance, ledger = clamped
    first = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger, actuator=Throttled())
    second = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger, actuator=Throttled())
    assert first.report.not_acted[0].status == model.RELEASE_FAILED
    assert "tries again" in first.report.not_acted[0].detail
    assert (first.notify, second.notify) == (True, False)
    assert [entry.status for entry in ledger.active()] == [STATUS_RELEASE_FAILED]

    third = run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)
    assert third.report.acted[0].status == model.RELEASED
    assert state_of(moto_ec2, instance) == "running"


def test_another_clamp_still_holding_it_wins(
    clients_moto: Any, moto_ec2: Any, clamped: Any
) -> None:
    """Started by hand, then stopped again by the manual monthly limit."""
    instance, ledger = clamped
    moto_ec2.start_instances(InstanceIds=[instance])
    cfg = config(BURN + MONTH)
    run(clients_moto, {"burn": 1.0, "month": 1200.0}, TODAY + timedelta(hours=2), ledger, cfg)
    assert state_of(moto_ec2, instance) == "stopped"

    run(clients_moto, {"burn": 1.0, "month": 1.0}, TODAY + timedelta(days=20), ledger, cfg)
    assert state_of(moto_ec2, instance) == "stopped"


@pytest.mark.parametrize(("spend", "expected"), [(4.0, "available"), (150.0, "stopped")])
def test_a_database_aws_restarted_is_re_stopped_only_while_held(
    clients_moto: Any, moto_rds: Any, spend: float, expected: str
) -> None:
    make_instance(moto_rds, tags=MANAGED)
    ledger = MemoryLedger()
    run(clients_moto, {"burn": 150.0}, TODAY, ledger)
    moto_rds.start_db_instance(DBInstanceIdentifier="orders-db")

    run(clients_moto, {"burn": spend}, TODAY + timedelta(days=8), ledger)
    (found,) = moto_rds.describe_db_instances(DBInstanceIdentifier="orders-db")["DBInstances"]
    assert found["DBInstanceStatus"] == expected


# --- the real ledger ----------------------------------------------------


def test_it_works_from_the_dynamodb_ledger(
    clients_moto: Any, moto_ec2: Any, ledger: Ledger
) -> None:
    instance = launch(moto_ec2, tags=MANAGED)
    clamp = run(clients_moto, {"burn": 150.0}, TODAY, ledger).report.clamp_id or ""
    (entry,) = ledger.active()
    ledger.note_problem(entry, period_end.CODE_CONFLICT, "changed")
    assert ledger.active()[0].error_code == period_end.CODE_CONFLICT

    run(clients_moto, {"burn": 4.0}, TOMORROW, ledger)
    assert state_of(moto_ec2, instance) == "running"
    (done,) = ledger.entries_for(clamp)
    assert (done.status, done.error_code) == (STATUS_RELEASED, None)


def test_a_forged_clamp_id_does_not_stop_the_run(clamped: Any) -> None:
    from dataclasses import replace

    _, ledger = clamped

    class Forged(MemoryLedger):
        active: Callable[[], Any]

        def clamp(self, clamp_id: str) -> Any:
            raise AssertionError("asked for a clamp id that is not one")

    forged = Forged()
    entry = replace(ledger.active()[0], clamp_id="../../x")
    forged.active = lambda: (entry,)  # type: ignore[method-assign]
    assert period_end.due(forged, config(), TOMORROW) == ()

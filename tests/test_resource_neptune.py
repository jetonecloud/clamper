"""Neptune clusters: found in the RDS cluster API, stopped like Aurora."""

from __future__ import annotations

from typing import Any

import pytest
from roundtrip import a_target, discover_one, handler, round_trip
from support import REGION

from clamper.core.actions import load_registry
from clamper.core.ledger import STATUS_CLAMPED, STATUS_RELEASED, Entry

ACTION = "neptune-cluster"


def make_cluster(rds: Any, identifier: str = "graph") -> str:
    rds.create_db_cluster(
        DBClusterIdentifier=identifier,
        Engine="neptune",
        MasterUsername="admin",
        MasterUserPassword="not-a-real-password",
        Tags=[{"Key": "clamper:managed", "Value": "true"}],
    )
    return identifier


def raw(**overrides: Any) -> dict[str, Any]:
    cluster = {
        "DBClusterIdentifier": "graph",
        "Engine": "neptune",
        "Status": "available",
        "DBClusterMembers": [{"DBInstanceIdentifier": "graph-1"}],
    }
    cluster.update(overrides)
    return cluster


def test_the_action_declares_the_seven_day_restart() -> None:
    assert load_registry().get(ACTION).restart_after_days == 7


def test_it_uses_the_aurora_calls_and_adds_none() -> None:
    registry = load_registry()
    neptune, aurora = registry.get(ACTION), registry.get("aurora-cluster")
    assert neptune.client == aurora.client == "rds"
    assert neptune.clamp.method == aurora.clamp.method
    assert neptune.release is not None and aurora.release is not None
    assert neptune.release.method == aurora.release.method


def test_an_available_cluster_is_a_candidate(clients_moto: Any, moto_rds: Any) -> None:
    make_cluster(moto_rds)
    candidate = discover_one(ACTION, clients_moto, REGION, "graph")
    assert candidate.clampable is True
    assert candidate.state == {"status": "available"}
    assert candidate.tags["clamper:managed"] == "true"
    assert candidate.description.startswith("neptune, ")
    assert candidate.price is None


def test_each_cluster_engine_is_claimed_by_one_action_only(
    clients_moto: Any, moto_rds: Any
) -> None:
    """A cluster offered by two actions would be clamped twice in one run."""
    make_cluster(moto_rds, "graph")
    moto_rds.create_db_cluster(
        DBClusterIdentifier="reports",
        Engine="aurora-postgresql",
        MasterUsername="admin",
        MasterUserPassword="not-a-real-password",
    )
    found = {
        action: {c.target_id for c in handler(action).discover(clients_moto, REGION)}
        for action in ("aurora-cluster", "documentdb-cluster", ACTION)
    }
    assert found == {"aurora-cluster": {"reports"}, "documentdb-cluster": set(), ACTION: {"graph"}}


@pytest.mark.parametrize("engine", ["aurora-mysql", "docdb", "postgres"])
def test_another_engine_is_not_this_action(engine: str) -> None:
    assert handler(ACTION)._candidate(raw(Engine=engine), REGION) is None  # type: ignore[attr-defined]


def test_a_cross_region_secondary_is_reported_not_clamped() -> None:
    candidate = handler(ACTION)._candidate(  # type: ignore[attr-defined]
        raw(ReplicationSourceIdentifier="arn:aws:rds:eu-west-2:123456789012:cluster:primary"),
        REGION,
    )
    assert candidate.clampable is False
    assert "read replica" in candidate.reason


@pytest.mark.parametrize("status", ["stopped", "stopping"])
def test_an_already_stopped_cluster_is_reported(status: str) -> None:
    candidate = handler(ACTION)._candidate(raw(Status=status), REGION)  # type: ignore[attr-defined]
    assert candidate.clampable is False
    assert candidate.reason == f"already {status}"


def test_clamp_and_release_round_trip(clients_moto: Any, moto_rds: Any) -> None:
    make_cluster(moto_rds)
    trip = round_trip(ACTION, clients_moto, REGION, "graph")

    assert trip.clamped.status == STATUS_CLAMPED
    assert trip.state_after_clamp == {"status": "stopped"}
    assert trip.clamped.applied_state == trip.state_after_clamp
    assert trip.released.status == STATUS_RELEASED
    assert trip.state_after_release == {"status": "available"}


def test_live_state_is_none_for_a_cluster_that_is_gone(clients_moto: Any) -> None:
    entry = Entry(
        clamp_id="20261113t153000z-a1b2c3",
        target=a_target(ACTION, "never-existed", REGION),
        status=STATUS_CLAMPED,
        previous_state={"status": "available"},
        applied_state={"status": "stopped"},
        created_at="2026-11-13T15:30:00+00:00",
        updated_at="2026-11-13T15:30:00+00:00",
    )
    assert handler(ACTION).live_state(clients_moto, entry) is None

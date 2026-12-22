"""DocumentDB clusters: found in the RDS cluster API, stopped like Aurora."""

from __future__ import annotations

from typing import Any

import pytest
from moto.rds.models import rds_backends
from roundtrip import a_target, discover_one, handler, round_trip
from support import ACCOUNT, REGION

from clamper.core.actions import load_registry
from clamper.core.ledger import STATUS_CLAMPED, STATUS_RELEASED, Entry

ACTION = "documentdb-cluster"


def make_cluster(rds: Any, identifier: str = "catalogue") -> str:
    """A DocumentDB cluster in moto.

    moto's CreateDBCluster refuses engine `docdb`, so the cluster is created
    as Neptune, which it accepts, and given DocumentDB's engine in moto's own
    store. Every read and write after that goes through the real API shape.
    """
    rds.create_db_cluster(
        DBClusterIdentifier=identifier,
        Engine="neptune",
        MasterUsername="admin",
        MasterUserPassword="not-a-real-password",
        Tags=[{"Key": "clamper:managed", "Value": "true"}],
    )
    rds_backends[ACCOUNT][REGION].clusters[identifier].engine = "docdb"
    return identifier


def raw(**overrides: Any) -> dict[str, Any]:
    cluster = {
        "DBClusterIdentifier": "catalogue",
        "Engine": "docdb",
        "Status": "available",
        "DBClusterMembers": [{"DBInstanceIdentifier": "catalogue-1"}],
    }
    cluster.update(overrides)
    return cluster


def test_the_action_declares_the_seven_day_restart() -> None:
    assert load_registry().get(ACTION).restart_after_days == 7


def test_it_uses_the_aurora_calls_and_adds_none() -> None:
    """DocumentDB's IAM actions are rds:*, so the allowlist does not grow."""
    registry = load_registry()
    docdb, aurora = registry.get(ACTION), registry.get("aurora-cluster")
    assert docdb.client == aurora.client == "rds"
    assert docdb.clamp.method == aurora.clamp.method
    assert docdb.release is not None and aurora.release is not None
    assert docdb.release.method == aurora.release.method


def test_an_available_cluster_is_a_candidate(clients_moto: Any, moto_rds: Any) -> None:
    make_cluster(moto_rds)
    candidate = discover_one(ACTION, clients_moto, REGION, "catalogue")
    assert candidate.clampable is True
    assert candidate.state == {"status": "available"}
    assert candidate.tags["clamper:managed"] == "true"
    assert candidate.description.startswith("docdb, ")
    assert candidate.price is None


@pytest.mark.parametrize("engine", ["aurora-postgresql", "neptune", "mysql"])
def test_another_engine_is_not_this_action(engine: str) -> None:
    assert handler(ACTION)._candidate(raw(Engine=engine), REGION) is None  # type: ignore[attr-defined]


def test_aurora_does_not_claim_a_documentdb_cluster() -> None:
    assert handler("aurora-cluster")._candidate(raw(), REGION) is None  # type: ignore[attr-defined]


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


def test_a_cluster_mid_change_is_reported() -> None:
    candidate = handler(ACTION)._candidate(raw(Status="modifying"), REGION)  # type: ignore[attr-defined]
    assert candidate.clampable is False
    assert "modifying" in candidate.reason


def test_clamp_and_release_round_trip(clients_moto: Any, moto_rds: Any) -> None:
    make_cluster(moto_rds)
    trip = round_trip(ACTION, clients_moto, REGION, "catalogue")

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

"""EKS managed node groups: what is and is not a node group Clamper can scale to zero."""

from __future__ import annotations

from typing import Any

import pytest
from roundtrip import a_target, discover_one, handler, round_trip
from support import REGION

from clamper.core.cost import eks_nodegroup_price
from clamper.core.ledger import STATUS_CLAMPED, STATUS_RELEASED, Entry
from clamper.core.resources import Unsupported
from clamper.core.resources.eks import FARGATE_REASON, fargate_profiles, split_target

ACTION = "eks-nodegroup"
CLUSTER = "prod"


def make_nodegroup(
    eks: Any,
    name: str = "workers",
    *,
    cluster: str = CLUSTER,
    sizes: tuple[int, int, int] = (2, 3, 6),
    instance_types: list[str] | None = None,
) -> str:
    """A cluster (if needed) and a managed node group, `sizes` as min/desired/max."""
    if cluster not in eks.list_clusters()["clusters"]:
        eks.create_cluster(
            name=cluster,
            roleArn="arn:aws:iam::123456789012:role/eks",
            resourcesVpcConfig={"subnetIds": ["subnet-1"]},
        )
    minimum, desired, maximum = sizes
    eks.create_nodegroup(
        clusterName=cluster,
        nodegroupName=name,
        nodeRole="arn:aws:iam::123456789012:role/nodes",
        subnets=["subnet-1"],
        scalingConfig={"minSize": minimum, "desiredSize": desired, "maxSize": maximum},
        instanceTypes=instance_types or ["m5.large"],
        tags={"clamper:managed": "true"},
    )
    return f"{cluster}/{name}"


def raw(**overrides: Any) -> dict[str, Any]:
    nodegroup = {
        "clusterName": CLUSTER,
        "nodegroupName": "workers",
        "status": "ACTIVE",
        "capacityType": "ON_DEMAND",
        "instanceTypes": ["m5.large"],
        "scalingConfig": {"minSize": 2, "desiredSize": 3, "maxSize": 6},
        "tags": {"clamper:managed": "true"},
    }
    nodegroup.update(overrides)
    return nodegroup


def an_entry(target_id: str, previous: dict[str, Any]) -> Entry:
    return Entry(
        clamp_id="20261209t120000z-a1b2c3",
        target=a_target(ACTION, target_id, REGION),
        status=STATUS_CLAMPED,
        previous_state=previous,
        applied_state={"min_size": 0, "max_size": 1, "desired_size": 0},
        created_at="2026-12-09T12:00:00+00:00",
        updated_at="2026-12-09T12:00:00+00:00",
    )


def test_an_active_node_group_is_a_candidate(clients_moto: Any, moto_eks: Any) -> None:
    target = make_nodegroup(moto_eks)
    candidate = discover_one(ACTION, clients_moto, REGION, target)
    assert candidate.clampable is True
    assert candidate.state == {"min_size": 2, "max_size": 6, "desired_size": 3}
    assert candidate.tags["clamper:managed"] == "true"
    assert candidate.description == "m5.large, min 2 / desired 3 / max 6"
    assert candidate.price == eks_nodegroup_price(["m5.large"], 3)


def test_node_groups_in_every_cluster_are_found(clients_moto: Any, moto_eks: Any) -> None:
    first = make_nodegroup(moto_eks, "a", cluster="one")
    second = make_nodegroup(moto_eks, "b", cluster="two")
    found = {item.target_id for item in handler(ACTION).discover(clients_moto, REGION)}
    assert {first, second} <= found


def test_a_node_group_already_at_zero_is_reported() -> None:
    nodegroup = raw(scalingConfig={"minSize": 0, "desiredSize": 0, "maxSize": 3})
    candidate = handler(ACTION)._candidate(nodegroup, REGION)  # type: ignore[attr-defined]
    assert candidate.clampable is False
    assert candidate.reason == "already at zero"


@pytest.mark.parametrize("status", ["UPDATING", "CREATING", "DEGRADED", "DELETING"])
def test_a_node_group_that_is_not_active_is_reported(status: str) -> None:
    candidate = handler(ACTION)._candidate(raw(status=status), REGION)  # type: ignore[attr-defined]
    assert candidate.clampable is False
    assert f"status is {status}" in candidate.reason


def test_a_spot_node_group_is_clampable_but_unpriced() -> None:
    candidate = handler(ACTION)._candidate(raw(capacityType="SPOT"), REGION)  # type: ignore[attr-defined]
    assert candidate.clampable is True
    assert candidate.price is None
    assert candidate.description.startswith("m5.large spot, ")


def test_a_node_group_with_no_name_is_skipped() -> None:
    assert handler(ACTION)._candidate(raw(nodegroupName=""), REGION) is None  # type: ignore[attr-defined]


def test_clamp_and_release_round_trip(clients_moto: Any, moto_eks: Any) -> None:
    target = make_nodegroup(moto_eks)
    trip = round_trip(ACTION, clients_moto, REGION, target)

    assert trip.clamped.status == STATUS_CLAMPED
    assert trip.state_after_clamp == {"min_size": 0, "max_size": 1, "desired_size": 0}
    assert trip.clamped.applied_state == trip.state_after_clamp
    assert trip.released.status == STATUS_RELEASED
    assert trip.state_after_release == {"min_size": 2, "max_size": 6, "desired_size": 3}


def test_a_dry_run_scales_nothing(clients_moto: Any, moto_eks: Any) -> None:
    target = make_nodegroup(moto_eks)
    trip = round_trip(ACTION, clients_moto, REGION, target, dry_run=True)
    assert trip.state_after_clamp == {"min_size": 2, "max_size": 6, "desired_size": 3}


def test_live_state_is_none_for_a_node_group_that_is_gone(clients_moto: Any, moto_eks: Any) -> None:
    make_nodegroup(moto_eks)
    entry = an_entry(f"{CLUSTER}/never-existed", {"min_size": 1})
    assert handler(ACTION).live_state(clients_moto, entry) is None


def test_live_state_is_none_for_a_cluster_that_is_gone(clients_moto: Any) -> None:
    entry = an_entry("no-such-cluster/workers", {"min_size": 1})
    assert handler(ACTION).live_state(clients_moto, entry) is None


@pytest.mark.parametrize(
    "previous",
    [
        {"min_size": 1, "max_size": 0, "desired_size": 0},
        {"min_size": 4, "max_size": 6, "desired_size": 3},
        {"min_size": 1, "max_size": 2, "desired_size": 5},
        {"min_size": "x", "max_size": 2, "desired_size": 1},
        {"min_size": 1, "desired_size": 1},
    ],
)
def test_an_inconsistent_recorded_size_is_not_released(previous: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        handler(ACTION).release_params(an_entry(f"{CLUSTER}/workers", previous))


@pytest.mark.parametrize("target_id", ["prod", "prod/", "/workers", "a/b/c"])
def test_a_malformed_target_id_is_refused(target_id: str) -> None:
    with pytest.raises(ValueError):
        split_target(target_id)


# --- Fargate profiles: found, never clamped -------------------------------


def make_profile(eks: Any, name: str = "batch", *, namespaces: tuple[str, ...] = ("jobs",)) -> None:
    if CLUSTER not in eks.list_clusters()["clusters"]:
        make_nodegroup(eks)
    eks.create_fargate_profile(
        clusterName=CLUSTER,
        fargateProfileName=name,
        podExecutionRoleArn="arn:aws:iam::123456789012:role/pods",
        subnets=["subnet-1"],
        selectors=[{"namespace": item} for item in namespaces],
    )


def test_fargate_profiles_are_listed_not_clamped(clients_moto: Any, moto_eks: Any) -> None:
    make_profile(moto_eks, namespaces=("jobs", "etl"))
    assert fargate_profiles(clients_moto, REGION) == [
        Unsupported(
            kind="EKS Fargate",
            resource_id=f"{CLUSTER}/batch",
            region=REGION,
            description="profile for etl, jobs, ACTIVE",
            reason=FARGATE_REASON,
            price=None,
        )
    ]


def test_a_profile_is_never_a_node_group_candidate(clients_moto: Any, moto_eks: Any) -> None:
    make_profile(moto_eks)
    found = {item.target_id for item in handler(ACTION).discover(clients_moto, REGION)}
    assert found == {f"{CLUSTER}/workers"}


def test_an_account_with_no_clusters_has_no_profiles(clients_moto: Any) -> None:
    assert fargate_profiles(clients_moto, REGION) == []

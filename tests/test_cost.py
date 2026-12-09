"""The price table's per-family helpers."""

from __future__ import annotations

import pytest

from clamper.core.cost import eks_nodegroup_price, load_table, redshift_price


def test_a_redshift_cluster_is_priced_per_node() -> None:
    price = redshift_price("ra3.xlplus", 2)
    assert price is not None
    assert price.hourly_usd == pytest.approx(2 * load_table().families["redshift"]["ra3.xlplus"])
    assert price.basis.startswith("2x ra3.xlplus, ")


def test_an_unlisted_node_type_gets_no_figure() -> None:
    assert redshift_price("ra9.huge", 4) is None


@pytest.mark.parametrize("nodes", [0, -1])
def test_a_nonsense_node_count_gets_no_figure(nodes: int) -> None:
    assert redshift_price("dc2.large", nodes) is None


def test_an_eks_node_group_is_priced_per_node() -> None:
    price = eks_nodegroup_price(["m5.large"], 3)
    assert price is not None
    assert price.hourly_usd == pytest.approx(3 * load_table().families["ec2"]["m5.large"])
    assert price.basis.startswith("3x m5.large, ")


@pytest.mark.parametrize(
    ("instance_types", "nodes", "capacity_type"),
    [
        (["m5.large", "m5.xlarge"], 2, "ON_DEMAND"),
        ([], 2, "ON_DEMAND"),
        (["m5.large"], 2, "SPOT"),
        (["m9.giant"], 2, "ON_DEMAND"),
        (["m5.large"], 0, "ON_DEMAND"),
    ],
)
def test_an_eks_node_group_without_a_defensible_figure_gets_none(
    instance_types: list[str], nodes: int, capacity_type: str
) -> None:
    assert eks_nodegroup_price(instance_types, nodes, capacity_type=capacity_type) is None

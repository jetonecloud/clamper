"""EKS managed node groups: scale to zero, and restore the recorded sizes.

The node group and not the Auto Scaling group under it: EKS owns that group
and puts it back to the node group's own sizes, so a clamp on the Auto
Scaling group would be undone by EKS rather than held. The node group is the
one place a clamp sticks.

Like ECS, the identity is a pair, so the target id is `<cluster>/<nodegroup>`.

**`maxSize` goes to 1, not 0.** EKS refuses a maximum below one. Leaving the
recorded maximum in place would let a cluster autoscaler, answering the
pods the clamp just evicted, bring the whole group straight back. One node is
the least the API allows, and the most the clamp can leak. The release puts
all three sizes back from the ledger.

The honest cost, in `actions.yml` notes and in every plan: the group's nodes
are terminated and their pods go Pending. The control plane keeps billing,
and so do Fargate pods, which are listed by `fargate_profiles` as found and
not clamped. Nodes Karpenter launched are not in any node group and Clamper
does not see them.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from botocore.exceptions import ClientError

from clamper.core.cost import eks_nodegroup_price
from clamper.core.ledger import Entry
from clamper.core.resources.base import (
    Candidate,
    Handler,
    Unsupported,
    int_or_none,
    paginate,
    register,
    require_int,
)
from clamper.core.session import Clients

#: The only status EKS accepts a scaling change from.
UPDATABLE = "ACTIVE"

#: The smallest maximum EKS accepts. The clamp's maximum.
CLAMP_MAX_SIZE = 1

#: `<cluster>/<nodegroup>`. A slash cannot appear in either name.
SEPARATOR = "/"

NOT_FOUND = frozenset({"ResourceNotFoundException"})

FARGATE_REASON = (
    "Fargate pods bill per vCPU- and GB-hour while they run, and a Fargate profile "
    "has no size to scale: only scaling the workloads in Kubernetes stops them. "
    "See docs/actions.md."
)


def split_target(target_id: str) -> tuple[str, str]:
    """`<cluster>/<nodegroup>` back into its halves. Raises rather than guessing."""
    cluster, separator, nodegroup = target_id.partition(SEPARATOR)
    if not separator or not cluster or not nodegroup or SEPARATOR in nodegroup:
        raise ValueError(
            f"{target_id!r} is not an EKS node group target id. They are "
            f"`<cluster>/<nodegroup>`, and both halves are required."
        )
    return cluster, nodegroup


def _not_found(exc: ClientError) -> bool:
    error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
    return str(error.get("Code") or "") in NOT_FOUND


def _sizes(nodegroup: Mapping[str, Any]) -> dict[str, int]:
    scaling = nodegroup.get("scalingConfig") or {}
    return {
        "min_size": int_or_none(scaling.get("minSize")) or 0,
        "max_size": int_or_none(scaling.get("maxSize")) or 0,
        "desired_size": int_or_none(scaling.get("desiredSize")) or 0,
    }


def clusters(clients: Clients, region: str) -> list[str]:
    names: list[str] = []
    for page in paginate(clients, "eks", "list_clusters", region):
        names.extend(str(item) for item in page.get("clusters", []))
    return names


@register
class EksNodegroupHandler(Handler):
    action_id = "eks-nodegroup"

    def discover(self, clients: Clients, region: str) -> list[Candidate]:
        client = clients.get("eks", region=region)
        found: list[Candidate] = []
        for cluster in clusters(clients, region):
            for page in paginate(clients, "eks", "list_nodegroups", region, clusterName=cluster):
                for name in page.get("nodegroups", []):
                    response = client.describe_nodegroup(
                        clusterName=cluster, nodegroupName=str(name)
                    )
                    candidate = self._candidate(response.get("nodegroup") or {}, region)
                    if candidate is not None:
                        found.append(candidate)
        return found

    def _candidate(self, nodegroup: Mapping[str, Any], region: str) -> Candidate | None:
        cluster = str(nodegroup.get("clusterName") or "")
        name = str(nodegroup.get("nodegroupName") or "")
        if not cluster or not name:
            return None
        target_id = f"{cluster}{SEPARATOR}{name}"

        tags = {str(key): str(value) for key, value in (nodegroup.get("tags") or {}).items()}
        sizes = _sizes(nodegroup)
        status = str(nodegroup.get("status") or "unknown")
        instance_types = [str(item) for item in nodegroup.get("instanceTypes") or []]
        capacity = str(nodegroup.get("capacityType") or "ON_DEMAND")
        price = eks_nodegroup_price(instance_types, sizes["desired_size"], capacity_type=capacity)
        shape = ", ".join(instance_types) or "launch template"
        if capacity != "ON_DEMAND":
            shape = f"{shape} {capacity.lower()}"
        description = (
            f"{shape}, min {sizes['min_size']} / desired {sizes['desired_size']} / "
            f"max {sizes['max_size']}"
        )

        if status != UPDATABLE:
            return self.unclampable(
                target_id=target_id,
                region=region,
                description=f"{description}, {status}",
                tags=tags,
                reason=f"status is {status}; EKS only accepts a scaling change from ACTIVE",
                price=price,
            )
        if sizes["desired_size"] == 0 and sizes["min_size"] == 0:
            return self.unclampable(
                target_id=target_id,
                region=region,
                description=description,
                tags=tags,
                reason="already at zero",
                price=price,
            )
        return self.candidate(
            target_id=target_id,
            region=region,
            description=description,
            tags=tags,
            state=sizes,
            price=price,
        )

    def live_state(self, clients: Clients, entry: Entry) -> Mapping[str, Any] | None:
        cluster, name = split_target(entry.target.target_id)
        client = clients.get("eks", region=entry.target.region)
        try:
            response = client.describe_nodegroup(clusterName=cluster, nodegroupName=name)
        except ClientError as exc:
            if _not_found(exc):
                return None
            raise
        nodegroup = response.get("nodegroup")
        if not nodegroup or str(nodegroup.get("status") or "") == "DELETING":
            return None
        return _sizes(nodegroup)

    def clamp_params(self, candidate: Candidate) -> dict[str, Any]:
        cluster, name = split_target(candidate.target_id)
        return {
            "clusterName": cluster,
            "nodegroupName": name,
            "scalingConfig": {"minSize": 0, "maxSize": CLAMP_MAX_SIZE, "desiredSize": 0},
        }

    def applied_state(self, candidate: Candidate) -> dict[str, Any]:
        return {"min_size": 0, "max_size": CLAMP_MAX_SIZE, "desired_size": 0}

    def release_params(self, entry: Entry) -> dict[str, Any]:
        cluster, name = split_target(entry.target.target_id)
        minimum = require_int(entry, "min_size")
        maximum = require_int(entry, "max_size", minimum=1)
        desired = require_int(entry, "desired_size")
        if desired > maximum or minimum > maximum or minimum > desired:
            # The ledger is untrusted input. EKS would refuse this too, but
            # refusing it here says what is wrong in words a person can act on.
            raise ValueError(
                f"ledger entry {entry.clamp_id}/{entry.target.key} records "
                f"min={minimum}, desired={desired}, max={maximum}, which EKS would "
                f"reject. The entry is reported as unrestorable; restore the node "
                f"group's sizes by hand and the ledger will settle on the next "
                f"reconcile."
            )
        return {
            "clusterName": cluster,
            "nodegroupName": name,
            "scalingConfig": {"minSize": minimum, "maxSize": maximum, "desiredSize": desired},
        }


def fargate_profiles(clients: Clients, region: str) -> list[Unsupported]:
    """Every live Fargate profile in every EKS cluster in `region`, for a plan.

    Read-only, and returns `Unsupported` rather than `Candidate`, so there is
    no code path from here to a clamp. Listed because a cluster whose nodes
    were all scaled to zero can still be running its Fargate pods, and a plan
    that showed only the node groups would make the clamp look like the whole
    of the cluster's compute. No price: what a profile costs is whatever pods
    it matches, which is not in its description. A failure to read is the
    caller's to report.
    """
    client = clients.get("eks", region=region)
    found: list[Unsupported] = []
    for cluster in clusters(clients, region):
        for page in paginate(clients, "eks", "list_fargate_profiles", region, clusterName=cluster):
            for name in page.get("fargateProfileNames", []):
                response = client.describe_fargate_profile(
                    clusterName=cluster, fargateProfileName=str(name)
                )
                profile = response.get("fargateProfile") or {}
                status = str(profile.get("status") or "unknown")
                if status in {"DELETING", "DELETE_FAILED"}:
                    continue
                namespaces = sorted(
                    {
                        str(selector.get("namespace") or "")
                        for selector in profile.get("selectors") or []
                    }
                    - {""}
                )
                matched = ", ".join(namespaces) if namespaces else "no namespace"
                found.append(
                    Unsupported(
                        kind="EKS Fargate",
                        resource_id=f"{cluster}{SEPARATOR}{name}",
                        region=region,
                        description=f"profile for {matched}, {status}",
                        reason=FARGATE_REASON,
                        price=None,
                    )
                )
    return found

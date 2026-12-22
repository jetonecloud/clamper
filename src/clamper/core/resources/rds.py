"""RDS: DB instances, and the clusters of the engines on the RDS cluster API.

Aurora, DocumentDB and Neptune clusters, stopped, and started again if Clamper
stopped them. One module because they share a client, a tag shape and the
one fact about RDS that shapes everything else:

> "If you don't manually start your DB instance after it is stopped for seven
> consecutive days, RDS automatically starts your DB instance for you."

DocumentDB and Neptune document the same seven days for their clusters. So a clamp here
has a seven-day shelf life. Every row in `actions.yml` for this module
carries `restart_after_days: 7`, and the reconcile run reads `live_state` for
every entry still `clamped`, re-stops anything AWS started, and **says so in
the notification**. A database silently coming back up a week into a cost
incident is exactly the kind of thing a person needs told rather than
handled.

What AWS refuses, and Clamper therefore reports as not clamped with the
reason rather than attempting:

- an instance that has a read replica, or is one;
- an RDS for SQL Server instance in a Multi-AZ deployment;
- an instance that belongs to a cluster (Aurora, DocumentDB, Neptune or a
  Multi-AZ DB cluster) — the cluster is the thing to stop, and stopping a
  member directly is refused by AWS anyway. The reason names the action
  that stops that cluster, if one does;
- an Aurora Serverless v1 cluster, which pauses itself and cannot be stopped.

A cluster in a global database cannot be stopped either. There is no cheap
way to tell from `DescribeDBClusters` alone, so that one is left to AWS to
refuse, and comes back as a failed clamp carrying AWS's own message.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from botocore.exceptions import ClientError

from clamper.core.cost import rds_price
from clamper.core.ledger import Entry
from clamper.core.resources.base import (
    Candidate,
    Handler,
    paginate,
    register,
    tag_map,
)
from clamper.core.session import Clients

#: The only status a stop is accepted from.
STOPPABLE = "available"

#: Statuses that mean it is already off or on its way there.
ALREADY_STOPPED = frozenset({"stopped", "stopping"})

#: Not-found error codes. A resource that is gone is reported, never treated
#: as released.
NOT_FOUND = frozenset({"DBInstanceNotFound", "DBInstanceNotFoundFault", "DBClusterNotFoundFault"})


def _cluster_action(engine: str) -> tuple[str, str | None]:
    """How a member instance's cluster is named, and the action that stops it.

    An instance of every engine on the cluster API comes back from
    `DescribeDBInstances`, and each points at a different action. `None` for
    a cluster no action stops, such as a Multi-AZ DB cluster.
    """
    if engine.startswith("aurora"):
        return "Aurora", "aurora-cluster"
    if engine == "docdb":
        return "DocumentDB", "documentdb-cluster"
    if engine == "neptune":
        return "Neptune", "neptune-cluster"
    return f"{engine} DB", None


def _not_found(exc: ClientError) -> bool:
    error = exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
    return str(error.get("Code") or "") in NOT_FOUND


@register
class RdsInstanceHandler(Handler):
    action_id = "rds-instance"

    def discover(self, clients: Clients, region: str) -> list[Candidate]:
        found: list[Candidate] = []
        for page in paginate(clients, "rds", "describe_db_instances", region):
            for instance in page.get("DBInstances", []):
                candidate = self._candidate(instance, region)
                if candidate is not None:
                    found.append(candidate)
        return found

    def _candidate(self, instance: Mapping[str, Any], region: str) -> Candidate | None:
        identifier = str(instance.get("DBInstanceIdentifier") or "")
        if not identifier:
            return None

        tags = tag_map(instance.get("TagList"))
        status = str(instance.get("DBInstanceStatus") or "unknown")
        instance_class = str(instance.get("DBInstanceClass") or "unknown")
        engine = str(instance.get("Engine") or "unknown")
        multi_az = bool(instance.get("MultiAZ"))
        price = rds_price(instance_class, multi_az=multi_az)
        description = f"{instance_class}, {engine}{', Multi-AZ' if multi_az else ''}, {status}"

        def refuse(reason: str) -> Candidate:
            return self.unclampable(
                target_id=identifier,
                region=region,
                description=description,
                tags=tags,
                reason=reason,
                price=price,
            )

        if cluster := instance.get("DBClusterIdentifier"):
            kind, action = _cluster_action(engine)
            if action is None:
                return refuse(
                    f"member of the {kind} cluster {cluster}; AWS stops the cluster, "
                    f"not its members, and no action stops a {kind} cluster."
                )
            return refuse(
                f"member of the {kind} cluster {cluster}. Clamp the cluster instead - "
                f"tag it clamper:managed and the {action} action stops it."
            )
        if instance.get("ReadReplicaSourceDBInstanceIdentifier"):
            return refuse("is a read replica; AWS refuses to stop one")
        if instance.get("ReadReplicaDBInstanceIdentifiers"):
            return refuse("has a read replica; AWS refuses to stop it")
        if engine.startswith("sqlserver") and multi_az:
            return refuse("RDS for SQL Server in a Multi-AZ deployment; AWS refuses to stop it")
        if status in ALREADY_STOPPED:
            return refuse(f"already {status}")
        if status != STOPPABLE:
            return refuse(f"status is {status}; AWS only accepts a stop from available")

        return self.candidate(
            target_id=identifier,
            region=region,
            description=description,
            tags=tags,
            state={"status": status},
            price=price,
        )

    def live_state(self, clients: Clients, entry: Entry) -> Mapping[str, Any] | None:
        client = clients.get("rds", region=entry.target.region)
        try:
            response = client.describe_db_instances(DBInstanceIdentifier=entry.target.target_id)
        except ClientError as exc:
            if _not_found(exc):
                return None
            raise
        for instance in response.get("DBInstances", []):
            return {"status": str(instance.get("DBInstanceStatus") or "unknown")}
        return None

    def clamp_params(self, candidate: Candidate) -> dict[str, Any]:
        return {"DBInstanceIdentifier": candidate.target_id}

    def applied_state(self, candidate: Candidate) -> dict[str, Any]:
        # `stopped`, not `stopping`, for the same reason as EC2: a release
        # compares the live state with this, and by then a successful stop
        # has finished.
        return {"status": "stopped"}

    def release_params(self, entry: Entry) -> dict[str, Any]:
        return {"DBInstanceIdentifier": entry.target.target_id}


class ClusterHandler(Handler):
    """A cluster in the RDS cluster API, stopped and started as a whole.

    `DescribeDBClusters` returns every engine that uses the cluster API in one
    list, Aurora and the engines built on it alike. Each subclass claims the
    engines it is for with `claims`, and anything it does not claim is not
    this action: not a candidate, and not "found and refused" either, since
    another action, or none, is the right one to speak for it.
    """

    def claims(self, engine: str) -> bool:
        raise NotImplementedError

    def refusal(self, cluster: Mapping[str, Any]) -> str | None:
        """A reason this engine's cluster cannot be stopped, before the
        checks every cluster shares. `None` if there is none."""
        return None

    def discover(self, clients: Clients, region: str) -> list[Candidate]:
        found: list[Candidate] = []
        for page in paginate(clients, "rds", "describe_db_clusters", region):
            for cluster in page.get("DBClusters", []):
                candidate = self._candidate(cluster, region)
                if candidate is not None:
                    found.append(candidate)
        return found

    def _candidate(self, cluster: Mapping[str, Any], region: str) -> Candidate | None:
        identifier = str(cluster.get("DBClusterIdentifier") or "")
        if not identifier:
            return None
        engine = str(cluster.get("Engine") or "unknown")
        if not self.claims(engine):
            return None

        tags = tag_map(cluster.get("TagList"))
        status = str(cluster.get("Status") or "unknown")
        description = self.describe(cluster, engine, status)

        def refuse(reason: str) -> Candidate:
            return self.unclampable(
                target_id=identifier,
                region=region,
                description=description,
                tags=tags,
                reason=reason,
            )

        if reason := self.refusal(cluster):
            return refuse(reason)
        if cluster.get("ReplicationSourceIdentifier"):
            return refuse("is a cross-Region read replica; AWS refuses to stop one")
        if status in ALREADY_STOPPED:
            return refuse(f"already {status}")
        if status != STOPPABLE:
            return refuse(f"status is {status}; AWS only accepts a stop from available")

        return self.candidate(
            target_id=identifier,
            region=region,
            description=description,
            tags=tags,
            state={"status": status},
        )

    def describe(self, cluster: Mapping[str, Any], engine: str, status: str) -> str:
        members = len(cluster.get("DBClusterMembers") or [])
        return f"{engine}, {members} member(s), {status}"

    def live_state(self, clients: Clients, entry: Entry) -> Mapping[str, Any] | None:
        client = clients.get("rds", region=entry.target.region)
        try:
            response = client.describe_db_clusters(DBClusterIdentifier=entry.target.target_id)
        except ClientError as exc:
            if _not_found(exc):
                return None
            raise
        for cluster in response.get("DBClusters", []):
            return {"status": str(cluster.get("Status") or "unknown")}
        return None

    def clamp_params(self, candidate: Candidate) -> dict[str, Any]:
        return {"DBClusterIdentifier": candidate.target_id}

    def applied_state(self, candidate: Candidate) -> dict[str, Any]:
        return {"status": "stopped"}

    def release_params(self, entry: Entry) -> dict[str, Any]:
        return {"DBClusterIdentifier": entry.target.target_id}


@register
class AuroraClusterHandler(ClusterHandler):
    """Aurora clusters: the cluster is the unit AWS stops.

    No price. A cluster's cost is the sum of its member instances, which
    `DescribeDBClusters` names but does not size, and for Serverless v2 it is
    a capacity range rather than a class. A figure built from a guess at
    either would be a wrong number at the top of a plan, so the plan says
    "price unknown" instead.
    """

    action_id = "aurora-cluster"

    def claims(self, engine: str) -> bool:
        # Multi-AZ DB clusters for MySQL/PostgreSQL also come back from
        # DescribeDBClusters. They are not Aurora and have no action.
        return engine.startswith("aurora")

    def refusal(self, cluster: Mapping[str, Any]) -> str | None:
        if str(cluster.get("EngineMode") or "provisioned") == "serverless":
            return "Aurora Serverless v1 pauses itself and AWS does not allow stopping it"
        return None

    def describe(self, cluster: Mapping[str, Any], engine: str, status: str) -> str:
        mode = str(cluster.get("EngineMode") or "provisioned")
        members = len(cluster.get("DBClusterMembers") or [])
        return f"{engine}, {mode}, {members} member(s), {status}"


@register
class DocumentDbClusterHandler(ClusterHandler):
    """Amazon DocumentDB clusters, which live in the RDS cluster API.

    `DescribeDBClusters` returns them with engine `docdb`, and AWS stops and
    starts them with the same calls as Aurora, restarting a stopped one
    after seven days in the same way. No price, for Aurora's reason: the
    cost is the members', which the cluster names but does not size.
    """

    action_id = "documentdb-cluster"

    def claims(self, engine: str) -> bool:
        return engine == "docdb"


@register
class NeptuneClusterHandler(ClusterHandler):
    """Amazon Neptune clusters, which live in the RDS cluster API.

    Engine `neptune` in `DescribeDBClusters`, stopped and started with
    Aurora's calls, and restarted by AWS after seven days like the rest. No
    price: provisioned members are named but not sized, and serverless
    capacity is a range.
    """

    action_id = "neptune-cluster"

    def claims(self, engine: str) -> bool:
        return engine == "neptune"

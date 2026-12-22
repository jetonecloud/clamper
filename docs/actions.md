# Actions

Everything Clamper can do to your resources, one action at a time. The
source of truth is [`actions.yml`](../src/clamper/data/actions.yml): this page
explains it, and if the two ever disagree the YAML is right and this page is
a bug.

Each action is a pair of calls, a clamp and its inverse. Fifteen boto3 calls
in all, pinned by a test (DocumentDB and Neptune use Aurora's two), and
every one goes through the single write path in `core/actuator.py`. The
enforcer's IAM policy is generated from the same rows, so the permissions
Clamper asks for and the things it can do are one list.

| Id (for `targets.types`) | Clamp | Release | Records |
|---|---|---|---|
| `ec2-instance` | `ec2:StopInstances` | `ec2:StartInstances` | `state` |
| `autoscaling-group` | `autoscaling:UpdateAutoScalingGroup`, min and desired to 0 | the same call, with the recorded sizes | `min_size`, `max_size`, `desired_capacity` |
| `ecs-service` | `ecs:UpdateService`, desired count to 0 | the same call, with the recorded count | `desired_count` |
| `rds-instance` | `rds:StopDBInstance` | `rds:StartDBInstance` | `status` |
| `aurora-cluster` | `rds:StopDBCluster` | `rds:StartDBCluster` | `status` |
| `documentdb-cluster` | `rds:StopDBCluster` | `rds:StartDBCluster` | `status` |
| `neptune-cluster` | `rds:StopDBCluster` | `rds:StartDBCluster` | `status` |
| `lambda-function` | `lambda:PutFunctionConcurrency`, reserved concurrency 0 | the recorded value, or `lambda:DeleteFunctionConcurrency` if there was none | `reserved_concurrent_executions` |
| `sagemaker-notebook` | `sagemaker:StopNotebookInstance` | `sagemaker:StartNotebookInstance` | `status` |
| `redshift-cluster` | `redshift:PauseCluster` | `redshift:ResumeCluster` | `status` |
| `eks-nodegroup` | `eks:UpdateNodegroupConfig`, min and desired to 0, max to 1 | the same call, with the recorded sizes | `min_size`, `max_size`, `desired_size` |

"Records" is what goes into the ledger *before* the clamp call. It is what
`clamper release` restores, and what it compares the live resource against
to detect a hand-made change since.

## What each one does to you

A clamp is an outage, chosen because it is reversible. These are the
consequences worth knowing before you tag something. `clamper plan` shows
the relevant ones under each target.

### EC2 instances

- EBS volumes keep billing while the instance is stopped. The saving is the
  instance hours.
- **Instance-store volumes are wiped on stop**, and anything in RAM is lost.
- A stopped instance usually comes back with a different public IPv4
  address, unless it has an Elastic IP.
- **Not clamped, with the reason:** an instance in an Auto Scaling group
  (the group would relaunch it; tag the group instead), a Spot instance (its
  restart depends on capacity, so the release is not guaranteed), and an
  instance that is not `running`.
- Release starts only the instances Clamper stopped.

### Auto Scaling groups

The group's `MinSize` and `DesiredCapacity` go to zero rather than its
instances being stopped, because AWS's own documentation says Auto Scaling
restarts or replaces an instance that something else stops. Stopping them
directly would look like it worked, and it would not.

- **Scaling to zero terminates the group's instances.** That is Auto
  Scaling's own behaviour, and it is why the group's sizes are what Clamper
  records and restores, not the instances.
- Anything holding state on those instances loses it. Put `clamper:protect`
  on a group whose instances are not disposable.
- Release restores the recorded min, max and desired, and Auto Scaling
  launches fresh instances from the current launch template.

### ECS services

- Running tasks are stopped. A service behind a load balancer fails its
  health checks and the target group empties.
- A service with a long draining timeout takes a while to reach zero. The
  clamp is recorded when the API accepts it, which is not the same moment
  as the tasks being gone.
- Release restores the recorded desired count.

### RDS instances and Aurora clusters

- **AWS restarts a stopped instance or cluster after seven consecutive
  days.** The scheduled reconcile notices a clamped database that is
  available again, stops it again, and says so in the notification — if a
  person started it on purpose, `clamper release` is the way to keep it up.
- Storage, provisioned IOPS and backup storage keep billing while it is
  stopped. The saving is the instance hours.
- Starting a stopped database requires recovery and can take minutes to
  hours. A release is not instant.
- **Not clamped, with the reason:** an instance that has a read replica or
  is one, an RDS for SQL Server instance in a Multi-AZ deployment, and a
  cluster in a global database. AWS refuses all three.
- An instance that belongs to a cluster is not clamped on its own. The
  reason names the action that stops its cluster.

### DocumentDB and Neptune clusters

Both engines are built on the RDS cluster API. Their clusters come back from
`DescribeDBClusters` with engine `docdb` or `neptune`, and AWS stops and
starts them with `rds:StopDBCluster` and `rds:StartDBCluster`, the same
calls as Aurora. Each has its own action id, so you can enable one without
the others, and each cluster is offered by exactly one action.

- **AWS restarts a stopped cluster after seven consecutive days**, as it
  does for RDS. The scheduled reconcile stops it again and says so.
- Storage and backup storage keep billing. The saving is the member
  instances' compute, serverless Neptune capacity included.
- Starting a cluster takes minutes, and its endpoints refuse connections
  until it is available.
- **No price.** A cluster names its members but does not size them, so the
  plan says "price unknown", as it does for Aurora.
- **Not clamped, with the reason:** a cross-Region secondary, a cluster
  already stopped, and one in any status other than `available`. A
  secondary in a global cluster is refused by AWS and reported as failed
  with AWS's message.
- **Not found:** DocumentDB elastic clusters and Neptune Analytics graphs.
  They use different APIs, and no action covers them.

### Lambda functions

Reserved concurrency goes to zero, so every invocation is throttled. The
function, its code and its triggers are untouched; it is the least
destructive way to stop a function in a retry loop from costing anything.

- Throttled invocations fail. An asynchronous invocation is retried and may
  land in the function's dead-letter queue or on-failure destination; a
  synchronous caller gets a 429.
- An event source mapping keeps trying, so an SQS queue behind a clamped
  function accumulates and may start sending messages to its own
  dead-letter queue.
- Release puts the recorded reservation back. If the function had none, the
  release *removes* the setting with `lambda:DeleteFunctionConcurrency`
  rather than inventing a number — the one named exception to "no delete
  verbs", because it deletes a setting, not a resource.
- Clamper's own enforcer function is excluded three independent ways. An
  enforcer that throttled itself could not release itself, and nor could
  anything else.

### SageMaker notebook instances

- Anything on the instance's own filesystem outside
  `/home/ec2-user/SageMaker` is lost on stop, including installed packages.
  The EBS volume for that directory survives and keeps billing.
- A running notebook's kernel state is lost, and unsaved work with it.

### Redshift clusters

- A pause suspends on-demand billing for the cluster's nodes. RA3 managed
  storage and backup storage keep billing, so the saving is the node hours.
- Queries running at the pause are cancelled and their connections dropped.
  A resume takes several minutes, and the cluster comes back with a cold
  result cache.
- Only a cluster in `available` is paused. One that is resizing, modifying
  or otherwise mid-change is reported as not clamped with its status, and
  one that is already paused is reported as such.
- **A scheduled resume will undo the clamp.** If the cluster has a
  scheduled action that resumes it (a common way to run a warehouse only
  in office hours), Redshift resumes it at the next scheduled time and the
  spend starts again. Clamper does not change or remove schedules; check
  for one with `aws redshift describe-scheduled-actions`.
- Reserved nodes bill whether the cluster is paused or not.
- The price in a plan is the node type's rate times the node count, which
  is what a pause stops billing.

### EKS node groups

Managed node groups only, named `<cluster>/<nodegroup>` in a plan, a
selector and a release.

- **The nodes are terminated.** EKS drains each node through the Kubernetes
  API before it goes, but AWS documents that pod disruption budgets are not
  respected when the desired count is reduced, and that a node still
  draining after 15 minutes is terminated anyway. Evicted pods stay
  `Pending` until the release brings nodes back.
- Anything on a node's local disk or in an `emptyDir` volume is gone.
  Persistent volumes survive and keep billing; an EBS volume can only
  reattach to a node in its own Availability Zone, so a StatefulSet pod can
  wait after the release until the group has a node there again.
- **The control plane keeps billing**, and so do Fargate pods. The saving is
  the nodes.
- `maxSize` goes to **1**, not 0, because EKS does not accept a maximum
  below one. Leaving the recorded maximum would let a cluster autoscaler,
  answering the pods the clamp just evicted, scale the whole group back up;
  one node is the most it can now add. If it does, the release reports a
  conflict, and `--force` puts the recorded sizes back.
- Nodes Karpenter launched are not in any node group and are not touched.
- Only an `ACTIVE` node group is scaled. One updating, degraded or being
  created is reported with its status; one already at zero is reported as
  such.
- The Auto Scaling group behind a node group is never clamped as an
  `autoscaling-group`: EKS owns it and resets it to the node group's sizes,
  so a plan reports it, naming the node group to clamp instead.
- A release restores the recorded sizes, and EKS launches fresh nodes from
  the node group's current launch template or AMI release.
- The price in a plan is the instance type's EC2 rate times the desired
  size. A node group with several instance types, or Spot capacity, shows no
  price rather than a guess.

## Deliberately not here

**Nothing that terminates or deletes.** A row in `actions.yml` whose method
or IAM action starts with a terminate, delete or other destructive verb
makes the registry refuse to load, so the package fails to import. This is a
property of the code, not a policy in a document.

**SageMaker endpoints.** They are often the biggest number on the bill, and
the only way to stop their cost is `DeleteEndpoint`. The inverse would be
`CreateEndpoint` with a configuration that may reference a model somebody
has since deleted — a rebuild that might fail, not a restore. A release
that silently fails to bring back a production inference endpoint is worse
than never having stopped it. `clamper plan` lists the endpoints it finds,
priced, under "found, not in v1", so the number stays visible.

**Redshift Serverless workgroups.** A workgroup has no pause. It bills per
RPU-hour of the queries it runs, and the only thing that would take that
to zero is deleting it. `clamper plan` lists the workgroups it finds under
"found, not in v1", without a price, since a base capacity is not a usage
figure.

**EKS Fargate profiles.** A profile has no size to scale: it bills for the
pods it matches while they run, and only scaling those workloads in
Kubernetes stops them. Clamper does not talk to the Kubernetes API.
`clamper plan` lists the profiles it finds, with the namespaces they match,
under "found, not in v1", without a price.

**Anything data-plane.** Clamper does not cap data transfer, does not touch
S3, and cannot stop charges already accrued.

## Adding an action

See [`CONTRIBUTING.md`](../CONTRIBUTING.md#adding-an-action). In short: a
row in `actions.yml`, a handler in `core/resources/`, a moto round-trip test,
and no change to the actuator. If the action is not reversible from what the
ledger records, it does not belong in Clamper.

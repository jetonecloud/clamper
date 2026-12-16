"""Target selection: the seven steps, self-exclusion, and the cap.

Pure functions over candidates, so no AWS at all. The candidates are built
through the real handlers' constructors, which enforce the same invariants
discovery does.
"""

from __future__ import annotations

from typing import Any

import pytest
from roundtrip import handler

from clamper.core.config import Config, Limit, Scope, Stage, loads
from clamper.core.cost import Price
from clamper.core.names import StackNames
from clamper.core.resources import Candidate
from clamper.core.resources.base import STACK_TAG
from clamper.core.targets import (
    CHECK_NAME,
    CHECK_STACK_RESOURCES,
    CHECK_STACK_TAG,
    DROP_LATER,
    DROP_OUT_OF_SCOPE,
    DROP_PROTECTED,
    DROP_SELF,
    DROP_TYPE_DISABLED,
    DROP_UNCLAMPABLE,
    ENV_STACK_NAME,
    ENV_STACK_RESOURCES,
    SelfIdentity,
    select,
)

MANAGED = {"clamper:managed": "true"}
IDENTITY = SelfIdentity(stack_name="clamper")


def config(extra: str = "") -> Config:
    return loads("version: 1\nlimits:\n  - id: whole-account\n    amount_usd: 500\n" + extra)


def ec2(
    instance_id: str = "i-0123456789abcdef0",
    *,
    tags: dict[str, str] | None = None,
    hourly: float | None = None,
) -> Candidate:
    return handler("ec2-instance").candidate(
        target_id=instance_id,
        region="us-east-1",
        description="m5.large, running",
        tags=MANAGED if tags is None else tags,
        state={"state": "running"},
        price=Price(hourly, "test") if hourly is not None else None,
    )


def fn(name: str, *, tags: dict[str, str] | None = None) -> Candidate:
    return handler("lambda-function").candidate(
        target_id=name,
        region="us-east-1",
        description="python3.12",
        tags=MANAGED if tags is None else tags,
        state={"reserved_concurrent_executions": None},
    )


def run(candidates: list[Candidate], cfg: Config | None = None, **kwargs: Any) -> Any:
    chosen = cfg or config()
    return select(candidates, chosen, chosen.limits, kwargs.pop("identity", IDENTITY), **kwargs)


# --- 3. selected --------------------------------------------------------


def test_a_managed_resource_is_a_target() -> None:
    assert [item.target_id for item in run([ec2()]).targets] == ["i-0123456789abcdef0"]


def test_an_untagged_resource_is_counted_not_listed() -> None:
    selection = run([ec2(tags={})])
    assert selection.targets == ()
    assert selection.dropped == ()
    assert selection.not_selected == 1


def test_the_managed_tag_value_has_to_match() -> None:
    assert run([ec2(tags={"clamper:managed": "false"})]).targets == ()


def test_a_selector_opts_in_by_id() -> None:
    cfg = config(
        "targets:\n  selectors:\n    - type: ec2-instance\n      ids: [i-0123456789abcdef0]\n"
    )
    assert len(run([ec2(tags={})], cfg).targets) == 1


def test_a_selector_for_another_type_does_not_match() -> None:
    cfg = config(
        "targets:\n  selectors:\n    - type: rds-instance\n      ids: [i-0123456789abcdef0]\n"
    )
    assert run([ec2(tags={})], cfg).targets == ()


def test_include_untagged_widens_with_its_acknowledgement() -> None:
    cfg = config(
        "targets:\n  include_untagged: true\n"
        '  untagged_acknowledgement: "I understand this can stop resources nobody tagged"\n'
    )
    assert len(run([ec2(tags={})], cfg).targets) == 1


# --- 1. scope -----------------------------------------------------------


def test_a_tag_scoped_limit_only_covers_its_tag() -> None:
    cfg = config()
    scoped = Limit(id="team", amount_usd=10, scope=Scope(kind="tag", tag="team", value="ml"))
    inside = ec2("i-0000000000000000a", tags={**MANAGED, "team": "ml"})
    outside = ec2("i-0000000000000000b", tags={**MANAGED, "team": "web"})

    selection = select([inside, outside], cfg, [scoped], IDENTITY)

    assert [item.target_id for item in selection.targets] == ["i-0000000000000000a"]
    assert [(item.candidate.target_id, item.category) for item in selection.dropped] == [
        ("i-0000000000000000b", DROP_OUT_OF_SCOPE)
    ]


# --- 2. enabled types ---------------------------------------------------


def test_a_disabled_type_is_dropped_with_the_reason() -> None:
    cfg = config("targets:\n  types: [rds-instance]\n")
    (dropped,) = run([ec2()], cfg).dropped
    assert dropped.category == DROP_TYPE_DISABLED


# --- 4. protect ---------------------------------------------------------


@pytest.mark.parametrize("value", ["true", "false", "", "no"])
def test_the_protect_tag_wins_with_any_value(value: str) -> None:
    """Any value, including "false". A tag you can set in the console and be
    certain about is worth more than the flexibility of a value check."""
    (dropped,) = run([ec2(tags={**MANAGED, "clamper:protect": value})]).dropped
    assert dropped.category == DROP_PROTECTED


def test_protect_beats_a_selector_and_include_untagged() -> None:
    cfg = config(
        "targets:\n  include_untagged: true\n"
        '  untagged_acknowledgement: "I understand this can stop resources nobody tagged"\n'
        "  selectors:\n    - type: ec2-instance\n      ids: [i-0123456789abcdef0]\n"
    )
    selection = run([ec2(tags={"clamper:protect": "true"})], cfg)
    assert selection.targets == ()
    assert selection.dropped[0].category == DROP_PROTECTED


def test_every_protected_resource_is_listed_opted_in_or_not() -> None:
    """So a resource that silently stopped being protected is visible in the
    next plan."""
    selection = run([ec2(tags={"clamper:protect": "true"})])
    assert len(selection.protected) == 1


def test_a_custom_protect_tag_is_honoured() -> None:
    cfg = config("targets:\n  protect_tag: do-not-stop\n")
    assert run([ec2(tags={**MANAGED, "do-not-stop": "1"})], cfg).targets == ()
    # And the default key then means nothing.
    assert len(run([ec2(tags={**MANAGED, "clamper:protect": "1"})], cfg).targets) == 1


# --- 5. self-exclusion --------------------------------------------------

ENFORCER = StackNames("clamper").function


def enforcer(tags: dict[str, str] | None = None) -> Candidate:
    return fn(ENFORCER, tags={**MANAGED, **(tags or {})})


@pytest.mark.parametrize(
    ("check", "candidate", "identity"),
    [
        (
            CHECK_STACK_TAG,
            fn("renamed-fn", tags={**MANAGED, STACK_TAG: "clamper"}),
            SelfIdentity("clamper"),
        ),
        (
            CHECK_STACK_RESOURCES,
            fn("renamed-fn"),
            SelfIdentity(
                "clamper",
                resource_ids=frozenset(
                    {"arn:aws:lambda:us-east-1:123456789012:function:renamed-fn"}
                ),
            ),
        ),
        (CHECK_NAME, enforcer(), SelfIdentity("clamper")),
    ],
)
def test_each_self_check_excludes_on_its_own(
    check: str, candidate: Candidate, identity: SelfIdentity
) -> None:
    """All three have to fail for the bad outcome. Each is tested with the
    other two switched off, so none of them is load-bearing by accident."""
    alone = SelfIdentity(identity.stack_name, identity.resource_ids, checks=(check,))
    (dropped,) = run([candidate], identity=alone).dropped
    assert dropped.category == DROP_SELF
    others = tuple(
        item for item in (CHECK_STACK_TAG, CHECK_STACK_RESOURCES, CHECK_NAME) if item != check
    )
    without = SelfIdentity(identity.stack_name, identity.resource_ids, checks=others)
    assert len(run([candidate], identity=without).targets) == 1


def test_the_enforcer_is_excluded_even_with_include_untagged() -> None:
    cfg = config(
        "targets:\n  include_untagged: true\n"
        '  untagged_acknowledgement: "I understand this can stop resources nobody tagged"\n'
    )
    assert run([fn(ENFORCER, tags={})], cfg).targets == ()


def test_self_exclusion_happens_before_the_cap() -> None:
    """A run over the cap cannot have excluded the enforcer "later"."""
    cfg = config("safety:\n  max_actions_per_run: 1\n")
    selection = run([enforcer(), ec2()], cfg)
    assert selection.over_cap is False
    assert [item.target_id for item in selection.targets] == ["i-0123456789abcdef0"]


def test_the_identity_is_read_from_the_stack_environment() -> None:
    identity = SelfIdentity.from_env(
        {ENV_STACK_NAME: "clamper", ENV_STACK_RESOURCES: "clamper-ledger, arn:aws:sns:x:y:z"}
    )
    assert identity.stack_name == "clamper"
    assert identity.resource_ids == {"clamper-ledger", "arn:aws:sns:x:y:z"}


def test_the_enforcer_refuses_to_guess_its_own_stack() -> None:
    with pytest.raises(RuntimeError, match="does not guess"):
        SelfIdentity.from_env({})


# --- 6. clampable now ---------------------------------------------------


def test_an_unclampable_candidate_is_dropped_with_its_own_reason() -> None:
    stopped = handler("ec2-instance").unclampable(
        target_id="i-0123456789abcdef0",
        region="us-east-1",
        description="m5.large, stopped",
        tags=MANAGED,
        reason="already stopped",
    )
    (dropped,) = run([stopped]).dropped
    assert dropped.category == DROP_UNCLAMPABLE
    assert dropped.reason == "already stopped"


def test_an_id_that_could_not_be_released_is_never_clamped() -> None:
    (dropped,) = run([ec2("not-an-instance-id")]).dropped
    assert dropped.category == DROP_UNCLAMPABLE
    assert "could not be undone" in dropped.reason


# --- 7. the cap ---------------------------------------------------------


def test_over_the_cap_nothing_is_actionable() -> None:
    """Not the first fifty. Truncating would act on whichever ones the API
    returned first and leave the account half-stopped by accident."""
    cfg = config("safety:\n  max_actions_per_run: 2\n")
    selection = run([ec2(f"i-000000000000000{n}a") for n in range(3)], cfg)
    assert selection.over_cap is True
    assert len(selection.targets) == 3
    assert selection.actionable == ()


def test_at_the_cap_everything_is_actionable() -> None:
    cfg = config("safety:\n  max_actions_per_run: 3\n")
    selection = run([ec2(f"i-000000000000000{n}a") for n in range(3)], cfg)
    assert selection.over_cap is False
    assert len(selection.actionable) == 3


def test_targets_are_ordered_most_expensive_first() -> None:
    selection = run(
        [
            ec2("i-0000000000000000a", hourly=0.1),
            ec2("i-0000000000000000b"),
            ec2("i-0000000000000000c", hourly=32.77),
        ]
    )
    assert [item.target_id for item in selection.targets] == [
        "i-0000000000000000c",
        "i-0000000000000000a",
        "i-0000000000000000b",
    ]


# --- the stack's resource list, as the CLI reads it ---------------------


def _cloudformation() -> Any:
    import boto3

    from clamper.core.session import Clients

    session = boto3.Session(region_name="us-east-1")
    clients = Clients(session, default_region="us-east-1")
    client = session.client("cloudformation", region_name="us-east-1")
    clients.stub("cloudformation", client)
    return clients, client


def test_from_stack_reads_the_physical_ids() -> None:
    from botocore.stub import Stubber

    clients, client = _cloudformation()
    with Stubber(client) as stub:
        stub.add_response(
            "list_stack_resources",
            {
                "StackResourceSummaries": [
                    {
                        "LogicalResourceId": "Enforcer",
                        "PhysicalResourceId": "clamper-enforcer",
                        "ResourceType": "AWS::Lambda::Function",
                        "LastUpdatedTimestamp": "2026-11-13T00:00:00Z",
                        "ResourceStatus": "CREATE_COMPLETE",
                    }
                ]
            },
            {"StackName": "clamper"},
        )
        identity = SelfIdentity.from_stack(clients, "clamper")
    assert identity.resource_ids == frozenset({"clamper-enforcer"})
    assert identity.read_error is None


def test_a_stack_that_does_not_exist_yet_is_not_an_error() -> None:
    from botocore.stub import Stubber

    clients, client = _cloudformation()
    with Stubber(client) as stub:
        stub.add_client_error(
            "list_stack_resources",
            service_error_code="ValidationError",
            service_message="Stack with id clamper does not exist",
        )
        identity = SelfIdentity.from_stack(clients, "clamper")
    assert identity.resource_ids == frozenset()
    assert identity.read_error is None


def test_an_unreadable_stack_is_reported_not_treated_as_empty() -> None:
    from botocore.stub import Stubber

    clients, client = _cloudformation()
    with Stubber(client) as stub:
        stub.add_client_error(
            "list_stack_resources",
            service_error_code="AccessDenied",
            service_message="no",
        )
        identity = SelfIdentity.from_stack(clients, "clamper")
    assert identity.read_error is not None
    assert "AccessDenied" in identity.read_error
    # The by-name check still recognises the enforcer.
    assert identity.excludes(fn("clamper-enforcer")) is not None


# --- stages -------------------------------------------------------------

STAGED = Limit(
    id="whole-account",
    amount_usd=500,
    stages=(
        Stage(at_percent=85.0, types=("lambda-function",)),
        Stage(at_percent=95.0, tag="env", value="dev"),
    ),
)
DEV = {**MANAGED, "env": "dev"}


@pytest.mark.parametrize(
    ("reached", "expected"),
    [
        (85.0, {"resize"}),
        (95.0, {"resize", "i-0000000000000000a"}),
        (100.0, {"resize", "i-0000000000000000a", "i-0000000000000000b"}),
    ],
)
def test_stages_add_up_to_the_full_clamp(reached: float, expected: set[str]) -> None:
    candidates = [fn("resize"), ec2("i-0000000000000000a", tags=DEV), ec2("i-0000000000000000b")]
    selection = select(candidates, config(), [STAGED], IDENTITY, reached={"whole-account": reached})
    assert {item.target_id for item in selection.targets} == expected
    assert all(item.category == DROP_LATER for item in selection.dropped)
    assert len(selection.targets) + len(selection.dropped) == 3


def test_what_a_stage_leaves_running_says_when_it_goes() -> None:
    selection = select([ec2()], config(), [STAGED], IDENTITY, reached={"whole-account": 85.0})
    (dropped,) = selection.dropped
    assert "clamped at 100% of whole-account" in dropped.reason


def test_a_stage_never_opts_in_or_unprotects_anything() -> None:
    """It can bring a clamp forward and do nothing else."""
    untagged = ec2("i-0000000000000000a", tags={"env": "dev"})
    protected = ec2("i-0000000000000000b", tags={**DEV, "clamper:protect": "true"})
    selection = select(
        [untagged, protected], config(), [STAGED], IDENTITY, reached={"whole-account": 95.0}
    )
    assert selection.targets == ()
    assert selection.not_selected == 1
    assert [item.category for item in selection.dropped] == [DROP_PROTECTED]


def test_one_limit_at_a_stage_does_not_hold_back_another_past_its_clamp() -> None:
    team = Limit(id="team", amount_usd=10, scope=Scope(kind="tag", tag="team", value="ml"))
    inside = ec2("i-0000000000000000a", tags={**MANAGED, "team": "ml"})
    outside = ec2("i-0000000000000000b", tags={**MANAGED, "team": "web"})
    selection = select(
        [inside, outside],
        config(),
        [STAGED, team],
        IDENTITY,
        reached={"whole-account": 85.0, "team": 100.0},
    )
    assert [item.target_id for item in selection.targets] == ["i-0000000000000000a"]
    assert [item.category for item in selection.dropped] == [DROP_LATER]

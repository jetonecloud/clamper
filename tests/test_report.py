"""The renderers: honest counts, safe text, and a stable JSON shape."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest
from test_notify import LIMIT, line, report

from clamper.core.pause import Pause
from clamper.core.report import (
    FORMATS,
    json_out,
    markdown,
    model,
    notification,
    render,
    terminal,
)

HOSTILE = "evil\x1b[2J\x1b[31m|`<script>`|\r\nFAKE LINE\x07"


@pytest.mark.parametrize("fmt", FORMATS)
def test_every_format_renders(fmt: str) -> None:
    assert render(report(), fmt)


def test_an_unknown_format_is_refused() -> None:
    with pytest.raises(ValueError, match="html"):
        render(report(), "html")


# --- honesty ------------------------------------------------------------


def test_pending_is_never_counted_as_done() -> None:
    """The threat model's second headline risk. A crash between record and
    settle must not read as a clamp anywhere."""
    pending = report(acted=(), not_acted=(line(model.PENDING, detail="outcome unknown"),))
    assert pending.stopped_count == 0
    assert pending.exit_code == model.EXIT_ATTENTION
    text = terminal.render(pending)
    assert "NOT CLAMPED" in text
    assert "[pending]" in text
    data = json_out.to_dict(pending)
    assert data["summary"]["stopped"] == 0
    assert data["summary"]["needs_attention"] == 1


def test_a_dry_run_is_never_counted_as_stopped() -> None:
    dry = report(mode="dry-run", acted=(line(model.WOULD_CLAMP),), not_acted=())
    assert dry.stopped_count == 0
    assert json_out.to_dict(dry)["summary"]["stopped"] == 0
    assert "WOULD CLAMP (dry-run)" in terminal.render(dry)
    assert dry.release_command is None


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"acted": (), "not_acted": (), "limits": ()}, model.EXIT_OK),
        ({"not_acted": ()}, model.EXIT_BREACH),
        ({}, model.EXIT_ATTENTION),  # a failed line beats the clamp
        ({"acted": (), "not_acted": (), "errors": ("could not read",)}, model.EXIT_ATTENTION),
        ({"acted": (), "not_acted": (), "over_cap": True}, model.EXIT_BREACH),
    ],
)
def test_exit_codes(changes: dict[str, Any], code: int) -> None:
    assert report(**changes).exit_code == code


def test_lines_are_ordered_most_expensive_first() -> None:
    cheap = model.Line(
        "clamped", "ec2-instance", "EC2 instance", "i-a", "us-east-1", hourly_usd=0.1
    )
    dear = model.Line("clamped", "ec2-instance", "EC2 instance", "i-b", "us-east-1", hourly_usd=9.0)
    unknown = model.Line("clamped", "ecs-service", "ECS service", "p/a", "us-east-1")
    assert [item.target_id for item in model.ordered([unknown, cheap, dear])] == [
        "i-b",
        "i-a",
        "p/a",
    ]


# --- safe text ----------------------------------------------------------


def test_the_terminal_is_ascii_with_no_escape_sequences() -> None:
    text = terminal.render(report(not_acted=(line(model.FAILED, detail=HOSTILE),)))
    assert all(32 <= ord(char) < 127 or char == "\n" for char in text)
    assert "\x1b" not in text
    assert "\nFAKE LINE" not in text


def test_markdown_escapes_table_breaking_characters() -> None:
    text = markdown.render(report(not_acted=(line(model.FAILED, detail=HOSTILE),)))
    row = next(item for item in text.splitlines() if "evil" in item)
    # The row still has exactly its seven pipes: nothing in the detail broke out.
    assert row.count("|") - row.count("\\|") == 7
    assert "<script>" not in text
    assert "\x1b" not in text


def test_json_round_trips_hostile_text() -> None:
    data = json.loads(json_out.render(report(not_acted=(line(model.FAILED, detail=HOSTILE),))))
    assert data["not_acted"][0]["detail"] == HOSTILE


# --- the JSON contract --------------------------------------------------

TOP_LEVEL = {
    "schema_version",
    "tool",
    "tool_version",
    "kind",
    "generated_at",
    "stack_name",
    "mode",
    "dry_run",
    "actor",
    "account",
    "regions",
    "exit_code",
    "summary",
    "clamp_id",
    "release_command",
    "releases_at",
    "pause",
    "limits",
    "acted",
    "not_acted",
    "active",
    "protected",
    "unsupported",
    "errors",
    "notes",
}


def test_every_top_level_key_is_always_present() -> None:
    """null rather than absent, so a missing key and a null key are not two
    different questions."""
    empty = model.Report(kind=model.KIND_PLAN, stack_name="clamper", mode="dry-run")
    assert set(json_out.to_dict(empty)) == TOP_LEVEL
    assert set(json_out.to_dict(report())) == TOP_LEVEL


def test_the_schema_is_documented() -> None:
    """docs/json-schema.md lists every top-level key, so the doc cannot fall
    behind the code without this failing."""
    from pathlib import Path

    doc = (Path(__file__).resolve().parent.parent / "docs" / "json-schema.md").read_text(
        encoding="utf-8"
    )
    missing = [key for key in TOP_LEVEL if f"`{key}`" not in doc]
    assert missing == []
    assert f"`{json_out.SCHEMA_VERSION}`" in doc


def test_limit_lines_carry_the_decision() -> None:
    (limit,) = json_out.to_dict(report())["limits"]
    assert limit["level"] == "clamp"
    assert limit["actual_usd"] == 150.0
    assert limit["forecast_usd"] is None
    assert LIMIT.id == limit["id"]


def test_a_limit_line_says_its_period() -> None:
    (limit,) = json_out.to_dict(report())["limits"]
    assert limit["period"] == "monthly"


def test_a_monthly_limit_reads_as_before_and_others_name_their_period() -> None:
    """Existing reports do not change; a daily figure is never mistaken for
    a month's."""
    assert LIMIT.scope_label == LIMIT.scope
    daily = replace(LIMIT, period="daily")
    assert daily.scope_label == f"{LIMIT.scope}, daily"
    rendered = terminal.render(report(limits=(daily,)))
    assert f"{LIMIT.scope}, daily" in rendered
    assert f"{LIMIT.scope}, daily" in markdown.render(report(limits=(daily,)))


def test_a_daily_limit_does_not_wait_for_a_forecast() -> None:
    monthly = terminal.render(report())
    daily = terminal.render(report(limits=(replace(LIMIT, period="daily"),)))
    assert "forecast not available yet" in monthly
    assert "forecast not available yet" not in daily


# --- stages -------------------------------------------------------------

AT_STAGE = replace(
    LIMIT,
    level="stage",
    threshold_percent=85.0,
    stages=(
        model.StageLine(85.0, "sagemaker-notebook", True),
        model.StageLine(95.0, "tag env=dev", False),
    ),
)


def test_every_renderer_shows_which_stages_are_reached() -> None:
    staged = report(limits=(AT_STAGE,))
    text = terminal.render(staged)
    assert "stage 85%: sagemaker-notebook - reached" in text
    assert "stage 95%: tag env=dev\n" in text
    assert "stage 85%: sagemaker-notebook (**reached**)" in markdown.render(staged)
    (limit,) = json_out.to_dict(staged)["limits"]
    assert limit["level"] == "stage"
    assert [item["reached"] for item in limit["stages"]] == [True, False]


def test_a_stage_is_not_called_over_budget() -> None:
    staged = report(limits=(AT_STAGE,), acted=(), not_acted=())
    assert staged.exit_code == model.EXIT_BREACH
    assert "has reached a stage" in terminal.render(staged)
    subject = notification.subject(staged)
    assert "at its 85% stage, nothing left to stop" in subject
    assert "over budget" not in subject


def test_only_targets_the_cap_held_are_counted_as_held() -> None:
    """A resource waiting for a later stage is not over the cap."""
    over = report(
        acted=(),
        not_acted=(line(model.HELD), line(model.HELD, "i-b"), line(model.SKIPPED, "i-c")),
        over_cap=True,
        cap=1,
    )
    assert "2 targets held" in notification.subject(over)
    assert "Over the cap: 2 targets against" in terminal.render(over)


# --- a pause ------------------------------------------------------------


def test_every_renderer_says_enforcement_is_paused() -> None:
    pause = Pause(
        created_at="2026-11-13T15:30:00.000000+00:00",
        actor="cli:ops",
        until="2026-11-14T15:30:00+00:00",
        reason=HOSTILE,
    )
    paused = report(acted=(), not_acted=(line(model.PAUSED),), pause=pause)
    text = terminal.render(paused)
    assert "PAUSED: enforcement is paused until 2026-11-14T15:30:00+00:00, by cli:ops" in text
    assert "enforcement is paused." in text.splitlines()[-1]
    assert "**Paused.**" in markdown.render(paused)
    body = notification.body(paused)
    assert "PAUSED: " in body and "clamper resume" in body
    for rendered in (text, markdown.render(paused), body):
        assert "\x1b" not in rendered
    assert json_out.to_dict(paused)["pause"]["until"] == pause.until


def test_the_subject_says_a_paused_breach_is_not_enforced() -> None:
    """Not "nothing left to stop", which reads as though it worked."""
    pause = Pause(created_at="x", actor="a" * 80, until="2026-11-14T15:30:00+00:00")
    subject = notification.subject(
        report(acted=(), not_acted=(line(model.PAUSED),), clamp_id=None, pause=pause)
    )
    assert "NOT enforced: paused until 2026-11-14T15:30:00+00:00" in subject


# --- put back when a period ends ----------------------------------------


def ended(*not_acted: model.Line) -> model.Report:
    return report(
        limits=(replace(LIMIT, level="ok"),),
        acted=(line(model.RELEASED, detail="its budget period ended; restored state=running"),),
        not_acted=not_acted,
        clamp_id=None,
    )


def test_what_was_put_back_is_never_shown_as_clamped() -> None:
    back = ended()
    assert (back.stopped_count, back.exit_code) == (0, model.EXIT_OK)
    text = terminal.render(back)
    assert "PUT BACK - the budget period ended (1)" in text
    assert "CLAMPED (" not in text
    assert "everything here was put back" in text
    assert "### Clamped" not in markdown.render(back)
    email = notification.body(back)
    assert "PUT BACK (1)" in email and "STOPPED (" not in email
    assert "put back 1 resource: the budget period ended" in notification.subject(back)


def test_what_could_not_be_put_back_is_not_called_still_costing_money() -> None:
    """It is stopped. The reader has the opposite problem."""
    mixed = ended(line(model.CONFLICT, "i-0fedcba9876543210", "changed since the clamp"))
    text = terminal.render(mixed)
    assert "NOT PUT BACK (1)" in text and "NOT CLAMPED" not in text
    assert "Not put back (1)" in markdown.render(mixed)
    assert "NOT PUT BACK (1)" in notification.body(mixed)
    assert "NOT STOPPED" not in notification.body(mixed)
    assert "1 NOT put back" in notification.subject(mixed)

    alone = replace(mixed, acted=())
    assert "could NOT put back 1 resource" in notification.subject(alone)


def test_a_clamp_that_ends_by_itself_says_so_everywhere() -> None:
    when = "2026-12-22T00:00:00+00:00"
    automatic = report(limits=(replace(LIMIT, release="period-end"),), releases_at=when)
    for text in (
        terminal.render(automatic),
        markdown.render(automatic),
        notification.body(automatic),
    ):
        assert f"first run after {when}" in text
    assert "by itself when the period ends" in terminal.render(automatic)
    data = json_out.to_dict(automatic)
    assert (data["releases_at"], data["limits"][0]["release"]) == (when, "period-end")
    assert "first run after" not in notification.body(report())

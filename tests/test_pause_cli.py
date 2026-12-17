"""`clamper pause` and `clamper resume`, and where a pause shows up."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from support import REGION, spend_reader
from test_resource_ec2 import launch
from typer.testing import CliRunner

from clamper import cli
from clamper.core import doctor
from clamper.core.config import load
from clamper.core.pause import Pause, new_pause, state_at

runner = CliRunner()


@pytest.fixture()
def path(tmp_path: Path) -> str:
    found = tmp_path / "clamper.yml"
    found.write_text(
        f"version: 1\nmode: enforce\nregions: [{REGION}]\n"
        "limits:\n  - id: whole-account\n    amount_usd: 100\n",
        encoding="utf-8",
    )
    return str(found)


def active(ledger: Any) -> Pause | None:
    return state_at(ledger.pauses(), datetime.now(UTC)).active


def test_pause_then_clamp_then_resume(
    path: str,
    cli_aws: Any,
    stack_ledger: Any,
    moto_ec2: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole feature, through the commands somebody would type."""
    monkeypatch.setattr(cli, "read_spend", spend_reader(150.0))
    launch(moto_ec2, tags={"clamper:managed": "true"})

    paused = runner.invoke(
        cli.app, ["pause", "--for", "24h", "--reason", "month end", "--config", path]
    )
    assert paused.exit_code == 0, paused.output
    found = active(stack_ledger)
    assert found is not None
    assert (found.reason, found.actor) == ("month end", cli_aws.actor)

    held = runner.invoke(cli.app, ["clamp", "--config", path])
    assert held.exit_code == 1, held.output
    assert "[paused]" in held.stdout
    assert "clamper resume" in held.stderr
    assert stack_ledger.history() == ()

    status = runner.invoke(cli.app, ["status", "--format", "json", "--config", path])
    assert json.loads(status.stdout)["pause"]["reason"] == "month end"

    resumed = runner.invoke(cli.app, ["resume", "--config", path])
    assert resumed.exit_code == 0, resumed.output
    assert "month end" in resumed.stdout
    assert active(stack_ledger) is None

    clamped = runner.invoke(cli.app, ["clamp", "--config", path])
    assert "CLAMPED (1)" in clamped.stdout


@pytest.mark.parametrize("length", ["forever", "32d"])
def test_a_bad_duration_records_nothing(
    path: str, cli_aws: Any, stack_ledger: Any, length: str
) -> None:
    result = runner.invoke(cli.app, ["pause", "--for", length, "--config", path])
    assert result.exit_code == 2
    assert stack_ledger.pauses() == ()


def test_a_pause_needs_a_length(path: str) -> None:
    assert runner.invoke(cli.app, ["pause", "--config", path]).exit_code == 2


def test_a_pause_that_cannot_be_recorded_is_exit_2(path: str, cli_aws: Any) -> None:
    """No table: saying "paused" here would be a clamp nobody expects."""
    result = runner.invoke(cli.app, ["pause", "--for", "1h", "--config", path])
    assert result.exit_code == 2
    assert "is paused" not in result.output


def test_resume_with_nothing_paused_writes_nothing(
    path: str, cli_aws: Any, stack_ledger: Any
) -> None:
    result = runner.invoke(cli.app, ["resume", "--config", path])
    assert result.exit_code == 0
    assert "not paused" in result.stdout
    assert stack_ledger.pauses() == ()


def test_resume_clears_a_record_that_does_not_add_up(
    path: str, cli_aws: Any, stack_ledger: Any
) -> None:
    """Otherwise it would be an error in every run for ever."""
    stack_ledger.record_pause(new_pause(timedelta(days=900), actor="x"))
    status = runner.invoke(cli.app, ["status", "--config", path])
    assert status.exit_code == 2
    assert "longer than 31 days" in status.stdout

    assert "Cleared" in runner.invoke(cli.app, ["resume", "--config", path]).stdout
    assert state_at(stack_ledger.pauses(), datetime.now(UTC)).error is None


def test_the_ledger_lists_pauses_and_strips_escapes(
    path: str, cli_aws: Any, stack_ledger: Any
) -> None:
    runner.invoke(cli.app, ["pause", "--for", "2d", "--reason", "a\x1b[2Jb", "--config", path])
    runner.invoke(cli.app, ["resume", "--config", path])
    text = runner.invoke(cli.app, ["ledger", "--config", path]).stdout
    assert "\x1b" not in text
    assert text.index("resumed") < text.index("paused until")

    document = json.loads(
        runner.invoke(cli.app, ["ledger", "--format", "json", "--config", path]).stdout
    )
    assert [item["until"] is None for item in document["pauses"]] == [True, False]


def test_doctor_warns_about_a_pause(path: str, cli_aws: Any, stack_ledger: Any) -> None:
    config = load(Path(path))
    clients = cli_aws.clients
    assert doctor.pause_check(config, clients).status == doctor.PASS
    stack_ledger.record_pause(new_pause(timedelta(hours=1), actor="ops"))
    assert doctor.pause_check(config, clients).status == doctor.WARN
    stack_ledger.record_pause(new_pause(timedelta(days=900), actor="ops"))
    assert doctor.pause_check(config, clients).status == doctor.FAIL

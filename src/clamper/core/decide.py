"""ok, warn, stage, or clamp — from the spend AWS reports and nothing else.

The whole decision is a comparison, and it is kept that small on purpose.
Everything that could make it cleverer — trend lines, anomaly detection, a
"probably fine" heuristic — would also make it harder to predict, and a tool
that stops infrastructure has to be predictable above everything else. The
person who wrote `amount_usd: 500` should be able to say exactly when it
will act.

Thresholds are percentages of the limit, as in the config, so the number in
`clamper.yml` and the number in the alert AWS sends are the same number.

A **stage** is a partial clamp below the full one: spend has crossed
`stages[n].at_percent`, and only what the stages reached so far name is
clamped. `threshold_percent` says which threshold that was, and
`core/targets.py` does the rest.

`notification_type: forecasted` clamps when the **forecast** crosses the
clamp threshold, or a stage's. It is opt-in and not the default, because AWS needs about
five weeks of history before it forecasts anything, and on a newer account
a forecast-only limit would never fire. So actual spend over the threshold
always clamps whatever the type, and a forecasted limit with no forecast yet
falls back to actual and says so.

Importable inside a Lambda.
"""

from __future__ import annotations

from dataclasses import dataclass

from clamper.core.budgets import Spend
from clamper.core.config import NOTIFICATION_FORECASTED, Limit

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
#: A stage is reached and the full clamp is not.
LEVEL_STAGE = "stage"
LEVEL_CLAMP = "clamp"
#: The spend could not be read. Never treated as ok.
LEVEL_UNKNOWN = "unknown"

LEVELS = (LEVEL_OK, LEVEL_WARN, LEVEL_STAGE, LEVEL_CLAMP, LEVEL_UNKNOWN)

#: Levels at which something is clamped.
ENFORCED_LEVELS = frozenset({LEVEL_STAGE, LEVEL_CLAMP})

BASIS_ACTUAL = "actual"
BASIS_FORECASTED = "forecasted"


@dataclass(frozen=True)
class Decision:
    """One limit, decided."""

    limit: Limit
    spend: Spend
    level: str
    #: The figure the decision was made on, as a percentage of the limit.
    percent: float | None
    #: `actual` or `forecasted`: which figure crossed, so a report never
    #: says "you spent $900" when the $900 is a forecast.
    basis: str
    reason: str
    #: The highest stage or clamp threshold reached, or `None` below them all.
    threshold_percent: float | None = None

    @property
    def breached(self) -> bool:
        """Whether this limit clamps anything now: all of it, or a stage."""
        return self.level in ENFORCED_LEVELS

    @property
    def unknown(self) -> bool:
        return self.level == LEVEL_UNKNOWN


def decide(spend: Spend) -> Decision:
    limit = spend.limit
    if not spend.known or spend.actual is None:
        return Decision(
            limit=limit,
            spend=spend,
            level=LEVEL_UNKNOWN,
            percent=None,
            basis=BASIS_ACTUAL,
            reason=spend.error or "spend unknown",
        )

    # Actual first, so a threshold both figures have crossed is reported on
    # money already spent rather than on a forecast.
    figures = [(BASIS_ACTUAL, spend.actual)]
    note = ""
    if limit.notification_type == NOTIFICATION_FORECASTED:
        if spend.forecast is None:
            note = " (no forecast yet: AWS needs about five weeks of history)"
        else:
            figures.append((BASIS_FORECASTED, spend.forecast))

    # Highest threshold first: the full clamp, then the latest stage reached.
    thresholds = [
        (limit.clamp_percent, None),
        *((stage.at_percent, stage) for stage in reversed(limit.stages)),
    ]
    for threshold, stage in thresholds:
        for basis, amount in figures:
            if amount < limit.amount_at(threshold):
                continue
            passed = (
                f"clamp threshold is {threshold:g}%"
                if stage is None
                else f"stage {threshold:g}% ({stage.label}) is reached, and the full clamp "
                f"is at {limit.clamp_percent:g}%"
            )
            return Decision(
                limit=limit,
                spend=spend,
                level=LEVEL_CLAMP if stage is None else LEVEL_STAGE,
                percent=_percent(amount, limit),
                basis=basis,
                reason=f"{_figure(basis, amount, limit)}; {passed}",
                threshold_percent=threshold,
            )

    actual_percent = _percent(spend.actual, limit)
    figure = _figure(BASIS_ACTUAL, spend.actual, limit)
    if spend.actual >= limit.warn_amount:
        return Decision(
            limit=limit,
            spend=spend,
            level=LEVEL_WARN,
            percent=actual_percent,
            basis=BASIS_ACTUAL,
            reason=f"{figure}; warn threshold is {limit.warn_percent:g}%{note}",
        )
    return Decision(
        limit=limit,
        spend=spend,
        level=LEVEL_OK,
        percent=actual_percent,
        basis=BASIS_ACTUAL,
        reason=f"{figure}{note}",
    )


def _figure(basis: str, amount: float, limit: Limit) -> str:
    name = "actual" if basis == BASIS_ACTUAL else "forecast"
    return (
        f"{name} spend ${amount:,.2f} is {_percent(amount, limit):.0f}% of the "
        f"${limit.amount_usd:,.2f} limit"
    )


def _percent(amount: float, limit: Limit) -> float:
    return amount / limit.amount_usd * 100.0

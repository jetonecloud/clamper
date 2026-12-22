"""The terminal report: plain ASCII, no colour, no box-drawing.

It has to survive a CI log, a ticket, and an email from somebody pasting it
from their phone, so it is the lowest common denominator on purpose.
Ordered by cost within each section, so the expensive thing is the first
thing read.

Every free-text field goes through `ascii_only`: no ANSI pass-through, no
control characters, so a resource description cannot inject an escape
sequence into somebody's terminal.
"""

from __future__ import annotations

from clamper import __version__
from clamper.core.decide import LEVEL_STAGE
from clamper.core.report import model
from clamper.core.report.text import ascii_only, hourly, money, percent, plural, releases_by_itself

WIDTH = 100

#: Section titles for what was done, by report kind.
ACTED_TITLES = {
    model.KIND_PLAN: "WILL CLAMP if a limit is breached",
    model.KIND_RUN: "CLAMPED",
    model.KIND_STATUS: "CURRENTLY CLAMPED",
}


def put_back_title(report: model.Report) -> str:
    if report.kind == model.KIND_RELEASE:
        return "RELEASED"
    return "PUT BACK - the budget period ended"


def render(report: model.Report) -> str:
    out: list[str] = []
    out.append(
        f"clamper {report.kind}  -  stack {ascii_only(report.stack_name)}, mode {report.mode}"
        + (f", regions {', '.join(report.regions)}" if report.regions else "")
    )
    out.append(f"generated {report.generated_at} by clamper {__version__}")
    # Plan and status change nothing in any mode, so the banner would only
    # suggest that something else might have.
    if report.dry_run and report.kind in {model.KIND_RUN, model.KIND_RELEASE}:
        out.append("DRY-RUN: nothing was changed.")
    if report.pause:
        out.append(f"PAUSED: {ascii_only(report.pause.summary)}")
        out.append("    Nothing new is clamped until then. `clamper resume` ends it now.")

    if report.limits:
        out += ["", "LIMITS"]
        for limit in report.limits:
            spent = money(limit.actual_usd)
            out.append(
                f"  {limit.id:<20} {ascii_only(limit.scope_label):<24} {spent:>12} of "
                f"{money(limit.amount_usd):<12} {percent(limit.percent):>5}  {limit.level.upper()}"
            )
            if limit.forecast_usd is not None:
                out.append(f"      forecast {money(limit.forecast_usd)}")
            elif limit.level != "unknown" and limit.period != "daily":
                # A daily limit is never forecasted, so "not yet" would be
                # promising something that is not coming.
                out.append("      forecast not available yet (AWS needs ~5 weeks of history)")
            if limit.level == "unknown":
                out.append(f"      {ascii_only(limit.reason)}")
            for stage in limit.stages:
                out.append(
                    f"      stage {stage.at_percent:g}%: {ascii_only(stage.covers)}"
                    + (" - reached" if stage.reached else "")
                )
            if limit.release == "period-end":
                out.append("      releases what it stopped by itself when the period ends")
            if limit.mismatch:
                out.append(f"      note: {ascii_only(limit.mismatch)}")

    acted_title = ACTED_TITLES.get(report.kind, "ACTED")
    if report.kind == model.KIND_RUN and report.dry_run:
        acted_title = "WOULD CLAMP (dry-run)"
    out += _section(acted_title, report.stops, total=True)
    out += _section(put_back_title(report), report.put_back)
    if report.active:
        out += _section("CURRENTLY CLAMPED", report.active, total=True, clamp_ids=True)

    out += _section("NOT PUT BACK", report.not_put_back)
    out += _section("NOT CLAMPED - still costing money", report.not_stopped)
    if report.over_cap:
        out += [
            "",
            f"  Over the cap: {plural(report.held_count, 'target')} against "
            f"max_actions_per_run {report.cap}. Clamper clamps NOTHING in this case and "
            f"waits for a person.",
        ]
    out += _section("PROTECTED - never clamped", report.protected)
    out += _section("FOUND, NOT IN v1 - Clamper will not touch these", report.unsupported)

    if report.not_selected:
        out += [
            "",
            f"NOT OPTED IN: {plural(report.not_selected, 'resource')} found without the "
            f"managed tag or a selector. Clamper will never touch them.",
        ]

    if report.errors:
        out += ["", "COULD NOT CHECK - the report has a hole here"]
        out += [f"  - {ascii_only(error)}" for error in report.errors]

    if report.release_command:
        out += ["", "To undo:", f"    {report.release_command}"]
        if report.releases_at:
            out.append(f"    or wait: {releases_by_itself(report.releases_at)}")

    if report.notes:
        out += ["", "NOTES"]
        out += [f"  - {ascii_only(note)}" for note in report.notes]

    out += ["", _verdict(report)]
    return "\n".join(out) + "\n"


def _section(
    title: str,
    lines: tuple[model.Line, ...],
    *,
    total: bool = False,
    clamp_ids: bool = False,
) -> list[str]:
    if not lines:
        return []
    header = f"{title} ({len(lines)})"
    if total:
        priced = [line.hourly_usd for line in lines if line.hourly_usd is not None]
        if priced:
            unpriced = len(lines) - len(priced)
            header += f"  {hourly(sum(priced))} indicative"
            if unpriced:
                header += f", plus {unpriced} unpriced"
    out = ["", header]
    for line in lines:
        status = "" if line.status in {model.WILL_CLAMP, model.PROTECTED} else f"[{line.status}] "
        out.append(
            f"  {status}{line.title:<28} {ascii_only(line.target_id):<36} "
            f"{line.region:<14} {hourly(line.hourly_usd)}"
        )
        extra = [ascii_only(line.description)] if line.description else []
        if clamp_ids and line.clamp_id:
            extra.append(f"clamp {line.clamp_id}")
        if extra:
            out.append(f"      {'; '.join(extra)}")
        if line.detail:
            out.append(f"      {ascii_only(line.detail)}")
    return out


def _verdict(report: model.Report) -> str:
    code = report.exit_code
    if code == model.EXIT_ATTENTION:
        reasons = []
        if report.attention:
            reasons.append(f"{plural(len(report.attention), 'resource')} not done")
        if report.errors or report.unknown_limits:
            reasons.append("something could not be checked")
        sections = [
            title
            for title, shown in (
                ("NOT PUT BACK", report.not_put_back),
                ("NOT CLAMPED", report.not_stopped),
                ("COULD NOT CHECK", report.errors),
            )
            if shown
        ]
        read = f" Read {' and '.join(sections)} above." if sections else ""
        return f"Exit 2: {', and '.join(reasons)}.{read}"
    if code == model.EXIT_BREACH:
        if report.over_cap:
            return "Exit 1: over the cap; nothing was clamped."
        if report.stopped_count or report.active:
            return "Exit 1: resources are clamped."
        if report.pause:
            return "Exit 1: a limit is breached, and enforcement is paused."
        if all(limit.level == LEVEL_STAGE for limit in report.breached):
            return "Exit 1: a limit has reached a stage."
        return "Exit 1: a limit is breached."
    if report.count(model.RELEASED):
        return "Exit 0: everything here was put back."
    return "Exit 0: nothing to do."

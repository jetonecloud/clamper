# Clamper

Clamper makes an AWS budget enforceable. When spend crosses a limit you set,
it stops the resources you allowed it to stop, tells you what it did, and
puts everything back with one command.

AWS has no hard spending cap. AWS Budgets only sends an email. Clamper acts.

## Know this first

- **It works in hours, not cents.** AWS billing data updates a few times a
  day, so a clamp happens hours after a breach.
- **Money already spent stays spent.** Storage, Savings Plans, Reserved
  Instances and Marketplace charges keep billing.
- **A clamp is an outage.** It is reversible, but a stopped database drops
  its connections.
- **Reversible is not lossless.** Instance-store data and in-memory caches
  are gone after a stop.

## Why it is safe to run

1. **Opt-in.** It only touches resources tagged `clamper:managed=true` or
   named in your config. Anything tagged `clamper:protect` is never touched.
2. **Declared up front.** Every write it can make is listed in
   [`actions.yml`](src/clamper/data/actions.yml). Nothing terminates or deletes.
3. **Recorded first.** The original state is saved to a ledger before any
   change.
4. **One command to undo.** `clamper release <clamp-id>`.

It starts in `dry-run`, where it stops nothing.

## Getting started

```sh
pipx install git+https://github.com/jetonecloud/clamper@v0.1.0
clamper demo     # try it on a made-up account, no AWS needed
```

Then, in the repo you deploy from:

```sh
clamper init --email you@example.com   # writes clamper.yml, in dry-run
clamper plan                            # what would be stopped (read-only)
clamper deploy                          # the budgets, the enforcer, its ledger
clamper doctor                          # checks the setup
```

AWS emails a confirmation link. Nothing is delivered until someone clicks it.
Other install options are in [`docs/installation.md`](docs/installation.md).

## What it can stop

| Resource | Clamp |
|---|---|
| EC2 instances | stop |
| Auto Scaling groups | scale to 0 |
| ECS services | desired count to 0 |
| RDS instances and Aurora clusters | stop |
| DocumentDB and Neptune clusters | stop |
| Lambda functions | reserved concurrency to 0 |
| SageMaker notebook instances | stop |
| Redshift clusters | pause |
| EKS managed node groups | scale to 0 |

Release restores what was recorded. See [`docs/actions.md`](docs/actions.md).

A limit can be daily, monthly, quarterly or annual. A daily limit beside a
monthly one catches a runaway on the day it starts, not at the end of the
month. See [`docs/configuration.md`](docs/configuration.md#period).

What a limit stopped stays stopped until you release it. With
`release: period-end` on the limit, Clamper puts it back itself once the
budget has reset and every limit is under, so a daily limit's clamp lasts
about a day. See [`docs/configuration.md`](docs/configuration.md#release).

It does not have to stop everything at once. A limit can have stages, for
example notebooks at 85%, anything tagged `env=dev` at 95%, and the rest at
100%. See [`docs/configuration.md`](docs/configuration.md#stages).

## Commands

```sh
clamper status                          # limits, and what is stopped now
clamper ledger                          # every clamp run
clamper simulate --assume-breach        # a dry run of a real breach
clamper simulate --at 85                # what would stop at 85% of the limit
clamper release 20261113t153000z-a1b2c3 # put back what that run stopped
clamper pause --for 24h                 # stop nothing for a day
clamper resume                          # end a pause early
```

Releasing does not change the spend. If the limit is still breached, the next
run stops the same resources again, within six hours by default. To keep them
running, add `--pause-for 24h` to the release. A pause always ends by itself.
See [`docs/configuration.md`](docs/configuration.md#pausing-enforcement).

Exit codes: `0` nothing to do, `1` a limit is breached or something is
clamped, `2` something could not be checked or done.

## Docs

- [`docs/design.md`](docs/design.md): how it works, and what it costs to run (usually nothing)
- [`docs/configuration.md`](docs/configuration.md)
- [`docs/threat-model.md`](docs/threat-model.md)
- [`iam/README.md`](iam/README.md): the permissions it needs

## More

[CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) ·
[Releases](https://github.com/jetonecloud/clamper/releases) ·
Apache-2.0, see [LICENSE](LICENSE).

Maintained by [Jet1](https://jetonecloud.com), a managed DevOps team.
[Book a 20-minute call](https://jetonecloud.com/book).

# Configuration

`clamper.yml` decides what Clamper may stop and when. That makes it the most
consequential input to the tool, so it is validated strictly and this page
describes every key.

`clamper init` writes a starting file with every default spelled out and a
comment on each. [`examples/clamper.yml`](../examples/clamper.yml) is a
fuller example. `clamper validate` checks a file without touching AWS.

## Where it is read from

The CLI uses `--config PATH`, or the nearest `clamper.yml` (or
`clamper.yaml`) in the current directory or any parent. There is no implied
configuration: with no file, every command that needs one exits 2 and tells
you to run `clamper init`.

The enforcer Lambda reads the copy `clamper deploy` packed into its zip. **A
change to `clamper.yml` does nothing until you run `clamper deploy` again**,
which builds a new zip and updates the stack. That is deliberate: changing
what can be stopped needs the rights to update the stack, not just the
rights to edit a file.

## Strictness

- **An unknown key is an error, not a warning.** `protect_tags:` instead of
  `protect_tag:` would otherwise mean a resource somebody believed was
  protected being stopped. The error names the closest valid key.
- **`version` is required** and must be `1`.
- **No key names a boto3 method, an IAM action or an ARN.** Resource types
  are referenced by the action ids in
  [`actions.yml`](../src/clamper/data/actions.yml), and an unknown id is an
  error. A config file cannot name something for Clamper to call.

## Top level

| Key | Default | Meaning |
|---|---|---|
| `version` | required | Schema version. Must be `1`. |
| `mode` | `dry-run` | `dry-run`: the enforcer decides, records and notifies, and stops nothing. `enforce`: it stops what the plan says. |
| `stack_name` | `clamper` | The CloudFormation stack. Budgets (`<stack>-<limit id>`), the ledger table (`<stack>-ledger`), the function (`<stack>-enforcer`) and both topics are named from it. Letters, digits and hyphens, starting with a letter. |
| `regions` | your default region | Regions to look for resources in. Budgets are account-wide; resources are not. |
| `limits` | required | One or more limits. See below. |
| `targets` | see below | What may be stopped. |
| `safety` | see below | Limits on Clamper itself. |
| `notifications` | none | Where a clamp is announced. |

Start in `dry-run`. Move to `enforce` after you have read a `clamper plan`
and received at least one dry-run notification, so you know both that the
list is right and that the email arrives. `clamper release` ignores `mode`:
a clamp made in `enforce` can always be released, whatever the file says
now.

## `limits`

```yaml
limits:
  - id: whole-account
    amount_usd: 2000
    warn_percent: 80
    clamp_percent: 100

  - id: team-ml
    amount_usd: 600
    scope:
      kind: tag
      tag: team
      value: ml
```

| Key | Default | Meaning |
|---|---|---|
| `id` | required | Lowercase letters, digits and hyphens. Unique. Becomes part of the budget's name. |
| `amount_usd` | required | The limit in US dollars, per `period`. |
| `period` | `monthly` | `daily`, `monthly`, `quarterly` or `annually`. See [below](#period). |
| `warn_percent` | `80` | A warning notification at this percentage of the amount. |
| `clamp_percent` | `100` | Clamp at this percentage. Above 100 is allowed — "clamp at 120%" is a real policy — up to 1000. Must not be below `warn_percent`. |
| `release` | `manual` | `manual` or `period-end`: who puts back what this limit stopped. See [below](#release). |
| `notification_type` | `actual` | `actual` or `forecasted`. See below. |
| `stages` | none | Earlier clamps of part of what is opted in. See [below](#stages). |
| `scope` | whole account | `kind: account`, or `kind: tag` with `tag` and `value`. |

Thresholds are percentages because Budgets notifications take percentages, so
the number in your config and the number in the alert AWS sends are the same
number.

**Each limit becomes an AWS budget**, and AWS replaces a budget (resetting
its history) when its notifications change. Changing a threshold is
therefore a replacement, not an edit.

**`forecasted` is not the default for a reason.** AWS needs about five weeks
of history before it produces a forecast, and a forecast-triggered limit on
a new account never fires — with nothing to tell you so. The scheduled
reconcile reads actual spend either way.

### `period`

What `amount_usd` is per, and when the spend goes back to zero. Periods are
calendar periods in UTC, as AWS Budgets defines them: a day starts at
midnight, a quarter on the first of January, April, July or October.

```yaml
limits:
  - id: whole-account
    amount_usd: 3000            # monthly, the default
  - id: burn-rate
    amount_usd: 200
    period: daily
  - id: research-grant
    amount_usd: 40000
    period: annually
    scope: {kind: tag, tag: project, value: grant-7}
```

**A daily limit catches a runaway on the day.** Against a $3,000 monthly
limit, a mistake costing $400 a day runs for a week before anything stops it.
A $200 daily limit beside it stops it on the first day, within the hours
Budgets takes to see the spend.

- **It is hours behind, like every limit.** Budgets refreshes up to three
  times a day, so a day's figure is incomplete until well into the next day,
  by which time the day has reset. A daily limit catches sustained spending,
  not a spike that is over in an hour.
- **It needs `safety.reconcile_hours` of 8 or less**, so that each day is
  checked more than once. A config with a daily limit and a slower reconcile
  is refused.
- **It cannot be `forecasted`.** A forecast of one day is a guess about
  hours not yet billed. A daily limit clamps on actual spend.
- **A clamp outlasts the day** unless the limit says
  [`release: period-end`](#release). By default what a daily limit stopped
  stays stopped after midnight, until somebody releases it. `clamper release`
  says when the day resets and suggests a pause of exactly that long.

Quarterly and annual limits suit a fixed allocation, such as a grant or a
quarter's budget for a team. All four can have stages and either scope.

**Changing a period needs a deploy.** Until `clamper deploy` updates the
budget, AWS keeps counting the old period, and the spend it reports cannot
be compared with the new amount. `clamper status`, `plan`, `clamp` and
`doctor` report the limit as unknown, and exit 2, rather than compare a
month's spend with a day's limit.

**A tag scope needs an activated cost allocation tag.** The budget filters
on `user:<tag>$<value>`, which only works once the tag is activated in the
Billing console under *Cost allocation tags*, and AWS applies activation only
to usage recorded afterwards. Before that, a tag-scoped budget reads $0.00
forever, which looks exactly like nothing being wrong. `clamper doctor` fails
until the tag is active.

A tag scope also narrows what that limit clamps: when only `team-ml` is
breached, only resources carrying `team=ml` are candidates.

### `release`

Who puts back what this limit stopped. `manual`, the default, is a person
running `clamper release`. With `period-end` the enforcer does it once the
budget period the clamp was made in is over.

```yaml
limits:
  - id: burn-rate
    amount_usd: 200
    period: daily
    release: period-end
```

Here, what stops on Tuesday comes back early on Wednesday, with no one awake.
It is the same release a person would run: the state the ledger recorded, and
nothing changed by hand since is overwritten.

**It is not at midnight.** It happens at the first scheduled run after the
period ends, so up to `safety.reconcile_hours` later, and only when:

- every limit that caused the clamp has `release: period-end` in the
  deployed config, and its period is over. A clamp caused by a daily and a
  monthly limit together waits for the month;
- **every limit is under its thresholds**, stages included, and could be
  read. Budgets can report yesterday's spend for hours after midnight, and
  while it does nothing is started. A different limit still over holds it too,
  even one with a scope of its own;
- no other clamp still holds the same resource;
- the clamp is at least an hour old, so nothing is started while it is still
  stopping;
- `mode` is `enforce`. In dry-run the enforcer changes nothing, in either
  direction.

A [pause](#pausing-enforcement) does not prevent it: a pause stops nothing
new, and this stops nothing.

**You are told.** The clamp notification says from when it will be undone,
`clamper status` says so for every active clamp, and a second notification
says what was put back. A resource somebody changed since the clamp is left
alone and reported once. A start that AWS refuses is tried again at the next
run.

Think about whether you want it before setting it:

- **The cause may still be there.** A runaway job comes back with the
  instance it runs on, spends another day's limit, and is stopped again. That
  caps it at about the limit per day, and nobody has to act for it to
  continue. Leave it `manual` where a breach should make somebody look.
- **It suits things that can come and go**, like development machines and
  batch capacity, better than a database, which takes minutes to hours to
  start.

### `stages`

Without stages a limit is all or nothing: everything opted in stops at
`clamp_percent`. A stage stops part of it earlier, which may be enough to
keep the rest running.

```yaml
limits:
  - id: whole-account
    amount_usd: 2000
    warn_percent: 75
    clamp_percent: 100
    stages:
      - at_percent: 85
        types: [sagemaker-notebook]
      - at_percent: 95
        tag: env
        value: dev
```

At 85% the notebooks stop. At 95% everything tagged `env=dev` stops too. At
100% the rest does.

| Key | Meaning |
|---|---|
| `at_percent` | Required. At or above `warn_percent`, below `clamp_percent`, and above the stage before it. |
| `types` | Action ids this stage stops. Each has to be enabled in `targets.types`. |
| `tag`, `value` | Stop resources carrying this tag and value. Quote a value like `"true"`. |

A stage needs `types`, a tag, or both. With both, a resource has to match
both. Three stages at most, because AWS allows five alerts on a budget and
the warning and the clamp take two.

- **A stage only brings a clamp forward.** It never opts a resource in. What
  it names still needs the managed tag or a selector, and `clamper:protect`
  still wins.
- **The tag is read from the resource**, so unlike a tag `scope` it does not
  need activating as a cost allocation tag.
- **Each stage is its own clamp run**, with its own id. Release one with
  `clamper release <clamp-id>`, or all of them with `clamper release --all`.
- **On a `forecasted` limit**, a stage is reached on the forecast too.
- Adding or changing a stage replaces the AWS budget, like any threshold.

`clamper plan` marks what a stage stops early, and
`clamper simulate --at 85` shows that stage on its own.

## `targets`

```yaml
targets:
  managed_tag: clamper:managed
  managed_tag_value: "true"
  protect_tag: clamper:protect
  types: [ec2-instance, autoscaling-group, ecs-service, rds-instance,
          aurora-cluster, documentdb-cluster, neptune-cluster,
          lambda-function, sagemaker-notebook, redshift-cluster,
          eks-nodegroup]
  selectors:
    - type: ec2-instance
      ids: [i-0123456789abcdef0]
```

| Key | Default | Meaning |
|---|---|---|
| `managed_tag` | `clamper:managed` | A resource carrying this tag with `managed_tag_value` is a candidate. |
| `managed_tag_value` | `"true"` | Quote it: YAML reads a bare `true` as a boolean. |
| `protect_tag` | `clamper:protect` | A resource carrying this tag, **with any value**, is never stopped. Nothing in this file overrides it, and neither does `--force` or `--yes`. |
| `types` | all eleven | Which action ids may be used. Remove a line to turn a type off. An empty list is an error. |
| `selectors` | none | Opt in by explicit id, per type, without a tag. |
| `include_untagged` | `false` | See below. |
| `untagged_acknowledgement` | none | See below. |

The action ids, with what each does, are in [`actions.md`](actions.md). The
order in which a resource is checked — scope, type, selection, protect,
self-exclusion, clampable now, the cap — is in
[`design.md`](design.md#targets).

### Tags or selectors?

A tag is opt-in that **anyone who can tag the resource can grant**. If
`ec2:CreateTags` is widely held in your account, that is a lot of people
who can make an instance clampable — or remove `clamper:protect` from one.
A selector is opt-in that only somebody who can change `clamper.yml` and
redeploy can grant. In an account where that difference matters, use
selectors and restrict who can tag.

`clamper plan` lists every protected resource on every run, so one that
stopped being protected shows up in the next plan. A scheduled plan in CI
([`examples/workflows/clamper-plan.yml`](../examples/workflows/clamper-plan.yml))
is a cheap way to notice.

### `include_untagged`

Setting it to `true` makes every resource of an enabled type a candidate,
tagged or not, except those carrying the protect tag. It requires a second
key alongside it, with this exact text:

```yaml
targets:
  include_untagged: true
  untagged_acknowledgement: "I understand this can stop resources nobody tagged"
```

That is deliberately annoying. The difference between "stop what I labelled"
and "stop everything you can find" is the difference between a tool and an
incident, and it should be visible to a reviewer in a diff.

## `safety`

| Key | Default | Meaning |
|---|---|---|
| `max_actions_per_run` | `50` | Above this many targets in one run, Clamper clamps **nothing** and notifies. Not the first fifty: nothing. |
| `reconcile_hours` | `6` | How often the scheduled reconcile runs. 1 to 24. |

The cap stops rather than truncates because a run far bigger than an account
normally has is more likely a stray tag or a mistake than a real need, and
stopping an arbitrary fifty of them would leave a system half-off in a way
nobody designed. If the list is right, a person runs `clamper clamp --yes`;
the scheduled enforcer is always bound by the cap.

Budgets data refreshes up to three times a day, so a six-hour reconcile is
already twice as often as the numbers move. The schedule is the primary
guarantee rather than a fallback: AWS sends an actual-spend alert once per
budget per period, so without it one missed delivery would mean no clamp
until next month.

## Pausing enforcement

A pause is not a key in this file. It is a command, because the moment you
need one is the wrong moment for a deploy.

```sh
clamper release --all --pause-for 24h              # put it back, and keep it up
clamper pause --for 3d --reason "month-end batch"  # stop nothing for three days
clamper resume                                     # enforce again now
```

Releasing does not lower the spend. While a limit is still breached, the next
run finds the same breach and stops the same resources again. `clamper
release` says so when it applies. A pause prevents it without raising the
limit or tagging anything.

- **Nothing is stopped during a pause**, under any limit, in a scheduled run
  or by `clamper clamp`. That includes a database AWS restarted after seven
  days. Spending is not limited in the meantime.
- **It releases nothing by itself.** What is already stopped stays stopped,
  apart from what a limit with `release: period-end` puts back.
- **It always ends.** Durations are `90m`, `24h` or `3d`, up to 31 days. The
  first run after it enforces every limit as usual. A new pause replaces the
  one before it.
- **It is visible.** `status`, `clamp`, `release` and `ledger` show who paused
  it, until when and why, and `doctor` warns. If a Budgets alert arrives
  during a pause, the notification says the limit is not being enforced.
  Pausing itself sends no notification.
- **It needs the operator policy**, like `release`.

`clamper simulate` ignores a pause: it shows what a run would stop without
one.

## `notifications`

| Key | Meaning |
|---|---|
| `email` | One address, subscribed to the notifications topic by `clamper deploy`. More can be subscribed to the topic by hand afterwards. |
| `slack_webhook_parameter` | The **name** of an SSM `SecureString` parameter holding a Slack incoming-webhook URL, e.g. `/clamper/slack-webhook`. |

AWS sends a confirmation email to the address. **Nothing is delivered until
somebody clicks the link in it**, and `clamper doctor` reports an unconfirmed
subscription as a failure.

The Slack webhook URL itself never goes in this file, the template or the
ledger: a webhook URL is a credential, and CloudFormation parameters are
readable by anyone with `cloudformation:DescribeStacks`. Create the
parameter yourself:

```sh
aws ssm put-parameter --name /clamper/slack-webhook --type SecureString \
  --value 'https://hooks.slack.com/services/...'
```

The enforcer's role is granted `ssm:GetParameter` on that one parameter.

A notification says five things, in this order: what crossed, which limit,
what was stopped, what was **not** stopped and why, and the exact
`clamper release` command to undo it. When one is sent is described in
[`design.md`](design.md#notifications).

## Validation errors you might see

| Error | What to do |
|---|---|
| `unknown key at targets: protect_tags` ... `did you mean protect_tag?` | Fix the spelling. Unknown keys are never ignored. |
| `` `targets.types` names ['ec2'] `` | Use the action ids: `ec2-instance`, not `ec2`. See [`actions.md`](actions.md). |
| `` `include_untagged: true` also needs untagged_acknowledgement `` | Both keys, with the exact sentence. |
| `` `warn_percent` (90) is above `clamp_percent` (80) `` | The warning has to come first. |
| `` `limits[0].stages[0].at_percent` (70) is below `warn_percent` (80) `` | Lower `warn_percent`, or raise the stage. |
| `` `limits[0].release` must be one of manual, period-end `` | There is no `true` or `auto`. `period-end` says when. |
| `` `safety.reconcile_hours` is 48 `` | 24 at most. A breach should not sit unenforced for days. |
| `` `notifications.email` ... is not a single email address `` | One address. Subscribe more to the topic after deploying. |

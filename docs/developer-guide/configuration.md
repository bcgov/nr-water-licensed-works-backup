---
title: Configuration and secrets
parent: Developer Guide
nav_order: 2
---

# Configuration and secrets

## `config.yml` is the single source of settings

There are no magic numbers in the code. Every schedule, retention count,
threshold, and routing rule lives in `config.yml`, read once at the start
of a run and passed explicitly to the functions that need it.

| Section | Controls |
|---|---|
| `timezone` | The local timezone used for dates in file names and for schedules. |
| `agol` | The ArcGIS Online address. |
| `layers` | Item IDs and layer indexes for the lines and points services. |
| `storage` | The bucket and this project's prefix within it. |
| `backup` | Export timeouts and artifact validation. |
| `retention` | How many rotating, monthly, and yearly copies are kept. |
| `promotion` | Which check outcomes make a backup eligible to become a monthly copy. |
| `schedule` | The days and grace periods the notification job uses to judge a run overdue. |
| `checks` | The spatial grid definition and other check mechanics. |
| `thresholds` | Per-layer values that decide `PASS` / `WARN` / `DATA_FAIL`. |
| `suppressions` | Temporarily switch off one rule for a planned, approved change. |
| `notifications` | Routing: which outcome reaches which role. |
| `logging` | Log verbosity. |

**A value's reasoning lives in the comment beside it.** Read the comment
before changing a number, since it usually explains what the value was set
*from*. When you change a value, update the comment too. The alert
thresholds have been in use since August 2026; if one alerts too often on
normal editing, or misses a real problem, adjust it using the history in
the metrics files.

Changes to `config.yml` reach the notification job automatically when they
are pushed to `main` (see
[How it runs]({{ site.baseurl }}{% link developer-guide/how-it-runs.md %})).

**Suppressions** switch off one rule on one layer between two dates, for a
planned and approved change (for example a bulk deletion that would
otherwise raise a `DATA_FAIL`). The comment above `suppressions` in
`config.yml` lists the valid rule names. After adding one, run `pytest`:
`test_the_suppressions_in_config_yml_are_correct_and_current` checks that
the rule and layer names are spelled correctly, both dates are present and
in order, and a reason is given. A misspelled name would otherwise never
match, and the alert would be sent anyway. The same test starts failing the
day after a suppression's end date, as a reminder to remove it.

The spatial grid definition (`checks.spatial_grid`) is the one setting that
is explicitly **not** a threshold to tune: changing it invalidates every
previously stored measurement, because grid cells are only comparable
against cells of the same size in the same place.

## Secrets never live in `config.yml`

This is a public repository, so credentials come from environment
variables only, in one of three independent places:

- **GitHub Actions repository secrets**, for the backup and check jobs.
- **The Jenkins credential store**, for the notification job.
- **A developer's own machine**, to run anything by hand.

These three sets are not the same, and nothing propagates between them.
The full list of variables, and which of the three each one belongs to, is
in
[README.md](https://github.com/bcgov/nr-water-licensed-works-backup/blob/main/README.md#environment-variables) —
this page won't repeat it, since a second copy is a copy that can drift
out of date.

Two things worth knowing that aren't obvious from the table alone:

- **Recipient addresses are environment variables too**, one per
  notification role. `config.yml`'s `notifications.roles` maps a role name
  (for example, the data owner) to the name of the variable holding that
  address — never the address itself — so the routing logic is reviewable
  in a public repository without publishing anyone's inbox.
- **The restore tool authenticates separately from everything else**, with
  its own `AGO_USERNAME_RESTORE` / `AGO_PASSWORD_RESTORE` credentials
  rather than the pipeline's own. Nothing that runs on a schedule reads
  those two variables, and nothing the restore tool reads is available to
  the scheduled pipeline.

## Changing who receives alerts

There are two separate settings:

- **Who a role is** — the email addresses — is set in the Jenkins
  credential store, in the project folder's credentials:

  | Role | Jenkins credential (kind: Secret text) |
  |---|---|
  | `data_owner` | `wlw-alert-data-owner` |
  | `shared_inbox` | `wlw-alert-shared-inbox` |
  | `developer` | `wlw-alert-developer` |

  Update the credential's secret value. Several addresses can be given,
  separated by commas. The next hourly run uses the new value; no code
  change, commit or restart is needed. The `developer` address also
  receives Jenkins' own email if the notification job itself fails.

- **Which alerts a role receives** is the `notifications.routing` table in
  `config.yml`. Change it there and push to `main`.

To check the routing without sending anything, run the Jenkins job with
**Build with Parameters** and tick `DRY_RUN`. Addresses show as `****` in the
build log (Jenkins hides credential values), but the `roles` line shows
which roles each message would go to.

The notification job remembers what it has already sent, and only emails
when something changes. So after changing an address, the new recipient
starts receiving messages from the next change onwards (or the next Monday
summary) — not a copy of problems that were already reported.

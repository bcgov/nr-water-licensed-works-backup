---
title: Operating the pipeline
parent: Developer Guide
nav_order: 3
---

# Operating the pipeline

## Reading a metrics file

Written by every check run that manages to collect its measurements (all
runs except a `SYSTEM_FAIL`) to `metrics/<date>.json`: one file per day,
with a section for each layer. It holds the full set of measurements,
whatever the result was. The top of the file also records the status, the
rules that failed, any validity findings, and which earlier files it was
compared against.

| Field (per layer) | What it holds |
|---|---|
| `feature_count` | Live count, from the service — never the cached estimate. |
| `extent` | The bounding box, from a live query. |
| `spatial_bins`, `features_inside_grid`, `features_outside_grid`, `objectids_outside_grid` | Counts per 50 km grid cell (cells with no features are left out), how many features are inside and outside the grid rectangle, and the OBJECTIDs of those outside. |
| `total_length` | Lines only — total length in metres. |
| `schema_fingerprint` | Field names and types, coded-value domains, and subtypes. |
| `missing_counts`, `missing_rates_percent` | How many features have no value (NULL or empty) in `TWRK_TAG` and `FEATURE_CODE`. |
| `value_counts`, `values_outside_domain` | Every works-type code in use with its count, and which codes aren't in the domain. |
| `absent_fields` | Fields named in `config.yml` that the layer no longer has. |
| `features_with_null_geometry`, `objectids_with_null_geometry` | Count and OBJECTIDs of features with no shape. |
| `works_ids` | The `TWRK_TAG` of each OBJECTID named above, keyed by OBJECTID as text; `null` where blank. Shown beside the OBJECTID in the finding. Empty when nothing is named or the lookup failed. Missing from files before 2026-11-23. |
| `query_retries` | How many queries had to be retried. A rising number is an early sign the service is becoming unreliable. |

Metrics files from before 2026-09-08 use `null_counts` and
`null_rates_percent` instead of the `missing_*` fields. Those counted NULL
only, not empty strings, so the numbers are not comparable across that
date.

## Reading a status object

Written by every run — backup or check, pass or fail — to
`status/<run_id>.json`. This is what the notification job reads; it never
opens a metrics file itself.

| Field | What it holds |
|---|---|
| `run_id` | Also the object's key. Starts with `backup-` or `checks-`. Monthly promotion relies on this to tell a check result apart from a backup result, so never change the prefixes. |
| `status` | One of `PASS`, `BASELINE`, `WARN`, `DATA_FAIL`, `SYSTEM_FAIL` — the complete set. |
| `summary` | Written for a non-technical reader. This becomes the email body. |
| `details` | The specifics behind the summary, including any validity finding. |
| `rules` | Names only, of whichever checks broke — added so the notification job can tell two different failures apart without parsing prose. |
| `code_version` | The commit (or `<commit>-dirty` for an uncommitted change) that produced this run, so a data change can be told apart from a code change. |
| `workflow_run_url` | Link back to the Actions run. `null` outside Actions. |

## `SYSTEM_FAIL` versus `DATA_FAIL`

These are kept deliberately distinct. An authentication failure or a
storage timeout is an operational problem, not a data anomaly — it should
alert just as loudly, but it must never be treated as a verdict about the
data. Only `DATA_FAIL` means the data itself looks wrong.

This distinction also matters for a possible future step, "Phase 2": the
nightly staging script calling `checks.run_checks()` directly and holding
back its push on a bad day. That script should stop the push on
`DATA_FAIL` only. A `SYSTEM_FAIL` is a technical problem, and should never
hold up the nightly push for a reason that has nothing to do with the data.
`run_checks()` is written so it can be called that way: it writes no status
object and assumes nothing about GitHub Actions.

## A third kind of failure: nothing happened at all

A workflow that stops running produces no status object, so nothing above
applies — there's no `status` to read. The notification job watches for
this separately, by checking whether an expected slot has passed with
nothing written, and alerts only the maintainer:

![Example stale-job notice, showing the job, when it was due, and that no result was written]({{ site.baseurl }}/assets/img/alert-stale-job.png)

*This one never reaches the data owner — it's about the pipeline, not the
data.*

## Running things by hand

- **`preflight.py`** — read-only, and writes nothing to ArcGIS Online. It
  checks that required environment variables are present, that
  authentication works, that the layer facts this project depends on still
  hold, and that object storage round-trips. Run this first when
  diagnosing a `SYSTEM_FAIL`, or after a credential rotation. Run it on
  your own machine rather than in a workflow, since error details are more
  revealing there.
- **Re-running a scheduled job** — in GitHub, open **Actions**, choose the
  **Backup** or **Checks** workflow, and click **Run workflow**. This is the
  safest way to re-run after a `SYSTEM_FAIL` has been fixed, because it
  uses the same secrets and environment as the scheduled run.
- **Switching a workflow back on** — `gh workflow list --all` shows each
  workflow's state, and `disabled_inactivity` means GitHub switched it off
  (see [How it runs]({{ site.baseurl }}{% link developer-guide/how-it-runs.md %})).
  `gh workflow enable checks.yml` (or `backup.yml`) switches it back on, as
  does **Enable workflow** on the workflow's page under **Actions**.
- **`run_checks.py --config path/to/config.yml`** and
  **`run_backup.py --config ...`** — run a job from your own machine,
  optionally against a different configuration (for example test copies of
  the layers). A test configuration **must** use its own `storage.prefix`,
  or its results will be mixed into the production history.
- **The notification job, without sending** — in Jenkins, **Build with
  Parameters** and tick `DRY_RUN`. It prints every message it would send
  and records nothing. From a machine that can reach object storage,
  `python jenkins/notify.py --dry-run --html-out preview/` does the same and
  also saves each email as an HTML file to open in a browser.
- **The test suite** — `pytest`. Check rules are tested as known-answer
  tests (a given metrics dict and threshold must produce a given status),
  not with mocking frameworks. Run it before pushing any change.

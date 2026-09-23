"""The status object every run writes, and small helpers both jobs share.

Every backup or check run writes one status object when it finishes, pass
or fail, to status/<job>-<timestamp>.json. The Jenkins notification job
reads these every hour, looks up who should be told in config.yml, and
sends the email. Nothing here judges a result; it only records it.

The `summary` field becomes the body of that email and is read by people who
do not work on the pipeline. BackupResult and CheckResult already write it in
plain language, so it is copied through unchanged.

This module also holds the small helpers that backup.py and checks.py both
need. They live here because checks.py must not import backup.py: backup.py
needs pyogrio (GDAL) to read a File Geodatabase, and checks.py should be able
to run without it.

That only works while this file imports nothing except storage.py and the
standard library. tests/test_status.py checks this.

Needs the object storage credentials, and reads the status prefix from
config.yml. The callers decide when to write: run_backup.py and run_checks.py
each write one. run_checks() itself does not, so other scripts can call it
without writing a status object.
"""

import datetime
import json
import os
import subprocess
from zoneinfo import ZoneInfo

import storage

# The two job names. Other code depends on these exact values.
#
# backup.py only reads status objects whose names start with 'checks-'. It
# uses them to decide monthly promotion and whether to pause pruning.
#
# - A backup run's status must never be named checks-*. Its PASS only means
#   the export worked, not that the data is good, and read as a check result
#   it could let a bad backup be promoted to the monthly tier.
# - A check run's status must not be misspelled (for example 'check-'), or
#   backup.py would never find it and nothing would ever be promoted.
#
# Neither mistake would raise an error on its own, so run_id refuses any job
# name not listed here.
BACKUP_JOB = "backup"
CHECKS_JOB = "checks"
JOBS = (BACKUP_JOB, CHECKS_JOB)


# ---------------------------------------------------------------------------
# Shared with backup.py and checks.py
#
# Standard library only, so both jobs can import them from here without
# importing each other.
# ---------------------------------------------------------------------------


def safe_reason(exc):
    """What to say about a failure in a log or an alert.

    The errors this project raises on purpose (ValueError, TimeoutError,
    RuntimeError) are written for a maintainer and are safe to show. Any
    other error is reported by its type only. This repository is public and
    its workflow logs can be read by anyone. GitHub hides a secret only when
    it appears exactly as stored, so a token inside a URL in an arcgis or
    botocore error message could leak. To see the full detail, run
    preflight.py on your own machine, where the output is private.
    """
    if isinstance(exc, (ValueError, TimeoutError, RuntimeError)):
        return str(exc)
    return f"{type(exc).__name__} - run preflight.py on a private machine for detail"


def resolve_code_version():
    """Which code produced this run, for the manifest, the metrics file and
    the status object.

    This lets a later reader tell "the data changed" apart from "the code
    changed". GitHub Actions sets GITHUB_SHA to the commit being run. A run
    from someone's machine asks git instead.

    If the working copy has uncommitted edits, '-dirty' is added. The commit
    alone would not describe the code that actually ran, so results from
    such a run should not be trusted as a baseline and can be excluded.
    """
    actions_sha = os.getenv("GITHUB_SHA")
    if actions_sha:
        return actions_sha[:7]

    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        uncommitted = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        # Not a git checkout, or git is not installed. Record it as unknown
        # rather than failing the run.
        return "unknown"

    return f"{head}-dirty" if uncommitted else head


def utc_now():
    """Everything is stored and compared in UTC."""
    return datetime.datetime.now(datetime.timezone.utc)


def utc_stamp(moment):
    """ISO 8601 with a trailing Z - the form used in every key and record.

    backup.parse_status_key and jenkins/notify.py read status keys back using
    this same format. If you change it, change them too.
    """
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def local_date_stamp(config):
    """Today's date in the configured timezone, e.g. '2026-08-14'.

    Local time rather than UTC, because this date names the backup folder and
    the day's metrics file, and decides which month a backup is promoted
    into. A run at 19:00 on a Vancouver Friday is already Saturday in UTC,
    which would file it under the wrong day (and on the last day of a month,
    the wrong month).

    Both jobs use this function, because promotion matches a backup with
    that day's check by date.
    """
    return datetime.datetime.now(ZoneInfo(config["timezone"])).strftime("%Y-%m-%d")


def schema_fingerprint(layer_properties):
    """A comparable summary of one layer's schema.

    Field names and types, coded-value domains, and subtypes. Written to the
    backup manifest by backup.py and to the metrics file by checks.py, and
    compared by the check job's schema rule. Both use this one function, so
    the two fingerprints are always built the same way.

    Everything is sorted, so the service returning the same schema in a
    different order is not reported as a change.

    Always per layer: points has no DISPLAY_COLOUR field, and although both
    domains are named LWL_FCODES they hold different codes.

    restore/restore_layer.py has its own copy of this function;
    tests/test_restore.py checks that the two give the same result.
    """
    fields = [
        {"name": field["name"], "type": field["type"]}
        for field in sorted(layer_properties.get("fields", []), key=lambda f: f["name"])
    ]

    domains = {}
    for field in layer_properties.get("fields", []):
        domain = field.get("domain")
        if domain and domain.get("type") == "codedValue":
            domains[field["name"]] = {
                "name": domain.get("name"),
                "coded_values": sorted(
                    str(value["code"]) for value in domain.get("codedValues", [])
                ),
            }

    subtypes = sorted(
        f"{entry.get('id')}:{entry.get('name')}"
        for entry in layer_properties.get("types", [])
    )

    return {"fields": fields, "domains": domains, "subtypes": subtypes}


# ---------------------------------------------------------------------------
# The status object
# ---------------------------------------------------------------------------


def run_id(job, moment):
    """The identifier for one run: 'checks-2026-08-14T23:05:00Z'.

    Also the name of the object it is written to, so the identifier inside the
    file and the key it lives at cannot drift apart. See status_key.
    """
    if job not in JOBS:
        raise ValueError(
            f"'{job}' is not a job name. It must be one of {', '.join(JOBS)}. "
            f"backup.py pairs a rotating set with its check by matching the "
            f"'{CHECKS_JOB}-' prefix on a status key, so a job named anything "
            f"else is either invisible to promotion or mistaken for a check."
        )
    return f"{job}-{utc_stamp(moment)}"


def status_key(config, job, moment):
    """The key one status object is written to: status/<run_id>.json.

    The timestamp in the name is UTC. backup.check_status_on converts it back
    to local time to match a check with a backup, rather than comparing the
    text of the key: a check at 16:05 in Vancouver is stamped 23:05Z the same
    day, but one at 19:00 is stamped 02:00Z the next day.
    """
    return f"{config['storage']['paths']['status']}{run_id(job, moment)}.json"


def workflow_run_url():
    """A link to the Actions run that produced this status, or None.

    GitHub Actions sets all three of these variables, and the notification
    job puts the link in the email so a developer can go straight to the log.

    A run started outside Actions sets none of them, so this returns None
    rather than a broken link. All three must be present.
    """
    server = os.getenv("GITHUB_SERVER_URL")
    repository = os.getenv("GITHUB_REPOSITORY")
    actions_run_id = os.getenv("GITHUB_RUN_ID")
    if not (server and repository and actions_run_id):
        return None
    return f"{server}/{repository}/actions/runs/{actions_run_id}"


def build_status(job, result, moment):
    """The status object for one finished run.

    Takes either a BackupResult or a CheckResult; both have the fields read
    here.

    CheckResult.failures is not copied: run_checks already puts every
    failure message into details, and one copy is enough. CheckResult.metrics
    is not copied either: the measurements have their own file under
    metrics/, and this object is read every hour, so it is kept small.

    `rules` holds just the names of the rules that failed. The notification
    job uses them to tell two different failures apart when the status is the
    same (for example two DATA_FAILs in a row for different reasons). They
    hold no numbers, so they stay the same while one problem is ongoing and
    do not cause a new email every day.

    jenkins/notify.py reads this structure directly. Check it before
    renaming or removing a field.
    """
    return {
        "run_id": run_id(job, moment),
        "job": job,
        "status": result.status,
        "timestamp_utc": utc_stamp(moment),
        "summary": result.summary,
        "details": list(result.details),
        "rules": broken_rules(result),
        "code_version": result.code_version,
        "workflow_run_url": workflow_run_url(),
    }


def broken_rules(result):
    """The names of the rules a check run broke, sorted and without repeats.

    Taken from the structured failure list in the metrics, not from the
    message text. A rule that fails against more than one comparison (for
    example feature_count against the previous run and the 30-day median) is
    listed once.

    Empty for a backup run, which does not measure the data, and for a run
    that failed before it collected any metrics (a SYSTEM_FAIL).
    """
    metrics = getattr(result, "metrics", None) or {}
    return sorted({
        failure["rule"]
        for failure in metrics.get("failures", [])
        if isinstance(failure, dict) and failure.get("rule")
    })


def write_status(store, config, job, result):
    """Write the status object for one finished run and return its key.

    Called after every run, whatever the outcome. The notification job treats
    a scheduled run with no status object as "did not run", so every run that
    did happen must leave one.

    Errors are raised, not handled here. If object storage is unreachable
    this write fails too; the caller logs that without losing the result.
    """
    moment = utc_now()
    key = status_key(config, job, moment)
    payload = build_status(job, result, moment)
    # storage.write_bytes logs the full key, so it is not logged again here.
    storage.write_bytes(
        store, key, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    )
    return key

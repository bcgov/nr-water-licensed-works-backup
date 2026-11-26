"""Alert mail for the Water Licensed Works backup and check jobs.

Runs hourly on the GIS server under Jenkins. One poll reads the status
objects the GitHub Actions jobs wrote to object storage, works out what has
changed since the last poll, and sends mail through the internal SMTP relay.

    python notify.py --dry-run     report what would be sent, send nothing
    python notify.py               send it

This job runs on Jenkins because the mail relay can be reached from the GIS
server but not from GitHub-hosted runners. GitHub Actions does all the backup
and check work and writes a status object for every run. This job reads the
`status` field, looks up the recipients in config.yml, and builds the email
around the `summary` field.

Judging the data is left to checks.py, with two exceptions that are marked
where they happen:

- no_monthly_candidate is reported in the details of a backup run whose
  status is PASS. PASS goes to nobody, so this job looks for it separately.
- Validity findings (features outside BC, features with no geometry) are
  kept out of the status so they do not block monthly promotion. Their rows
  in the routing table add recipients to the run's own email.

How the job works:

- ONE EMAIL PER RUN. Everything a check run found goes in that run's email:
  status, summary, validity findings and details.

- WRITTEN FOR THE PERSON WHO OPENS IT. Most emails go to the data owner and
  a shared inbox. Each message says what happened in plain language first,
  then what needs a person, then that nothing has been changed. Run IDs and
  other technical details are at the bottom under their own heading. Every
  email is sent as HTML and as plain text, both built from the same list of
  blocks so they always say the same thing. Read "The messages" section below
  before changing any wording.

- ONE WRITE, TO ONE KEY. This job only reads under status/. The only thing it
  writes is its own record of what it has already sent, notify/state.json.
  It never writes to a backup folder and never deletes or copies anything.
  The storage key has full access, so this cannot be enforced by a
  permission. Instead, save_state takes no key argument, and
  tests/test_notify.py checks that this file writes to no other key and has
  no delete or copy call.

- NO IMPORTS FROM THE REST OF THIS REPOSITORY, ON PURPOSE. This file does not
  import storage.py, status.py, backup.py or checks.py. It has its own boto3
  client and its own copies of a few small helpers (the folder-marker
  filter, the status key parser, the timestamp format). This keeps the
  Jenkins server free of arcgis, arcpy and GDAL: it only needs what is in
  jenkins/requirements.txt. Please do not replace the copies with imports.

- NO FLOOD OF EMAIL. The job runs every hour, but it only sends an email when
  a situation changes. A DATA_FAIL that takes five days to fix produces two
  emails: one when it starts and one when it is resolved. This is done by
  one mechanism, described in collect_notifications. The key rule: what has
  been sent is remembered by job and situation, never by run ID or time.
  Every day brings a new run ID, so using it would send an email every day.

Needs the object storage credentials (S3_NRS_ENDPOINT, S3_GSS_GEODRIVE_KEY_ID,
S3_GSS_GEODRIVE_SECRET_KEY), SMTP_HOST and SMTP_SENDER, and one ALERT_*
variable per recipient role named in config.yml. All of them live on the
Jenkins host and none of them are in this repository.
"""

import argparse
import datetime
import json
import logging
import os
import smtplib
import sys
import textwrap
from dataclasses import dataclass
from email.message import EmailMessage
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import yaml
from botocore.exceptions import ClientError

logger = logging.getLogger("notify")

# config.yml is at the repository root, one level above jenkins/. The path is
# worked out from this file, so the job can be started from any folder.
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yml"

# Increase this if the structure of the state object changes, so a later
# reader can tell an older file from a broken one.
STATE_VERSION = 1

# The two job names. Must match JOBS in status.py (copied, not imported; see
# the module docstring).
BACKUP_JOB = "backup"
CHECKS_JOB = "checks"
JOBS = (BACKUP_JOB, CHECKS_JOB)

JOB_LABELS = {BACKUP_JOB: "backup", CHECKS_JOB: "daily integrity check"}

# The timestamp format in every status key. Must match status.utc_stamp.
STAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# Empty "folder" objects the storage service creates by itself. Skipped for
# the same reason as in storage.list_keys: they are not status objects.
FOLDER_MARKER_SUFFIX = "_$folder$"

# When a job goes back to PASS after one of these, a "Resolved" email is sent
# to whoever was told about the problem. BASELINE is not included: BASELINE
# followed by PASS is just the first run followed by the second.
RESOLVING_STATUSES = ("WARN", "DATA_FAIL", "SYSTEM_FAIL")

# Conditions this job finds by searching a status object's details, because
# they have no status of their own.
#
# MONTHLY_CANDIDATE_MARKER: backup.promote_monthly adds this line when no
# backup has been promoted to the monthly tier well into the month. The run
# itself is a PASS, and PASS goes to nobody, so without this search the
# warning would reach no one.
#
# PRUNE_PAUSED_MARKER: backup.prune adds this line while deletion of old
# backups is paused because of an open DATA_FAIL.
#
# These strings must match the text written in backup.py. If you reword a
# message there, change it here too. tests/test_notify.py builds the real
# lines from backup.py and checks that these still match.
MONTHLY_CANDIDATE_MARKER = "days in with nothing promoted to the monthly tier"
PRUNE_PAUSED_MARKER = "pruning paused"

# Every validity finding checks.py can write, with four values each:
#   - a phrase that identifies its line in the details
#   - the config.yml routing row for who it adds to the run's recipients
#   - a short tag used in the dedup value
#   - how it is named in the email subject
#
# One entry per kind of finding, so each can be routed separately. The tag is
# part of the dedup value so that a change from one kind of finding to
# another on the same layer still sends an email.
#
# The phrases must match the text written by checks.outside_bc_finding and
# checks.null_geometry_finding. tests/test_notify.py checks this.
VALIDITY_FINDINGS = (
    ("outside British Columbia", "features_outside_bc", "outside_bc",
     "features recorded outside British Columbia"),
    ("no geometry", "null_geometry", "null_geometry",
     "features recorded with no geometry"),
)

# How many days of status history are read. A longer problem is cut off at
# this length, which does not matter: the code only asks whether a problem
# has lasted *at least* a few days.
EPISODE_LOOKBACK_DAYS = 14

# The weekly summary covers the last seven days.
SUMMARY_DAYS = 7

# How far back to look for missed runs. If the pipeline has been down for two
# weeks, the alert went out on the first day.
SLOT_LOOKBACK_DAYS = 14

# In datetime.weekday() order. Used instead of strftime('%A'), whose output
# depends on the machine's language settings.
WEEKDAY_NAMES = (
    "monday", "tuesday", "wednesday", "thursday",
    "friday", "saturday", "sunday",
)

SUBJECT_PREFIX = "[Water Licensed Works]"


@dataclass
class Bucket:
    """A boto3 client together with the bucket and prefix this job may read.

    Keeping the prefix next to the client means every read below adds it
    automatically. The bucket is shared with other GSS projects, and this job
    must stay inside its own prefix.
    """

    client: object
    name: str
    prefix: str


@dataclass
class StatusRecord:
    """One status object: what its key says, and its contents once read.

    payload stays None for objects that were listed but not read. The list
    of names alone is enough to answer "did a run happen after its scheduled
    time", so only the recent objects are actually downloaded.
    """

    job: str
    moment: datetime.datetime
    key: str
    payload: dict = None


@dataclass
class Notification:
    """One email, and what has to change before it is sent again.

    key and value decide whether the email is sent. key names a situation
    (for example 'status:checks' or 'prune_paused'), and value describes its
    current state. The email is sent only when value is different from the
    value saved for that key on an earlier poll.

    Never put a run ID or a timestamp in key or value. Every day brings a new
    run ID, so a five-day problem would send five emails.

    body (plain text) and html are the same message, both built from one
    list of blocks. The email includes both and the recipient's mail program
    chooses. body is also what --dry-run prints.
    """

    key: str
    value: str
    roles: list
    subject: str
    body: str
    html: str = ""


# ---------------------------------------------------------------------------
# Object storage
#
# A small copy of what this job needs from storage.py, which it does not
# import (see the module docstring).
# ---------------------------------------------------------------------------


def connect_to_bucket(config):
    """Create the storage client from the environment variables, using the
    bucket and prefix in config.yml.

    endpoint_url must always be passed. This is NRS S3-compatible storage,
    not AWS. Without it, boto3 tries to reach AWS instead, and the error looks
    like a credentials problem rather than a missing setting.
    """
    endpoint = os.getenv("S3_NRS_ENDPOINT")
    key_id = os.getenv("S3_GSS_GEODRIVE_KEY_ID")
    secret_key = os.getenv("S3_GSS_GEODRIVE_SECRET_KEY")

    missing = [
        name
        for name, value in [
            ("S3_NRS_ENDPOINT", endpoint),
            ("S3_GSS_GEODRIVE_KEY_ID", key_id),
            ("S3_GSS_GEODRIVE_SECRET_KEY", secret_key),
        ]
        if not value
    ]
    if missing:
        raise ValueError(
            f"Object storage settings are missing from the environment: "
            f"{', '.join(missing)}. On Jenkins they come from the credential "
            f"store, bound in the environment block of jenkins/Jenkinsfile - "
            f"check that the credential IDs there match the ones in Jenkins."
        )

    prefix = config["storage"]["prefix"]
    # Without the trailing slash the prefix would run into the next part of
    # the key ('water_licensed_worksstatus/...').
    if not prefix.endswith("/"):
        prefix += "/"

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret_key,
    )
    return Bucket(client=client, name=config["storage"]["bucket"], prefix=prefix)


def parse_status_key(key):
    """(job, moment) read out of a status key, or None if it is not one.

    Keys look like 'status/checks-2026-08-14T23:05:00Z.json'.

    Reads both 'backup-' and 'checks-' keys. (backup.parse_status_key only
    reads 'checks-', because monthly promotion must only look at check
    results.) This job needs both: the check status says whether the data
    looks right, and the backup status says whether a backup was taken.
    """
    name = key.rsplit("/", 1)[-1]
    if not name.endswith(".json"):
        return None
    job, separator, stamp = name[: -len(".json")].partition("-")
    if not separator or job not in JOBS:
        return None
    try:
        moment = datetime.datetime.strptime(stamp, STAMP_FORMAT)
    except ValueError:
        return None
    return job, moment.replace(tzinfo=datetime.timezone.utc)


def list_status_records(bucket, config):
    """Every status object in the bucket, oldest first, unread.

    list_objects_v2 returns at most 1,000 keys per call, with no error when
    there are more, so the paginator reads every page. status/ passes 1,000
    objects after about nine months.
    """
    status_path = config["storage"]["paths"]["status"]
    records = []
    paginator = bucket.client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket.name, Prefix=bucket.prefix + status_path):
        for entry in page.get("Contents", []):
            relative = entry["Key"][len(bucket.prefix):]
            # Skip empty placeholder objects (keys ending in '/') and the
            # storage service's folder markers. They are not status objects.
            if not relative or relative.endswith("/"):
                continue
            if relative.endswith(FOLDER_MARKER_SUFFIX):
                continue
            parsed = parse_status_key(relative)
            if parsed is None:
                logger.warning(
                    "Ignoring an object under %s whose name is not "
                    "<backup|checks>-<UTC timestamp>.json: %s",
                    status_path, relative,
                )
                continue
            job, moment = parsed
            records.append(StatusRecord(job=job, moment=moment, key=relative))

    return sorted(records, key=lambda record: record.moment)


def read_status_object(bucket, key):
    """One status object, as written by status.build_status."""
    response = bucket.client.get_object(Bucket=bucket.name, Key=bucket.prefix + key)
    return json.loads(response["Body"].read().decode("utf-8"))


def load_history(bucket, records, now):
    """Read the status objects the rules need, and return them oldest first.

    Not all of them. The rules only need the newest run of each job, the
    run of failures just before it, and the last week for the summary, so two
    weeks of history is enough (about twenty small objects).

    The newest run of each job is always read, however old it is, so a job
    that stopped a month ago still shows its last status rather than looking
    like it never ran.
    """
    horizon = now - datetime.timedelta(days=EPISODE_LOOKBACK_DAYS)
    wanted = [record for record in records if record.moment >= horizon]

    for job in JOBS:
        for job_record in reversed(records):
            if job_record.job == job:
                if job_record not in wanted:
                    wanted.append(job_record)
                break

    for record in wanted:
        record.payload = read_status_object(bucket, record.key)

    return sorted(
        (record for record in wanted if record.payload is not None),
        key=lambda record: record.moment,
    )


# ---------------------------------------------------------------------------
# Reading the history
# ---------------------------------------------------------------------------


def records_for(history, job):
    """One job's status objects, oldest first."""
    return [record for record in history if record.job == job]


def newest_for(history, job):
    """One job's most recent status object, or None if it has never run."""
    found = records_for(history, job)
    return found[-1] if found else None


def status_of(record):
    """The status a record reports, or None if the object is malformed.

    A status object with no status field should not stop the poll: the other
    job's alert still needs to go out.
    """
    return record.payload.get("status")


def reports(record, marker):
    """Does any line of this run's details contain the marker text? See
    MONTHLY_CANDIDATE_MARKER."""
    return any(marker in str(line) for line in record.payload.get("details", []))


def finding_lines(record):
    """The lines checks.py wrote about records that cannot be right.

    There can be one line per layer per kind of finding. The full text is
    returned (not just yes or no), because it goes into the email.
    """
    return [
        str(line) for line in record.payload.get("details", [])
        if any(marker in str(line) for marker, _, _, _ in VALIDITY_FINDINGS)
    ]


def finding_tag(line):
    """Which kind of finding one line reports, or None if it matches none.
    Used for the dedup value and for the routing."""
    for marker, _, tag, _ in VALIDITY_FINDINGS:
        if marker in line:
            return tag
    return None


def findings_signature(lines):
    """What the validity findings currently are, as one short string.

    checks.py writes each line as '<layer>: <count> features are outside
    British Columbia (OBJECTID ...)' or '<layer>: <count> features have no
    geometry (OBJECTID ...)'. Only the layer, the count and the kind of
    finding are kept, for example 'points 2 outside_bc'. So the same records
    reported again send no new email, but a new bad record does.

    A line that cannot be read this way is used as it is, so a reworded
    message still produces an email rather than none. tests/test_notify.py
    builds these lines from checks.py, so a wording change that breaks this
    fails a test.
    """
    found = []
    for line in lines:
        layer = line.partition(":")[0]
        count = finding_count(line)
        tag = finding_tag(line)
        if count is not None and tag:
            found.append(f"{layer} {count} {tag}")
        else:
            found.append(line)
    return ", ".join(sorted(found))


def finding_count(line):
    """How many records one finding line is about, or None if the line is
    not in the '<layer>: <count> ...' format checks.py writes."""
    layer, separator, rest = line.partition(":")
    # The count may have thousands separators (1,234).
    count = rest.strip().split(" ", 1)[0].replace(",", "")
    if separator and layer and count.isdigit():
        return int(count)
    return None


def open_findings(history):
    """The findings still open, and the check run that reported them.

    Taken from the most recent check run that reached a verdict. A
    SYSTEM_FAIL stops before measuring anything, so it reports no findings;
    using it would make open records vanish from the weekly summary for a
    week because of one failed night. Returns (None, []) if no check run in
    the history reached a verdict.
    """
    for record in reversed(records_for(history, CHECKS_JOB)):
        if status_of(record) not in (None, "SYSTEM_FAIL"):
            return record, finding_lines(record)
    return None, []


def system_fail_episode(history, job):
    """The SYSTEM_FAILs in a row at the end of one job's history.

    Empty unless the most recent run failed. A SYSTEM_FAIL that cleared and
    then came back is counted as a new problem.
    """
    episode = []
    for record in reversed(records_for(history, job)):
        if status_of(record) != "SYSTEM_FAIL":
            break
        episode.append(record)
    return list(reversed(episode))


def prune_paused_episode(history):
    """The backups in a row, at the end of the history, that reported
    pruning paused.

    Pruning pauses while the latest check is DATA_FAIL, so the last good
    copies are not deleted during an open problem. If it stays paused longer
    than retention.paused_prune_alert_days, an alert is sent.

    A backup that failed before reaching the prune step is skipped over. It
    neither continues nor ends the pause; ending it there would restart the
    count and send a second email about the same problem.
    """
    episode = []
    for record in reversed(records_for(history, BACKUP_JOB)):
        if reports(record, PRUNE_PAUSED_MARKER):
            episode.append(record)
            continue
        if status_of(record) == "SYSTEM_FAIL":
            continue
        break
    return list(reversed(episode))


def episode_days(episode, now):
    """How many days a problem has lasted, measured from its first run.

    So a limit of three days means three days, not three runs.
    """
    if not episode:
        return 0.0
    return (now - episode[0].moment).total_seconds() / 86400.0


# ---------------------------------------------------------------------------
# Scheduled run times ("slots")
#
# A job counts as "did not run" when a scheduled time plus its grace period
# has passed with no status object. It is never measured as "hours since the
# last run": the Friday-to-Monday backup gap is 72 hours, and that would
# raise a false alarm every weekend.
# ---------------------------------------------------------------------------


def expected_slots(config, job, now):
    """Every time this job was scheduled to run recently, in UTC.

    The workflow cron schedules are in UTC, and so is this, which keeps it
    correct through daylight saving changes. schedule.checks_cron_utc_hour
    and schedule.backup_cron_utc_hour hold the hour from the workflow files.

    Note the backup days: schedule.backup_days holds LOCAL days (Monday,
    Wednesday, Friday), while the cron uses UTC days (Tue/Thu/Sat), because
    21:00 on a Vancouver Monday is already 04:00 Tuesday in UTC. So a UTC
    time is kept when its LOCAL weekday is one of the configured days.
    """
    schedule = config["schedule"]
    zone = ZoneInfo(config["timezone"])

    if job == CHECKS_JOB:
        if not schedule["checks_daily"]:
            return []
        hour = schedule["checks_cron_utc_hour"]
        local_days = None
    else:
        hour = schedule["backup_cron_utc_hour"]
        local_days = [str(day).lower() for day in schedule["backup_days"]]

    slots = []
    for days_back in range(SLOT_LOOKBACK_DAYS, -1, -1):
        utc_day = (now - datetime.timedelta(days=days_back)).date()
        slot = datetime.datetime(
            utc_day.year, utc_day.month, utc_day.day, hour,
            tzinfo=datetime.timezone.utc,
        )
        if local_days is not None:
            local_weekday = WEEKDAY_NAMES[slot.astimezone(zone).weekday()]
            if local_weekday not in local_days:
                continue
        slots.append(slot)
    return slots


def grace_hours(config, job):
    """How late a run may finish before it counts as missed.

    Set in config.yml (schedule.backup_grace_hours and
    schedule.checks_grace_hours), with the reasons next to the values. The
    backup needs longer because it runs two slow exports before it writes its
    status object. This job runs hourly, so the grace periods should not be
    shorter than an hour or two.
    """
    schedule = config["schedule"]
    return schedule["backup_grace_hours"] if job == BACKUP_JOB else schedule["checks_grace_hours"]


def last_due_slot(config, job, now):
    """The most recent scheduled time whose grace period has also passed, or
    None.

    None when the job has no scheduled time in the last two weeks (for
    example checks_daily is false, or backup_days is empty).
    """
    grace = datetime.timedelta(hours=grace_hours(config, job))
    due = [slot for slot in expected_slots(config, job, now) if now >= slot + grace]
    return due[-1] if due else None


def is_stale(records, job, slot):
    """Did the job write nothing since its last scheduled time?

    A run writes its status object when it finishes, and GitHub Actions can
    start a scheduled run late but never early. So any status object at or
    after the scheduled time belongs to that run. Uses the full list of keys
    rather than the loaded history, so it is still right if the pipeline has
    been stopped for longer than two weeks.
    """
    return not any(
        record.job == job and record.moment >= slot for record in records
    )


def most_recent_weekly_summary_day(config, now):
    """The date of the most recent weekly summary time that has passed.

    Used as the dedup value for the summary. Every poll that Monday gets the
    same date, so the summary is sent once, not once an hour.

    The calculation uses local clock time without a timezone attached.
    Subtracting seven days from a timezone-aware time shifts the clock by an
    hour across a daylight saving change, which would move the summary to
    Sunday 23:00 once a year.
    """
    settings = config["notifications"]["weekly_summary"]
    wanted_day = WEEKDAY_NAMES.index(str(settings["day"]).lower())

    local = now.astimezone(ZoneInfo(config["timezone"])).replace(tzinfo=None)
    slot = local.replace(
        hour=settings["hour_local"], minute=0, second=0, microsecond=0
    )
    slot -= datetime.timedelta(days=(slot.weekday() - wanted_day) % 7)
    if slot > local:
        slot -= datetime.timedelta(days=7)
    return slot.date().isoformat()


# ---------------------------------------------------------------------------
# Recipients
# ---------------------------------------------------------------------------


def routing_for(config, outcome):
    """The roles config.yml routes one outcome to.

    Raises an error rather than quietly sending to nobody. A missing row is a
    configuration mistake, and without the error it would look like an alert
    that was simply never sent.
    """
    routing = config["notifications"]["routing"]
    if outcome not in routing:
        raise ValueError(
            f"config.yml has no notifications.routing row for '{outcome}'. "
            f"Add one - an empty list means nobody is mailed, which is a "
            f"decision worth writing down rather than arriving at by accident. "
            f"The rows are the five run statuses plus stale, prune_paused, "
            f"no_monthly_candidate, features_outside_bc, null_geometry and "
            f"weekly_summary."
        )
    return list(routing[outcome])


def role_addresses(config, dry_run):
    """Each role's email addresses, read from the environment variable that
    config.yml names for it (for example data_owner -> ALERT_DATA_OWNER).

    The routing table lives in the public repository; the addresses do not.
    They are set only in the Jenkins credential store, so they can be
    changed there without any code or config change.

    A role with no address stops a real run with an error: a failed build is
    visible, while an alert with nowhere to go is not. In a dry run it is
    only reported, so the routing can be checked before the addresses are
    set.
    """
    addresses = {}
    missing = []
    for role, variable in config["notifications"]["roles"].items():
        raw = os.getenv(variable, "")
        parsed = [part.strip() for part in raw.split(",") if part.strip()]
        if not parsed:
            missing.append(f"{role} ({variable})")
            parsed = [f"<{variable} not set>"] if dry_run else []
        addresses[role] = parsed

    if missing and not dry_run:
        raise ValueError(
            f"No address is set for: {', '.join(missing)}. Each role in "
            f"config.yml's notifications.roles names the environment variable "
            f"holding its address list, comma separated, and those variables "
            f"are set on the Jenkins host only. Set them and re-run, or run "
            f"with --dry-run to see the routing without sending anything."
        )
    if missing:
        logger.warning("No address set for: %s", ", ".join(missing))
    return addresses


def merge_roles(*groups):
    """One role list from several, in order and without repeats."""
    merged = []
    for group in groups:
        for role in group or []:
            if role not in merged:
                merged.append(role)
    return merged


def addresses_for(roles, addresses):
    """The address list for a set of roles, in order and without repeats.

    Duplicates are removed, so a person who holds two roles (for example
    while testing) gets one email, not two.
    """
    resolved = []
    for role in roles:
        for address in addresses.get(role, []):
            if address not in resolved:
                resolved.append(address)
    return resolved


# ---------------------------------------------------------------------------
# The messages
#
# A message is a list of blocks, and every block is rendered twice: as plain
# text and as HTML. The wording is written once, so the two versions always
# match.
#
# Recipients use Outlook, which shows the HTML version with headings, bullets
# and small tables. The plain text version is the fallback and must be
# readable on its own. **Double asterisks** mark bold text; this is the only
# formatting, and it still reads as emphasis in plain text.
#
# WHO EACH PART IS FOR. The data owner and the shared inbox need to know what
# happened and whether anything needs a person. Run IDs, commit hashes and
# workflow links are for the maintainer, so they go at the bottom under their
# own heading, where everyone else can stop reading.
# ---------------------------------------------------------------------------

# First line of every message, so readers see straight away that no person
# sent it.
BANNER = "**Sent automatically** by the Water Licensed Works notification job."

# Last line of every message, before the maintainer's section. It answers the
# question recipients most often have: "has something been done to my data?"
# The answer is always no.
FOOTER = (
    "**Nothing has been changed.** This job only reads the data and reports "
    "on it. It never edits ArcGIS Online and it never deletes a backup. "
    "Restoring data is always the data owner's decision, and is done by hand."
)

TECHNICAL_HEADING = "Technical details - for the pipeline maintainer"

# Line width for the plain text version. Some mail programs do not wrap long
# lines themselves.
TEXT_WIDTH = 76

# What each status means, in plain words, shown next to the status in every
# email. The status word alone ("BASELINE") means nothing to most readers.
STATUS_MEANINGS = {
    "PASS": "nothing changed since the last run",
    "BASELINE": "first run, nothing to compare against yet",
    "WARN": "something moved more than expected",
    "DATA_FAIL": "the data changed in a way that needs a person",
    "SYSTEM_FAIL": "the job itself could not finish",
}

# The text checks.summarise puts before validity findings in a run's summary.
# The email shows findings in their own section, so the summary is cut here
# to avoid showing them twice. Must match FINDING_LEAD_IN in checks.py;
# tests/test_notify.py checks this.
FINDING_LEAD_IN = " Also flagged: "


# ---------------------------------------------------------------------------
# Blocks
# ---------------------------------------------------------------------------


def heading(text):
    """A section title."""
    return ("heading", text)


def paragraph(text):
    """One paragraph of prose."""
    return ("paragraph", text)


def bullets(items):
    """A bulleted list."""
    return ("bullets", [str(item) for item in items])


def table(rows, headers=None):
    """A small table, one tuple per row.

    With no headers and two columns per row, the first column is treated as
    a label and shaded (a simple "label: value" table).
    """
    return ("table", (headers, [tuple(str(cell) for cell in row) for row in rows]))


def technical(blocks):
    """The maintainer's section. Always rendered last, however it is passed."""
    return ("technical", [block for block in blocks if block])


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def plain(text):
    """One string for the text version: the bold markers taken back out."""
    return str(text).replace("**", "")


def escape(text):
    """The three characters that would otherwise be read as HTML."""
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def rich(text):
    """One string for the HTML version: escaped, with **bold** marked up.

    Splits on '**' and makes every second piece bold. Every piece is escaped
    first, so an unpaired '**' can at worst make the end of a line bold; it
    cannot produce broken HTML.
    """
    pieces = escape(text).split("**")
    return "".join(
        f"<strong>{piece}</strong>" if index % 2 else piece
        for index, piece in enumerate(pieces)
    )


def text_table(headers, rows):
    """A table as padded columns, each one as wide as its longest cell."""
    if not rows:
        return ""
    measured = ([tuple(headers)] + rows) if headers else rows
    widths = [
        max(len(plain(row[column])) for row in measured)
        for column in range(len(measured[0]))
    ]
    lines = []
    if headers:
        lines.append(text_table_row(headers, widths))
        lines.append("  " + "  ".join("-" * width for width in widths))
    lines.extend(text_table_row(row, widths) for row in rows)
    return "\n".join(lines)


def text_table_row(cells, widths):
    padded = [plain(cell).ljust(width) for cell, width in zip(cells, widths)]
    return ("  " + "  ".join(padded)).rstrip()


def render_text(blocks):
    """The plain text version of a list of blocks.

    Headings are underlined and sit directly above their content, so the
    text version has the same structure as the HTML version.
    """
    rendered = ""
    previous = None
    for kind, content in blocks:
        if kind == "banner":
            piece = f"*** {plain(content)} ***"
        elif kind == "heading":
            piece = plain(content) + "\n" + "-" * len(plain(content))
        elif kind in ("paragraph", "footer"):
            piece = textwrap.fill(plain(content), TEXT_WIDTH)
        elif kind == "bullets":
            piece = "\n".join(
                textwrap.fill(
                    plain(item), TEXT_WIDTH,
                    initial_indent="  - ", subsequent_indent="    ",
                )
                for item in content
            )
        elif kind == "table":
            piece = text_table(*content)
        elif kind == "technical":
            piece = "\n".join(
                ["-" * 70, TECHNICAL_HEADING, "", render_text(content)]
            )
        else:
            raise ValueError(
                f"Unknown message block '{kind}'. The kinds are the ones the "
                f"block helpers above return."
            )

        if not piece.strip():
            continue
        if rendered:
            rendered += "\n" if previous == "heading" else "\n\n"
        rendered += piece
        previous = kind
    return rendered


# Inline styles, because Outlook ignores a stylesheet in the <head>. Kept as
# constants so a colour can be changed in one place.
BODY_STYLE = (
    "font-family:'Segoe UI',Calibri,Arial,sans-serif;font-size:14px;"
    "line-height:1.5;color:#1f2328;max-width:660px;"
)
BANNER_STYLE = (
    "background-color:#fff6cc;border-left:4px solid #e0aa00;padding:10px 14px;"
    "font-size:13px;color:#5a4600;"
)
HEADING_STYLE = "font-size:15px;font-weight:600;color:#1f2328;margin:22px 0 8px 0;"
PARAGRAPH_STYLE = "margin:0 0 10px 0;"
LIST_STYLE = "margin:0 0 12px 0;padding-left:22px;"
ITEM_STYLE = "margin:0 0 5px 0;"
TABLE_STYLE = "border-collapse:collapse;margin:0 0 14px 0;font-size:13px;"
CELL_STYLE = "border:1px solid #d8dee4;padding:6px 11px;vertical-align:top;"
HEADER_CELL_STYLE = (
    CELL_STYLE + "background-color:#eef1f5;font-weight:600;text-align:left;"
)
LABEL_CELL_STYLE = (
    CELL_STYLE + "background-color:#f6f8fa;color:#57606a;white-space:nowrap;"
)
FOOTER_STYLE = "margin:18px 0 0 0;color:#57606a;font-size:13px;"
TECHNICAL_STYLE = (
    "border-top:1px solid #d8dee4;margin-top:26px;padding-top:14px;"
    "font-size:12px;color:#57606a;"
)
LINK_STYLE = "color:#0b5cad;"


def html_cell(text):
    """One table cell. A URL becomes a link, anything else is ordinary text."""
    value = str(text)
    if value.startswith("http://") or value.startswith("https://"):
        return f'<a href="{escape(value)}" style="{LINK_STYLE}">{escape(value)}</a>'
    return rich(value)


def html_table(headers, rows):
    if not rows:
        return ""
    parts = [
        f'<table role="presentation" cellspacing="0" cellpadding="0" '
        f'style="{TABLE_STYLE}">'
    ]
    if headers:
        cells = "".join(
            f'<th style="{HEADER_CELL_STYLE}">{rich(cell)}</th>' for cell in headers
        )
        parts.append(f"<tr>{cells}</tr>")
    # Two columns and no header row is the label-and-value shape.
    labelled = not headers and all(len(row) == 2 for row in rows)
    for row in rows:
        cells = ""
        for index, cell in enumerate(row):
            style = LABEL_CELL_STYLE if labelled and index == 0 else CELL_STYLE
            cells += f'<td style="{style}">{html_cell(cell)}</td>'
        parts.append(f"<tr>{cells}</tr>")
    parts.append("</table>")
    return "".join(parts)


def render_html(blocks):
    """The HTML version of a list of blocks."""
    parts = []
    for kind, content in blocks:
        if kind == "banner":
            # A single-cell table rather than a styled div, because Outlook
            # shows a background colour on a table cell reliably but not
            # always on a div.
            parts.append(
                f'<table role="presentation" cellspacing="0" cellpadding="0" '
                f'width="100%" style="border-collapse:collapse;margin:0 0 20px 0;">'
                f'<tr><td style="{BANNER_STYLE}">{rich(content)}</td></tr></table>'
            )
        elif kind == "heading":
            parts.append(f'<div style="{HEADING_STYLE}">{rich(content)}</div>')
        elif kind == "paragraph":
            parts.append(f'<p style="{PARAGRAPH_STYLE}">{rich(content)}</p>')
        elif kind == "footer":
            parts.append(f'<p style="{FOOTER_STYLE}">{rich(content)}</p>')
        elif kind == "bullets":
            items = "".join(
                f'<li style="{ITEM_STYLE}">{rich(item)}</li>' for item in content
            )
            parts.append(f'<ul style="{LIST_STYLE}">{items}</ul>')
        elif kind == "table":
            parts.append(html_table(*content))
        elif kind == "technical":
            parts.append(
                f'<div style="{TECHNICAL_STYLE}">'
                f'<div style="font-weight:600;margin:0 0 8px 0;">'
                f'{escape(TECHNICAL_HEADING)}</div>'
                f'{render_html(content)}</div>'
            )
        else:
            raise ValueError(
                f"Unknown message block '{kind}'. The kinds are the ones the "
                f"block helpers above return."
            )
    return "".join(parts)


def html_document(blocks):
    return (
        "<html><body>"
        f'<div style="{BODY_STYLE}">{render_html(blocks)}</div>'
        "</body></html>"
    )


def full_message(blocks):
    """Banner, the message itself, the footer, then the technical section.

    The technical section is always moved to the end, wherever the caller
    put it.
    """
    kept = [block for block in blocks if block]
    ordinary = [block for block in kept if block[0] != "technical"]
    maintainer = [block for block in kept if block[0] == "technical"]
    return [("banner", BANNER), *ordinary, ("footer", FOOTER), *maintainer]


def notification(key, value, roles, subject, blocks):
    """One email, with both versions of its body rendered from the blocks."""
    prepared = full_message(blocks)
    return Notification(
        key=key,
        value=value,
        roles=list(roles),
        subject=subject,
        body=render_text(prepared) + "\n",
        html=html_document(prepared),
    )


# ---------------------------------------------------------------------------
# The parts the messages are built from
# ---------------------------------------------------------------------------


def local_text(config, moment):
    """A UTC time written in local (Pacific) time."""
    return moment.astimezone(ZoneInfo(config["timezone"])).strftime("%Y-%m-%d %H:%M %Z")


def result_cell(status):
    """The status with its meaning beside it, for the table at the top."""
    meaning = STATUS_MEANINGS.get(status)
    return f"**{status}** - {meaning}" if meaning else f"**{status}**"


def at_a_glance(config, record):
    """The three facts every recipient needs: which job, how it went, when."""
    return table([
        ("Job", JOB_LABELS[record.job]),
        ("Result", result_cell(status_of(record))),
        ("When", local_text(config, record.moment)),
    ])


def summary_of(record):
    """The run's own plain-language summary, without any finding on the end.

    checks.py adds validity findings to the end of the summary so the line is
    complete in logs and status objects. In an email the findings have their
    own section, so they are cut off here to avoid showing them twice.
    """
    summary = record.payload.get("summary") or "(the run wrote no summary)"
    return summary.split(FINDING_LEAD_IN, 1)[0].strip()


def technical_blocks(config, record):
    """The run ID, commit, workflow log link, and the run's detail lines.

    For the maintainer. Shown at the bottom of the email under its own
    heading.
    """
    payload = record.payload
    url = payload.get("workflow_run_url")
    blocks = [table([
        ("Run", payload.get("run_id", record.key)),
        ("Code", payload.get("code_version", "unknown")),
        # Empty for a run started outside GitHub Actions, such as a run by
        # hand.
        ("Log", url if url else "not a GitHub Actions run"),
    ])]
    details = payload.get("details") or []
    if details:
        blocks.append(paragraph("**What the run reported**"))
        blocks.append(bullets(details))
    return blocks


def status_value(run_status, findings, rules=()):
    """The dedup value for a 'status:<job>' entry, for example
    'DATA_FAIL [feature_count] + points 2 outside_bc'.

    Three parts. An email is sent when any of them changes:

    - The run status.

    - The names of the rules that failed. Two different DATA_FAILs in a row
      (for example a map cell emptied, then the feature count dropped) have
      the same status, and without the rule names the second would send no
      email.

    - The current validity findings. A new bad record on a PASS day should
      still send an email, even though PASS on its own goes to nobody.

    The rule names hold no numbers, so they stay the same while one problem
    is ongoing. (checks.previous_run skips DATA_FAIL days, so each day of an
    open problem is compared against the same good day, and the same rules
    fail.) This is what stops a daily email during a long problem.
    """
    parts = [run_status]
    if rules:
        parts.append(f"[{','.join(rules)}]")
    if findings:
        parts.append(f"+ {findings_signature(findings)}")
    return " ".join(parts)


def broken_rules(record):
    """The rule names a run recorded, or none.

    Written by status.build_status. Older status objects may not have this
    field, and backup runs never have rules; both are read as "no rules
    failed".
    """
    rules = record.payload.get("rules")
    return [str(rule) for rule in rules] if isinstance(rules, list) else []


def status_part(value):
    """Just the run status from a saved dedup value, which may also contain
    rule names and findings.

    The status is always the first word, so this works on any saved value,
    old or new.
    """
    return str(value).split(" ", 1)[0]


def finding_roles(config, findings):
    """Who a run's validity findings add to its recipients, if any.

    Only the data owner's team can correct these records, so a finding adds
    recipients beyond those the run status alone would reach. This matters
    most on a PASS, which on its own goes to nobody.

    Each kind of finding has its own row in config.yml. A line that matches
    no known kind is routed like the first kind, so a reworded message still
    reaches someone.
    """
    roles = []
    for line in findings:
        tag = finding_tag(line)
        matched = next(
            (row for row in VALIDITY_FINDINGS if row[2] == tag), VALIDITY_FINDINGS[0]
        )
        roles = merge_roles(roles, routing_for(config, matched[1]))
    return roles


def finding_bullet(line):
    """One finding line as a bullet, with its layer name in front.

    checks.py writes '<layer>: <count> features are outside ...'. A line in
    any other format is shown exactly as written.
    """
    layer, separator, rest = line.partition(":")
    if not separator or not rest.strip():
        return line
    return f"**{layer.strip()} layer** - {rest.strip()}"


def finding_blocks(findings):
    """The "Needs attention" section of an email, listing records that
    cannot be right.
    """
    if not findings:
        return []
    return [
        heading("Needs attention"),
        bullets(finding_bullet(line) for line in findings),
        # Worded to fit both kinds of finding (outside BC, and no geometry).
        paragraph(
            "These records cannot be right as they stand and will need to be "
            "corrected."
        ),
        paragraph(
            "**This is not part of the change comparison above.** A finding "
            "says a record cannot be right, whichever run first reported it, "
            "and this section will appear on every email until the records "
            "are corrected or removed. It does not affect the result above, "
            "and it does not stop backups being promoted to the monthly tier."
        ),
    ]


def finding_headline(findings):
    """What the subject says about the findings a run reported.

    Names each kind of finding (for example "features recorded outside
    British Columbia"), joined with "and" if there is more than one.
    """
    named = []
    for _, _, tag, headline in VALIDITY_FINDINGS:
        if any(finding_tag(line) == tag for line in findings) and headline not in named:
            named.append(headline)
    return " and ".join(named) or "records that cannot be right"


# Statuses that lead the email subject even when there is also a finding.
# See status_subject.
HEADLINE_STATUSES = ("WARN", "DATA_FAIL", "SYSTEM_FAIL")


def status_subject(record, run_status, findings):
    """The subject line for one run's email.

    PASS means "nothing changed unexpectedly", not "every record is valid".
    A subject like "PASS: ..., with findings" would look contradictory, so:

    - On PASS or BASELINE with findings, the subject names only the findings.
      The status is still shown in the table at the top of the email.
    - On WARN, DATA_FAIL or SYSTEM_FAIL, the status comes first and the
      findings follow, so a DATA_FAIL is always clear from the inbox.
    """
    label = JOB_LABELS[record.job]
    if not findings:
        return f"{SUBJECT_PREFIX} {run_status}: {label}"
    headline = finding_headline(findings)
    if run_status in HEADLINE_STATUSES:
        return f"{SUBJECT_PREFIX} {run_status}: {label}, and {headline}"
    return f"{SUBJECT_PREFIX} {label.capitalize()}: {headline}"


# ---------------------------------------------------------------------------
# The messages themselves
# ---------------------------------------------------------------------------


def status_notification(config, record, findings=()):
    """The alert for one run's status, and everything else that run found.

    One email per run. The summary is used as checks.py or backup.py wrote
    it (both write it for a non-technical reader), except that any findings
    at its end are moved to their own section.
    """
    run_status = status_of(record)
    return notification(
        key=f"status:{record.job}",
        value=status_value(run_status, findings, broken_rules(record)),
        roles=merge_roles(
            routing_for(config, run_status), finding_roles(config, findings)),
        subject=status_subject(record, run_status, findings),
        blocks=[
            at_a_glance(config, record),
            heading("What happened"),
            paragraph(summary_of(record)),
            *finding_blocks(findings),
            technical(technical_blocks(config, record)),
        ],
    )


def resolution_notification(config, record, previous, escalated, findings=()):
    """The "Resolved" email sent when a job goes back to PASS.

    It goes to everyone who was told about the problem. That is why the
    state file saves the roles along with the value. It also includes anyone
    added by an escalation: a SYSTEM_FAIL that lasted several days was also
    sent to the data owner and shared inbox, so they are told when it is
    over too.

    The saved value includes any open validity findings, the same as
    status_notification would save. Saving a bare "PASS" would make the next
    poll see a change and send a second email about nothing new.
    """
    roles = merge_roles(
        previous.get("roles") or routing_for(config, status_part(previous["value"])),
        (escalated or {}).get("roles"),
        finding_roles(config, findings),
    )
    label = JOB_LABELS[record.job]
    was = status_part(previous["value"])
    return notification(
        key=f"status:{record.job}",
        value=status_value(status_of(record), findings),
        roles=roles,
        subject=f"{SUBJECT_PREFIX} Resolved: {label}",
        blocks=[
            at_a_glance(config, record),
            heading("Resolved"),
            paragraph(
                f"The {label} is back to **{status_of(record)}**. The previous "
                f"alert reported **{was}**, and nothing further is needed."
            ),
            paragraph(summary_of(record)),
            *finding_blocks(findings),
            technical(technical_blocks(config, record)),
        ],
    )


def escalation_notification(config, job, episode, now):
    """A SYSTEM_FAIL that has lasted system_fail_escalation_days or more.
    This email also goes to the data owner and the shared inbox.

    Be careful here. "Has it lasted three days?" is true on every hourly
    poll until the failure is fixed, so without dedup this would send an
    email every hour. The dedup value is the fixed word 'escalated', so it
    only differs from the saved value once. When the failure ends the saved
    entry is removed, so a later failure can escalate again.
    """
    roles = merge_roles(
        routing_for(config, "SYSTEM_FAIL"),
        config["notifications"]["system_fail_escalation_adds"],
    )
    days = int(episode_days(episode, now))
    label = JOB_LABELS[job]
    return notification(
        key=f"escalation:system_fail:{job}",
        value="escalated",
        roles=roles,
        subject=f"{SUBJECT_PREFIX} The {label} has been failing for {days} days",
        blocks=[
            table([
                ("Job", label),
                ("Result", result_cell("SYSTEM_FAIL")),
                ("Failing for", f"**{days} days**"),
                ("Runs failed", f"{len(episode)} in a row"),
                ("First failure", local_text(config, episode[0].moment)),
            ]),
            heading("What this means"),
            paragraph(
                "This is an operational problem - signing in, object storage "
                "or the export service - rather than a problem with the data."
            ),
            paragraph(
                f"**No new backups have been taken for {days} days.** That is "
                f"why this message goes to more people than the first alert did."
            ),
            technical(technical_blocks(config, episode[-1])),
        ],
    )


def prune_paused_notification(config, episode, now):
    """Pruning has been paused for retention.paused_prune_alert_days or more.

    Sent once, using a fixed dedup value, like escalation_notification.
    """
    days = int(episode_days(episode, now))
    return notification(
        key="prune_paused",
        value="paused",
        roles=routing_for(config, "prune_paused"),
        subject=f"{SUBJECT_PREFIX} Backup pruning has been paused for {days} days",
        blocks=[
            table([
                ("What has stopped", "deleting old backups"),
                ("Paused for", f"**{days} days**"),
                ("Why", "the most recent integrity check reported DATA_FAIL"),
            ]),
            heading("What this means"),
            paragraph(
                "Pruning pauses while a data problem is open, so that the "
                "last good copies are not removed while the problem is being "
                "dealt with. That is intended, but it is not meant to last: "
                "backups keep building up until they reach the limit in "
                "config.yml."
            ),
            paragraph(
                "**Fixing the check failure resumes normal pruning** on the "
                "next backup run."
            ),
            technical(technical_blocks(config, episode[-1])),
        ],
    )


def monthly_candidate_notification(config, record, month):
    """Nothing has been promoted to the monthly tier yet this month.

    Found in a backup run's details, not its status, because the run itself
    is a PASS (see MONTHLY_CANDIDATE_MARKER).

    The dedup value is the month, so this sends one email per month, not one
    per backup run.
    """
    return notification(
        key="no_monthly_candidate",
        value=month,
        roles=routing_for(config, "no_monthly_candidate"),
        subject=f"{SUBJECT_PREFIX} Nothing promoted to the monthly backup tier for {month}",
        blocks=[
            table([
                ("Month", month),
                ("Promoted to the monthly tier", "**nothing**"),
                ("Regular backups", "unaffected, still being taken"),
            ]),
            heading("What this means"),
            paragraph(
                f"A backup is promoted to the monthly tier only when the "
                f"integrity check on the same day returned "
                f"{' or '.join(config['promotion']['promote_on'])}, and no "
                f"backup from {month} has one yet."
            ),
            paragraph(
                "What is missing is the longer-term monthly copy. That is "
                "normally only noticed when somebody goes looking for a "
                "restore point from a month ago that was never created."
            ),
            technical(technical_blocks(config, record)),
        ],
    )


def stale_notification(config, job, slot, records):
    """A scheduled run time passed and no status object was written.

    Uses a fixed dedup value, like escalation_notification, because the
    condition stays true every hour until the job runs again. One alert is
    sent; the next run's own status shows that it is running again.
    """
    label = JOB_LABELS[job]
    seen = [record for record in records if record.job == job]
    last = local_text(config, seen[-1].moment) if seen else "never"
    return notification(
        key=f"stale:{job}",
        value="stale",
        roles=routing_for(config, "stale"),
        subject=f"{SUBJECT_PREFIX} The {label} did not run",
        blocks=[
            table([
                ("Job", label),
                ("Was due at", local_text(config, slot)),
                ("Result written", "**none**"),
                ("Last reported", last),
            ]),
            heading("What this means"),
            paragraph(
                "A scheduled job that stops running looks exactly like one "
                "that keeps passing, so this is checked rather than waited "
                "for. The usual causes are a failed or disabled GitHub Actions "
                "workflow, expired credentials, or GitHub pausing the schedule "
                "after a long stretch with no commits."
            ),
            paragraph(
                "**No data is at risk.** The backups already taken are "
                "untouched. What has stopped is the taking of new ones."
            ),
        ],
    )


def weekly_summary_notification(config, records, history, now, summary_day):
    """The Monday morning summary, showing that the system is running.

    It reports the week; it does not detect failures (stale_notification
    does that). It is sent once because its dedup value is that Monday's
    date, which every poll that day works out the same.

    It also lists the records that still need correcting (the validity
    findings of the latest check run), and counts them in the subject. A
    finding is emailed when it first appears or changes, and the dedup keeps
    it from repeating daily, so without this a record nobody corrected went
    unmentioned for weeks. Here it comes back every Monday until it is fixed.
    """
    since = now - datetime.timedelta(days=SUMMARY_DAYS)
    rows = []
    for job in JOBS:
        label = JOB_LABELS[job]
        recent = [
            record for record in records_for(history, job) if record.moment >= since
        ]
        if not recent:
            rows.append((label, "0", "no runs", "-"))
            continue
        counted = {}
        for record in recent:
            counted[status_of(record)] = counted.get(status_of(record), 0) + 1
        breakdown = ", ".join(
            f"{count} {name}" for name, count in sorted(counted.items())
        )
        rows.append((
            label, str(len(recent)), breakdown, local_text(config, recent[-1].moment)
        ))

    overdue = []
    for job in JOBS:
        slot = last_due_slot(config, job, now)
        if slot and is_stale(records, job, slot):
            overdue.append(
                f"**{JOB_LABELS[job]}** - nothing since the slot at "
                f"{local_text(config, slot)}"
            )

    blocks = [
        paragraph(
            f"How the Water Licensed Works backups have been getting on over "
            f"the last **{SUMMARY_DAYS} days**."
        ),
        table(rows, headers=("Job", "Runs", "Results", "Most recent")),
    ]
    if overdue:
        blocks.append(heading("Overdue"))
        blocks.append(bullets(overdue))
    else:
        blocks.append(
            paragraph("**Nothing is overdue.** Every expected run has reported.")
        )

    subject = f"{SUBJECT_PREFIX} Weekly summary, {summary_day}"
    reported_by, findings = open_findings(history)
    if findings:
        blocks.extend([
            heading("Still needs correcting"),
            bullets(finding_bullet(line) for line in findings),
            paragraph(
                f"Reported by the integrity check on "
                f"{local_text(config, reported_by.moment)}. These records are "
                f"listed every week until they are corrected in ArcGIS Online."
            ),
        ])
        counts = [finding_count(line) for line in findings]
        if None in counts:
            subject += ": records still need correcting"
        else:
            total = sum(counts)
            subject += (
                f": {total:,} record{'' if total == 1 else 's'} still "
                f"need{'s' if total == 1 else ''} correcting"
            )

    return notification(
        key="weekly_summary",
        value=summary_day,
        roles=routing_for(config, "weekly_summary"),
        subject=subject,
        blocks=blocks,
    )


# ---------------------------------------------------------------------------
# What this poll would send
# ---------------------------------------------------------------------------


def collect_notifications(config, records, history, state, now):
    """Every situation this job watches, as a list of Notifications.

    Each situation gives at most one Notification per poll, with a key
    naming the situation and a value describing its current state. deliver()
    sends an email only when the value is different from the one saved for
    that key last time. So:

      - a DATA_FAIL lasting five days has the same value for five days:
        one email
      - the return to PASS is a new value: one more email, "Resolved"
      - a limit being passed (SYSTEM_FAIL for three days, pruning paused
        for seven) has a fixed value, so it is sent once, not every hour
      - a situation that has ended produces no Notification, deliver() drops
        its saved entry, and if it happens again it is a new alert

    Never put a run ID or a timestamp in a key or value; every day brings a
    new run ID.
    """
    notifications = []

    # The run status of each job. A PASS goes to nobody, but it still produces
    # a Notification so the state records it. Otherwise a DATA_FAIL next week
    # would look unchanged and not be reported.
    for job in JOBS:
        newest = newest_for(history, job)
        if newest is None or status_of(newest) is None:
            continue
        # Validity findings go in the run's own email, not a separate one.
        # Always empty for the backup job, which does not measure the data.
        findings = finding_lines(newest)
        previous = state.get(f"status:{job}")
        if (
            previous
            and status_part(previous.get("value")) in RESOLVING_STATUSES
            and status_of(newest) == "PASS"
        ):
            notifications.append(
                resolution_notification(
                    config, newest, previous,
                    state.get(f"escalation:system_fail:{job}"), findings,
                )
            )
        else:
            notifications.append(status_notification(config, newest, findings))

        # Check for an empty episode explicitly rather than relying on the
        # configured number of days being above zero.
        episode = system_fail_episode(history, job)
        if episode and episode_days(episode, now) >= config["notifications"]["system_fail_escalation_days"]:
            notifications.append(escalation_notification(config, job, episode, now))

    paused = prune_paused_episode(history)
    if paused and episode_days(paused, now) >= config["retention"]["paused_prune_alert_days"]:
        notifications.append(prune_paused_notification(config, paused, now))

    newest_backup = newest_for(history, BACKUP_JOB)
    if newest_backup is not None and reports(newest_backup, MONTHLY_CANDIDATE_MARKER):
        notifications.append(
            monthly_candidate_notification(
                config, newest_backup, unpromoted_month(config, newest_backup, now)
            )
        )

    for job in JOBS:
        slot = last_due_slot(config, job, now)
        if slot and is_stale(records, job, slot):
            notifications.append(stale_notification(config, job, slot, records))

    summary_day = most_recent_weekly_summary_day(config, now)
    notifications.append(
        weekly_summary_notification(config, records, history, now, summary_day)
    )

    return notifications


def unpromoted_month(config, record, now):
    """Which month the monthly-candidate warning is about.

    backup.py writes the line as '2026-08 is 18 days in with nothing
    promoted...', so the month is at the start. If it cannot be read, the
    current local month is used instead of raising an error, so a reworded
    message still sends one email a month. tests/test_notify.py checks the
    two files still agree.
    """
    for line in record.payload.get("details", []):
        text = str(line)
        if MONTHLY_CANDIDATE_MARKER not in text:
            continue
        candidate = text[:7]
        if len(candidate) == 7 and candidate[4] == "-" and candidate[:4].isdigit():
            return candidate
    return now.astimezone(ZoneInfo(config["timezone"])).strftime("%Y-%m")


# ---------------------------------------------------------------------------
# The dedup state
#
# The only thing this job writes: notify/state.json in the bucket, next to
# status/ and metrics/ and never inside a backup folder.
#
# It is in the bucket rather than on the Jenkins machine so that it does not
# depend on which agent the job runs on. A file on one agent's disk would be
# lost when the job moves to another, for example when a server is replaced,
# and alerts already sent would be sent again.
#
# save_state takes no key argument and always writes to state_key(), and
# tests/test_notify.py checks that this file writes nowhere else and has no
# delete or copy call.
# ---------------------------------------------------------------------------


def state_key(config):
    """The one key this job writes, under the project's notify/ prefix."""
    return f"{config['storage']['paths']['notify']}state.json"


def load_state(bucket, config):
    """What was notified last time, or an empty state on the first run.

    A missing object means this is the first run, which is not an error. It
    means one email is sent for every situation that is currently open.

    An unreadable object is treated the same way, with a warning. The
    alternative - failing every poll until someone deletes it by hand -
    would mean no alerts at all.
    """
    key = state_key(config)
    try:
        raw = bucket.client.get_object(Bucket=bucket.name, Key=bucket.prefix + key)
        return json.loads(raw["Body"].read().decode("utf-8")).get("signals", {})
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
            logger.info("No %s yet, so this poll starts from nothing", key)
            return {}
        # Bad credentials, wrong bucket, endpoint unreachable. Raised, not
        # treated as "no state yet", which would resend every open alert.
        raise
    except ValueError as exc:
        logger.warning(
            "%s could not be read (%s), so this poll starts from nothing and "
            "may repeat an alert that has already been sent. It is rewritten "
            "on the next send.", key, exc,
        )
        return {}


def save_state(bucket, config, signals):
    """Record what was sent.

    Takes no key argument: it always writes to state_key(), so no caller can
    point it at a backup. The whole object is replaced in one call, so it
    can never be left half-written.
    """
    payload = {"version": STATE_VERSION, "signals": signals}
    bucket.client.put_object(
        Bucket=bucket.name,
        Key=bucket.prefix + state_key(config),
        Body=json.dumps(payload, indent=2, sort_keys=True).encode("utf-8"),
    )


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def send_email(config, addresses, subject, body, html=""):
    """Send one message through the internal relay.

    Plain SMTP with no login and no TLS. This is the government relay on the
    internal network, only reachable from the GIS server, and the existing
    staging script uses it the same way. If the relay ever requires a login,
    this function will need to change.

    Both versions of the body go in one message. set_content adds the plain
    text part and add_alternative adds the HTML part after it. The order
    matters: mail programs show the last part they understand, so the HTML
    part must come last.
    """
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_SENDER")
    if not host or not sender:
        raise ValueError(
            "SMTP_HOST and SMTP_SENDER must both be set. They live on the "
            "Jenkins host only and are never in the repository."
        )

    message = EmailMessage()
    message["From"] = sender
    message["To"] = ", ".join(addresses)
    message["Subject"] = subject
    message.set_content(body)
    if html:
        message.add_alternative(html, subtype="html")

    settings = config["notifications"]
    with smtplib.SMTP(
        host, settings["smtp_port"], timeout=settings["smtp_timeout_seconds"]
    ) as relay:
        relay.send_message(message)


def deliver(config, notifications, state, addresses, dry_run, html_out=None):
    """Send what has changed, and return the state to record next.

    Three rules:

    1. If a notification's value matches the saved value, it is not sent and
       the saved entry is kept as it is. This is the deduplication.

    2. A saved key with no notification this poll is dropped, because that
       situation has ended. If it happens again, it will be a new alert.

    3. If sending fails, the OLD saved entry is kept, so the next poll tries
       again. Saving the new value would lose the alert for good, which is
       worse than sending it twice.
    """
    kept = {}
    failures = 0

    for notification in notifications:
        previous = state.get(notification.key)
        if previous and previous.get("value") == notification.value:
            kept[notification.key] = previous
            continue

        recipients = addresses_for(notification.roles, addresses)
        if dry_run:
            report_dry_run(notification, recipients)
            if html_out:
                write_html_preview(notification, html_out)
            continue

        if recipients:
            try:
                send_email(
                    config, recipients, notification.subject,
                    notification.body, notification.html,
                )
            except Exception as exc:
                # Logged, and the other emails are still sent. The build is
                # marked as failed, so Jenkins emails the developer.
                failures += 1
                logger.error(
                    "Could not send '%s' to %s: %s - it will be retried on the "
                    "next poll", notification.subject, ", ".join(recipients), exc,
                )
                if previous:
                    kept[notification.key] = previous
                continue
            logger.info(
                "Sent '%s' to %s", notification.subject, ", ".join(recipients)
            )
        else:
            # For example PASS, which goes to nobody. The state is still
            # saved, or a DATA_FAIL next week would look unchanged.
            logger.info(
                "%s is now '%s', which config.yml routes to nobody",
                notification.key, notification.value,
            )

        kept[notification.key] = {
            "value": notification.value,
            "roles": list(notification.roles),
            # For a person reading the file only. The code never uses it:
            # deciding based on a time could cause hourly emails.
            "sent_utc": datetime.datetime.now(datetime.timezone.utc).strftime(STAMP_FORMAT),
        }

    return kept, failures


def report_dry_run(notification, recipients):
    """Print one message that would have been sent.

    Shows the recipients, the roles, the dedup key and the full plain text
    body, so a message can be checked before it is sent for real.
    --html-out also writes the HTML version to files, to check the layout in
    a browser without emailing anyone.
    """
    print("=" * 72)
    print(f"WOULD SEND   {notification.subject}")
    print(f"to           {', '.join(recipients) or '(nobody - routed to no role)'}")
    print(f"roles        {', '.join(notification.roles) or '(none)'}")
    print(f"dedup key    {notification.key} = {notification.value}")
    print("-" * 72)
    print(notification.body)


def write_html_preview(notification, directory):
    """Save one message's formatted body where a browser can open it.

    Only called in a dry run. The HTML version is what recipients see, so
    open these files in a browser to review wording and layout.
    """
    folder = Path(directory)
    folder.mkdir(parents=True, exist_ok=True)
    # The dedup key is unique within one poll, so it makes a good file name.
    name = notification.key.replace(":", "-") + ".html"
    written = folder / name
    written.write_text(notification.html, encoding="utf-8")
    print(f"html         {written}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def load_config(path):
    """Read config.yml.

    This job reads the same config.yml as the rest of the pipeline, so the
    routing table, schedule and grace periods exist in one place only. That
    is why PyYAML is in jenkins/requirements.txt.
    """
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def poll(config, bucket, state, now, dry_run, html_out=None):
    """One poll: read the bucket, decide, send. Returns (state, failures)."""
    records = list_status_records(bucket, config)
    history = load_history(bucket, records, now)
    logger.info(
        "%d status object(s) under status/, %d read for this poll",
        len(records), len(history),
    )

    notifications = collect_notifications(config, records, history, state, now)
    return deliver(
        config, notifications, state, role_addresses(config, dry_run),
        dry_run, html_out,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Poll the Water Licensed Works status objects and send alert mail. "
            "Reads object storage, and writes one small state object and "
            "nothing else."
        )
    )
    parser.add_argument(
        "--config", default=str(DEFAULT_CONFIG_PATH),
        help="Path to config.yml (default: the copy alongside this repository).",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help=(
            "Print what would be sent and send nothing. The state object is "
            "not written either, so a dry run cannot suppress a real alert."
        ),
    )
    parser.add_argument(
        "--html-out", default=None, metavar="DIRECTORY",
        help=(
            "With --dry-run, write the formatted version of every message to "
            "this directory as .html files, to be opened in a browser. Sends "
            "nothing and writes nothing to object storage."
        ),
    )
    arguments = parser.parse_args(argv)

    if arguments.html_out and not arguments.dry_run:
        parser.error("--html-out is a dry run option. Add --dry-run.")

    config = load_config(arguments.config)
    logging.basicConfig(
        level=config.get("logging", {}).get("level", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
    )

    bucket = connect_to_bucket(config)
    state = load_state(bucket, config)
    now = datetime.datetime.now(datetime.timezone.utc)

    updated, failures = poll(
        config, bucket, state, now, arguments.dry_run, arguments.html_out
    )

    if arguments.dry_run:
        # Saving the state would record emails that were never sent, and the
        # real alerts would then be skipped.
        logger.info("Dry run: nothing sent and %s not written", state_key(config))
    elif updated == state:
        # Most polls change nothing. Rewriting the same object every hour
        # would leave hundreds of old versions a month in the bucket (it
        # keeps old versions for 60 days).
        logger.info("Nothing changed, so %s is left as it is", state_key(config))
    else:
        save_state(bucket, config, updated)
        logger.info("Recorded what was sent in %s", state_key(config))

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

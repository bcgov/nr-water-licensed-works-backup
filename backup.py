"""Backup of the WATER_LICENSED_WORKS hosted feature layers.

Runs Monday, Wednesday and Friday evening, after business hours and before
the nightly push to the staging database. One run exports both layers to File
Geodatabases, validates them, writes a manifest and a service definition,
uploads the set under a new date-stamped prefix, promotes it to the monthly
and yearly tiers where eligible, and deletes old sets last.

    python run_backup.py

Read-only with respect to the production feature layers. The only thing it
creates in ArcGIS Online is the temporary export item from item.export(),
in the backup account's own content, and it deletes that item as soon as it
has been downloaded. Nothing here deletes, adds, updates, calculates or
truncates a feature, and there is no restore code in this module. Restoring
is a manual decision made by the data owner.

Two rules decide the order of the steps below:

1. Nothing old is touched until the new set is uploaded and verified, so a
   run that stops part way leaves the previous sets as they were.

2. Both layers or nothing. The two layers are separate services exported
   one after the other, so one can succeed while the other fails. Nothing is
   uploaded unless both exports are valid, because a half-complete backup
   folder would look complete to someone restoring from it later.

Needs config.yml, the AGOL credentials and the object storage credentials.
"""

import datetime
import hashlib
import json
import logging
import os
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import pyogrio
from arcgis.features import FeatureLayerCollection
from arcgis.gis import GIS

import storage
# Shared with checks.py. They live in status.py because checks.py must not
# import this module (it would pull in pyogrio / GDAL).
from status import (
    local_date_stamp,
    resolve_code_version,
    safe_reason,
    schema_fingerprint,
    utc_now,
    utc_stamp,
)

logger = logging.getLogger("backup")

MANIFEST_NAME = "manifest.json"
SERVICEDEF_NAME = "servicedef.json"

# Increase this if the structure of manifest.json changes, so a later reader
# can tell an older manifest from a broken one.
MANIFEST_VERSION = 1

# Read files in 1 MB blocks rather than loading a whole artifact into memory.
BLOCK_BYTES = 1024 * 1024


@dataclass
class BackupResult:
    """The outcome of one backup run.

    status is PASS or SYSTEM_FAIL, nothing else. A backup copies whatever
    data is there and does not judge it. Whether the data is good is the
    check job's decision, which is why monthly promotion looks at that day's
    check result and not at the backup result.

    summary is one line written for a non-technical reader, because it
    becomes the body of the alert email.
    """

    status: str
    summary: str
    details: list
    date_stamp: str
    code_version: str


def connect_to_agol(config):
    """Authenticate and return the GIS. Raises if the credentials are refused."""
    return GIS(
        config["agol"]["url"],
        os.getenv("AGO_USERNAME_WINS"),
        os.getenv("AGO_PASSWORD_WINS"),
    )


def sha256_of_file(path):
    """SHA-256 of a file, read in blocks so the whole file is never held in
    memory. Recorded in the manifest and checked again after upload."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        block = handle.read(BLOCK_BYTES)
        while block:
            digest.update(block)
            block = handle.read(BLOCK_BYTES)
    return digest.hexdigest()


def wait_for_export(export_item, job_id, layer_key, settings):
    """Poll an export job until it finishes, or give up at the configured
    timeout.

    The timeout is needed because the arcgis package has none:
    export(wait=True) checks every two seconds with no limit, so an AGOL
    export queue that never clears would hang the scheduled run.
    """
    deadline = time.time() + settings["export_timeout_minutes"] * 60
    started = time.time()

    while True:
        state = export_item.status(job_id=job_id, job_type="export")
        status = str(state.get("status", "")).lower()
        elapsed_minutes = (time.time() - started) / 60

        if status == "completed":
            logger.info("%s: export completed after %.1f min", layer_key, elapsed_minutes)
            return
        if status == "failed":
            raise RuntimeError(
                f"AGOL reported the {layer_key} export as failed after "
                f"{elapsed_minutes:.1f} minutes. Nothing has been published and "
                f"the previous backups are untouched. Run preflight.py to "
                f"confirm the account can still export both items."
            )
        if time.time() >= deadline:
            raise TimeoutError(
                f"The {layer_key} export was still '{status}' after "
                f"{settings['export_timeout_minutes']} minutes. A slow export is "
                f"normal on this service - 54.5 minutes was measured, and the "
                f"wait is AGOL queue time rather than data volume - so raise "
                f"backup.export_timeout_minutes in config.yml if this recurs "
                f"rather than treating it as a fault."
            )

        logger.info("%s: export %s, %.0f min elapsed", layer_key, status, elapsed_minutes)
        time.sleep(settings["export_poll_seconds"])


def export_layer(gis, item, layer_key, config, work_dir):
    """Export one layer to a File Geodatabase, download it, and return the
    path to the zip along with the time the export was requested.

    File Geodatabase is the only available format that keeps field types,
    nulls, coded-value domains and subtypes. It does not keep the hosted
    service's own settings (symbology, sharing, sync, item ID). That is what
    servicedef.json is for, and why a restore keeps the existing hosted item
    rather than replacing it.

    The export is started without waiting and then checked by
    wait_for_export. How long it takes cannot be predicted from the data
    size: two exports on the same afternoon took 22.6 and 54.5 minutes, and
    the larger layer was the faster one.
    """
    settings = config["backup"]
    requested_at = utc_now()

    # The backup account also holds older File Geodatabase items from manual
    # exports, with the same titles as the layers. Adding the run time to the
    # title makes this job's temporary item easy to tell apart.
    title = f"{item.title}_backup_{utc_stamp(requested_at).replace(':', '')}"

    logger.info("%s: requesting File Geodatabase export", layer_key)
    job = item.export(title=title, export_format="File Geodatabase", wait=False)
    if "exportItemId" not in job:
        raise RuntimeError(
            f"AGOL accepted the {layer_key} export request but returned no "
            f"export item to collect. Nothing has been published."
        )

    export_item = gis.content.get(job["exportItemId"])
    try:
        wait_for_export(export_item, job.get("jobId"), layer_key, settings)
        downloaded = export_item.download(
            save_path=str(work_dir), file_name=f"{layer_key}.gdb.zip"
        )
        if not downloaded or not Path(downloaded).exists():
            raise RuntimeError(
                f"The {layer_key} export completed on AGOL but the download "
                f"produced no file. Nothing has been published."
            )
    finally:
        # Always runs, including after a timeout or a failed download. The
        # item is deleted by the exact ID this export returned, never by
        # searching for a title or type, which could match and delete the
        # account owner's own manual exports.
        try:
            export_item.delete()
            logger.info("%s: deleted the temporary AGOL export item", layer_key)
        except Exception as exc:
            # A leftover export item is clutter, not a problem with the
            # backup. Log a warning so someone can delete it by hand, but do
            # not fail the run for it, and do not hide the original error.
            logger.warning(
                "%s: could not delete the temporary AGOL export item %s (%s). "
                "Delete it by hand - it is the only item with that ID.",
                layer_key, job["exportItemId"], type(exc).__name__,
            )

    return Path(downloaded), requested_at


def validate_artifact(zip_path, live_count, layer_key, config, work_dir):
    """Confirm the downloaded file is complete and matches the live layer.

    Passing these checks means the file is *intact*, not that the data in it
    is *correct*. An exact copy of already-damaged data passes all of them.
    That is why promotion to the monthly tier also looks at the day's check
    result.
    """
    validation = config["backup"]["validation"]

    with zipfile.ZipFile(zip_path) as archive:
        # testzip() checks the CRC of every file in the zip, which proves the
        # download finished. A size check alone can miss a download that was
        # cut off.
        corrupt_member = archive.testzip()
        if corrupt_member:
            raise ValueError(
                f"The {layer_key} artifact is corrupt: '{corrupt_member}' fails "
                f"its checksum inside the zip. The download did not complete "
                f"intact. Nothing has been published."
            )
        extract_dir = Path(work_dir) / f"{layer_key}_extracted"
        archive.extractall(extract_dir)

    # AGOL names the exported geodatabase with a random GUID
    # (e.g. c9ad3cfa-5f69-47f7-a38d-ece32a4f80a4.gdb), not after the layer,
    # so it is found by its .gdb extension.
    geodatabases = [path for path in extract_dir.rglob("*.gdb") if path.is_dir()]
    if len(geodatabases) != 1:
        raise ValueError(
            f"The {layer_key} artifact holds {len(geodatabases)} .gdb "
            f"directories, expected exactly 1. AGOL may have changed what an "
            f"export contains. Nothing has been published."
        )

    # pyogrio reads the geodatabase with GDAL's OpenFileGDB driver, so arcpy
    # is not needed (it is not available on a GitHub runner).
    layers_in_gdb = pyogrio.list_layers(geodatabases[0])
    if len(layers_in_gdb) != 1:
        raise ValueError(
            f"The {layer_key} geodatabase holds {len(layers_in_gdb)} feature "
            f"classes, expected exactly 1. Nothing has been published."
        )

    feature_class = str(layers_in_gdb[0][0])
    exported_count = int(pyogrio.read_info(geodatabases[0], layer=feature_class)["features"])

    if live_count <= 0:
        raise ValueError(
            f"The live {layer_key} layer reported {live_count} features, so "
            f"there is nothing to compare the artifact against and no backup "
            f"worth taking. This is a data emergency rather than a backup "
            f"fault - look at the layer in AGOL before anything else."
        )
    if validation["require_nonzero"] and exported_count == 0:
        raise ValueError(
            f"The {layer_key} export contains no features at all, while the "
            f"live layer reported {live_count:,}. Publishing it would put an "
            f"empty set where a restore would later look for data. Nothing "
            f"has been published."
        )

    # The live count and the export can be up to an hour apart, and people
    # keep editing in between, so a small difference is normal. Hence a
    # tolerance rather than an exact match.
    drift_percent = 100.0 * abs(exported_count - live_count) / live_count
    if drift_percent > validation["count_tolerance_percent"]:
        raise ValueError(
            f"The {layer_key} artifact holds {exported_count:,} features against "
            f"{live_count:,} live, a difference of {drift_percent:.2f}% which is "
            f"beyond the {validation['count_tolerance_percent']}% allowed by "
            f"backup.validation.count_tolerance_percent. That is too large to be "
            f"editing during the export, so the artifact is not a faithful "
            f"snapshot. Nothing has been published."
        )

    logger.info(
        "%s: artifact valid - %s features in '%s', %s bytes, %.2f%% from live",
        layer_key, f"{exported_count:,}", feature_class,
        f"{zip_path.stat().st_size:,}", drift_percent,
    )
    return {
        "feature_class": feature_class,
        "exported_feature_count": exported_count,
        "live_feature_count": live_count,
        "count_drift_percent": round(drift_percent, 4),
        "artifact_bytes": zip_path.stat().st_size,
        "sha256": sha256_of_file(zip_path),
    }


def write_json(path, payload):
    """Write one of the small JSON files, sorted and indented so a person can
    read it and compare two runs easily."""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, sort_keys=True)
    return path


def verify_uploaded(store, key, local_path, work_dir):
    """Confirm what is in the bucket matches what was sent: size, then bytes.

    The size comes from a head request. For the checksum the file has to be
    downloaded again: this storage does not provide a SHA-256, and the ETag
    is only an MD5 for single-part uploads (the lines artifact is uploaded in
    several parts). Downloading takes a few seconds, and it proves the backup
    can actually be read back.
    """
    local_size = local_path.stat().st_size
    stored_size = storage.key_size(store, key)
    if stored_size != local_size:
        raise ValueError(
            f"Upload of '{key}' stored {stored_size:,} bytes against "
            f"{local_size:,} sent. The set is incomplete and must not be "
            f"treated as a backup."
        )

    readback = Path(work_dir) / "verify" / local_path.name
    storage.download_file(store, key, readback)
    if sha256_of_file(readback) != sha256_of_file(local_path):
        raise ValueError(
            f"Upload of '{key}' is the right size but the wrong bytes - its "
            f"SHA-256 does not match what was sent. The set must not be "
            f"treated as a backup."
        )
    readback.unlink()


def publish_set(store, config, work_dir, date_stamp, file_names):
    """Upload the set under its dated prefix and confirm every object.

    Nothing old is touched here. Uploading and verifying before anything is
    promoted or pruned means a failed run cannot damage existing backups.

    manifest.json is uploaded last (the caller lists it last). A backup
    folder without a manifest is therefore an incomplete upload, not a
    backup.
    """
    rotating = config["storage"]["paths"]["rotating"]
    published = []
    for name in file_names:
        key = f"{rotating}{date_stamp}/{name}"
        local_path = Path(work_dir) / name
        storage.upload_file(store, local_path, key)
        verify_uploaded(store, key, local_path, work_dir)
        published.append(key)
    logger.info("Published %d objects to %s%s/", len(published), rotating, date_stamp)
    return published


def set_names_in(store, tier_path):
    """The set folders under a tier, oldest first: ['2026-08-12', '2026-08-14'].

    Date-stamped names sort by date when sorted as text, which pruning and
    promotion rely on. storage.list_keys already skips empty placeholder
    objects, so they are not counted as sets.
    """
    names = set()
    for key in storage.list_keys(store, tier_path):
        relative = key[len(tier_path):]
        if "/" in relative:
            names.add(relative.split("/", 1)[0])
    return sorted(names)


def copy_set(store, source_prefix, destination_prefix):
    """Copy every object of one set to another prefix, server side."""
    copied = []
    for key in storage.list_keys(store, source_prefix):
        name = key[len(source_prefix):]
        storage.copy_key(store, key, f"{destination_prefix}{name}")
        copied.append(name)
    return copied


def parse_status_key(key):
    """The UTC time a status object was written, read from its own key.

    Keys look like 'status/checks-2026-08-14T23:05:00Z.json'. Only check
    statuses are read; backup statuses return None on purpose (see JOBS in
    status.py). Returns None for anything else too, so a stray object cannot
    break a run.
    """
    name = key.rsplit("/", 1)[-1]
    if not name.startswith("checks-") or not name.endswith(".json"):
        return None
    stamp = name[len("checks-"):-len(".json")]
    try:
        return datetime.datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
    except ValueError:
        logger.warning("Ignoring status object with an unreadable name: %s", key)
        return None


def read_status(store, key):
    """The status value recorded in one status object."""
    return json.loads(storage.read_bytes(store, key)).get("status")


def check_status_on(store, config, date_stamp):
    """The result of the check that ran on the same local date as a rotating
    set, or None if no check ran that day.

    Status objects are named with a UTC time, while rotating sets are named
    with the local date, so the UTC time is converted to local time before
    comparing. A check at 19:00 in Vancouver is stamped 02:00Z the next day;
    comparing the text of the key would match it with the wrong day.
    If more than one check ran that day, the latest one is used.
    """
    zone = ZoneInfo(config["timezone"])
    paired = []
    for key in storage.list_keys(store, config["storage"]["paths"]["status"]):
        written = parse_status_key(key)
        if written and written.astimezone(zone).strftime("%Y-%m-%d") == date_stamp:
            paired.append((written, key))
    if not paired:
        return None
    return read_status(store, max(paired)[1])


def latest_check_status(store, config):
    """The most recent check outcome, whichever day it ran on.

    Pruning pauses while this is DATA_FAIL, so an unresolved problem cannot
    cause the last good backups to be deleted while nobody has acted on the
    alert yet.
    """
    written = [
        (parse_status_key(key), key)
        for key in storage.list_keys(store, config["storage"]["paths"]["status"])
    ]
    written = [pair for pair in written if pair[0]]
    if not written:
        return None
    return read_status(store, max(written)[1])


def promote_monthly(store, config, date_stamp, details):
    """Promote the month's first eligible rotating set to the monthly tier.

    The rule: the first rotating set of the calendar month whose same-day
    check result is in promotion.promote_on (PASS or WARN in config.yml).
    A valid file is not enough. An exact copy of damaged data is still a
    valid file, and the monthly copy is also what the check job compares
    against, so a bad monthly copy would make "normal" itself wrong. The
    reasoning for which results are allowed is next to promote_on in
    config.yml.

    This copies the rotating set; it does not export again, which would give
    a different snapshot from a different time.
    """
    month = date_stamp[:7]
    monthly_path = config["storage"]["paths"]["monthly"]
    rotating_path = config["storage"]["paths"]["rotating"]
    promote_on = config["promotion"]["promote_on"]

    if storage.list_keys(store, f"{monthly_path}{month}/"):
        details.append(f"monthly/{month} was already promoted")
        return

    for set_name in set_names_in(store, rotating_path):
        if not set_name.startswith(month):
            continue
        status = check_status_on(store, config, set_name)
        if status in promote_on:
            copy_set(store, f"{rotating_path}{set_name}/", f"{monthly_path}{month}/")
            details.append(
                f"promoted rotating/{set_name} to monthly/{month} (check: {status})"
            )
            logger.info(
                "Promoted rotating/%s to monthly/%s, paired check %s",
                set_name, month, status,
            )
            return

    # Not a failure. Promotion is tried again on the next backup run, so the
    # monthly tier needs no scheduled job of its own.
    details.append(f"no rotating set of {month} has an eligible check yet, monthly not promoted")
    day_of_month = int(date_stamp[8:10])
    if day_of_month >= config["promotion"]["no_candidate_alert_days"]:
        message = (
            f"{month} is {day_of_month} days in with nothing promoted to the "
            f"monthly tier - no rotating set has a paired check of "
            f"{' or '.join(promote_on)} from the check job"
        )
        logger.warning(message)
        details.append(message)


def promote_yearly(store, config, date_stamp, details):
    """Promote the year's first monthly set to the yearly tier.

    Copied from a monthly set rather than a rotating one, so the yearly copy
    has already passed the monthly promotion rule. This tier is never pruned
    automatically.
    """
    year = date_stamp[:4]
    yearly_path = config["storage"]["paths"]["yearly"]
    monthly_path = config["storage"]["paths"]["monthly"]

    if storage.list_keys(store, f"{yearly_path}{year}/"):
        return

    for set_name in set_names_in(store, monthly_path):
        if set_name.startswith(year):
            copy_set(store, f"{monthly_path}{set_name}/", f"{yearly_path}{year}/")
            details.append(f"promoted monthly/{set_name} to yearly/{year}")
            logger.info("Promoted monthly/%s to yearly/%s", set_name, year)
            return


def prune_tier(store, tier_path, keep, details):
    """Delete whole sets from one tier until only the newest `keep` remain.

    keep of None means never prune, which is what the yearly tier is set to.
    """
    if keep is None:
        return
    sets = set_names_in(store, tier_path)
    if len(sets) <= keep:
        return

    for set_name in sets[: len(sets) - keep]:
        for key in storage.list_keys(store, f"{tier_path}{set_name}/"):
            storage.delete_key(store, key)
        details.append(f"pruned {tier_path}{set_name}")
    logger.info(
        "Pruned %d set(s) from %s, keeping the newest %d",
        len(sets) - keep, tier_path, keep,
    )


def prune_metrics(store, config, details):
    """Drop metrics files past their retention horizon.

    Metrics files are a few KB each, and the retention period is much longer
    than the 30-day window the check job compares against, so this never
    removes history a check still needs.
    """
    days = config["retention"]["metrics_days"]
    if not days:
        return

    metrics_path = config["storage"]["paths"]["metrics"]
    # Metrics files are named with the local date, so the horizon is counted
    # in the same zone rather than in the runner's.
    today = datetime.datetime.now(ZoneInfo(config["timezone"])).date()
    cutoff = (today - datetime.timedelta(days=days)).isoformat()
    removed = 0
    for key in storage.list_keys(store, metrics_path):
        stamp = key[len(metrics_path):].removesuffix(".json")
        try:
            datetime.date.fromisoformat(stamp)
        except ValueError:
            logger.warning("Ignoring metrics object with an unreadable name: %s", key)
            continue
        # ISO dates compare correctly as text.
        if stamp < cutoff:
            storage.delete_key(store, key)
            removed += 1
    if removed:
        details.append(f"pruned {removed} metrics file(s) older than {days} days")


def prune(store, config, latest_status, details):
    """Delete sets beyond the retention counts.

    Runs last, after the new set is uploaded and verified, so a failure here
    can never cost the latest good copy.

    All deletion of backups in this project happens here, through
    storage.delete_key. The storage key pair has full access, so no
    permission protects the backups from this code. Keeping all deletion in
    one place, with every deleted key logged, makes it easy to review.
    """
    retention = config["retention"]

    if latest_status == "DATA_FAIL" and retention["pause_prune_on_data_fail"]:
        # While a data problem is open, keep extra rotating sets so the last
        # good copies are not deleted. rotating_sets_max stops this growing
        # without limit.
        keep_rotating = retention["rotating_sets_max"]
        message = (
            f"pruning paused: the most recent check status is DATA_FAIL, so "
            f"rotating sets are kept up to the ceiling of {keep_rotating} "
            f"rather than the usual {retention['rotating_sets']}"
        )
        logger.warning(message)
        details.append(message)
    else:
        keep_rotating = retention["rotating_sets"]

    prune_tier(store, config["storage"]["paths"]["rotating"], keep_rotating, details)
    prune_tier(store, config["storage"]["paths"]["monthly"], retention["monthly_sets"], details)
    # The yearly tier is not pruned: yearly_sets is null in config.yml
    # because yearly copies are kept indefinitely.
    prune_metrics(store, config, details)


def run_backup(config):
    """Run one backup and return a BackupResult.

    The order is: export and validate both layers, then upload, then
    promote, then prune. Nothing before the upload step writes to the
    bucket, and nothing before the prune step deletes anything.
    """
    started = utc_now()
    code_version = resolve_code_version()
    date_stamp = local_date_stamp(config)
    details = []
    logger.info("Backup run for %s, code version %s", date_stamp, code_version)

    try:
        store = storage.connect_to_storage(config)
        gis = connect_to_agol(config)
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Backup could not start: %s", reason)
        return BackupResult(
            "SYSTEM_FAIL",
            "The backup job could not start because it was unable to sign in to "
            "ArcGIS Online or reach object storage. No backup was taken and the "
            "previous backups are untouched.",
            [reason], date_stamp, code_version,
        )

    with tempfile.TemporaryDirectory(prefix="wlw_backup_") as work_dir:
        work_dir = Path(work_dir)
        layer_facts = {}
        service_definitions = {}

        try:
            for layer_key, layer_config in config["layers"].items():
                item = gis.content.get(layer_config["item_id"])
                if item is None:
                    raise ValueError(
                        f"The {layer_key} item_id in config.yml is not visible to "
                        f"this account. Confirm the ID and that the account is "
                        f"still in the QuickWins sharing group."
                    )
                layer = item.layers[layer_config["layer_index"]]

                # A live query, not the cached layer property. The service
                # marks its cached count as an estimate (infoInEstimates),
                # and an estimate could fail validation for no real reason.
                live_count = layer.query(where="1=1", return_count_only=True)

                zip_path, exported_at = export_layer(gis, item, layer_key, config, work_dir)
                facts = validate_artifact(zip_path, live_count, layer_key, config, work_dir)

                layer_facts[layer_key] = dict(
                    facts,
                    item_id=layer_config["item_id"],
                    layer_id=layer_config["layer_index"],
                    name=layer_config["name"],
                    geometry_type=layer.properties.get("geometryType"),
                    spatial_reference=layer.properties.get("extent", {})
                        .get("spatialReference", {}).get("latestWkid"),
                    artifact=zip_path.name,
                    exported_utc=utc_stamp(exported_at),
                    schema_fingerprint=schema_fingerprint(layer.properties),
                )
                # Both the service and the layer definitions are kept, because
                # some settings (syncEnabled, capabilities) exist only at the
                # service level.
                service_definitions[layer_key] = {
                    "service": dict(FeatureLayerCollection.fromitem(item).properties),
                    "layer": dict(layer.properties),
                }
        except Exception as exc:
            reason = safe_reason(exc)
            logger.error("Backup failed before anything was published: %s", reason)
            return BackupResult(
                "SYSTEM_FAIL",
                "The backup job could not produce a complete set of both layers, "
                "so nothing was saved this run. The previous backups are "
                "untouched and can still be restored from.",
                [reason], date_stamp, code_version,
            )

        # Both layers are downloaded and valid. Only now is anything written.
        write_json(work_dir / MANIFEST_NAME, {
            "manifest_version": MANIFEST_VERSION,
            "date_stamp": date_stamp,
            "run_started_utc": utc_stamp(started),
            "run_completed_utc": utc_stamp(utc_now()),
            "code_version": code_version,
            "portal": config["agol"]["url"],
            # The two layers are exported one after the other, so they are
            # not from exactly the same moment. Each layer records its own
            # export time so the gap is visible.
            "layers": layer_facts,
        })
        write_json(work_dir / SERVICEDEF_NAME, {
            "captured_utc": utc_stamp(utc_now()),
            "code_version": code_version,
            # Reference for rebuilding the hosted service by hand if it is ever
            # lost. The restore tool does not use it; a restore keeps the
            # existing hosted item.
            "layers": service_definitions,
        })

        try:
            rotating_path = config["storage"]["paths"]["rotating"]
            if storage.list_keys(store, f"{rotating_path}{date_stamp}/"):
                logger.warning(
                    "%s%s/ already holds a set; this run replaces it",
                    rotating_path, date_stamp,
                )
            # Taken from the manifest data, so the files uploaded always match
            # the files the manifest lists.
            artifacts = [facts["artifact"] for facts in layer_facts.values()]
            publish_set(
                store, config, work_dir, date_stamp,
                artifacts + [SERVICEDEF_NAME, MANIFEST_NAME],
            )
            details.append(f"published rotating/{date_stamp} with {len(artifacts) + 2} objects")
        except Exception as exc:
            reason = safe_reason(exc)
            logger.error("Backup failed while publishing: %s", reason)
            return BackupResult(
                "SYSTEM_FAIL",
                "The backup was taken but could not be saved to storage "
                "completely, so this run must not be relied on. The previous "
                "backups are untouched.",
                [reason], date_stamp, code_version,
            )

    # Everything below runs only after the new set is uploaded and verified.
    try:
        promote_monthly(store, config, date_stamp, details)
        promote_yearly(store, config, date_stamp, details)
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Promotion failed: %s", reason)
        return BackupResult(
            "SYSTEM_FAIL",
            f"The backup for {date_stamp} was saved successfully, but copying it "
            f"to the monthly or yearly archive did not finish. The backup itself "
            f"is safe.",
            details + [reason], date_stamp, code_version,
        )

    try:
        prune(store, config, latest_check_status(store, config), details)
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Pruning failed: %s", reason)
        return BackupResult(
            "SYSTEM_FAIL",
            f"The backup for {date_stamp} was saved successfully, but tidying up "
            f"older backups did not finish. The backup itself is safe and no "
            f"data has been lost.",
            details + [reason], date_stamp, code_version,
        )

    saved = " and ".join(
        f"{facts['exported_feature_count']:,} {layer_key}"
        for layer_key, facts in layer_facts.items()
    )
    return BackupResult(
        "PASS",
        f"Backup completed for {date_stamp}: saved {saved}.",
        details, date_stamp, code_version,
    )

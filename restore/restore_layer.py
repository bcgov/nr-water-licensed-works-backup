"""Restore one hosted feature layer from a backup artifact.

Run by a person, by hand, after the data owner has approved the restore. It
is not part of the pipeline: nothing imports it, no workflow uses it, and no
scheduled job can run it. The step-by-step procedure is in the developer
guide ("Restoring a layer in place", docs/developer-guide/restore-inplace.md).

    python restore/restore_layer.py --item-id <id> --layer-index 0 \
        --fgdb path/to/points.gdb.zip

Without --execute it only describes what it would do, and stops. With
--execute it still asks you to type a confirmation.

WHAT IT DOES, IN THIS ORDER:

    1. check the artifact's SHA-256 against the manifest next to it
    2. read the target layer and report what is about to be replaced
    3. compare the layer's fields with the artifact's, and stop if the layer
       is missing fields the artifact has
    4. ask for confirmation
    5. upload the artifact to ArcGIS Online as a temporary item
    6. delete every feature: delete_features(where="1=1")
    7. append from the uploaded item, keeping GlobalIDs
    8. check the count and schema against the manifest

Nothing is deleted until the replacement file is on hand, proven intact,
known to fit the layer, and accepted by ArcGIS Online. The goal is that no
problem is found only after the layer is already empty.

A RESTORE PUTS BACK THE DATA, NOT THE SCHEMA. `append` writes into the
layer's existing fields. Delete-and-append is used because it keeps the item
itself: its ID, service URL, sharing, symbology, subtypes and templates,
which QuickWins and the staging script depend on. But it also means that a
field deleted from the layer stays deleted, and its values are not restored,
even though the run reports success. The values are still in the artifact:
add the field back, then restore, and it is filled again. Step 3 stops the
restore if this would happen.

THE UPLOAD HAPPENS BEFORE THE DELETE. The upload is needed anyway, so doing
it first costs nothing. If the upload fails (for example because a newer
arcgis version has changed how uploads work), the layer still has all its
data.

IT READS NOTHING FROM config.yml. The target layer and the artifact are
always given as arguments, with no defaults, so a tool that can delete every
feature in a layer is never pointed at one by a settings file.

IT USES ITS OWN CREDENTIALS: AGO_USERNAME_RESTORE and AGO_PASSWORD_RESTORE.
It does not read the pipeline's AGO_USERNAME_WINS / AGO_PASSWORD_WINS, so a
terminal set up to run a backup cannot run a restore by accident.

IT HAS NO OBJECT STORAGE CREDENTIALS. It works from a local file that the
operator has downloaded first. So it cannot delete a backup either, only
the layer it was pointed at.

THE PRODUCTION LAYERS ARE PROTECTED, NOT FORBIDDEN. The two live item IDs are
listed below and refused before anything else happens, unless the operator
passes --production, names who approved the restore with --approved-by, and
types the layer name back when asked.

Needs the arcgis package, which is in requirements.txt.
"""

import argparse
import datetime
import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

from arcgis.gis import GIS, ItemProperties, ItemTypeEnum

logger = logging.getLogger("restore")

# The live production items. Listed in this file, not read from a config
# file, so the protection cannot be removed by editing settings. (The IDs are
# also in config.yml, which is public.)
PRODUCTION_ITEMS = {
    "a938dd3fcafa4b98baee3fcb5ab59fe8": "WATER_LICENSED_WORKS_LINES",
    "848f3c3900da4b1b907a415154a53042": "WATER_LICENSED_WORKS_POINTS",
}

# Not AGO_USERNAME_WINS / AGO_PASSWORD_WINS. See the module docstring.
USERNAME_VARIABLE = "AGO_USERNAME_RESTORE"
PASSWORD_VARIABLE = "AGO_PASSWORD_RESTORE"

DEFAULT_PORTAL = "https://governmentofbc.maps.arcgis.com"

# A zipped File Geodatabase, which is what backup.py stores. append() must be
# told the format; it cannot work it out.
UPLOAD_FORMAT = "filegdb"

# The item type for Folder.add. This is a different setting from
# UPLOAD_FORMAT: the two APIs describe the same file with different values.
UPLOAD_ITEM_TYPE = ItemTypeEnum.FILE_GEODATABASE

# The temporary uploaded item is always deleted at the end, but if the run
# is killed part way it can be left behind. This title prefix makes it easy
# to find and recognise.
UPLOAD_TITLE_PREFIX = "RESTORE_SOURCE_"


def sha256_of_file(path):
    """SHA-256 of the file, computed the same way backup.py does. Read in
    blocks so the whole file is never held in memory."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def schema_fingerprint(layer_properties):
    """A comparable summary of one layer's schema.

    A COPY OF status.schema_fingerprint, ON PURPOSE. This file imports
    nothing from the rest of the repository, so a restore can be run from a
    folder that holds only this file and the artifact. The manifest's
    fingerprint was made by status.schema_fingerprint and is compared with
    the result of this one, so the two must stay identical.
    tests/test_restore.py checks that they give the same result.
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
# Safety checks
#
# These only use their arguments (no network, no credentials, no layer), so
# tests/test_restore.py can test every refusal.
# ---------------------------------------------------------------------------


def check_target_allowed(item_id, production, approved_by):
    """Refuse a production item unless --production and --approved-by are
    given.

    Called first, before credentials are read or anything is opened.

    Restoring a live layer is allowed, but it cannot happen through a typo
    in an item ID or a wrong line copied from the instructions: it needs the
    --production flag, a named approver, and typing the layer name back
    (see confirmation_phrase).
    """
    name = PRODUCTION_ITEMS.get(item_id)
    if name is None:
        return

    if not production:
        raise ValueError(
            f"Item {item_id} is the live {name} layer, and this run is not "
            f"authorised to touch it. A production restore discards every "
            f"edit made since the artifact was taken and cannot be undone, so "
            f"it needs the data owner's approval first. With that approval, "
            f"re-run with --production --approved-by \"<who approved it>\"."
        )

    if not approved_by or not approved_by.strip():
        raise ValueError(
            f"--production was given for the live {name} layer but "
            f"--approved-by was not. Name the person who approved this "
            f"restore; it is written into the log so that the record of who "
            f"authorised it survives the terminal window."
        )


def confirmation_phrase(item_id, production):
    """What the operator has to type to proceed.

    The item ID for a test copy, and "RESTORE <layer name>" for a production
    layer. The phrases are different on purpose: someone used to restoring
    test copies may type an item ID without thinking, and a different phrase
    makes them stop and read.
    """
    if item_id in PRODUCTION_ITEMS and production:
        return f"RESTORE {PRODUCTION_ITEMS[item_id]}"
    return item_id


def manifest_entry_for(manifest, artifact_name):
    """The manifest's record of one artifact, found by file name.

    backup.py writes one manifest for both layers, and each entry names its
    zip file. Finding the entry by file name means the operator does not
    have to say which layer the file is for.
    """
    layers = manifest.get("layers") or {}
    for layer_key, entry in layers.items():
        if entry.get("artifact") == artifact_name:
            return layer_key, entry

    known = ", ".join(sorted(
        str(entry.get("artifact")) for entry in layers.values()
    )) or "nothing"
    raise ValueError(
        f"The manifest does not mention '{artifact_name}'. It covers {known}. "
        f"Check that the manifest.json passed with --manifest came from the "
        f"same backup set as the artifact."
    )


def verify_artifact(fgdb_path, entry):
    """Prove the artifact is the one the manifest describes, before anything
    is deleted.

    A checksum mismatch means the file is incomplete, has been changed, or
    comes from a different backup set. There is no option to skip this
    check. If it fails, download the artifact again.
    """
    expected = entry.get("sha256")
    if not expected:
        raise ValueError(
            f"The manifest entry for '{entry.get('artifact')}' has no sha256, "
            f"so the artifact cannot be verified and must not be used. This "
            f"manifest was not written by backup.py."
        )

    actual = sha256_of_file(fgdb_path)
    if actual != expected:
        raise ValueError(
            f"{fgdb_path.name} does not match the manifest.\n"
            f"  manifest: {expected}\n"
            f"  file:     {actual}\n"
            f"The file is truncated, altered, or from a different backup set. "
            f"Nothing has been touched. Download the artifact again."
        )

    logger.info("Artifact verified against the manifest: %s", actual)


def compare_schema(current, expected):
    """Differences between two schema fingerprints, as readable lines.

    Used after the restore, so differences are reported, not enforced:
    stopping at that point would leave the layer empty, which is worse than
    any schema difference. check_schema_fits does the check that can stop a
    restore, before anything is deleted.
    """
    differences = []

    current_fields = {field["name"]: field["type"] for field in current["fields"]}
    expected_fields = {field["name"]: field["type"] for field in expected["fields"]}
    for name in sorted(set(expected_fields) - set(current_fields)):
        differences.append(f"field '{name}' is in the artifact and not in the layer")
    for name in sorted(set(current_fields) - set(expected_fields)):
        differences.append(f"field '{name}' is in the layer and not in the artifact")
    for name in sorted(set(current_fields) & set(expected_fields)):
        if current_fields[name] != expected_fields[name]:
            differences.append(
                f"field '{name}' is {current_fields[name]}, "
                f"the artifact recorded {expected_fields[name]}"
            )

    if current["domains"] != expected["domains"]:
        differences.append("the coded-value domains differ")
    if current["subtypes"] != expected["subtypes"]:
        differences.append("the subtypes differ")

    return differences


def fields_the_layer_is_missing(current, expected):
    """Fields the artifact carries that the target layer no longer has.

    This is the one schema difference that loses data without any error.
    `append` writes into the layer's existing fields, so a deleted field
    stays deleted and its values are not restored, while the run reports
    success. This was confirmed on a test copy.

    Separate from compare_schema because it runs at a different time: this
    runs before the delete and decides whether to stop; compare_schema runs
    afterwards and reports everything.
    """
    current_fields = {field["name"] for field in current["fields"]}
    return sorted(
        field["name"] for field in expected["fields"]
        if field["name"] not in current_fields
    )


def check_schema_fits(current, expected, accepted):
    """Stop before anything is deleted if the artifact will not fit the layer.

    If the layer is missing fields that the artifact has, the restore stops
    unless --accept-schema-difference was given. Restoring without those
    fields can be the right choice, but it has to be a conscious one.

    Usually the answer is a two-step restore: add the missing field back to
    the layer, then restore, and the artifact fills it again.
    """
    if not expected:
        logger.warning(
            "The manifest records no schema fingerprint, so whether the "
            "artifact fits this layer could not be checked before the delete."
        )
        return

    missing = fields_the_layer_is_missing(current, expected)
    if not missing:
        logger.info("Schema fits: the layer has every field the artifact carries")
        return

    named = ", ".join(f"'{name}'" for name in missing)
    if accepted:
        logger.warning(
            "The layer is missing %s, and --accept-schema-difference was "
            "given. Those columns will be empty after the restore. The values "
            "are in the artifact and are recoverable: re-add the field(s) and "
            "restore again.", named,
        )
        return

    raise ValueError(
        f"The layer is missing {named}, which the artifact carries.\n"
        f"A restore returns the data, not the schema: append writes into the "
        f"layer's existing schema, so those fields would stay missing and "
        f"their values would be silently dropped while the run reported "
        f"success.\n"
        f"Re-add the field(s) to the layer first, then restore - the artifact "
        f"repopulates them. If the columns are meant to stay gone, re-run "
        f"with --accept-schema-difference.\n"
        f"Nothing has been touched."
    )


# ---------------------------------------------------------------------------
# The operations
# ---------------------------------------------------------------------------


def connect_to_agol(portal):
    """Authenticate with the restore-only credentials.

    Stops with a clear message if either variable is missing. Otherwise the
    arcgis package would connect anonymously, and the later error would look
    like a permissions problem.
    """
    username = os.getenv(USERNAME_VARIABLE)
    password = os.getenv(PASSWORD_VARIABLE)
    if not username or not password:
        raise ValueError(
            f"{USERNAME_VARIABLE} and {PASSWORD_VARIABLE} must both be set. "
            f"This tool deliberately does not read the pipeline's own ArcGIS "
            f"Online credentials, so that a shell set up to run a backup "
            f"cannot run a restore. Set them for this session only."
        )
    return GIS(portal, username, password)


def open_layer(gis, item_id, layer_index):
    """The target layer, with a clear message if it is not reachable."""
    item = gis.content.get(item_id)
    if item is None:
        raise ValueError(
            f"Item {item_id} is not visible to this account. Either the ID is "
            f"wrong or the account signed in through {USERNAME_VARIABLE} has "
            f"no access to it."
        )
    try:
        return item, item.layers[layer_index]
    except IndexError:
        raise ValueError(
            f"Item {item_id} has {len(item.layers)} layer(s), so there is no "
            f"layer at index {layer_index}."
        )


def describe_layer(layer):
    """What the layer holds now, which is about to be replaced.

    The count is a live query, not the cached layer property, which the
    service marks as an estimate.
    """
    return {
        "feature_count": layer.query(where="1=1", return_count_only=True),
        "geometry_type": layer.properties.get("geometryType"),
        "supports_truncate": layer.properties.get("supportsTruncate"),
        "schema": schema_fingerprint(layer.properties),
    }


def delete_all_features(layer, chunk_size):
    """Empty the layer, in one call if the service will take it.

    truncate is not available on these services because sync is enabled, so
    this uses delete_features with a where clause that matches everything.
    On a test copy of the points layer (about 54,000 features) the single
    call took six seconds. It has not been tried at the size of the lines
    layer (about 142,000), so if it fails or times out, the chunked fallback
    below takes over. That fallback has not yet been needed in practice.

    return_delete_results is off: it would return one row per deleted
    feature. Instead the count is queried again afterwards, which checks
    what is actually left in the layer.
    """
    started = time.time()
    try:
        layer.delete_features(
            where="1=1", rollback_on_failure=True, return_delete_results=False
        )
    except Exception as exc:
        logger.warning(
            "The single delete_features call failed after %.0fs (%s). Falling "
            "back to deleting in chunks of %s.",
            time.time() - started, type(exc).__name__, f"{chunk_size:,}",
        )
        delete_in_chunks(layer, chunk_size)

    remaining = layer.query(where="1=1", return_count_only=True)
    if remaining:
        raise ValueError(
            f"The layer still holds {remaining:,} features after the delete. "
            f"It is now in a partly emptied state and must not be left there: "
            f"re-run the delete, or append the artifact back with "
            f"--append-only once it is empty."
        )
    return time.time() - started


def delete_in_chunks(layer, chunk_size):
    """Delete a batch of OBJECTIDs at a time, when the single delete call
    fails.

    The IDs are listed one by one rather than as a range ("OBJECTID between
    X and Y"). A range could cover far more features than intended if the
    IDs are not in order; a list deletes exactly those features.

    If a call reports success but the count does not go down, this stops
    rather than looping forever.
    """
    while True:
        before = layer.query(where="1=1", return_count_only=True)
        if not before:
            return

        response = layer.query(where="1=1", return_ids_only=True)
        object_ids = response.get("objectIds") if isinstance(response, dict) else response
        batch = sorted(object_ids or [])[:chunk_size]
        if not batch:
            raise ValueError(
                f"The layer reports {before:,} features but returned no "
                f"OBJECTIDs to delete. Stopping rather than looping."
            )

        logger.info(
            "Deleting %s features, OBJECTID %s to %s, %s remaining",
            f"{len(batch):,}", batch[0], batch[-1], f"{before:,}",
        )
        layer.delete_features(
            deletes=",".join(str(object_id) for object_id in batch),
            rollback_on_failure=True, return_delete_results=False,
        )

        if layer.query(where="1=1", return_count_only=True) >= before:
            raise ValueError(
                f"A chunked delete of {len(batch):,} features left the count "
                f"at {before:,}. The service is accepting the delete and not "
                f"applying it, so this has stopped rather than repeating. The "
                f"layer still holds its data."
            )


def upload_artifact(gis, fgdb_path):
    """Upload the artifact to ArcGIS Online as a temporary item, and return
    the item.

    This runs BEFORE the delete. append() reads its data from an uploaded
    item, so the upload is needed anyway. Doing it first means that if the
    upload fails, the layer has not been touched.

    Uses Folder.add rather than gis.content.add, which is deprecated in
    arcgis 2.3.0 and removed in 3.0.0. This repository pins 2.4.3, but this
    tool may be run later from an ArcGIS Pro environment with a newer
    arcgis version.

    The temporary item is the only thing this tool creates. The caller
    deletes it at the end.
    """
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    logger.info("Uploading %s to ArcGIS Online as a temporary item", fgdb_path.name)

    # No folder argument, which means the signed-in account's root folder.
    folder = gis.content.folders.get()
    if folder is None:
        raise ValueError(
            f"Could not open the root content folder for the account signed "
            f"in through {USERNAME_VARIABLE}. Nothing has been touched."
        )
    # Folder.add returns a job rather than the item; result() waits for it.
    upload = folder.add(
        item_properties=ItemProperties(
            title=f"{UPLOAD_TITLE_PREFIX}{stamp}",
            item_type=UPLOAD_ITEM_TYPE,
            snippet="Temporary upload for a layer restore. Safe to delete.",
        ),
        file=str(fgdb_path),
    ).result()
    logger.info("Uploaded as item %s", upload.id)
    return upload


def append_uploaded(layer, upload, feature_class, preserve_globalids):
    """Append the already-uploaded artifact into the empty layer.

    preserve_globalids asks the service to keep the GlobalIDs from the
    artifact. The REST API calls this preserveGlobalIds; the arcgis package
    calls it use_globalids. Whether the service actually keeps them has not
    been confirmed. Nothing in this project depends on GlobalIDs.

    OBJECTIDs are NOT kept: the restored features get new OBJECTIDs.
    """
    started = time.time()
    logger.info("Appending from '%s'", feature_class)
    layer.append(
        item_id=upload.id,
        upload_format=UPLOAD_FORMAT,
        source_table_name=feature_class,
        use_globalids=preserve_globalids,
        rollback=True,
    )
    return time.time() - started


def delete_upload(upload):
    """Delete the temporary uploaded item. Never fails the run.

    A leftover item is clutter, not damage. If it cannot be deleted, a
    warning says so, so someone can delete it by hand.
    """
    try:
        upload.delete()
        logger.info("Deleted the temporary upload item")
    except Exception as exc:
        logger.warning(
            "Could not delete the temporary upload item %s (%s). "
            "Delete it by hand from the account's content.",
            upload.id, type(exc).__name__,
        )


def verify_restore(layer, entry):
    """Check the layer against what the manifest says the artifact held.

    Differences are returned as a list, not raised as errors. By the time
    this runs the data is already back, so a difference is something for a
    person to look at. The extent is logged for information only.
    """
    findings = []

    expected_count = entry.get("exported_feature_count")
    actual_count = layer.query(where="1=1", return_count_only=True)
    if expected_count is None:
        findings.append("the manifest records no feature count to compare against")
    elif actual_count == expected_count:
        logger.info("Feature count matches the manifest: %s", f"{actual_count:,}")
    else:
        findings.append(
            f"the layer holds {actual_count:,} features and the artifact held "
            f"{expected_count:,}"
        )

    expected_schema = entry.get("schema_fingerprint")
    if expected_schema:
        differences = compare_schema(schema_fingerprint(layer.properties), expected_schema)
        if differences:
            findings.extend(differences)
        else:
            logger.info("Schema matches the manifest")
    else:
        findings.append("the manifest records no schema fingerprint to compare against")

    extent = layer.properties.get("extent", {})
    logger.info(
        "Extent now: xmin %s ymin %s xmax %s ymax %s",
        extent.get("xmin"), extent.get("ymin"), extent.get("xmax"), extent.get("ymax"),
    )
    return findings


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def parse_arguments(argv):
    parser = argparse.ArgumentParser(
        description=(
            "Restore one hosted feature layer from a backup artifact. Run by a "
            "person, after the data owner has approved it. Describes what it "
            "would do and stops unless --execute is given."
        )
    )
    parser.add_argument("--item-id", required=True, help="The ArcGIS Online item to restore into.")
    parser.add_argument(
        "--layer-index", required=True, type=int,
        help="Which layer of that item. 0 for both of this project's services.",
    )
    parser.add_argument(
        "--fgdb", required=True,
        help="Path to the downloaded .gdb.zip artifact on this machine.",
    )
    parser.add_argument(
        "--manifest", default=None,
        help="Path to manifest.json (default: the copy beside the artifact).",
    )
    parser.add_argument("--portal", default=DEFAULT_PORTAL, help=f"Default: {DEFAULT_PORTAL}")
    parser.add_argument(
        "--feature-class", default=None,
        help=(
            "The feature class inside the geodatabase. Taken from the manifest "
            "unless given; the export names it with a GUID, so never guess it."
        ),
    )
    parser.add_argument(
        "--chunk-size", type=int, default=2000,
        help="Features per call if the single delete fails and it falls back to chunks.",
    )
    parser.add_argument(
        "--no-preserve-globalids", action="store_true",
        help="Append without asking the service to keep the source GlobalIDs.",
    )
    parser.add_argument(
        "--accept-schema-difference", action="store_true",
        help=(
            "Proceed even though the layer is missing fields the artifact "
            "carries. Those columns come back empty. Normally the answer is "
            "to re-add the field and restore, which repopulates it."
        ),
    )
    parser.add_argument(
        "--append-only", action="store_true",
        help=(
            "Skip the delete and append into the layer as it stands. For "
            "retrying after an append failed and left the layer empty."
        ),
    )
    parser.add_argument(
        "--execute", action="store_true",
        help="Actually do it. Without this, the run describes and stops.",
    )
    parser.add_argument(
        "--production", action="store_true",
        help="Required to address one of the live production items.",
    )
    parser.add_argument(
        "--approved-by", default=None,
        help="Who approved this restore. Required with --production, and logged.",
    )
    return parser.parse_args(argv)


def confirm(phrase):
    """Block until the operator types the phrase back, or refuse.

    Not a simple y/n. The phrase names what is being restored, so the
    operator has to read which layer this run is about.
    """
    print(f"\nType {phrase} to proceed, or anything else to stop: ", end="", flush=True)
    try:
        typed = input().strip()
    except EOFError:
        raise ValueError(
            "There is no terminal to confirm on. This tool is run by a person "
            "and has no unattended mode."
        )
    if typed != phrase:
        raise ValueError("Not confirmed. Nothing has been changed.")


def main(argv=None):
    arguments = parse_arguments(argv)
    logging.basicConfig(
        level="INFO", format="%(asctime)s %(levelname)-7s %(message)s",
    )
    logging.getLogger("arcgis").setLevel(logging.WARNING)

    try:
        # First, before credentials are read or anything is opened.
        check_target_allowed(arguments.item_id, arguments.production, arguments.approved_by)

        fgdb_path = Path(arguments.fgdb)
        if not fgdb_path.is_file():
            raise ValueError(f"No artifact at {fgdb_path}.")
        manifest_path = (
            Path(arguments.manifest) if arguments.manifest
            else fgdb_path.parent / "manifest.json"
        )
        if not manifest_path.is_file():
            raise ValueError(
                f"No manifest at {manifest_path}. Every backup set has one "
                f"beside its artifacts; pass it with --manifest if it is "
                f"somewhere else. Without it the artifact cannot be verified, "
                f"and an unverified artifact is not something to empty a layer "
                f"for."
            )

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{manifest_path} is not readable as JSON ({exc}). It is "
                f"damaged or is not a backup manifest, and either way the "
                f"artifact beside it cannot be verified."
            )
        layer_key, entry = manifest_entry_for(manifest, fgdb_path.name)
        verify_artifact(fgdb_path, entry)
        feature_class = arguments.feature_class or entry.get("feature_class")
        if not feature_class:
            raise ValueError(
                "The manifest entry has no feature_class and --feature-class "
                "was not given. The exported geodatabase names it with a GUID, "
                "so it has to come from one of the two rather than be guessed."
            )

        gis = connect_to_agol(arguments.portal)
        item, layer = open_layer(gis, arguments.item_id, arguments.layer_index)
        current = describe_layer(layer)

        logger.info("Restore plan")
        logger.info("  target        %s (%s), layer %s", item.title, arguments.item_id,
                    arguments.layer_index)
        logger.info("  holds now     %s features, %s", f"{current['feature_count']:,}",
                    current["geometry_type"])
        logger.info("  artifact      %s (%s in the manifest)", fgdb_path.name, layer_key)
        logger.info("  taken         %s", entry.get("exported_utc"))
        logger.info("  will restore  %s features from '%s'",
                    f"{entry.get('exported_feature_count', 0):,}", feature_class)
        logger.info("  method        %s then append",
                    "append only (delete skipped)" if arguments.append_only
                    else "delete_features(1=1)")
        if current["supports_truncate"]:
            logger.info("  note          this layer reports supportsTruncate: true, so "
                        "sync is off here - production has it on")
        if arguments.production:
            logger.info("  PRODUCTION    approved by %s", arguments.approved_by)

        # Before the confirmation as well as before the delete, so a restore
        # that cannot work says so straight away.
        check_schema_fits(
            current["schema"], entry.get("schema_fingerprint"),
            arguments.accept_schema_difference,
        )

        if not arguments.execute:
            logger.info(
                "Described only. Nothing has been changed. Add --execute to do it."
            )
            return 0

        logger.warning(
            "This will delete %s features. Every edit made since %s will be lost.",
            f"{current['feature_count']:,}", entry.get("exported_utc"),
        )
        confirm(confirmation_phrase(arguments.item_id, arguments.production))

        started = time.time()
        delete_seconds = 0.0

        # Upload first. If it fails, the layer still has all its data.
        upload = upload_artifact(gis, fgdb_path)
        try:
            if arguments.append_only:
                logger.info("Skipping the delete, as asked")
            else:
                delete_seconds = delete_all_features(layer, arguments.chunk_size)
                logger.info("Layer emptied in %.1f minutes", delete_seconds / 60)

            try:
                append_seconds = append_uploaded(
                    layer, upload, feature_class,
                    preserve_globalids=not arguments.no_preserve_globalids,
                )
            except Exception:
                # The most serious failure: the layer has been emptied and the
                # data did not go back in. Say clearly what state it is in
                # and how to retry.
                logger.error(
                    "THE APPEND FAILED AND THE LAYER IS EMPTY. The artifact is "
                    "intact at %s. Retry the append alone with the same command "
                    "plus --append-only; do not re-run the delete.", fgdb_path,
                )
                raise
        finally:
            delete_upload(upload)

        logger.info("Append finished in %.1f minutes", append_seconds / 60)

        # Open the layer again rather than reusing the old object. A
        # FeatureLayer keeps the properties it had when it was opened, so the
        # old object would still show the schema and extent from before the
        # restore.
        _, refreshed = open_layer(gis, arguments.item_id, arguments.layer_index)
        findings = verify_restore(refreshed, entry)
        total = time.time() - started
        logger.info(
            "Restore complete in %.1f minutes (delete %.1f, append %.1f)",
            total / 60, delete_seconds / 60, append_seconds / 60,
        )
        if findings:
            logger.warning("The restore finished, and these need looking at:")
            for finding in findings:
                logger.warning("  %s", finding)
            return 1
        logger.info("Everything checked matches the manifest.")
        return 0

    except ValueError as refusal:
        # Every planned stop in this file raises ValueError with a message
        # written for the operator, so only the message is shown.
        logger.error("%s", refusal)
        return 1
    except Exception as exc:
        # Any other error: show its type and message, without a full
        # traceback.
        logger.error("%s: %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())

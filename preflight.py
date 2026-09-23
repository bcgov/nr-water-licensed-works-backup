"""Preflight checks for the Water Licensed Works backup pipeline.

Answers one question: can this environment run the pipeline, and are the
facts about the layers that the code relies on still true?

Run it by hand: after changing credentials, after an ArcGIS Online upgrade,
when a new maintainer sets up their machine, and as the first step when
looking into a SYSTEM_FAIL.

    python preflight.py
    python preflight.py --config path/to/test_config.yml

Read-only in ArcGIS Online. It signs in, reads layer definitions and runs
count and extent queries. It does not export, and creates nothing in
ArcGIS Online. In object storage it writes and then deletes one small test
file under this project's prefix, which is the only way to prove the
credentials can write.

Needs config.yml and the five environment variables in REQUIRED_ENV.
Exits 0 if every required check passed, 1 if any failed.

It never prints a secret or the ArcGIS Online username, only whether each
setting is present and what each check found. It is still best run on your
own machine, because error details can be more revealing there.
"""

import argparse
import datetime
import json
import logging
import os
import sys
import time
from dataclasses import dataclass

import boto3
import yaml
from arcgis.features import FeatureLayerCollection
from arcgis.gis import GIS
from botocore.exceptions import ClientError

DEFAULT_CONFIG_PATH = "config.yml"

REQUIRED_ENV = [
    "S3_NRS_ENDPOINT",
    "S3_GSS_GEODRIVE_KEY_ID",
    "S3_GSS_GEODRIVE_SECRET_KEY",
    "AGO_USERNAME_WINS",
    "AGO_PASSWORD_WINS",
]

# What the two layers are expected to look like. These are facts to check,
# not settings, so they are here rather than in config.yml. If one of them no
# longer matches, find out why before changing code to fit.
EXPECTED_LAYER_FACTS = {
    "lines": {
        "geometry_type": "esriGeometryPolyline",
        "fields": ["OBJECTID", "TWRK_TAG", "FEATURE_CODE", "DISPLAY_COLOUR",
                   "GlobalID", "Shape__Length"],
        "domain_coded_values": 15,
        "subtypes": 14,
    },
    "points": {
        "geometry_type": "esriGeometryPoint",
        "fields": ["OBJECTID", "TWRK_TAG", "FEATURE_CODE", "GlobalID"],
        "domain_coded_values": 10,
        "subtypes": 10,
    },
}

EXPECTED_WKID = 3005

# The spatial grid rectangle in config.yml (checks.spatial_grid) is also used
# here as a generous outline of British Columbia, to find features far
# outside the province. Reading it from config.yml keeps preflight and
# checks.py using the same bounds.

# A full grid at 50 km is 1,020 queries per layer. Preflight only needs to
# confirm that the grid queries work, so it uses larger cells: 72 cells,
# about 13 seconds per layer.
PREFLIGHT_CELL_SIZE_METRES = 200000

# Two point records known to be outside BC, waiting for the data owner's team
# to correct them. Only read here, never edited. Once they are corrected (the
# report shows "now fall inside BC" or "no longer present"), this constant
# and check_known_bad_records can be removed.
KNOWN_BAD_POINT_OBJECTIDS = [150984, 150985]

# The layers can be edited while preflight runs, and each count is a separate
# query. A difference of a feature or two is an edit in progress; a larger
# difference means the geometry filter is wrong. Same value as in checks.py.
LIVE_EDIT_TOLERANCE = 5

# Finds features with no geometry. Same as checks.NULL_GEOMETRY_WHERE, copied
# rather than imported so that preflight does not depend on the pipeline code
# it is checking.
NULL_GEOMETRY_WHERE = "Shape IS NULL"

logger = logging.getLogger("preflight")


@dataclass
class Result:
    """One line of the preflight report.

    status is OK (as expected), INFO (a measurement, nothing to pass or
    fail), WARN (not as expected, but the pipeline can still run) or FAIL
    (the pipeline cannot be trusted until this is fixed).
    """

    name: str
    status: str
    detail: str


def load_config(path):
    """Read config.yml. Everything the pipeline is told lives in there."""
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def count_in_envelope(layer, bounds, wkid, spatial_rel="esriSpatialRelIntersects"):
    """Count the features touching a rectangle.

    Every envelope query here goes through this one function, because the
    filter is easy to get wrong: the geometry must be a JSON *string* inside
    the filter, and inSR must give the rectangle's spatial reference. If
    either is wrong, the query returns a believable but wrong number instead
    of an error.
    """
    envelope = {
        "xmin": bounds["xmin"], "ymin": bounds["ymin"],
        "xmax": bounds["xmax"], "ymax": bounds["ymax"],
        "spatialReference": {"wkid": wkid},
    }
    return layer.query(
        where="1=1",
        geometry_filter={
            "geometry": json.dumps(envelope),
            "geometryType": "esriGeometryEnvelope",
            "spatialRel": spatial_rel,
            "inSR": wkid,
        },
        return_count_only=True,
    )


def check_environment_variables():
    """Report which required variables are set. Presence only, never values."""
    results = []
    for name in REQUIRED_ENV:
        if os.getenv(name):
            results.append(Result(f"env {name}", "OK", "set"))
        else:
            results.append(Result(
                f"env {name}", "FAIL",
                "not set. The five variables in REQUIRED_ENV must all be "
                "present; on a developer machine they mirror the GitHub "
                "Actions secrets of the same name.",
            ))
    return results


def connect_to_agol(config):
    """Authenticate and return the GIS. Raises if the credentials are refused."""
    return GIS(
        config["agol"]["url"],
        os.getenv("AGO_USERNAME_WINS"),
        os.getenv("AGO_PASSWORD_WINS"),
    )


def check_export_rights(gis, item, layer_key):
    """Can this account export this item to a File Geodatabase?

    Two ways to be allowed: own the item, or have 'Allow others to export to
    different formats' enabled on it - which is what puts Extract in the
    service capabilities. Export also creates a temporary item in the
    account's own content, so it needs the createItem privilege too.
    """
    results = []

    # Neither item.owner nor the username is printed; only whether they
    # match.
    is_owner = item.owner == gis.users.me.username
    capabilities = str(item.layers[0].properties.get("capabilities", ""))
    can_extract = "Extract" in capabilities
    can_create_items = "portal:user:createItem" in gis.users.me.privileges

    if is_owner or can_extract:
        results.append(Result(
            f"{layer_key} export rights", "OK",
            f"owner={is_owner}, Extract capability={can_extract}",
        ))
    else:
        results.append(Result(
            f"{layer_key} export rights", "FAIL",
            "this account neither owns the item nor has Extract on the "
            "service. Ask the item owner to enable 'Allow others to export "
            "to different formats' on the item.",
        ))

    if can_create_items:
        results.append(Result(f"{layer_key} createItem privilege", "OK", "present"))
    else:
        results.append(Result(
            f"{layer_key} createItem privilege", "FAIL",
            "export() creates a temporary item in this account's content and "
            "cannot run without portal:user:createItem.",
        ))

    export_formats = str(
        FeatureLayerCollection.fromitem(item).properties.get("supportedExportFormats", "")
    )
    if "filegdb" in export_formats:
        results.append(Result(f"{layer_key} filegdb export format", "OK", "supported"))
    else:
        results.append(Result(
            f"{layer_key} filegdb export format", "FAIL",
            f"'filegdb' missing from supportedExportFormats ({export_formats}). "
            "FGDB is the only format that preserves domains and subtypes.",
        ))

    return results


def check_layer_facts(item, layer_key):
    """Check the layer definition against what the code expects."""
    results = []
    layer = item.layers[0]
    properties = layer.properties
    expected = EXPECTED_LAYER_FACTS[layer_key]

    # The restore tool deletes all features and then appends from the backup,
    # so append must be available.
    if properties.get("supportsAppend"):
        results.append(Result(f"{layer_key} supportsAppend", "OK", "true"))
    else:
        results.append(Result(
            f"{layer_key} supportsAppend", "FAIL",
            "append is unavailable, so restore/restore_layer.py cannot "
            "restore this layer. The restore procedure needs to be revisited.",
        ))

    # Expected to be false, because sync is enabled on the service. If it
    # becomes true, nothing breaks, but it is worth knowing.
    if properties.get("supportsTruncate"):
        results.append(Result(
            f"{layer_key} supportsTruncate", "WARN",
            "true, but it is expected to be false because sync is enabled. "
            "Sync may have been turned off on the service.",
        ))
    else:
        results.append(Result(f"{layer_key} supportsTruncate", "OK", "false, as expected"))

    if properties.get("supportsRollbackOnFailureParameter"):
        results.append(Result(f"{layer_key} rollback on failure", "OK", "supported"))
    else:
        results.append(Result(
            f"{layer_key} rollback on failure", "WARN",
            "not supported; a partially applied restore could not be rolled back.",
        ))

    # syncEnabled is set on the service, not on the layer, so it is read
    # from the service definition.
    service = FeatureLayerCollection.fromitem(item).properties
    results.append(Result(
        f"{layer_key} syncEnabled", "INFO",
        f"{bool(service.get('syncEnabled'))} (service level)",
    ))
    results.append(Result(
        f"{layer_key} capabilities", "INFO", str(properties.get("capabilities", "")),
    ))

    geometry_type = properties.get("geometryType")
    if geometry_type == expected["geometry_type"]:
        results.append(Result(f"{layer_key} geometry type", "OK", geometry_type))
    else:
        results.append(Result(
            f"{layer_key} geometry type", "FAIL",
            f"{geometry_type}, expected {expected['geometry_type']}.",
        ))

    field_names = [field["name"] for field in properties.get("fields", [])]
    if field_names == expected["fields"]:
        results.append(Result(
            f"{layer_key} field list", "OK", f"{len(field_names)} fields, unchanged",
        ))
    else:
        results.append(Result(
            f"{layer_key} field list", "FAIL",
            f"{field_names} does not match the expected {expected['fields']}. "
            "A schema change fails the check rules from day one and would "
            "also change the FGDB artifact.",
        ))

    coded_value_count = 0
    domain_name = None
    for field in properties.get("fields", []):
        domain = field.get("domain")
        if domain and domain.get("type") == "codedValue":
            domain_name = domain.get("name")
            coded_value_count = len(domain.get("codedValues", []))
    if coded_value_count == expected["domain_coded_values"]:
        results.append(Result(
            f"{layer_key} domain coded values", "OK",
            f"{domain_name}: {coded_value_count}",
        ))
    else:
        results.append(Result(
            f"{layer_key} domain coded values", "WARN",
            f"{domain_name}: {coded_value_count}, expected "
            f"{expected['domain_coded_values']}. A new works type may have "
            "been added - confirm with the data owner.",
        ))

    subtype_count = len(properties.get("types", []))
    if subtype_count == expected["subtypes"]:
        results.append(Result(f"{layer_key} subtypes", "OK", str(subtype_count)))
    else:
        results.append(Result(
            f"{layer_key} subtypes", "WARN",
            f"{subtype_count}, expected {expected['subtypes']}.",
        ))

    wkid = properties.get("extent", {}).get("spatialReference", {}).get("latestWkid")
    if wkid == EXPECTED_WKID:
        results.append(Result(f"{layer_key} spatial reference", "OK", f"BC Albers ({wkid})"))
    else:
        results.append(Result(
            f"{layer_key} spatial reference", "FAIL",
            f"wkid {wkid}, expected {EXPECTED_WKID}. Every distance threshold "
            "in config.yml is in BC Albers metres.",
        ))

    # No editFieldsInfo means editor tracking is off, so the layer has no
    # last_edited_user / last_edited_date fields.
    editor_tracking_on = properties.get("editFieldsInfo") is not None
    results.append(Result(
        f"{layer_key} editor tracking", "INFO",
        "ON - a check on who edited what could now be added"
        if editor_tracking_on else "off",
    ))

    # This setting only controls whether new features may be saved without a
    # shape. Features with no geometry can still exist either way; they are
    # counted separately in check_live_counts_and_extent.
    if properties.get("enableNullGeometry"):
        results.append(Result(
            f"{layer_key} enableNullGeometry", "WARN",
            "true, so new features may now be saved with no shape. The check "
            "job reports any it finds.",
        ))
    else:
        results.append(Result(f"{layer_key} enableNullGeometry", "OK", "false, as expected"))

    last_edit = properties.get("editingInfo", {}).get("lastEditDate")
    if last_edit:
        when = datetime.datetime.fromtimestamp(
            last_edit / 1000, datetime.timezone.utc
        ).isoformat()
        results.append(Result(f"{layer_key} lastEditDate", "INFO", when))

    return results


def check_live_counts_and_extent(item, layer_key, grid):
    """Live counts, extent, features with no geometry, and features outside
    BC. Live queries only: the cached count and extent are estimates."""
    results = []
    layer = item.layers[0]

    feature_count = layer.query(where="1=1", return_count_only=True)
    results.append(Result(f"{layer_key} live feature count", "INFO", f"{feature_count:,}"))

    extent = layer.query(where="1=1", return_extent_only=True).get("extent", {})
    results.append(Result(
        f"{layer_key} live extent", "INFO",
        f"xmin={extent.get('xmin'):,.0f} ymin={extent.get('ymin'):,.0f} "
        f"xmax={extent.get('xmax'):,.0f} ymax={extent.get('ymax'):,.0f}",
    ))

    inside = count_in_envelope(layer, grid, grid["wkid"])
    outside = count_in_envelope(
        layer, grid, grid["wkid"], spatial_rel="esriSpatialRelDisjoint"
    )

    # Counted separately, because a feature with no geometry is in the layer
    # total but is neither inside nor outside any rectangle. Without this it
    # would look like the geometry filter had lost a feature.
    null_geometry = layer.query(where=NULL_GEOMETRY_WHERE, return_count_only=True)
    if null_geometry:
        named = layer._con.post(f"{layer.url}/query", {
            "f": "json", "where": NULL_GEOMETRY_WHERE,
            "returnIdsOnly": "true", "returnGeometry": "false",
        }).get("objectIds") or []
        results.append(Result(
            f"{layer_key} features with no geometry", "WARN",
            f"{null_geometry:,} feature(s) have no geometry at all - OBJECTID "
            f"{', '.join(str(object_id) for object_id in sorted(named)[:10])}. "
            "They do not appear on any map. The check job reports them too.",
        ))
    else:
        results.append(Result(
            f"{layer_key} features with no geometry", "OK", "none",
        ))

    # Sanity check. A broken geometry filter can return a believable but
    # wrong number (it once returned 52,986 of 53,986 features). Every
    # feature with a geometry is either inside or outside the rectangle, so
    # the two counts must add up to the features that have a geometry, give
    # or take an edit made during the run.
    features_with_geometry = feature_count - null_geometry
    drift = abs((inside + outside) - features_with_geometry)
    if drift > LIVE_EDIT_TOLERANCE:
        results.append(Result(
            f"{layer_key} extent sanity", "FAIL",
            f"geometry filter is not returning a partition: inside {inside:,} "
            f"+ outside {outside:,} is {drift:,} away from the "
            f"{features_with_geometry:,} features that have a geometry "
            f"({feature_count:,} in the layer, {null_geometry:,} with none). "
            "Too large to be a concurrent edit, so do not trust either number.",
        ))
    elif drift:
        results.append(Result(
            f"{layer_key} features outside BC", "INFO",
            f"{outside:,} outside; counts moved by {drift} during the run, "
            "which is editing in progress rather than a problem",
        ))
    elif outside == 0:
        results.append(Result(
            f"{layer_key} features outside BC", "OK",
            "none - the extent sits inside the province",
        ))
    else:
        results.append(Result(
            f"{layer_key} features outside BC", "WARN",
            f"{outside:,} feature(s) fall outside the BC envelope. They make "
            "the layer's extent much larger than BC, and the check job "
            "reports them as features outside British Columbia.",
        ))

    return results


def check_known_bad_records(item, layer_key, grid):
    """Have the two known bad point records been corrected yet?

    Only reads them; GeoBC does not edit this data. Remove this check once
    they are corrected.
    """
    if layer_key != "points":
        return []

    where = f"OBJECTID IN ({', '.join(str(oid) for oid in KNOWN_BAD_POINT_OBJECTIDS)})"
    features = item.layers[0].query(
        where=where, out_fields="OBJECTID", return_geometry=True
    ).features

    still_outside = [
        feature.attributes["OBJECTID"]
        for feature in features
        if not (grid["xmin"] <= feature.geometry["x"] <= grid["xmax"]
                and grid["ymin"] <= feature.geometry["y"] <= grid["ymax"])
    ]

    if not features:
        return [Result(
            "points known bad records", "OK",
            f"OBJECTIDs {KNOWN_BAD_POINT_OBJECTIDS} no longer present",
        )]
    if still_outside:
        return [Result(
            "points known bad records", "WARN",
            f"OBJECTIDs {still_outside} are still outside BC and waiting to "
            "be corrected by the data owner's team.",
        )]
    return [Result(
        "points known bad records", "OK",
        f"OBJECTIDs {KNOWN_BAD_POINT_OBJECTIDS} now fall inside BC",
    )]


def check_spatial_grid(item, layer_key, grid):
    """Do the spatial grid queries used by the check job still work?

    The grid is a set of rectangles over BC, with one count query per cell.
    This uses larger cells than the check job (see
    PREFLIGHT_CELL_SIZE_METRES), because it only needs to confirm that the
    queries work.

    The cells cover the grid rectangle exactly, so their counts must add up
    to one count over the whole rectangle. For points they match exactly. A
    line that crosses a cell edge is counted in both cells, so lines come out
    slightly higher (about 0.5% at 50 km). Anything beyond the allowed
    tolerance means the geometry filter is wrong.
    """
    results = []
    layer = item.layers[0]
    tolerance_percent = grid["max_sum_overcount_percent"]

    cells = []
    x = grid["xmin"]
    while x < grid["xmax"]:
        y = grid["ymin"]
        while y < grid["ymax"]:
            cells.append({
                "xmin": x, "ymin": y,
                "xmax": x + PREFLIGHT_CELL_SIZE_METRES,
                "ymax": y + PREFLIGHT_CELL_SIZE_METRES,
            })
            y += PREFLIGHT_CELL_SIZE_METRES
        x += PREFLIGHT_CELL_SIZE_METRES

    started = time.time()
    counts = [count_in_envelope(layer, cell, grid["wkid"]) for cell in cells]
    elapsed = time.time() - started

    total_in_envelope = count_in_envelope(layer, grid, grid["wkid"])
    cell_sum = sum(counts)
    populated = [count for count in counts if count > 0]

    results.append(Result(
        f"{layer_key} spatial grid", "INFO",
        f"{len(populated)}/{len(cells)} cells populated at "
        f"{PREFLIGHT_CELL_SIZE_METRES // 1000} km, {elapsed:.0f}s "
        f"({elapsed / len(cells):.2f}s per query)",
    ))

    if not populated:
        results.append(Result(
            f"{layer_key} spatial grid sum", "FAIL",
            "every cell came back empty, so the grid envelope in "
            "checks.spatial_grid does not cover the data at all.",
        ))
        return results

    overcount = cell_sum - total_in_envelope
    overcount_percent = 100.0 * overcount / total_in_envelope
    if overcount < 0:
        results.append(Result(
            f"{layer_key} spatial grid sum", "FAIL",
            f"cells total {cell_sum:,} but the whole envelope holds "
            f"{total_in_envelope:,}. The cells tile the envelope, so they "
            "cannot come to less than it. The geometry filter is wrong.",
        ))
    elif overcount_percent > tolerance_percent:
        results.append(Result(
            f"{layer_key} spatial grid sum", "FAIL",
            f"cells total {cell_sum:,} against {total_in_envelope:,} in the "
            f"envelope, {overcount_percent:.2f}% over the "
            f"{tolerance_percent}% allowed by max_sum_overcount_percent. "
            "Too much to be boundary-crossing features.",
        ))
    else:
        results.append(Result(
            f"{layer_key} spatial grid sum", "OK",
            f"cells total {cell_sum:,} against {total_in_envelope:,} in the "
            f"envelope ({overcount_percent:+.2f}%, within {tolerance_percent}%)",
        ))
    return results


def check_object_storage(config):
    """Prove the credentials can write under the project prefix, and report
    whether bucket versioning is on."""
    results = []
    bucket = config["storage"]["bucket"]
    prefix = config["storage"]["prefix"]

    # endpoint_url must be passed: this is NRS object storage, not AWS, and
    # without it boto3 tries to reach AWS.
    client = boto3.client(
        "s3",
        endpoint_url=os.getenv("S3_NRS_ENDPOINT"),
        aws_access_key_id=os.getenv("S3_GSS_GEODRIVE_KEY_ID"),
        aws_secret_access_key=os.getenv("S3_GSS_GEODRIVE_SECRET_KEY"),
    )

    try:
        versioning = client.get_bucket_versioning(Bucket=bucket).get("Status")
    except ClientError as exc:
        versioning = None
        results.append(Result(
            "bucket versioning", "WARN",
            f"could not be read ({exc.response['Error'].get('Code')}). "
            "Versioning is what makes a deleted backup recoverable.",
        ))
    if versioning == "Enabled":
        results.append(Result("bucket versioning", "OK", "Enabled"))
    elif versioning is not None:
        results.append(Result(
            "bucket versioning", "WARN",
            f"{versioning}. Without versioning, a deleted backup cannot be "
            "recovered.",
        ))

    # Versioning only helps for as long as old versions are kept, which the
    # bucket's lifecycle rule decides.
    try:
        rules = client.get_bucket_lifecycle_configuration(Bucket=bucket).get("Rules", [])
        expiry_days = [
            rule["NoncurrentVersionExpiration"]["NoncurrentDays"]
            for rule in rules
            if "NoncurrentVersionExpiration" in rule
        ]
        if expiry_days:
            results.append(Result(
                "noncurrent version expiry", "INFO",
                f"{min(expiry_days)} days - a deleted object is recoverable "
                "only within that window",
            ))
    except ClientError:
        # A missing or unreadable lifecycle policy is not a failure.
        pass

    # Round-trip a small object under this project's prefix and nowhere else.
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"{prefix}_preflight_{stamp}.txt"
    body = b"preflight round trip - safe to delete"
    try:
        client.put_object(Bucket=bucket, Key=key, Body=body)
        head = client.head_object(Bucket=bucket, Key=key)
        fetched = client.get_object(Bucket=bucket, Key=key)["Body"].read()
        if head["ContentLength"] == len(body) and fetched == body:
            results.append(Result("storage round trip", "OK", "put, head and get match"))
        else:
            results.append(Result(
                "storage round trip", "FAIL",
                "the object came back different from what was written.",
            ))
        client.delete_object(Bucket=bucket, Key=key)
        results.append(Result("storage delete", "OK", "test object removed"))
    except ClientError as exc:
        results.append(Result(
            "storage round trip", "FAIL",
            f"{exc.response['Error'].get('Code')} writing under {prefix}. "
            "Check the endpoint and key pair.",
        ))

    return results


def report(results):
    """Print the report and return the process exit code."""
    width = max(len(result.name) for result in results)
    for result in results:
        logger.info("%-6s %-*s  %s", result.status, width, result.name, result.detail)

    failures = [result for result in results if result.status == "FAIL"]
    warnings = [result for result in results if result.status == "WARN"]
    logger.info(
        "%d checks: %d FAIL, %d WARN", len(results), len(failures), len(warnings)
    )
    if failures:
        logger.info("Preflight failed. Do not build on these assumptions:")
        for failure in failures:
            logger.info("  %s: %s", failure.name, failure.detail)
        return 1
    return 0


def parse_arguments(argv):
    parser = argparse.ArgumentParser(
        description="Check this environment can run the pipeline. Read-only."
    )
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG_PATH,
        help=(
            "Path to the configuration file (default: config.yml). Use a "
            "separate file to check test copies of the layers."
        ),
    )
    return parser.parse_args(argv)


def main(argv=None):
    config = load_config(parse_arguments(argv).config)
    logging.basicConfig(
        level=config.get("logging", {}).get("level", "INFO"), format="%(message)s"
    )
    # The arcgis package logs every portal call at INFO, which would hide the
    # report.
    logging.getLogger("arcgis").setLevel(logging.WARNING)

    results = check_environment_variables()
    if any(result.status == "FAIL" for result in results):
        logger.info("Required environment variables are missing; stopping here.")
        return report(results)

    try:
        gis = connect_to_agol(config)
        results.append(Result("AGOL authentication", "OK", config["agol"]["url"]))
    except Exception as exc:
        # No exception message and no username: the text of a sign-in error
        # can include credentials.
        results.append(Result(
            "AGOL authentication", "FAIL",
            f"could not sign in ({type(exc).__name__}). Check AGO_USERNAME_WINS "
            "and AGO_PASSWORD_WINS, and that the account is not locked.",
        ))
        return report(results)

    grid = config["checks"]["spatial_grid"]
    for layer_key, layer_config in config["layers"].items():
        item = gis.content.get(layer_config["item_id"])
        if item is None:
            results.append(Result(
                f"{layer_key} item", "FAIL",
                f"item_id in config.yml is not visible to this account. "
                f"Confirm the ID and that the account is in the sharing group.",
            ))
            continue
        results.append(Result(f"{layer_key} item", "OK", layer_config["name"]))
        results.extend(check_export_rights(gis, item, layer_key))
        results.extend(check_layer_facts(item, layer_key))
        results.extend(check_live_counts_and_extent(item, layer_key, grid))
        results.extend(check_known_bad_records(item, layer_key, grid))
        results.extend(check_spatial_grid(item, layer_key, grid))

    results.extend(check_object_storage(config))
    return report(results)


if __name__ == "__main__":
    sys.exit(main())

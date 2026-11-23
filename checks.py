"""Daily integrity checks on the WATER_LICENSED_WORKS hosted feature layers.

Runs every evening, after the day's editing and before the nightly push to
the staging database. One run measures both layers with live queries,
compares the measurements with earlier runs, and returns a CheckResult whose
status is one of PASS, BASELINE, WARN, DATA_FAIL or SYSTEM_FAIL.

    python run_checks.py

Read-only with respect to the production feature layers. This module signs
in, reads layer definitions and runs count, extent, statistic and envelope
queries. It never deletes, adds, updates, calculates or truncates a feature,
and it has no restore code. A failed check sends an alert and does nothing
else. Restoring is a manual decision made by the data owner.

It also reports "validity findings": records that cannot be right on any
day, such as a feature outside British Columbia. These are listed in the
run's details but do not change its status, so a known bad record does not
block monthly promotion while it waits to be corrected. See the "Validity
findings" section below.

How this module is organised:

- run_checks(config) can be called from outside this repository (for
  example by the nightly staging script, if it is ever changed to run the
  checks before it pushes - "Phase 2"). So nothing here assumes GitHub
  Actions, and nothing imports arcpy.

- This module must not import backup.py, which needs pyogrio (GDAL) to read
  File Geodatabases. Helpers both jobs need are in status.py instead.

- Every ArcGIS Online call is in one of the small query functions near the
  top. Each one runs a query and returns a plain Python value. The rule
  functions further down only work with those plain values, never with
  arcgis objects, which is what lets tests/test_checks.py test every rule
  with hand-written data.

Needs config.yml, the AGOL credentials and the object storage credentials.
"""

import datetime
import hashlib
import json
import logging
import math
import os
import statistics
import time
from dataclasses import dataclass

from arcgis.gis import GIS

import storage
# Shared with backup.py, which cannot be imported here (see the module
# docstring).
from status import (
    local_date_stamp,
    resolve_code_version,
    safe_reason,
    schema_fingerprint,
    utc_now,
    utc_stamp,
)

logger = logging.getLogger("checks")

# Increase this if the structure of a metrics file changes, so a later reader
# can tell an older file from a broken one.
METRICS_VERSION = 1

# Results of earlier runs that are safe to compare against. DATA_FAIL is left
# out on purpose: if today were compared against a day with a mass deletion,
# the deletion would look normal and the alert would stop.
COMPARABLE_STATUSES = ("PASS", "WARN", "BASELINE")

# The layers can be edited while the check runs, and each measurement is a
# separate query. So two counts that should match can differ by a feature or
# two. A bigger difference means a query is wrong, and the run stops. The same
# value is used in preflight.py.
LIVE_EDIT_TOLERANCE = 5

# A spatial grid alert names the cells that changed. Beyond a handful the
# rest are summarised as a count, to keep the email readable.
MAX_CELLS_NAMED = 5

# How many OBJECTIDs a validity finding names. These are what the person
# correcting the records works from, so a few more are listed than cells.
MAX_OBJECTIDS_NAMED = 10

# The works ID (the water file number) shown next to each OBJECTID a finding
# names. Requested by the data owner as a second way to recognise a record.
# Not an identifier: about half of points and 40% of lines leave it blank,
# and works on the same file share it. The BCGW copy calls it WORKS_ID.
WORKS_ID_FIELD = "TWRK_TAG"

# How a null value is shown in the value counts. str(None) would give "None",
# which could be confused with a real code spelled "None".
NULL_VALUE_LABEL = "(null)"

# The length field on polyline layers. config.yml only says whether a layer
# has one (has_length_field); the name itself is set by ArcGIS Online.
LENGTH_FIELD = "Shape__Length"

# Finds features with no geometry. Works on both layers: on each one,
# `Shape IS NULL` plus `Shape IS NOT NULL` adds up exactly to the feature
# count. (`Shape__Length IS NULL` would not work, because points has no
# length field.) This describes how ArcGIS stores a missing shape, so it is
# not a setting in config.yml.
NULL_GEOMETRY_WHERE = "Shape IS NULL"


@dataclass
class CheckResult:
    """The outcome of one check run.

    status is one of PASS, BASELINE, WARN, DATA_FAIL or SYSTEM_FAIL. Monthly
    promotion in backup.py and the routing table used by jenkins/notify.py
    both depend on these exact values, so adding a new one means changing
    both.

    summary is one line written for a non-technical reader, because it
    becomes the body of the alert email.

    metrics is what gets written to metrics/<date>.json. It is empty when the
    run failed before it had a complete set of measurements.
    """

    status: str
    summary: str
    failures: list
    details: list
    metrics: dict
    date_stamp: str
    code_version: str


@dataclass
class Violation:
    """One rule that was broken.

    severity is FAIL or WARN, taken from config.yml. Any FAIL makes the run a
    DATA_FAIL; otherwise any WARN makes it a WARN.

    comparison records what the measurement was compared with: the previous
    check, the 30-day median, the monthly copy, or "absolute" for a rule that
    needs no history. "The count fell 12%" is only useful if the reader knows
    what it fell from.
    """

    layer: str
    rule: str
    severity: str
    comparison: str
    message: str


# ---------------------------------------------------------------------------
# Query functions
#
# One per measurement. Each runs a query and returns a plain value. The rule
# functions further down never use arcgis objects directly.
# ---------------------------------------------------------------------------


def connect_to_agol(config):
    """Authenticate and return the GIS. Raises if the credentials are refused."""
    return GIS(
        config["agol"]["url"],
        os.getenv("AGO_USERNAME_WINS"),
        os.getenv("AGO_PASSWORD_WINS"),
    )


def open_layer(gis, layer_config):
    """The feature layer named by one entry in config.yml's layers block."""
    item = gis.content.get(layer_config["item_id"])
    if item is None:
        raise ValueError(
            f"The item_id '{layer_config['item_id']}' in config.yml is not "
            f"visible to this account. Confirm the ID and that the account is "
            f"still in the QuickWins sharing group."
        )
    return item.layers[layer_config["layer_index"]]


def attempt_query(description, call, retries=None):
    """Run one query, and try once more if it fails.

    The service occasionally rejects a single query with
    "HTTP 400, Unable to perform query". In testing, about 6 of every 1,000
    grid queries failed this way, and all of them worked on an immediate
    second try. A run makes about 2,040 queries and any single failure
    stops the whole run, so without a retry most runs would fail.

    One immediate retry, with no delay, because that was enough every time
    it was tested. If the second try also fails, the error is raised as
    normal: a service that fails twice in a row is having an outage, and the
    run should stop rather than record numbers it cannot trust.

    `retries` is a list owned by the caller. Each retry adds an entry, and
    the total is saved in the metrics file. A rising number of retries is an
    early sign the service is getting less reliable.
    """
    try:
        return call()
    except Exception as exc:
        logger.warning(
            "%s failed (%s), asking once more", description, type(exc).__name__
        )
        if retries is not None:
            retries.append(description)
        return call()


def query_feature_count(layer, retries=None):
    """How many features the layer holds, right now.

    A live query rather than the cached layer property, which the service
    marks as an estimate (infoInEstimates). The thresholds in config.yml are
    based on real counts.
    """
    return int(attempt_query(
        "feature count", lambda: layer.query(where="1=1", return_count_only=True), retries
    ))


def query_extent(layer, retries=None):
    """The live bounding box, as a plain dict of four numbers.

    There is no centroid measurement. On these services the centroid
    statistic returns the centre of the bounding box, not the average
    position of the features, so it adds nothing the extent does not already
    give. The spatial grid below is what detects changes in one area.
    """
    extent = attempt_query(
        "extent", lambda: layer.query(where="1=1", return_extent_only=True), retries
    ).get("extent", {})
    return {corner: float(extent[corner]) for corner in ("xmin", "ymin", "xmax", "ymax")}


def query_total_length(layer, length_field, retries=None):
    """Sum of the shape length field, in planar metres.

    The layers are in BC Albers, which uses metres, so no conversion is
    needed. Lines only: points has no Shape__Length field (has_length_field
    is false for points in config.yml).
    """
    result = attempt_query("total length", lambda: layer.query(
        where="1=1",
        out_statistics=[{
            "statisticType": "sum",
            "onStatisticField": length_field,
            "outStatisticFieldName": "total_length",
        }],
    ), retries)
    if not result.features:
        raise RuntimeError(
            f"The SUM query on {length_field} returned no rows, so total "
            f"length could not be measured."
        )
    return float(result.features[0].attributes["total_length"])


def query_missing_count(layer, field_name, retries=None):
    """How many features have no usable value in this field.

    Counts both NULL and empty string. On these layers a missing value is
    usually stored as an empty string, not NULL. Blanking a text field with
    Calculate Field in ArcGIS Pro also writes an empty string, and that is
    one of the mistakes this check is meant to catch. Counting NULL alone
    would miss most missing values.

    On these services `= ''` and `= ' '` return the same count (trailing
    spaces are ignored), so one comparison covers both.
    """
    return int(attempt_query(
        f"missing count on {field_name}",
        lambda: layer.query(
            where=f"{field_name} IS NULL OR {field_name} = ''",
            return_count_only=True,
        ),
        retries,
    ))


def query_value_counts(layer, field_name, feature_count, retries=None):
    """How many features carry each distinct value of a field.

    Uses a raw REST query with groupByFieldsForStatistics. The arcgis
    package's query(return_distinct_values=True) does not work on these
    services: it returned 6,717 rows for a field with 29 distinct values,
    with no error. Grouping returns each value with its count, and the
    counts must add up to the feature count, which proves the answer is
    complete.

    The same check catches a cut-off answer: the services return at most
    1,000 rows (maxRecordCount), and a short answer cannot add up to the
    total.
    """
    response = attempt_query(f"value counts on {field_name}", lambda: layer._con.post(
        f"{layer.url}/query",
        {
            "f": "json",
            "where": "1=1",
            "returnGeometry": "false",
            "groupByFieldsForStatistics": field_name,
            "outStatistics": json.dumps([{
                "statisticType": "count",
                "onStatisticField": layer.properties["objectIdField"],
                "outStatisticFieldName": "value_count",
            }]),
        },
    ), retries)

    value_counts = {}
    for feature in response.get("features", []):
        attributes = feature.get("attributes", {})
        value = attributes.get(field_name)
        label = NULL_VALUE_LABEL if value is None else str(value)
        value_counts[label] = int(attributes.get("value_count") or 0)

    grouped_total = sum(value_counts.values())
    if abs(grouped_total - feature_count) > LIVE_EDIT_TOLERANCE:
        raise RuntimeError(
            f"The grouped counts on {field_name} total {grouped_total:,} against "
            f"{feature_count:,} features in the layer. Too large a gap to be "
            f"editing during the run, so the grouping is either truncated or "
            f"malformed and no value from it can be trusted. No metrics file "
            f"has been written."
        )
    return value_counts


def count_in_envelope(layer, bounds, wkid, spatial_rel="esriSpatialRelIntersects",
                      retries=None):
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
    return int(attempt_query(f"envelope count {spatial_rel}", lambda: layer.query(
        where="1=1",
        geometry_filter={
            "geometry": json.dumps(envelope),
            "geometryType": "esriGeometryEnvelope",
            "spatialRel": spatial_rel,
            "inSR": wkid,
        },
        return_count_only=True,
    ), retries))


def query_null_geometry_count(layer, retries=None):
    """How many features the layer holds that have no geometry at all.

    A feature with no geometry is counted in the layer total but is neither
    inside nor outside any rectangle. Without this count, such features
    would look like a broken geometry filter to the partition check in
    assert_grid_partitions_layer. Counting them separately lets that check
    subtract them and still catch a real filter problem.
    """
    return int(attempt_query(
        "null geometry count",
        lambda: layer.query(where=NULL_GEOMETRY_WHERE, return_count_only=True),
        retries,
    ))


def query_null_geometry_objectids(layer, retries=None):
    """Which features have no geometry, by OBJECTID.

    A raw REST query, for the same reasons as
    query_objectids_outside_envelope. The alert names the features so that
    whoever corrects them knows which ones to fix.
    """
    response = attempt_query("objectids with null geometry", lambda: layer._con.post(
        f"{layer.url}/query",
        {
            "f": "json",
            "where": NULL_GEOMETRY_WHERE,
            "returnIdsOnly": "true",
            "returnGeometry": "false",
        },
    ), retries)
    if "objectIds" not in response:
        raise RuntimeError(
            f"The null geometry query on {layer.url} returned no objectIds "
            f"field, so the features with no geometry could not be named. No "
            f"metrics file has been written."
        )
    return sorted(int(object_id) for object_id in response["objectIds"] or [])


def query_objectids_outside_envelope(layer, bounds, wkid, retries=None):
    """The OBJECTIDs of the features that fall outside the envelope entirely.

    The count is already known from the grid check; this gets the IDs so the
    alert can say which features to correct.

    A raw REST query rather than the arcgis package, which has returned
    wrong answers for some query options on these services (see
    query_value_counts). The response is checked for the objectIds field.
    returnIdsOnly is not limited by maxRecordCount, and the caller checks
    that the number of IDs matches the count, so a short answer is caught.
    """
    envelope = {
        "xmin": bounds["xmin"], "ymin": bounds["ymin"],
        "xmax": bounds["xmax"], "ymax": bounds["ymax"],
        "spatialReference": {"wkid": wkid},
    }
    response = attempt_query("objectids outside the envelope", lambda: layer._con.post(
        f"{layer.url}/query",
        {
            "f": "json",
            "where": "1=1",
            "returnIdsOnly": "true",
            "returnGeometry": "false",
            "geometry": json.dumps(envelope),
            "geometryType": "esriGeometryEnvelope",
            "spatialRel": "esriSpatialRelDisjoint",
            "inSR": wkid,
        },
    ), retries)
    if "objectIds" not in response:
        raise RuntimeError(
            f"The disjoint query on {layer.url} returned no objectIds field, "
            f"so the features outside the grid envelope could not be named. "
            f"No metrics file has been written."
        )
    return sorted(int(object_id) for object_id in response["objectIds"] or [])


def query_works_ids(layer, object_ids, retries=None):
    """The works ID of each named feature, keyed by OBJECTID as a string.

    A blank works ID is recorded as None, so the finding can say the record
    has none. An OBJECTID the service does not return (deleted since it was
    named) is left out, and the finding shows it without a works ID.

    Keys are strings because the metrics file is JSON. At most
    2 x MAX_OBJECTIDS_NAMED IDs are asked for, well under maxRecordCount.
    """
    id_field = layer.properties["objectIdField"]
    response = attempt_query("works ids of named features", lambda: layer._con.post(
        f"{layer.url}/query",
        {
            "f": "json",
            "objectIds": ",".join(str(object_id) for object_id in object_ids),
            "outFields": f"{id_field},{WORKS_ID_FIELD}",
            "returnGeometry": "false",
        },
    ), retries)
    if "features" not in response:
        raise RuntimeError(f"The works ID query on {layer.url} returned no features field.")
    works_ids = {}
    for feature in response["features"]:
        attributes = feature["attributes"]
        value = attributes.get(WORKS_ID_FIELD)
        value = str(value).strip() if value is not None else ""
        works_ids[str(int(attributes[id_field]))] = value or None
    return works_ids


def grid_cells(grid):
    """The fixed grid, as a list of (cell_id, bounds) pairs.

    The grid uses the fixed rectangle in config.yml, NOT the live data
    extent. A couple of bad records far outside BC would otherwise stretch
    the grid over the Pacific. A fixed grid also means each cell covers the
    same area on every run, which is what makes the counts comparable.
    Changing the grid makes every stored metrics file incomparable.

    A cell is named by its south-west corner in BC Albers kilometres (for
    example '1450_600'), so it can be found on a map.
    """
    size = grid["cell_size_metres"]
    cells = []
    x = grid["xmin"]
    while x < grid["xmax"]:
        y = grid["ymin"]
        while y < grid["ymax"]:
            cells.append((
                f"{int(x) // 1000}_{int(y) // 1000}",
                {"xmin": x, "ymin": y, "xmax": x + size, "ymax": y + size},
            ))
            y += size
        x += size
    return cells


def query_spatial_bins(layer, grid, layer_key, retries=None):
    """Count the features in every cell of the fixed grid.

    ArcGIS Online has no built-in spatial binning that works on these
    services (geohash binning is advertised but rejected), so the grid is
    built here: 1,020 cells of 50 km, one count query each, about 3 minutes
    per layer.

    Only cells with features are returned. About 70% of the grid is always
    empty, and storing those zeros every day would triple the size of the
    metrics files. A cell missing from the result had no features.
    """
    cells = grid_cells(grid)
    started = time.time()

    populated = {}
    for cell_id, bounds in cells:
        count = count_in_envelope(layer, bounds, grid["wkid"], retries=retries)
        if count:
            populated[cell_id] = count

    elapsed = time.time() - started
    logger.info(
        "%s: spatial grid %d/%d cells populated at %d km, %.0fs (%.2fs per query)",
        layer_key, len(populated), len(cells),
        grid["cell_size_metres"] // 1000, elapsed, elapsed / len(cells),
    )
    return populated


def assert_grid_partitions_layer(layer, layer_key, spatial_bins, feature_count, grid,
                                 null_geometry_count=0, retries=None):
    """Sanity check on the grid counts, run on every pass before anything is
    recorded. If it fails, the run stops and nothing is saved.

    Two things must be true:

    1. The cells cover the grid rectangle exactly, so the cell counts must
       add up to one count taken over the whole rectangle. For points they
       match exactly. A line that crosses a cell edge is counted in both
       cells, so lines come out slightly higher (about 0.5% at 50 km). That
       is why the tolerance only allows the total to be *over*: coming out
       *under* always means the geometry filter is wrong.

    2. Every feature with a geometry is either inside the rectangle or
       outside it, so those two counts must add up to the feature count
       (minus the features that have no geometry at all). This also gives
       the number of features outside the grid, which is reported as a
       validity finding.

    Features with no geometry are subtracted using their own count, rather
    than by widening LIVE_EDIT_TOLERANCE. The tolerance is only there for
    edits made while the check runs; making it wider would also hide a
    broken geometry filter, which is what this check exists to catch.

    Returns the count inside the rectangle and the count outside it. Both are
    saved as metrics.
    """
    tolerance_percent = grid["max_sum_overcount_percent"]
    inside = count_in_envelope(layer, grid, grid["wkid"], retries=retries)
    outside = count_in_envelope(
        layer, grid, grid["wkid"], spatial_rel="esriSpatialRelDisjoint", retries=retries
    )

    features_with_geometry = feature_count - null_geometry_count
    partition_drift = abs((inside + outside) - features_with_geometry)
    if partition_drift > LIVE_EDIT_TOLERANCE:
        # The message shows all the numbers used, including the features with
        # no geometry, so the reader can see where the difference comes from.
        raise RuntimeError(
            f"The {layer_key} geometry filter is not returning a partition: "
            f"inside the grid {inside:,} plus outside {outside:,} is "
            f"{partition_drift:,} away from the {features_with_geometry:,} "
            f"features that have a geometry ({feature_count:,} in the layer, "
            f"{null_geometry_count:,} with none). Too large to be a concurrent "
            f"edit, so no spatial number from this run can be trusted. No "
            f"metrics file has been written."
        )

    if not inside:
        raise RuntimeError(
            f"Not one {layer_key} feature falls inside the grid envelope in "
            f"checks.spatial_grid, so the grid does not cover the data at all. "
            f"No metrics file has been written."
        )

    cell_total = sum(spatial_bins.values())
    overcount_percent = 100.0 * (cell_total - inside) / inside
    if cell_total < inside:
        raise RuntimeError(
            f"The {layer_key} cells total {cell_total:,} but the whole grid "
            f"envelope holds {inside:,}. The cells tile the envelope, so they "
            f"cannot come to less than it - the geometry filter is wrong. No "
            f"metrics file has been written."
        )
    if overcount_percent > tolerance_percent:
        raise RuntimeError(
            f"The {layer_key} cells total {cell_total:,} against {inside:,} in "
            f"the grid envelope, {overcount_percent:.2f}% over the "
            f"{tolerance_percent}% allowed by "
            f"checks.spatial_grid.max_sum_overcount_percent. That is too much "
            f"to be features crossing a cell boundary. No metrics file has "
            f"been written."
        )

    logger.info(
        "%s: grid sum guard passed - cells %s against %s in the envelope "
        "(%+.2f%%), %s outside the grid",
        layer_key, f"{cell_total:,}", f"{inside:,}", overcount_percent, f"{outside:,}",
    )
    return inside, outside


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------


def checked_objectids(layer_key, object_ids, expected, what):
    """The OBJECTIDs to record for a group of features that was also counted.

    The IDs and the count come from two different queries. If they disagree
    by more than LIVE_EDIT_TOLERANCE, one of them is wrong, so the run stops
    rather than naming the wrong records.

    Only the first MAX_OBJECTIDS_NAMED are kept. The count is the
    measurement; the IDs are for the person correcting the records.

    Used for features outside the grid and for features with no geometry.
    Kept separate from the query functions so it can be tested with
    hand-written values.
    """
    if abs(len(object_ids) - expected) > LIVE_EDIT_TOLERANCE:
        raise RuntimeError(
            f"The {layer_key} run counted {expected:,} features {what} but "
            f"named {len(object_ids):,} of them. Too large a gap to be editing "
            f"during the run, so one of the two queries is wrong. No metrics "
            f"file has been written."
        )
    return object_ids[:MAX_OBJECTIDS_NAMED]


def collect_layer_metrics(gis, layer_key, layer_config, config):
    """Every measurement for one layer, all from live queries.

    The quick measurements come first, then the 1,020 grid queries, which
    take most of the time. If the grid sanity check fails it raises an
    error, so a run with untrustworthy numbers never writes a metrics file.
    """
    layer = open_layer(gis, layer_config)
    grid = config["checks"]["spatial_grid"]
    logger.info("%s: collecting metrics", layer_key)

    # Each query adds an entry here when it had to be retried (see
    # attempt_query), so the run records how many retries it needed.
    retries = []

    feature_count = query_feature_count(layer, retries)
    metrics = {
        "item_id": layer_config["item_id"],
        "layer_id": layer_config["layer_index"],
        "name": layer_config["name"],
        "feature_count": feature_count,
    }

    # Everything below needs at least one feature: every rate would divide by
    # zero. An empty layer is reported by the zero_features rule instead.
    if feature_count == 0:
        logger.error("%s: the layer reports zero features", layer_key)
        metrics["schema_fingerprint"] = schema_fingerprint(layer.properties)
        metrics["query_retries"] = len(retries)
        return metrics

    metrics["extent"] = query_extent(layer, retries)
    metrics["schema_fingerprint"] = schema_fingerprint(layer.properties)

    # The time of the last edit to the layer. Editor tracking is off, so this
    # says only that something changed, not who changed it or how much. It
    # is recorded so a later step can tell whether the layer was edited after
    # the check ran.
    last_edit = layer.properties.get("editingInfo", {}).get("lastEditDate")
    metrics["last_edit_utc"] = utc_stamp(
        datetime.datetime.fromtimestamp(last_edit / 1000, datetime.timezone.utc)
    ) if last_edit else None

    # Only query fields the layer actually has. A field named in config.yml
    # may have been deleted from the layer, and querying it would make the
    # service reject the query and stop the whole run as a SYSTEM_FAIL. That
    # would hide what really happened, which is a schema change. So missing
    # fields are recorded in absent_fields and skipped, and the schema rule
    # reports the change as a DATA_FAIL that names the field.
    layer_fields = {field["name"] for field in metrics["schema_fingerprint"]["fields"]}
    configured_fields = list(layer_config["missing_check_fields"])
    configured_fields.append(layer_config["distinct_value_field"])
    if layer_config["has_length_field"]:
        configured_fields.append(LENGTH_FIELD)
    metrics["absent_fields"] = sorted(
        set(name for name in configured_fields if name not in layer_fields)
    )
    if metrics["absent_fields"]:
        logger.warning(
            "%s: %s named in config.yml but not on the layer - not queried, "
            "and left to the schema rule to report",
            layer_key, ", ".join(metrics["absent_fields"]),
        )

    if layer_config["has_length_field"] and LENGTH_FIELD in layer_fields:
        metrics["total_length"] = query_total_length(layer, LENGTH_FIELD, retries)

    # "Missing" means NULL or an empty string (see query_missing_count).
    metrics["missing_counts"] = {
        field_name: query_missing_count(layer, field_name, retries)
        for field_name in layer_config["missing_check_fields"]
        if field_name in layer_fields
    }
    metrics["missing_rates_percent"] = {
        field_name: round(100.0 * count / feature_count, 4)
        for field_name, count in metrics["missing_counts"].items()
    }

    # Recorded on every run, but no rule checks it yet. Both layers already
    # use more FEATURE_CODE values than their domain allows (a few hundred
    # features, mostly old typos such as 'EA0610200' for 'EA06100200'). A
    # rule on "values outside the domain" would therefore fail every day, and
    # a rule on "a new value appeared" would fail on the next typo. Neither
    # would be useful.
    #
    # This leaves a known gap: a bulk edit that changes the works type of
    # many features is not detected by any check here, because it does not
    # change the count, extent, grid, schema, missing values or length.
    # value_counts is saved every run, so a rule can be added later without
    # collecting anything new.
    distinct_field = layer_config["distinct_value_field"]
    metrics["distinct_value_field"] = distinct_field
    # An empty dict (not missing) when the field has been deleted, so every
    # metrics file has the same structure.
    metrics["value_counts"] = {}
    if distinct_field in layer_fields:
        metrics["value_counts"] = query_value_counts(
            layer, distinct_field, feature_count, retries
        )

    domain_codes = (
        metrics["schema_fingerprint"]["domains"].get(distinct_field, {}).get("coded_values", [])
    )
    metrics["domain_coded_values"] = domain_codes
    metrics["values_outside_domain"] = sorted(
        value for value in metrics["value_counts"]
        if value not in domain_codes and value != NULL_VALUE_LABEL
    )

    # Counted before the grid, because the grid sanity check needs it (a
    # feature with no geometry is in no cell). Reported as a validity
    # finding, not a rule, so it does not block monthly promotion.
    null_geometry = query_null_geometry_count(layer, retries)
    metrics["features_with_null_geometry"] = null_geometry
    metrics["objectids_with_null_geometry"] = []
    if null_geometry:
        metrics["objectids_with_null_geometry"] = checked_objectids(
            layer_key,
            query_null_geometry_objectids(layer, retries),
            null_geometry,
            "with no geometry",
        )
        logger.warning(
            "%s: %s feature(s) have no geometry - OBJECTID %s",
            layer_key, f"{null_geometry:,}",
            ", ".join(str(oid) for oid in metrics["objectids_with_null_geometry"]),
        )

    metrics["spatial_bins"] = query_spatial_bins(layer, grid, layer_key, retries)
    inside, outside = assert_grid_partitions_layer(
        layer, layer_key, metrics["spatial_bins"], feature_count, grid,
        null_geometry, retries,
    )
    metrics["spatial_bins_populated"] = len(metrics["spatial_bins"])
    metrics["features_inside_grid"] = inside
    metrics["features_outside_grid"] = outside

    # Get their OBJECTIDs, but only when there are any; normally there are
    # none, or only a few known records.
    metrics["objectids_outside_grid"] = []
    if outside:
        metrics["objectids_outside_grid"] = checked_objectids(
            layer_key,
            query_objectids_outside_envelope(layer, grid, grid["wkid"], retries),
            outside,
            "outside the grid envelope",
        )
        logger.warning(
            "%s: %s feature(s) fall outside the grid envelope entirely - "
            "OBJECTID %s", layer_key, f"{outside:,}",
            ", ".join(str(object_id) for object_id in metrics["objectids_outside_grid"]),
        )

    # The works ID of each feature named above, shown beside its OBJECTID in
    # the finding. Only a hint for the reader, so it never stops the run: if
    # the field is gone or the query fails twice, the finding names the
    # records by OBJECTID alone, as it did before this was added.
    metrics["works_ids"] = {}
    named = sorted(set(metrics["objectids_with_null_geometry"])
                   | set(metrics["objectids_outside_grid"]))
    if named and WORKS_ID_FIELD in layer_fields:
        try:
            metrics["works_ids"] = query_works_ids(layer, named, retries)
        except Exception as exc:
            logger.warning(
                "%s: could not look up the works IDs of the named features "
                "(%s), so the finding names them by OBJECTID only",
                layer_key, safe_reason(exc),
            )

    metrics["query_retries"] = len(retries)
    if retries:
        # Also logged: the run succeeded, but needing retries can be an early
        # sign the service is becoming unreliable.
        logger.warning(
            "%s: %d quer(ies) had to be asked twice", layer_key, len(retries)
        )

    logger.info(
        "%s: %s features, %d populated cells, %d value(s) outside the domain",
        layer_key, f"{feature_count:,}", metrics["spatial_bins_populated"],
        len(metrics["values_outside_domain"]),
    )
    return metrics


def config_fingerprint(config):
    """A short hash of the whole configuration.

    Saved with the measurements, so a later reader can tell a change in
    settings apart from a change in the data. default=str is needed because
    PyYAML reads the suppression dates as date objects, which json cannot
    write on its own.
    """
    canonical = json.dumps(config, sort_keys=True, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Metrics history
# ---------------------------------------------------------------------------


def metrics_key(config, date_stamp):
    """The key one day's metrics live at.

    Always metrics/<YYYY-MM-DD>.json. backup.prune_metrics and load_history
    read the date back out of this name and skip anything else, so a file
    with a different name would never be read or pruned.
    """
    return f"{config['storage']['paths']['metrics']}{date_stamp}.json"


def load_history(store, config, before_stamp):
    """Earlier metrics files, newest first.

    Reads only the most recent trend_window_days files (30 in config.yml),
    not the whole history, which is all the comparisons need.

    Only files from before today. If the check is run twice in one day, the
    second run must not compare against the first, or it would always report
    no change.
    """
    metrics_path = config["storage"]["paths"]["metrics"]
    window = config["checks"]["trend_window_days"]

    dated = []
    for key in storage.list_keys(store, metrics_path):
        stamp = key[len(metrics_path):].removesuffix(".json")
        try:
            datetime.date.fromisoformat(stamp)
        except ValueError:
            logger.warning("Ignoring metrics object with an unreadable name: %s", key)
            continue
        # ISO dates compare correctly as text.
        if stamp < before_stamp:
            dated.append((stamp, key))

    history = []
    for stamp, key in sorted(dated, reverse=True)[:window]:
        history.append(json.loads(storage.read_bytes(store, key)))
    return history


def previous_run(history):
    """The most recent run worth comparing against, or None.

    Skips runs recorded as DATA_FAIL. If a mass deletion happened yesterday
    and today were compared against yesterday, today would look normal and
    the alert would stop while the problem is still there. Comparing against
    the last good run keeps the alert going until the problem is fixed.
    """
    for entry in history:
        if entry.get("status") in COMPARABLE_STATUSES:
            return entry
    return None


def trend_medians(history, layer_key):
    """Median feature count and total length over the trend window.

    The daily comparison alone misses a slow drift that stays under the daily
    threshold every day but adds up over a month. A median is used rather
    than an average so that one unusual day does not shift it much.
    """
    counts = []
    lengths = []
    for entry in history:
        if entry.get("status") not in COMPARABLE_STATUSES:
            continue
        layer_metrics = entry.get("layers", {}).get(layer_key, {})
        if isinstance(layer_metrics.get("feature_count"), (int, float)):
            counts.append(layer_metrics["feature_count"])
        if isinstance(layer_metrics.get("total_length"), (int, float)):
            lengths.append(layer_metrics["total_length"])

    if not counts:
        return None
    medians = {"feature_count": statistics.median(counts), "sample_size": len(counts)}
    if lengths:
        medians["total_length"] = statistics.median(lengths)
    return medians


def monthly_anchor(store, config):
    """The metrics from the day of the newest monthly backup copy, or None.

    Monthly folders are named by month and metrics files by day. The
    manifest inside the monthly folder records the date of the backup it
    was copied from, which gives the metrics file to read.

    Returns the metrics and the key they were read from, so the run can
    record what it compared against.
    """
    monthly_path = config["storage"]["paths"]["monthly"]
    months = sorted({
        key[len(monthly_path):].split("/", 1)[0]
        for key in storage.list_keys(store, monthly_path)
        if "/" in key[len(monthly_path):]
    })
    if not months:
        return None, None

    manifest_key = f"{monthly_path}{months[-1]}/manifest.json"
    if not storage.key_exists(store, manifest_key):
        logger.warning("monthly/%s has no manifest, so it cannot anchor a comparison",
                       months[-1])
        return None, None

    anchor_date = json.loads(storage.read_bytes(store, manifest_key)).get("date_stamp")
    if not anchor_date:
        return None, None

    key = metrics_key(config, anchor_date)
    if not storage.key_exists(store, key):
        # Can happen if the metrics file has been pruned or was never
        # written (for example the check failed that day).
        logger.warning("No metrics file for the monthly anchor %s", anchor_date)
        return None, None
    return json.loads(storage.read_bytes(store, key)), key


# ---------------------------------------------------------------------------
# Rules
#
# From here down: dicts in, Violations out. No queries and no storage, so
# tests/test_checks.py can test every rule with hand-written data.
# ---------------------------------------------------------------------------


def threshold_exceeded(rule, percent_change, absolute_change):
    """Apply a rule's percent and absolute limits from config.yml.

    fail_when 'both' means the percent AND the absolute limit must both be
    exceeded; 'any' means either one is enough. Only limits that are set are
    tested, so a rule with only a percent behaves the same either way. A rule
    with neither never fires.
    """
    tests = []
    if "percent" in rule:
        tests.append(percent_change > rule["percent"])
    if "absolute" in rule:
        tests.append(absolute_change > rule["absolute"])
    if not tests:
        return False
    return all(tests) if rule.get("fail_when") == "both" else any(tests)


def check_zero_features(layer_key, current, thresholds):
    """An empty layer is a failure whatever the thresholds say.

    The one rule that needs no history: zero features is never acceptable,
    whatever the previous count was.
    """
    if current.get("feature_count", 0) > 0:
        return []
    return [Violation(
        layer_key, "zero_features", thresholds["zero_features"]["severity"], "absolute",
        f"The {layer_key} layer returned no features at all. Do not restore "
        f"anything on the strength of this alert - look at the layer in ArcGIS "
        f"Online first, because a query fault and a mass deletion look "
        f"identical from here.",
    )]


def check_feature_count(layer_key, current, reference, thresholds, comparison):
    """Feature count against one reference value.

    Applied up to three times per layer (previous check, 30-day median and
    monthly copy) with the same thresholds each time. The median and monthly
    comparisons catch a slow drift that stays under the threshold every
    single day. The comparison name goes into the alert so the reader knows
    which one fired.
    """
    previous_count = reference.get("feature_count")
    current_count = current.get("feature_count")
    if not previous_count or current_count is None:
        return []

    rules = thresholds["feature_count"]
    change = current_count - previous_count
    percent = abs(100.0 * change / previous_count)

    direction = "decrease" if change < 0 else "increase"
    if change == 0 or direction not in rules:
        return []

    rule = rules[direction]
    if not threshold_exceeded(rule, percent, abs(change)):
        return []

    moved = "fell" if change < 0 else "rose"
    return [Violation(
        layer_key, "feature_count", rule["severity"], comparison,
        f"{layer_key.capitalize()} feature count {moved} {percent:.1f}% "
        f"({previous_count:,} to {current_count:,}, a change of {change:+,}) "
        f"against the {comparison}.",
    )]


def check_total_length(layer_key, current, reference, thresholds, comparison):
    """Total line length, which catches shape changes the count misses.

    Lines only. Points has no Shape__Length field, so config.yml has no
    total_length threshold for points and this returns nothing.
    """
    rule = thresholds.get("total_length")
    previous_length = reference.get("total_length")
    current_length = current.get("total_length")
    if not rule or not previous_length or current_length is None:
        return []

    percent = abs(100.0 * (current_length - previous_length) / previous_length)
    if percent <= rule["change_percent"]:
        return []

    return [Violation(
        layer_key, "total_length", rule["severity"], comparison,
        f"Total {layer_key} length changed {percent:.1f}% "
        f"({previous_length / 1000:,.0f} km to {current_length / 1000:,.0f} km) "
        f"against the {comparison}, while the feature count did not move "
        f"enough to explain it.",
    )]


def extent_corner_drift(current_extent, previous_extent):
    """The largest displacement of any of the four bounding box corners, in metres.

    Used instead of area or diagonal change because it detects the extent
    moving as well as growing, and "the extent moved 4,200 m" is easy to
    understand.
    """
    corners = [("xmin", "ymin"), ("xmin", "ymax"), ("xmax", "ymin"), ("xmax", "ymax")]
    return max(
        math.hypot(
            current_extent[x] - previous_extent[x],
            current_extent[y] - previous_extent[y],
        )
        for x, y in corners
    )


def check_extent(layer_key, current, reference, thresholds, comparison):
    """Extent drift against the comparison run.

    Not very useful on a layer that has records far outside BC: those records
    set the extent, so the rule can only notice them changing. The spatial
    grid check covers that layer instead.
    """
    rule = thresholds.get("extent")
    current_extent = current.get("extent")
    previous_extent = reference.get("extent")
    if not rule or not current_extent or not previous_extent:
        return []

    drift = extent_corner_drift(current_extent, previous_extent)
    if drift <= rule["drift_metres"]:
        return []

    return [Violation(
        layer_key, "extent", rule["severity"], comparison,
        f"The {layer_key} extent moved {drift:,.0f} m at its furthest corner "
        f"against the {comparison}, beyond the {rule['drift_metres']:,} m "
        f"allowed. Something has been placed well outside where it was.",
    )]


def check_spatial_bins(layer_key, current, reference, thresholds):
    """The spatial grid comparison. Catches a change in one area that the
    feature count and the extent both miss.

    Two rules, and both only look at cells that had at least min_features in
    the earlier run. The minimum is needed: many cells hold only a few
    features, and without it a normal deletion of one feature in a sparse
    cell would raise a FAIL almost every day. People soon ignore alerts that
    fire that often.

    A cell missing from a run had no features, so it counts as zero.
    """
    rules = thresholds.get("spatial_bins")
    current_bins = current.get("spatial_bins")
    previous_bins = reference.get("spatial_bins")
    if not rules or current_bins is None or not previous_bins:
        return []

    violations = []

    disappeared_rule = rules.get("bin_disappeared")
    if disappeared_rule:
        floor = disappeared_rule["min_features"]
        emptied = sorted(
            cell_id for cell_id, count in previous_bins.items()
            if count >= floor and current_bins.get(cell_id, 0) == 0
        )
        if emptied:
            violations.append(Violation(
                layer_key, "bin_disappeared", disappeared_rule["severity"], "daily",
                f"{len(emptied)} map cell(s) that held at least {floor} "
                f"{layer_key} features now hold none: {describe_cells(emptied)}. "
                f"Cell names are the south-west corner in BC Albers kilometres.",
            ))

    change_rule = rules.get("bin_count_change")
    if change_rule:
        floor = change_rule["min_features"]
        moved = []
        for cell_id, previous_count in previous_bins.items():
            if previous_count < floor:
                continue
            current_count = current_bins.get(cell_id, 0)
            # A cell that emptied completely is reported by the rule above;
            # skip it here so it is not reported twice.
            if current_count == 0:
                continue
            percent = abs(100.0 * (current_count - previous_count) / previous_count)
            if percent > change_rule["percent"]:
                moved.append((cell_id, previous_count, current_count, percent))
        if moved:
            moved.sort(key=lambda entry: -entry[3])
            named = ", ".join(
                f"{cell_id} ({previous_count:,} to {current_count:,})"
                for cell_id, previous_count, current_count, _ in moved[:MAX_CELLS_NAMED]
            )
            extra = f" and {len(moved) - MAX_CELLS_NAMED} more" if len(moved) > MAX_CELLS_NAMED else ""
            violations.append(Violation(
                layer_key, "bin_count_change", change_rule["severity"], "daily",
                f"{len(moved)} map cell(s) changed by more than "
                f"{change_rule['percent']}%: {named}{extra}.",
            ))

    return violations


def describe_cells(cell_ids):
    """Name a handful of cells and count the rest."""
    named = ", ".join(cell_ids[:MAX_CELLS_NAMED])
    if len(cell_ids) <= MAX_CELLS_NAMED:
        return named
    return f"{named} and {len(cell_ids) - MAX_CELLS_NAMED} more"


def check_schema(layer_key, current, reference, thresholds):
    """Field names and types, domain coded values and subtypes, exact match.

    Any schema change should be looked at by a person. A renamed or retyped
    field can break the staging script and changes what the backups contain,
    and a new coded value means a new works type.
    """
    rule = thresholds.get("schema")
    current_fingerprint = current.get("schema_fingerprint")
    previous_fingerprint = reference.get("schema_fingerprint")
    if not rule or not current_fingerprint or not previous_fingerprint:
        return []
    if rule.get("rule") != "exact_match" or current_fingerprint == previous_fingerprint:
        return []

    changes = []
    current_fields = {f["name"]: f["type"] for f in current_fingerprint.get("fields", [])}
    previous_fields = {f["name"]: f["type"] for f in previous_fingerprint.get("fields", [])}
    for name in sorted(set(previous_fields) - set(current_fields)):
        changes.append(f"field '{name}' removed")
    for name in sorted(set(current_fields) - set(previous_fields)):
        changes.append(f"field '{name}' added")
    for name in sorted(set(current_fields) & set(previous_fields)):
        if current_fields[name] != previous_fields[name]:
            changes.append(
                f"field '{name}' changed type from {previous_fields[name]} "
                f"to {current_fields[name]}"
            )

    if current_fingerprint.get("domains") != previous_fingerprint.get("domains"):
        changes.append("the coded-value domain changed")
    if current_fingerprint.get("subtypes") != previous_fingerprint.get("subtypes"):
        changes.append("the subtype list changed")

    return [Violation(
        layer_key, "schema", rule["severity"], "daily",
        f"The {layer_key} schema changed: {'; '.join(changes) or 'see the metrics file'}.",
    )]


def check_missing_rate(layer_key, current, reference, thresholds):
    """Missing-value rate per field, in percentage points.

    Percentage points rather than a relative change: a field going from 0.1%
    missing to 5.1% missing is a rise of 5.0 points, which says how much
    data is affected. As a relative change it would be "5,000%", which does
    not.

    "Missing" means NULL or an empty string (see query_missing_count).
    """
    rule = thresholds.get("missing_rate")
    current_rates = current.get("missing_rates_percent")
    previous_rates = reference.get("missing_rates_percent")
    if not rule or not current_rates or not previous_rates:
        return []

    violations = []
    for field_name, current_rate in sorted(current_rates.items()):
        previous_rate = previous_rates.get(field_name)
        if previous_rate is None:
            continue
        increase = current_rate - previous_rate
        if increase > rule["increase_percent"]:
            violations.append(Violation(
                layer_key, "missing_rate", rule["severity"], "daily",
                f"The share of {layer_key} features with no {field_name} rose "
                f"from {previous_rate:.2f}% to {current_rate:.2f}%, an increase "
                f"of {increase:.2f} percentage points.",
            ))
    return violations


# There is no rule on the works-type field yet. See the note in
# collect_layer_metrics.


def evaluate_layer(layer_key, current, previous, trend, anchor, thresholds):
    """Every rule for one layer, against every comparison available.

    The rule that needs no history runs first, always. The others run only
    against whichever comparisons exist, so the very first run reports no
    comparison violations.
    """
    violations = check_zero_features(layer_key, current, thresholds)
    if violations:
        # Nothing else means anything for an empty layer.
        return violations

    if previous:
        violations.extend(check_feature_count(
            layer_key, current, previous, thresholds, "previous check"))
        violations.extend(check_total_length(
            layer_key, current, previous, thresholds, "previous check"))
        violations.extend(check_extent(
            layer_key, current, previous, thresholds, "previous check"))
        violations.extend(check_spatial_bins(layer_key, current, previous, thresholds))
        violations.extend(check_schema(layer_key, current, previous, thresholds))
        violations.extend(check_missing_rate(layer_key, current, previous, thresholds))

    if trend:
        violations.extend(check_feature_count(
            layer_key, current, trend, thresholds,
            f"{trend['sample_size']}-run median"))
        violations.extend(check_total_length(
            layer_key, current, trend, thresholds,
            f"{trend['sample_size']}-run median"))

    if anchor:
        violations.extend(check_feature_count(
            layer_key, current, anchor, thresholds, "monthly anchor"))
        violations.extend(check_total_length(
            layer_key, current, anchor, thresholds, "monthly anchor"))

    return violations


# ---------------------------------------------------------------------------
# Validity findings
#
# These are NOT rules and are NOT Violations.
#
# Every rule above asks "has this changed since before?". A finding asks "can
# this record be right at all?". A feature 4,000 km outside BC is wrong on
# the first run and on every run after it, but because it never changes, no
# comparison rule will ever report it.
#
# A finding is a plain string, never a Violation, on purpose. A Violation has
# a severity, severities decide the run status, and a DATA_FAIL status blocks
# monthly promotion. A few known bad records that are waiting to be corrected
# would then block every monthly backup copy until someone fixed them.
#
# So findings are added to the run's details, and have their own rows in the
# config.yml routing table (features_outside_bc, null_geometry), so they
# still reach the people who can correct them without changing the status.
#
# If a severity is ever added to a finding, monthly promotion could stop.
# tests/test_checks.py has a test for this.
# ---------------------------------------------------------------------------


def outside_bc_finding(layer_key, current):
    """The features that cannot be in British Columbia, as one line, or None.

    "Outside BC" means outside the spatial grid rectangle in
    checks.spatial_grid. The same rectangle is used, rather than a separate
    one, because its "outside" count is already verified by the grid sanity
    check on every run.

    The rectangle extends 25 to 75 km beyond the province on every side, so a
    feature outside it is clearly wrong, not just near a border.

    Applies to both layers.
    """
    outside = current.get("features_outside_grid")
    if not outside:
        return None

    which = which_records(
        current.get("objectids_outside_grid") or [], outside, current.get("works_ids")
    )

    # Plain wording, because the data owner reads this line in an email.
    subject = "feature is" if outside == 1 else "features are"

    # The line must start with "<layer>: <count>". jenkins/notify.py reads
    # both back out to decide whether it has already emailed about this. If
    # you change the wording, run tests/test_notify.py, which checks this.
    return (
        f"{layer_key}: {outside:,} {subject} outside British Columbia ({which})."
    )


def null_geometry_finding(layer_key, current):
    """The features that have no geometry, as one line, or None.

    A feature with no geometry exists in the table but draws nowhere on a
    map. None of the rules can see it: it is in no cell and outside no
    rectangle, and a few of them barely move the feature count. So it is
    reported as a validity finding (see the section comment above).

    Same format as outside_bc_finding - layer and count first, the records in
    brackets - because jenkins/notify.py reads both the same way.
    """
    count = current.get("features_with_null_geometry")
    if not count:
        return None

    which = which_records(
        current.get("objectids_with_null_geometry") or [], count, current.get("works_ids")
    )

    subject = "feature has" if count == 1 else "features have"
    return f"{layer_key}: {count:,} {subject} no geometry ({which})."


def which_records(object_ids, count, works_ids):
    """The text in brackets at the end of a finding: which records it means.

    Each record is named by its ArcGIS Online OBJECTID, which stays the same
    for as long as the feature exists. The works ID is added after it when
    the run looked them up, for example
    "OBJECTID 150984, works ID 20017474; OBJECTID 150985, no works ID".

    works_ids is None or empty in a metrics file written before works IDs
    were collected, or when the lookup failed; the records are then named by
    OBJECTID alone, as "OBJECTID 150984, 150985". An OBJECTID missing from
    works_ids is shown without a works ID.

    The BCGW copy's own IDs (OBJECTID, WATER_LICENCED_WORK_LOC_ID / _LINE_ID)
    are not used: they are renumbered every time the data is copied to BCGW.
    """
    if not object_ids:
        return "this run could not name them"

    if works_ids:
        parts = []
        for object_id in object_ids:
            key = str(object_id)
            if key not in works_ids:
                parts.append(f"OBJECTID {object_id}")
            elif works_ids[key]:
                parts.append(f"OBJECTID {object_id}, works ID {works_ids[key]}")
            else:
                parts.append(f"OBJECTID {object_id}, no works ID")
        named = "; ".join(parts)
    else:
        named = "OBJECTID " + ", ".join(str(object_id) for object_id in object_ids)

    if count > len(object_ids):
        return f"{named} - the first {len(object_ids)} of {count:,}"
    return named


# ---------------------------------------------------------------------------
# Suppressions and status
# ---------------------------------------------------------------------------


def suppression_date(entry, key):
    """One end of a suppression window, as a date.

    PyYAML reads an unquoted 2026-09-14 as a date and a quoted one as a
    string. Both are accepted, because people editing config.yml by hand
    will write both.
    """
    value = entry.get(key)
    if value is None:
        raise ValueError(
            f"The suppression {entry!r} in config.yml has no '{key}' date. Both "
            f"'from' and 'until' are required so that a suppression cannot be "
            f"open-ended in either direction."
        )
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(
            f"The suppression '{key}' value {value!r} in config.yml is not a "
            f"date. Write it as 2026-09-14."
        )


def apply_suppressions(violations, config, date_stamp):
    """Set aside violations the data owner has approved in advance.

    A suppression covers one rule on one layer between two dates, and both
    dates are required. Suppressed violations are logged and returned
    separately rather than dropped, so the run's details still show what was
    not counted.
    """
    today = datetime.date.fromisoformat(date_stamp)
    windows = []
    for entry in config.get("suppressions") or []:
        if "rule" not in entry or "layer" not in entry:
            raise ValueError(
                f"The suppression {entry!r} in config.yml needs both a 'rule' "
                f"and a 'layer'."
            )
        windows.append((
            entry["rule"], entry["layer"],
            suppression_date(entry, "from"), suppression_date(entry, "until"),
            entry.get("reason", "no reason recorded"),
        ))

    counted = []
    suppressed = []
    for violation in violations:
        match = next(
            (window for window in windows
             if window[0] == violation.rule
             and window[1] == violation.layer
             and window[2] <= today <= window[3]),
            None,
        )
        if match:
            logger.warning(
                "Suppressed %s on %s until %s (%s): %s",
                violation.rule, violation.layer, match[3], match[4], violation.message,
            )
            suppressed.append(violation)
        else:
            counted.append(violation)
    return counted, suppressed


def status_from(violations, has_comparison):
    """The single status the whole run reports.

    BASELINE (a first run, with nothing to compare against) is checked after
    the failure levels, so an empty layer on a first run is still reported
    as DATA_FAIL.
    """
    if any(violation.severity == "FAIL" for violation in violations):
        return "DATA_FAIL"
    if any(violation.severity == "WARN" for violation in violations):
        return "WARN"
    if not has_comparison:
        return "BASELINE"
    return "PASS"


# Separates the run's result from any validity findings in the summary line.
# jenkins/notify.py has the same constant and splits the summary on it, so
# change both together.
FINDING_LEAD_IN = " Also flagged: "


def summarise(status, date_stamp, metrics, violations, findings=()):
    """One line for a non-technical reader, which becomes the email body.

    Validity findings are added at the end whatever the status is,
    including PASS and BASELINE, and do not change the status.
    """
    counts = " and ".join(
        f"{layer_metrics.get('feature_count', 0):,} {layer_key}"
        for layer_key, layer_metrics in metrics.items()
    )

    if status == "BASELINE":
        text = (
            f"First integrity check, {date_stamp}. The layers hold {counts}, "
            f"recorded as the starting point for future comparisons. There is "
            f"nothing earlier to compare against yet, so no verdict on the data "
            f"is possible until the next run."
        )
    elif status == "PASS":
        # "found no unexpected change" rather than "passed": PASS only means
        # nothing changed unexpectedly. It does not mean every record is
        # valid, and a validity finding may be added after this sentence.
        text = (
            f"The integrity check found no unexpected change for {date_stamp}. "
            f"The layers hold {counts}, in line with recent runs."
        )
    else:
        ranked = [v for v in violations if v.severity == "FAIL"] or violations
        headline = ranked[0].message
        others = len(violations) - 1
        tail = f" ({others} other issue(s) were found - see the details.)" if others else ""
        if status == "DATA_FAIL":
            text = f"{headline}{tail} The backups are untouched and no data has been changed."
        else:
            text = f"{headline}{tail}"

    if findings:
        # jenkins/notify.py cuts the summary at FINDING_LEAD_IN, because the
        # email shows the findings in a section of their own.
        # tests/test_notify.py checks that the split still works.
        text += FINDING_LEAD_IN + " ".join(findings)
    return text


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def write_metrics(store, config, date_stamp, payload):
    """Write one day's metrics file.

    The key comes from metrics_key (see the note there).

    Sorted and indented so a person can read the file and compare two days
    easily.
    """
    key = metrics_key(config, date_stamp)
    storage.write_bytes(
        store, key, json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    )
    return key


def run_checks(config):
    """Run one set of integrity checks and return a CheckResult.

    Can be imported and called from outside this repository, and does not
    assume GitHub Actions. It does not write a status object; the caller
    decides what to do with the result.

    Today run_checks.py calls it and the result becomes an alert. If the
    nightly staging script is later changed to call it before its push
    (Phase 2), that script should stop the push on DATA_FAIL only. A
    SYSTEM_FAIL is a technical problem, not a problem with the data, and
    should not hold up the push.
    """
    started = utc_now()
    code_version = resolve_code_version()
    date_stamp = local_date_stamp(config)
    details = []
    logger.info("Check run for %s, code version %s", date_stamp, code_version)

    try:
        store = storage.connect_to_storage(config)
        gis = connect_to_agol(config)
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Checks could not start: %s", reason)
        return CheckResult(
            "SYSTEM_FAIL",
            "The daily integrity check could not start because it was unable to "
            "sign in to ArcGIS Online or reach object storage. The data has not "
            "been checked today, and the backups are untouched.",
            [], [reason], {}, date_stamp, code_version,
        )

    # All measurements first. The grid sanity checks raise an error if the
    # numbers cannot be trusted, so such a run stops here without writing
    # anything.
    try:
        measurements = {
            layer_key: collect_layer_metrics(gis, layer_key, layer_config, config)
            for layer_key, layer_config in config["layers"].items()
        }
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Checks failed while collecting metrics: %s", reason)
        return CheckResult(
            "SYSTEM_FAIL",
            "The daily integrity check could not collect a complete and "
            "trustworthy set of measurements, so it has recorded nothing rather "
            "than record numbers that may be wrong. The data has not been "
            "checked today and the backups are untouched.",
            [], [reason], {}, date_stamp, code_version,
        )

    try:
        history = load_history(store, config, date_stamp)
        previous = previous_run(history)
        anchor, anchor_key = (
            monthly_anchor(store, config) if config["checks"]["use_monthly_anchor"]
            else (None, None)
        )
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Checks could not read the metrics history: %s", reason)
        return CheckResult(
            "SYSTEM_FAIL",
            "The daily integrity check collected today's measurements but could "
            "not read the earlier ones to compare them against, so no verdict "
            "was reached. The backups are untouched.",
            [], [reason], {}, date_stamp, code_version,
        )

    previous_stamp = previous.get("date_stamp") if previous else None
    if previous_stamp:
        gap_days = (
            datetime.date.fromisoformat(date_stamp)
            - datetime.date.fromisoformat(previous_stamp)
        ).days
        details.append(f"compared against {previous_stamp}")
        if gap_days > 1:
            # Still compare against the most recent good run, and say how old
            # it is.
            details.append(
                f"a gap of {gap_days} days since the last comparable check - "
                f"a change of this size may have accumulated over several days"
            )
    else:
        details.append("no earlier metrics to compare against, so this run is the baseline")

    violations = []
    for layer_key, current in measurements.items():
        trend = trend_medians(history, layer_key)
        anchor_metrics = (anchor or {}).get("layers", {}).get(layer_key)
        violations.extend(evaluate_layer(
            layer_key,
            current,
            (previous or {}).get("layers", {}).get(layer_key),
            trend,
            anchor_metrics,
            config["thresholds"][layer_key],
        ))
        if trend:
            details.append(
                f"{layer_key}: median of {trend['sample_size']} run(s) is "
                f"{trend['feature_count']:,.0f} features"
            )

    try:
        violations, suppressed = apply_suppressions(violations, config, date_stamp)
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("The suppressions block in config.yml is not usable: %s", reason)
        return CheckResult(
            "SYSTEM_FAIL",
            "The daily integrity check stopped because the suppressions section "
            "of its configuration could not be read. No verdict was reached and "
            "the backups are untouched.",
            [], [reason], {}, date_stamp, code_version,
        )

    # Kept out of the violation list and out of status_from, so findings do
    # not block monthly promotion. See the "Validity findings" section above.
    findings = []
    for layer_key, current in measurements.items():
        for finding in (outside_bc_finding(layer_key, current),
                        null_geometry_finding(layer_key, current)):
            if finding:
                logger.warning("%s", finding)
                findings.append(finding)

    status = status_from(violations, has_comparison=previous is not None)
    details.extend(violation.message for violation in violations)
    details.extend(findings)
    details.extend(f"suppressed: {violation.message}" for violation in suppressed)

    metrics = {
        "metrics_version": METRICS_VERSION,
        "date_stamp": date_stamp,
        "status": status,
        "code_version": code_version,
        "config_fingerprint": config_fingerprint(config),
        "collection_started_utc": utc_stamp(started),
        "collection_completed_utc": utc_stamp(utc_now()),
        "previous_metrics_file": metrics_key(config, previous_stamp) if previous_stamp else None,
        "monthly_anchor_file": anchor_key,
        "trend_window_runs": len(history),
        "validity_findings": findings,
        "failures": [
            {"layer": v.layer, "rule": v.rule, "severity": v.severity,
             "comparison": v.comparison, "message": v.message}
            for v in violations
        ],
        "suppressed": [
            {"layer": v.layer, "rule": v.rule, "message": v.message} for v in suppressed
        ],
        "layers": measurements,
    }

    try:
        written = write_metrics(store, config, date_stamp, metrics)
        details.append(f"wrote {written}")
    except Exception as exc:
        reason = safe_reason(exc)
        logger.error("Checks could not write the metrics file: %s", reason)
        details.append(reason)
        if status != "DATA_FAIL":
            return CheckResult(
                "SYSTEM_FAIL",
                f"The daily integrity check ran, but could not save its "
                f"measurements to storage, so tomorrow's check has nothing "
                f"to compare against.",
                [], details, metrics, date_stamp, code_version,
            )
        # A storage problem must not hide a data problem. The DATA_FAIL is
        # still reported, and the failed write is listed in the details.
        logger.error("Reporting DATA_FAIL despite the storage failure above")

    logger.info("%s for %s, %d rule(s) broken", status, date_stamp, len(violations))
    return CheckResult(
        status,
        summarise(status, date_stamp, measurements, violations, findings),
        [violation.message for violation in violations],
        details,
        metrics,
        date_stamp,
        code_version,
    )

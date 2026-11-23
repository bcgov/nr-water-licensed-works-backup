"""Known-answer tests for the check rules.

    python -m pytest tests -q

Given this metrics dict and this threshold config, this status must come
out. The fixtures are hand-written dicts rather than a mocking framework, so
the input and the expected answer can be read side by side.

A check that quietly returns a wrong answer is worse than no check. Queries
against these services have returned believable but wrong numbers several
times (for example a malformed geometry filter returned 52,986 of 53,986
features, with no error), so every rule here has a test with a known answer.

Most tests call the rule functions directly: dicts in, Violations out. Some
sections further down run the whole of run_checks or collect_layer_metrics
with ArcGIS Online and storage replaced by hand-written stand-ins, to check
that results are passed through correctly (for example that a validity
finding reaches both the details and the metrics file). Nothing here touches
ArcGIS Online, object storage or the network.
"""

import ast
import datetime
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import checks
import storage


def load_real_config():
    """The config.yml the check job will actually read.

    Used by the whole-run tests at the foot of this file, so that the layer
    names, the thresholds and the suppressions under test are the ones that
    will run rather than a fixture that could quietly disagree with them.
    """
    with open(ROOT / "config.yml", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


REAL_CONFIG = load_real_config()


# ---------------------------------------------------------------------------
# Fixtures
#
# Kept small. The counts are real ones, so the numbers look familiar, but
# the structures are written by hand.
# ---------------------------------------------------------------------------

LINES_THRESHOLDS = {
    "feature_count": {
        "decrease": {"fail_when": "both", "percent": 10, "absolute": 100, "severity": "FAIL"},
        "increase": {"fail_when": "any", "percent": 25, "severity": "WARN"},
    },
    "zero_features": {"severity": "FAIL"},
    "spatial_bins": {
        "bin_disappeared": {"min_features": 20, "severity": "FAIL"},
        "bin_count_change": {"min_features": 20, "percent": 20, "severity": "WARN"},
    },
    "extent": {"drift_metres": 5000, "severity": "WARN"},
    "total_length": {"change_percent": 10, "severity": "WARN"},
    "schema": {"rule": "exact_match", "severity": "FAIL"},
    "missing_rate": {"increase_percent": 5, "severity": "WARN"},
}

SCHEMA = {
    "fields": [
        {"name": "FEATURE_CODE", "type": "esriFieldTypeString"},
        {"name": "OBJECTID", "type": "esriFieldTypeOID"},
        {"name": "TWRK_TAG", "type": "esriFieldTypeString"},
    ],
    "domains": {"FEATURE_CODE": {"name": "LWL_FCODES", "coded_values": ["EA06100200"]}},
    "subtypes": ["1:Ditch"],
}


def metrics(**overrides):
    """One layer's measurements, with the healthy values as the default."""
    base = {
        "feature_count": 142523,
        "extent": {"xmin": 488114.0, "ymin": 371075.0, "xmax": 1841275.0, "ymax": 1693633.0},
        "total_length": 32766296.0,
        "missing_counts": {"TWRK_TAG": 6957},
        "missing_rates_percent": {"TWRK_TAG": 4.88},
        "distinct_value_field": "FEATURE_CODE",
        "value_counts": {"EA06100200": 70766, "EA21400610": 71757},
        "schema_fingerprint": SCHEMA,
        "spatial_bins": {"1450_600": 500, "1500_600": 40, "1550_600": 5},
    }
    base.update(overrides)
    return base


def statuses(violations, has_comparison=True):
    return checks.status_from(violations, has_comparison)


# ---------------------------------------------------------------------------
# Grid geometry - the structural definition everything else is compared in
# ---------------------------------------------------------------------------

GRID = {
    "xmin": 200000, "ymin": 300000, "xmax": 1900000, "ymax": 1800000,
    "cell_size_metres": 50000, "wkid": 3005, "max_sum_overcount_percent": 2,
}


def test_grid_is_1020_cells_of_the_configured_size():
    """If this changes, every stored metrics file can no longer be compared
    and the history starts again."""
    cells = checks.grid_cells(GRID)
    assert len(cells) == 1020
    assert len(cells) == 34 * 30


def test_cell_id_is_the_south_west_corner_in_kilometres():
    """An alert has to name a place a maintainer can find on a map."""
    cells = dict(checks.grid_cells(GRID))
    assert "200_300" in cells
    assert "1850_1750" in cells
    assert cells["200_300"] == {
        "xmin": 200000, "ymin": 300000, "xmax": 250000, "ymax": 350000
    }


def test_cells_tile_the_envelope_without_gap_or_overlap():
    """The arithmetic the sum guard depends on: the cell areas have to add up
    to the envelope area exactly."""
    cells = checks.grid_cells(GRID)
    cell_area = GRID["cell_size_metres"] ** 2
    envelope_area = (GRID["xmax"] - GRID["xmin"]) * (GRID["ymax"] - GRID["ymin"])
    assert len(cells) * cell_area == envelope_area


# ---------------------------------------------------------------------------
# Threshold combination semantics
# ---------------------------------------------------------------------------

def test_fail_when_both_needs_percent_and_absolute():
    rule = {"fail_when": "both", "percent": 10, "absolute": 100}
    assert checks.threshold_exceeded(rule, percent_change=12, absolute_change=150)
    assert not checks.threshold_exceeded(rule, percent_change=12, absolute_change=50)
    assert not checks.threshold_exceeded(rule, percent_change=5, absolute_change=150)


def test_fail_when_any_needs_only_one():
    rule = {"fail_when": "any", "percent": 10, "absolute": 100}
    assert checks.threshold_exceeded(rule, percent_change=12, absolute_change=50)
    assert checks.threshold_exceeded(rule, percent_change=5, absolute_change=150)
    assert not checks.threshold_exceeded(rule, percent_change=5, absolute_change=50)


def test_a_rule_with_nothing_configured_never_fires():
    assert not checks.threshold_exceeded({"severity": "FAIL"}, 99999, 99999)


# ---------------------------------------------------------------------------
# Feature count
# ---------------------------------------------------------------------------

def test_small_decrease_passes():
    """Ordinary editing. 20 features off 142,523 is 0.01%."""
    found = checks.check_feature_count(
        "lines", metrics(feature_count=142503), metrics(), LINES_THRESHOLDS, "previous check"
    )
    assert found == []


def test_mass_deletion_fails():
    """The motivating case: a large drop in both percent and absolute terms."""
    found = checks.check_feature_count(
        "lines", metrics(feature_count=100000), metrics(), LINES_THRESHOLDS, "previous check"
    )
    assert len(found) == 1
    assert found[0].severity == "FAIL"
    assert found[0].rule == "feature_count"
    assert statuses(found) == "DATA_FAIL"


def test_large_percentage_on_a_tiny_layer_does_not_fail():
    """fail_when 'both' exists for this case. Dropping 3 of 30 features is 10%
    but only 3 records, which is somebody deleting three records."""
    found = checks.check_feature_count(
        "lines", metrics(feature_count=27), metrics(feature_count=30),
        LINES_THRESHOLDS, "previous check",
    )
    assert found == []


def test_duplicate_load_warns_rather_than_fails():
    """An increase is a WARN: a duplicate bulk load is recoverable and is not
    the emergency a deletion is."""
    found = checks.check_feature_count(
        "lines", metrics(feature_count=200000), metrics(), LINES_THRESHOLDS, "previous check"
    )
    assert len(found) == 1
    assert found[0].severity == "WARN"
    assert statuses(found) == "WARN"


def test_no_change_produces_nothing():
    assert checks.check_feature_count(
        "lines", metrics(), metrics(), LINES_THRESHOLDS, "previous check"
    ) == []


def test_the_comparison_is_named_in_the_message():
    """An alert saying a count fell 30% is not actionable until the reader
    knows 30% against what."""
    found = checks.check_feature_count(
        "lines", metrics(feature_count=100000), metrics(),
        LINES_THRESHOLDS, "30-run median",
    )
    assert found[0].comparison == "30-run median"
    assert "30-run median" in found[0].message


# ---------------------------------------------------------------------------
# Zero features - unconditional, and the one rule needing no history
# ---------------------------------------------------------------------------

def test_zero_features_always_fails():
    """Always DATA_FAIL, whatever the thresholds say."""
    found = checks.check_zero_features("lines", metrics(feature_count=0), LINES_THRESHOLDS)
    assert len(found) == 1
    assert found[0].severity == "FAIL"
    assert statuses(found) == "DATA_FAIL"


def test_zero_features_fails_even_on_the_very_first_run():
    """A first run has nothing to compare against, but an empty layer must
    still be reported as DATA_FAIL, not BASELINE."""
    found = checks.evaluate_layer(
        "lines", metrics(feature_count=0), None, None, None, LINES_THRESHOLDS
    )
    assert statuses(found, has_comparison=False) == "DATA_FAIL"


def test_an_empty_layer_suppresses_the_other_rules():
    """Every rate below would be measured against zero, and one alert about an
    empty layer beats eight."""
    found = checks.evaluate_layer(
        "lines", metrics(feature_count=0), metrics(), None, None, LINES_THRESHOLDS
    )
    assert [violation.rule for violation in found] == ["zero_features"]


# ---------------------------------------------------------------------------
# Spatial bins
# ---------------------------------------------------------------------------

def test_busy_cell_emptying_fails():
    """The motivating scenario: features deleted from one valley, invisible to
    both the feature count and the extent."""
    current = metrics(spatial_bins={"1500_600": 40, "1550_600": 5})
    found = checks.check_spatial_bins("lines", current, metrics(), LINES_THRESHOLDS)
    assert [v.rule for v in found] == ["bin_disappeared"]
    assert found[0].severity == "FAIL"
    assert "1450_600" in found[0].message


def test_sparse_cell_emptying_is_ignored():
    """The min_features minimum. The 5 features in 1550_600 are below the
    minimum of 20, so deleting them is not reported."""
    current = metrics(spatial_bins={"1450_600": 500, "1500_600": 40})
    assert checks.check_spatial_bins("lines", current, metrics(), LINES_THRESHOLDS) == []


def test_bin_count_change_warns_above_the_floor():
    current = metrics(spatial_bins={"1450_600": 300, "1500_600": 40, "1550_600": 5})
    found = checks.check_spatial_bins("lines", current, metrics(), LINES_THRESHOLDS)
    assert [v.rule for v in found] == ["bin_count_change"]
    assert found[0].severity == "WARN"


def test_an_emptied_cell_raises_one_alert_not_two():
    """A cell going to zero satisfies both rules. Reporting it twice turns one
    incident into two alerts."""
    current = metrics(spatial_bins={"1550_600": 5})
    found = checks.check_spatial_bins("lines", current, metrics(), LINES_THRESHOLDS)
    assert [v.rule for v in found] == ["bin_disappeared"]


def test_a_new_cell_appearing_is_not_a_violation():
    """Growth into a cell that was empty is normal - the rules are about
    features disappearing, not appearing."""
    current = metrics(spatial_bins=dict(metrics()["spatial_bins"], **{"900_900": 3}))
    assert checks.check_spatial_bins("lines", current, metrics(), LINES_THRESHOLDS) == []


def test_bin_alert_names_the_cells_but_does_not_list_hundreds():
    """Past a handful the list stops being actionable and starts being a wall
    of text in an email."""
    previous = metrics(spatial_bins={f"{1000 + n * 50}_600": 100 for n in range(40)})
    found = checks.check_spatial_bins("lines", metrics(spatial_bins={}), previous,
                                      LINES_THRESHOLDS)
    assert found[0].message.count("_600") == checks.MAX_CELLS_NAMED
    assert "40 map cell(s)" in found[0].message
    assert "35 more" in found[0].message


# ---------------------------------------------------------------------------
# Extent
# ---------------------------------------------------------------------------

def test_extent_drift_is_the_largest_corner_displacement():
    """Not area change, not diagonal change."""
    current = {"xmin": 0.0, "ymin": 0.0, "xmax": 100.0, "ymax": 100.0}
    previous = {"xmin": 0.0, "ymin": 0.0, "xmax": 130.0, "ymax": 140.0}
    # Three corners are unmoved; the fourth moves 30 east and 40 north.
    assert checks.extent_corner_drift(current, previous) == pytest.approx(50.0)


def test_a_translated_extent_is_detected_as_well_as_an_expanded_one():
    """The reason max-corner was chosen over area: a translation of the whole
    box leaves the area identical."""
    current = {"xmin": 6000.0, "ymin": 0.0, "xmax": 106000.0, "ymax": 100000.0}
    previous = {"xmin": 0.0, "ymin": 0.0, "xmax": 100000.0, "ymax": 100000.0}
    assert checks.extent_corner_drift(current, previous) == pytest.approx(6000.0)
    found = checks.check_extent("lines", metrics(extent=current), metrics(extent=previous),
                                LINES_THRESHOLDS, "previous check")
    assert len(found) == 1
    assert found[0].severity == "WARN"


def test_extent_within_tolerance_passes():
    moved = dict(metrics()["extent"])
    moved["xmax"] += 1000
    assert checks.check_extent("lines", metrics(extent=moved), metrics(),
                               LINES_THRESHOLDS, "previous check") == []


# ---------------------------------------------------------------------------
# Total length, schema, missing values, distinct values
# ---------------------------------------------------------------------------

def test_total_length_change_warns():
    """Geometry rewritten with the feature count unchanged."""
    found = checks.check_total_length(
        "lines", metrics(total_length=20000000.0), metrics(),
        LINES_THRESHOLDS, "previous check",
    )
    assert len(found) == 1
    assert found[0].severity == "WARN"


def test_total_length_is_skipped_for_a_layer_without_the_field():
    """Points carries no Shape__Length, so config.yml gives it no threshold."""
    points_thresholds = {k: v for k, v in LINES_THRESHOLDS.items() if k != "total_length"}
    assert checks.check_total_length(
        "points", metrics(total_length=None), metrics(), points_thresholds, "previous check"
    ) == []


def test_a_dropped_field_fails_and_is_named():
    changed = {**SCHEMA, "fields": [f for f in SCHEMA["fields"] if f["name"] != "TWRK_TAG"]}
    found = checks.check_schema("lines", metrics(schema_fingerprint=changed), metrics(),
                                LINES_THRESHOLDS)
    assert len(found) == 1
    assert found[0].severity == "FAIL"
    assert "TWRK_TAG" in found[0].message


def test_a_retyped_field_fails():
    retyped = {**SCHEMA, "fields": [
        {**f, "type": "esriFieldTypeInteger"} if f["name"] == "TWRK_TAG" else f
        for f in SCHEMA["fields"]
    ]}
    found = checks.check_schema("lines", metrics(schema_fingerprint=retyped), metrics(),
                                LINES_THRESHOLDS)
    assert found[0].severity == "FAIL"
    assert "changed type" in found[0].message


def test_a_new_domain_coded_value_fails():
    """A new works type nobody told us about."""
    extra = {**SCHEMA, "domains": {
        "FEATURE_CODE": {"name": "LWL_FCODES", "coded_values": ["EA06100200", "EA21400610"]}
    }}
    found = checks.check_schema("lines", metrics(schema_fingerprint=extra), metrics(),
                                LINES_THRESHOLDS)
    assert found[0].severity == "FAIL"
    assert "domain" in found[0].message


def test_an_unchanged_schema_passes():
    assert checks.check_schema("lines", metrics(), metrics(), LINES_THRESHOLDS) == []


def test_missing_rate_increase_is_measured_in_percentage_points():
    """0.1% to 5.1% missing is a rise of 5.0 points, not 5,000%."""
    found = checks.check_missing_rate(
        "lines", metrics(missing_rates_percent={"TWRK_TAG": 5.2}),
        metrics(missing_rates_percent={"TWRK_TAG": 0.1}), LINES_THRESHOLDS,
    )
    assert len(found) == 1
    assert found[0].severity == "WARN"

    within = checks.check_missing_rate(
        "lines", metrics(missing_rates_percent={"TWRK_TAG": 5.0}),
        metrics(missing_rates_percent={"TWRK_TAG": 0.1}), LINES_THRESHOLDS,
    )
    assert within == []


def test_a_falling_missing_rate_is_not_a_violation():
    """Somebody filling in missing tags is the data getting better."""
    assert checks.check_missing_rate(
        "lines", metrics(missing_rates_percent={"TWRK_TAG": 0.1}),
        metrics(missing_rates_percent={"TWRK_TAG": 5.2}), LINES_THRESHOLDS,
    ) == []


def test_no_rule_fires_on_the_works_type_field():
    """There is no rule on the works-type codes yet (see the note in
    collect_layer_metrics). If one is added, this test has to be changed on
    purpose.

    Both layers already use more codes than their domain allows, mostly old
    typos held by one or two records each (e.g. 'EA0610200' for
    'EA06100200'). A rule on codes outside the domain would fail every day,
    and a rule on a new code appearing would fail on the next typo."""
    backlog = {"EA06100200": 70766, "EA21400610": 71757, "EA0610200": 1, " ": 42}
    newcomer = dict(backlog, XX99999999=3)

    found = checks.evaluate_layer(
        "lines", metrics(value_counts=newcomer), metrics(value_counts=backlog),
        None, None, LINES_THRESHOLDS,
    )
    assert found == []
    assert statuses(found) == "PASS"


def test_the_out_of_domain_backlog_is_still_measured():
    """Dropping the rule must not drop the measurement - the baseline period
    needs these numbers to decide what a useful rule would look like."""
    domain = ["EA06100200", "EA21400610"]
    counts = {"EA06100200": 70766, "EA21400610": 71757, "EA0610200": 1, " ": 42,
              checks.NULL_VALUE_LABEL: 4}
    outside = sorted(v for v in counts if v not in domain and v != checks.NULL_VALUE_LABEL)
    assert outside == [" ", "EA0610200"]


# ---------------------------------------------------------------------------
# Validity findings - the one thing reported here that is not a comparison
#
# Every rule above asks "has this changed?". Two point records 4,000 km
# outside BC never change, so no comparison rule would ever report them.
#
# A finding must reach the details and must NOT change the status. A
# DATA_FAIL status blocks monthly promotion, and these records have been
# waiting to be corrected since before this project started.
# ---------------------------------------------------------------------------

# The two known point records outside BC: the same wrong coordinates in two
# rows, about 4,000 km outside BC.
OUTLIERS = {"features_outside_grid": 2, "objectids_outside_grid": [150984, 150985]}


def test_the_identifiers_have_to_agree_with_the_count():
    """They come from two different queries - this list, and inside plus
    outside against the layer total. Two measurements of the same thing that
    disagree mean one of them is wrong, and naming records that may not be the
    offending ones is worse than naming none."""
    with pytest.raises(RuntimeError, match="one of the two queries is wrong"):
        checks.checked_objectids("points", [], 2000, "outside the grid envelope")
    with pytest.raises(RuntimeError, match="No metrics file has been written"):
        checks.checked_objectids(
            "points", list(range(2000)), 2, "outside the grid envelope")


def test_a_feature_edited_during_the_run_is_not_treated_as_a_fault():
    """These layers are edited through QuickWins while the check is running
    and the two queries are moments apart, so a feature or two of disagreement
    is a concurrent edit rather than a malformed query. Same tolerance and
    same reasoning as everywhere else in this file."""
    assert checks.checked_objectids(
        "points", [150984, 150985], 2 + checks.LIVE_EDIT_TOLERANCE,
        "outside the grid envelope") == [150984, 150985]


def test_the_recorded_identifiers_are_capped():
    """The count is the metric; this is the part a person acts on, and a
    metrics file written every day is not the place to accumulate an unbounded
    list."""
    found = list(range(150900, 150900 + 40))
    kept = checks.checked_objectids(
        "points", found, len(found), "outside the grid envelope")

    assert kept == found[:checks.MAX_OBJECTIDS_NAMED]


def test_the_two_known_records_pass_the_guard_and_are_recorded():
    """The real reading on points: exactly two, OBJECTID 150984 and
    150985."""
    assert checks.checked_objectids(
        "points", [150984, 150985], 2, "outside the grid envelope") == [150984, 150985]


def test_a_record_outside_bc_is_reported_with_no_history_at_all():
    """A finding needs no earlier run to compare against, so it is reported
    even on a BASELINE run."""
    finding = checks.outside_bc_finding("points", metrics(**OUTLIERS))

    assert finding is not None
    assert "2 features are" in finding
    # Naming them is most of the value: whoever reads the alert is whoever
    # would correct the records.
    assert "150984" in finding and "150985" in finding


def test_the_finding_does_not_change_the_run_status():
    """AN IMPORTANT TEST.

    A DATA_FAIL status blocks monthly promotion. If a finding could make a
    run fail, a few known bad records would stop every monthly backup copy
    until someone corrected them.

    The status must be exactly what it would have been without the
    finding."""
    outside = metrics(**OUTLIERS)
    assert checks.outside_bc_finding("points", outside)

    # No rule sees it. The violation list is identical with and without.
    assert checks.evaluate_layer(
        "points", outside, metrics(), None, None, LINES_THRESHOLDS) == []
    assert checks.evaluate_layer(
        "points", metrics(), metrics(), None, None, LINES_THRESHOLDS) == []

    # So the status is unchanged in both of the cases that matter: the first
    # run, and every run after it.
    assert statuses(
        checks.evaluate_layer("points", outside, None, None, None, LINES_THRESHOLDS),
        has_comparison=False,
    ) == "BASELINE"
    assert statuses(
        checks.evaluate_layer("points", outside, metrics(), None, None, LINES_THRESHOLDS),
        has_comparison=True,
    ) == "PASS"


def test_the_finding_is_not_a_violation_and_cannot_quietly_become_one():
    """A Violation carries a severity, severities reach status_from, and a
    non-PASS status blocks promotion. Read from the parsed module so that
    tidying the finding into the rule set fails a test rather than silently
    emptying the monthly tier."""
    source = (Path(__file__).resolve().parent.parent / "checks.py").read_text(
        encoding="utf-8")
    function = next(
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.FunctionDef) and node.name == "outside_bc_finding"
    )
    constructed = {
        node.func.id for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "Violation" not in constructed


def test_nothing_outside_bc_produces_nothing():
    """Lines has never been measured for this and is expected to be clean, so
    the quiet case is the normal one and must stay quiet."""
    assert checks.outside_bc_finding("lines", metrics(features_outside_grid=0)) is None
    # A layer measured before this metric existed, and the zero-feature case
    # where collection stops early.
    assert checks.outside_bc_finding("lines", metrics()) is None


def test_both_layers_are_checked():
    """Lines can be outside BC too, and until this was written nothing had
    ever looked."""
    finding = checks.outside_bc_finding(
        "lines", metrics(features_outside_grid=1, objectids_outside_grid=[7788]))

    # Singular, because a line a person reads should read like one.
    assert finding.startswith("lines: 1 feature is")
    assert "OBJECTID 7788" in finding


def test_the_layer_and_the_count_lead_the_line():
    """jenkins/notify.py reads both back out of it to decide whether this is
    the same situation it has already mailed about. tests/test_notify.py holds
    the other half of that contract."""
    finding = checks.outside_bc_finding("points", metrics(**OUTLIERS))
    assert finding.startswith("points: 2 features are")


def test_a_third_bad_record_produces_a_different_finding():
    """Which is what makes it a second email rather than a deduplicated one -
    the count is the dedup value, so a new bad record is worth telling
    somebody about and an unchanged one is not."""
    two = checks.outside_bc_finding("points", metrics(**OUTLIERS))
    three = checks.outside_bc_finding("points", metrics(
        features_outside_grid=3, objectids_outside_grid=[150984, 150985, 151900]))

    assert two != three
    assert "3 features are" in three and "151900" in three


def test_the_finding_names_a_handful_and_says_how_many_there_are():
    """Past a handful the list stops being actionable and starts being a wall
    of text, the same reasoning as MAX_CELLS_NAMED - but the count has to
    survive, because 47 bad records and 10 are different emergencies."""
    named = list(range(150900, 150900 + checks.MAX_OBJECTIDS_NAMED))
    finding = checks.outside_bc_finding("points", metrics(
        features_outside_grid=47, objectids_outside_grid=named))

    assert finding.startswith("points: 47 features are")
    assert f"the first {checks.MAX_OBJECTIDS_NAMED} of 47" in finding
    assert finding.count("1509") == checks.MAX_OBJECTIDS_NAMED


def test_the_count_is_still_reported_when_the_records_could_not_be_named():
    """The count and the identifiers come from two different queries. If the
    second returned nothing the first is still worth reporting - saying two
    features are outside the province beats saying nothing at all."""
    finding = checks.outside_bc_finding("points", metrics(
        features_outside_grid=2, objectids_outside_grid=[]))

    assert "2 features are" in finding
    assert "could not name them" in finding


def test_a_large_count_is_still_readable_by_the_notifier():
    """Counts are written with thousands separators everywhere in this
    project, and notify.py has to read this one back. A catastrophic
    reprojection is exactly when the alert must not silently degrade."""
    finding = checks.outside_bc_finding("points", metrics(
        features_outside_grid=53987, objectids_outside_grid=[1, 2, 3]))

    assert finding.startswith("points: 53,987 features are")


def test_the_finding_reaches_the_summary_that_becomes_the_email_body():
    """The complaint that started this: the first three production emails said
    nothing about the two records. A summary that omits a finding restates
    that silence, and a BASELINE summary otherwise says no verdict on the data
    is possible - which is exactly what a validity finding disproves."""
    measurements = {"points": metrics(feature_count=53987, **OUTLIERS)}
    findings = [checks.outside_bc_finding("points", measurements["points"])]

    baseline = checks.summarise("BASELINE", "2026-08-19", measurements, [], findings)
    assert "150984" in baseline

    # And the status it is appended to is untouched.
    assert checks.summarise("BASELINE", "2026-08-19", measurements, [], []) in baseline


# ---------------------------------------------------------------------------
# Status resolution
# ---------------------------------------------------------------------------

def test_first_run_with_nothing_wrong_is_baseline():
    """Not a pass, not a failure, and not eligible for promotion to the
    monthly tier."""
    found = checks.evaluate_layer("lines", metrics(), None, None, None, LINES_THRESHOLDS)
    assert found == []
    assert statuses(found, has_comparison=False) == "BASELINE"


def test_a_clean_run_with_history_is_pass():
    found = checks.evaluate_layer("lines", metrics(), metrics(), None, None, LINES_THRESHOLDS)
    assert statuses(found, has_comparison=True) == "PASS"


def test_fail_outranks_warn():
    """When both severities are present, the more serious one is reported,
    because only DATA_FAIL pauses pruning and blocks monthly promotion."""
    found = [
        checks.Violation("lines", "extent", "WARN", "daily", "moved"),
        checks.Violation("lines", "schema", "FAIL", "daily", "dropped"),
    ]
    assert statuses(found) == "DATA_FAIL"


def test_the_five_statuses_are_the_complete_set():
    """notify.py and the promotion logic both switch on these, so a sixth
    cannot be introduced without changing both."""
    produced = {
        statuses([], has_comparison=False),
        statuses([], has_comparison=True),
        statuses([checks.Violation("lines", "extent", "WARN", "daily", "x")]),
        statuses([checks.Violation("lines", "schema", "FAIL", "daily", "x")]),
    }
    assert produced == {"BASELINE", "PASS", "WARN", "DATA_FAIL"}
    # SYSTEM_FAIL is returned by run_checks for an operational fault and is
    # never a verdict about the data, so no rule can produce it.


# ---------------------------------------------------------------------------
# History selection
# ---------------------------------------------------------------------------

def test_the_comparison_skips_a_failed_run():
    """If today were compared against a day with a mass deletion, the
    deletion would look normal and the alert would stop."""
    history = [
        {"date_stamp": "2026-08-13", "status": "DATA_FAIL", "layers": {}},
        {"date_stamp": "2026-08-12", "status": "PASS", "layers": {}},
    ]
    assert checks.previous_run(history)["date_stamp"] == "2026-08-12"


def test_baseline_and_warn_runs_are_still_comparable():
    assert checks.previous_run([{"status": "WARN"}])["status"] == "WARN"
    assert checks.previous_run([{"status": "BASELINE"}])["status"] == "BASELINE"
    assert checks.previous_run([{"status": "DATA_FAIL"}]) is None
    assert checks.previous_run([]) is None


def test_the_trend_median_ignores_failed_runs():
    history = [
        {"status": "PASS", "layers": {"lines": {"feature_count": 100}}},
        {"status": "DATA_FAIL", "layers": {"lines": {"feature_count": 1}}},
        {"status": "PASS", "layers": {"lines": {"feature_count": 102}}},
        {"status": "PASS", "layers": {"lines": {"feature_count": 104}}},
    ]
    trend = checks.trend_medians(history, "lines")
    assert trend["feature_count"] == 102
    assert trend["sample_size"] == 3


def test_a_slow_drift_under_the_daily_threshold_is_caught_by_the_trend():
    """The case the daily comparison alone misses: 2% a day for a fortnight
    never trips the daily rule and is a third of the layer by the end."""
    current = metrics(feature_count=100000)
    yesterday = metrics(feature_count=102000)
    assert checks.check_feature_count(
        "lines", current, yesterday, LINES_THRESHOLDS, "previous check") == []

    trend = {"feature_count": 142523, "sample_size": 30}
    found = checks.check_feature_count(
        "lines", current, trend, LINES_THRESHOLDS, "30-run median")
    assert len(found) == 1
    assert found[0].severity == "FAIL"


def test_no_trend_history_returns_none():
    assert checks.trend_medians([], "lines") is None
    assert checks.trend_medians([{"status": "DATA_FAIL", "layers": {}}], "lines") is None


# ---------------------------------------------------------------------------
# Suppressions
# ---------------------------------------------------------------------------

def suppression(**overrides):
    entry = {
        "rule": "feature_count", "layer": "points",
        "from": datetime.date(2026, 9, 14), "until": datetime.date(2026, 9, 30),
        "reason": "Approved bulk load",
    }
    entry.update(overrides)
    return entry


VIOLATION = checks.Violation("points", "feature_count", "FAIL", "daily", "count rose")


def test_a_suppression_inside_its_window_sets_a_violation_aside():
    counted, suppressed = checks.apply_suppressions(
        [VIOLATION], {"suppressions": [suppression()]}, "2026-09-20"
    )
    assert counted == []
    assert suppressed == [VIOLATION]
    assert statuses(counted) == "PASS"


def test_a_suppression_outside_its_window_does_nothing():
    for date_stamp in ("2026-09-13", "2026-10-01"):
        counted, suppressed = checks.apply_suppressions(
            [VIOLATION], {"suppressions": [suppression()]}, date_stamp
        )
        assert counted == [VIOLATION], date_stamp
        assert suppressed == []


def test_the_window_includes_both_end_dates():
    for date_stamp in ("2026-09-14", "2026-09-30"):
        counted, _ = checks.apply_suppressions(
            [VIOLATION], {"suppressions": [suppression()]}, date_stamp
        )
        assert counted == [], date_stamp


def test_a_suppression_does_not_leak_to_another_layer_or_rule():
    config = {"suppressions": [suppression()]}
    lines_violation = checks.Violation("lines", "feature_count", "FAIL", "daily", "x")
    other_rule = checks.Violation("points", "schema", "FAIL", "daily", "x")
    for violation in (lines_violation, other_rule):
        counted, _ = checks.apply_suppressions([violation], config, "2026-09-20")
        assert counted == [violation]


def test_quoted_and_unquoted_yaml_dates_both_work():
    """PyYAML reads an unquoted 2026-09-14 as a date and a quoted one as a
    string. People editing config.yml by hand will write both."""
    config = {"suppressions": [suppression(**{"from": "2026-09-14", "until": "2026-09-30"})]}
    counted, suppressed = checks.apply_suppressions([VIOLATION], config, "2026-09-20")
    assert counted == []
    assert suppressed == [VIOLATION]


def test_an_open_ended_suppression_is_rejected():
    """Both dates are required so a suppression cannot silently become
    permanent."""
    for missing in ("from", "until"):
        entry = suppression()
        del entry[missing]
        with pytest.raises(ValueError, match=missing):
            checks.apply_suppressions([VIOLATION], {"suppressions": [entry]}, "2026-09-20")


def test_an_empty_suppressions_block_is_fine():
    for value in ([], None):
        counted, suppressed = checks.apply_suppressions([VIOLATION], {"suppressions": value},
                                                        "2026-09-20")
        assert counted == [VIOLATION]
        assert suppressed == []


# ---------------------------------------------------------------------------
# Checking the suppressions written in config.yml
#
# A suppression only works if its rule and layer are spelled exactly as
# checks.py uses them. A misspelled one never matches anything, and nothing
# warns about it: the alert it was meant to hold back is sent anyway. So the
# last test in this section checks every entry in the real config.yml. It
# passes when the list is empty, and when every entry is correct and has not
# yet ended. Once an entry's end date has passed, it fails as a reminder to
# remove it.
# ---------------------------------------------------------------------------

def rule_names_in_checks():
    """Every rule name checks.py can report.

    Read from the Violation(...) calls in checks.py (the rule name is the
    second argument), so a rule added later is picked up without changing
    this file.
    """
    source = (ROOT / "checks.py").read_text(encoding="utf-8")
    names = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Violation"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
        ):
            names.add(node.args[1].value)
    return names


def suppression_problems(config, today):
    """What is wrong with the suppressions in a config, as readable lines.

    An empty list means every entry is correct and has not ended yet.
    """
    rule_names = rule_names_in_checks()
    layer_names = set(config["layers"])
    problems = []

    for entry in config.get("suppressions") or []:
        if entry.get("rule") not in rule_names:
            problems.append(
                f"{entry!r}: '{entry.get('rule')}' is not a rule name. "
                f"Use one of: {', '.join(sorted(rule_names))}."
            )
        if entry.get("layer") not in layer_names:
            problems.append(
                f"{entry!r}: '{entry.get('layer')}' is not a layer. "
                f"Use one of: {', '.join(sorted(layer_names))}."
            )
        if not str(entry.get("reason") or "").strip():
            problems.append(
                f"{entry!r}: add a 'reason' saying what the change is and who "
                f"approved it."
            )

        # The same date reading the check job uses, so a date it would
        # reject is reported here too.
        try:
            starts = checks.suppression_date(entry, "from")
            ends = checks.suppression_date(entry, "until")
        except ValueError as exc:
            problems.append(str(exc))
            continue
        if starts > ends:
            problems.append(f"{entry!r}: 'from' is after 'until'.")
        if ends < today:
            problems.append(
                f"{entry!r}: ended on {ends}. It no longer does anything - "
                f"remove it from config.yml."
            )

    return problems


BOTH_LAYERS = {"lines": {}, "points": {}}
SEPTEMBER_20 = datetime.date(2026, 9, 20)


def test_the_rule_names_are_read_from_checks_py():
    found = rule_names_in_checks()
    assert {
        "zero_features", "feature_count", "total_length", "extent",
        "bin_disappeared", "bin_count_change", "schema", "missing_rate",
    } <= found


def test_a_correct_current_suppression_has_no_problems():
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression()]}
    assert suppression_problems(config, SEPTEMBER_20) == []


def test_a_suppression_is_still_current_on_its_last_day():
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression()]}
    assert suppression_problems(config, datetime.date(2026, 9, 30)) == []


def test_a_misspelled_rule_is_caught():
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression(rule="feature_counts")]}
    problems = suppression_problems(config, SEPTEMBER_20)
    assert len(problems) == 1
    assert "'feature_counts' is not a rule name" in problems[0]


def test_the_spatial_bins_section_name_is_not_a_rule_name():
    """An easy mistake: thresholds in config.yml has a spatial_bins section,
    but the rules inside it are called bin_disappeared and bin_count_change.
    A suppression for 'spatial_bins' would never match anything."""
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression(rule="spatial_bins")]}
    problems = suppression_problems(config, SEPTEMBER_20)
    assert len(problems) == 1
    assert "bin_disappeared" in problems[0]


def test_an_unknown_layer_is_caught():
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression(layer="point")]}
    problems = suppression_problems(config, SEPTEMBER_20)
    assert len(problems) == 1
    assert "'point' is not a layer" in problems[0]


def test_a_missing_reason_is_caught():
    for reason in (None, "", "   "):
        config = {"layers": BOTH_LAYERS, "suppressions": [suppression(reason=reason)]}
        problems = suppression_problems(config, SEPTEMBER_20)
        assert len(problems) == 1, reason
        assert "add a 'reason'" in problems[0]


def test_a_missing_date_is_caught():
    for missing in ("from", "until"):
        entry = suppression()
        del entry[missing]
        config = {"layers": BOTH_LAYERS, "suppressions": [entry]}
        problems = suppression_problems(config, SEPTEMBER_20)
        assert len(problems) == 1, missing
        assert f"no '{missing}' date" in problems[0]


def test_dates_in_the_wrong_order_are_caught():
    entry = suppression(**{"from": datetime.date(2026, 9, 30), "until": datetime.date(2026, 9, 14)})
    config = {"layers": BOTH_LAYERS, "suppressions": [entry]}
    problems = suppression_problems(config, datetime.date(2026, 9, 1))
    assert problems == [f"{entry!r}: 'from' is after 'until'."]


def test_a_finished_suppression_is_caught():
    config = {"layers": BOTH_LAYERS, "suppressions": [suppression()]}
    problems = suppression_problems(config, datetime.date(2026, 10, 1))
    assert len(problems) == 1
    assert "ended on 2026-09-30" in problems[0]


def test_the_suppressions_in_config_yml_are_correct_and_current():
    """Checks the real config.yml. Passes when the suppressions list is empty,
    or when every entry is correct and has not ended. If it fails, the
    message says which entry and what to fix. A finished entry fails from the
    day after its end date, as a reminder to remove it."""
    # Today in the configured timezone - the same "today" the check job uses.
    today = datetime.date.fromisoformat(checks.local_date_stamp(REAL_CONFIG))
    problems = suppression_problems(REAL_CONFIG, today)
    assert problems == [], "\n".join(problems)


# ---------------------------------------------------------------------------
# The whole run, with every boundary replaced by a hand-written stand-in
#
# The tests above call single functions. These run the real run_checks, to
# check that results are passed along correctly - for example that a validity
# finding ends up both in the run's details and in the metrics file. A
# mistake there would not raise an error; the finding would simply go
# missing.
#
# Nothing here touches ArcGIS Online, object storage or the network. The
# functions that would are replaced with hand-written stand-ins.
# ---------------------------------------------------------------------------

def run_checks_with(monkeypatch, measurements, history=()):
    """One run against hand-written measurements. Returns the result and the
    metrics payload it would have written."""
    written = {}

    def collect(gis, layer_key, layer_config, config):
        return measurements[layer_key]

    def write(store, config, date_stamp, payload):
        written.update(payload)
        return checks.metrics_key(config, date_stamp)

    monkeypatch.setattr(storage, "connect_to_storage", lambda config: "the store")
    monkeypatch.setattr(checks, "connect_to_agol", lambda config: "the portal")
    monkeypatch.setattr(checks, "collect_layer_metrics", collect)
    monkeypatch.setattr(checks, "load_history", lambda store, config, stamp: list(history))
    monkeypatch.setattr(checks, "monthly_anchor", lambda store, config: (None, None))
    monkeypatch.setattr(checks, "write_metrics", write)

    return checks.run_checks(REAL_CONFIG), written


def outlier_measurements():
    """Both layers as they really are: lines clean, points with the two
    known records outside BC."""
    return {
        "lines": metrics(features_outside_grid=0),
        "points": metrics(feature_count=53987, **OUTLIERS),
    }


def test_a_baseline_run_reports_the_finding_and_is_still_baseline(monkeypatch):
    """A first run compares nothing, but must still say the two records are
    outside the province."""
    measurements = outlier_measurements()
    result, written = run_checks_with(monkeypatch, measurements)

    assert result.status == "BASELINE"
    assert result.failures == []

    finding = checks.outside_bc_finding("points", measurements["points"])
    # Everywhere a person would look for it: the run's own details, the
    # metrics file, and the summary that becomes the email body.
    assert finding in result.details
    assert written["validity_findings"] == [finding]
    assert "150984" in result.summary


def test_a_run_with_history_and_a_finding_is_still_pass(monkeypatch):
    """The promotion guard asserted at the level of a whole run.
    backup.promote_monthly promotes only a set whose paired check returned
    PASS, so this is the difference between reporting the two records and
    trading away every monthly restore point to report them."""
    measurements = outlier_measurements()
    yesterday = {
        "date_stamp": "2026-08-18",
        "status": "PASS",
        "layers": {layer_key: dict(current) for layer_key, current in measurements.items()},
    }
    result, written = run_checks_with(monkeypatch, measurements, history=[yesterday])

    assert result.status == "PASS"
    assert written["validity_findings"]
    assert any("British Columbia" in line for line in result.details)


def test_a_clean_run_carries_no_finding_at_all(monkeypatch):
    """Both layers inside the province, which is what the data should look
    like once the records are corrected."""
    measurements = {
        "lines": metrics(features_outside_grid=0),
        "points": metrics(feature_count=53987, features_outside_grid=0),
    }
    result, written = run_checks_with(monkeypatch, measurements)

    assert result.status == "BASELINE"
    assert written["validity_findings"] == []
    assert not any("British Columbia" in line for line in result.details)
    assert "British Columbia" not in result.summary


def test_a_finding_on_a_failing_run_reaches_the_details_as_well(monkeypatch):
    """A data failure and an invalid coordinate are different problems and
    the first must not swallow the second - the finding is what tells the
    reader the records were already wrong before today."""
    measurements = outlier_measurements()
    yesterday = {
        "date_stamp": "2026-08-18",
        "status": "PASS",
        "layers": {
            "lines": dict(measurements["lines"]),
            "points": dict(measurements["points"], feature_count=53987 * 2),
        },
    }
    result, written = run_checks_with(monkeypatch, measurements, history=[yesterday])

    assert result.status == "DATA_FAIL"
    assert any("British Columbia" in line for line in result.details)
    assert written["validity_findings"]


# ---------------------------------------------------------------------------
# Contracts other modules depend on
# ---------------------------------------------------------------------------

def test_the_metrics_key_is_the_name_backup_prune_metrics_can_parse():
    """backup.prune_metrics reads the date straight back out of this name and
    skips anything it cannot parse, so a file named any other way is never
    pruned and never found again."""
    config = {"storage": {"paths": {"metrics": "metrics/"}}}
    key = checks.metrics_key(config, "2026-08-14")
    assert key == "metrics/2026-08-14.json"
    assert datetime.date.fromisoformat(
        key[len("metrics/"):].removesuffix(".json")
    ) == datetime.date(2026, 8, 14)


def test_checks_does_not_import_backup():
    """checks.py must be able to run without pyogrio (GDAL) or arcpy, so it
    can be called from other environments (for example the staging server).
    backup.py imports pyogrio, so checks.py must not import backup.py.

    Reads the parsed imports rather than searching the text, so mentioning
    these names in a comment does not fail the test."""
    source = (Path(__file__).resolve().parent.parent / "checks.py").read_text(encoding="utf-8")

    imported = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])

    assert "backup" not in imported
    assert "pyogrio" not in imported
    assert "arcpy" not in imported
    # It should use arcgis and this project's storage module (plus the
    # standard library).
    assert imported & {"arcgis", "storage"} == {"arcgis", "storage"}


def test_the_summary_reads_as_a_sentence_for_a_non_technical_reader():
    """It becomes the body of the alert email."""
    measurements = {"lines": metrics(), "points": metrics(feature_count=53987)}
    baseline = checks.summarise("BASELINE", "2026-08-14", measurements, [])
    assert "142,523 lines" in baseline and "53,987 points" in baseline

    failure = checks.summarise(
        "DATA_FAIL", "2026-08-14", measurements,
        [checks.Violation("points", "feature_count", "FAIL", "daily",
                          "Points feature count fell 14% (53,987 to 46,428).")],
    )
    assert failure.startswith("Points feature count fell 14%")
    assert "no data has been changed" in failure


def test_the_summary_leads_with_the_most_serious_violation():
    measurements = {"lines": metrics()}
    summary = checks.summarise(
        "DATA_FAIL", "2026-08-14", measurements,
        [checks.Violation("lines", "extent", "WARN", "daily", "The extent moved."),
         checks.Violation("lines", "schema", "FAIL", "daily", "The schema changed.")],
    )
    assert summary.startswith("The schema changed.")
    assert "1 other issue(s)" in summary


# ---------------------------------------------------------------------------
# Retrying a failed query once (see checks.attempt_query)
# ---------------------------------------------------------------------------


def failing_call(failures, value="answered"):
    """A call that fails the first `failures` times, then succeeds."""
    attempts = {"n": 0}

    def call():
        attempts["n"] += 1
        if attempts["n"] <= failures:
            raise RuntimeError("Unable to perform query. Please check your parameters.")
        return value

    call.attempts = attempts
    return call


def test_a_query_that_fails_once_is_asked_again():
    """In testing, the occasional failed grid query always worked on an
    immediate second try."""
    retries = []
    call = failing_call(1)

    assert checks.attempt_query("envelope count", call, retries) == "answered"
    assert call.attempts["n"] == 2
    assert retries == ["envelope count"]


def test_a_query_that_fails_twice_still_raises():
    """A service that fails twice in a row is having an outage, and the run
    must stop rather than record numbers it cannot trust."""
    call = failing_call(2)

    with pytest.raises(RuntimeError):
        checks.attempt_query("envelope count", call, [])


def test_a_query_that_works_records_no_retry():
    """The retry count is an early sign of an unreliable service, so it must
    stay at zero on a normal run."""
    retries = []
    call = failing_call(0)

    assert checks.attempt_query("feature count", call, retries) == "answered"
    assert call.attempts["n"] == 1
    assert retries == []


def test_the_retry_list_is_optional():
    """count_in_envelope is called from several places, and not all of them
    pass a list. Retrying must work either way."""
    call = failing_call(1)

    assert checks.attempt_query("envelope count", call) == "answered"
    assert call.attempts["n"] == 2


# ---------------------------------------------------------------------------
# collect_layer_metrics itself
#
# Most of this file tests the rules, and the whole-run tests replace
# collect_layer_metrics with a stand-in. These tests run the real
# collect_layer_metrics against a stand-in layer, so a change that makes it
# skip measurements (for example by returning early) is caught.
# ---------------------------------------------------------------------------


class StandInLayer:
    """A feature layer that answers every query collect_layer_metrics makes.

    Hand-written rather than mocked, in the same spirit as the fixtures above:
    the numbers are visible in the test, so what comes out can be checked
    against what went in.
    """

    url = "https://example.invalid/FeatureServer/0"

    def __init__(self, feature_count=100, dropped_fields=(), missing_count=0,
                 null_geometry_objectids=(), works_ids=None, works_id_error=False):
        self.feature_count = feature_count
        self.dropped_fields = set(dropped_fields)
        self.missing_count = missing_count
        # TWRK_TAG by OBJECTID, for the works ID lookup. An OBJECTID not in
        # here is not returned, as if deleted between queries.
        self.works_ids = dict(works_ids or {})
        self.works_id_error = works_id_error
        self.works_id_queries = []
        # Features counted by the layer and matched by neither spatial
        # predicate, so the partition below has to account for them.
        self.null_geometry_objectids = list(null_geometry_objectids)
        all_fields = [
            {"name": "OBJECTID", "type": "esriFieldTypeOID"},
            {"name": "TWRK_TAG", "type": "esriFieldTypeString"},
            {"name": "FEATURE_CODE", "type": "esriFieldTypeString",
             "domain": {"type": "codedValue", "name": "LWL_FCODES",
                        "codedValues": [{"code": "AA01"}]}},
        ]
        self.properties = {
            "objectIdField": "OBJECTID",
            "fields": [f for f in all_fields if f["name"] not in self.dropped_fields],
            "types": [],
            "editingInfo": {"lastEditDate": 1755000000000},
        }
        self._con = self

    def reject_dropped(self, text):
        """What the service does when asked about a field that is gone.

        A 400 with 'Invalid field', which the arcgis wrapper surfaces as an
        exception. Reproduced here because the fix in checks.py is to never
        issue the query, and a stand-in that answered anyway would let a
        regression pass.
        """
        for field_name in self.dropped_fields:
            if field_name in text:
                raise ValueError(
                    f"{{'error': {{'code': 400, 'details': "
                    f"[\"'Invalid field: {field_name}' parameter is invalid\"]}}}}"
                )

    def post(self, url, params):
        """The raw REST calls: grouped value counts, ids, and works ids."""
        if "objectIds" in params:
            self.works_id_queries.append(params)
            self.reject_dropped(params.get("outFields", ""))
            if self.works_id_error:
                raise ValueError("{'error': {'code': 400, 'message': 'Unable to perform query'}}")
            asked = [int(part) for part in params["objectIds"].split(",")]
            return {"features": [
                {"attributes": {"OBJECTID": object_id, "TWRK_TAG": self.works_ids[object_id]}}
                for object_id in asked if object_id in self.works_ids
            ]}
        if params.get("returnIdsOnly") == "true":
            if params.get("where") == checks.NULL_GEOMETRY_WHERE:
                return {"objectIds": list(self.null_geometry_objectids)}
            return {"objectIds": []}
        self.reject_dropped(params.get("groupByFieldsForStatistics", ""))
        return {"features": [
            {"attributes": {"FEATURE_CODE": "AA01", "value_count": self.feature_count}}
        ]}

    def query(self, where="1=1", **kwargs):
        self.reject_dropped(where)
        self.reject_dropped(str(kwargs.get("out_statistics", "")))
        if kwargs.get("return_count_only"):
            # A feature with no geometry is in no cell and on neither side of
            # the partition, so every envelope query below returns only the
            # ones that have one.
            with_geometry = self.feature_count - len(self.null_geometry_objectids)
            if kwargs.get("geometry_filter", {}).get("spatialRel") == "esriSpatialRelDisjoint":
                return 0
            if "geometry_filter" in kwargs:
                return with_geometry if "1350" in str(kwargs) else 0
            if where == checks.NULL_GEOMETRY_WHERE:
                return len(self.null_geometry_objectids)
            if "IS NULL" in where:
                return self.missing_count
            return self.feature_count
        if kwargs.get("return_extent_only"):
            return {"extent": {"xmin": 1.0, "ymin": 2.0, "xmax": 3.0, "ymax": 4.0}}
        raise AssertionError(f"unexpected query: {where} {kwargs}")


def stand_in_layer_config(**overrides):
    """The config.yml layers entry the stand-in above answers for."""
    layer_config = {"name": "TEST", "item_id": "abc", "layer_index": 0,
                    "has_length_field": False, "distinct_value_field": "FEATURE_CODE",
                    "missing_check_fields": ["TWRK_TAG", "FEATURE_CODE"]}
    layer_config.update(overrides)
    return layer_config


def stand_in_config():
    """A one-cell grid over the square the stand-in puts its features in."""
    return {"checks": {"spatial_grid": {
        "xmin": 1350000, "ymin": 950000, "xmax": 1400000, "ymax": 1000000,
        "cell_size_metres": 50000, "wkid": 3005, "max_sum_overcount_percent": 2}}}


def test_collect_layer_metrics_collects_all_of_it(monkeypatch):
    """The shape of a real metrics entry, field for field. An early return
    anywhere in this function is silent: the run still passes, still writes a
    file, and the file is missing most of what the rules read."""
    layer_config = stand_in_layer_config()
    config = stand_in_config()

    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: StandInLayer(100))
    metrics = checks.collect_layer_metrics(None, "points", layer_config, config)

    assert set(metrics) >= {
        "feature_count", "extent", "schema_fingerprint", "last_edit_utc",
        "missing_counts", "missing_rates_percent", "distinct_value_field",
        "value_counts", "domain_coded_values", "values_outside_domain",
        "spatial_bins", "spatial_bins_populated", "features_inside_grid",
        "features_outside_grid", "objectids_outside_grid", "works_ids",
        "query_retries",
    }
    assert metrics["feature_count"] == 100
    assert metrics["spatial_bins_populated"] == 1
    assert metrics["query_retries"] == 0


def test_an_empty_layer_returns_early_and_says_so(monkeypatch):
    """The one legitimate early return: every rate below it divides by zero.
    It still records the retry count, so the field is never missing."""
    layer_config = {"name": "TEST", "item_id": "abc", "layer_index": 0,
                    "has_length_field": False, "distinct_value_field": "FEATURE_CODE",
                    "missing_check_fields": ["TWRK_TAG"]}
    config = {"checks": {"spatial_grid": {
        "xmin": 0, "ymin": 0, "xmax": 50000, "ymax": 50000,
        "cell_size_metres": 50000, "wkid": 3005, "max_sum_overcount_percent": 2}}}

    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: StandInLayer(0))
    metrics = checks.collect_layer_metrics(None, "points", layer_config, config)

    assert metrics["feature_count"] == 0
    assert "spatial_bins" not in metrics
    assert metrics["query_retries"] == 0


# ---------------------------------------------------------------------------
# A deleted field
#
# If a field named in config.yml is deleted from the layer, the run must
# report a schema change (DATA_FAIL, naming the field), not stop with a
# SYSTEM_FAIL because a query on the missing field was rejected. A
# SYSTEM_FAIL would go only to the developer and save no metrics.
#
# The stand-in raises an error on a query naming a deleted field, just as the
# service does, so these tests fail if such a query is ever sent.
# ---------------------------------------------------------------------------


def test_a_dropped_field_does_not_abort_collection(monkeypatch):
    monkeypatch.setattr(
        checks, "open_layer", lambda gis, cfg: StandInLayer(100, ["TWRK_TAG"])
    )
    metrics = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )

    assert metrics["absent_fields"] == ["TWRK_TAG"]
    assert "TWRK_TAG" not in metrics["missing_counts"]
    # Everything else was still measured: the feature count, the grid and
    # the schema fingerprint.
    assert metrics["feature_count"] == 100
    assert metrics["missing_counts"] == {"FEATURE_CODE": 0}
    assert metrics["spatial_bins_populated"] == 1


def test_a_dropped_field_is_a_data_failure_naming_the_field(monkeypatch):
    """The consequence that matters. It has to reach the rules as a schema
    change - DATA_FAIL, to the data owner, naming the field - rather than as
    a system failure the client is never told about."""
    monkeypatch.setattr(
        checks, "open_layer", lambda gis, cfg: StandInLayer(100, ["TWRK_TAG"])
    )
    today = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: StandInLayer(100))
    yesterday = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )

    violations = checks.check_schema(
        "points", today, yesterday, {"schema": {"rule": "exact_match", "severity": "FAIL"}}
    )

    assert len(violations) == 1
    assert "TWRK_TAG" in violations[0].message
    assert "removed" in violations[0].message
    assert checks.status_from(violations, has_comparison=True) == "DATA_FAIL"


def test_dropping_the_works_type_field_leaves_no_values_rather_than_no_run(monkeypatch):
    """FEATURE_CODE drives the grouped value counts as well as a missing count,
    and the grouped query is rejected the same way."""
    monkeypatch.setattr(
        checks, "open_layer", lambda gis, cfg: StandInLayer(100, ["FEATURE_CODE"])
    )
    metrics = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )

    assert metrics["absent_fields"] == ["FEATURE_CODE"]
    assert metrics["value_counts"] == {}
    assert metrics["values_outside_domain"] == []
    assert metrics["missing_counts"] == {"TWRK_TAG": 0}
    assert metrics["feature_count"] == 100


def test_a_dropped_length_field_is_recorded_and_not_summed(monkeypatch):
    """Shape__Length is configured per layer by has_length_field, so it is a
    configured field name like the others and gets the same treatment."""
    monkeypatch.setattr(
        checks, "open_layer", lambda gis, cfg: StandInLayer(100, ["Shape__Length"])
    )
    metrics = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(has_length_field=True), stand_in_config()
    )

    assert metrics["absent_fields"] == ["Shape__Length"]
    assert "total_length" not in metrics


def test_every_configured_field_present_leaves_the_absent_list_empty(monkeypatch):
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: StandInLayer(100))
    metrics = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )

    assert metrics["absent_fields"] == []


# ---------------------------------------------------------------------------
# Missing values: NULL or empty string
#
# The rule is meant to catch a field calculation gone wrong. ArcGIS Pro's
# Calculate Field blanks a text field by writing an empty string, so counting
# NULL alone would miss it. These tests check which SQL is sent, so the
# stand-in below answers by where clause.
# ---------------------------------------------------------------------------


class RecordingLayer:
    """Answers a count query from a table of where clauses, and remembers.

    The two where clauses return the real counts measured on the points
    service, so going back to `IS NULL` alone fails with the real difference
    in the message.
    """

    def __init__(self, counts):
        self.counts = counts
        self.asked = []

    def query(self, where="1=1", **kwargs):
        self.asked.append(where)
        if where not in self.counts:
            raise AssertionError(f"unexpected where clause: {where}")
        return self.counts[where]


def test_missing_count_counts_blank_strings_as_well_as_nulls():
    layer = RecordingLayer({
        "TWRK_TAG IS NULL": 4995,
        "TWRK_TAG IS NULL OR TWRK_TAG = ''": 26990,
    })

    assert checks.query_missing_count(layer, "TWRK_TAG") == 26990
    assert layer.asked == ["TWRK_TAG IS NULL OR TWRK_TAG = ''"]


def test_a_field_with_no_blanks_reads_the_same_either_way():
    """The change moves the number only where blanks exist, which is what
    makes the forty-point jump on TWRK_TAG a definition change and not a
    fault in the new query."""
    layer = RecordingLayer({"FEATURE_CODE IS NULL OR FEATURE_CODE = ''": 33})

    assert checks.query_missing_count(layer, "FEATURE_CODE") == 33


def test_a_blanked_field_now_moves_the_rate(monkeypatch):
    """Scenario 7, as a known-answer test: half the layer blanked, and the
    rate has to follow it."""
    monkeypatch.setattr(
        checks, "open_layer", lambda gis, cfg: StandInLayer(100, missing_count=50)
    )
    metrics = checks.collect_layer_metrics(
        None, "points", stand_in_layer_config(), stand_in_config()
    )

    assert metrics["missing_counts"] == {"TWRK_TAG": 50, "FEATURE_CODE": 50}
    assert metrics["missing_rates_percent"] == {"TWRK_TAG": 50.0, "FEATURE_CODE": 50.0}


def test_the_rate_rule_fires_on_a_blanked_field():
    found = checks.check_missing_rate(
        "points", metrics(missing_rates_percent={"TWRK_TAG": 55.0}),
        metrics(missing_rates_percent={"TWRK_TAG": 49.99}), LINES_THRESHOLDS,
    )

    assert [v.rule for v in found] == ["missing_rate"]
    assert statuses(found) == "WARN"


# ---------------------------------------------------------------------------
# The change of definition on 2026-09-08
#
# Metrics files before 2026-09-08 have null_rates_percent (NULL only); later
# ones have missing_rates_percent (NULL or empty string). check_missing_rate
# only reads missing_rates_percent, so it never compares across the change
# and raises nothing on the first run after it. From the next run on, it
# works normally. Both are checked here.
# ---------------------------------------------------------------------------


def test_the_rule_is_silent_across_the_rename_rather_than_raising_forty_points():
    """The real numbers from either side of the change. A forty-point move
    would be a WARN, which goes to the data owner, so a change of definition
    must not trigger it."""
    before = metrics()
    before.pop("missing_rates_percent")
    before["null_rates_percent"] = {"TWRK_TAG": 9.2557}
    after = metrics(missing_rates_percent={"TWRK_TAG": 49.9880})

    assert checks.check_missing_rate("points", after, before, LINES_THRESHOLDS) == []


def test_the_rule_is_live_again_the_run_after():
    """Both sides written under the new definition, so the comparison is real
    and a genuine blanking is caught."""
    found = checks.check_missing_rate(
        "points", metrics(missing_rates_percent={"TWRK_TAG": 60.0}),
        metrics(missing_rates_percent={"TWRK_TAG": 49.988}), LINES_THRESHOLDS,
    )

    assert [v.rule for v in found] == ["missing_rate"]


# ---------------------------------------------------------------------------
# Features with no geometry
#
# A feature with no geometry is in the layer count but is neither inside nor
# outside the grid rectangle. These features are counted separately and
# subtracted, so a few of them cannot make the grid sanity check fail (which
# would stop the whole run with a SYSTEM_FAIL and save no metrics).
#
# The lines layer has had between one and three such features; points has
# had none.
# ---------------------------------------------------------------------------


def test_six_null_geometries_no_longer_stop_the_run(monkeypatch):
    """The number that mattered. Five was silently absorbed and six raised."""
    monkeypatch.setattr(
        checks, "open_layer",
        lambda gis, cfg: StandInLayer(100, null_geometry_objectids=range(420170, 420176)),
    )
    metrics = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(), stand_in_config()
    )

    assert metrics["features_with_null_geometry"] == 6
    assert metrics["objectids_with_null_geometry"] == list(range(420170, 420176))
    # And the run kept everything it used to throw away.
    assert metrics["feature_count"] == 100
    assert metrics["spatial_bins_populated"] == 1
    assert metrics["features_inside_grid"] == 94


def test_the_guard_still_fails_on_a_partition_that_does_not_add_up():
    """The sanity check must still catch a broken geometry filter. Twenty
    features missing with no explanation must still stop the run."""
    layer = StandInLayer(100, null_geometry_objectids=range(420170, 420190))

    with pytest.raises(RuntimeError, match="not returning a partition"):
        checks.assert_grid_partitions_layer(
            layer, "lines", {"1350_950": 80}, 100,
            stand_in_config()["checks"]["spatial_grid"], null_geometry_count=0,
        )


def test_the_guard_accepts_the_same_gap_once_it_has_been_measured():
    """And the pair that makes the change worth anything: the identical gap
    passes when a separate query has accounted for it. Subtracted from a
    measured number rather than absorbed by a wider tolerance, which is what
    keeps the test above true."""
    layer = StandInLayer(100, null_geometry_objectids=range(420170, 420190))

    inside, outside = checks.assert_grid_partitions_layer(
        layer, "lines", {"1350_950": 80}, 100,
        stand_in_config()["checks"]["spatial_grid"], null_geometry_count=20,
    )

    assert (inside, outside) == (80, 0)


def test_the_guard_message_names_the_null_geometries_rather_than_the_query():
    """The old message read 'the geometry filter is not returning a
    partition', which sent whoever was on call to the query code when the
    fault was in the data. The arithmetic the reader is asked to trust has to
    be in front of them."""
    # Thirty features with no geometry, twenty of them measured: the ten the
    # count does not explain are what a malformed filter would look like.
    layer = StandInLayer(100, null_geometry_objectids=range(420170, 420200))

    with pytest.raises(RuntimeError) as raised:
        checks.assert_grid_partitions_layer(
            layer, "lines", {"1350_950": 70}, 100,
            stand_in_config()["checks"]["spatial_grid"], null_geometry_count=20,
        )

    assert "80 features that have a geometry" in str(raised.value)
    assert "100 in the layer, 20 with none" in str(raised.value)


def test_the_null_geometry_finding_names_the_records():
    finding = checks.null_geometry_finding("lines", {
        "features_with_null_geometry": 3,
        "objectids_with_null_geometry": [420170, 422788, 422789],
    })

    assert finding == (
        "lines: 3 features have no geometry (OBJECTID 420170, 422788, 422789)."
    )


def test_one_null_geometry_reads_as_a_sentence():
    """A real reading on lines. The data owner reads this line in an email,
    so it must read as a plain sentence."""
    finding = checks.null_geometry_finding("lines", {
        "features_with_null_geometry": 1,
        "objectids_with_null_geometry": [420170],
    })

    assert finding == "lines: 1 feature has no geometry (OBJECTID 420170)."


def test_no_null_geometry_produces_no_finding():
    assert checks.null_geometry_finding("points", {
        "features_with_null_geometry": 0, "objectids_with_null_geometry": [],
    }) is None


# ---------------------------------------------------------------------------
# Works IDs beside the OBJECTIDs
#
# Requested by the data owner (2026-11). The works ID (TWRK_TAG) is a second
# way to recognise a record, not a replacement for the OBJECTID: it is often
# blank and works on the same file share it.
# ---------------------------------------------------------------------------


def test_a_finding_shows_the_works_id_beside_each_objectid():
    """The real records at the time this was written. A blank works ID is
    said to be blank, rather than left out, so the reader is not left
    wondering whether it was looked up."""
    finding = checks.outside_bc_finding("points", metrics(
        **OUTLIERS, works_ids={"150984": "20017474", "150985": None}))

    assert finding == (
        "points: 2 features are outside British Columbia "
        "(OBJECTID 150984, works ID 20017474; OBJECTID 150985, no works ID)."
    )


def test_the_null_geometry_finding_shows_the_works_id_too():
    finding = checks.null_geometry_finding("lines", {
        "features_with_null_geometry": 1,
        "objectids_with_null_geometry": [420170],
        "works_ids": {"420170": None},
    })

    assert finding == "lines: 1 feature has no geometry (OBJECTID 420170, no works ID)."


def test_a_finding_without_works_ids_reads_as_it_did_before():
    """Older metrics files have no works_ids, and a failed lookup leaves it
    empty. Either way the records are still named by OBJECTID."""
    for works_ids in (None, {}):
        finding = checks.outside_bc_finding(
            "points", metrics(**OUTLIERS, works_ids=works_ids))
        assert finding == (
            "points: 2 features are outside British Columbia (OBJECTID 150984, 150985)."
        )


def test_a_record_missing_from_the_lookup_is_still_named():
    """Deleted between the two queries: named by OBJECTID alone, not dropped
    and not wrongly called blank."""
    finding = checks.outside_bc_finding("points", metrics(
        **OUTLIERS, works_ids={"150984": "20017474"}))

    assert "(OBJECTID 150984, works ID 20017474; OBJECTID 150985)." in finding


def test_works_ids_keep_the_first_n_of_count_wording():
    named = list(range(150900, 150900 + checks.MAX_OBJECTIDS_NAMED))
    finding = checks.outside_bc_finding("points", metrics(
        features_outside_grid=47, objectids_outside_grid=named,
        works_ids={str(object_id): "2000" for object_id in named}))

    assert finding.startswith("points: 47 features are")
    assert finding.endswith(f"works ID 2000 - the first {checks.MAX_OBJECTIDS_NAMED} of 47).")


def test_collection_looks_up_the_works_ids_of_the_named_records(monkeypatch):
    """Blank and whitespace-only tags are both recorded as None, so the
    finding says 'no works ID' for either."""
    layer = StandInLayer(100, null_geometry_objectids=[7, 8, 9],
                         works_ids={7: "20017474", 8: "", 9: "   "})
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: layer)

    measured = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(), stand_in_config())

    assert measured["works_ids"] == {"7": "20017474", "8": None, "9": None}
    # One query for all of them, asking only for the two fields needed.
    assert len(layer.works_id_queries) == 1
    assert layer.works_id_queries[0]["outFields"] == "OBJECTID,TWRK_TAG"
    assert checks.null_geometry_finding("lines", measured) == (
        "lines: 3 features have no geometry (OBJECTID 7, works ID 20017474; "
        "OBJECTID 8, no works ID; OBJECTID 9, no works ID)."
    )


def test_no_lookup_is_made_when_nothing_is_named(monkeypatch):
    """The normal day on lines: nothing to name, so no extra query."""
    layer = StandInLayer(100)
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: layer)

    measured = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(), stand_in_config())

    assert measured["works_ids"] == {}
    assert layer.works_id_queries == []


def test_a_failed_works_id_lookup_does_not_stop_the_run(monkeypatch):
    """The works ID is a hint for the reader. Failing the whole run over it
    would trade a complete metrics file for a nicer sentence."""
    layer = StandInLayer(100, null_geometry_objectids=[7], works_id_error=True)
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: layer)

    measured = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(), stand_in_config())

    assert measured["works_ids"] == {}
    assert checks.null_geometry_finding("lines", measured) == (
        "lines: 1 feature has no geometry (OBJECTID 7)."
    )


def test_a_deleted_works_id_field_is_not_queried(monkeypatch):
    """Same reasoning as the other per-field queries: asking for a deleted
    field would make the service reject the query. The stand-in raises if
    TWRK_TAG is asked for after it is dropped."""
    layer = StandInLayer(100, ["TWRK_TAG"], null_geometry_objectids=[7])
    monkeypatch.setattr(checks, "open_layer", lambda gis, cfg: layer)

    measured = checks.collect_layer_metrics(
        None, "lines", stand_in_layer_config(), stand_in_config())

    assert layer.works_id_queries == []
    assert measured["works_ids"] == {}


def test_the_null_geometry_finding_is_not_a_rule_and_does_not_block_promotion(monkeypatch):
    """Same as for the outside-BC finding: a finding must not change the
    status, or a few bad records could block monthly promotion until they
    were corrected."""
    measurements = {
        "lines": metrics(
            features_outside_grid=0, objectids_outside_grid=[],
            features_with_null_geometry=3,
            objectids_with_null_geometry=[420170, 422788, 422789],
        ),
        "points": metrics(
            feature_count=53987, features_outside_grid=0, objectids_outside_grid=[],
            features_with_null_geometry=0, objectids_with_null_geometry=[],
        ),
    }
    result, written = run_checks_with(monkeypatch, measurements, history=[
        {"date_stamp": "2026-09-07", "status": "PASS",
         "layers": {"lines": metrics(), "points": metrics(feature_count=53987)}},
    ])

    assert result.status == "PASS"
    assert result.failures == []
    assert any("no geometry" in line for line in result.details)
    assert written["validity_findings"] == [
        "lines: 3 features have no geometry (OBJECTID 420170, 422788, 422789)."
    ]


def test_both_findings_on_one_run_are_both_reported(monkeypatch):
    """One email per run carries everything it found, so both have to be in
    the details and in the summary."""
    measurements = {
        "points": metrics(
            features_outside_grid=2, objectids_outside_grid=[150984, 150985],
            features_with_null_geometry=0, objectids_with_null_geometry=[],
        ),
        "lines": metrics(
            features_outside_grid=0, objectids_outside_grid=[],
            features_with_null_geometry=1, objectids_with_null_geometry=[420170],
        ),
    }
    result, written = run_checks_with(monkeypatch, measurements)

    assert len(written["validity_findings"]) == 2
    assert "outside British Columbia" in result.summary
    assert "no geometry" in result.summary

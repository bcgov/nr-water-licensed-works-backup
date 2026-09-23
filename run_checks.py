"""Entry point for the scheduled daily check job.

    python run_checks.py
    python run_checks.py --config path/to/test_config.yml

Reads the configuration, runs one set of integrity checks, logs the result,
and exits 0 or 1.

--config defaults to config.yml, which is what the scheduled workflow uses.
A different file can point the run at test copies of the layers. That file
must also use a SEPARATE STORAGE PREFIX. Otherwise the test measurements are
written into the production metrics/ history, and the next real check
compares against them.

Exit codes:

    0   PASS, BASELINE or WARN. A WARN is below the level that needs action,
        and a workflow that turned red for it would teach people to ignore
        red workflows.
    1   DATA_FAIL or SYSTEM_FAIL, or the status object could not be written
        (whatever the result was), because the notification job will never
        hear about that run.

Alerts do not depend on the exit code. They come from the status object that
every run writes under status/. If an expected run leaves no status object,
the notification job reports that the job did not run.

The status object is written here and not inside run_checks(). That keeps
run_checks() safe to call from another script - for example the nightly
staging script, if it is ever changed to run the checks before it pushes
(Phase 2). That call should not write a status object that the notification
job would mistake for the scheduled daily check.

A run takes about six minutes, nearly all of it the 1,020 spatial grid
queries per layer.
"""

import argparse
import logging
import sys

import yaml

import checks
import status
import storage

DEFAULT_CONFIG_PATH = "config.yml"

# DATA_FAIL is a data problem and SYSTEM_FAIL is a technical one. Either way
# the run did not produce a clean check, so both fail the workflow step.
FAILING_STATUSES = ("DATA_FAIL", "SYSTEM_FAIL")


def load_config(path):
    """Read config.yml. Everything the pipeline is told lives in there."""
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def parse_arguments(argv):
    parser = argparse.ArgumentParser(
        description="Run one set of integrity checks."
    )
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG_PATH,
        help=(
            "Path to the configuration file (default: config.yml). Use a "
            "separate file, with its own storage prefix, to run against "
            "test copies of the layers without mixing their measurements "
            "into the production history."
        ),
    )
    return parser.parse_args(argv)


def main(argv=None):
    config = load_config(parse_arguments(argv).config)
    logging.basicConfig(
        level=config.get("logging", {}).get("level", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    # The arcgis package logs every portal call at INFO. With 1,020 grid
    # queries per layer, that would hide this job's own log lines.
    logging.getLogger("arcgis").setLevel(logging.WARNING)

    result = checks.run_checks(config)

    logger = logging.getLogger("run_checks")
    logger.info("%s: %s", result.status, result.summary)
    for line in result.details:
        logger.info("  %s", line)

    # The result is logged first, so it is not lost if the status write fails.
    status_written = True
    try:
        store = storage.connect_to_storage(config)
        status.write_status(store, config, status.CHECKS_JOB, result)
    except Exception as exc:
        # If object storage is unreachable, this write fails too and no status
        # object is written. The notification job then reports the run as
        # missing. The step is also marked as failed, even when the data
        # itself was fine, so the problem shows in GitHub Actions.
        status_written = False
        logger.error(
            "Could not write the status object, so the notification job will "
            "see nothing for this run: %s", status.safe_reason(exc)
        )

    if result.status in FAILING_STATUSES or not status_written:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

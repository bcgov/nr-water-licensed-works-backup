"""Entry point for the scheduled backup job.

    python run_backup.py
    python run_backup.py --config path/to/test_config.yml

Reads the configuration, runs one backup, logs the result, and exits 0 on
success or 1 on failure, so that a failed run shows as a failed workflow step.

--config defaults to config.yml, which is what the scheduled workflow uses.
A different file can point the run at test copies of the layers and a
separate storage prefix.

A run is long. Most of it is spent waiting for the two exports, which have
taken between 20 and 55 minutes each. That is normal, not a hung run.

Every run ends by writing a status object under status/, pass or fail. The
Jenkins notification job reads it. If an expected run leaves no status
object, the notification job reports that the job did not run.
"""

import argparse
import logging
import sys

import yaml

import backup
import status
import storage

DEFAULT_CONFIG_PATH = "config.yml"


def load_config(path):
    """Read config.yml. Everything the pipeline is told lives in there."""
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def parse_arguments(argv):
    parser = argparse.ArgumentParser(description="Run one backup.")
    parser.add_argument(
        "--config", default=DEFAULT_CONFIG_PATH,
        help=(
            "Path to the configuration file (default: config.yml). Use a "
            "separate file, with its own storage prefix, to run against "
            "test copies of the layers."
        ),
    )
    return parser.parse_args(argv)


def main(argv=None):
    config = load_config(parse_arguments(argv).config)
    logging.basicConfig(
        level=config.get("logging", {}).get("level", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    # The arcgis package logs every portal call at INFO, which hides this
    # job's own log lines.
    logging.getLogger("arcgis").setLevel(logging.WARNING)

    result = backup.run_backup(config)

    logger = logging.getLogger("run_backup")
    logger.info("%s: %s", result.status, result.summary)
    for line in result.details:
        logger.info("  %s", line)

    # The result is logged first, so it is not lost if the status write fails.
    status_written = True
    try:
        store = storage.connect_to_storage(config)
        status.write_status(store, config, status.BACKUP_JOB, result)
    except Exception as exc:
        # If object storage is unreachable, this write fails too and no status
        # object is written. The notification job then reports the run as
        # missing. The step is also marked as failed, so the problem shows in
        # GitHub Actions.
        status_written = False
        logger.error(
            "Could not write the status object, so the notification job will "
            "see nothing for this run: %s", status.safe_reason(exc)
        )

    return 0 if result.status == "PASS" and status_written else 1


if __name__ == "__main__":
    sys.exit(main())

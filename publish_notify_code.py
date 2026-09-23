"""Publish the notification job's code to object storage.

    python publish_notify_code.py

Runs in GitHub Actions on every push to main that touches either file, and
uploads exactly two of them plus a manifest:

    code/notify.py     the notification job itself
    code/config.yml    the routing table, schedule and grace periods
    code/manifest.json the commit they came from, and a SHA-256 of each

This is needed because the Jenkins agents that run the notification job
cannot reach github.com, but can reach object storage. GitHub Actions
publishes the files on every push, and the Jenkins job downloads them at the
start of every build, so nobody has to copy files by hand. A hand-copied
version could fall out of date without anyone noticing, and the notification
job would keep running old routing rules.

This writes only under the code/ prefix. It does not touch backups, metrics
files or status objects, and it does not connect to ArcGIS Online.

Needs config.yml and the object storage credentials.
"""

import hashlib
import json
import logging
import sys

import yaml

import storage
from status import resolve_code_version, utc_now, utc_stamp

logger = logging.getLogger("publish_notify_code")

CONFIG_PATH = "config.yml"

MANIFEST_NAME = "manifest.json"

# Local path -> the name it is published under. The fetch step in
# jenkins/Jenkinsfile has the reverse mapping (WANTED). If you change one,
# change the other; tests/test_notify.py checks that they still match.
PUBLISHED_FILES = {
    "jenkins/notify.py": "notify.py",
    "config.yml": "config.yml",
}

BLOCK_BYTES = 1024 * 1024


def load_config(path):
    """Read config.yml. Everything the pipeline is told lives in there."""
    with open(path, encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def sha256_of(path):
    """The checksum recorded in the manifest and checked after download.

    A cut-off notify.py would fail on import, which is easy to spot. A cut-off
    config.yml can still be valid YAML with whole sections missing, and the
    notification job would then route alerts from an incomplete table. The
    checksum catches both.
    """
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(BLOCK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def publish(store, config):
    """Upload both files and the manifest describing them.

    The manifest is written last, so a reader that has it knows both files
    beside it are complete.
    """
    code_path = config["storage"]["paths"]["code"]
    code_version = resolve_code_version()

    checksums = {}
    for local_path, published_name in sorted(PUBLISHED_FILES.items()):
        checksums[published_name] = sha256_of(local_path)
        storage.upload_file(store, local_path, f"{code_path}{published_name}")

    manifest = {
        "code_version": code_version,
        "published_utc": utc_stamp(utc_now()),
        "files": checksums,
    }
    storage.write_bytes(
        store,
        f"{code_path}{MANIFEST_NAME}",
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
    )
    logger.info(
        "Published %s to %s at code version %s",
        ", ".join(sorted(checksums)), code_path, code_version,
    )
    return manifest


def main():
    config = load_config(CONFIG_PATH)
    logging.basicConfig(
        level=config.get("logging", {}).get("level", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    publish(storage.connect_to_storage(config), config)
    return 0


if __name__ == "__main__":
    sys.exit(main())

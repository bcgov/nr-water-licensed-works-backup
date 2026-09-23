"""Object storage for the Water Licensed Works backup pipeline.

A thin wrapper over boto3 for the one bucket and prefix this project uses.
Imported by backup.py, checks.py, status.py and publish_notify_code.py. The
Jenkins notification job does not import it; it has its own small copy of
what it needs (see jenkins/notify.py).

Every function takes a key *relative to the project prefix* and adds the
prefix itself, so no caller can write elsewhere in the bucket by mistake.
The gssgeodrive bucket is shared with other GSS projects, and this project
must never read, list or delete outside its own prefix. list_keys also
returns relative keys, so its results can be passed straight to
download_file, key_exists or delete_key.

Needs S3_NRS_ENDPOINT, S3_GSS_GEODRIVE_KEY_ID and S3_GSS_GEODRIVE_SECRET_KEY.
"""

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

logger = logging.getLogger("storage")

# Empty "folder" objects the storage service creates by itself the first time
# something is stored under a prefix (for example 'metrics/_$folder$'). They
# are not ours and are not backups. They are skipped when listing; otherwise
# a folder marker under monthly/ could make a month look already promoted.
FOLDER_MARKER_SUFFIX = "_$folder$"


@dataclass
class Storage:
    """A boto3 client together with the bucket and prefix it may use.

    Keeping the prefix next to the client lets every function below add it
    automatically, so callers never write into another project's space.
    Create one with connect_to_storage().
    """

    client: object
    bucket: str
    prefix: str


def connect_to_storage(config):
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
            f"{', '.join(missing)}. On a developer machine they mirror the "
            f"GitHub Actions secrets of the same name. Run preflight.py to "
            f"confirm the whole set."
        )

    prefix = config["storage"]["prefix"]
    # Without the trailing slash the prefix would run into the next part of
    # the key ('water_licensed_worksrotating/...'), which is a valid key but
    # in the wrong place.
    if not prefix.endswith("/"):
        prefix += "/"

    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=key_id,
        aws_secret_access_key=secret_key,
    )
    return Storage(client=client, bucket=config["storage"]["bucket"], prefix=prefix)


def full_key(storage, key):
    """Join a project-relative key onto the configured prefix.

    Every other function here goes through this, so this is the one place
    where a key is checked before it reaches the shared bucket.
    """
    if key is None or not str(key).strip():
        raise ValueError(
            "An empty key was passed to storage.py. Keys are relative to the "
            "project prefix, for example 'rotating/2026-08-14/lines.gdb.zip'."
        )

    # On Windows, os.path.join produces backslashes
    # ('rotating\\2026-08-14\\lines.gdb.zip'). S3 would store that as one long
    # name that the Linux runner would never match, so convert them to '/'.
    key = str(key).replace("\\", "/")

    if key.startswith("/"):
        raise ValueError(
            f"Key '{key}' starts with '/'. Keys are relative to the project "
            f"prefix '{storage.prefix}', so pass "
            f"'rotating/2026-08-14/lines.gdb.zip' rather than a leading slash."
        )
    if ".." in key.split("/"):
        raise ValueError(
            f"Key '{key}' contains '..', which would point outside the project "
            f"prefix '{storage.prefix}' and into the shared gssgeodrive bucket."
        )
    if key.startswith(storage.prefix):
        raise ValueError(
            f"Key '{key}' already begins with the project prefix. Every "
            f"function in storage.py joins the prefix itself, so this would "
            f"write to '{storage.prefix}{key}'. Pass the part after the "
            f"prefix, which is also the form list_keys returns."
        )

    return storage.prefix + key


def list_keys(storage, key_prefix=""):
    """List this project's keys, relative to the project prefix.

    key_prefix is also relative, so list_keys(storage, 'rotating/') returns
    ['rotating/2026-08-14/lines.gdb.zip', ...]. With no key_prefix it returns
    everything under the project prefix and nothing else.

    Three kinds of object are skipped or handled here:

    - Empty placeholder objects whose key ends in '/' (including the project
      prefix itself). They are not backups. Counting them would make "how
      many rotating sets are there" one too high, and pruning could then
      delete a set it should keep.

    - Folder markers created by the storage service (FOLDER_MARKER_SUFFIX).
      backup.py decides whether a month or year has already been promoted by
      checking whether *anything* exists under its prefix, so a marker there
      would make it skip the promotion.

    - list_objects_v2 returns at most 1,000 keys per call, with no error when
      there are more. The paginator reads every page.
    """
    search_prefix = full_key(storage, key_prefix) if key_prefix else storage.prefix

    keys = []
    paginator = storage.client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=storage.bucket, Prefix=search_prefix):
        for entry in page.get("Contents", []):
            relative = entry["Key"][len(storage.prefix):]
            if not relative or relative.endswith("/"):
                continue
            if relative.endswith(FOLDER_MARKER_SUFFIX):
                continue
            keys.append(relative)

    # Sorted so that date-stamped keys come back oldest first, which is the
    # order pruning and promotion expect.
    return sorted(keys)


def upload_file(storage, local_path, key):
    """Upload a local file and return the full key it was written to.

    Writing to an existing key replaces it; S3 has no "create only" option.
    backup.py avoids overwriting a backup by using a new date-stamped prefix
    for every run.

    Uses upload_file rather than put_object because it streams from disk
    instead of reading the whole file into memory, and switches to a
    multipart upload above 8 MB (the lines artifact is about 15 MB). The
    bucket's lifecycle rule removes unfinished multipart uploads after 14
    days, so a run that stops mid-upload leaves nothing behind.
    """
    destination = full_key(storage, key)
    storage.client.upload_file(
        Filename=str(local_path), Bucket=storage.bucket, Key=destination
    )
    logger.info(
        "Uploaded %s to s3://%s/%s (%s bytes)",
        local_path,
        storage.bucket,
        destination,
        f"{os.path.getsize(local_path):,}",
    )
    return destination


def download_file(storage, key, local_path):
    """Download one object to a local path and return that path.

    The parent directory is created if it is not there, because the caller is
    normally writing into a fresh temporary directory.
    """
    source = full_key(storage, key)
    Path(local_path).parent.mkdir(parents=True, exist_ok=True)
    storage.client.download_file(
        Bucket=storage.bucket, Key=source, Filename=str(local_path)
    )
    logger.info(
        "Downloaded s3://%s/%s to %s (%s bytes)",
        storage.bucket,
        source,
        local_path,
        f"{os.path.getsize(local_path):,}",
    )
    return local_path


def read_bytes(storage, key):
    """Fetch one object into memory and return its bytes.

    For the small JSON objects the pipeline reads back, such as status
    objects and manifests. Do not use it for a backup artifact: use
    download_file, which streams to disk instead of holding the whole file
    in memory.
    """
    source = full_key(storage, key)
    return storage.client.get_object(Bucket=storage.bucket, Key=source)["Body"].read()


def write_bytes(storage, key, data):
    """Write bytes straight to one key and return the full key.

    The counterpart to read_bytes, for the small JSON this project builds in
    memory, such as status objects and metrics files.

    Do not use it for a backup artifact. upload_file streams a large file
    from disk and switches to a multipart upload above 8 MB; this sends
    everything from memory in one part.
    """
    destination = full_key(storage, key)
    storage.client.put_object(Bucket=storage.bucket, Key=destination, Body=data)
    logger.info(
        "Wrote s3://%s/%s (%s bytes)", storage.bucket, destination, f"{len(data):,}"
    )
    return destination


def copy_key(storage, source_key, destination_key):
    """Copy an object within the project prefix, server side.

    This is how a rotating set becomes a monthly or yearly one. Promotion
    copies a set that has already been validated, rather than exporting
    again. A second export would be a different snapshot taken at a
    different time, and would need extra scheduled jobs that could fail
    without anyone noticing.

    Both keys go through full_key, so neither end of the copy can be outside
    the project prefix.
    """
    source = full_key(storage, source_key)
    destination = full_key(storage, destination_key)
    storage.client.copy_object(
        Bucket=storage.bucket,
        Key=destination,
        CopySource={"Bucket": storage.bucket, "Key": source},
    )
    logger.info("Copied %s to %s", source_key, destination_key)
    return destination


def key_exists(storage, key):
    """Is there an object at this key? A head request, so nothing is downloaded."""
    try:
        storage.client.head_object(Bucket=storage.bucket, Key=full_key(storage, key))
        return True
    except ClientError as exc:
        # 404 means "not there", which is a normal answer. Any other error
        # (bad credentials, wrong bucket, endpoint unreachable) is a real
        # failure and is raised. Reporting it as "not there" could make a
        # backup run treat a storage outage as an empty bucket.
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return False
        raise


def key_size(storage, key):
    """Size in bytes of the object at this key.

    Used after an upload to compare the stored size with what was sent,
    before anything old is pruned. Raises if the key does not exist, because
    at that point in a run a missing object is a failure.
    """
    head = storage.client.head_object(Bucket=storage.bucket, Key=full_key(storage, key))
    return head["ContentLength"]


def delete_key(storage, key):
    """Delete one object, and log it.

    This is the only function in the project that removes anything from the
    bucket. It deletes exactly the key it is given: no wildcards and no
    recursion.

    Every deletion is logged. The storage key pair has full access, so no
    permission stops the pipeline from deleting a backup, and the log is the
    record of what was removed. Bucket versioning keeps a deleted object
    recoverable for 60 days (the bucket's lifecycle rule).
    """
    target = full_key(storage, key)
    storage.client.delete_object(Bucket=storage.bucket, Key=target)
    logger.info("Deleted s3://%s/%s", storage.bucket, target)

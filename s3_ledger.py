"""
Shared S3-backed ledger helpers for the three pipeline scripts' de-dup
ledgers (drive_poll.py / preprocess.py / claude_sticker_reader.py).

Why this exists: Lambda invocations (a later migration step) get a fresh,
empty filesystem every time, so a local JSON ledger file would forget
everything between runs and every image would get reprocessed/re-billed
forever. Storing the ledger in S3 instead means it persists regardless of
where/how often the pipeline runs. This module is the one place that
S3-ledger logic lives -- each script's load_seen()/save_seen() just calls
into here, so a fix to (for example) the "no ledger yet" handling below
only needs to happen once, not three times.
"""
import json

import boto3
from botocore.exceptions import ClientError


def load_ledger(bucket, key, region):
    """Fetch a small JSON-array ledger object from S3, return as a set of
    strings. If the object doesn't exist yet (e.g. before the one-time
    migration has run, or this is a genuinely new ledger key) S3 raises a
    ClientError with code NoSuchKey -- that's the expected "empty ledger"
    case here, not a failure, so it's caught and treated as empty. Any
    other ClientError (bad bucket, permissions, network) re-raises so a
    real problem is never silently swallowed as "nothing seen yet"."""
    s3_client = boto3.client("s3", region_name=region)
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return set()
        raise
    return set(json.loads(response["Body"].read()))


def save_ledger(bucket, key, data, region):
    """Full overwrite of the ledger object -- matches the previous local
    full-overwrite json.dump behavior (no append, no versioning)."""
    s3_client = boto3.client("s3", region_name=region)
    body = json.dumps(list(data)).encode("utf-8")
    s3_client.put_object(Bucket=bucket, Key=key, Body=body,
                          ContentType="application/json")

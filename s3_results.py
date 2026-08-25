"""
Shared S3-backed helpers for the pipeline's output files (currently just
claude_sticker_reader.py's results_claude.csv / results_claude.xlsx).

Why this exists: same reason as s3_ledger.py -- Lambda invocations get a
fresh, empty filesystem every time (and cwd isn't guaranteed writable at
all), so writing results_claude.csv/.xlsx to a local relative path silently
loses every row the moment the invocation ends. Storing them in S3 instead
means they persist regardless of where/how often the pipeline runs, the
same fix already applied to the de-dup ledgers. This module is the one
place S3-object read/write logic for results lives, parallel to
s3_ledger.py for the ledgers -- kept as a separate module (rather than
folded into s3_ledger.py) because these are plain bytes objects (CSV text,
XLSX binary), not JSON-array ledgers.
"""
import boto3
from botocore.exceptions import ClientError


def get_object_bytes(bucket, key, region):
    """Fetch an S3 object's body as raw bytes, or None if it doesn't exist
    yet (first run before any results have been written, or a brand-new
    key). Mirrors s3_ledger.load_ledger's NoSuchKey handling -- any other
    ClientError (bad bucket, permissions, network) re-raises so a real
    problem is never silently treated as "nothing written yet"."""
    s3_client = boto3.client("s3", region_name=region)
    try:
        response = s3_client.get_object(Bucket=bucket, Key=key)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return response["Body"].read()


def get_object_text(bucket, key, region, encoding="utf-8"):
    """Same as get_object_bytes but decoded to str; returns "" (not None)
    when the object doesn't exist yet, since callers build up CSV text by
    concatenation and an empty string is the natural starting point."""
    body = get_object_bytes(bucket, key, region)
    return body.decode(encoding) if body is not None else ""


def put_object_bytes(bucket, key, body, region, content_type):
    """Full overwrite of the object -- matches s3_ledger.save_ledger's
    full-overwrite behavior. Callers pass the complete desired content
    (e.g. the whole accumulated CSV text, or a freshly rebuilt XLSX), not a
    delta -- S3 has no append."""
    s3_client = boto3.client("s3", region_name=region)
    s3_client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=content_type)


def put_object_text(bucket, key, text, region, encoding="utf-8"):
    put_object_bytes(bucket, key, text.encode(encoding), region, "text/csv")

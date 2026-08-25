"""
Shared helper for reading configuration from environment variables, used by
every script that needs the S3 bucket name, AWS region, or Google Drive
folder ID (drive_poll.py, preprocess.py, claude_sticker_reader.py,
scripts/migrate_ledgers_to_s3.py).

Why: the S3 bucket name and Drive folder ID aren't credentials -- you can't
do anything with either without the IAM/OAuth credentials that gate access
to them -- but hardcoding them meant anyone reading this (now-public) repo
could see exactly which bucket and which client's Drive folder this
pipeline touches. Reading them from the environment instead keeps the
actual values out of the code, same reasoning aws_secrets.py already
applies to credentials.

require_env fails LOUDLY, at import time, before any AWS call is attempted,
if a required variable is missing -- rather than falling back to a default
that might silently point at the wrong bucket or the wrong client's folder.
get_env is for the one value where a default is actually safe (AWS_REGION):
guessing a region wrong just means a slower/failed AWS call, not silently
reading or writing someone else's data.
"""
import os


def require_env(name):
    """Return the environment variable `name`, or raise RuntimeError with a
    clear message if it's unset or empty. Use this for values with no safe
    default -- e.g. S3_BUCKET or DRIVE_FOLDER_ID, where guessing wrong means
    silently touching the wrong bucket/folder instead of failing to run."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Required environment variable {name!r} is not set. "
            "Set it before running this script -- see README.md 'Setup' "
            "for local runs, or the Lambda function's environment "
            "variables for a deployed run."
        )
    return value


def get_env(name, default):
    """Return the environment variable `name`, or `default` if it's unset
    or empty. Only use this where a default is genuinely safe to fall back
    to -- never for the bucket name or Drive folder ID."""
    value = os.environ.get(name, "").strip()
    return value if value else default

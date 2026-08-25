"""
Shared helper for fetching credentials from AWS Secrets Manager, used by
drive_poll.py (Google service account JSON) and claude_sticker_reader.py
(Anthropic API key) instead of a local file / environment variable.

Why: a local service_account_key.json file or an ANTHROPIC_API_KEY env var
only exists on this machine, in this terminal session. Secrets Manager
credentials work the same way regardless of where the code runs (this
laptop today, a later Lambda invocation), and keep the actual secret values
out of the codebase entirely -- only the secret NAMES below are in code,
never a key/credential value.

IAM requirement: the sticker-ocr-pilot IAM user/role needs
secretsmanager:GetSecretValue, scoped to just the two secret ARNs used by
this project (sticker-ocr/google-service-account,
sticker-ocr/anthropic-api-key). This module does not apply that policy --
it must be granted separately. Until it is, calls here fail with an
AccessDeniedException from boto3.
"""
import boto3


def get_secret_string(secret_name, region):
    """Return the raw SecretString for `secret_name`. Callers decide how to
    interpret it: json.loads() for a structured secret (the Google service
    account JSON), or used directly for a plain-string secret (the
    Anthropic API key)."""
    client = boto3.client("secretsmanager", region_name=region)
    response = client.get_secret_value(SecretId=secret_name)
    return response["SecretString"]

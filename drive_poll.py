"""
Step 1 + 2: Poll a Google Drive folder for new images, de-duplicated,
then download each new image and upload it to S3 (audit copy).

Test plan: drop images into the Drive folder, run this, confirm they get
uploaded to your S3 bucket. Run again immediately after -> should upload 0
(de-dup still works, now end-to-end through S3).

Setup required before running:
  pip install google-api-python-client google-auth boto3 --break-system-packages
  - AWS CLI already configured (aws configure) -- boto3 reuses those credentials
  - The Google service account JSON must exist in AWS Secrets Manager as
    GOOGLE_SERVICE_ACCOUNT_SECRET_NAME below (in AWS_REGION), and the
    sticker-ocr-pilot IAM user/role needs secretsmanager:GetSecretValue on
    that secret's ARN -- see aws_secrets.py. Until that permission is
    granted, poll_once() fails with an AccessDeniedException.
  - S3_BUCKET and DRIVE_FOLDER_ID environment variables must be set (no
    default -- see env_config.py); AWS_REGION is optional, defaulting to
    ap-south-1.
"""

import io
import json
import os

import boto3
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from google.oauth2 import service_account

import aws_secrets
import env_config
import s3_ledger

# Google service account credentials now come from Secrets Manager instead
# of a local service_account_key.json file, so the same code runs
# regardless of machine/environment -- only the secret's NAME lives here,
# never the credential itself. See aws_secrets.py.
GOOGLE_SERVICE_ACCOUNT_SECRET_NAME = "sticker-ocr/google-service-account"
FOLDER_ID = env_config.require_env("DRIVE_FOLDER_ID")
SEEN_FILE = "seen_ids.json"  # legacy local ledger filename; kept only as a
                             # migrated-from reference, no longer read/written
LEDGER_KEY = "state/seen_ids.json"  # de-dup ledger now lives in S3 (see
                                     # s3_ledger.py) so it survives across
                                     # runs/environments, e.g. Lambda's
                                     # fresh-filesystem-per-invocation

S3_BUCKET = env_config.require_env("S3_BUCKET")
S3_PREFIX = "raw/"  # images land under s3://<bucket>/raw/<filename>
AWS_REGION = env_config.get_env("AWS_REGION", "ap-south-1")

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]


def load_seen():
    # A missing S3 object (first run before migration, or a brand-new
    # ledger) is treated as an empty ledger, not an error -- see
    # s3_ledger.load_ledger.
    return s3_ledger.load_ledger(S3_BUCKET, LEDGER_KEY, AWS_REGION)


def save_seen(seen_ids):
    # Full overwrite, matching the previous local json.dump behavior.
    s3_ledger.save_ledger(S3_BUCKET, LEDGER_KEY, seen_ids, AWS_REGION)


def list_folder_images(drive_service):
    query = (
        f"'{FOLDER_ID}' in parents "
        "and mimeType contains 'image/' "
        "and trashed = false"
    )
    results = drive_service.files().list(
        q=query,
        fields="files(id, name, createdTime)",
        pageSize=1000,
    ).execute()
    return results.get("files", [])


def download_file_bytes(drive_service, file_id):
    """Download a Drive file's raw bytes into memory."""
    request = drive_service.files().get_media(fileId=file_id)
    buffer = io.BytesIO()
    downloader = MediaIoBaseDownload(buffer, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buffer.seek(0)
    return buffer


def upload_to_s3(s3_client, file_bytes, filename):
    key = f"{S3_PREFIX}{filename}"
    s3_client.upload_fileobj(file_bytes, S3_BUCKET, key)
    return key


def poll_once():
    # Fetch the service account JSON from Secrets Manager and parse it the
    # same way the local file's contents were parsed -- from_service_account_info
    # takes the already-parsed dict where from_service_account_file took a
    # path, so this is a drop-in swap for the credential source only.
    secret_json = aws_secrets.get_secret_string(GOOGLE_SERVICE_ACCOUNT_SECRET_NAME, AWS_REGION)
    service_account_info = json.loads(secret_json)
    creds = service_account.Credentials.from_service_account_info(
        service_account_info, scopes=SCOPES
    )
    drive_service = build("drive", "v3", credentials=creds)
    s3_client = boto3.client("s3", region_name=AWS_REGION)

    seen_ids = load_seen()
    files = list_folder_images(drive_service)

    new_files = [f for f in files if f["id"] not in seen_ids]

    print(f"Total images in folder: {len(files)}")
    print(f"New (unseen) images this poll: {len(new_files)}")

    for f in new_files:
        print(f"  Downloading  {f['name']}  (id={f['id']}) ...")
        file_bytes = download_file_bytes(drive_service, f["id"])
        key = upload_to_s3(s3_client, file_bytes, f["name"])
        print(f"    -> uploaded to s3://{S3_BUCKET}/{key}")

    seen_ids.update(f["id"] for f in new_files)
    save_seen(seen_ids)

    return new_files


if __name__ == "__main__":
    poll_once()
"""
One-time migration: upload the current contents of the three local ledger
files (seen_ids.json / processed_seen.json / claude_read_ids.json) into
their new S3 state/ locations, via s3_ledger.save_ledger -- the same write
path the real pipeline scripts now use, so the migrated objects are in
exactly the format load_ledger() expects.

Run this ONCE, BEFORE drive_poll.py / preprocess.py / claude_sticker_reader.py
are switched to read from S3. If the scripts start reading S3 first, they'd
hit still-empty state/ keys and treat every already-processed image as new
-- mass reprocessing and duplicate Claude API spend. This script does not
touch or delete the local JSON files; they stay in place afterward as a
fallback/reference copy.

Requires the S3_BUCKET environment variable (no default -- see
env_config.py); AWS_REGION is optional, defaulting to ap-south-1.

After running, verify with (per-key):
    aws s3 cp s3://<S3_BUCKET>/state/<name>.json <local> --region <AWS_REGION>
and compare the downloaded JSON against the original local file.
"""
import json
import os
import sys

# This script lives in scripts/, but imports s3_ledger.py from the repo
# root -- add the root to sys.path so `import s3_ledger` resolves the same
# way it did when this file lived there directly. Run it from the repo
# root (`python scripts/migrate_ledgers_to_s3.py`) so the relative ledger
# filenames below still resolve too.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import env_config
import s3_ledger

S3_BUCKET = env_config.require_env("S3_BUCKET")
AWS_REGION = env_config.get_env("AWS_REGION", "ap-south-1")

MIGRATIONS = [
    ("seen_ids.json", "state/seen_ids.json"),
    ("processed_seen.json", "state/processed_seen.json"),
    ("claude_read_ids.json", "state/claude_read_ids.json"),
]


def main():
    for local_path, s3_key in MIGRATIONS:
        with open(local_path) as f:
            data = json.load(f)
        s3_ledger.save_ledger(S3_BUCKET, s3_key, set(data), AWS_REGION)
        print(f"{local_path} ({len(data)} entries) -> s3://{S3_BUCKET}/{s3_key}")


if __name__ == "__main__":
    main()

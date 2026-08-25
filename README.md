# Sticker OCR Pilot

Reads a two-column, handwritten item-code/quantity table off a photographed
warehouse pallet sticker, and turns it into a spreadsheet a human can
review. Photos are dropped into a Google Drive folder; everything after
that is automatic.

```
Google Drive folder  →  S3 raw/  →  S3 processed/  →  Claude (vision)  →  results_claude.csv/.xlsx
   (photo dropped)      (audit copy)  (cropped,          (reads the table,   (OK / FLAGGED per row)
                                        deskewed sticker)  self-rates confidence)
```

Each stage is de-duplicated against its own ledger stored in S3, so
re-running the pipeline only processes what's new since the last run.

## Why it's built this way

- **Every stage keeps a ledger, not just a "last run" timestamp.** A photo
  that fails detection (stage 2) or fails to parse (stage 3) is retried on
  the *next* run, not lost — but it's also never silently reprocessed (and
  re-billed, for the Claude step) once it succeeds.
- **State lives in S3, not on local disk.** The pipeline runs both as a
  long-lived local loop (`drive_poll_loop.py`) and as a scheduled AWS Lambda
  (`lambda_handler.py`). Lambda gets a fresh, empty filesystem on every
  invocation, so anything written locally (a ledger file, the results CSV)
  would be silently lost between runs. S3 is the one thing both
  environments can rely on.
- **Credentials come from AWS Secrets Manager, not files or env vars.**
  Neither the Google service-account key nor the Anthropic API key is ever
  read from disk or an environment variable at runtime — only the *name* of
  each secret is in the code (see `aws_secrets.py`). This is also why
  there's no credential file checked into this repo.
- **Claude reads the sticker instead of Amazon Textract**, which is the
  originally-intended OCR engine. Textract is currently blocked on the AWS
  account in use (`SubscriptionRequiredException`, an open AWS support
  case) — `claude_sticker_reader.py` is a parallel, swappable Tier 1 that
  exists only because of that, and says so in its own docstring, including
  an explicit note that its confidence signal is weaker than a
  Textract-based reader's would be (one model call, self-rating its own
  output, vs. three independent checks). Treat `status: OK` rows as
  provisionally trusted, not verified.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the deeper "why" —
in particular, how `preprocess.py` actually locates the sticker in a full
pallet photo, which took several failed approaches to get right and is
documented in detail so it doesn't get simplified back into one of them.

## Repo layout

```
.
├── drive_poll.py              # Stage 1: poll Drive, download new images, upload to S3 raw/
├── preprocess.py               # Stage 2: locate + crop + deskew the sticker, upload to S3 processed/
├── claude_sticker_reader.py    # Stage 3: read the crop with Claude, write results_claude.csv/.xlsx
├── drive_poll_loop.py          # Local runner: all 3 stages, every 10 min, until Ctrl+C
├── lambda_handler.py           # Same 3 stages, run once per invocation (for EventBridge + Lambda)
├── s3_ledger.py                 # Shared S3-backed de-dup ledger helpers
├── s3_results.py                # Shared S3-backed results (CSV/XLSX) read/write helpers
├── aws_secrets.py               # Shared Secrets Manager credential fetch
├── env_config.py                 # Shared required/optional environment variable helpers
├── Dockerfile                   # Lambda container image
├── requirements.txt
├── docs/
│   └── ARCHITECTURE.md          # Deeper design rationale, failure modes, known limitations
└── scripts/                     # One-off tools -- not part of the running pipeline
    ├── _measure.py               # Dumps HSV stats for known-good/known-bad sample images
    ├── _validate_crops.py        # Runs the detector locally over sample images, writes a contact sheet
    ├── migrate_ledgers_to_s3.py  # One-time: local ledger JSON -> S3 (already run for this project)
    └── migrate_results_to_s3.py  # One-time: local results CSV -> S3 (already run for this project)
```

## Setup

1. **Install dependencies:**
   ```
   pip install -r requirements.txt
   ```

2. **AWS CLI configured** with credentials that can reach S3 and Secrets
   Manager in the region the pipeline is configured for (`boto3` reuses
   whatever `aws configure` set up — no credentials are read from this
   project's code):
   ```
   aws configure
   ```

3. **Create an S3 bucket** to hold raw/processed images, ledgers, and
   results.

4. **Store two secrets in AWS Secrets Manager**, in the region you'll run
   the pipeline in:
   - A Google service-account JSON (with read access to the Drive folder
     you'll poll) — stored as a JSON *secret value*, not a file.
   - Your Anthropic API key — stored as a plain-string secret value.

   Point `GOOGLE_SERVICE_ACCOUNT_SECRET_NAME` (in `drive_poll.py`) and
   `ANTHROPIC_API_KEY_SECRET_NAME` (in `claude_sticker_reader.py`) at
   whatever names you gave those two secrets — these are just names, safe
   to leave in code, never the secret values themselves.

5. **Grant IAM permissions**: the AWS identity running this pipeline needs
   `secretsmanager:GetSecretValue` on those two secrets' ARNs, plus normal
   S3 read/write on the bucket from step 3. (This project does not check
   in an IAM policy document — see `docs/ARCHITECTURE.md` for why that's a
   known gap, not an oversight.)

6. **Set the required environment variables** (see table below) before
   running anything — every script fails immediately, with a clear error,
   if `S3_BUCKET` or `DRIVE_FOLDER_ID` is missing, rather than silently
   falling back to some default bucket/folder.

### Environment variables

Nothing here is a credential (those come from Secrets Manager, step 4) —
these three just tell the code *which* bucket and *which* Drive folder to
use, so that information doesn't have to be hardcoded into a public repo.
Handled by `env_config.py`, imported by every script that needs them.

| Variable | Required? | Default | Used by |
|---|---|---|---|
| `S3_BUCKET` | **Yes** | *(none — fails immediately if unset)* | `drive_poll.py`, `preprocess.py`, `claude_sticker_reader.py`, `scripts/migrate_ledgers_to_s3.py` |
| `DRIVE_FOLDER_ID` | **Yes** | *(none — fails immediately if unset)* | `drive_poll.py` |
| `AWS_REGION` | No | `ap-south-1` | all of the above |

**Local runs** — set them in your shell before running a script:

```
# PowerShell
$env:S3_BUCKET = "your-bucket-name"
$env:DRIVE_FOLDER_ID = "your-drive-folder-id"
# $env:AWS_REGION = "ap-south-1"   # optional, only if not ap-south-1

# bash
export S3_BUCKET=your-bucket-name
export DRIVE_FOLDER_ID=your-drive-folder-id
# export AWS_REGION=ap-south-1     # optional, only if not ap-south-1
```

They only need to be set once per terminal session — `drive_poll_loop.py`
and every one-off script inherit them from the environment for as long as
that shell stays open.

### Running it

Locally, as a long-lived loop (every 10 minutes until you stop it):
```
python drive_poll_loop.py
```

As a one-off, e.g. to verify one real Claude API call's cost before running
unattended:
```
python claude_sticker_reader.py --limit 1
```

As a Lambda: build and push the image from `Dockerfile`, point the
function's handler at `lambda_handler.lambda_handler`, and put it on an
EventBridge schedule (e.g. every 10 minutes) instead of running
`drive_poll_loop.py`'s local sleep loop. Set `S3_BUCKET` and
`DRIVE_FOLDER_ID` under the Lambda function's own **Configuration →
Environment variables** — do *not* try to set `AWS_REGION` there, it's a
reserved key Lambda manages itself; see `lambda_handler.py`'s docstring for
the full explanation.

## Output

`results_claude.csv` / `results_claude.xlsx` (in S3, not local disk) —
one row per item-code/quantity pair read off a sticker, each marked `OK`
(high confidence, auto-acceptable) or `FLAGGED` (needs a human to check the
sticker photo directly), with a `reason` explaining *why* whenever it's not
a clean high-confidence read.

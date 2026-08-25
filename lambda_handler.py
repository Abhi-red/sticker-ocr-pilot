"""
Lambda entry point for the sticker-OCR pilot pipeline (Step 4 of the AWS
Lambda + EventBridge migration).

Lambda functions run once per invocation and exit -- there's no persistent
process to loop-and-sleep in like drive_poll_loop.py's `while True`.
EventBridge takes over the "every 10 minutes" timing externally, invoking
this handler on a schedule instead of a local sleep(600) driving it. This
module runs exactly one cycle of the same three stages drive_poll_loop.py
already runs locally -- the identical functions, in the identical order,
with the identical per-stage try/except so one stage failing doesn't stop
the others. No business logic lives here or changes in drive_poll.py /
preprocess.py / claude_sticker_reader.py -- this only changes how the three
stages are invoked (once, on demand) instead of what they do.

drive_poll_loop.py is kept exactly as-is alongside this file for local
testing/fallback -- `python drive_poll_loop.py` still loops forever locally,
independent of this handler.

REQUIRED LAMBDA ENVIRONMENT VARIABLES -- this handler imports drive_poll,
preprocess, and claude_sticker_reader below, and each of those reads
S3_BUCKET and DRIVE_FOLDER_ID (drive_poll.py only) via env_config.py at
import time. That means this Lambda function's *Configuration ->
Environment variables* must set:
  - S3_BUCKET       (required, no default)
  - DRIVE_FOLDER_ID (required, no default)
  - AWS_REGION      (optional; defaults to ap-south-1 if unset -- but see
                      note below, Lambda usually sets this automatically)
Missing S3_BUCKET or DRIVE_FOLDER_ID fails the import itself -- every
invocation errors immediately, before any AWS call is attempted, rather
than silently running against last year's bucket. See README.md 'Setup'.

Note on AWS_REGION: AWS_REGION is a RESERVED Lambda environment variable --
Lambda sets it automatically to whatever region the function itself is
deployed in, and the console/CLI will refuse to let you set it manually as
a custom environment variable. env_config.get_env("AWS_REGION", ...)
therefore always picks up Lambda's own value here, never the "ap-south-1"
fallback (that fallback only ever applies to a local run with no
AWS_REGION set at all). In practice this is a non-issue as long as the
function is deployed in the same region as the S3 bucket and Secrets
Manager secrets it needs -- if it ever isn't, there is no environment
variable available to fix that; the boto3 client calls would need an
explicit region_name instead.
"""
import traceback

import drive_poll
import preprocess
import claude_sticker_reader


def lambda_handler(event, context):
    """Run one full pipeline cycle: Drive poll -> preprocess -> Claude read.

    Mirrors drive_poll_loop.run_cycle()'s per-stage try/except: one stage
    raising (e.g. a transient API error) doesn't stop the remaining stages
    from running this invocation, and doesn't fail the whole Lambda
    invocation -- it's recorded in the returned summary instead. A failed
    stage just gets retried on the next EventBridge-triggered invocation,
    the same way a failed stage locally just gets retried next loop cycle.

    Returns a summary dict (not just prints) because that's what shows up
    in the Lambda invocation result / CloudWatch for a human or caller to
    check at a glance -- print() output alone only goes to CloudWatch Logs.
    """
    summary = {
        "drive_poll": {"new_images": None, "error": None},
        "preprocess": {"new_images": None, "error": None},
        "claude_sticker_reader": {"new_images": None, "error": None},
    }

    try:
        print("-- Step 1: Drive poll + S3 upload --")
        new_files = drive_poll.poll_once()
        summary["drive_poll"]["new_images"] = len(new_files)
    except Exception as e:
        print("ERROR during drive_poll step (will retry next invocation):")
        traceback.print_exc()
        summary["drive_poll"]["error"] = f"{type(e).__name__}: {e}"

    try:
        print("-- Step 2: Preprocess new raw images --")
        processed_keys = preprocess.process_once()
        summary["preprocess"]["new_images"] = len(processed_keys)
    except Exception as e:
        print("ERROR during preprocess step (will retry next invocation):")
        traceback.print_exc()
        summary["preprocess"]["error"] = f"{type(e).__name__}: {e}"

    try:
        print("-- Step 3: Claude sticker read --")
        newly_seen = claude_sticker_reader.process_once()
        summary["claude_sticker_reader"]["new_images"] = len(newly_seen)
    except Exception as e:
        print("ERROR during claude_sticker_reader step (will retry next invocation):")
        traceback.print_exc()
        summary["claude_sticker_reader"]["error"] = f"{type(e).__name__}: {e}"

    return summary


if __name__ == "__main__":
    # Local smoke test: `python lambda_handler.py` runs one cycle exactly
    # like a real Lambda invocation would, without needing to deploy.
    import json
    print(json.dumps(lambda_handler({}, None), indent=2))

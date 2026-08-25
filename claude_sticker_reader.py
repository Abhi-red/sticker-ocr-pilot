"""
Temporary parallel Tier 1 for the sticker-OCR pilot: read every crop in
s3://<bucket>/processed/ with the Claude API (vision) instead of Amazon
Textract, pair the digits into item_code/quantity rows, and gate each row to
an OK (auto-accept) / FLAGGED (needs human review) decision.

WHY THIS SCRIPT EXISTS INSTEAD OF textract_reader.py
Amazon Textract is currently blocked on this AWS account -- every call raises
SubscriptionRequiredException, and that persists even after confirming the
"Upgrade to Paid Plan" flow by email. This is an open AWS Support case, not a
code problem. Rather than block the pilot on AWS support, this script reads
the same processed/ images with the Claude API directly (api.anthropic.com,
the anthropic Python SDK -- NOT Amazon Bedrock, so it is completely
independent of the blocked AWS service). Swap back to textract_reader.py as
Tier 1 once AWS resolves the account issue; this script's ledger and CSV
(claude_read_ids.json / results_claude.csv) are separate files from
Textract's (textract_read_ids.json / results.csv) so the two never collide
and can be run/compared side by side.

Setup required before running:
  pip install anthropic boto3 opencv-python-headless numpy openpyxl --break-system-packages
  - AWS CLI already configured (aws configure) -- boto3 reuses those
    credentials for S3, which was never blocked (only Textract was).
  - The Anthropic API key must exist in AWS Secrets Manager as
    ANTHROPIC_API_KEY_SECRET_NAME below (in AWS_REGION) -- no longer read
    from an environment variable. Never hardcode a key in this file. The
    sticker-ocr-pilot IAM user/role needs secretsmanager:GetSecretValue on
    that secret's ARN -- see aws_secrets.py. If the secret can't be fetched
    (not yet permitted, or doesn't exist), process_once() exits immediately
    with a clear message instead of letting the SDK fail deep in a stack
    trace.
  - S3_BUCKET environment variable must be set (no default -- see
    env_config.py); AWS_REGION is optional, defaulting to ap-south-1.

Run it with:
    python claude_sticker_reader.py
Re-running only reads images that haven't been read before (ledger below);
results_claude.csv accumulates across runs rather than being overwritten.

results_claude.csv and results_claude.xlsx are both stored in S3 (see
RESULTS_CSV_KEY / RESULTS_XLSX_KEY and s3_results.py), the same fix already
applied to the de-dup ledger in s3_ledger.py -- a local path would be
silently wiped every time on Lambda's ephemeral filesystem, since Lambda
invocations get a fresh empty filesystem each time and cwd isn't even
guaranteed writable. The CSV object stays the source of truth -- it is
re-uploaded (full object, S3 has no true append) after every image that's
successfully read, so a crash mid-run never loses work already paid for.
The Excel object is a formatted VIEW of that CSV, rebuilt from scratch in
memory at the end of every run rather than appended to. That means it
stays correct even if the CSV was edited by hand, and a run that reads
nothing new still leaves it consistent with the CSV.

---------------------------------------------------------------------------
WHY THIS SCRIPT'S CONFIDENCE SIGNAL IS WEAKER THAN textract_reader.py'S --
READ THIS BEFORE TRUSTING "OK" ROWS THE SAME WAY YOU'D TRUST TEXTRACT'S.

textract_reader.py gates OK vs FLAGGED on THREE INDEPENDENT checks that each
catch a different failure mode: Textract's own glyph confidence, an
independent colour check (is this digit actually sitting on the sticker's
yellow paper?), and a structural check (does the row-grouping produce a
clean 1 item-code : 1 quantity pairing?). A row only passes if all three
agree -- so a confidently-wrong Textract read still gets caught if it fails
the colour or structure check.

This script has exactly ONE signal: the same single Claude call that reads
the digits is also the thing self-reporting how confident it is in what it
just read. There is no second, independent OCR engine and no geometric
cross-check here -- if the model is confidently wrong, nothing in this
script can catch that, because the only evidence for "this row is correct"
and the only evidence for "trust me, it's correct" come from the same
inference call. That is a materially weaker guarantee than genuine
cross-engine agreement, and is precisely why this is a stop-gap: it exists
only because Textract is unavailable, not because self-reported confidence
is considered an adequate long-term substitute for it.

The only mitigation available at this single-call layer is prompt design:
the prompt below explicitly tells the model not to guess a digit it isn't
sure of, to reserve "high" for rows it is genuinely certain about (not just
plausible), and to explain *why* whenever it isn't high. That raises the
odds that "high" means something, but it is still the model grading its own
homework -- treat "OK" rows here as provisionally trusted, not Textract-grade
verified, and prioritize getting Textract unblocked over tuning this prompt
further.
---------------------------------------------------------------------------
"""

import base64
import csv
import io
import json
import re

import anthropic
import boto3
import cv2
import numpy as np
import openpyxl
from botocore.exceptions import ClientError
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import aws_secrets
import env_config
import s3_ledger
import s3_results

S3_BUCKET = env_config.require_env("S3_BUCKET")
PROCESSED_PREFIX = "processed/"
AWS_REGION = env_config.get_env("AWS_REGION", "ap-south-1")
# Anthropic API key now comes from Secrets Manager instead of an env var, so
# the same code runs regardless of machine/environment -- only the secret's
# NAME lives here, never the key itself. See aws_secrets.py.
ANTHROPIC_API_KEY_SECRET_NAME = "sticker-ocr/anthropic-api-key"
SEEN_FILE = "claude_read_ids.json"  # legacy local ledger filename; kept only
                                    # as a migrated-from reference, no longer
                                    # read/written
LEDGER_KEY = "state/claude_read_ids.json"  # de-dup ledger now lives in S3
                                            # (see s3_ledger.py) so it
                                            # survives across runs/environments
RESULTS_CSV = "results_claude.csv"    # display name only (printed to logs);
RESULTS_XLSX = "results_claude.xlsx"  # the files themselves live in S3, not
                                       # local disk -- see RESULTS_*_KEY below
RESULTS_CSV_KEY = "results/results_claude.csv"    # like LEDGER_KEY, this
RESULTS_XLSX_KEY = "results/results_claude.xlsx"  # survives across runs and
                                                   # Lambda invocations because
                                                   # it's not on local disk

CLAUDE_MODEL = "claude-haiku-4-5-20251001"
CLAUDE_MAX_TOKENS = 4096
VALID_CONFIDENCE_VALUES = {"high", "medium", "low"}

# Haiku 4.5 pricing (per million tokens). Cache rates are relative to the
# input rate; included for correctness even though this script sets no
# cache_control today, so cache token counts should print as 0.
HAIKU_INPUT_PER_MTOK = 1.00
HAIKU_OUTPUT_PER_MTOK = 5.00
HAIKU_CACHE_WRITE_MULTIPLIER = 1.25
HAIKU_CACHE_READ_MULTIPLIER = 0.1

EXTRACTION_PROMPT = """This image shows a single warehouse pallet sticker. \
On it is a handwritten two-column table: the LEFT column is an item code, \
the RIGHT column is a quantity. There may be multiple rows.

Read every row and report it as JSON, with this exact shape and nothing else:

{
  "rows": [
    {
      "item_code": "<the left-column value, as written>",
      "quantity": "<the right-column value, as written>",
      "confidence": "high" | "medium" | "low",
      "reason": "<short explanation, required unless confidence is high>"
    }
  ]
}

If the sticker has no legible table at all, return {"rows": []}.

Rules for confidence -- follow these exactly, this is the most important
part of the task:
- Do NOT guess a digit you are not sure of. If a digit is smudged,
  overwritten, ambiguous between two readings, or cut off, do not silently
  pick the more likely one and call it "high" -- report "medium" or "low"
  instead and say in "reason" exactly which digit(s) are uncertain and why
  (e.g. "the 3rd digit of the item code could be a 5 or a 6, ink is
  smudged").
- Reserve "high" only for rows you are genuinely certain about, not merely
  "probably right". A confident-sounding guess is worse than an honest
  "low" -- a human will review anything not marked "high", so there is no
  cost to under-claiming confidence and a real cost to over-claiming it.
- "reason" can be left empty only when confidence is "high" and there is
  nothing worth flagging.

Return ONLY the JSON object. Do not wrap it in markdown code fences, do not
add commentary before or after it.
"""


def load_seen():
    # A missing S3 object (first run before migration, or a brand-new
    # ledger) is treated as an empty ledger, not an error -- see
    # s3_ledger.load_ledger.
    return s3_ledger.load_ledger(S3_BUCKET, LEDGER_KEY, AWS_REGION)


def save_seen(seen_keys):
    # Full overwrite, matching the previous local json.dump behavior.
    s3_ledger.save_ledger(S3_BUCKET, LEDGER_KEY, seen_keys, AWS_REGION)


def list_processed_images(s3_client):
    resp = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix=PROCESSED_PREFIX)
    return [obj["Key"] for obj in resp.get("Contents", []) if not obj["Key"].endswith("/")]


def download_image(s3_client, key):
    """One S3 GetObject, returns both the raw bytes (sent to Claude) and the
    decoded array (just used as a corruption check before spending an API
    call on a bad download)."""
    buffer = io.BytesIO()
    s3_client.download_fileobj(S3_BUCKET, key, buffer)
    raw = buffer.getvalue()
    image = cv2.imdecode(np.frombuffer(raw, dtype=np.uint8), cv2.IMREAD_COLOR)
    return raw, image


def call_claude(client, image_bytes):
    """Single vision call. Returns (text, usage).

    usage is response.usage, captured unconditionally (including on a
    refusal, since refusal turns still bill input tokens) so callers can
    report real per-image cost. text is None on a refusal.

    Raises anthropic.AuthenticationError / PermissionDeniedError / NotFoundError
    for account-level problems (bad key, no access, bad model string) --
    callers should treat those as fatal for the whole run, not per-image.
    Raises anthropic.APIError (RateLimitError / APIConnectionError /
    APIStatusError / BadRequestError etc.) for per-image problems -- callers
    should skip and retry next run. The SDK already retries transient
    errors (rate limits, 5xxs, connection issues) internally before raising,
    so no extra retry logic is added here.
    """
    b64_data = base64.standard_b64encode(image_bytes).decode("ascii")
    response = client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=CLAUDE_MAX_TOKENS,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/jpeg",
                            "data": b64_data,
                        },
                    },
                    {"type": "text", "text": EXTRACTION_PROMPT},
                ],
            }
        ],
    )
    usage = response.usage

    if response.stop_reason == "refusal":
        # Opus's safety classifier occasionally false-positives on benign
        # content; content may be empty/partial here rather than raising an
        # exception. Treat exactly like a parse failure below.
        return None, usage

    text_parts = [block.text for block in response.content if block.type == "text"]
    return "".join(text_parts), usage


def estimate_cost(usage):
    """Real per-call cost from response.usage, at Haiku 4.5 pricing."""
    input_cost = usage.input_tokens / 1_000_000 * HAIKU_INPUT_PER_MTOK
    output_cost = usage.output_tokens / 1_000_000 * HAIKU_OUTPUT_PER_MTOK
    cache_creation = getattr(usage, "cache_creation_input_tokens", 0) or 0
    cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
    cache_write_cost = cache_creation / 1_000_000 * HAIKU_INPUT_PER_MTOK * HAIKU_CACHE_WRITE_MULTIPLIER
    cache_read_cost = cache_read / 1_000_000 * HAIKU_INPUT_PER_MTOK * HAIKU_CACHE_READ_MULTIPLIER
    return input_cost + output_cost + cache_write_cost + cache_read_cost


def parse_response(raw_text):
    """Strips markdown code fences (the model may add them despite being
    told not to) and parses JSON. Returns the parsed dict, or raises
    ValueError with a human-readable reason on any failure -- callers must
    NOT mark the image as seen when this raises, so it retries next run.
    """
    if raw_text is None:
        raise ValueError("model refused to answer (stop_reason=refusal)")

    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    text = text.strip()

    if not text:
        raise ValueError("empty response text")

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as e:
        snippet = raw_text[:500]
        raise ValueError(f"response was not valid JSON ({e}); raw text: {snippet!r}")

    if not isinstance(parsed, dict) or "rows" not in parsed:
        raise ValueError(f"parsed JSON missing 'rows' key: {parsed!r}")
    if not isinstance(parsed["rows"], list):
        raise ValueError(f"'rows' is not a list: {parsed['rows']!r}")

    return parsed


def build_rows(parsed):
    """Turns parsed {"rows": [...]} into row dicts with status/reason
    filled in. Defensively normalizes each row rather than discarding the
    whole image on a single bad row -- see module docstring for why a
    structurally-valid response (even an all-FLAGGED one) counts as a
    successful read, not a failure."""
    rows = []
    for entry in parsed["rows"]:
        if not isinstance(entry, dict):
            entry = {}

        item_code = entry.get("item_code")
        quantity = entry.get("quantity")
        reason = (entry.get("reason") or "").strip()
        confidence_raw = str(entry.get("confidence", "")).strip().lower()

        if confidence_raw in VALID_CONFIDENCE_VALUES:
            confidence = confidence_raw
        else:
            confidence = "low"
            unexpected_note = f"model returned unrecognized confidence value: {entry.get('confidence')!r}"
            reason = f"{unexpected_note}; {reason}" if reason else unexpected_note

        status = "OK" if confidence == "high" else "FLAGGED"

        rows.append({
            "item_code": item_code,
            "quantity": quantity,
            "confidence": confidence,
            "status": status,
            "reason": reason,
        })
    return rows


def load_results_csv_text():
    """Fetch the current results_claude.csv content from S3 as text ("" if
    nothing has been written yet). Called once per run, like load_seen()."""
    return s3_results.get_object_text(S3_BUCKET, RESULTS_CSV_KEY, AWS_REGION)


def append_rows_csv(existing_text, source_image, rows):
    """Returns updated CSV text with `rows` appended to `existing_text`.
    Writes the header only when existing_text is empty (first-ever write).
    Pure string building, no disk I/O -- the caller is responsible for
    uploading the result back to S3 (see save_results_csv_text)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if not existing_text:
        writer.writerow(["source_image", "item_code", "quantity", "confidence", "status", "reason"])
    for row in rows:
        writer.writerow([
            source_image,
            row["item_code"] or "",
            row["quantity"] or "",
            row["confidence"],
            row["status"],
            row["reason"],
        ])
    return existing_text + buffer.getvalue()


def save_results_csv_text(csv_text):
    """Full overwrite of the S3 CSV object with the complete accumulated
    text. Called after every successfully-read image (not just at the end
    of the run) so a crash mid-run never loses a row already paid for --
    the same durability guarantee the old local-append behavior had."""
    s3_results.put_object_text(S3_BUCKET, RESULTS_CSV_KEY, csv_text, AWS_REGION)


XLSX_HEADER_FILL = PatternFill("solid", fgColor="1F3864")
XLSX_FLAGGED_FILL = PatternFill("solid", fgColor="FCE4E4")
XLSX_COLUMN_WIDTHS = [34, 12, 11, 12, 10, 90]


def export_csv_to_xlsx(csv_text):
    """Rebuild results_claude.xlsx (in memory) from the given CSV text and
    upload it to RESULTS_XLSX_KEY in S3.

    Deliberately a full rebuild, not an append: the CSV is the source of
    truth, so regenerating means the workbook can never drift out of sync
    with it, and rows written by earlier runs (or before this function
    existed) get picked up automatically.

    Called only AFTER every image has been read and written to the CSV, so
    a failure here costs nothing that hasn't already been saved. No local
    file lock to worry about (unlike the old local-.xlsx version) since
    this writes straight to S3. Returns the S3 key actually written, or
    None if there was nothing to export.
    """
    if not csv_text:
        print(f"No {RESULTS_CSV} content to export -- skipping Excel output.")
        return None

    rows = list(csv.reader(io.StringIO(csv_text)))

    if not rows:
        print(f"{RESULTS_CSV} is empty -- skipping Excel output.")
        return None

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "results"

    header, data_rows = rows[0], rows[1:]
    sheet.append(header)
    for row in data_rows:
        sheet.append(row)

    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = XLSX_HEADER_FILL
        cell.alignment = Alignment(vertical="center")

    # Tint FLAGGED rows so the ones needing human review are obvious at a
    # glance -- most rows are flagged, so this is the primary way to scan.
    try:
        status_index = header.index("status")
    except ValueError:
        status_index = None

    if status_index is not None:
        for excel_row, row in enumerate(data_rows, start=2):
            if len(row) > status_index and row[status_index] == "FLAGGED":
                for cell in sheet[excel_row]:
                    cell.fill = XLSX_FLAGGED_FILL

    for index, width in enumerate(XLSX_COLUMN_WIDTHS[:len(header)], start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width

    # The reason column is long prose; wrap it instead of letting it run
    # off the screen or get truncated by the neighbouring cell.
    if "reason" in header:
        reason_letter = get_column_letter(header.index("reason") + 1)
        for (cell,) in sheet[f"{reason_letter}2:{reason_letter}{sheet.max_row}"]:
            cell.alignment = Alignment(wrap_text=True, vertical="top")

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = f"A1:{get_column_letter(len(header))}{sheet.max_row}"

    buffer = io.BytesIO()
    workbook.save(buffer)
    s3_results.put_object_bytes(
        S3_BUCKET, RESULTS_XLSX_KEY, buffer.getvalue(), AWS_REGION,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    print(f"Excel written: s3://{S3_BUCKET}/{RESULTS_XLSX_KEY} ({len(data_rows)} row(s))")
    return RESULTS_XLSX_KEY


def process_once(limit=None):
    """Read new processed/ images with Claude.

    limit: if set, stop after this many images have been successfully read
    (used to verify real per-image cost on one image before running
    unattended). None (default) processes every new image, unchanged from
    prior behavior -- this is what drive_poll_loop.py's automatic cycle
    calls.
    """
    try:
        # SecretString for this secret is the raw API key value itself (not
        # JSON), used the same way the ANTHROPIC_API_KEY env var was used.
        api_key = aws_secrets.get_secret_string(ANTHROPIC_API_KEY_SECRET_NAME, AWS_REGION).strip()
    except ClientError as e:
        # A plain Exception (not SystemExit/BaseException) so that when this
        # runs inside drive_poll_loop.py's automatic cycle, the loop's
        # `except Exception` catches it, logs it, and retries next cycle --
        # instead of a fetch failure silently killing the whole 10-minute
        # loop. Covers both "secret doesn't exist" and "IAM permission not
        # yet granted" (AccessDeniedException) -- the latter is expected
        # until secretsmanager:GetSecretValue is granted on this secret's ARN.
        raise RuntimeError(
            f"Could not fetch {ANTHROPIC_API_KEY_SECRET_NAME!r} from Secrets "
            f"Manager ({type(e).__name__}: {e}). Confirm the secret exists in "
            f"{AWS_REGION} and the sticker-ocr-pilot IAM user/role has "
            "secretsmanager:GetSecretValue on it. Never hardcode the key in "
            "claude_sticker_reader.py."
        ) from e

    s3_client = boto3.client("s3", region_name=AWS_REGION)
    claude_client = anthropic.Anthropic(api_key=api_key)

    seen_keys = load_seen()
    csv_text = load_results_csv_text()
    all_keys = list_processed_images(s3_client)
    new_keys = [k for k in all_keys if k not in seen_keys]

    print(f"Total images in processed/: {len(all_keys)}")
    print(f"New (unread) images this run: {len(new_keys)}")
    if limit is not None:
        print(f"Limit: stopping after {limit} image(s)")

    newly_seen = set()
    total_cost = 0.0
    for key in new_keys:
        if limit is not None and len(newly_seen) >= limit:
            print(f"  Reached limit={limit}, stopping.")
            break

        print(f"  {key} ...")
        raw, image = download_image(s3_client, key)
        if image is None:
            print("    -> FAILED TO DECODE, skipping (will retry next run)")
            continue

        try:
            raw_text, usage = call_claude(claude_client, raw)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError, anthropic.NotFoundError) as e:
            # Account/config-level -- every remaining image would fail
            # identically, so stop immediately instead of burning the rest
            # of the batch on the same error.
            print(f"    -> Claude API account/config error ({type(e).__name__}): {e}")
            print("    -> stopping run: this needs fixing in the Anthropic account or "
                  f"the {ANTHROPIC_API_KEY_SECRET_NAME!r} secret value/model string, "
                  "not a code retry.")
            break
        except anthropic.APIError as e:
            print(f"    -> Claude API call failed ({type(e).__name__}), skipping (will retry next run): {e}")
            continue

        cost = estimate_cost(usage)
        total_cost += cost
        print(f"    -> usage: input_tokens={usage.input_tokens} output_tokens={usage.output_tokens} "
              f"cache_read={getattr(usage, 'cache_read_input_tokens', 0) or 0} "
              f"cache_creation={getattr(usage, 'cache_creation_input_tokens', 0) or 0} "
              f"-> cost=${cost:.5f}")

        try:
            parsed = parse_response(raw_text)
        except ValueError as e:
            print(f"    -> could not parse a usable response, skipping (will retry next run): {e}")
            continue

        if not parsed["rows"]:
            print("    -> no readable table found, skipping (will retry next run)")
            continue

        rows = build_rows(parsed)
        csv_text = append_rows_csv(csv_text, key, rows)
        save_results_csv_text(csv_text)

        ok_count = sum(1 for r in rows if r["status"] == "OK")
        print(f"    -> {len(rows)} row(s): {ok_count} OK, {len(rows) - ok_count} FLAGGED")
        newly_seen.add(key)

    seen_keys.update(newly_seen)
    save_seen(seen_keys)

    if newly_seen:
        print(f"Total cost this run: ${total_cost:.5f} across {len(newly_seen)} image(s)")

    # Unconditional: even a run that read nothing new should leave the
    # workbook consistent with the CSV (e.g. first run after this export
    # was added, when every row already exists in the CSV but not yet in
    # any .xlsx).
    export_csv_to_xlsx(csv_text)
    return newly_seen


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Read sticker crops with Claude.")
    parser.add_argument(
        "--limit", type=int, default=None,
        help="Process at most N new images (e.g. --limit 1 to verify real per-image cost).",
    )
    args = parser.parse_args()
    process_once(limit=args.limit)

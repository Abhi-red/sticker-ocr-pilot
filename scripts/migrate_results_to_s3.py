"""
One-time migration: upload the local results_claude.csv (the pilot's real
OK/FLAGGED rows read before this pipeline's output was moved to S3) to its
new S3 results/ location, then rebuild results_claude.xlsx from it in S3 --
mirrors migrate_ledgers_to_s3.py for the de-dup ledgers, but for the output
files instead of the state files.

Run this ONCE, after pulling the S3-backed claude_sticker_reader.py but
before/regardless of the next real run -- process_once() only ever appends
new rows on top of whatever's already in S3, so if this migration doesn't
run first, the rows already collected locally (pre-migration pilot reads)
are simply never carried over and stay stranded on this machine. This
script does not touch or delete the local CSV; it stays in place afterward
as a fallback/reference copy. Safe to run more than once -- it always
overwrites the S3 objects with the local CSV's current content rather than
appending, so re-running just re-syncs them.
"""
import os
import sys

# This script lives in scripts/, but imports claude_sticker_reader.py from
# the repo root -- add the root to sys.path so the import resolves the same
# way it did when this file lived there directly. Run it from the repo
# root (`python scripts/migrate_results_to_s3.py`) so the relative CSV path
# below still resolves too.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import claude_sticker_reader as reader

LOCAL_RESULTS_CSV = "results_claude.csv"


def main():
    with open(LOCAL_RESULTS_CSV, newline="", encoding="utf-8") as f:
        csv_text = f.read()

    if not csv_text.strip():
        print(f"{LOCAL_RESULTS_CSV} is empty locally -- nothing to migrate.")
        return

    reader.save_results_csv_text(csv_text)
    row_count = csv_text.count("\n") - 1  # minus header
    print(f"{LOCAL_RESULTS_CSV} ({row_count} row(s)) -> "
          f"s3://{reader.S3_BUCKET}/{reader.RESULTS_CSV_KEY}")

    reader.export_csv_to_xlsx(csv_text)


if __name__ == "__main__":
    main()

"""
Self-looping pipeline runner: every 10 minutes, in order:
  1. Poll Drive for new images, download, push to S3 raw/  (drive_poll.py)
  2. Preprocess any new raw images into processed/          (preprocess.py)
  3. Read new processed/ crops with the Claude API          (claude_sticker_reader.py)

All three steps run every cycle so no stage falls behind the one before it.

Tradeoff vs. Task Scheduler: this only keeps running as long as this
terminal/process stays open. Closing the terminal, sleeping the laptop,
or a crash stops it until manually restarted.

Run it with:
    python drive_poll_loop.py
Stop it with:
    Ctrl+C in the terminal
"""

import time
import traceback
import datetime

import drive_poll
import preprocess
import claude_sticker_reader

POLL_INTERVAL_SECONDS = 10 * 60  # 10 minutes


def run_cycle():
    timestamp = datetime.datetime.now().isoformat(timespec="seconds")
    print(f"\n=== Cycle at {timestamp} ===")

    try:
        print("-- Step 1: Drive poll + S3 upload --")
        drive_poll.poll_once()
    except Exception:
        print("ERROR during drive_poll step (will retry next cycle):")
        traceback.print_exc()

    try:
        print("-- Step 2: Preprocess new raw images --")
        preprocess.process_once()
    except Exception:
        print("ERROR during preprocess step (will retry next cycle):")
        traceback.print_exc()

    try:
        print("-- Step 3: Claude sticker read --")
        claude_sticker_reader.process_once()
    except Exception:
        print("ERROR during claude_sticker_reader step (will retry next cycle):")
        traceback.print_exc()


def main():
    print(f"Starting pipeline loop -- every {POLL_INTERVAL_SECONDS // 60} minutes.")
    print("Press Ctrl+C to stop.")

    while True:
        run_cycle()
        print(f"Sleeping {POLL_INTERVAL_SECONDS // 60} minutes...\n")
        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped by user (Ctrl+C).")
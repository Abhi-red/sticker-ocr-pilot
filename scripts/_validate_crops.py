"""Validation harness for the preprocess.py detector. Runs detect_sticker()
over every raw image LOCALLY, writes each crop to disk plus a labelled
contact sheet, and prints a per-image summary. Uploads nothing.

    python scripts/_validate_crops.py
(run from the repo root, so preprocess.py and the TEMP raw-image dir resolve)
"""
import glob
import os
import sys

import cv2
import numpy as np

# This script lives in scripts/, but imports preprocess.py from the repo
# root -- add the root to sys.path so `import preprocess` resolves the same
# way it did when this file lived there directly.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import preprocess as P

RAW_DIR = os.path.join(os.environ["TEMP"], "sticker_raw")
OUT_DIR = os.path.join(os.environ["TEMP"], "sticker_newcrops")
SHEET = os.path.join(OUT_DIR, "_contact_sheet.jpg")

CELL_W, CELL_H = 430, 330
COLS = 4

os.makedirs(OUT_DIR, exist_ok=True)
for stale in glob.glob(os.path.join(OUT_DIR, "*.jpg")):
    os.remove(stale)

results = []
for path in sorted(glob.glob(os.path.join(RAW_DIR, "*.jpg"))):
    name = os.path.basename(path)
    short = name.replace("IMG-20260624-", "").replace(".jpg", "")
    image = cv2.imread(path)
    crop, angle = P.detect_sticker(image)
    if crop is None:
        results.append((short, None, None, image.shape))
        print(f"{short:8s} {image.shape[1]:>5}x{image.shape[0]:<5}  NO STICKER FOUND")
        continue
    out_path = os.path.join(OUT_DIR, f"{short}.jpg")
    cv2.imwrite(out_path, crop)
    results.append((short, crop, angle, image.shape))
    print(f"{short:8s} {image.shape[1]:>5}x{image.shape[0]:<5}  -> "
          f"{crop.shape[1]}x{crop.shape[0]}  skew {angle:6.1f} deg")

# Contact sheet so every crop can be eyeballed side by side.
rows = (len(results) + COLS - 1) // COLS
sheet = np.full((rows * CELL_H, COLS * CELL_W, 3), 30, dtype=np.uint8)
for idx, (short, crop, angle, raw_shape) in enumerate(results):
    r, c = divmod(idx, COLS)
    y0, x0 = r * CELL_H, c * CELL_W
    cell = sheet[y0:y0 + CELL_H, x0:x0 + CELL_W]
    if crop is None:
        cv2.putText(cell, "NO STICKER", (20, CELL_H // 2),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.9, (60, 60, 220), 2)
        label = f"{short}  FAIL"
    else:
        scale = min((CELL_W - 16) / crop.shape[1], (CELL_H - 40) / crop.shape[0])
        thumb = cv2.resize(crop, (int(crop.shape[1] * scale),
                                  int(crop.shape[0] * scale)))
        cell[32:32 + thumb.shape[0], 8:8 + thumb.shape[1]] = thumb
        label = f"{short}  {crop.shape[1]}x{crop.shape[0]}  {angle:.0f}deg"
    cv2.putText(cell, label, (8, 22), cv2.FONT_HERSHEY_SIMPLEX,
                0.55, (255, 255, 255), 1, cv2.LINE_AA)

cv2.imwrite(SHEET, sheet)
found = sum(1 for _, c, _, _ in results if c is not None)
print(f"\n{found}/{len(results)} images produced a crop")
print(f"crops:        {OUT_DIR}")
print(f"contact sheet:{SHEET}")

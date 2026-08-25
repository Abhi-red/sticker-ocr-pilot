"""Throwaway: measure HSV stats inside the CURRENT detector's winning rect
for the 9 images it already handles correctly. Gives ground truth for what a
real sticker looks like, so a new gate can be widened without regressing them."""
import os
import sys

import cv2
import numpy as np

# This script lives in scripts/, but imports preprocess.py from the repo
# root -- add the root to sys.path so `import preprocess` resolves the same
# way it did when this file lived there directly.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import preprocess as P

RAW = os.path.join(os.environ["TEMP"], "sticker_raw")
GOOD = ["WA0023", "WA0025", "WA0026", "WA0028", "WA0030",
        "WA0051", "WA0052", "WA0055", "WA0060"]
FAIL = ["WA0024", "WA0027", "WA0029", "WA0057", "WA0059", "WA0061", "WA0062"]


def stats_for(name):
    img = cv2.imread(os.path.join(RAW, name))
    h, w = img.shape[:2]
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 60, 150)
    anchors = P.find_anchors(hsv, edges, h * w)
    passing = [a for a in anchors if a["pass"]]
    if not passing:
        return None
    win = max(passing, key=lambda a: a["area"])
    mask = P._rect_mask(hsv.shape, win["rect"])
    ys, xs = np.where(mask > 0)
    hh, ss, vv = hsv[ys, xs, 0], hsv[ys, xs, 1], hsv[ys, xs, 2]
    return {
        "h_med": np.median(hh), "h_std": np.std(hh),
        "s_med": np.median(ss), "s_p10": np.percentile(ss, 10),
        "v_med": np.median(vv), "v_p10": np.percentile(vv, 10),
        "area_frac": win["area"] / (h * w),
        "dens": P.edge_density_in_rect(edges, win["rect"]),
        "dim": f"{w}x{h}",
    }


print(f"{'image':10s} {'dim':10s} {'H med':>6s} {'H std':>6s} {'S med':>6s} "
      f"{'S p10':>6s} {'V med':>6s} {'V p10':>6s} {'area':>7s} {'dens':>6s}")
for tag, group in (("GOOD", GOOD), ("FAIL", FAIL)):
    print(f"-- {tag} --")
    for short in group:
        name = f"IMG-20260624-{short}.jpg"
        if not os.path.exists(os.path.join(RAW, name)):
            print(f"{short:10s} <missing>")
            continue
        s = stats_for(name)
        if s is None:
            img = cv2.imread(os.path.join(RAW, name))
            print(f"{short:10s} {img.shape[1]}x{img.shape[0]:<5} "
                  f"  NO ANCHOR FOUND by current detector")
            continue
        print(f"{short:10s} {s['dim']:10s} {s['h_med']:6.1f} {s['h_std']:6.1f} "
              f"{s['s_med']:6.1f} {s['s_p10']:6.1f} {s['v_med']:6.1f} "
              f"{s['v_p10']:6.1f} {s['area_frac']:7.4f} {s['dens']:6.3f}")

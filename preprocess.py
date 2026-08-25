"""
Step 3: preprocess raw pallet photos into tight, deskewed crops of the
item-code/quantity sticker, ready for OCR. Reads from s3://<bucket>/raw/,
writes crops to s3://<bucket>/processed/, de-duplicated by a local ledger
(same pattern as drive_poll.py's seen_ids.json).

Setup required before running:
  pip install opencv-python-headless numpy boto3 --break-system-packages
  - AWS CLI already configured (aws configure) -- boto3 reuses those credentials
  - S3_BUCKET environment variable must be set (no default -- see
    env_config.py); AWS_REGION is optional, defaulting to ap-south-1.

Run it with:
    python preprocess.py
Re-running only processes images that are new since the last run, or that
were skipped last time because no sticker could be confidently found.

---------------------------------------------------------------------------
DETECTION APPROACH -- why it looks like this, so it doesn't get simplified
back into something that was already tried and failed:

Each photo shows a full pallet (sacks, pallet wood, straps, dark warehouse
background) with one target yellow sticker (item-code/qty table) somewhere
in frame, plus sometimes a second small unrelated yellow annotation sticker
and/or a white printed cross-check sheet.

Attempt A (global static HSV range + edge-density-gated contours): worked
on the "clean" case but failed on the "hard" case -- a tan JAYPEE PLUS
cardboard box filling most of the frame, with the real sticker taped onto
it. Verified directly by sampling real pixels: cardboard measured
H~15-20/S~73-81/V~146-179, sticker measured H~30-31/S~62-85/V~186-239.
Saturation/value overlap too much to separate with one threshold; any range
loose enough to keep the sticker's shadowed edges also keeps the cardboard,
and since they're physically touching, they merge into ONE contour -- no
amount of area/aspect filtering afterward can split them apart.

Attempt B (find dense-text regions from a Canny edge-density map first,
sample that region's own paper color, then region-grow from it): the idea
was sound but fragile in practice -- the density map's morphological
closing occasionally bridged the sticker's text into unrelated nearby
texture (bag wrinkles above it), producing a malformed, oversized rect
whose "core" sampling region fell mostly on background and poisoned the
reference color.

Current approach keeps what worked from each:
  1. A TIGHT static-HSV anchor, leaning on Hue specifically (the channel
     that actually separates sticker from cardboard per the sampled data
     above -- S/V overlap too much to rely on).
  2. Before extracting contours from that tight mask, ERODE it. On the hard
     case, a strap (same tan/khaki tone as the cardboard) physically
     connects the sticker's tight-mask blob to the cardboard box above it
     into one "dumbbell" shape -- verified directly, and verified that
     shape's convexity/solidity was still ~0.94 (too high to catch by a
     solidity check alone), but the measured neck width (~60-80px in an
     800px-wide photo) is narrower than the sticker itself, so eroding with
     a kernel bigger than that neck severs the two pieces apart. The
     cardboard-side fragment then has ~0 text/ruled-line edge density and
     gets rejected same as any flat surface.
  3. Edge density inside the anchor rect must be high enough (rejects flat
     cardboard/plain surfaces that happen to pass the color gate -- the
     ruled grid + handwritten digits are far denser than anything on a
     plain box panel or printed logo).
  4. A controlled, VERIFIED expansion: loosen the color mask and take the
     connected component under the anchor's centroid, but only keep it if
     it stays hue-uniform (std-dev under a cap) and doesn't grow far past
     the anchor's own area -- a region that leaked into cardboard measures
     higher hue variance and/or balloons in size. If the expansion isn't
     verified, fall back to the tight (eroded) anchor rect plus a fixed
     pixel pad sized to the erosion radius, rather than trusting an
     unverified grow.
  5. Largest surviving candidate wins (matches the brief: the real sticker
     is normally the largest qualifying yellow region in frame).

Validated by rendering and visually inspecting crops (not just trusting
bounding-box numbers) against target_crop_example.jpg on both the clean
case (IMG-20260624-WA0023.jpg) and the hard cardboard case
(IMG-20260624-WA0052.jpg), plus a spot-check across the rest of the sample
set.
---------------------------------------------------------------------------
"""

import io
import json
import os

import boto3
import cv2
import numpy as np

import env_config
import s3_ledger

S3_BUCKET = env_config.require_env("S3_BUCKET")
RAW_PREFIX = "raw/"
PROCESSED_PREFIX = "processed/"
AWS_REGION = env_config.get_env("AWS_REGION", "ap-south-1")
SEEN_FILE = "processed_seen.json"  # legacy local ledger filename; kept only
                                    # as a migrated-from reference, no longer
                                    # read/written
LEDGER_KEY = "state/processed_seen.json"  # de-dup ledger now lives in S3
                                           # (see s3_ledger.py) so it
                                           # survives across runs/environments

# ---- detection tunables ----
# Hue remains the primary discriminator, and the measured gap is wide.
# Sampled directly off these photos:
#     sticker paper      H 24-36
#     tan cardboard      H  4-20
#     pallet wood        H ~79
#     white cross-sheet  H ~107
# so the hue band alone already rejects every competing surface in frame.
TIGHT_H_LO, TIGHT_H_HI = 22, 42

# Saturation is now ONLY a floor for "is hue meaningful here at all", not a
# discriminator -- this is the fix for the WA0027/WA0061 class of failure.
# Measured S inside the 9 stickers this detector already handled: median
# 66-112, p10 55-81, which is where the old S>=55 floor came from. But the
# stickers it MISSED measure S=18 (WA0061) and S=42 (WA0027): pale cream
# tickets under warm light that are LESS saturated than the tan cardboard
# beside them (S 71-92). A saturation floor therefore excluded the target
# while admitting the distractor -- exactly backwards. Hue uniformity
# (MAX_ANCHOR_HUE_STD, checked per candidate) now does the discriminating
# job that saturation was wrongly asked to do.
TIGHT_S_LO = 15
TIGHT_V_LO = 100    # paper is bright: measured V median 160-228 on real
                    # stickers vs 101-106 for the cardboard in WA0061

# Loose mask used only for verified expansion off a tight anchor.
LOOSE_H_LO, LOOSE_H_HI = 15, 45
LOOSE_S_LO = 12
LOOSE_V_LO = 70

MIN_AREA_FRAC = 0.003
MAX_AREA_FRAC = 0.5
ASPECT_LO, ASPECT_HI = 0.15, 6.0
MIN_EDGE_DENSITY = 0.05        # fraction of pixels inside anchor rect that are Canny edges
MIN_SOLIDITY = 0.55            # kept loose -- real tickets often have a solid black printed
                                # header banner that dents the yellow mask's convex hull on its
                                # own (verified: ~0.46-0.49 on otherwise-correct full-frame
                                # stickers with a "PRE-COUNT TICKET" title bar)
SEVER_FRAC = 0.35               # see sever_necks() -- replaces the old fixed ERODE_KSIZE
MAX_ANCHOR_HUE_STD = 15.0       # measured 0.7-10.4 across the 9 known-good stickers;
                                # the cardboard blob in WA0061 measures ~49
MAX_HUE_STD = 15.0              # grown region kept only if hue std-dev stays under this
MAX_EXPAND_RATIO = 6            # grown area / anchor area sanity cap regardless of hue std
PAD_RATIO = 0.10                # final safety pad, fraction of rect w/h per side
OUT_WIDTH = 800


def load_seen():
    # A missing S3 object (first run before migration, or a brand-new
    # ledger) is treated as an empty ledger, not an error -- see
    # s3_ledger.load_ledger.
    return s3_ledger.load_ledger(S3_BUCKET, LEDGER_KEY, AWS_REGION)


def save_seen(seen_keys):
    # Full overwrite, matching the previous local json.dump behavior.
    s3_ledger.save_ledger(S3_BUCKET, LEDGER_KEY, seen_keys, AWS_REGION)


def list_raw_images(s3_client):
    resp = s3_client.list_objects_v2(Bucket=S3_BUCKET, Prefix=RAW_PREFIX)
    return [obj["Key"] for obj in resp.get("Contents", []) if not obj["Key"].endswith("/")]


def download_image(s3_client, key):
    buffer = io.BytesIO()
    s3_client.download_fileobj(S3_BUCKET, key, buffer)
    buffer.seek(0)
    data = np.frombuffer(buffer.read(), dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def upload_processed(s3_client, image, key):
    ok, encoded = cv2.imencode(".jpg", image)
    filename = os.path.basename(key)
    dest_key = f"{PROCESSED_PREFIX}{filename}"
    s3_client.upload_fileobj(io.BytesIO(encoded.tobytes()), S3_BUCKET, dest_key)
    return dest_key


def _rect_mask(shape, rect):
    h_img, w_img = shape[:2]
    box = cv2.boxPoints(rect)
    box_int = np.round(box).astype(np.int32)
    mask = np.zeros((h_img, w_img), dtype=np.uint8)
    cv2.fillConvexPoly(mask, box_int, 255)
    return mask


def edge_density_in_rect(edges, rect):
    mask = _rect_mask(edges.shape, rect)
    rect_pixels = cv2.countNonZero(mask)
    if rect_pixels == 0:
        return 0.0
    edge_pixels = cv2.countNonZero(cv2.bitwise_and(edges, edges, mask=mask))
    return edge_pixels / rect_pixels


def sever_necks(mask):
    """Split same-coloured surfaces joined by a thin bridge, WITHOUT
    destroying small blobs. Returns a list of candidate binary masks.

    Replaces the old fixed 51px erosion, which was an absolute pixel count
    tuned at one image scale. On WA0027 the sticker is only ~235px across in
    a 1280px-wide frame, and eroding by 51px erased it outright -- measured
    0.0045 area-frac before the erosion, zero contours after (and still zero
    at kernel 41, 31, and 21). Scaling the kernel to the image doesn't fix
    that either: what matters is the blob's own size, not the photo's.

    A distance transform is scale-free. Within each connected component the
    neck has small distance-to-edge values and the body has large ones, so
    keeping only pixels above a fraction of that component's OWN maximum
    distance severs the neck whatever its absolute width. Each surviving
    core is then dilated back inside its parent component, restoring the
    blob's true extent -- so the crop rect is no longer shrunken and the
    old `extra_px` erosion-compensation pad is unnecessary.
    """
    n_labels, labels = cv2.connectedComponents(mask, connectivity=8)
    candidates = []
    for i in range(1, n_labels):
        comp = (labels == i).astype(np.uint8) * 255
        dist = cv2.distanceTransform(comp, cv2.DIST_L2, 5)
        peak = float(dist.max())
        if peak <= 0:
            continue
        core = (dist >= SEVER_FRAC * peak).astype(np.uint8) * 255
        n_cores, core_labels = cv2.connectedComponents(core, connectivity=8)
        radius = max(1, int(round(SEVER_FRAC * peak)))
        grow_kernel = cv2.getStructuringElement(
            cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
        for j in range(1, n_cores):
            seed = (core_labels == j).astype(np.uint8) * 255
            grown = cv2.bitwise_and(cv2.dilate(seed, grow_kernel), comp)
            if cv2.countNonZero(grown) > 0:
                candidates.append(grown)
    return candidates


def find_anchors(hsv, edges, img_area):
    mask = cv2.inRange(hsv, (TIGHT_H_LO, TIGHT_S_LO, TIGHT_V_LO), (TIGHT_H_HI, 255, 255))
    kernel = np.ones((7, 7), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    anchors = []
    for comp in sever_necks(mask):
        contours, _ = cv2.findContours(comp, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not contours:
            continue
        c = max(contours, key=cv2.contourArea)
        area = cv2.contourArea(c)
        area_frac = area / img_area
        if area_frac < MIN_AREA_FRAC or area_frac > MAX_AREA_FRAC:
            continue
        rect = cv2.minAreaRect(c)
        (rw, rh) = rect[1]
        if rw == 0 or rh == 0:
            continue
        aspect = max(rw, rh) / min(rw, rh)
        if aspect < ASPECT_LO or aspect > ASPECT_HI:
            continue
        density = edge_density_in_rect(edges, rect)
        hull_area = cv2.contourArea(cv2.convexHull(c))
        solidity = area / hull_area if hull_area > 0 else 0

        # Hue uniformity replaces the old saturation floor as the
        # "is this really one sheet of paper" test. Real paper is
        # near-monochrome in hue even when pale; a blob that has leaked
        # across onto cardboard/strap/shadow measures far higher variance.
        ys, xs = np.where(comp > 0)
        hue_std = float(np.std(hsv[ys, xs, 0])) if len(ys) else 255.0

        passed = (density >= MIN_EDGE_DENSITY
                  and solidity >= MIN_SOLIDITY
                  and hue_std <= MAX_ANCHOR_HUE_STD)
        anchors.append({"rect": rect, "area": area, "pass": passed,
                        "density": density, "solidity": solidity,
                        "hue_std": hue_std})
    return anchors


def expand_anchor(hsv, anchor_rect, anchor_area):
    """Grow the loose mask's connected component under the anchor's
    centroid, but only accept the growth if it stays hue-uniform (still
    just paper, not leaked onto a differently-colored surface)."""
    loose_mask = cv2.inRange(hsv, (LOOSE_H_LO, LOOSE_S_LO, LOOSE_V_LO), (LOOSE_H_HI, 255, 255))
    kernel = np.ones((7, 7), np.uint8)
    loose_mask = cv2.morphologyEx(loose_mask, cv2.MORPH_CLOSE, kernel)

    _, labels, _, _ = cv2.connectedComponentsWithStats(loose_mask, connectivity=8)
    cx, cy = anchor_rect[0]
    label = labels[int(cy), int(cx)]
    if label == 0:
        return None

    component = (labels == label).astype(np.uint8) * 255
    grown_area = cv2.countNonZero(component)
    if grown_area / anchor_area > MAX_EXPAND_RATIO:
        return None

    ys, xs = np.where(component > 0)
    if np.std(hsv[ys, xs, 0]) > MAX_HUE_STD:
        return None

    gcontours, _ = cv2.findContours(component, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    gcontour = max(gcontours, key=cv2.contourArea)
    hull_area = cv2.contourArea(cv2.convexHull(gcontour))
    solidity = cv2.contourArea(gcontour) / hull_area if hull_area > 0 else 0
    if solidity < MIN_SOLIDITY:
        return None
    return cv2.minAreaRect(gcontour)


def crop_from_rect(image, rect, pad_ratio, extra_px=0):
    h_img, w_img = image.shape[:2]
    (cx, cy), (rw, rh), angle = rect

    # cv2.minAreaRect's angle is relative to whichever side it calls
    # "width". For our portrait tables (rh > rw) that's the SHORT edge, so
    # raw angle describes the short edge's tilt (~90-true_skew) rather than
    # the tilt of the reading axis. Verified against a known ~12 degree
    # skew photo -- without this the crop comes out with sideways text.
    if rw > rh:
        angle = angle + 90
        rw, rh = rh, rw

    M = cv2.getRotationMatrix2D((cx, cy), angle, 1.0)
    rotated = cv2.warpAffine(image, M, (w_img, h_img))

    pad_w = rw * pad_ratio + extra_px
    pad_h = rh * pad_ratio + extra_px
    x1 = max(0, int(cx - rw / 2 - pad_w))
    x2 = min(w_img, int(cx + rw / 2 + pad_w))
    y1 = max(0, int(cy - rh / 2 - pad_h))
    y2 = min(h_img, int(cy + rh / 2 + pad_h))
    crop = rotated[y1:y2, x1:x2]
    return crop, angle


def detect_sticker(image):
    """Returns (cropped_image, angle_degrees) or (None, None) if no sticker
    could be confidently located."""
    h_img, w_img = image.shape[:2]
    img_area = h_img * w_img
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    edges = cv2.Canny(gray, 60, 150)

    anchors = find_anchors(hsv, edges, img_area)
    passing = [a for a in anchors if a["pass"]]
    if not passing:
        return None, None

    winner = max(passing, key=lambda a: a["area"])
    expanded_rect = expand_anchor(hsv, winner["rect"], winner["area"])
    # sever_necks() already dilates each core back to its parent component's
    # extent, so the anchor rect is full-size and needs no erosion-radius
    # compensation -- unlike the old eroded-contour path.
    rect = expanded_rect if expanded_rect is not None else winner["rect"]

    crop, angle = crop_from_rect(image, rect, PAD_RATIO)
    if crop.size == 0:
        return None, None

    scale = OUT_WIDTH / crop.shape[1]
    final = cv2.resize(crop, (OUT_WIDTH, int(crop.shape[0] * scale)))
    return final, angle


def process_once():
    s3_client = boto3.client("s3", region_name=AWS_REGION)

    seen_keys = load_seen()
    raw_keys = list_raw_images(s3_client)
    new_keys = [k for k in raw_keys if k not in seen_keys]

    print(f"Total images in raw/: {len(raw_keys)}")
    print(f"New (unprocessed) images this run: {len(new_keys)}")

    processed_keys = set()
    for key in new_keys:
        print(f"  {key} ...")
        image = download_image(s3_client, key)
        if image is None:
            print("    -> FAILED TO DECODE, skipping (will retry next run)")
            continue

        cropped, angle = detect_sticker(image)
        if cropped is None:
            print("    -> no sticker confidently found, skipping (will retry next run)")
            continue

        dest_key = upload_processed(s3_client, cropped, key)
        print(f"    -> detected skew {angle:.1f} deg, cropped to "
              f"{cropped.shape[1]}x{cropped.shape[0]}, uploaded to s3://{S3_BUCKET}/{dest_key}")
        processed_keys.add(key)

    seen_keys.update(processed_keys)
    save_seen(seen_keys)

    return processed_keys


if __name__ == "__main__":
    process_once()

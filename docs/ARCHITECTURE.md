# Architecture

This is the deeper "why" behind the pipeline. The short version lives in
the top-level [`README.md`](../README.md); this document exists so the
reasoning that's already in the code's docstrings has one place a reader
can go without opening five files.

## The three stages

1. **`drive_poll.py`** — polls a Google Drive folder for images not yet in
   the S3 de-dup ledger, downloads each new one, and uploads it to
   `s3://<bucket>/raw/` as an audit copy.
2. **`preprocess.py`** — for each new `raw/` image, locates the sticker in
   the full pallet photo, crops and deskews it, and uploads the result to
   `s3://<bucket>/processed/`. See "The detection problem" below — this is
   the least trivial part of the pipeline.
3. **`claude_sticker_reader.py`** — for each new `processed/` crop, sends it
   to the Claude API, parses the returned item-code/quantity rows, and
   appends them to `results_claude.csv` / `results_claude.xlsx` in S3, each
   row marked `OK` or `FLAGGED`.

`drive_poll_loop.py` runs all three every 10 minutes, forever, in a local
process. `lambda_handler.py` runs the same three stages once per
invocation, for when EventBridge is driving the schedule instead of a local
`sleep()` — the same functions, in the same order, with the same
per-stage `try`/`except` so one stage failing doesn't stop the others, just
implemented so a Lambda's fresh-filesystem-per-invocation doesn't lose
anything.

## Why state lives in S3, not local files

Every stage used to keep its de-dup ledger as a local JSON file
(`seen_ids.json`, `processed_seen.json`, `claude_read_ids.json`), and
`claude_sticker_reader.py` wrote its results straight to a local CSV/XLSX.
That works fine for a script you run by hand on one machine — it breaks the
moment the same code needs to run as a Lambda, because Lambda invocations
get a brand-new, empty filesystem every time (and the working directory
isn't even guaranteed writable). A local ledger file would forget
everything between invocations, and every image would get reprocessed —
and, for the Claude stage, re-billed — forever.

`s3_ledger.py` and `s3_results.py` exist to fix that once, in one place,
rather than three times: each pipeline script's `load_seen()`/`save_seen()`
just calls into `s3_ledger.py`, so a missing S3 object (first run, or a
genuinely new ledger key) is treated as "empty ledger" rather than an
error, and any *other* S3 failure (bad bucket, permissions, network) still
raises instead of being silently swallowed as "nothing seen yet."

The original local JSON/CSV files were migrated into S3 once, via
`scripts/migrate_ledgers_to_s3.py` and `scripts/migrate_results_to_s3.py`
— kept in this repo as a record of how that migration happened, not
because they need to be run again.

## The detection problem (`preprocess.py`)

Each photo shows a full pallet — sacks, pallet wood, straps, a dark
warehouse background — with one target yellow sticker (the item-code/qty
table) somewhere in frame, sometimes alongside a second, smaller unrelated
yellow sticker and/or a white printed cross-check sheet. Finding *the
right* yellow region reliably turned out to need several iterations:

- **A global static HSV range + edge-density-gated contours** worked on
  clean photos but failed on a harder case: a tan cardboard box filling
  most of the frame, with the real sticker taped onto it. Measured
  directly — cardboard sampled at H≈15–20/S≈73–81/V≈146–179, the sticker at
  H≈30–31/S≈62–85/V≈186–239 — saturation and value overlap too much to
  separate with one threshold, and since sticker and cardboard are
  physically touching, a loose-enough range merges them into one contour
  that no amount of area/aspect filtering afterward can split apart.
- **Finding dense-text regions from a Canny edge-density map first, then
  region-growing from that region's own sampled paper color** was sound in
  principle but fragile in practice: the density map's morphological
  closing step occasionally bridged the sticker's text into unrelated
  nearby texture (bag wrinkles above it), producing an oversized rect whose
  "core" sampling region fell mostly on background and poisoned the
  reference color it was supposed to grow from.

The current approach keeps what worked from each attempt:

1. A **tight HSV anchor** that leans on Hue specifically, since Hue is the
   channel that actually separates the sticker paper from cardboard,
   pallet wood, and the white cross-check sheet in the sampled data above —
   saturation and value overlap too much between surfaces to be reliable
   discriminators on their own.
2. Before extracting contours, the tight mask is **eroded via a scale-free
   distance-transform "neck severing"** (`sever_necks()`), not a fixed
   pixel-count erosion. An earlier fixed 51px erosion worked on one image
   and erased a legitimately-small sticker outright on another (measured:
   zero contours survived at kernel sizes 51 down to 21). A distance
   transform is scale-free — within each connected blob, a physical
   "neck" (e.g. a strap connecting the sticker's mask to the cardboard
   behind it) has small distance-to-edge values relative to that blob's own
   maximum, so keeping only pixels above a fraction of the blob's own peak
   distance severs the neck regardless of the photo's absolute scale, then
   dilates each surviving core back out to its parent blob's true extent.
3. **Edge density** inside the anchor rect must clear a floor — real
   stickers have a dense ruled grid and handwritten digits; flat cardboard
   or a printed logo doesn't, even if it passes the color gate.
4. A **verified expansion** loosens the color mask and takes the connected
   component under the anchor's centroid, but only accepts it if it stays
   hue-uniform (a region that's leaked onto cardboard/strap/shadow measures
   noticeably higher hue variance) and doesn't balloon far past the
   anchor's own area. If the expansion isn't verified, the crop falls back
   to the tight anchor rect plus a fixed pad instead of trusting an
   unverified grow.
5. The **largest surviving candidate wins** — matching the assumption that
   the real sticker is normally the largest qualifying yellow region in
   frame.

This was validated by rendering and visually inspecting crops (not just
trusting bounding-box numbers) against both the clean and hard cases, plus
a spot-check across the rest of the sample set — see `scripts/_measure.py`
(dumps HSV stats for known-good/known-bad images) and
`scripts/_validate_crops.py` (runs the detector over every sample image
locally and writes a labeled contact sheet). Both are manual, eyeballed
tools, not an automated regression suite — see "Known limitations" below.

## Why Claude reads the sticker instead of Textract

Amazon Textract was the originally intended OCR engine for reading the
sticker's handwritten table, but it's currently blocked on the AWS account
in use — every call raises `SubscriptionRequiredException`, which persists
even after the "Upgrade to Paid Plan" flow, and is an open AWS Support case
rather than a code problem. `claude_sticker_reader.py` reads the same
`processed/` crops directly with the Claude API (`api.anthropic.com`, not
Amazon Bedrock — deliberately independent of the blocked AWS service) as a
parallel, swappable Tier 1, meant to be swapped back once Textract is
unblocked.

**Its confidence signal is meaningfully weaker than a Textract-based
reader's would be, and that's worth understanding before trusting an `OK`
row.** A Textract-based reader can gate `OK` vs `FLAGGED` on three
*independent* checks — Textract's own glyph confidence, an independent
color check (is this digit actually sitting on the sticker's yellow
paper?), and a structural check (does the row-grouping produce a clean
1-item-code : 1-quantity pairing?) — so a confidently-wrong OCR read still
gets caught if it fails the color or structure check. This script has
exactly one signal: the same Claude call that reads the digits also
self-reports how confident it is in what it just read. There's no second,
independent read and no geometric cross-check — if the model is
confidently wrong, nothing here catches it, because the evidence for "this
row is correct" and the evidence for "trust me, it's correct" come from the
same inference call. The prompt is written to push against this as much as
prompting can (explicitly telling the model not to guess an uncertain digit
and to reserve "high" for genuine certainty, not just plausibility), but
that's still the model grading its own homework. Treat `OK` rows here as
*provisionally* trusted, not Textract-grade verified — and prioritize
getting Textract unblocked over further tuning this prompt.

## Known limitations

- **Failed detections retry forever, with no way to tell "transient" from
  "permanent" apart.** If `preprocess.py` can't confidently locate a
  sticker in a photo, it's skipped and retried on the next run — correct
  for a transient issue, but if the photo is *structurally* undetectable
  (bad lighting, sticker out of frame), that "retry" never stops: every
  future cycle re-lists it, re-downloads it, and fails again. There's no
  ledger state for "confirmed-bad, stop retrying," only the same
  seen/not-seen bit used for "not processed yet."
- **`drive_poll.py` and `preprocess.py` only save their ledger once, at the
  end of a whole run** — not incrementally per-image, unlike
  `claude_sticker_reader.py` (which saves after every image specifically so
  a mid-run crash doesn't lose already-paid-for work). A crash partway
  through either of the first two stages means already-uploaded files get
  redone next run. Not incorrect (S3 writes are idempotent overwrites),
  but inconsistent with the durability the third stage was deliberately
  given.
- **IAM policy isn't captured anywhere in this repo.** `aws_secrets.py`
  documents the *requirement* (`secretsmanager:GetSecretValue`, scoped to
  the two credential secrets' ARNs) but the actual policy is applied
  out-of-band. There's no version-controlled record of whether it's scoped
  as tightly as documented, or whether it's drifted since.
- **No automated regression test for the detector.** `preprocess.py`'s
  thresholds were tuned against a specific, small set of sample photos
  (documented in its own module docstring). `scripts/_measure.py` and
  `scripts/_validate_crops.py` are real tools that were actually used to do
  that tuning, but they're manual — you run them and look at the output —
  not something that fails a build if a threshold change regresses a
  previously-working image.
- **Some configuration is still duplicated.** The bucket name and Drive
  folder ID now come from environment variables via `env_config.py`
  (`S3_BUCKET`, `DRIVE_FOLDER_ID`, `AWS_REGION`), read once per process
  rather than hardcoded — this also keeps them out of the public repo.
  Other constants — the Claude model name, the two Secrets Manager secret
  names, the `raw/`/`processed/`/`results/`/`state/` S3 key prefixes — are
  still redeclared as module-level constants per file rather than
  centralized. Lower-risk than the bucket/folder ID (none of these reveal
  account structure, and getting one wrong just breaks a run rather than
  pointing at the wrong client's data), but still worth consolidating
  before this grows past a pilot.

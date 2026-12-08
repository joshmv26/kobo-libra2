# Photo Dedupe (macOS)

Finds duplicate and near-duplicate photos in a folder or on a whole drive. In each
set of duplicates it **keeps the copy with the highest resolution** and moves the
others into a `_Duplicates` folder. Nothing is deleted: once you've checked that
folder, you delete it yourself.

## What counts as a duplicate
- **Exact copies**: byte-for-byte identical files, in any folder.
- **Same picture, different file**: resized, re-saved, recompressed, or converted
  (JPEG ↔ PNG ↔ HEIC). These are matched by a "visual fingerprint" (perceptual hash).
- **Not matched**: crops and rotated copies, or edits that change the picture a lot.
- Camera RAW files (.CR2, .NEF, .ARW, .DNG…) only match exact copies.

Which copy is kept: the highest resolution wins. On a tie, the larger file
(better quality) wins, then the oldest one.

## One-time setup
Open **Terminal** and run:

    python3 -m pip install --user -r ~/Downloads/photo-dedupe/requirements.txt

(If macOS offers to install "command line developer tools", accept; that gives you python3.)

## Easiest way
Double-click **`Find Duplicate Photos.command`**, drag your drive or folder into the
window, and press Return. It shows a report in your browser, then asks whether to
move the duplicates.
(If macOS blocks it the first time, right-click it → Open.)

## From Terminal

    cd ~/Downloads/photo-dedupe

    # 1. Dry run: just makes a report (saved to your Desktop and opened in the browser)
    python3 dedupe_photos.py "/Volumes/MyDrive"

    # 2. Move the duplicates out
    python3 dedupe_photos.py "/Volumes/MyDrive" --move-to "/Volumes/MyDrive/_Duplicates"

    # Changed your mind? Put everything back:
    python3 dedupe_photos.py --undo "/Volumes/MyDrive/_Duplicates/moves.csv"

Scan **several drives together** to find copies spread across them:

    python3 dedupe_photos.py "/Volumes/Drive1" "/Volumes/Drive2" --move-to "/Volumes/Drive1/_Duplicates"

### Options
| Option | Meaning |
|---|---|
| `--threshold N` | How similar counts as a duplicate. 0 = identical, **6 = default**, 10 = loose (may also catch near-identical burst shots) |
| `--exact-only` | Only byte-identical files |
| `--report-dir DIR` | Where to save the report (default: Desktop) |
| `--no-cache` | Re-analyze everything (normally re-runs are fast because results are cached in `~/.photo_dedupe_cache.sqlite`) |

## Notes
- **Apple Photos / Lightroom libraries are skipped on purpose.** Moving files inside a
  `.photoslibrary` would corrupt it. Use Photos' own *Duplicates* album for those.
- Hidden files and macOS `._` files are ignored.
- Put `_Duplicates` on the **same drive** you're scanning so moves are instant.
  Moving to another drive means copying the files.
- Rough speed: tens of photos per second (JPEGs are fastest, HEIC/PNG/TIFF slower, USB
  hard drives slower still). 100,000 photos may take 30 to 90 minutes the first time, and
  re-runs are much faster thanks to the cache.

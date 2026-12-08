# Photo Dedupe (macOS)

## The app: browse, cull, edit, find duplicates

Double-click **`Open Photos App.command`**. It opens in your web browser (it runs
only on your Mac; nothing goes online). Keep the Terminal window open while you use
it, and close it to quit. Press **?** in the app for every keyboard shortcut.

**Browsing**
- Sidebar with your drives, Pictures, Desktop, recent folders and sub-folders;
  **Open folder…** shows the normal Mac folder picker.
- **Size** slider for big thumbnails; search by name; sort by name, date, size or rating;
  **Sub-folders** shows every photo under a folder at once.
- Select like Finder: click, **⇧-click** for a range, **⌘-click** to add, **⌘A** for all,
  arrow keys to move. **Space** opens the selected photo (like Quick Look).

**Culling (picking the keepers fast)**
- Press **1–5** to give stars, **X** to reject, **0** to clear. This works on one photo or a whole selection.
  In the viewer, hold **⇧** (e.g. ⇧3) to rate and jump straight to the next photo.
- Filter by rating ("★★★ and up", "Rejected ✕", "Hide rejected", …).
- **Compare**: select 2–6 photos and press **C** to see them side by side, with linked
  zoom so you can check sharpness. **Keep chosen, reject others** marks the winner.
- When you're done: filter **Rejected ✕**, press **⌘A**, then **⌫** to send them to the Trash.

**Viewer**
- Opens instantly (the thumbnail shows first, then the sharp version). **← →** to flip,
  filmstrip at the bottom, swipe sideways on the trackpad.
- Zoom: pinch, **⌘+scroll**, **+ / −**, or double-click / **Z** for 100%. Drag to move
  around. The full-resolution photo loads automatically when you zoom in.
- **I** opens the info panel: date taken, camera, lens, exposure, map location, and
  rename-in-place. Also **F** for full screen, **S** for slideshow, **⌫** for Trash.

**Editing** (one photo, or many at once from the selection bar)
- **Rotate** (R / L) and **flip** (H). **Crop** (C) with Free / Square / 4:3 / 3:2 / 16:9,
  or **Save as copy**. **↶ Undo / ⌘Z** always restores the previous version, because
  originals are copied to `~/.photo_viewer_backups` first (empty it whenever you like).
- **Batch rename** (N) with a live preview, e.g. `Madrid {date} {n}` gives
  `Madrid 2026-07-01 01.jpg`, … Tokens: `{n}` number, `{date}` date taken, `{name}` old name.
- **Resize / Convert**: e.g. longest side 2048 px, to JPEG/HEIC/PNG, chosen quality.
  The results go into a sub-folder ("Resized"), and originals are untouched.
- **Move to… / Copy to…** another folder, **Open in Preview** for anything more advanced,
  and **Move to Trash**, which uses the real Mac Trash so *Put Back* works.
- Ratings are stored in `~/.photo_dedupe_app.sqlite` and follow photos you
  rename or move inside the app.

**Find duplicates**: scans the current folder and everything in it. Each group shows
green = keep (highest resolution) and red = move. You can **Compare side by side**,
**Keep this one instead**, or untick a group. **Move** puts the extras in `_Duplicates`,
with **Undo move**.

Edits re-save the photo at high quality (JPEG quality 95) and keep the camera info. Camera RAW
files can be viewed and rated but not edited. The first time you use Trash, macOS may ask
to let Terminal control Finder: click OK.

---

## The command-line duplicate finder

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

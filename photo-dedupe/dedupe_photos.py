#!/usr/bin/env python3
"""
dedupe_photos.py - find duplicate and near-duplicate photos, keep the
highest-resolution copy, and move the rest out of the way.

Default is a DRY RUN: nothing is touched, you just get a report.

    python3 dedupe_photos.py "/Volumes/MyDrive/Photos"                 # report only
    python3 dedupe_photos.py "/Volumes/MyDrive/Photos" --move-to "/Volumes/MyDrive/_Duplicates"
    python3 dedupe_photos.py --undo "/Volumes/MyDrive/_Duplicates/moves.csv"

Files are never deleted. Duplicates are moved to a folder you choose
(keeping their original sub-folder layout) so you can review and then
delete that folder yourself, or put everything back with --undo.
"""

import argparse
import csv
import hashlib
import html
import io
import os
import shutil
import sqlite3
import sys
import time
import urllib.parse
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    from PIL import Image, ImageOps, ImageEnhance
except ImportError:
    sys.exit("Missing libraries. Run:  python3 -m pip install -r requirements.txt")

try:  # iPhone HEIC/HEIF support
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIC_OK = True
except ImportError:
    HEIC_OK = False

Image.MAX_IMAGE_PIXELS = None  # allow very large panoramas

# Images we can decode and compare visually.
VISUAL_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".bmp", ".gif",
              ".webp", ".heic", ".heif"}
# Camera RAW files: compared only for exact (byte-identical) copies.
RAW_EXT = {".cr2", ".cr3", ".nef", ".arw", ".dng", ".raf", ".orf", ".rw2",
           ".pef", ".srw"}

# Never go inside these (Photos/Lightroom libraries manage their own files).
SKIP_DIR_SUFFIXES = (".photoslibrary", ".aplibrary", ".lrdata", ".lrcat-data",
                     ".migratedphotolibrary", ".photolibrary")

CACHE_PATH = Path.home() / ".photo_dedupe_cache.sqlite"

# --------------------------------------------------------------------------
# Visual fingerprints (same method as the "imagehash" library, but with no
# extra dependencies so it also runs on Android/Termux and Chromebooks).
# --------------------------------------------------------------------------

_RESAMPLE = getattr(Image, "Resampling", Image).LANCZOS
_DCT = None


def _bits_to_hex(bits):
    v = 0
    for b in bits:
        v = (v << 1) | (1 if b else 0)
    return f"{v:0{len(bits) // 4}x}"


def phash(img):
    """Perceptual hash: low frequencies of a 32x32 DCT, 64 bits."""
    global _DCT
    import math
    n = 32
    g = img.convert("L").resize((n, n), _RESAMPLE)
    px = g.tobytes()  # one byte per pixel (grayscale)
    rows = [px[i * n:(i + 1) * n] for i in range(n)]
    if _DCT is None:
        _DCT = [[math.cos(math.pi * (2 * x + 1) * k / (2 * n)) for x in range(n)] for k in range(8)]
    # 2-D DCT-II, only the 8x8 lowest frequencies are needed
    tmp = [[sum(c[x] * row[x] for x in range(n)) for c in _DCT] for row in rows]   # n x 8
    low = [[sum(_DCT[u][y] * tmp[y][v] for y in range(n)) for v in range(8)] for u in range(8)]
    flat = [x for r in low for x in r]
    med = sorted(flat)[32] / 2 + sorted(flat)[31] / 2
    return _bits_to_hex([x > med for x in flat])


def dhash(img):
    """Difference hash: is each pixel brighter than its right neighbour? 64 bits."""
    g = img.convert("L").resize((9, 8), _RESAMPLE)
    px = g.tobytes()  # one byte per pixel (grayscale)
    return _bits_to_hex([px[r * 9 + c + 1] > px[r * 9 + c] for r in range(8) for c in range(8)])


# --------------------------------------------------------------------------
# Scanning
# --------------------------------------------------------------------------

def find_images(roots, exclude):
    exclude = [Path(e).resolve() for e in exclude]
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dp = Path(dirpath)
            keep = []
            for d in dirnames:
                full = (dp / d).resolve()
                if d.startswith(".") or d.lower().endswith(SKIP_DIR_SUFFIXES) or d == "Photos Trash":
                    continue
                if any(full == e or e in full.parents for e in exclude):
                    continue
                keep.append(d)
            dirnames[:] = keep
            for f in filenames:
                if f.startswith("."):          # also skips macOS "._" files
                    continue
                ext = os.path.splitext(f)[1].lower()
                if ext in VISUAL_EXT or ext in RAW_EXT:
                    p = dp / f
                    if not p.is_symlink():
                        yield p


def analyze(path_str):
    """Runs in a worker process. Returns a dict describing one file."""
    p = Path(path_str)
    st = p.stat()
    info = {"path": path_str, "size": st.st_size, "mtime": st.st_mtime,
            "sha": None, "phash": None, "dhash": None, "w": 0, "h": 0,
            "error": None}
    try:
        data = p.read_bytes()
        info["sha"] = hashlib.sha256(data).hexdigest()
        if p.suffix.lower() in RAW_EXT:
            return info
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)  # treat rotated-by-EXIF as same
            info["w"], info["h"] = img.size
            try:
                img.draft("RGB", (512, 512))    # fast JPEG decode at low res
            except Exception:
                pass
            img = img.convert("RGB")
            img.thumbnail((512, 512))
            info["phash"] = phash(img)
            info["dhash"] = dhash(img)
    except Exception as e:  # unreadable/corrupt: still allow exact matching
        info["error"] = f"{type(e).__name__}: {e}"
    return info


class Cache:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.execute("""CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, size INT, mtime REAL, sha TEXT,
            phash TEXT, dhash TEXT, w INT, h INT, error TEXT)""")

    def get(self, path, size, mtime):
        r = self.db.execute("SELECT sha,phash,dhash,w,h,error FROM files "
                            "WHERE path=? AND size=? AND mtime=?",
                            (path, size, mtime)).fetchone()
        if not r:
            return None
        return {"path": path, "size": size, "mtime": mtime, "sha": r[0],
                "phash": r[1], "dhash": r[2], "w": r[3], "h": r[4],
                "error": r[5]}

    def put(self, i):
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?,?)",
                        (i["path"], i["size"], i["mtime"], i["sha"], i["phash"],
                         i["dhash"], i["w"], i["h"], i["error"]))

    def commit(self):
        self.db.commit()


def scan(roots, exclude, workers, use_cache, progress=None):
    """progress(done, total) is called as files are analyzed (used by the app)."""
    print("Finding image files...")
    if progress:
        progress(0, 0)
    paths = [str(p) for p in find_images(roots, exclude)]
    print(f"  found {len(paths):,} files")

    cache = Cache(CACHE_PATH) if use_cache else None
    results, todo = [], []
    for p in paths:
        try:
            st = os.stat(p)
        except OSError:
            continue
        hit = cache.get(p, st.st_size, st.st_mtime) if cache else None
        (results.append(hit) if hit else todo.append(p))
    if cache and results:
        print(f"  {len(results):,} already analyzed (cached)")

    if todo:
        print(f"Analyzing {len(todo):,} files with {workers} workers...")
        t0 = time.time()
        try:
            pool = ProcessPoolExecutor(max_workers=workers)
        except (ImportError, OSError, NotImplementedError):
            pool = ThreadPoolExecutor(max_workers=workers)   # Android/Termux has no process pools
        with pool as ex:
            futs = [ex.submit(analyze, p) for p in todo]
            for n, f in enumerate(as_completed(futs), 1):
                try:
                    info = f.result()
                except Exception as e:
                    print(f"  ! skipped a file: {e}")
                    continue
                results.append(info)
                if progress:
                    progress(n, len(todo))
                if cache:
                    cache.put(info)
                if n % 200 == 0 or n == len(todo):
                    rate = n / max(time.time() - t0, 0.001)
                    left = (len(todo) - n) / rate
                    print(f"  {n:,}/{len(todo):,}  ({rate:.0f}/s, ~{left/60:.1f} min left)",
                          end="\r", flush=True)
                    if cache and n % 2000 == 0:
                        cache.commit()
        print()
    if cache:
        cache.commit()
    return results


# --------------------------------------------------------------------------
# Grouping
# --------------------------------------------------------------------------

def hamming(a, b):
    return bin(a ^ b).count("1")


class BKTree:
    """Fast lookup of all hashes within a Hamming distance."""
    def __init__(self):
        self.root = None

    def add(self, h, idx):
        if self.root is None:
            self.root = [h, [idx], {}]
            return
        node = self.root
        while True:
            d = hamming(h, node[0])
            if d == 0:
                node[1].append(idx)
                return
            if d in node[2]:
                node = node[2][d]
            else:
                node[2][d] = [h, [idx], {}]
                return

    def query(self, h, radius):
        out, stack = [], [self.root] if self.root else []
        while stack:
            node = stack.pop()
            d = hamming(h, node[0])
            if d <= radius:
                out.extend(node[1])
            for k, child in node[2].items():
                if d - radius <= k <= d + radius:
                    stack.append(child)
        return out


def quality_key(i):
    """Higher is better: resolution, then file size, then oldest, then shortest path."""
    return (i["w"] * i["h"], i["size"], -i["mtime"], -len(i["path"]))


def group(items, threshold, exact_only):
    """
    Returns a list of groups: (keeper, [(dup, reason), ...]).
    Every duplicate is checked directly against its keeper (no chaining),
    so A~B and B~C never drags in an unrelated C.
    """
    items = sorted(items, key=quality_key, reverse=True)
    assigned = [False] * len(items)
    by_sha = {}
    for idx, it in enumerate(items):
        if it["sha"]:
            by_sha.setdefault(it["sha"], []).append(idx)

    tree = BKTree()
    ph = [None] * len(items)
    dh = [None] * len(items)
    if not exact_only:
        for idx, it in enumerate(items):
            if it["phash"] and it["dhash"]:
                ph[idx] = int(it["phash"], 16)
                dh[idx] = int(it["dhash"], 16)
                tree.add(ph[idx], idx)

    groups = []
    for k, keeper in enumerate(items):  # best quality first
        if assigned[k]:
            continue
        assigned[k] = True
        dups = []
        for j in by_sha.get(keeper["sha"], []):
            if not assigned[j]:
                assigned[j] = True
                dups.append((items[j], "exact copy"))
        if ph[k] is not None:
            for j in tree.query(ph[k], threshold):
                if assigned[j]:
                    continue
                if hamming(dh[k], dh[j]) > threshold + 4:  # second opinion
                    continue
                # Guard against very different aspect ratios (e.g. a crop).
                ka = keeper["w"] / max(keeper["h"], 1)
                ja = items[j]["w"] / max(items[j]["h"], 1)
                if abs(ka - ja) / max(ka, ja) > 0.05:
                    continue
                assigned[j] = True
                dist = hamming(ph[k], ph[j])
                dups.append((items[j], f"looks the same (difference {dist})"))
        if dups:
            groups.append((keeper, dups))
    return groups


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def file_url(p):
    return "file://" + urllib.parse.quote(str(Path(p).resolve()))


def write_reports(groups, out_dir, errors):
    out_dir.mkdir(parents=True, exist_ok=True)
    csv_path = out_dir / "duplicates_report.csv"
    html_path = out_dir / "duplicates_report.html"

    with open(csv_path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["group", "action", "path", "width", "height", "bytes", "reason"])
        for g, (k, dups) in enumerate(groups, 1):
            w.writerow([g, "KEEP", k["path"], k["w"], k["h"], k["size"], ""])
            for d, why in dups:
                w.writerow([g, "remove", d["path"], d["w"], d["h"], d["size"], why])

    total = sum(len(d) for _, d in groups)
    saved = sum(x["size"] for _, d in groups for x, _ in d)

    def card(i, label, cls, why=""):
        dims = f'{i["w"]}×{i["h"]}' if i["w"] else "RAW / unreadable"
        return (f'<div class="card {cls}"><a href="{file_url(i["path"])}">'
                f'<img loading="lazy" src="{file_url(i["path"])}"></a>'
                f'<b>{label}</b> {dims} · {human(i["size"])}<br>'
                f'<small>{html.escape(why)}</small>'
                f'<div class="path">{html.escape(i["path"])}</div></div>')

    parts = [f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>Duplicate photos</title><style>
body{{font:14px -apple-system,sans-serif;margin:24px;background:#f5f5f7;color:#1d1d1f}}
.group{{background:#fff;border-radius:10px;padding:12px;margin:12px 0;display:flex;gap:12px;flex-wrap:wrap}}
.card{{width:220px;border:3px solid #ddd;border-radius:8px;padding:6px}}
.keep{{border-color:#34c759}} .dup{{border-color:#ff3b30;opacity:.85}}
img{{width:100%;height:160px;object-fit:contain;background:#eee}}
.path{{font-size:11px;color:#666;word-break:break-all}}
</style></head><body>
<h1>Duplicate photos</h1>
<p><b>{len(groups):,}</b> groups, <b>{total:,}</b> duplicates, <b>{human(saved)}</b> that can be freed.
Green = kept, red = would be moved. Click a picture to open it.</p>"""]
    for g, (k, dups) in enumerate(groups, 1):
        parts.append(f'<div class="group"><div style="width:100%"><b>Group {g}</b></div>')
        parts.append(card(k, "KEEP", "keep"))
        for d, why in dups:
            parts.append(card(d, "remove", "dup", why))
        parts.append("</div>")
    if errors:
        parts.append(f"<h2>Could not read {len(errors)} file(s)</h2><ul>")
        parts += [f"<li>{html.escape(e['path'])}: {html.escape(e['error'])}</li>" for e in errors[:500]]
        parts.append("</ul>")
    parts.append("</body></html>")
    html_path.write_text("\n".join(parts))
    return csv_path, html_path, total, saved


def unique_dest(dest):
    if not dest.exists():
        return dest
    n = 1
    while True:
        cand = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        if not cand.exists():
            return cand
        n += 1


def move_duplicates(groups, roots, move_to):
    move_to.mkdir(parents=True, exist_ok=True)
    log_path = move_to / "moves.csv"
    new_log = not log_path.exists()
    moved = 0
    with open(log_path, "a", newline="") as f:
        w = csv.writer(f)
        if new_log:
            w.writerow(["original_path", "moved_to", "kept_instead"])
        for keeper, dups in groups:
            for d, _ in dups:
                src = Path(d["path"])
                rel = None
                for r in roots:
                    try:
                        rel = src.resolve().relative_to(Path(r).resolve())
                        rel = Path(Path(r).resolve().name) / rel
                        break
                    except ValueError:
                        pass
                dest = unique_dest(move_to / (rel or src.name))
                dest.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.move(str(src), str(dest))
                except Exception as e:
                    print(f"  ! could not move {src}: {e}")
                    continue
                w.writerow([str(src), str(dest), keeper["path"]])
                moved += 1
    return moved, log_path


def undo(log_path):
    log_path = Path(log_path)
    restored = 0
    with open(log_path, newline="") as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        src, dest = Path(r["moved_to"]), Path(r["original_path"])
        if not src.exists():
            continue
        if dest.exists():
            print(f"  ! not restoring, something already at {dest}")
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        restored += 1
    print(f"Restored {restored:,} file(s) to their original locations.")


# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(
        description="Find duplicate / near-duplicate photos and keep the highest resolution.")
    ap.add_argument("folders", nargs="*", help="Folder(s) or drive(s) to scan, e.g. /Volumes/MyDrive")
    ap.add_argument("--move-to", help="Move duplicates into this folder. Without it, nothing is changed (dry run).")
    ap.add_argument("--threshold", type=int, default=6,
                    help="How similar counts as a duplicate: 0 = pixel-identical, 6 = default, "
                         "10 = loose (may catch burst shots). Default 6.")
    ap.add_argument("--exact-only", action="store_true",
                    help="Only byte-for-byte identical files, no 'looks the same' matching.")
    ap.add_argument("--report-dir", help="Where to save the report (default: Desktop).")
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--no-cache", action="store_true", help="Re-analyze everything.")
    ap.add_argument("--yes", action="store_true", help="Don't ask for confirmation before moving.")
    ap.add_argument("--undo", metavar="MOVES_CSV", help="Put back every file listed in a moves.csv log.")
    a = ap.parse_args()

    if a.undo:
        return undo(a.undo)
    if not a.folders:
        ap.error("give at least one folder to scan")

    roots = []
    for fo in a.folders:
        p = Path(fo).expanduser()
        if not p.is_dir():
            sys.exit(f"Not a folder: {p}")
        roots.append(str(p))
    if not HEIC_OK:
        print("Note: pillow-heif not installed, so HEIC photos only match as exact copies.")

    exclude = [a.move_to] if a.move_to else []
    items = scan(roots, exclude, a.workers, not a.no_cache)
    errors = [i for i in items if i["error"] and Path(i["path"]).suffix.lower() not in RAW_EXT]

    print("Comparing pictures...")
    groups = group(items, a.threshold, a.exact_only)

    report_dir = Path(a.report_dir).expanduser() if a.report_dir else Path.home() / "Desktop"
    report_dir = report_dir / f"photo_dedupe_{time.strftime('%Y-%m-%d_%H%M%S')}"
    csv_p, html_p, total, saved = write_reports(groups, report_dir, errors)

    print(f"\nFound {len(groups):,} groups with {total:,} duplicates ({human(saved)}).")
    print(f"Report: {html_p}")
    if errors:
        print(f"{len(errors)} file(s) could not be read (listed at the bottom of the report).")

    if not a.move_to:
        print("\nDry run: nothing was moved. Look at the report, then run again with --move-to.")
        if sys.platform == "darwin" and groups:
            os.system(f'open "{html_p}"')
        return
    if not total:
        return
    if not a.yes:
        ans = input(f"\nMove {total:,} duplicates to {a.move_to}? Type yes: ")
        if ans.strip().lower() != "yes":
            print("Cancelled, nothing moved.")
            return
    moved, log = move_duplicates(groups, roots, Path(a.move_to).expanduser())
    print(f"Moved {moved:,} files. Undo log: {log}")
    print(f'To put them back:  python3 "{__file__}" --undo "{log}"')


if __name__ == "__main__":
    main()

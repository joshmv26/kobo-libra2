#!/usr/bin/env python3
"""
photo_app.py - a simple photo browser for macOS with big thumbnails, a
full-screen viewer, one-click rotate and crop, and the duplicate finder.

    python3 photo_app.py            # opens in your web browser
    python3 photo_app.py "/Volumes/MyDrive/Photos"

Runs only on this computer (127.0.0.1). Close the Terminal window to quit.
"""

import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dedupe_photos as dd
from dedupe_photos import Image, ImageOps, ImageEnhance, VISUAL_EXT, RAW_EXT, SKIP_DIR_SUFFIXES

HERE = Path(__file__).resolve().parent
HOME = Path.home()
THUMB_DIR = HOME / ".photo_dedupe_thumbs"
BACKUP_DIR = HOME / ".photo_viewer_backups"
SETTINGS = HOME / ".photo_dedupe_app.json"
TOKEN = secrets.token_urlsafe(16)
MAC = sys.platform == "darwin"
ANDROID = "com.termux" in os.environ.get("PREFIX", "") or Path("/system/build.prop").exists()
CHROMEOS = Path("/mnt/chromeos").is_dir() or Path("/opt/google/cros-containers").is_dir()
EDIT_LOCK = threading.Lock()
RECURSIVE_LIMIT = 100000
RATINGS_DB = HOME / ".photo_dedupe_app.sqlite"
FORMAT_EXT = {"JPEG": ".jpg", "PNG": ".png", "HEIF": ".heic", "WEBP": ".webp", "TIFF": ".tif"}


# --------------------------------------------------------------------------
# Settings (recent folders) and edit backups
# --------------------------------------------------------------------------

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, indent=1))


def remember_folder(path):
    s = load_json(SETTINGS, {})
    rec = [p for p in s.get("recent", []) if p != path]
    s["recent"] = [path] + rec[:7]
    save_json(SETTINGS, s)


def backup_before_edit(path):
    """Copy the original aside so the edit can be undone."""
    day = BACKUP_DIR / time.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    dest = day / f"{hashlib.sha1(path.encode()).hexdigest()[:10]}_{int(time.time()*1000)}_{Path(path).name}"
    shutil.copy2(path, dest)
    log = load_json(BACKUP_DIR / "backups.json", {})
    log.setdefault(path, []).append(str(dest))
    save_json(BACKUP_DIR / "backups.json", log)


def undo_edit(path):
    log = load_json(BACKUP_DIR / "backups.json", {})
    stack = log.get(path) or []
    while stack:
        b = stack.pop()
        if Path(b).exists():
            shutil.copy2(b, path)
            os.utime(path)  # new mtime so thumbnails refresh
            os.remove(b)
            save_json(BACKUP_DIR / "backups.json", log)
            return True
    return False


# --------------------------------------------------------------------------
# Image helpers
# --------------------------------------------------------------------------

def version(path):
    st = os.stat(path)
    return f"{st.st_mtime_ns}-{st.st_size}"


def open_for_display(path, max_side):
    """Return an RGB, upright image no larger than max_side."""
    try:
        img = Image.open(path)
        try:
            img.draft("RGB", (max_side, max_side))
        except Exception:
            pass
        img = ImageOps.exif_transpose(img)
    except Exception:
        if not MAC:
            raise
        # macOS can read RAW files etc. with its built-in 'sips' tool.
        with tempfile.TemporaryDirectory() as td:
            out = os.path.join(td, "x.jpg")
            subprocess.run(["sips", "-s", "format", "jpeg", "-Z", str(max_side), path,
                            "--out", out], capture_output=True, check=True)
            img = Image.open(out)
            img.load()
    if img.mode not in ("RGB", "L"):
        bg = Image.new("RGB", img.size, (255, 255, 255))
        img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[3])
        img = bg
    img.thumbnail((max_side, max_side), Image.LANCZOS)
    return img.convert("RGB")


def jpeg_bytes(img, q=85):
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    return buf.getvalue()


def thumbnail(path, size):
    key = hashlib.sha1(f"{path}|{version(path)}|{size}".encode()).hexdigest()
    cached = THUMB_DIR / key[:2] / f"{key}.jpg"
    if cached.exists():
        return cached.read_bytes()
    data = jpeg_bytes(open_for_display(path, size), 82)
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def info(path):
    st = os.stat(path)
    out = {"size": st.st_size, "w": 0, "h": 0, "taken": None, "editable": False}
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            w, h = img.size
            if exif.get(0x0112) in (5, 6, 7, 8):
                w, h = h, w
            out.update(w=w, h=h, format=img.format)
            taken = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            if taken:
                out["taken"] = str(taken)
            out["editable"] = getattr(img, "n_frames", 1) == 1 and \
                Path(path).suffix.lower() in VISUAL_EXT
            out.update(exif_details(exif))
    except Exception:
        pass
    return out


def load_for_edit(path):
    img = Image.open(path)
    if getattr(img, "n_frames", 1) > 1:
        raise ValueError("Animated images can't be edited.")
    fmt = img.format
    exif = img.getexif()
    icc = img.info.get("icc_profile")
    img = ImageOps.exif_transpose(img)
    return img, fmt, exif, icc


def save_edit(img, path, fmt, exif, icc, quality=None):
    kw = {}
    if exif is not None and len(exif):
        exif[0x0112] = 1  # pixels are now upright
        kw["exif"] = exif.tobytes()
    if icc:
        kw["icc_profile"] = icc
    if fmt == "JPEG":
        if img.mode not in ("RGB", "L", "CMYK"):
            img = img.convert("RGB")
        kw["quality"] = quality or 95
    elif fmt in ("HEIF", "WEBP"):
        kw["quality"] = quality or 92
    elif fmt == "PNG" and img.mode == "CMYK":
        img = img.convert("RGB")
    p = Path(path)
    tmp = p.with_name(f".{p.stem}.editing{p.suffix}")
    try:
        img.save(tmp, format=fmt, **kw)
        os.replace(tmp, p)
    finally:
        if tmp.exists():
            tmp.unlink()


def unique_name(path, tag):
    p = Path(path)
    cand = p.with_name(f"{p.stem} ({tag}){p.suffix}")
    n = 2
    while cand.exists():
        cand = p.with_name(f"{p.stem} ({tag} {n}){p.suffix}")
        n += 1
    return cand


def rotate(path, degrees=0, flip=None):
    """degrees: positive = clockwise. flip: 'h' or 'v'."""
    degrees %= 360
    ops = []
    if degrees:
        ops.append({90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                    270: Image.Transpose.ROTATE_90}[degrees])
    if flip == "h":
        ops.append(Image.Transpose.FLIP_LEFT_RIGHT)
    elif flip == "v":
        ops.append(Image.Transpose.FLIP_TOP_BOTTOM)
    if not ops:
        return
    with EDIT_LOCK:
        img, fmt, exif, icc = load_for_edit(path)
        for op in ops:
            img = img.transpose(op)
        backup_before_edit(path)
        save_edit(img, path, fmt, exif, icc)


def crop(path, x, y, w, h, as_copy):
    """x, y, w, h are fractions (0..1) of the upright image."""
    with EDIT_LOCK:
        img, fmt, exif, icc = load_for_edit(path)
        W, H = img.size
        box = (max(0, round(x * W)), max(0, round(y * H)),
               min(W, round((x + w) * W)), min(H, round((y + h) * H)))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            raise ValueError("Crop area is too small.")
        out = img.crop(box)
        if as_copy:
            dest = str(unique_name(path, "cropped"))
        else:
            backup_before_edit(path)
            dest = path
        save_edit(out, dest, fmt, exif, icc)
        return dest


def _num(v):
    try:
        return float(v)
    except Exception:
        return None


def exif_details(exif):
    """Camera, lens, exposure and GPS, in plain words."""
    d = {}
    ex = exif.get_ifd(0x8769)
    cam = " ".join(str(exif.get(t, "")).strip("\x00 ") for t in (271, 272)).strip()
    if cam:
        d["camera"] = cam
    if ex.get(42036):
        d["lens"] = str(ex[42036]).strip("\x00 ")
    parts = []
    t = _num(ex.get(33434))
    if t:
        parts.append(f"1/{round(1/t)} s" if t < 1 else f"{t:g} s")
    f = _num(ex.get(33437))
    if f:
        parts.append(f"f/{f:g}")
    if ex.get(34855):
        parts.append(f"ISO {ex[34855]}")
    fl = _num(ex.get(37386))
    if fl:
        parts.append(f"{fl:g} mm")
    if parts:
        d["exposure"] = " · ".join(parts)
    try:
        g = exif.get_ifd(0x8825)
        if g.get(2) and g.get(4):
            conv = lambda v: float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
            lat, lon = conv(g[2]), conv(g[4])
            if g.get(1) == "S":
                lat = -lat
            if g.get(3) == "W":
                lon = -lon
            d["gps"] = [round(lat, 6), round(lon, 6)]
    except Exception:
        pass
    return d


# --------------------------------------------------------------------------
# Ratings (0 = none, 1-5 stars, -1 = rejected), kept in a small database
# --------------------------------------------------------------------------

_RDB = None
_RLOCK = threading.Lock()


def rdb():
    global _RDB
    if _RDB is None:
        _RDB = sqlite3.connect(str(RATINGS_DB), check_same_thread=False)
        _RDB.execute("CREATE TABLE IF NOT EXISTS ratings (path TEXT PRIMARY KEY, rating INT)")
    return _RDB


def ratings_under(folder):
    folder = folder.rstrip("/") + "/"
    with _RLOCK:
        rows = rdb().execute("SELECT path, rating FROM ratings WHERE path >= ? AND path < ?",
                             (folder, folder + "￿")).fetchall()
    return dict(rows)


def set_rating(paths, rating):
    with _RLOCK:
        db = rdb()
        for p in paths:
            if rating:
                db.execute("INSERT OR REPLACE INTO ratings VALUES (?, ?)", (p, rating))
            else:
                db.execute("DELETE FROM ratings WHERE path = ?", (p,))
        db.commit()


def moved_rating(old, new):
    with _RLOCK:
        db = rdb()
        db.execute("UPDATE OR REPLACE ratings SET path = ? WHERE path = ?", (new, old))
        db.commit()


# --------------------------------------------------------------------------
# File operations: Trash, rename, move/copy, resize/convert
# --------------------------------------------------------------------------

def _as(s):
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def trash(paths):
    paths = [p for p in paths if os.path.exists(p)]
    done = []
    if MAC:
        # Finder's Trash, so "Put Back" works.
        for i in range(0, len(paths), 100):
            chunk = paths[i:i + 100]
            items = ", ".join(f"(POSIX file {_as(p)} as alias)" for p in chunk)
            r = subprocess.run(["osascript", "-e", f'tell application "Finder" to delete {{{items}}}'],
                               capture_output=True, text=True)
            if r.returncode == 0:
                done += chunk
    rest = [p for p in paths if p not in set(done)]
    log = load_json(SETTINGS, {})
    for p in rest:  # elsewhere: a visible "Photos Trash" folder on the same storage
        bin_ = trash_dir_for(p)
        bin_.mkdir(parents=True, exist_ok=True)
        dest = dd.unique_dest(bin_ / Path(p).name)
        shutil.move(p, str(dest))
        log.setdefault("trashed", {})[str(dest)] = p
        done.append(p)
    if rest:
        save_json(SETTINGS, log)
    set_rating(done, 0)
    media_changed(done)
    return len(done)


def storage_roots():
    """Top-level places that photos live in, per system."""
    roots = []
    if ANDROID:
        roots += ["/storage/emulated/0"] + [str(p) for p in Path("/storage").glob("*-*")]
    if CHROMEOS:
        roots += ["/mnt/chromeos/MyFiles"] + [str(p) for p in Path("/mnt/chromeos/removable").glob("*")]
    if MAC:
        roots += [str(p) for p in Path("/Volumes").glob("*")]
    return roots


def trash_dir_for(path):
    real = os.path.realpath(path)
    for r in sorted(storage_roots(), key=len, reverse=True):
        if real.startswith(os.path.realpath(r) + "/"):
            return Path(r) / "Photos Trash"
    return HOME / (".Trash" if MAC else ".local/share/Trash/files")


def media_changed(paths):
    """Tell Android's gallery apps that files changed (needs the Termux:API app)."""
    if ANDROID and shutil.which("termux-media-scan") and paths:
        try:
            subprocess.Popen(["termux-media-scan"] + [str(p) for p in paths],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass


def date_taken(path):
    try:
        with Image.open(path) as img:
            exif = img.getexif()
            t = exif.get_ifd(0x8769).get(36867) or exif.get(306)
            if t:
                return str(t)[:10].replace(":", "-")
    except Exception:
        pass
    return time.strftime("%Y-%m-%d", time.localtime(os.stat(path).st_mtime))


def rename_plan(paths, pattern, start=1, limit=None):
    """Pattern tokens: {name} old name, {n} counter, {date} date taken."""
    pad = len(str(start + len(paths) - 1))
    plan = []
    for i, p in enumerate(paths[:limit]):
        old = Path(p)
        name = pattern
        name = name.replace("{name}", old.stem)
        name = name.replace("{n}", str(start + i).zfill(pad))
        if "{date}" in name:
            name = name.replace("{date}", date_taken(p))
        name = re.sub(r'[/:\x00]', "-", name).strip() or old.stem
        if len(paths) > 1 and "{n}" not in pattern and "{name}" not in pattern:
            name += f" {str(start + i).zfill(pad)}"
        plan.append((p, str(old.with_name(name + old.suffix))))
    finals = [b for _, b in plan]
    if len(set(f.lower() for f in finals)) != len(finals):
        raise ValueError("Two photos would get the same name. Add {n} to the pattern.")
    moving = set(paths)
    for a, b in plan:
        if b != a and os.path.exists(b) and b not in moving:
            raise ValueError(f'"{Path(b).name}" already exists in that folder.')
    return plan


def rename(paths, pattern, start=1):
    full = rename_plan(paths, pattern, start)
    plan = [(a, b) for a, b in full if a != b]
    temps = []
    for a, b in plan:  # two steps so names can be swapped safely
        t = f"{a}.renaming-{secrets.token_hex(3)}"
        os.rename(a, t)
        temps.append((a, t, b))
    for a, t, b in temps:
        os.rename(t, b)
        moved_rating(a, b)
    return [b for _, b in full]


def move_or_copy(paths, dest, copy):
    dest = Path(dest).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    n = 0
    for p in paths:
        target = dd.unique_dest(dest / Path(p).name)
        if copy:
            shutil.copy2(p, target)
        else:
            shutil.move(p, str(target))
            moved_rating(p, str(target))
        n += 1
    return n


def resize_batch(paths, long_side, fmt, quality, folder):
    out, errors = 0, []
    for p in paths:
        try:
            with EDIT_LOCK:
                img, f0, exif, icc = load_for_edit(p)
            target = f0 if fmt in (None, "", "same") else fmt
            if long_side and max(img.size) > long_side:
                img.thumbnail((long_side, long_side), Image.LANCZOS)
            if target == "JPEG" and img.mode in ("RGBA", "LA", "P"):
                bg = Image.new("RGB", img.size, (255, 255, 255))
                rgba = img.convert("RGBA")
                bg.paste(rgba, mask=rgba.split()[3])
                img = bg
            src = Path(p)
            ddir = src.parent / folder
            ddir.mkdir(exist_ok=True)
            ext = src.suffix if target == f0 else FORMAT_EXT.get(target, src.suffix)
            dest = dd.unique_dest(ddir / (src.stem + ext))
            save_edit(img, str(dest), target, exif, icc, quality)
            out += 1
        except Exception as e:
            errors.append(f"{Path(p).name}: {e}")
    return {"done": out, "errors": errors[:20]}


# --------------------------------------------------------------------------
# Dates taken (cached) and colour adjustments
# --------------------------------------------------------------------------

def dates_for(paths):
    """{path: 'YYYY-MM-DD'} using EXIF date taken, else file date. Cached."""
    out, todo = {}, []
    with _RLOCK:
        db = rdb()
        db.execute("CREATE TABLE IF NOT EXISTS dates (path TEXT PRIMARY KEY, v TEXT, d TEXT)")
        for p in paths:
            try:
                v = version(p)
            except OSError:
                continue
            r = db.execute("SELECT d FROM dates WHERE path=? AND v=?", (p, v)).fetchone()
            if r:
                out[p] = r[0]
            else:
                todo.append((p, v))
    if todo:
        with ThreadPoolExecutor(8) as ex:
            got = list(ex.map(lambda pv: (pv[0], pv[1], date_taken(pv[0])), todo))
        with _RLOCK:
            rdb().executemany("INSERT OR REPLACE INTO dates VALUES (?,?,?)", got)
            rdb().commit()
        out.update({p: d for p, _, d in got})
    return out


def adjust(path, brightness=1.0, contrast=1.0, saturation=1.0, warmth=0.0, auto=False):
    with EDIT_LOCK:
        img, fmt, exif, icc = load_for_edit(path)
        mode = img.mode
        work = img.convert("RGB")
        if auto:
            try:
                work = ImageOps.autocontrast(work, cutoff=0.5, preserve_tone=True)
            except TypeError:  # older Pillow
                work = ImageOps.autocontrast(work, cutoff=0.5)
        if brightness != 1:
            work = ImageEnhance.Brightness(work).enhance(brightness)
        if contrast != 1:
            work = ImageEnhance.Contrast(work).enhance(contrast)
        if saturation != 1:
            work = ImageEnhance.Color(work).enhance(saturation)
        if warmth:
            r, g, b = work.split()
            k = 1 + warmth * 0.15
            r = r.point(lambda v: min(255, int(v * k)))
            b = b.point(lambda v: min(255, int(v / k)))
            work = Image.merge("RGB", (r, g, b))
        if mode in ("L", "LA"):
            work = work.convert("L")
        backup_before_edit(path)
        save_edit(work, path, fmt, exif, icc)


_WARM = {"gen": 0}


def warm_thumbnails(paths, size=450):
    """Make thumbnails in the background so scrolling a big folder is instant."""
    _WARM["gen"] += 1
    gen = _WARM["gen"]

    def work():
        def one(p):
            if _WARM["gen"] != gen:
                return
            try:
                thumbnail(p, size)
            except Exception:
                pass
        with ThreadPoolExecutor(max(2, (os.cpu_count() or 2) - 1)) as ex:
            list(ex.map(one, paths))
    threading.Thread(target=work, daemon=True).start()


# --------------------------------------------------------------------------
# Folder listing
# --------------------------------------------------------------------------

def image_entry(path, root):
    st = os.stat(path)
    rel = os.path.relpath(path, root)
    return {"p": path, "n": rel, "m": st.st_mtime, "s": st.st_size,
            "v": f"{st.st_mtime_ns}-{st.st_size}",
            "raw": Path(path).suffix.lower() in RAW_EXT}


def is_image(name):
    return not name.startswith(".") and os.path.splitext(name)[1].lower() in VISUAL_EXT | RAW_EXT


def list_folder(path, recursive, dirs_only=False):
    path = str(Path(path).expanduser().resolve())
    dirs, images, truncated = [], [], False
    with os.scandir(path) as it:
        for e in it:
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    if not e.name.lower().endswith(SKIP_DIR_SUFFIXES):
                        dirs.append({"name": e.name, "path": e.path})
                elif not recursive and not dirs_only and e.is_file() and is_image(e.name):
                    images.append(image_entry(e.path, path))
            except OSError:
                pass
    if recursive and not dirs_only:
        for p in dd.find_images([path], []):
            try:
                images.append(image_entry(str(p), path))
            except OSError:
                continue
            if len(images) >= RECURSIVE_LIMIT:
                truncated = True
                break
    dirs.sort(key=lambda d: d["name"].lower())
    rat = ratings_under(path)
    for im in images:
        im["r"] = rat.get(im["p"], 0)
    parent = str(Path(path).parent)
    return {"path": path, "parent": parent if parent != path else None,
            "dirs": dirs, "images": images, "truncated": truncated}


def places():
    out = []
    add = lambda name, p, drive=False: Path(p).is_dir() and out.append(
        {"name": name, "path": str(p), "drive": drive})
    if ANDROID:
        sd = Path("/storage/emulated/0")
        add("Camera", sd / "DCIM/Camera")
        add("DCIM", sd / "DCIM")
        add("Pictures", sd / "Pictures")
        add("Screenshots", sd / "DCIM/Screenshots")
        add("Download", sd / "Download")
        add("Phone storage", sd, True)
        for p in Path("/storage").glob("*-*"):
            add("SD card " + p.name, p, True)
    if CHROMEOS:
        mf = Path("/mnt/chromeos/MyFiles")
        add("My files", mf)
        add("Downloads", mf / "Downloads")
        add("Camera", mf / "Camera")
        add("Google Drive", "/mnt/chromeos/GoogleDrive/MyDrive", True)
        for p in Path("/mnt/chromeos/removable").glob("*"):
            add(p.name, p, True)
    if not ANDROID:
        add("Home", HOME)
        for n in ("Pictures", "Desktop", "Downloads"):
            add(n, HOME / n)
    vol = Path("/Volumes")
    if vol.is_dir():
        for v in sorted(vol.iterdir()):
            if v.is_dir() and not v.name.startswith(".") and not v.is_symlink():
                out.append({"name": v.name, "path": str(v), "drive": True})
    return {"places": out, "recent": load_json(SETTINGS, {}).get("recent", [])}


def choose_folder():
    if not MAC:
        return None
    script = ('tell application (path to frontmost application as text) to '
              'POSIX path of (choose folder with prompt "Choose a folder of photos")')
    r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
    return r.stdout.strip() or None


# --------------------------------------------------------------------------
# Duplicate scanning (runs in a background thread)
# --------------------------------------------------------------------------

SCAN = {"state": "idle"}
SCAN_LOCK = threading.Lock()


def run_scan(root, threshold, exact_only):
    def progress(done, total):
        SCAN.update(done=done, total=total)
    try:
        dest = os.path.join(root, "_Duplicates")
        items = dd.scan([root], [dest], max(1, (os.cpu_count() or 2) - 1), True, progress)
        groups = dd.group(items, threshold, exact_only)
        out = []
        for keeper, dups in groups:
            out.append({"items": [dict(keeper, why="")] +
                        [dict(d, why=why) for d, why in dups]})
        SCAN.update(state="done", root=root, groups=out,
                    by_path={i["path"]: i for i in items})
    except Exception as e:
        SCAN.update(state="error", error=str(e))


def move_groups(root, groups):
    by_path = SCAN.get("by_path", {})
    todo = []
    for g in groups:
        keep = by_path.get(g["keep"])
        rm = [(by_path[p], "") for p in g["remove"] if p in by_path and p != g["keep"]]
        if keep and rm:
            todo.append((keep, rm))
    dest = Path(root) / "_Duplicates"
    moved, log = dd.move_duplicates(todo, [root], dest)
    return {"moved": moved, "log": str(log)}


# --------------------------------------------------------------------------
# HTTP server
# --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", cache=False):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
        self.end_headers()
        self.wfile.write(body)

    def authorized(self, q):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost", "penguin.linux.test"):
            return False
        tok = self.headers.get("X-Token") or q.get("t", [""])[0]
        return secrets.compare_digest(tok, TOKEN)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            return self.send(200, (HERE / "app.html").read_text(), "text/html; charset=utf-8")
        if not self.authorized(q):
            return self.send(403, {"error": "forbidden"})
        arg = lambda k, d=None: q.get(k, [d])[0]
        try:
            if u.path == "/api/places":
                return self.send(200, places())
            if u.path == "/api/list":
                if arg("d") == "1":
                    return self.send(200, list_folder(arg("p"), False, True))
                res = list_folder(arg("p"), arg("r") == "1")
                remember_folder(res["path"])
                warm_thumbnails([i["p"] for i in res["images"][:5000] if not i["raw"]])
                return self.send(200, res)
            if u.path == "/api/thumb":
                return self.send(200, thumbnail(arg("p"), int(arg("s", "400"))), "image/jpeg", True)
            if u.path == "/api/view":
                side = 12000 if arg("full") == "1" else 3000
                return self.send(200, jpeg_bytes(open_for_display(arg("p"), side), 90),
                                 "image/jpeg", True)
            if u.path == "/api/info":
                return self.send(200, info(arg("p")))
            if u.path == "/api/scan-status":
                s = {k: v for k, v in SCAN.items() if k != "by_path"}
                return self.send(200, s)
        except FileNotFoundError:
            return self.send(404, {"error": "File not found"})
        except Exception as e:
            return self.send(500, {"error": str(e)})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if not self.authorized({}):
            return self.send(403, {"error": "forbidden"})
        n = int(self.headers.get("Content-Length") or 0)
        b = json.loads(self.rfile.read(n) or b"{}")
        try:
            if u.path == "/api/rotate":
                paths = b.get("paths") or [b["p"]]
                errs = []
                for p in paths:
                    try:
                        rotate(p, int(b.get("deg", 0)), b.get("flip"))
                    except Exception as e:
                        errs.append(f"{Path(p).name}: {e}")
                if errs and len(paths) == 1:
                    raise ValueError(errs[0])
                return self.send(200, {"v": version(paths[0]),
                                       "versions": {p: version(p) for p in paths if os.path.exists(p)},
                                       "errors": errs})
            if u.path == "/api/dates":
                return self.send(200, dates_for(b["paths"]))
            if u.path == "/api/adjust":
                adjust(b["p"], float(b.get("brightness", 1)), float(b.get("contrast", 1)),
                       float(b.get("saturation", 1)), float(b.get("warmth", 0)), bool(b.get("auto")))
                media_changed([b["p"]])
                return self.send(200, {"v": version(b["p"])})
            if u.path == "/api/rate":
                set_rating(b["paths"], int(b["rating"]))
                return self.send(200, {})
            if u.path == "/api/trash":
                return self.send(200, {"done": trash(b["paths"])})
            if u.path == "/api/rename":
                if b.get("dry"):
                    plan = rename_plan(b["paths"], b["pattern"], int(b.get("start", 1)), 6)
                    return self.send(200, {"names": [Path(x).name for _, x in plan]})
                new = rename(b["paths"], b["pattern"], int(b.get("start", 1)))
                media_changed(b["paths"] + new)
                return self.send(200, {"paths": new})
            if u.path == "/api/move-to":
                return self.send(200, {"done": move_or_copy(b["paths"], b["dest"], bool(b.get("copy")))})
            if u.path == "/api/resize":
                ls = int(b.get("long") or 0) or None
                q = int(b.get("quality") or 0) or None
                return self.send(200, resize_batch(b["paths"], ls, b.get("format"), q,
                                                   b.get("folder") or "Resized"))
            if u.path == "/api/open-in":
                if MAC:
                    subprocess.run(["open", "-a", b.get("app", "Preview")] + b["paths"])
                return self.send(200, {})
            if u.path == "/api/crop":
                dest = crop(b["p"], float(b["x"]), float(b["y"]), float(b["w"]),
                            float(b["h"]), bool(b.get("copy")))
                return self.send(200, {"p": dest, "v": version(dest)})
            if u.path == "/api/undo":
                if not undo_edit(b["p"]):
                    return self.send(400, {"error": "Nothing to undo for this photo."})
                return self.send(200, {"v": version(b["p"])})
            if u.path == "/api/choose-folder":
                if not MAC:
                    return self.send(200, {"path": None, "native": False})
                return self.send(200, {"path": choose_folder(), "native": True})
            if u.path == "/api/mkdir":
                Path(b["p"]).mkdir(parents=True, exist_ok=False)
                return self.send(200, {"p": b["p"]})
            if u.path == "/api/reveal":
                if MAC:
                    subprocess.run(["open", "-R", b["p"]])
                return self.send(200, {})
            if u.path == "/api/scan":
                with SCAN_LOCK:
                    if SCAN.get("state") == "running":
                        return self.send(409, {"error": "A scan is already running."})
                    SCAN.clear()
                    SCAN.update(state="running", done=0, total=0, root=b["p"])
                th = {"exact": 0, "normal": 6, "loose": 10}.get(b.get("mode"), 6)
                threading.Thread(target=run_scan, daemon=True,
                                 args=(b["p"], th, b.get("mode") == "exact")).start()
                return self.send(200, {})
            if u.path == "/api/move":
                return self.send(200, move_groups(b["root"], b["groups"]))
            if u.path == "/api/undo-move":
                dd.undo(b["log"])
                return self.send(200, {})
        except Exception as e:
            return self.send(400, {"error": str(e)})
        self.send(404, {"error": "not found"})


def main():
    start = sys.argv[1] if len(sys.argv) > 1 else ""
    # On a Chromebook the app runs in the Linux container; Chrome reaches it via localhost.
    bind = "0.0.0.0" if CHROMEOS else "127.0.0.1"
    srv = ThreadingHTTPServer((bind, int(os.environ.get("PORT", 8642 if (ANDROID or CHROMEOS) else 0))), Handler)
    url = f"http://localhost:{srv.server_address[1]}/#t={TOKEN}"
    if start:
        url += "&p=" + urllib.parse.quote(str(Path(start).expanduser().resolve()))
    print(f"Photo app running at:\n  {url}\n\nLeave this window open while you use it. "
          "Close it (or press Ctrl+C) to quit.")
    if not os.environ.get("NO_BROWSER"):
        if ANDROID and shutil.which("termux-open-url"):
            subprocess.run(["termux-open-url", url])
        else:
            webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()

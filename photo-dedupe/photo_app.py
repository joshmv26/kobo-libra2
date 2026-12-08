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
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import dedupe_photos as dd
from dedupe_photos import Image, ImageOps, VISUAL_EXT, RAW_EXT, SKIP_DIR_SUFFIXES

HERE = Path(__file__).resolve().parent
HOME = Path.home()
THUMB_DIR = HOME / ".photo_dedupe_thumbs"
BACKUP_DIR = HOME / ".photo_viewer_backups"
SETTINGS = HOME / ".photo_dedupe_app.json"
TOKEN = secrets.token_urlsafe(16)
MAC = sys.platform == "darwin"
EDIT_LOCK = threading.Lock()
RECURSIVE_LIMIT = 20000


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


def save_edit(img, path, fmt, exif, icc):
    kw = {}
    if exif is not None and len(exif):
        exif[0x0112] = 1  # pixels are now upright
        kw["exif"] = exif.tobytes()
    if icc:
        kw["icc_profile"] = icc
    if fmt == "JPEG":
        if img.mode not in ("RGB", "L", "CMYK"):
            img = img.convert("RGB")
        kw["quality"] = 95
    elif fmt in ("HEIF", "WEBP"):
        kw["quality"] = 92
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


def rotate(path, degrees):
    """degrees: positive = clockwise."""
    degrees %= 360
    if not degrees:
        return
    with EDIT_LOCK:
        img, fmt, exif, icc = load_for_edit(path)
        op = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
              270: Image.Transpose.ROTATE_90}[degrees]
        backup_before_edit(path)
        save_edit(img.transpose(op), path, fmt, exif, icc)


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


def list_folder(path, recursive):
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
                elif not recursive and e.is_file() and is_image(e.name):
                    images.append(image_entry(e.path, path))
            except OSError:
                pass
    if recursive:
        for p in dd.find_images([path], []):
            try:
                images.append(image_entry(str(p), path))
            except OSError:
                continue
            if len(images) >= RECURSIVE_LIMIT:
                truncated = True
                break
    dirs.sort(key=lambda d: d["name"].lower())
    parent = str(Path(path).parent)
    return {"path": path, "parent": parent if parent != path else None,
            "dirs": dirs, "images": images, "truncated": truncated}


def places():
    out = [{"name": "Home", "path": str(HOME)}]
    for n in ("Pictures", "Desktop", "Downloads"):
        if (HOME / n).is_dir():
            out.append({"name": n, "path": str(HOME / n)})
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
        if host not in ("127.0.0.1", "localhost"):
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
                res = list_folder(arg("p"), arg("r") == "1")
                remember_folder(res["path"])
                return self.send(200, res)
            if u.path == "/api/thumb":
                return self.send(200, thumbnail(arg("p"), int(arg("s", "400"))), "image/jpeg", True)
            if u.path == "/api/view":
                return self.send(200, jpeg_bytes(open_for_display(arg("p"), 3000), 90),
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
                rotate(b["p"], int(b["deg"]))
                return self.send(200, {"v": version(b["p"])})
            if u.path == "/api/crop":
                dest = crop(b["p"], float(b["x"]), float(b["y"]), float(b["w"]),
                            float(b["h"]), bool(b.get("copy")))
                return self.send(200, {"p": dest, "v": version(dest)})
            if u.path == "/api/undo":
                if not undo_edit(b["p"]):
                    return self.send(400, {"error": "Nothing to undo for this photo."})
                return self.send(200, {"v": version(b["p"])})
            if u.path == "/api/choose-folder":
                return self.send(200, {"path": choose_folder()})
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
    srv = ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", 0))), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/#t={TOKEN}"
    if start:
        url += "&p=" + urllib.parse.quote(str(Path(start).expanduser().resolve()))
    print(f"Photo app running at:\n  {url}\n\nLeave this window open while you use it. "
          "Close it (or press Ctrl+C) to quit.")
    if not os.environ.get("NO_BROWSER"):
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()

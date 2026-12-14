"""Local photo editor: decodes photos, serves the editing page, saves the JPGs.

Originals are only ever read. Edits go to "Edited" as a JPG, plus a small
settings file so a photo can be reopened with its sliders where they were.
"""
import ctypes
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import numpy as np
import rawpy
from PIL import Image, ImageCms, ImageOps

HERE = Path(__file__).resolve().parent
PHOTOS = Path(os.environ.get("PE_PHOTOS", HERE / "Photos"))
EDITED = Path(os.environ.get("PE_EDITED", HERE / "Edited"))
SETTINGS = EDITED / "settings"
PORT = int(os.environ.get("PE_PORT", "8765"))
PREVIEW_EDGE = 2600
BASE_EDGE = 512
MAX_BODY = 600 * 1024 * 1024
RAW_EXT = {".cr2", ".cr3", ".dng", ".nef", ".arw", ".raf", ".orf", ".rw2"}
IMG_EXT = {".jpg", ".jpeg", ".png", ".tif", ".tiff"}

files = {}                 # id -> Path, the only files the page can ask for
decoded = OrderedDict()    # id -> decoded photo, most recent last
thumbs = {}
decode_lock = threading.Lock()
save_lock = threading.Lock()
last_ping = [time.monotonic()]


def log(message):
    with open(HERE / "editor.log", "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + str(message) + "\n")


# ---------- finding photos ----------

def card_folders():
    """DCIM folders on any removable drive (the camera's SD card)."""
    if os.environ.get("PE_NO_CARD"):
        return []
    found = []
    mask = ctypes.windll.kernel32.GetLogicalDrives()
    for i in range(26):
        root = f"{chr(65 + i)}:\\"
        if mask >> i & 1 and ctypes.windll.kernel32.GetDriveTypeW(root) == 2:
            dcim = Path(root) / "DCIM"
            try:
                if dcim.is_dir():
                    found.append(dcim)
            except OSError:
                pass
    return found


def photo_id(path, size):
    return hashlib.sha1(f"{path.name.lower()}|{size}".encode()).hexdigest()[:16]


def read_settings(pid):
    try:
        return json.loads((SETTINGS / f"{pid}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def list_photos():
    out, seen = [], set()
    sources = [("Photos", PHOTOS)] + [("SD card", c) for c in card_folders()]
    for label, folder in sources:
        try:
            paths = sorted(p for p in folder.rglob("*")
                           if p.suffix.lower() in RAW_EXT | IMG_EXT and not p.name.startswith("."))
        except OSError:
            continue
        for p in paths:
            try:
                pid = photo_id(p, p.stat().st_size)
            except OSError:
                continue
            if pid in seen:
                continue
            seen.add(pid)
            files[pid] = p
            saved = read_settings(pid)
            out.append({"id": pid, "name": p.name, "source": label,
                        "raw": p.suffix.lower() in RAW_EXT,
                        "edited": saved["savedAt"] if saved else 0})
    return out


# ---------- decoding ----------

def srgb_encode(x):
    x = np.maximum(x, 0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * np.power(x, 1 / 2.4) - 0.055).astype(np.float32)


def srgb_decode(x):
    return np.where(x <= 0.04045, x / 12.92, np.power((x + 0.055) / 1.055, 2.4)).astype(np.float32)


def luma(rgb):
    return rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)


def raw_embedded_jpeg(raw):
    try:
        t = raw.extract_thumb()
    except (rawpy.LibRawNoThumbnailError, rawpy.LibRawUnsupportedThumbnailError):
        return None
    if t.format == rawpy.ThumbFormat.JPEG:
        return Image.open(io.BytesIO(t.data))
    return Image.fromarray(t.data)


def camera_gain(linear, jpeg):
    """How much to scale the RAW so it starts as bright as the camera showed it."""
    if jpeg is None:
        return 1.0
    small = jpeg.convert("RGB")
    small.thumbnail((400, 400))
    cam = luma(srgb_decode(np.asarray(small, np.float32) / 255))
    step = max(1, max(linear.shape) // 400)
    ours = luma(linear[::step, ::step])
    q = np.arange(40, 96, 5)
    a, b = np.percentile(cam, q), np.percentile(ours, q)
    ok = (a < 0.7) & (a > 0.0005) & (b > 0.0002)
    return float(np.clip(np.median(a[ok] / b[ok]), 0.5, 4)) if ok.any() else 1.0


def decode(path):
    """Full-size photo as sRGB-encoded float. RAW values may go above 1:
    that is highlight detail the Highlights slider can bring back."""
    exif = b""
    if path.suffix.lower() in RAW_EXT:
        with rawpy.imread(str(path)) as raw:
            jpeg = raw_embedded_jpeg(raw)
            rgb = raw.postprocess(use_camera_wb=True, no_auto_bright=True, output_bps=16,
                                  gamma=(1, 1), highlight_mode=rawpy.HighlightMode.Blend)
        linear = rgb.astype(np.float32) / 65535
        linear *= camera_gain(linear, jpeg)
        full = srgb_encode(linear)
        source_exif = jpeg.getexif() if jpeg else None
    else:
        im = Image.open(path)
        source_exif = im.getexif()
        icc = im.info.get("icc_profile")
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            im = Image.alpha_composite(Image.new("RGBA", im.size, "white"), im)
        if im.mode.startswith("I;16"):
            full = np.repeat(np.asarray(im, np.float32)[..., None] / 65535, 3, axis=2)
        else:
            if icc and im.mode in ("RGB", "RGBA"):
                try:
                    im = ImageCms.profileToProfile(im.convert("RGB"), io.BytesIO(icc),
                                                   ImageCms.createProfile("sRGB"))
                except ImageCms.PyCMSError:
                    pass
            full = np.asarray(im.convert("RGB"), np.float32) / 255
    if source_exif:
        source_exif[274] = 1      # pixels are already the right way up
        try:
            exif = source_exif.tobytes()
        except Exception:         # damaged camera metadata should not block an edit
            exif = b""
    return full, exif


def resize(rgb, edge):
    h, w = rgb.shape[:2]
    s = edge / max(h, w)
    if s >= 1:
        return rgb
    size = (max(1, round(w * s)), max(1, round(h * s)))
    return np.dstack([np.asarray(Image.fromarray(rgb[..., i]).resize(size, Image.BILINEAR))
                      for i in range(3)])


def box(x, r):
    """Mean over a (2r+1) square."""
    for axis in (0, 1):
        n = x.shape[axis]
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r + 1, r)
        c = np.cumsum(np.pad(x, pad, mode="edge"), axis=axis, dtype=np.float64)
        hi = np.take(c, np.arange(2 * r + 1, 2 * r + 1 + n), axis=axis)
        lo = np.take(c, np.arange(0, n), axis=axis)
        x = (hi - lo) / (2 * r + 1)
    return x


def guided(lum, r, eps):
    """Edge-preserving blur as (a, b): blurred = a * brightness + b."""
    mean = box(lum, r)
    var = np.maximum(box(lum * lum, r) - mean * mean, 0)
    a = var / (var + eps)
    return box(a, r), box(mean * (1 - a), r)


def auto_settings(lum):
    """Gentle automatic edit. Night photos stay dark on purpose."""
    p1, p50, p99 = (float(v) for v in np.percentile(lum, [1, 50, 99]))
    night = p50 < 0.2
    auto = {
        "exposure": 0 if night else np.clip((0.42 - p50) * 60, -20, 25),
        "brilliance": 5 if night else 12,
        "highlights": -min(40, float((lum > 0.92).mean()) * 600),
        "shadows": min(8 if night else 25, float((lum < 0.12).mean()) * 60),
        "contrast": np.clip((0.75 - (p99 - p1)) * 60, 0, 20),
        "blackPoint": np.clip((p1 - 0.02) * 150, 0, 15),
        "vibrance": 6 if night else 12,
    }
    return {k: int(round(float(v))) for k, v in auto.items()}


def get_photo(pid):
    if pid not in files:
        list_photos()      # the editor was restarted while a window stayed open
    with decode_lock:
        if pid in decoded:
            decoded.move_to_end(pid)
            return decoded[pid]
        full, exif = decode(files[pid])
        preview = resize(full, PREVIEW_EDGE)
        lum = luma(resize(preview, BASE_EDGE))
        edge = max(lum.shape)
        tone = guided(lum, max(2, edge // 24), 0.01)
        detail = guided(lum, max(1, edge // 80), 0.02)
        photo = {
            "full": full.astype(np.float16), "preview": preview.astype(np.float16),
            "base": np.dstack([*tone, *detail]).astype(np.float16),
            "exif": exif, "auto": auto_settings(lum),
        }
        decoded[pid] = photo
        while len(decoded) > 2:
            decoded.popitem(last=False)
        return photo


def thumbnail(pid):
    saved = read_settings(pid)
    key = (pid, saved["savedAt"] if saved else 0)
    if key in thumbs:
        return thumbs[key]
    edited = EDITED / saved["file"] if saved else None
    path = files[pid]
    if edited and edited.is_file():
        im = Image.open(edited)
    elif path.suffix.lower() in RAW_EXT:
        with rawpy.imread(str(path)) as raw:
            im = raw_embedded_jpeg(raw)
            flip = raw.sizes.flip
            if im is None:
                im = Image.fromarray(raw.postprocess(use_camera_wb=True, half_size=True))
            elif im.getexif().get(274, 1) == 1 and flip and (flip == 3 or im.width > im.height):
                im = im.rotate({3: 180, 5: 90, 6: 270}.get(flip, 0), expand=True)
    else:
        im = Image.open(path)
        im.draft("RGB", (800, 800))
    im = ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((480, 480))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    thumbs[key] = buf.getvalue()
    return thumbs[key]


# ---------- saving ----------

def save_edit(pid, width, height, settings, rgba):
    photo = get_photo(pid)
    if min(width, height) < 1 or len(rgba) != width * height * 4:
        raise ValueError("The finished photo came back the wrong size.")
    im = Image.frombuffer("RGBA", (width, height), rgba, "raw", "RGBA", 0, 1).convert("RGB")
    with save_lock:
        SETTINGS.mkdir(parents=True, exist_ok=True)
        saved = read_settings(pid)
        if saved:
            name = saved["file"]          # re-editing replaces this editor's own JPG
        else:
            stem, n = files[pid].stem, 1
            name = f"{stem}_edited.jpg"
            while (EDITED / name).exists():
                n += 1
                name = f"{stem}_edited_{n}.jpg"
        tmp = EDITED / (name + ".part")
        im.save(tmp, "JPEG", quality=95, subsampling=0, exif=photo["exif"],
                icc_profile=ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
        os.replace(tmp, EDITED / name)
        (SETTINGS / f"{pid}.json").write_text(json.dumps(
            {"photo": files[pid].name, "file": name, "savedAt": int(time.time() * 1000),
             "settings": settings}, indent=1), encoding="utf-8")
    return name


def add_photo(name, body):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", Path(name).name).strip(" .")
    path = PHOTOS / name
    if path.suffix.lower() not in RAW_EXT | IMG_EXT:
        raise ValueError(f"{name}: this file type isn't supported.")
    PHOTOS.mkdir(parents=True, exist_ok=True)
    n = 1
    while path.exists():
        if path.stat().st_size == len(body) and path.read_bytes() == body:
            return path.name
        n += 1
        path = PHOTOS / f"{Path(name).stem}_{n}{Path(name).suffix}"
    path.write_bytes(body)
    return path.name


# ---------- web server ----------

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send(self, body, kind="application/json", status=200, headers=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def handle_safely(self, work):
        # Only this PC's own editor page may talk to the server.
        if self.headers.get("Host") not in (f"127.0.0.1:{PORT}", f"localhost:{PORT}"):
            self.close_connection = True
            return self.send({"error": "Not allowed"}, status=403)
        try:
            work()
        except (BrokenPipeError, ConnectionError):
            pass
        except KeyError:
            self.send({"error": "That photo is no longer there. Is the SD card still in?"}, status=404)
        except Exception as e:
            log(repr(e))
            self.send({"error": str(e) or repr(e)}, status=500)

    def do_GET(self):
        self.handle_safely(self.get)

    def do_POST(self):
        self.handle_safely(self.post)

    def get(self):
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        if url.path == "/":
            return self.send((HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if url.path == "/api/photos":
            return self.send(list_photos())
        if url.path == "/api/ping":
            last_ping[0] = time.monotonic()
            return self.send({"app": "photo-editor"})
        if len(parts) == 3 and parts[0] == "api":
            kind, pid = parts[1], parts[2]
            if kind == "thumb":
                return self.send(thumbnail(pid), "image/jpeg")
            if kind == "info":
                photo, saved = get_photo(pid), read_settings(pid)
                h, w = photo["full"].shape[:2]
                return self.send({"width": w, "height": h, "auto": photo["auto"],
                                  "settings": saved["settings"] if saved else None})
            if kind in ("full", "preview", "base"):
                data = get_photo(pid)[kind]
                return self.send(data.tobytes(), "application/octet-stream",
                                 headers={"X-Width": data.shape[1], "X-Height": data.shape[0]})
        self.send({"error": "Not found"}, status=404)

    def post(self):
        length = int(self.headers.get("Content-Length", 0))
        # A custom header can't be sent by other websites without permission.
        if self.headers.get("X-Photo-Editor") != "1" or length > MAX_BODY:
            self.close_connection = True
            return self.send({"error": "Not allowed"}, status=403)
        body = self.rfile.read(length)
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        if url.path == "/api/add":
            return self.send({"name": add_photo(unquote(self.headers["X-Name"]), body)})
        if url.path == "/api/save":
            settings = json.loads(self.headers["X-Settings"])
            return self.send({"file": save_edit(q["id"], int(q["w"]), int(q["h"]), settings, body)})
        if url.path == "/api/show":
            EDITED.mkdir(parents=True, exist_ok=True)
            subprocess.Popen(["explorer", str(EDITED)])
            return self.send({"ok": True})
        self.send({"error": "Not found"}, status=404)


def open_window():
    url = f"http://127.0.0.1:{PORT}/"
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
        edge = Path(base or "") / "Microsoft/Edge/Application/msedge.exe"
        if edge.is_file():
            subprocess.Popen([str(edge), f"--app={url}", "--window-size=1200,900"])
            return
    os.startfile(url)


def quit_when_closed(server):
    """Stop a few minutes after the editor window is closed."""
    quiet, seen = 0, last_ping[0]
    while quiet < 20:
        time.sleep(10)
        quiet = 0 if last_ping[0] != seen else quiet + 1
        seen = last_ping[0]
    server.shutdown()


class Server(ThreadingHTTPServer):
    allow_reuse_address = False      # so a second launch notices the first
    daemon_threads = True


def main():
    window = "--no-window" not in sys.argv
    try:
        server = Server(("127.0.0.1", PORT), Handler)
    except OSError:
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/ping", timeout=3) as r:
            if json.load(r).get("app") == "photo-editor" and window:
                open_window()        # already running: just show it again
        return
    if "PE_PHOTOS" not in os.environ:
        PHOTOS.mkdir(exist_ok=True)
    if window:
        open_window()
        threading.Thread(target=quit_when_closed, args=(server,), daemon=True).start()
    server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(repr(e))
        raise

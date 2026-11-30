"""A preview picture for G-code sliced without a display.

OrcaSlicer draws its G-code thumbnails with the 3D view of its window. Run
from the command line it has no window, so the file it writes asks for
thumbnails in its settings and carries none, and the printer's screen shows
whatever picture it had before. This module draws the model itself (a small
software renderer, numpy and Pillow only) and writes the picture into the
G-code the way the slicer would have, where Moonraker and the printer's
screen look for it.

A missing picture never stops a print: every failure here is reported to the
caller as a reason, not raised.
"""
from __future__ import annotations

import base64
import io
import os
import re
import struct
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import numpy as np
from PIL import Image

DEFAULT_SIZES = ((32, 32), (64, 64), (160, 160), (256, 256))
RENDER_PX = 512            # drawn at this size, then scaled down to each thumbnail
AZIMUTH_DEG, ELEVATION_DEG = -35.0, 30.0
LIGHT = np.array([-0.35, 0.55, 0.75])
MARK = "; thumbnail begin"


class NoPicture(Exception):
    """The model could not be drawn; the message says why."""


def _read_stl(path: Path) -> np.ndarray:
    data = path.read_bytes()
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if len(data) == 84 + 50 * count and count:
            rec = np.frombuffer(data, dtype=np.dtype([("n", "<f4", 3), ("v", "<f4", (3, 3)), ("a", "<u2")]),
                                count=count, offset=84)
            return rec["v"].astype(np.float64)
    nums = re.findall(rb"vertex\s+(\S+)\s+(\S+)\s+(\S+)", data)
    if not nums or len(nums) % 3:
        raise NoPicture("not a readable STL file")
    return np.array(nums, dtype=np.float64).reshape(-1, 3, 3)


def _read_3mf(path: Path) -> np.ndarray:
    """Every mesh in the file's model parts, as stored: build transforms are not applied."""
    tris = []
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            if not name.lower().endswith(".model"):
                continue
            verts, faces = [], []
            for _, el in ET.iterparse(z.open(name)):
                tag = el.tag.rsplit("}", 1)[-1]
                if tag == "vertex":
                    verts.append((float(el.get("x")), float(el.get("y")), float(el.get("z"))))
                elif tag == "triangle":
                    faces.append((int(el.get("v1")), int(el.get("v2")), int(el.get("v3"))))
                elif tag == "mesh":
                    if verts and faces:
                        tris.append(np.array(verts)[np.array(faces)])
                    verts, faces = [], []
                    el.clear()
    if not tris:
        raise NoPicture("the 3MF file holds no mesh")
    return np.concatenate(tris)


def load_triangles(path: Path) -> np.ndarray:
    """The model as an (n, 3, 3) array of triangle corners."""
    kind = path.suffix.lower()
    if kind == ".stl":
        return _read_stl(path)
    if kind == ".3mf":
        return _read_3mf(path)
    raise NoPicture(f"no preview is drawn for {kind} models")


def _colour(text) -> tuple[int, int, int]:
    m = re.search(r"#([0-9a-fA-F]{6})", str(text or ""))
    rgb = tuple(int(m.group(1)[i:i + 2], 16) for i in (0, 2, 4)) if m else (110, 150, 200)
    # a black filament drawn black is a silhouette; lift it enough for shading to show
    return tuple(max(c, 60) for c in rgb)


def render(tris: np.ndarray, colour=None, px: int = RENDER_PX) -> Image.Image:
    """The model seen from the front, to one side and above, on a transparent background."""
    tris = tris[np.isfinite(tris).all(axis=(1, 2))]
    if not len(tris):
        raise NoPicture("the model has no triangles")
    a, e = np.radians(AZIMUTH_DEG), np.radians(ELEVATION_DEG)
    turn = np.array([[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]])
    # rows: screen right, screen up, towards the viewer
    view = np.array([[1, 0, 0], [0, np.sin(e), np.cos(e)], [0, -np.cos(e), np.sin(e)]]) @ turn
    p = tris @ view.T
    normal = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0])
    length = np.linalg.norm(normal, axis=1)
    keep = (length > 0) & (normal[:, 2] > 0)          # drop degenerate and back-facing triangles
    p, normal = p[keep], normal[keep] / length[keep, None]
    if not len(p):
        raise NoPicture("nothing of the model faces the viewer")
    light = LIGHT / np.linalg.norm(LIGHT)
    shade = 0.38 + 0.62 * np.clip(normal @ light, 0, 1)

    lo, hi = p[:, :, :2].min(axis=(0, 1)), p[:, :, :2].max(axis=(0, 1))
    span = max((hi - lo).max(), 1e-9)
    scale = (px * 0.90) / span
    offset = (px - (hi - lo) * scale) / 2
    sx = (p[:, :, 0] - lo[0]) * scale + offset[0]
    sy = px - ((p[:, :, 1] - lo[1]) * scale + offset[1])      # image rows grow downwards
    sz = p[:, :, 2]

    zbuf = np.full((px, px), -np.inf)
    lum = np.zeros((px, px))
    x0, x1 = np.floor(sx.min(axis=1)).astype(int), np.ceil(sx.max(axis=1)).astype(int)
    y0, y1 = np.floor(sy.min(axis=1)).astype(int), np.ceil(sy.max(axis=1)).astype(int)
    small = ((x1 - x0) <= 2) & ((y1 - y0) <= 2)

    # Triangles no bigger than a pixel or two are placed as points, all at once:
    # sorted far to near, so the nearest one is the last written to its pixel.
    if small.any():
        cx = np.clip(sx[small].mean(axis=1).astype(int), 0, px - 1)
        cy = np.clip(sy[small].mean(axis=1).astype(int), 0, px - 1)
        cz = sz[small].mean(axis=1)
        order = np.argsort(cz)
        zbuf[cy[order], cx[order]] = cz[order]
        lum[cy[order], cx[order]] = shade[small][order]

    for i in np.flatnonzero(~small):
        ax, bx, cx_ = sx[i]
        ay, by, cy_ = sy[i]
        area = (bx - ax) * (cy_ - ay) - (cx_ - ax) * (by - ay)
        if abs(area) < 1e-12:
            continue
        xa, xb = max(x0[i], 0), min(x1[i], px - 1)
        ya, yb = max(y0[i], 0), min(y1[i], px - 1)
        if xa > xb or ya > yb:
            continue
        gx = np.arange(xa, xb + 1) + 0.5
        gy = (np.arange(ya, yb + 1) + 0.5)[:, None]
        w0 = ((bx - gx) * (cy_ - gy) - (cx_ - gx) * (by - gy)) / area
        w1 = ((cx_ - gx) * (ay - gy) - (ax - gx) * (cy_ - gy)) / area
        w2 = 1.0 - w0 - w1
        depth = w0 * sz[i, 0] + w1 * sz[i, 1] + w2 * sz[i, 2]
        zwin = zbuf[ya:yb + 1, xa:xb + 1]
        hit = (w0 >= 0) & (w1 >= 0) & (w2 >= 0) & (depth > zwin)
        zwin[hit] = depth[hit]
        lum[ya:yb + 1, xa:xb + 1][hit] = shade[i]

    covered = np.isfinite(zbuf)
    rgba = np.zeros((px, px, 4), dtype=np.uint8)
    rgba[..., :3] = np.clip(lum[..., None] * np.array(_colour(colour)), 0, 255).astype(np.uint8)
    rgba[..., 3] = covered * 255
    return Image.fromarray(rgba, "RGBA")


def sizes_from_setting(text) -> list[tuple[int, int]]:
    """The sizes a G-code's own `thumbnails` setting asks for, e.g. '32x32/PNG, 160x160/PNG'."""
    found = [(int(w), int(h)) for w, h in re.findall(r"(\d+)\s*x\s*(\d+)", str(text or ""))]
    found = [s for s in dict.fromkeys(found) if 8 <= s[0] <= 1024 and 8 <= s[1] <= 1024]
    return found or list(DEFAULT_SIZES)


def block(picture: Image.Image, sizes) -> str:
    """The thumbnail comment block, in the form OrcaSlicer writes and Moonraker reads."""
    out = ["; THUMBNAIL_BLOCK_START"]
    for w, h in sizes:
        fitted = picture.copy()
        fitted.thumbnail((w, h), Image.LANCZOS)
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        canvas.paste(fitted, ((w - fitted.width) // 2, (h - fitted.height) // 2))
        raw = io.BytesIO()
        canvas.save(raw, "PNG", optimize=True)
        text = base64.b64encode(raw.getvalue()).decode()
        out += ["", f"{MARK} {w}x{h} {len(text)}"]
        out += ["; " + text[i:i + 78] for i in range(0, len(text), 78)]
        out += ["; thumbnail end"]
    out += ["", "; THUMBNAIL_BLOCK_END", ""]
    return "\n".join(out) + "\n"


def has_thumbnail(gcode: Path) -> bool:
    """Moonraker reads thumbnails from the start of the file only, so that is where to look."""
    with open(gcode, "rb") as f:
        return MARK.encode() in f.read(1024 * 1024)


def insert(gcode: Path, text: str) -> None:
    """Write the block after the G-code's header block (or at the top), replacing the file in one step."""
    tmp = gcode.with_name(gcode.name + ".thumb-tmp")
    placed = False
    try:
        with open(gcode, "rb") as src, open(tmp, "wb") as dst:
            first = src.read(64 * 1024)
            head, sep, rest = first.partition(b"; HEADER_BLOCK_END")
            if sep:
                line_end = rest.find(b"\n") + 1
                dst.write(head + sep + rest[:line_end] + b"\n" + text.encode() + rest[line_end:])
                placed = True
            else:
                dst.write(text.encode() + first)
                placed = True
            while chunk := src.read(4 * 1024 * 1024):
                dst.write(chunk)
        os.replace(tmp, gcode)
    finally:
        if tmp.exists():
            tmp.unlink()
    assert placed


def add_to_gcode(gcode: Path, model: Path, colour=None, sizes_setting=None) -> dict:
    """Draw `model` and put the picture into `gcode`. Returns {'added': bool, 'reason': str}."""
    try:
        if has_thumbnail(gcode):
            return {"added": False, "reason": "the G-code already has a thumbnail"}
        picture = render(load_triangles(model), colour)
        sizes = sizes_from_setting(sizes_setting)
        insert(gcode, block(picture, sizes))
        return {"added": True, "reason": "drawn from the model: " + ", ".join(f"{w}x{h}" for w, h in sizes)}
    except NoPicture as exc:
        return {"added": False, "reason": str(exc)}
    except Exception as exc:    # a preview is never worth a failed job
        return {"added": False, "reason": f"could not draw the preview: {type(exc).__name__}: {exc}"}

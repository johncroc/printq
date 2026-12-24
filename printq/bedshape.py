"""Bed height and bed outline by camera, from the shape of the bed alone.

The camera never moves, so an empty bed at a given height always covers the same part of the frame,
whatever plate is on it. A library holds one frame of the empty bed for every few millimetres of its
travel, taken in one sweep (`printq sweep`), and the frame with the bed out of view: the background.

A live frame is compared with the background block by block. A block counts as changed when its
texture no longer correlates with the background's or its brightness moved against the rest of the
frame; both tests ignore exposure and white balance, and neither knows the plate's colour. The changed
blocks that reach the bottom edge of the frame, where the bed enters, are the silhouette. The library
frame whose silhouette it fits gives the bed's height, and a silhouette that fits none of them is not
an empty bed: something stands above its edge, or the scene is not the one the library was taken in.

What this cannot see is a flat part lying inside the bed's outline, or a plate as dark as the chamber
behind it. The vision judge looks at the surface; this module answers "where is the bed" and "is its
outline the outline of an empty bed".
"""
from __future__ import annotations

import io
import json
from pathlib import Path

import numpy as np
from PIL import Image

from . import config

SIZE = (432, 240)  # frames are compared at this size
BLOCK = 8
GW, GH = SIZE[0] // BLOCK, SIZE[1] // BLOCK
BLOCKS = GW * GH

TEXTURE = 4.0      # a background block with less contrast than this has no texture to correlate
NCC_SAME = 0.8     # textured blocks at least this alike are the unchanged scene: exposure is read from them
NCC_CHANGED = 0.5
RATIO = 0.35       # log brightness change, relative to the unchanged scene, that marks a flat block
MIN_SCENE = 20     # unchanged textured blocks needed to call it the same chamber at all
ENTER = 10         # silhouette blocks below which the bed is not in view
FIT = 30           # blocks a silhouette may differ from a library one and still be that height ...
FIT_SHARE = 0.03   # ... plus this share of the library silhouette
TIE = 8            # library frames this close to the best fit are equally good: see Library.read
PROUD = 5          # silhouette blocks more than one block outside the library's that mean something stands there
SCENE = 250        # changed blocks away from the bed above which the chamber itself looks different


def _features(jpeg: bytes) -> tuple:
    a = np.asarray(Image.open(io.BytesIO(jpeg)).convert("RGB").resize(SIZE), dtype=float)
    cells = a.reshape(GH, BLOCK, GW, BLOCK, 3).transpose(0, 2, 1, 3, 4).reshape(GH, GW, BLOCK * BLOCK, 3)
    grey = cells.mean(axis=3)
    return grey - grey.mean(axis=2, keepdims=True), grey.std(axis=2), cells.mean(axis=2)


def changed(frame: tuple, background: tuple) -> np.ndarray | None:
    """Which blocks of the frame differ from the background, as a GH x GW grid of booleans.
    None when too little of the background is recognisable: dark, blocked, or another scene."""
    za, sa, ma = frame
    zb, sb, mb = background
    ncc = (za * zb).mean(axis=2) / (sa * sb + 1e-6)
    textured = sb > TEXTURE
    same = textured & (ncc > NCC_SAME)
    if same.sum() < MIN_SCENE:
        return None
    ratio = np.log(ma + 8) - np.log(mb + 8)
    shift = np.abs(ratio - np.median(ratio[same], axis=0)).max(axis=2)  # against the exposure of this frame
    return np.where(textured, (ncc < NCC_CHANGED) | (shift > 1.5 * RATIO), shift > RATIO)


def from_bottom(grid: np.ndarray) -> np.ndarray:
    """The changed blocks connected to the bottom edge of the frame: the bed, which enters there."""
    out = np.zeros_like(grid)
    todo = [(GH - 1, x) for x in range(GW) if grid[GH - 1, x]]
    while todo:
        y, x = todo.pop()
        if out[y, x]:
            continue
        out[y, x] = True
        for yy, xx in ((y + 1, x), (y - 1, x), (y, x + 1), (y, x - 1)):
            if 0 <= yy < GH and 0 <= xx < GW and grid[yy, xx] and not out[yy, xx]:
                todo.append((yy, xx))
    return out


def silhouette(jpeg: bytes, background: tuple) -> tuple[np.ndarray, int] | None:
    """(the bed's silhouette, changed blocks elsewhere), or None when the scene is not recognisable."""
    grid = changed(_features(jpeg), background)
    if grid is None:
        return None
    bed = from_bottom(grid)
    return bed, int((grid & ~bed).sum())


def _grown(shape: np.ndarray) -> np.ndarray:
    """The silhouette with one block added all round."""
    wide = np.pad(shape, 1)
    return np.logical_or.reduce([wide[1 + dy:1 + dy + GH, 1 + dx:1 + dx + GW] for dy in (-1, 0, 1) for dx in (-1, 0, 1)])


class LibraryError(ValueError):
    pass


def folder(cfg: dict) -> Path | None:
    """Where the printer's library is, if its configuration names one (inspect.library)."""
    name = cfg.get("inspect", {}).get("library")
    if not name:
        return None
    path = Path(name).expanduser()
    return path if path.is_absolute() else config.HOME / path


class Library:
    """One printer's clear-bed frames by height. Z is Klipper's: 0 with the bed at the nozzle, larger
    as the bed goes down."""

    def __init__(self, path: Path):
        try:
            index = json.loads((path / "index.json").read_text())
            self.path, self.id, self.step = path, index.get("made", ""), float(index.get("step") or 0)
            self.frames = sorted(((float(f["z"]), path / f["file"]) for f in index["frames"]), reverse=True)
            self.background = _features((path / index["background"]).read_bytes())
            self.shapes = []
            for z, file in self.frames:
                got = silhouette(file.read_bytes(), self.background)
                if got is None:
                    raise LibraryError(f"library frame {file.name} does not show the same chamber as its background")
                self.shapes.append((z, got[0]))
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
            raise LibraryError(f"bed library in {path} cannot be read: {exc}") from exc
        if len(self.frames) < 3:
            raise LibraryError(f"bed library in {path} holds {len(self.frames)} frames; that is not a sweep")
        visible = [z for z, shape in self.shapes if shape.sum() >= ENTER]
        if not visible:
            raise LibraryError(f"bed library in {path}: the bed is in view in none of its frames")
        self.enter_z = max(visible)       # the lowest bed position that shows
        self.top_z = self.frames[-1][0]   # the highest bed position the sweep reached
        self.bottom_z = self.frames[0][0]

    def read(self, jpeg: bytes, expect: float | None = None) -> dict:
        """Where the bed is in this frame.

        state 'below'    the bed is not in view: it is lower than `enter_z`
              'bed'      the silhouette is an empty bed's, at height `z`
              'unknown'  anything else, with the `reason`

        `expect` is the height the bed should be at by count of the raises. Near the top, frames a
        step apart can look alike; among library frames that fit equally well the one nearest
        `expect` is taken, and without it the highest bed (the cautious reading)."""
        try:
            got = silhouette(jpeg, self.background)
        except (OSError, ValueError) as exc:
            return {"state": "unknown", "reason": f"the frame cannot be read: {exc}"}
        if got is None:
            return {"state": "unknown", "reason": "the frame does not show the chamber the library was taken in "
                                                  "(dark, blocked or moved camera)"}
        bed, elsewhere = got
        area = int(bed.sum())
        out = {"area": area, "elsewhere": elsewhere}
        if elsewhere > SCENE:
            return {**out, "state": "unknown", "reason": f"{elsewhere} of {BLOCKS} blocks away from the bed differ from "
                                                         "the library's background: the toolhead or something else "
                                                         "in the chamber is not where it was"}
        if area < ENTER:
            return {**out, "state": "below"}
        fits = [(int((bed ^ shape).sum()), z, shape) for z, shape in self.shapes]
        best = min(f[0] for f in fits)
        near = [f for f in fits if f[0] <= best + TIE]
        off, z, shape = min(near, key=lambda f: abs(f[1] - expect) if expect is not None else f[1])
        # A bed a little higher or lower than the library frame moves its edge by a fraction of a block.
        # A silhouette that stands whole blocks above that edge has something on it.
        proud = int((bed & ~_grown(shape)).sum())
        out.update(z=z, off=off, above=int((bed & ~shape).sum()), missing=int((shape & ~bed).sum()), proud=proud)
        if off > FIT + FIT_SHARE * shape.sum() or proud >= PROUD:
            what = ("something stands outside it" if proud >= PROUD or out["above"] > out["missing"]
                    else "part of it is hidden or missing")
            return {**out, "state": "unknown",
                    "reason": f"the bed's outline fits no clear-bed frame in the library (nearest is Z={z:g}, "
                              f"{off} blocks apart: {what})"}
        return {**out, "state": "bed"}

    def frame(self, z: float) -> bytes:
        """The clear-bed frame taken nearest to this height."""
        return min(self.frames, key=lambda f: abs(f[0] - z))[1].read_bytes()


def load(cfg: dict) -> Library | None:
    """The printer's library, or None when it is not configured. A configured library that cannot be
    read is an error, never a silent return to the older check."""
    path = folder(cfg)
    return Library(path) if path else None


def write_index(path: Path, printer: str, made: str, step: float, frames: list[tuple[float, str]],
                background: str) -> None:
    (path / "index.json").write_text(json.dumps({
        "printer": printer, "made": made, "step": step, "background": background,
        "frames": [{"z": z, "file": file} for z, file in frames]}, indent=1))

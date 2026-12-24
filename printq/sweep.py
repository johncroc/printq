"""Make a printer's library of clear-bed frames: one frame for every few millimetres of bed travel.

    printq sweep ecc-2 --bed-is-empty

The bed must be empty and the operator present: this homes the printer, parks the toolhead where the
bed check parks it, lowers the bed to the bottom and brings it up in steps with a frame at each, to the
highest position the check ever takes it (inspect.top_z). The frames go to the folder named by
inspect.library, or $PRINTQ_HOME/library/<printer>; the last library is kept beside it.

Any plate will do: the check goes by the bed's outline, not its colour (bedshape). A plate as dark as
the chamber behind it shows no outline and makes a poor library.
"""
from __future__ import annotations

import shutil
import time
from pathlib import Path

from . import bedshape, config, jobs, moonraker


class SweepError(Exception):
    pass


def destination(cfg: dict) -> Path:
    return bedshape.folder(cfg) or config.HOME / "library" / cfg["name"]


def heights(bottom: float, top: float, step: float) -> list[float]:
    """Bottom to top, ending exactly at the top."""
    out, z = [], float(bottom)
    while z > top:
        out.append(round(z, 2))
        z -= step
    return [*out, float(top)]


def run(cfg: dict, bed_is_empty: bool, step: float = 5.0, say=print) -> Path:
    insp = cfg.get("inspect", {})
    name = cfg["name"]
    if insp.get("mode") != "raise_bed":
        raise SweepError(f"{name} is not a printer whose bed is raised for the check (inspect.mode)")
    if not bed_is_empty:
        raise SweepError("the sweep homes the printer and runs the bed through all of its travel. Clear the bed, "
                         "stay with the printer, and say so with --bed-is-empty")
    if step <= 0:
        raise SweepError("the step must be more than 0 mm")
    busy = [j["id"] for j in jobs.all_jobs() if j["printer"] == name
            and j["state"] in ("bed_ok", "uploaded", "awaiting_go", "printing")]
    if busy:
        raise SweepError(f"job {busy[0]} is running or being launched on {name}")
    live = moonraker.status(cfg)
    if not live["idle"]:
        raise SweepError(f"{name} is " + ("cooling down" if live.get("cooling") else live["state"]) + ", not idle")
    top = float(insp.get("top_z", 5))
    bottom = insp.get("sweep_bottom_z")
    if bottom is None:
        try:
            limits = moonraker.get(cfg, "/printer/objects/query?toolhead=axis_maximum")
            bottom = float(limits["status"]["toolhead"]["axis_maximum"][2]) - 1
        except (moonraker.PrinterError, KeyError, IndexError, TypeError, ValueError) as exc:
            raise SweepError(f"{name} does not say how far its bed travels ({exc}); set inspect.sweep_bottom_z") from exc
    zs = heights(float(bottom), top, step)
    park = insp["park_xy"]
    out = destination(cfg)
    work = out.with_name(out.name + ".new")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    if insp.get("light_on_gcode"):
        moonraker.gcode(cfg, insp["light_on_gcode"])
    say(f"homing {name} and parking the toolhead at X{park[0]} Y{park[1]}")
    moonraker.gcode(cfg, insp.get("sweep_home_gcode", "G28"), timeout=300)
    moonraker.gcode(cfg, f"G90\nG1 X{park[0]} Y{park[1]} F3000\nM400", timeout=120)
    frames = []
    for z in zs:
        moonraker.gcode(cfg, f"G90\nG1 Z{z:g} F600\nM400", timeout=300)
        time.sleep(insp.get("settle_sec", 2))
        file = f"z{z:g}.jpg"
        (work / file).write_bytes(moonraker.snapshot(cfg))
        frames.append((z, file))
        say(f"  Z={z:g}")
    made = time.strftime("%Y%m%d-%H%M%S")
    bedshape.write_index(work, name, made, step, frames, frames[0][1])
    try:
        lib = bedshape.Library(work)  # a library the check could not read is not kept
    except bedshape.LibraryError as exc:
        raise SweepError(f"{exc}. The frames are in {work}; the library in use is unchanged") from exc
    sizes = [int(shape.sum()) for _, shape in lib.shapes]
    if sizes[0] >= bedshape.ENTER:
        raise SweepError(f"the bed is already in view at the bottom (Z={zs[0]:g}), so there is no frame of the "
                         f"chamber without it. The frames are in {work}; the library in use is unchanged")
    shrinks = [zs[i] for i in range(1, len(sizes)) if sizes[i] < sizes[i - 1] - bedshape.TIE]
    if out.exists():
        out.rename(out.with_name(f"{out.name}.old-{made}"))
    work.rename(out)
    say(f"{len(frames)} frames in {out}. The bed comes into view at Z={lib.enter_z:g} and the sweep ends at Z={top:g}.")
    if shrinks:
        say(f"Look at the frames near Z={', '.join(f'{z:g}' for z in shrinks)}: the bed's outline got smaller as "
            "the bed came up there, which it should not.")
    if bedshape.folder(cfg) is None:
        say(f'The check does not use it yet: add "library": "{out}" to the inspect section of {name} in '
            f"{config.HOME / 'printers.json'}.")
    return out

"""Decide from the printer's camera whether the bed is clear.

Three possible answers, and only one of them permits a print:

    clear        the bed surface is in view and nothing is on it
    occupied     a part or other object is on the bed
    cannot_tell  anything else: camera down, dark frame, bed out of view,
                 the judge unsure or unreachable

On printers whose bed drops out of the camera's view after a print
(`inspect.mode: "raise_bed"`), the bed is raised in small steps with a look
between each, and only while the toolhead is known to be parked clear of the
bed. The camera decides when to stop: a bed that is out of view is far below
the gantry, so one more step is always safe while nothing is seen. The
reported Z is not what stops it, because a bed whose motors were released can
sink without Klipper noticing. The procedure never homes Z.

Where the printer has a library of clear-bed frames by height (bedshape, made by
`printq sweep`), the bed's height comes from its outline, whatever plate is on
it, and is cross-checked against the count of the raises. The bed then rises
all the way to the top of the library's travel, one judged frame per step, and
is clear only when every frame on the way was. The first frame judged to show
an object ends the check: nothing later overrules it but the operator.

Every frame is saved to the dataset directory with what each judge said of it
and what the check did next, so the frames can later train a dedicated
classifier (docs/training-your-own-model.md).
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
import urllib.request
from pathlib import Path
from typing import Literal

from . import bedlevel, bedshape, config, moonraker

VIEWS = ("bed_clear", "object", "bed_partial", "bed_not_visible", "unsure")
TOOLHEADS = ("parked", "elsewhere", "not_visible")
OBJECT_AT = ("none", "bottom_edge", "higher")

PROMPT = """{intro}
The print bed is the large flat plate. The toolhead, nozzle, gantry, belts, cables, lights and chamber
walls are parts of the printer, not objects on the bed.

Decide which of these the frame shows:
- "bed_clear": the bed's top surface is plainly in view, as much of it as the camera can show, and
  nothing is on it.
- "object": a printed part, a leftover skirt or brim, a tool, or any other loose object is on the bed,
  or is rising into view from below where the bed would be.
- "bed_partial": part of the bed surface is in view and nothing is on that part, but the bed sits too
  low for the whole of it to be seen.
- "bed_not_visible": the bed surface is not in view (for example it is too low), or only a thin edge
  of it is, and no object is visible either.
- "unsure": the frame is too dark, blurred or ambiguous to decide.

Also report "toolhead": {toolhead}

Also report "object_at", where the object is in the frame:
- "none": no object is seen.
- "bottom_edge": only its top is just entering at the bottom edge of the frame, far below the gantry.
- "higher": any other place, including an object lying on a bed surface that is in view.

{context}
A wrong "bed_clear" crashes the printer into a finished part, so choose it only when you are certain.
Thin, flat, same-colour parts are easy to miss: look for edges, outlines and shadows on the surface."""


INTRO = "This is a webcam frame from inside a 3D printer, taken before starting a new print."
INTRO_REF = """These are {count} webcam frames from inside the same 3D printer, from the same fixed camera.
{captions}
The last is the live frame, taken before starting a new print. Judge only the live frame."""
CAPTIONS = {
    "park": "a reference showing the toolhead at its park position, clear of the bed, with the bed "
            "lowered out of view.",
    "clear": "a reference showing this printer's own bed raised to inspection height and completely "
             "empty. That surface, its colour and its edges are the bed, not an object. When the bed is "
             "lower, less of it shows, down to only its rear corner entering at the bottom of the frame: "
             'that is still the bed ("bed_partial", or "bed_not_visible" while it is only a small part), '
             'never an "object". Answer "bed_clear" only when the live frame shows about as much of the '
             "bed as this reference does. Compare the bed surface with the reference and report anything "
             "on it that the reference does not show, however thin or flat, and wherever it lies, "
             "including at the corners and the edges of the frame.",
    "same": "a reference showing this printer's own bed, completely empty, at about the height it has in "
            "the live frame. Go by shape, not colour: the build plate may since have been swapped for one "
            "of another colour or finish, and that is not an object. However little of the bed shows, down "
            "to only its rear corner entering at the bottom of the frame, what the reference shows there "
            'is the bed ("bed_partial", or "bed_clear" once the reference shows the bed as high as it '
            'goes), never an "object". Report as an "object" anything the live frame shows on the bed, '
            "above its edges or rising into view that the reference does not show, however thin or flat, "
            "and wherever it lies, including at the corners and the edges of the frame. Marks left in the "
            "plate's coating by earlier prints, with no thickness and no shadow, are not objects.",
}
ORDINALS = ("The first", "The second")
TOOLHEAD = 'no park reference frame was given, so answer "not_visible".'
TOOLHEAD_REF = """compare the live frame with the park reference.
- "parked": the toolhead is in the same place in the live frame as in the reference.
- "elsewhere": the toolhead is visible but in a different place, however slightly.
- "not_visible": the toolhead cannot be found in the live frame."""


def _prompt(context: str, reference: dict | None) -> str:
    reference = reference or {}
    captions = "\n".join(f"{ORDINALS[n]} is {CAPTIONS[kind]}" for n, kind in enumerate(reference))
    intro = INTRO_REF.format(count=len(reference) + 1, captions=captions) if reference else INTRO
    return PROMPT.format(intro=intro, context=context,
                         toolhead=TOOLHEAD_REF if "park" in reference else TOOLHEAD)


def _images(jpeg: bytes, reference: dict | None) -> list[bytes]:
    return [*(reference or {}).values(), jpeg]


def _context(last_file: str, last_height: float | None) -> str:
    if not last_file:
        return ""
    size = f", about {last_height:g} mm tall" if last_height else ""
    return f"The last job printed here was '{last_file}'{size}; that is the object most likely to still be there."


def judge_claude(jpeg: bytes, context: str, reference: dict | None = None) -> dict:
    """Ask Claude. Any failure (no credentials, refusal, network) comes back as view='unsure'."""
    try:
        import anthropic
        from pydantic import BaseModel

        class Verdict(BaseModel):
            view: Literal["bed_clear", "object", "bed_partial", "bed_not_visible", "unsure"]
            toolhead: Literal["parked", "elsewhere", "not_visible"]
            object_at: Literal["none", "bottom_edge", "higher"]
            description: str

        key = config.env("PRINTQ_ANTHROPIC_API_KEY")
        if not key:
            return {"view": "unsure", "description": "no PRINTQ_ANTHROPIC_API_KEY set, so no vision judge"}
        # Explicit key and URL: the agent harness that launches this process points the standard
        # ANTHROPIC_* variables at the local model server, and the judge must not follow them there.
        client = anthropic.Anthropic(api_key=key, base_url="https://api.anthropic.com")
        response = client.messages.parse(
            model=config.VISION_MODEL,
            max_tokens=2000,
            messages=[{"role": "user", "content": [
                *({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                               "data": base64.standard_b64encode(image).decode()}}
                  for image in _images(jpeg, reference)),
                {"type": "text", "text": _prompt(context, reference)},
            ]}],
            output_format=Verdict,
        )
        # A refusal or truncated reply leaves parsed_output empty; that is an "unsure", never a "clear".
        if response.stop_reason != "end_turn" or response.parsed_output is None:
            return {"view": "unsure", "description": f"judge stopped with {response.stop_reason}"}
        return response.parsed_output.model_dump()
    except Exception as exc:  # noqa: BLE001 - fail safe: every error means "do not start"
        return {"view": "unsure", "description": f"vision judge unavailable: {type(exc).__name__}: {exc}"[:300]}


def judge_ollama(jpeg: bytes, context: str, model: str, reference: dict | None = None) -> dict:
    """Same question to a local vision model. Used in shadow mode: logged, never acted on."""
    schema = {"type": "object", "required": ["view", "toolhead", "object_at", "description"], "properties": {
        "object_at": {"type": "string", "enum": ["none", "bottom_edge", "higher"]},
        "view": {"type": "string", "enum": ["bed_clear", "object", "bed_partial", "bed_not_visible", "unsure"]},
        "toolhead": {"type": "string", "enum": ["parked", "elsewhere", "not_visible"]},
        "description": {"type": "string"}}}
    body = {"model": model, "stream": False, "think": False, "format": schema, "options": {"temperature": 0},
            "messages": [{"role": "user", "content": _prompt(context, reference),
                          "images": [base64.b64encode(image).decode()
                                     for image in _images(jpeg, reference)]}]}
    try:
        req = urllib.request.Request(config.OLLAMA_URL + "/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(json.load(r)["message"]["content"])
    except Exception as exc:  # noqa: BLE001
        return {"view": "unsure", "description": f"shadow judge failed: {exc}"[:200]}


def save_frame(printer: str, jpeg: bytes) -> Path:
    """Save a frame to the dataset directory. It is not in the dataset until `index_frame` lists it."""
    folder = config.DATASET / printer
    folder.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{stamp}.jpg"
    n = 1
    while path.exists():
        n += 1
        path = folder / f"{stamp}-{n}.jpg"
    path.write_bytes(jpeg)
    return path


def index_frame(printer: str, path: Path, row: dict) -> None:
    """Append a saved frame's row to the dataset index."""
    with open(config.DATASET / "index.jsonl", "a") as f:
        f.write(json.dumps({"frame": str(path.relative_to(config.DATASET)), "printer": printer,
                            "time": path.stem[:15], "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            **row}) + "\n")


def record(printer: str, jpeg: bytes, row: dict) -> Path:
    """Save a frame and append its row to the dataset index. Returns the frame path."""
    path = save_frame(printer, jpeg)
    index_frame(printer, path, row)
    return path


def judge(jpeg: bytes, context: str, model: str, reference: dict | None = None) -> dict:
    """Route to the configured judge: a Claude model id, 'ollama:<model>' for a local vision model,
    or 'fixed:<view>[:<toolhead>[:<object_at>]]' (always the same answer; for tests and dry runs only)."""
    if model.startswith("fixed:"):
        view, toolhead, object_at = (model.split(":", 1)[1].split(":") + ["", ""])[:3]
        return {"view": view, "toolhead": toolhead or "parked", "object_at": object_at or "higher",
                "description": "fixed test verdict"}
    if model.startswith("ollama:"):
        return judge_ollama(jpeg, context, model.split(":", 1)[1], reference)
    return judge_claude(jpeg, context, reference)


def _refs_id(reference: dict) -> str | None:
    """Short fingerprint of the reference frames in use. It changes when the camera is moved and the
    references are retaken, which marks where one consistent run of frames ends."""
    if not reference:
        return None
    h = hashlib.sha256()
    for kind in sorted(reference):
        h.update(reference[kind])
    return h.hexdigest()[:10]


def references(cfg: dict) -> dict:
    """The printer's reference frames, {"park": jpeg, "clear": jpeg}, for those that are configured:
    the toolhead at its park position, and the empty bed in view. A configured reference that cannot
    be read is an error, not a silent downgrade."""
    out = {}
    for kind in ("park", "clear"):
        name = cfg.get("inspect", {}).get(f"{kind}_reference")
        if name:
            path = Path(name).expanduser()
            out[kind] = (path if path.is_absolute() else config.HOME / path).read_bytes()
    return out


# What a frame really showed. "no_obstruction": the operator saw nothing in the way of raising the bed
# for a closer look (/raise); not a statement that the bed is clear.
LABELS = ("clear", "occupied", "no_obstruction")
# Where a label came from, strongest first. The operator looked at the bed; the machine knows a print
# just finished on it; a print that ran to the end on a bed judged clear is only indirect evidence.
SOURCES = ("operator", "print_end", "print_completed")


def label(printer: str, value: str, source: str, *, check: str | None = None, frame: str | None = None,
          job: str = "", judged: str | None = None, note: str = "") -> None:
    """Record what the bed really was: for every frame of one bed check (`check`), or for one frame.
    Appended to dataset/labels.jsonl; a later row for the same check or frame replaces an earlier one.
    `judged` is the verdict the judge gave, so that its mistakes can be counted and trained on."""
    if value not in LABELS or source not in SOURCES or not (check or frame):
        raise ValueError(f"not a label: {value!r} from {source!r}")
    if frame:
        try:
            frame = str(Path(frame).relative_to(config.DATASET))
        except ValueError:
            pass
    config.DATASET.mkdir(parents=True, exist_ok=True)
    with open(config.DATASET / "labels.jsonl", "a") as f:
        f.write(json.dumps({"time": time.strftime("%Y%m%d-%H%M%S"),
                            "t": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "printer": printer, "label": value,
                            "source": source, "check": check, "frame": frame, "job": job, "judged": judged,
                            "note": note}) + "\n")


def label_check(printer: str, bed: dict | None, value: str, source: str, job: str = "", note: str = "") -> bool:
    """Label the bed check a job last had (its `bed` record). False when there was no camera look to label."""
    bed = bed or {}
    if not (bed.get("check") or bed.get("frame")):
        return False
    label(printer, value, source, check=bed.get("check"), frame=bed.get("frame"), job=job,
          judged=bed.get("judged", bed.get("verdict")), note=note)
    return True


def _rows(name: str) -> list[dict]:
    path = config.DATASET / name
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def manifest() -> list[dict]:
    """Every saved frame with the label that applies to it (None when nobody has said). One row per frame:
    the training package. `group` is what to split on: frames of one check are near-duplicates."""
    by_check, by_frame = {}, {}
    for row in _rows("labels.jsonl"):
        if row.get("check"):
            by_check[row["check"]] = row
        elif row.get("frame"):
            by_frame[row["frame"]] = row
    out = []
    for r in _rows("index.jsonl"):
        lab = by_frame.get(r["frame"]) or by_check.get(r.get("check")) or {}
        if not lab and r.get("label_hint"):  # frames saved before labels.jsonl existed
            lab = {"label": r["label_hint"], "source": "print_end"}
        out.append({"frame": r["frame"], "printer": r["printer"], "time": r["time"], "t": r.get("t"),
                    "group": r.get("check") or r["frame"], "label": lab.get("label"),
                    "label_source": lab.get("source"), "judge_view": r.get("view"),
                    "judge_object_at": r.get("object_at"), "toolhead": r.get("toolhead"),
                    "judge": r.get("judge"), "outcome": r.get("outcome"),
                    "shape": (r.get("shape") or {}).get("state"), "shape_z": (r.get("shape") or {}).get("z"),
                    "z_counted": r.get("z_counted"), "library": r.get("library"),
                    "bed_row": r.get("bed_row"), "bed_target_row": r.get("bed_target"), "step": r.get("step"),
                    "x": r.get("x"), "y": r.get("y"), "z": r.get("z"), "z_assumed": r.get("z_assumed"),
                    "homed": r.get("homed"), "last_file": r.get("last_file"),
                    "last_height": r.get("last_height"), "refs": r.get("refs"), "job": r.get("job"),
                    "description": r.get("description")})
    return out


def dataset_report() -> str:
    rows = manifest()
    lines = [f"{len(rows)} frames in {config.DATASET}"]
    for name in sorted({r["printer"] for r in rows}):
        mine = [r for r in rows if r["printer"] == name]
        lines.append(f"{name}: {len(mine)} frames, {len({r['group'] for r in mine})} checks")
        for value in LABELS:
            got = [r for r in mine if r["label"] == value]
            by = ", ".join(f"{src} {n}" for src in SOURCES if (n := sum(r["label_source"] == src for r in got)))
            lines.append(f"  {value}: {len(got)} frames in {len({r['group'] for r in got})} checks"
                         + (f" ({by})" if by else ""))
        lines.append(f"  unlabelled: {sum(r['label'] is None for r in mine)}")
        wrong = {r["group"] for r in mine if r["label_source"] == "operator" and r["label"] == "clear"
                 and r["judge_view"] in ("object", "unsure")}
        missed = {r["group"] for r in mine if r["label_source"] == "operator" and r["label"] == "occupied"
                  and r["judge_view"] == "bed_clear"}
        lines.append(f"  judge corrected by you: {len(wrong)} false alarms, {len(missed)} false clears")
    return "\n".join(lines)


def look(cfg: dict, context: str, extra: dict, lib: bedshape.Library | None = None,
         expect: float | None = None) -> dict:
    """Take one frame, judge it, measure it, save it.
    Returns {view, description, frame, toolhead, object_at, row, target, shape, entry}. `row` is where
    the bed's far edge sits in the frame and `target` where it sits at inspection height (bedlevel);
    both None when the printer has no pair of reference frames. With a library, `shape` is its reading
    of the frame (bedshape.Library.read) and the judge is shown the library's clear bed at that height
    instead of the one clear reference. `entry` is the frame's row for the dataset index, which the
    caller writes once it knows what it did about the frame. An object whose place is not reported
    counts as "higher": the answer that permits no further motion."""
    blind = {"view": "unsure", "frame": None, "toolhead": "not_visible", "object_at": "higher",
             "row": None, "target": None, "shape": None, "entry": None}
    try:
        jpeg = moonraker.snapshot(cfg)
        reference = references(cfg)
        shape = row = target = None
        if lib:
            shape = lib.read(jpeg, expect)
            reference.pop("clear", None)
            if "z" in shape:
                reference["same"] = lib.frame(shape["z"])
        else:
            gauge = bedlevel.Gauge(reference)
            row, target = gauge.row(jpeg), gauge.target
    except (moonraker.PrinterError, OSError, ValueError) as exc:
        return {**blind, "description": f"no usable camera frame or reference frame: {exc}"}
    verdict = judge(jpeg, context, config.VISION_MODEL, reference)
    view = verdict.get("view") if verdict.get("view") in VIEWS else "unsure"
    toolhead = verdict.get("toolhead") if verdict.get("toolhead") in TOOLHEADS else "not_visible"
    object_at = verdict.get("object_at") if verdict.get("object_at") in OBJECT_AT else "higher"
    row_ = {"judge": config.VISION_MODEL, "view": view, "toolhead": toolhead if "park" in reference else None,
            "object_at": object_at if view == "object" else None, "bed_row": row,
            "bed_target": target, "refs": _refs_id(reference),
            "description": verdict.get("description", ""), **extra}
    if lib:
        row_.update(shape=shape, library=lib.id, z_counted=expect)
    if config.SHADOW_VISION_MODEL:
        shadow = judge(jpeg, context, config.SHADOW_VISION_MODEL, reference)
        row_["shadow"] = {"judge": config.SHADOW_VISION_MODEL, "view": shadow.get("view"),
                          "toolhead": shadow.get("toolhead") if "park" in reference else None}
    return {"view": view, "description": row_["description"], "frame": save_frame(cfg["name"], jpeg),
            "toolhead": toolhead, "object_at": object_at, "row": row, "target": target, "shape": shape,
            "entry": row_}


def _near(pos: list, xy: list, tol: float = 1.0) -> bool:
    return abs(pos[0] - xy[0]) <= tol and abs(pos[1] - xy[1]) <= tol


NOMINAL_Z = 250.0  # what Klipper is told when the real Z is unknown: only there to make the raises legal
VOUCHES = ("no_obstruction", "clear")


def check(cfg: dict, job_id: str = "", vouched: str = "") -> dict:
    """Run the bed check for one printer. Returns {verdict, reason, frame, steps, check, judged, z}.

    `vouched` is what the operator said of the frame the last check stopped on, and it covers the
    first frame of this one, which shows the same bed: "no_obstruction" (/raise) lets the bed come up
    one step past a frame judged an object or unsure, and "clear" (/clear) does the same and, with the
    bed already as high as it goes, is the verdict. Every later frame is judged afresh."""
    st = moonraker.status(cfg)
    if not st["idle"]:
        return {"verdict": "cannot_tell", "reason": f"printer is {st['state']}, not idle", "frame": None, "steps": 0}
    height = moonraker.last_object_height(cfg, st["file"])
    context = _context(st["file"], height)
    insp = cfg.get("inspect", {"mode": "static"})
    raising = insp.get("mode") == "raise_bed"
    step = insp.get("step", 10)
    try:
        lib = bedshape.load(cfg) if raising else None
    except bedshape.LibraryError as exc:
        return {"verdict": "cannot_tell", "reason": str(exc), "frame": None, "steps": 0}
    if insp.get("light_on_gcode"):
        # A dark chamber cannot be judged. The operator allows the light to be switched on for any check.
        try:
            moonraker.gcode(cfg, insp["light_on_gcode"])
        except moonraker.PrinterError:
            pass  # the frame will say whether there is light
    frame, steps, placed, assumed = None, 0, False, False
    sighting, confirms = "", 0  # an object first seen entering at the bottom edge, and the raises spent on it
    last_row, stride = None, 0.0  # the bed's far edge in the previous frame, and how far one raise moved it
    vouch = vouched if vouched in VOUCHES else ""
    anchor = None        # library mode, Z unknown: (height the outline first gave, raises made by then)
    unseen = 0           # library mode: raises made with the bed still out of view
    parked_seen = False  # library mode: the camera has shown the toolhead at its park position
    z_est = None         # library mode: the bed's height, the lower of outline and count
    pending = None       # the last frame, until what was done about it is written to the index

    check_id = f"{cfg['name']}-{time.strftime('%Y%m%d-%H%M%S')}"  # ties this check's frames together

    def log(outcome: str) -> None:
        nonlocal pending
        if pending:
            index_frame(cfg["name"], pending["frame"], {**pending["entry"], "outcome": outcome})
        pending = None

    def result(verdict: str, reason: str) -> dict:
        judged = verdict
        if sighting and verdict == "cannot_tell":
            # An object was seen and the confirming look could not be had: the sighting stands.
            verdict, reason = "occupied", f"{sighting} (could not confirm it closer: {reason})"
        log(verdict)
        if assumed:
            # Z was only a placeholder for the relative raises. Release the motors so Klipper forgets
            # it: nothing may later trust that number, and the next print homes properly anyway.
            moonraker.gcode(cfg, "M84")
        return {"verdict": verdict, "reason": reason, "frame": str(frame) if frame else None, "steps": steps,
                "check": check_id, "judged": judged, "z": z_est}

    try:
        while True:
            now = moonraker.status(cfg)
            pos = now["position"]
            real = not assumed and "z" in now["homed_axes"]  # Klipper knows where the bed is
            counted = None
            if lib:
                counted = pos[2] if real else anchor[0] - step * (steps - anchor[1]) if anchor else None
            seen = look(cfg, context, {"job": job_id, "x": pos[0], "y": pos[1], "z": pos[2],
                                       "homed": now["homed_axes"], "last_file": st["file"], "z_assumed": assumed,
                                       "check": check_id, "step": steps, "last_height": height}, lib, counted)
            view, description, toolhead = seen["view"], seen["description"], seen["toolhead"]
            frame = seen["frame"] or frame
            pending = seen if seen["frame"] else None
            how = "raise"
            target = seen["target"]

            if lib:
                # Height by outline. The count of the raises has to agree with it: a part standing
                # above the bed's edge, or a bed that did not move, shows up as a disagreement.
                shape = seen["shape"] or {"state": "unknown", "reason": description}
                top = insp.get("top_z", 5)
                if vouch and shape["state"] == "unknown" and "z" in shape:
                    # The chamber is the known one and only the bed's outline fits nothing. The operator
                    # looked at this bed and saw nothing in the way: take the nearest height, which the
                    # count still has to agree with, and let the raise go ahead on their word.
                    shape = {**shape, "state": "bed"}
                    how = f"raise (the operator saw {vouch.replace('_', ' ')} in the last check's photo)"
                if shape["state"] == "unknown":
                    return result("cannot_tell", shape["reason"])
                if shape["state"] == "below":
                    if anchor or (real and pos[2] < lib.enter_z - 2 * step):
                        return result("cannot_tell", f"by count the bed is at Z={counted:g} and should be in view, "
                                                     "but the frame shows no bed")
                    z_est = None
                else:
                    if counted is not None and abs(shape["z"] - counted) > insp.get("height_tolerance", 12):
                        return result("cannot_tell", f"the bed's outline is the one it has at Z={shape['z']:g}, but "
                                                     f"by count it is at Z={counted:g}")
                    if not real and anchor is None:
                        anchor = (shape["z"], steps)
                    z_est = min(shape["z"], counted if counted is not None else shape["z"])
                # The outline is read to the nearest library frame, so the bed may be half a library step
                # higher than it says: the last raise is given up that much early.
                at_top = z_est is not None and z_est - step < top + lib.step / 2
                if vouch and view in ("object", "unsure") and (not at_top or vouch == "clear"):
                    how = f"raise (the operator saw {vouch.replace('_', ' ')} in the last check's photo)"
                    view, description = "bed_partial", f"the operator called the bed in this state {vouch} " \
                                                       f"(the judge: {description})"
                if view == "unsure":
                    return result("cannot_tell", description)
                if view == "object":
                    return result("occupied", description)
                if at_top:
                    if view in ("bed_clear", "bed_partial"):
                        return result("clear", description)
                    return result("cannot_tell", f"the bed is as high as it is taken (Z={z_est:g}) but was judged "
                                                 f"'{view}', not clear: {description}")
            else:
                if vouch and view in ("object", "unsure"):
                    how = f"raise (the operator saw {vouch.replace('_', ' ')} in the last check's photo)"
                    view = "bed_clear" if vouch == "clear" else "bed_partial"
                    description = f"the operator called the bed in this state {vouch} (the judge: {description})"
                # Bed height by camera, where the printer has reference frames. The bed is at inspection
                # height once its far edge is within one raise of where the clear reference has it; it
                # never goes past.
                row = seen["row"]
                if row is not None and last_row is not None and steps:
                    stride = max(stride, last_row - row)
                last_row = row if row is not None else last_row
                at_height = target is not None and row is not None \
                    and row - max(1.5 * stride, insp.get("stop_margin", 0.06)) <= target

                if view == "bed_clear" and raising and target is not None and not at_height:
                    view = "bed_partial"  # nothing seen so far, but more of the bed shows from higher up
                if view == "bed_clear" and not sighting:  # a sighting is never overruled by a later frame
                    return result("clear", description)
                if view == "object":
                    # A top just entering at the bottom edge is far below the gantry. With the toolhead
                    # parked the bed may come up a little more for a better look before the verdict;
                    # anywhere else in the frame, or once the confirming raises are spent, the verdict is
                    # immediate.
                    if not raising or seen["object_at"] != "bottom_edge" or at_height \
                            or confirms >= insp.get("object_confirm_steps", 1):
                        return result("occupied", description)
                    sighting, confirms = description, confirms + 1
                elif sighting:
                    return result("occupied", f"{sighting} (the next frame was judged '{view}': {description})")
                elif view == "unsure" or not raising:
                    return result("cannot_tell", description)
                elif at_height:
                    return result("cannot_tell", f"the bed is at inspection height but was judged '{view}', not "
                                                 f"clear: {description}")

            # The bed is not yet as high as it goes and nothing is in the way. Raise it one step, if
            # every guard allows it.
            park, plan, z = insp["park_xy"], None, pos[2]
            if not placed and "z" not in now["homed_axes"]:
                # Motors were released after the last print. The bed may be raised only once the toolhead
                # is known to be at the park position, clear of the bed. Klipper's Z is whatever it last
                # knew; the bed may have sunk or been moved by hand since, so that number is worth nothing
                # and Klipper is given a placeholder instead.
                if _near(pos, park):
                    plan = "tell"
                elif "also_from_xy" in insp and _near(pos, insp["also_from_xy"]) \
                        and "x" in now["homed_axes"] and "y" in now["homed_axes"]:
                    plan = "move"
                elif insp.get("unknown_position") == "home_xy" and not now["homed_axes"]:
                    # Klipper restarted and knows nothing. Homing X and Y proves where the toolhead is
                    # without moving the bed towards it.
                    plan = "home"
                else:
                    return result("cannot_tell",
                                  f"toolhead reads {pos[:2]}, not the known park position, so not moving the bed")
                if target is None and not lib:
                    # Neither Klipper nor the camera can say how high the bed is: nothing would stop the
                    # raise at the top but the judge alone.
                    return result("cannot_tell", "the bed's height is unknown (motors were released) and this "
                                                 "printer has no park_reference and clear_reference frames to "
                                                 "measure it by camera, so not moving the bed")
                z = NOMINAL_Z
            if plan in ("home", "move"):
                # The toolhead is about to be put at the park position, so where the camera shows it now
                # says nothing. Park it without moving the bed, then look again: the camera has to confirm
                # the park before the first raise.
                log("parked the toolhead")
                if plan == "home":
                    moonraker.gcode(cfg, insp.get("home_xy_gcode", "G28 X Y"))
                moonraker.gcode(cfg, f"G90\nG1 X{park[0]} Y{park[1]} F3000\nM400")
                moonraker.gcode(cfg, f"SET_KINEMATIC_POSITION X={park[0]} Y={park[1]} Z={NOMINAL_Z:g}")
                assumed = placed = True
                time.sleep(insp.get("settle_sec", 2))
                continue
            # The toolhead is looked for in every frame; with a library, where only the bed moves from
            # here on, once is enough.
            if insp.get("park_reference") and toolhead != "parked" and not (lib and parked_seen):
                return result("cannot_tell", f"the camera does not show the toolhead at its park position "
                                             f"(it reads as '{toolhead}'; Klipper has it at X{pos[0]:g} Y{pos[1]:g}, "
                                             f"homed '{now['homed_axes']}'), so not moving the bed")
            parked_seen = True
            # With the toolhead off the bed nothing is above a part that rises with it: while the camera
            # sees nothing coming, one more step is always safe. The camera decides when to stop. A Z that
            # Klipper really knows adds two limits of its own.
            if lib:
                if z_est is None:
                    # Out of view, the only thing counted is how long that may last: the library knows
                    # how far below the frame the bed can be. A camera that shows one old frame for
                    # ever must not take the bed to the top.
                    unseen += 1
                    if unseen > (lib.bottom_z - lib.enter_z) / step + 2:
                        return result("cannot_tell", f"the bed has not come into view after {unseen - 1} raises; "
                                                     "by the library it should have")
            elif not (assumed or plan):
                floor = insp.get("stop_z", 1)
                if height is not None:
                    floor = max(floor, height + insp.get("object_margin", 20))
                if z - step < floor:
                    return result("cannot_tell", f"bed not judged clear at Z={z:g}; not raising it past Z={floor:g}")
            if steps >= insp.get("max_steps", 26):
                return result("cannot_tell", f"bed still not at inspection height after {steps} raises")
            if plan:
                assumed = True
            if plan or (assumed and z - step < 5):
                moonraker.gcode(cfg, f"SET_KINEMATIC_POSITION X={park[0]} Y={park[1]} Z={NOMINAL_Z:g}")
            placed = True
            log(how)
            vouch = ""  # it covered the frame the bed has now moved on from
            moonraker.gcode(cfg, f"G91\nG1 Z-{step} F600\nG90\nM400")
            steps += 1
            time.sleep(insp.get("settle_sec", 2))
    finally:
        log("error")

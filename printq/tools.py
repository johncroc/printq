"""The tools an agent may call, and the gates inside them.

This module is the safety boundary of the whole system. The agent that
drives a job is a small local language model; it may call these tools in any
order with any arguments. Each tool therefore checks for itself that the job
is in the right state and that the physical preconditions hold *now*, and
refuses with a plain-language reason otherwise. Nothing the model says can
start a print: only `start_job` can, and only after its own checks pass.

Every tool returns a JSON-serialisable dict. Refusals are {"refused": reason}.
"""
from __future__ import annotations

import time
from pathlib import Path

import shutil

from . import bedcheck, config, jobs, moonraker, notify, order, slicer, sessions

IDLE_HINT = "Stop here; the queue will run the launch again when the printer is idle."


def _gcode_name(t: dict) -> str:
    return f"printq_{t['id']}.gcode"


def _macro(t: dict) -> bool:
    return t.get("kind") == "macro"


def _summary(t: dict, report: dict) -> str:
    if _macro(t):
        lines = t["gcode"]
        shown = "; ".join(lines[:4]) + (f"; and {len(lines) - 4} more" if len(lines) > 4 else "")
        bed = "runs after the bed check" if t["bed"] == "clear" else "runs with whatever is on the bed"
        return f"{t['title']} for {t['printer']}: macro job, {bed}\n{shown}"
    e = report["estimate"]
    return (f"{t['title']} for {t['printer']}: {e['filament_g']:.1f} g / {e['filament_mm'] / 1000:.2f} m, "
            f"{e['time']}, {e['layers']} layers, {e.get('height_mm', '?')} mm tall")


def get_job(job_id: str) -> dict:
    """The job's ticket (what to print, where, with which settings, and the designer's notes) and its state."""
    return {"ticket": jobs.ticket(job_id), "state": jobs.state(job_id)}


def slice_job(job_id: str) -> dict:
    """Slice the job's model with the ticket's presets and overrides, then verify the G-code against the ticket.
    Returns OrcaSlicer's filament and time estimate. Allowed while the job is 'submitted'."""
    st = jobs.state(job_id)
    if st["state"] != "submitted":
        return {"refused": f"job is '{st['state']}'; slicing happens only from 'submitted'"}
    t = jobs.ticket(job_id)
    if _macro(t):
        jobs.transition(job_id, "sliced", slice_report={"ok": True, "macro": True})
        return {"sliced": True, "summary": _summary(t, {}), "next": "a macro job has nothing to slice; go on to "
                "printer_status and announce_job"}
    if t.get("kind") == "gcode":
        return _take_gcode(job_id, t)
    if jobs.sha256(Path(t["model"])) != t["model_sha256"]:
        return {"refused": "the model file changed after the design was approved; escalate"}
    report = slicer.slice_ticket(t, jobs.job_dir(job_id) / "slice")
    if not report["ok"]:
        jobs.update(job_id, slice_report=report)
        return {"sliced": False, "problems": report["problems"],
                "next": "these are not fixable from here; call escalate with the problems"}
    jobs.transition(job_id, "sliced", slice_report=report)
    return {"sliced": True, "summary": _summary(t, report), "estimate": report["estimate"],
            "settings": report["settings"], "warnings": report["warnings"]}


def _take_gcode(job_id: str, t: dict) -> dict:
    """A job that arrives already sliced: nothing to slice, but the same questions are asked of the file.
    Is it the file that was submitted, does it carry the slicer's estimate, is it for this printer?"""
    source = Path(t["file"])
    if not source.is_file() or jobs.sha256(source) != t["file_sha256"]:
        return {"refused": "the G-code file changed or disappeared after it was submitted; escalate"}
    workdir = jobs.job_dir(job_id) / "slice"
    workdir.mkdir(exist_ok=True)
    gcode = workdir / "plate_1.gcode"
    shutil.copyfile(source, gcode)
    summary, used = slicer.read_gcode(gcode)
    problems = [f"G-code has no '{f}' line (is it from OrcaSlicer?)" for f in ("filament_g", "time", "layers")
                if f not in summary]
    summary.setdefault("filament_mm", 0.0)
    model = config.printer(t["printer"]).get("gcode_printer_model")
    if model and model.lower() not in (used.get("printer_model") or "").lower():
        problems.append(f"the file was sliced for '{used.get('printer_model')}', and {t['printer']} is a {model}")
    sliced_for = slicer._norm(used.get("filament_type", "")).split(",")[0].split(";")[0]
    if t.get("material") and sliced_for.upper() != t["material"].upper():
        problems.append(f"ticket material {t['material']} but the file was sliced for {sliced_for}")
    report = {"ok": not problems, "problems": problems, "warnings": [], "gcode": str(gcode), "estimate": summary,
              "checked_settings": {}, "presliced": True,
              "settings": {k: used.get(k) for k in slicer.SHOWN_SETTINGS}}
    if problems:
        jobs.update(job_id, slice_report=report)
        return {"sliced": False, "problems": problems,
                "next": "these are not fixable from here; call escalate with the problems"}
    jobs.transition(job_id, "sliced", slice_report=report)
    return {"sliced": True, "summary": _summary(t, report), "estimate": summary, "settings": report["settings"],
            "warnings": [], "next": "this job arrived already sliced; go on to printer_status and announce_job"}


def spool_problem(job_id: str, live_spool) -> str | None:
    """Why the loaded spool does not suit the job, or None. The material must always match. The exact
    filament must match too, unless the operator vouched with /go: then what is loaded is what they want."""
    t, st = jobs.ticket(job_id), jobs.state(job_id)
    fid, material = order.needs(t)
    if isinstance(live_spool, dict):
        have = (live_spool.get("material") or "").upper()
        if material and have and have != material:
            return f"loaded spool {live_spool['id']} is {live_spool['material']}, the job needs {t['material']}"
        if fid is not None and live_spool.get("filament_id") != fid and st.get("vouched_until", 0) <= time.time():
            return (f"loaded spool {live_spool['id']} is {live_spool.get('vendor', '')} {live_spool.get('name', '')}"
                    f", the job needs {order.describe(t)}").replace("  ", " ")
    return None


def printer_status(printer: str) -> dict:
    """Live state of a printer: idle or printing, current file, temperatures, and the loaded spool
    (material and metres left) when Spoolman is configured."""
    try:
        return moonraker.status(config.printer(printer))
    except (moonraker.PrinterError, config.ConfigError) as exc:
        return {"printer": printer, "reachable": False, "error": str(exc)}


def announce_job(job_id: str, note: str = "") -> dict:
    """Tell the operator the job is in the queue. The message always carries the slicer's estimate; `note` is
    one or two sentences of your own (spool too short, printer busy until when, warnings). Allowed from 'sliced'."""
    st = jobs.state(job_id)
    if st["state"] != "sliced":
        return {"refused": f"job is '{st['state']}'; announce comes right after a successful slice"}
    t = jobs.ticket(job_id)
    text = f"🧾 Queued [{job_id}]\n{_summary(t, st['slice_report'])}"
    if note.strip():
        text += f"\n{note.strip()[:600]}"
    text += f"\n/hold_{job_id} to keep it from starting, /drop_{job_id} to remove it."
    notify.send(text, printer=t["printer"])
    jobs.transition(job_id, "queued")
    return {"announced": True, "next": "prepare is complete; stop here"}


MAX_CHECKS = 50  # camera checks kept per job for the operator's labels
UNTIL_TOLD = 10 * 365 * 86400  # seconds: a job that waits for the operator's word, not for a time


def _raises(cfg: dict) -> bool:
    return cfg.get("inspect", {}).get("mode") == "raise_bed"


def remember_message(job_id: str, n: int, message: str) -> None:
    """Note that Telegram message `message` ("chat:message_id") showed bed check `n` of the job, so that a
    reply to it labels that check."""
    checks = list(jobs.state(job_id).get("bed_checks") or [])
    for c in checks:
        if c.get("n") == n:
            c["messages"] = [*c.get("messages", []), message]
    jobs.update(job_id, bed_checks=checks)


def find_check(job_id: str, number: str = "", reply: str = "") -> tuple[str, dict | None, str]:
    """The bed check an operator's label is about: the one numbered `number`, else the one the replied-to
    message showed, else the job's latest. Returns (job id, check or None, how it was chosen). With no
    job id, a reply finds the job by itself."""
    if reply:
        for j in jobs.all_jobs():
            if job_id and j["id"] != job_id:
                continue
            for c in j.get("bed_checks") or []:
                if reply in c.get("messages", []):
                    if number and str(c.get("n")) != number:
                        break
                    return j["id"], c, f"check {c['n']}, the photo replied to"
    if not job_id:
        return "", None, ""
    st = jobs.state(job_id)
    if number:
        c = next((c for c in st.get("bed_checks") or [] if str(c.get("n")) == number), None)
        return job_id, c, f"check {number}" if c else ""
    bed = st.get("bed") or {}
    return job_id, bed, f"check {bed['n']}, the latest" if bed.get("n") else "the latest check"


def check_bed(job_id: str) -> dict:
    """Look at the printer's bed through its camera (moving the bed into view where the printer needs that).
    Returns verdict 'clear', 'occupied' or 'cannot_tell'. Allowed from 'queued' while the printer is idle."""
    st = jobs.state(job_id)
    if st["state"] != "queued":
        return {"refused": f"job is '{st['state']}'; the bed check runs from 'queued'"}
    if st.get("held"):
        return {"refused": "the operator put this job on hold"}
    t = jobs.ticket(job_id)
    cfg = config.printer(t["printer"])
    ahead = [j["id"] for j in jobs.active(t["printer"])
             if j["id"] != job_id and j["state"] in ("bed_ok", "uploaded", "awaiting_go")]
    if ahead:
        return {"refused": f"job {ahead[0]} is already being launched on {t['printer']}. {IDLE_HINT}"}
    try:
        if _macro(t) and t["bed"] == "any":
            if not moonraker.status(cfg)["idle"]:
                return {"refused": f"printer is not idle. {IDLE_HINT}"}
            jobs.transition(job_id, "bed_ok", bed={"verdict": "not_needed", "time": time.time(),
                                                   "reason": "this job does not need a clear bed"})
            return {"verdict": "not_needed", "reason": "this job does not need a clear bed", "next": "upload_job"}
        if st.get("vouched_until", 0) > time.time():
            if not moonraker.status(cfg)["idle"]:
                return {"refused": f"printer is not idle. {IDLE_HINT}"}
            jobs.transition(job_id, "bed_ok", bed={"verdict": "clear", "reason": "operator vouched", "time": time.time()})
            return {"verdict": "clear", "reason": "the operator vouched for the bed with /go", "next": "upload_job"}
        if not moonraker.status(cfg)["idle"]:
            return {"refused": f"printer is not idle. {IDLE_HINT}"}
        # What the operator said of the photo the last check stopped on (/raise, /clear) covers the first
        # frame of this one, once.
        said = st.get("frame_ok") or {}
        if said:
            jobs.update(job_id, frame_ok=None)
        result = bedcheck.check(cfg, job_id, said.get("kind", "") if said.get("until", 0) > time.time() else "")
    except moonraker.PrinterError as exc:
        return {"refused": f"printer unreachable: {exc}. {IDLE_HINT}"}
    result["time"] = time.time()
    # Every camera look is kept, numbered from 1, so that the operator's /clear or /occupied can name the
    # one whose photo they saw: the queue may look again several times before they answer (j51).
    checks = list(st.get("bed_checks") or [])
    result["n"] = len(checks) + 1
    checks.append(result)
    jobs.update(job_id, bed_checks=checks[-MAX_CHECKS:])
    if result["verdict"] == "clear":
        jobs.transition(job_id, "bed_ok", bed=result, waiting_bed="", bed_answered=False)
        return {"verdict": "clear", "reason": result["reason"], "next": "upload_job"}
    # Not clear: the job keeps its place and the queue looks again by itself. A bed that still holds the
    # last print is the ordinary case: it is cleared without a word, and the next look finds it clear.
    # Once the operator has answered a photo of this bed (/raise, /clear) and the check sees an object
    # again, the looking ends until they say what it is: no later frame overrules that sighting. The
    # queue cannot tell a finished part from anything else on the bed; their answer is what tells the
    # two waits apart. The operator hears once per wait (and again if the answer changes kind).
    occupied = result["verdict"] == "occupied"
    stopped = occupied and bool(st.get("bed_answered"))
    again = 0 if stopped else int(cfg.get("recheck_sec", 300))
    kind = "occupied, stopped" if stopped else result["verdict"]
    if st.get("waiting_bed") != kind:
        n = result["n"]
        where = f" with the bed at about Z={result['z']:g}" if result.get("z") is not None else ""
        looking = (f"Looking again every {again // 60} min; it goes ahead by itself once the bed is seen clear."
                   if again else "Nothing moves and nothing is looked at again until you answer.")
        raise_ = (f"/raise_{job_id}_{n} = nothing is in the way in this photo: raise the bed a step and look "
                  f"again. " if _raises(cfg) else "")
        clear = ("it is clear in this photo (recorded as the check's mistake): carry on up and start by itself"
                 if _raises(cfg) else "it was already clear in this photo (recorded as the check's mistake)")
        sent = notify.send(("🛑 Bed check stopped" if stopped else "⏳ Waiting")
                           + f" [{job_id}] {t['title']} on {t['printer']} (check {n})\n"
                           + ("the check sees something on the bed" if occupied
                              else "the camera could not tell whether the bed is clear")
                           + f"{where}: {result['reason'][:500]}\n{looking} "
                           f"/go_{job_id} = the bed is clear now: start. {raise_}/clear_{job_id}_{n} = {clear}. "
                           f"/occupied_{job_id}_{n} = the photo is right. /hold_{job_id} = keep the job back.",
                           result.get("frame"), printer=t["printer"])
        if sent:
            remember_message(job_id, n, sent)
    jobs.update(job_id, bed=result, waiting_bed=kind,
                next_try=time.time() + (again or UNTIL_TOLD))
    return {"verdict": result["verdict"], "reason": result["reason"],
            "next": "do not upload or start, and do not escalate: the operator has been told and "
                    + (f"the queue will look at the bed again in {again // 60} minutes" if again
                       else "the job waits for their answer") + ". Stop here"}


def upload_job(job_id: str) -> dict:
    """Upload the verified G-code to the printer (it does not start). Allowed from 'bed_ok'."""
    st = jobs.state(job_id)
    if st["state"] != "bed_ok":
        return {"refused": f"job is '{st['state']}'; upload comes after a clear bed check"}
    t = jobs.ticket(job_id)
    if _macro(t):
        jobs.transition(job_id, "uploaded")
        return {"uploaded": "nothing to upload for a macro job", "next": "start_job"}
    try:
        stored = moonraker.upload(config.printer(t["printer"]), Path(st["slice_report"]["gcode"]), _gcode_name(t))
    except moonraker.PrinterError as exc:
        return {"refused": f"upload failed: {exc}"}
    jobs.transition(job_id, "uploaded", remote_file=stored)
    return {"uploaded": stored, "next": "start_job"}


def _start_gates(job_id: str) -> str | None:
    """Everything that must be true at the instant a print starts. Returns the reason it is not, or None."""
    st = jobs.state(job_id)
    if st.get("held"):
        return "the operator put this job on hold"
    bed = st.get("bed") or {}
    t = jobs.ticket(job_id)
    any_bed = _macro(t) and t["bed"] == "any"
    if not any_bed and (bed.get("verdict") != "clear" or time.time() - bed.get("time", 0) > config.BED_OK_TTL):
        return "the bed-clear verdict is missing or older than allowed"
    cfg = config.printer(t["printer"])
    live = moonraker.status(cfg)
    if not live["idle"]:
        return "printer is cooling down after the last print" if live.get("cooling") else f"printer is {live['state']}"
    return spool_problem(job_id, live.get("spool"))


def start_job(job_id: str) -> dict:
    """Start the print, subject to the printer's start mode: 'auto' starts at once, 'veto' posts the bed photo
    and starts after a countdown unless the operator sends /hold, 'confirm' waits for the operator's /go.
    Allowed from 'uploaded'."""
    st = jobs.state(job_id)
    if st["state"] != "uploaded":
        return {"refused": f"job is '{st['state']}'; start comes after upload"}
    t = jobs.ticket(job_id)
    cfg = config.printer(t["printer"])
    try:
        why_not = _start_gates(job_id)
        if why_not:
            jobs.transition(job_id, "queued", reason=why_not)
            return {"refused": f"{why_not}. The job is back in the queue. {IDLE_HINT}"}
        mode = cfg.get("start_mode", "confirm")
        vouched = st.get("vouched_until", 0) > time.time()
        bed = st.get("bed") or {}
        photo = bed.get("frame")
        summary = _summary(t, st["slice_report"])
        seen = "Bed check: clear." if bed.get("verdict") == "clear" else "No bed check: not needed."
        if mode == "confirm" and not vouched:
            wrong = f" /occupied_{job_id}_{bed['n']} = the photo shows something." if bed.get("n") and photo else ""
            sent = notify.send(f"🟡 Ready [{job_id}]\n{summary}\n{seen} Send /go_{job_id} to start, "
                               f"/hold_{job_id} to keep it.{wrong}", photo, printer=t["printer"])
            if sent and bed.get("n"):
                remember_message(job_id, bed["n"], sent)
            jobs.transition(job_id, "awaiting_go")
            return {"started": False, "waiting_for": "the operator's /go", "next": "stop here"}
        if mode == "veto" and not vouched:
            wait = int(cfg.get("veto_sec", 120))
            notify.send(f"🟢 Starting [{job_id}] in {wait} s\n{summary}\n{seen} /hold_{job_id} stops it.", photo, printer=t["printer"])
            deadline = time.time() + wait
            while time.time() < deadline:
                time.sleep(2)
                if jobs.state(job_id).get("held"):
                    break
            why_not = _start_gates(job_id)
            if why_not:
                jobs.transition(job_id, "queued", reason=why_not)
                return {"refused": f"{why_not}. The job is back in the queue. {IDLE_HINT}"}
        if not _macro(t):
            moonraker.start(cfg, st["remote_file"])
    except moonraker.PrinterError as exc:
        return {"refused": f"printer error: {exc}"}
    # A macro job has no file to start: the queue sends its commands once the job is 'printing'.
    # The spool it starts on is kept: a later job marked `new_spool` waits for a different one.
    loaded = None if _macro(t) else moonraker.spool(cfg)
    jobs.transition(job_id, "printing", started=time.time(),
                    spool_id=loaded["id"] if isinstance(loaded, dict) else None)
    sessions.open_(job_id)
    # Where another watcher already reports every print start in the printer's chat, a second line
    # from the queue is noise. A macro job starts no print, so nothing else would announce it.
    if cfg.get("announce_start", True) or _macro(t):
        notify.send(f"▶️ Started [{job_id}] {t['title']} on {t['printer']}", printer=t["printer"])
    else:
        notify.log(f"started [{job_id}] on {t['printer']} (not announced: announce_start is off)")
    return {"started": True, "next": "launch is complete; stop here"}


def escalate(job_id: str, reason: str) -> dict:
    """Stop work on the job and tell the operator why, with the last bed photo if there is one. Use this for
    anything you cannot resolve with the other tools. The job waits until the operator acts."""
    st = jobs.state(job_id)
    if st["state"] in ("printing", "done", "dropped"):
        return {"refused": f"job is '{st['state']}'"}
    if st["state"] == "queued" and st.get("waiting_bed") and st.get("next_try", 0) > time.time():
        return {"refused": "the operator already knows the bed is not clear and the queue will look again "
                           "by itself. Stop here"}
    t = jobs.ticket(job_id)
    photo = (st.get("bed") or {}).get("frame")
    notify.send(f"⚠️ Needs you [{job_id}] {t['title']} on {t['printer']}\n{reason.strip()[:800]}\n"
                f"/go_{job_id} = I checked, the bed is clear, carry on. /retry_{job_id} = run it again. "
                f"/drop_{job_id} = remove.", photo, printer=t["printer"])
    jobs.transition(job_id, "needs_human", reason=reason.strip()[:800], resume=st["state"])
    return {"escalated": True, "next": "stop here"}


# name -> (function, JSON schema of its arguments). The MCP server and the docs are generated from this.
_JOB = {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"]}
REGISTRY = {
    "get_job": (get_job, _JOB),
    "slice_job": (slice_job, _JOB),
    "printer_status": (printer_status, {"type": "object", "properties": {"printer": {"type": "string"}},
                                        "required": ["printer"]}),
    "announce_job": (announce_job, {"type": "object", "properties": {
        "job_id": {"type": "string"}, "note": {"type": "string"}}, "required": ["job_id"]}),
    "check_bed": (check_bed, _JOB),
    "upload_job": (upload_job, _JOB),
    "start_job": (start_job, _JOB),
    "escalate": (escalate, {"type": "object", "properties": {
        "job_id": {"type": "string"}, "reason": {"type": "string"}}, "required": ["job_id", "reason"]}),
}


def call(name: str, arguments: dict) -> dict:
    """Run a tool by name. Errors a caller can act on come back as {"refused": ...}, never as exceptions."""
    if name not in REGISTRY:
        return {"refused": f"unknown tool '{name}'"}
    try:
        return REGISTRY[name][0](**arguments)
    except (jobs.JobError, config.ConfigError, moonraker.PrinterError) as exc:
        return {"refused": str(exc)}
    except TypeError as exc:
        return {"refused": f"bad arguments for {name}: {exc}"}

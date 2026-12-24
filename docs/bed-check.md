# Bed check

Starting a print onto a bed that still holds the last part drives the nozzle into it. The bed check exists to make that impossible without also making you walk to the printer for every job.

## Verdicts

| Verdict | Meaning | Effect |
|---|---|---|
| `clear` | The bed surface is plainly in view and nothing is on it | The job may be uploaded and started, for the next 300 s |
| `occupied` | A part or other object is on the bed | You are told once, with the photo. The job waits and the bed is looked at again every `recheck_sec` (default 5 minutes) until it is clear |
| `cannot_tell` | Everything else | As for `occupied`: told once, then looked at again. `/go` settles it if you have looked yourself |

`cannot_tell` covers a camera that does not answer, a frame too dark to read, a bed that could not be brought into view, an unsure judge, and a judge that failed in any way. There is no path from an error to `clear`.

## The judge

The judge is a vision model that gets one frame, the name and height of the last job printed (the object most likely to still be there), and a five-way question: `bed_clear`, `object`, `bed_partial`, `bed_not_visible`, `unsure`.

`PRINTQ_VISION_MODEL` selects it:

| Value | Judge |
|---|---|
| `claude-opus-5-5` (default) | Claude through the Anthropic API, with `PRINTQ_ANTHROPIC_API_KEY`. One small image per look |
| `ollama:<model>` | A local vision model on your Ollama server |
| `fixed:<view>` | Always the same answer. For tests and dry runs |

`PRINTQ_SHADOW_VISION_MODEL` names a second judge that sees every frame too. Its answer is written to the dataset and never acted on, which is how you find out whether a local model is good enough before trusting it.

### Why not a local general-purpose vision model

It was tried first. A 12B local vision model, asked about a frame in which the bed had dropped almost entirely out of view, answered that the bed was clearly visible and empty, with high confidence. It did correctly spot a two-layer part on the bed in another frame. A judge that is right most of the time and confidently wrong about what it cannot see is the wrong tool for a decision whose error cost is a crashed machine. A model trained on your own printer's frames is a different matter; see [training-your-own-model.md](training-your-own-model.md).

## Bringing the bed into view

On printers where the bed moves in Z, the bed sits low after a print and the camera sees little or none of it. Near the top of its travel the camera sees the whole plate, including the corners nearest the lens. With `"inspect": {"mode": "raise_bed", ...}` printq raises the bed one step at a time, looks after each step, and judges the bed from that height.

The rule behind it: **while the toolhead is parked clear of the bed and the camera sees nothing coming into view, one more step up is always safe.** Nothing is above a part that rises with the bed.

1. Take a frame. Judge it, and measure where the bed's far edge sits in it (see [Bed height by camera](#bed-height-by-camera)).
   - `object`: verdict `occupied`. A tall part rises into view before the bed surface does, and this is where it is caught. If only its top is just entering at the bottom edge of the frame, the bed is first raised one more step (`object_confirm_steps`, default 1) for a closer look, under the same guards as any other raise. The verdict is `occupied` whatever the closer frame shows: a sighting is never overruled.
   - `bed_clear` at inspection height: verdict `clear`.
   - `bed_clear` lower down: treated as `bed_partial`. More of the plate shows from higher up, so the bed keeps rising.
   - `bed_partial`, `bed_not_visible`: continue, unless the bed is already at inspection height, which ends in `cannot_tell`.
   - `unsure`: stop, verdict `cannot_tell`.
2. Before the first move, if the motors were released after the last print, establish where the toolhead is. The bed moves only once the toolhead is known to be at the park position:
   - it reads as being at `park_xy`: Klipper is told where the axes are (`SET_KINEMATIC_POSITION`);
   - it reads as being at `also_from_xy` with X and Y homed: it is moved to the park, and the check goes back to 1 for a fresh frame;
   - Klipper has restarted and reports nothing homed, and the printer has `"unknown_position": "home_xy"`: X and Y are homed, the toolhead is parked, and the check goes back to 1 for a fresh frame;
   - anything else: nothing moves.
3. If the printer has a `park_reference`, the judge must report the toolhead as `parked` in the current frame. Otherwise the bed does not move. This comes after step 2 on purpose: a toolhead the check is about to park is not yet where the reference shows it.
4. Raise the bed by `step` mm and go back to 1.

### Bed height by camera

Klipper keeps reporting the last Z it knew after the motors are released. By then the bed may have sunk, or been moved by hand, in either direction, so that number is not used at all: Klipper is handed a placeholder Z to make the relative raises legal, and the motors are released again (`M84`) when the check ends so that nothing later trusts it.

The camera supplies the height instead. As the bed rises, its far edge climbs the frame, and the row of that edge is a direct reading of bed height. Two reference frames calibrate it:

- `park_reference`: the toolhead parked, the bed out of view;
- `clear_reference`: the empty bed at the height you want it inspected from.

Their difference is the bed, which gives its colour; the far edge in the clear reference is the row the bed is raised towards. The bed stops once its edge is within one raise of that row, and never passes it. This is ordinary image arithmetic, not a model, and it stops the raise whatever the judge says.

Without both reference frames a printer whose Z is unknown is not moved. The reading depends on the plate's colour and the lighting, so new plates and moved cameras need new reference frames. Every frame's reading is saved in the dataset as `bed_row`.

The limits, each of which ends the procedure with `cannot_tell`:

| Limit | Reason |
|---|---|
| No motion unless the toolhead is proven to be at `park_xy` by one of the three routes above | Elsewhere a rising part could meet the nozzle |
| No motion unless the camera shows the toolhead at the park, when `park_reference` is set | Klipper's X and Y are also only what it last knew; a toolhead pushed by hand reads as parked |
| No raise once the bed's far edge is within one raise of the reference row | The bed never goes above the height the clear reference was taken at |
| No motion when Z is unknown and the printer lacks the two reference frames | Nothing but the judge would stop the raise at the top |
| With Z really homed: never below `stop_z` (default 1), nor below the last object's height + `object_margin` | A Z that Klipper knows is honoured as well |
| At most `max_steps` raises (default 26) | A bound that needs neither Z nor the camera |
| Z is never homed | Homing drives the bed up to the nozzle, through anything on it |

`unknown_position: "home_xy"` is opt-in because it relies on homing X and Y not moving the bed towards the nozzle (check your `homing_override`). `home_xy_gcode` (default `G28 X Y`) sets the command.

### `inspect` settings

```json
"inspect": {
  "mode": "raise_bed",
  "park_xy": [202, 264],
  "also_from_xy": [187, 250],
  "step": 10,
  "stop_z": 1,
  "object_margin": 20,
  "max_steps": 26,
  "object_confirm_steps": 1,
  "settle_sec": 2,
  "unknown_position": "home_xy",
  "park_reference": "reference/printer-1-park.jpg",
  "clear_reference": "reference/printer-1-clear.jpg",
  "library": "library/printer-1",
  "top_z": 5,
  "height_tolerance": 12,
  "light_on_gcode": "SET_LED LED=chamber WHITE=1"
}
```

`park_xy` is where your end-of-print G-code leaves the toolhead, and it must be clear of the bed. Use `"mode": "static"` for printers whose bed does not move in Z or is always in view: one frame, no motion.

### Recognising the parked toolhead

`park_reference` names a frame from the same camera with the toolhead at its park position (relative paths are looked up in `$PRINTQ_HOME`). The judge is shown that frame beside the live one and reports the toolhead as `parked`, `elsewhere` or `not_visible`. The bed is raised only on `parked`.

This closes a gap in the position check: with the motors off, Klipper's X and Y are as stale as its Z. The camera sees where the toolhead actually is.

To make a reference, park the toolhead, check the frame by eye, and copy it from the dataset directory (every frame the bed check takes is saved there). Replace it whenever the camera is moved. The answer is recorded with every frame as `toolhead`, so the frames also train this part of [your own model](training-your-own-model.md).

### Showing the judge the empty bed

`clear_reference` names a frame from the same camera with the bed at inspection height and nothing on it. Take it near the top of the travel, where the camera sees the whole plate. The judge is shown it beside the live frame, told that this surface is the bed, and asked to report anything on the bed that the reference does not show. It answers `bed_clear` only when the live frame shows about as much of the bed as the reference does.

Without it, the rear corner of the bed entering at the bottom of the frame can be taken for a flat part rising into view, most easily when the plate is brightly coloured.

## The clear-bed library: height from the bed's outline

The two reference frames tie the check to one plate: the far edge is found by the bed's colour, and the bed stops at the one height the clear reference was taken at. A printer with `"library"` in its `inspect` section is checked differently.

The camera does not move, so an empty bed at a given height always covers the same part of the frame, whatever plate is on it. The library holds one frame of the empty bed for every few millimetres of travel, and one of the chamber with the bed out of view. Make it once, with the bed empty and yourself at the printer:

```bash
printq sweep <printer> --bed-is-empty
```

This homes the printer (`sweep_home_gcode`, default `G28`), parks the toolhead at `park_xy`, lowers the bed to the bottom (`sweep_bottom_z`, default the Z limit Klipper reports less 1 mm) and brings it up 5 mm at a time (`--step`) to `top_z`, with a frame at each stop. A sweep whose frames cannot serve (dark chamber, bed in view at the bottom) leaves the library in use as it was. Sweep again whenever the camera is moved. Any plate will do; one as dark as the chamber behind it shows no outline.

With a library, each frame of a check is compared with the background block by block. The test ignores exposure and colour. The changed blocks that reach the bottom edge of the frame are the bed's silhouette, and the library frame it fits gives the bed's height. Then:

1. The judge is shown the library's empty bed at that height beside the live frame, and told to go by shape, not colour.
2. The first frame judged `object` ends the check with `occupied`. There is no confirming raise, and no later frame overrules it.
3. `unsure`, a frame that does not show the known chamber, and a silhouette that fits no library frame or stands more than a block outside one all end in `cannot_tell`.
4. The height is also counted: from the first frame the outline gave a height, each raise takes one `step` off. Outline and count have to agree within `height_tolerance` (default 12 mm), or the check ends in `cannot_tell`. With Z homed the count is Klipper's own. This is what notices a bed that did not move, and a part whose top was taken for the bed.
5. Otherwise the bed rises one step, as long as that leaves it at or below `top_z` (default 5; half a library step is kept in hand). A bed that cannot rise further and has been judged free of objects in every frame is `clear`.
6. While the bed is still out of view the raises are counted too: the library knows how far below the frame the bed can be, and a camera that keeps showing an empty chamber cannot take the bed to the top.

The toolhead guards are those of the list above. The camera has to show the toolhead parked once per check, before the first raise, since only the bed moves after that. `stop_z` and `object_margin` do not apply.

`light_on_gcode`, with or without a library, is sent at the start of every check: a dark chamber cannot be judged.

What the outline cannot show is a flat part lying inside it. That stays the judge's to see.

## When the check does not say clear

| Verdict | What the queue does | What you can answer |
|---|---|---|
| `occupied` | Looks again every `recheck_sec` (default 300): the usual cause is the last print still on the bed, and the job goes ahead by itself once you take it off |
| `occupied` again, after you answered a photo of this bed with `/raise` or `/clear` | Nothing moves and nothing is looked at again until you answer. The queue cannot tell a finished part from anything else; your answer is what marks this sighting as one to stop on | `/go` the bed is clear now: start. `/raise` nothing is in the way in this photo: raise the bed one step and look again. `/clear` the bed is clear in this photo: carry on. `/occupied` the photo is right |
| `cannot_tell` | Looks again every `recheck_sec` (default 300) | The same |

`/raise` and `/clear` speak for the photo the check stopped on, and so for the first frame of the next check, which shows the same bed. `/raise` lets the bed come up one step past it; every frame after that is judged afresh, and the check carries on by itself until it sees something or the bed is at the top. `/clear` does the same and, when the bed is already at the top, is the verdict. Neither starts a print by itself on a `raise_bed` printer: `/go` does. On a `static` printer `/clear` starts the job as `/go` does, and `/raise` has no meaning.

## Start modes

Set per printer in `printers.json`:

| `start_mode` | After a `clear` verdict |
|---|---|
| `confirm` (default) | You get the photo and the job waits for `/go` |
| `veto` | You get the photo; the print starts after `veto_sec` seconds unless you send `/hold`. All gates are checked again when the countdown ends |
| `auto` | The print starts at once |

## Trying it

```bash
printq bedcheck <printer>
```

runs the check now and prints the verdict. On a `raise_bed` printer this moves the bed, so do it while you are watching the machine.

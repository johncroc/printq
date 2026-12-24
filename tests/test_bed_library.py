"""The bed check with a library of clear-bed frames, against a pretend printer whose camera follows its bed.

The chamber is a fixed pattern. The bed enters the frame from the bottom when it is 200 mm down and
fills more of it as it rises, in whatever colour the plate has. Nothing here knows that colour.
"""
import io
import random
import time

import pytest
from PIL import Image, ImageDraw

import fake_printer
from test_gates import shop  # noqa: F401 - the fixture
from printq import bedcheck, bedshape, config, daemon, jobs, moonraker, sweep, tools

W, H = 432, 240
TEAL, GOLD, WHITE = (60, 190, 170), (190, 150, 40), (225, 225, 225)
IN_VIEW = 200  # mm down at which the bed enters the frame


def chamber() -> Image.Image:
    rnd = random.Random(7)
    im = Image.new("RGB", (W, H), (40, 40, 44))
    d = ImageDraw.Draw(im)
    for _ in range(260):
        x, y, g = rnd.randrange(W), rnd.randrange(H), rnd.randrange(15, 130)
        d.rectangle([x, y, x + rnd.randrange(4, 40), y + rnd.randrange(3, 22)], fill=(g, g, g + 4))
    return im


CHAMBER = chamber()
STATE = fake_printer.STATE


def camera() -> bytes:
    """What the camera shows with the bed where it really is."""
    im = CHAMBER.copy()
    d = ImageDraw.Draw(im)
    z = STATE["true_z"]
    if z <= IN_VIEW:
        far = H * (0.3 + 0.7 * z / IN_VIEW)  # the bed's far edge climbs the frame as the bed rises
        left, right = W * (0.05 + 0.25 * z / IN_VIEW), W * (0.95 - 0.15 * z / IN_VIEW)
        d.polygon([(left, far), (right, far), (W, H), (0, H)], fill=STATE.get("plate", TEAL))
        if STATE.get("part") == "standing":  # a part that stands above the bed's far edge
            d.rectangle([W / 2 - 25, far - 45, W / 2 + 25, far + 15], fill=(200, 60, 40))
    if STATE.get("gain", 1.0) != 1.0:
        im = im.point(lambda v: int(v * STATE["gain"]))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


def judge_by_sight(*a):
    """A judge that is right: it sees the part once the bed is in view."""
    if STATE.get("part") and STATE["true_z"] <= IN_VIEW - 20:
        return {"view": "object", "toolhead": "parked", "object_at": "higher", "description": "a part on the bed"}
    view = "bed_partial" if STATE["true_z"] <= IN_VIEW else "bed_not_visible"
    return {"view": view, "toolhead": "parked", "object_at": "none", "description": "nothing on what is in view"}


def bed_at(z: float, **scene) -> None:
    """The bed left `z` mm down with its motors released, the toolhead at the park position."""
    for key in ("part", "plate", "gain", "stuck"):
        STATE.pop(key, None)
    STATE.update(position=[202.0, 264.0, 169.7], homed="", gcode=[], true_z=float(z), state="standby", **scene)


@pytest.fixture
def swept(shop, tmp_path, monkeypatch):  # noqa: F811
    """The `shop` printer with a camera that follows the bed and a library swept on an empty teal plate."""
    saved = STATE["frame"]
    STATE["frame"] = camera
    bed_at(120)
    lib = tmp_path / "home" / "library" / "p1"
    inspect = {"mode": "raise_bed", "park_xy": [202, 264], "step": 10, "settle_sec": 0, "sweep_bottom_z": 250,
               "library": str(lib)}
    shop(inspect=inspect)
    monkeypatch.setattr(bedcheck, "judge", judge_by_sight)
    said = []
    sweep.run(config.printer("p1"), bed_is_empty=True, say=said.append)
    yield {"path": lib, "said": said, "inspect": inspect, "reconfigure": shop}
    STATE["frame"] = saved
    for key in ("part", "plate", "gain", "stuck"):
        STATE.pop(key, None)


def check(**kw):
    return bedcheck.check(config.printer("p1"), **kw)


def test_the_sweep_takes_a_frame_every_step_from_the_bottom_to_the_top(swept):
    lib = bedshape.Library(swept["path"])
    assert [z for z, _ in lib.frames] == [float(z) for z in range(250, 0, -5)]
    assert lib.bottom_z == 250 and lib.top_z == 5 and 190 <= lib.enter_z <= 200
    assert STATE["true_z"] == 5 and "comes into view" in swept["said"][-1]  # the check uses it: nothing more to say


def test_the_sweep_does_not_move_anything_unless_the_bed_is_called_empty(swept):
    bed_at(120)
    with pytest.raises(sweep.SweepError, match="bed-is-empty"):
        sweep.run(config.printer("p1"), bed_is_empty=False)
    STATE["state"] = "printing"
    with pytest.raises(sweep.SweepError, match="not idle"):
        sweep.run(config.printer("p1"), bed_is_empty=True)
    assert STATE["gcode"] == []


def test_a_sweep_that_cannot_be_used_leaves_the_library_in_use_alone(swept):
    before = (swept["path"] / "index.json").read_text()
    STATE["gain"] = 0.02  # the light is off
    with pytest.raises(sweep.SweepError, match="unchanged"):
        sweep.run(config.printer("p1"), bed_is_empty=True)
    assert (swept["path"] / "index.json").read_text() == before


@pytest.mark.parametrize("plate", [TEAL, GOLD, WHITE])
@pytest.mark.parametrize("gain", [1.0, 0.6])
def test_height_is_read_from_the_outline_whatever_the_plate_and_the_exposure(swept, plate, gain):
    lib = bedshape.Library(swept["path"])
    for z in (188, 143, 101, 62, 33, 9):
        bed_at(z, plate=plate, gain=gain)
        got = lib.read(camera())
        assert got["state"] == "bed" and abs(got["z"] - z) <= 5, (z, got)
    bed_at(230, plate=plate, gain=gain)
    assert lib.read(camera())["state"] == "below"


def test_an_outline_that_is_not_an_empty_beds_and_a_dark_frame_are_not_read_as_a_height(swept):
    lib = bedshape.Library(swept["path"])
    bed_at(100, part="standing")
    got = lib.read(camera())
    assert got["state"] == "unknown" and "stands outside" in got["reason"]
    bed_at(100, gain=0.02)
    assert lib.read(camera())["state"] == "unknown"


@pytest.mark.parametrize("start", [240, 163, 87, 31, 16, 12, 6])
def test_a_clear_bed_is_taken_to_the_top_and_never_past_it_wherever_it_started(swept, start):
    bed_at(start)
    out = check()
    assert out["verdict"] == "clear", out
    assert 5 <= STATE["true_z"] < 5 + 10 + 2.5  # within one raise of the top, never above it
    assert STATE["homed"] == ""  # the placeholder Z was forgotten again


def test_a_gold_plate_on_a_library_swept_with_a_teal_one_is_still_a_clear_bed(swept):
    bed_at(210, plate=GOLD, gain=0.7)
    assert check()["verdict"] == "clear" and 5 <= STATE["true_z"] < 17.5


def test_the_first_frame_judged_an_object_ends_the_check_and_nothing_moves_after_it(swept, monkeypatch):
    bed_at(230, part="flat")  # a flat part: the outline is an empty bed's, only the judge sees it
    out = check()
    assert out["verdict"] == "occupied" and out["steps"] == 5 and STATE["true_z"] == 180
    rows = [r for r in bedcheck.manifest() if r["group"] == out["check"]]
    assert [r["outcome"] for r in rows] == ["raise"] * 5 + ["occupied"]  # what was done about each frame
    assert rows[-1]["shape"] == "bed" and rows[-1]["judge_view"] == "object" and rows[0]["shape"] == "below"


def test_a_part_standing_above_the_beds_edge_stops_the_check_even_when_the_judge_sees_nothing(swept, monkeypatch):
    bed_at(150, part="standing")
    monkeypatch.setattr(bedcheck, "judge", lambda *a: {"view": "bed_partial", "toolhead": "parked",
                                                       "object_at": "none", "description": "looks empty"})
    out = check()
    assert out["verdict"] == "cannot_tell" and out["steps"] == 0 and "fits no clear-bed frame" in out["reason"]


def test_a_bed_that_does_not_move_when_raised_is_noticed_by_the_count(swept):
    bed_at(150, stuck=True)
    out = check()
    assert out["verdict"] == "cannot_tell" and out["steps"] == 2 and "by count" in out["reason"]


def test_a_camera_that_keeps_showing_an_empty_chamber_cannot_take_the_bed_to_the_top(swept):
    bed_at(240)
    still = camera()
    STATE["frame"] = lambda: still
    out = check()
    assert out["verdict"] == "cannot_tell" and "not come into view" in out["reason"]
    assert out["steps"] <= 7 and STATE["true_z"] >= 170


def test_a_dark_chamber_moves_nothing_and_the_light_is_asked_for_first(swept):
    swept["reconfigure"](inspect={**swept["inspect"], "light_on_gcode": "LIGHT_ON"})
    bed_at(150, gain=0.02)
    out = check()
    assert out["verdict"] == "cannot_tell" and out["steps"] == 0
    assert STATE["gcode"][0] == "LIGHT_ON" and not any("G1 Z" in g for g in STATE["gcode"])


def test_a_library_that_is_named_but_cannot_be_read_is_not_a_reason_to_fall_back(swept):
    (swept["path"] / "index.json").write_text("{}")
    bed_at(150)
    out = check()
    assert out["verdict"] == "cannot_tell" and "library" in out["reason"] and STATE["gcode"] == []


def test_a_bed_that_still_holds_the_last_print_is_looked_at_again_until_it_is_cleared(swept, capsys):
    bed_at(150, part="flat")  # the finished part, as after every print
    daemon.tick()
    st = jobs.state("job-1")
    assert st["state"] == "queued" and st["waiting_bed"] == "occupied" and 290 < st["next_try"] - time.time() <= 300
    daemon.tick()
    assert len(jobs.state("job-1")["bed_checks"]) == 1  # not before the five minutes are up
    jobs.update("job-1", next_try=0)
    daemon.tick()
    assert len(jobs.state("job-1")["bed_checks"]) == 2 and STATE["true_z"] == 150  # looked, moved nothing
    told = capsys.readouterr().err
    assert told.count("Waiting [job-1]") == 1 and "/raise_job-1_1" in told and "Looking again every 5 min" in told
    STATE.pop("part")  # the part is taken off, without a word to the queue
    jobs.update("job-1", next_try=0)
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing" and 5 <= STATE["true_z"] < 17.5


def test_an_object_seen_after_the_operator_answered_waits_for_them_and_is_not_looked_at_again(swept, capsys):
    bed_at(150, part="flat")
    daemon.tick()
    daemon.command("raise", "job-1")  # "nothing in the way": and one step up the check sees it again
    daemon.tick()
    st = jobs.state("job-1")
    assert st["waiting_bed"] == "occupied, stopped" and st["next_try"] - time.time() > 86400
    moved = list(STATE["gcode"])
    jobs.update("job-1", next_try=0)  # even were the time up: the wait is for an answer, not for a time
    daemon.tick()
    st = jobs.state("job-1")
    assert st["waiting_bed"] == "occupied, stopped" and st["next_try"] - time.time() > 86400
    told = capsys.readouterr().err
    assert told.count("Bed check stopped [job-1]") == 1 and "until you answer" in told
    daemon.command("go", "job-1")
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing"


def test_raise_brings_the_bed_up_one_step_and_the_check_carries_on_by_itself(swept, monkeypatch):
    bed_at(150)
    answers = iter(["object"])  # the judge takes the first frame for a part; it is the bed's corner

    def judge(*a):
        return {"view": next(answers, "bed_partial"), "toolhead": "parked", "object_at": "higher",
                "description": "a teal shape at the bottom"}

    monkeypatch.setattr(bedcheck, "judge", judge)
    daemon.tick()
    assert jobs.state("job-1")["waiting_bed"] == "occupied" and STATE["true_z"] == 150
    assert "noted" in daemon.command("raise", "job-1 1")
    stopped = [r for r in bedcheck.manifest() if r["judge_view"] == "object"]
    assert [(r["label"], r["label_source"]) for r in stopped] == [("inconclusive", "operator")]
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing" and 5 <= STATE["true_z"] < 17.5


def test_raise_is_one_step_on_the_operators_word_and_the_next_frame_is_judged_afresh(swept, monkeypatch):
    bed_at(150, part="flat")
    daemon.tick()
    daemon.command("raise", "job-1")
    daemon.tick()
    st = jobs.state("job-1")
    assert STATE["true_z"] == 140 and st["waiting_bed"] == "occupied, stopped" and len(st["bed_checks"]) == 2
    assert not st.get("frame_ok")  # the word was for one photo
    daemon.tick()
    assert STATE["true_z"] == 140


def test_raise_at_the_top_does_not_make_an_object_a_clear_bed(swept):
    bed_at(8, part="flat")
    daemon.tick()
    daemon.command("raise", "job-1")
    daemon.tick()
    assert jobs.state("job-1")["state"] == "queued" and STATE["true_z"] == 8 and fake_printer.STATE["started"] == []


def test_clear_partway_up_carries_on_checking_and_go_starts_at_once(swept, monkeypatch):
    bed_at(150)
    answers = iter(["object"])
    monkeypatch.setattr(bedcheck, "judge", lambda *a: {"view": next(answers, "bed_partial"), "toolhead": "parked",
                                                       "object_at": "higher", "description": "residue"})
    daemon.tick()
    reply = daemon.command("clear", "job-1 1")
    assert "carries on" in reply and jobs.state("job-1")["state"] == "queued" and STATE["started"] == []
    assert not jobs.state("job-1").get("vouched_until")  # not a go-ahead: the rest of the bed is still checked
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing" and 5 <= STATE["true_z"] < 17.5
    labels = {(r["label"], r["label_source"]) for r in bedcheck.manifest() if r["judge_view"] == "object"}
    assert labels == {("clear", "operator")}


def test_clear_carries_on_only_until_the_judge_sees_something_higher_up(swept):
    bed_at(150, part="flat")
    daemon.tick()
    daemon.command("clear", "job-1")
    daemon.tick()
    assert jobs.state("job-1")["waiting_bed"] == "occupied, stopped" and STATE["true_z"] == 140 and STATE["started"] == []
    daemon.command("go", "job-1")
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing" and STATE["true_z"] == 140  # his word: nothing more is raised


def test_clear_with_the_bed_at_the_top_is_the_verdict(swept):
    bed_at(8, part="flat")
    daemon.tick()
    daemon.command("clear", "job-1")
    daemon.tick()
    assert jobs.state("job-1")["state"] == "printing" and STATE["true_z"] == 8


def test_without_a_library_raise_still_gives_one_step(shop, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "VISION_MODEL", "fixed:object")
    assert tools.check_bed("job-1")["verdict"] == "occupied" and STATE["true_z"] == 200
    daemon.command("raise", "job-1")
    assert tools.check_bed("job-1")["verdict"] == "occupied" and STATE["true_z"] == 190
    assert tools.check_bed("job-1")["verdict"] == "occupied" and STATE["true_z"] == 190


def test_raise_means_nothing_where_the_bed_is_not_moved_for_the_check(shop, monkeypatch):  # noqa: F811
    shop(inspect={"mode": "static"})
    monkeypatch.setattr(config, "VISION_MODEL", "fixed:object")
    tools.check_bed("job-1")
    assert "not moved" in daemon.command("raise", "job-1") and not jobs.state("job-1").get("frame_ok")


def test_with_z_homed_the_count_is_klippers_and_the_bed_still_stops_at_the_top(swept):
    bed_at(120)
    STATE.update(homed="xyz", position=[202.0, 264.0, 120.0])
    out = check()
    assert out["verdict"] == "clear" and 5 <= STATE["true_z"] < 17.5 and STATE["homed"] == "xyz"
    STATE.update(position=[202.0, 264.0, 60.0])  # Klipper is sure of a height the picture does not show
    out = check()
    assert out["verdict"] == "cannot_tell" and out["steps"] == 0

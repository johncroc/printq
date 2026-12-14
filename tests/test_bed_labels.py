"""The operator's /clear and /occupied label the bed check whose photo they answered, not just the latest.

On 2026-12-06 the queue looked at j51's bed three times before the operator answered the first photo;
the answer went to the third check. These tests pin down which check a label lands on."""
import json
import time

import pytest

from printq import bedcheck, config, daemon, jobs, notify


def _check(n, verdict="occupied", messages=()):
    return {"n": n, "check": f"p1-check-{n}", "frame": f"/frames/{n}.jpg", "verdict": verdict,
            "judged": verdict, "messages": list(messages)}


@pytest.fixture
def labelled(tmp_path, monkeypatch):
    """One job with three camera checks; check 1's photo went out as message -200:11. Returns the labels."""
    home = tmp_path / "home"
    home.mkdir()
    for name, value in (("HOME", home), ("DATA", tmp_path / "data"), ("JOBS", tmp_path / "data" / "jobs"),
                        ("DATASET", tmp_path / "data" / "dataset")):
        monkeypatch.setattr(config, name, value)
    job = config.JOBS / "j51"
    job.mkdir(parents=True)
    (job / "ticket.json").write_text(json.dumps({"id": "j51", "title": "Trays", "printer": "p1", "material": ""}))
    checks = [_check(1, messages=["-200:11"]), _check(2), _check(3)]
    (job / "state.json").write_text(json.dumps({"state": "printing", "updated": time.time(),
                                                "bed": checks[-1], "bed_checks": checks}))
    got = []
    monkeypatch.setattr(bedcheck, "label", lambda printer, value, source, **kw: got.append((value, kw)))
    return got


def test_a_reply_labels_the_photo_it_answers(labelled):
    out = daemon.command("occupied", "", reply="-200:11")
    assert labelled[0][1]["check"] == "p1-check-1"
    assert "check 1" in out


def test_a_check_number_names_the_check(labelled):
    daemon.command("occupied", "j51 2")
    assert labelled[0][1]["check"] == "p1-check-2"


def test_without_a_reply_or_number_the_latest_check_is_labelled(labelled):
    daemon.command("occupied", "j51")
    assert labelled[0][1]["check"] == "p1-check-3"


def test_an_unknown_check_number_labels_nothing(labelled):
    assert "no bed check 9" in daemon.command("occupied", "j51 9")
    assert labelled == []


def test_a_reply_to_some_other_message_falls_back_to_the_named_job(labelled):
    daemon.command("occupied", "j51", reply="-200:99")
    assert labelled[0][1]["check"] == "p1-check-3"


def test_clear_is_logged_as_clear_and_labels_the_numbered_check(labelled):
    jobs.update("j51", state="queued")
    daemon.safe_command("clear", "j51 1")
    assert labelled[0][0] == "clear" and labelled[0][1]["check"] == "p1-check-1"
    log = (config.JOBS / "j51" / "events.log").read_text()
    assert "(/clear)" in log and "(/go)" not in log


def test_an_occupied_label_on_an_old_check_does_not_hold_the_job(labelled):
    checks = jobs.state("j51")["bed_checks"]
    checks[0]["verdict"] = "clear"
    jobs.update("j51", state="queued", bed_checks=checks)
    daemon.command("occupied", "j51 1")
    assert not jobs.state("j51").get("held")


def test_tappable_commands_carry_the_check_number_and_replies_their_message(monkeypatch):
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "100")
    monkeypatch.setattr(notify, "printer_chats", lambda: {"-200": "p1"})
    updates = [{"update_id": 1, "message": {"chat": {"id": -200}, "text": "/clear_j51_3"}},
               {"update_id": 2, "message": {"chat": {"id": -200}, "text": "/occupied",
                                            "reply_to_message": {"message_id": 11}}}]
    monkeypatch.setattr(notify, "_api", lambda *a, **k: {"result": updates})
    assert notify.poll(0) == (3, [("clear", "j51 3", "-200", ""), ("occupied", "", "-200", "-200:11")])

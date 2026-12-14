"""Messages about a printer go to that printer's chat and nowhere else; the rest go to the main chat."""
import urllib.error

import pytest

from printq import config, daemon, notify

PRINTERS = {"ecc-2": {"url": "http://x", "telegram_chat": -200}, "ecc-1": {"url": "http://y"}}


@pytest.fixture
def sent(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(config, "printers", lambda: PRINTERS)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "100")
    out = []
    monkeypatch.setattr(notify, "_deliver", lambda chat, text, photo: out.append((chat, text)) or True)
    return out


def test_printer_message_goes_only_to_its_chat(sent):
    assert notify.send("started", printer="ecc-2")
    assert sent == [("-200", "started")]


def test_printer_without_a_chat_and_general_messages_use_the_main_chat(sent):
    notify.send("started", printer="ecc-1")
    notify.send("queue is empty")
    assert [chat for chat, _ in sent] == ["100", "100"]


def test_reply_goes_to_the_chat_named(sent):
    notify.send("held", chat="-200")
    assert sent == [("-200", "held")]


def test_falls_back_to_the_main_chat_when_the_printer_chat_refuses(sent, monkeypatch):
    monkeypatch.setattr(notify, "_deliver", lambda chat, text, photo: chat == "100" and (sent.append((chat, text)) or True))
    assert notify.send("started", printer="ecc-2")
    assert sent == [("100", "started")]


def test_a_refusal_is_not_retried(sent, monkeypatch):
    calls = []

    def refuse(method, data, content_type, timeout=40):
        calls.append(method)
        raise urllib.error.HTTPError("u", 400, "chat not found", None, None)

    monkeypatch.undo()
    monkeypatch.setattr(notify, "_api", refuse)
    monkeypatch.setattr(notify, "_bot_name", "")
    assert notify._deliver("-200", "x", None) == ""
    assert calls == ["sendMessage"]


def test_commands_are_taken_from_printer_chats_with_their_origin(sent, monkeypatch):
    updates = [{"update_id": 1, "message": {"chat": {"id": -200}, "text": "/hold_j3"}},
               {"update_id": 2, "message": {"chat": {"id": 100}, "text": "/queue"}},
               {"update_id": 3, "message": {"chat": {"id": -999}, "text": "/drop j3"}}]
    monkeypatch.setattr(notify, "_api", lambda *a, **k: {"result": updates})
    assert notify.poll(0) == (4, [("hold", "j3", "-200", ""), ("queue", "", "100", "")])


def test_other_bots_commands_are_left_alone_in_a_printer_chat():
    assert "status" not in daemon.PRINTER_CHAT_COMMANDS and "help" not in daemon.PRINTER_CHAT_COMMANDS
    assert {"go", "hold", "success"} <= daemon.PRINTER_CHAT_COMMANDS


def test_commands_offered_in_a_group_name_the_bot(monkeypatch):
    monkeypatch.setattr(notify, "_bot_name", "q_bot")
    text = ("/go_j53 = clear now. /clear_j53_1 = it was clear. /hold_j53. Photo /home/x/go_back/clear.jpg, "
            "/go ID, /queue, /hold_j5@q_bot")
    assert notify.address(text, "-200") == (
        "/go_j53@q_bot = clear now. /clear_j53_1@q_bot = it was clear. /hold_j53@q_bot. Photo "
        "/home/x/go_back/clear.jpg, /go@q_bot ID, /queue, /hold_j5@q_bot")
    assert notify.address(text, "100") == text  # a private chat needs no address

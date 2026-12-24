"""Operator notifications and commands over Telegram.

printq uses its own bot (TELEGRAM_BOT_TOKEN). Messages go to TELEGRAM_CHAT_ID
unless they are about a printer that names a chat of its own
("telegram_chat" in printers.json), in which case they go there and only
there. Commands are taken from all of those chats and answered where they
were sent. Without a token every message is only logged, and the same
commands are available from the CLI, so the queue works with no Telegram at
all.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import re

from . import config

# The commands the queue offers in its messages. In a group, Telegram hands a bare /command to a bot in
# privacy mode only if that bot posted last; another bot in the printer's chat (printer-hub) posting in
# between swallowed it. /command@this_bot always reaches this bot, so the ones in messages carry it.
OFFERED = ("go", "clear", "occupied", "raise", "hold", "release", "drop", "retry", "show", "success", "partial", "failure",
           "reprint")
_OFFERED_RE = re.compile(r"(?<![\w/.])(/(?:%s)(?:_[A-Za-z0-9_]*[A-Za-z0-9])?)(?![\w@])" % "|".join(OFFERED))
_bot_name: str | None = None


def log(text: str) -> None:
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}", file=sys.stderr, flush=True)


def _api(method: str, data: bytes, content_type: str, timeout: float = 40) -> dict:
    url = f"https://api.telegram.org/bot{config.env('TELEGRAM_BOT_TOKEN')}/{method}"
    req = urllib.request.Request(url, data=data, headers={"Content-Type": content_type})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def printer_chats() -> dict[str, str]:
    """Chat id -> printer name, for the printers that have a chat of their own."""
    try:
        return {str(cfg["telegram_chat"]): name for name, cfg in config.printers().items()
                if cfg.get("telegram_chat")}
    except (config.ConfigError, ValueError):
        return {}


def chat_for(printer: str | None) -> str:
    """The chat a message about `printer` belongs in: its own if it has one, else the main chat."""
    main = config.env("TELEGRAM_CHAT_ID")
    if not printer:
        return main
    return next((chat for chat, name in printer_chats().items() if name == printer), main)


def bot_name() -> str:
    """This bot's @username, asked of Telegram once; "" when it cannot be had."""
    global _bot_name
    if _bot_name is None:
        try:
            _bot_name = _api("getMe", b"", "application/x-www-form-urlencoded").get("result", {}).get("username", "")
        except Exception as exc:  # noqa: BLE001
            log(f"telegram getMe failed: {exc}")
            return ""  # asked again next time
    return _bot_name


def address(text: str, chat: str) -> str:
    """In a group chat (negative id), make every command the message offers name this bot."""
    if not chat.startswith("-"):
        return text
    name = bot_name()
    return _OFFERED_RE.sub(lambda m: f"{m.group(1)}@{name}", text) if name else text


def _deliver(chat: str, text: str, photo: Path | str | None) -> str:
    """Send one message to one chat. Returns "chat:message_id" (what a reply to it is matched by), or ""."""
    text = address(text, chat)
    for attempt in range(3):
        try:
            if photo and Path(photo).is_file():
                boundary = uuid.uuid4().hex
                parts = b""
                for name, value in (("chat_id", chat), ("caption", text[:1000])):
                    parts += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
                parts += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"bed.jpg\"\r\n"
                          "Content-Type: image/jpeg\r\n\r\n").encode() + Path(photo).read_bytes()
                parts += f"\r\n--{boundary}--\r\n".encode()
                answer = _api("sendPhoto", parts, f"multipart/form-data; boundary={boundary}")
            else:
                data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
                answer = _api("sendMessage", data, "application/x-www-form-urlencoded")
            if answer.get("ok"):
                return f"{chat}:{(answer.get('result') or {}).get('message_id', '')}"
        except urllib.error.HTTPError as exc:
            log(f"telegram refused the message for chat {chat}: {exc}")
            if exc.code in (400, 403):  # not a member of that chat, or it is gone: trying again changes nothing
                return ""
        except Exception as exc:  # noqa: BLE001
            log(f"telegram attempt {attempt + 1} failed: {exc}")
        time.sleep(3 * 2 ** attempt)
    return ""


def send(text: str, photo: Path | str | None = None, printer: str | None = None,
         chat: str | None = None) -> str:
    """Send a message (with a photo if given). Returns "chat:message_id" if Telegram accepted it, else "".

    `printer` sends it to that printer's chat when it has one; `chat` names the chat outright (the
    reply to a command goes where the command came from). A message a printer's chat does not take
    is sent to the main chat instead, so that nothing the operator must see is lost."""
    log(f"notify: {text}" + (f" [photo {photo}]" if photo else ""))
    config.DATA.mkdir(parents=True, exist_ok=True)
    with open(config.DATA / "notify.log", "a") as f:  # the record of everything the operator was told
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}" + (f" [photo {photo}]" if photo else "") + "\n")
    main = config.env("TELEGRAM_CHAT_ID")
    target = chat or chat_for(printer)
    if not config.env("TELEGRAM_BOT_TOKEN") or not target:
        return ""
    sent = _deliver(target, text, photo)
    if sent:
        return sent
    if main and target != main:
        log(f"chat {target} did not take the message; sending it to the main chat")
        return _deliver(main, text, photo)
    return ""


def poll(offset: int) -> tuple[int, list[tuple[str, str, str, str]]]:
    """Long-poll for commands. Returns (next offset, [(command, argument, chat id, replied-to), ...]) from
    the main chat and the printers' chats. `replied-to` is "chat:message_id" of the message the command
    answers (as send() returned it), or "" when it is not a reply."""
    data = urllib.parse.urlencode({"offset": offset, "timeout": 50, "allowed_updates": '["message"]'}).encode()
    result = _api("getUpdates", data, "application/x-www-form-urlencoded", timeout=65).get("result", [])
    commands = []
    chats = {config.env("TELEGRAM_CHAT_ID"), *printer_chats()}
    for u in result:
        offset = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        chat = str((msg.get("chat") or {}).get("id"))
        if chat not in chats or not text.startswith("/"):
            continue
        head, _, arg = text[1:].partition(" ")
        head = head.split("@", 1)[0].lower()
        if "_" in head and not arg:  # the tappable form: /go_j12 means /go j12, /clear_j12_3 /clear j12 3
            head, _, arg = head.partition("_")
            arg = arg.replace("_", " ")
        reply = (msg.get("reply_to_message") or {}).get("message_id")
        commands.append((head, arg.strip(), chat, f"{chat}:{reply}" if reply else ""))
    return offset, commands

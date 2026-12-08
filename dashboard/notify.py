# Telegram alerts sent by the dashboard (not by the workers): one channel for all groups, with the
# group name in every message. The engine's own Telegram support assumes a single process and
# shares one stats file, so it is intentionally left unconfigured for dashboard workers.
import asyncio
import html
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .db import Database
from .events import EventBus
from .store import StoreError
from .vault import decrypt, encrypt

CATEGORIES = {
    "trades": "Відкриття і закриття угод",
    "alerts": "Тривоги: автозакриття біля ліквідації, стопи",
    "errors": "Помилки: падіння worker, помилки циклу, вхід в Omni",
    "workers": "START / STOP груп",
    "actions": "CLOSE, CLOSE ALL, депозити",
    "security": "Вхід у dashboard",
    "points": "Нарахування points: витрати, обсяг, ціна 1 point",
}
DEFAULT_CATEGORIES = ["trades", "alerts", "errors", "workers", "actions", "security", "points"]
# Categories added after a chat was configured: on until the user turns them off in Settings.
NEW_CATEGORIES = ["points"]
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
SEND_SPACING = 1.2  # Telegram allows ~20 messages / minute in a group chat
MAX_QUEUE = 200
# commands (2026-11-05): read-only replies to /summary etc. in the configured chat only
POLL_TIMEOUT = 25  # getUpdates long poll
POLL_RETRY_SEC = 30

_TRADE_OPEN = re.compile(r"^Trade (\S+): ([\d.]+) = ")
_TRADE_CLOSE_REASON = re.compile(r"^Trade (\S+): (.+), closing")
_PNL = re.compile(r"^Δ ([+-]?[\d.]+).*Total P/L: ([+-]?[\d.]+)")


def _usd(value: str) -> str:
    try:
        v = float(value)
    except ValueError:
        return value
    sign = "−" if v < 0 else "+"
    return f"{sign}${abs(v):,.2f}"


def format_event(e: dict[str, Any]) -> tuple[str, str] | None:
    """(category, HTML text) for events worth a Telegram message, else None."""
    event, msg, level = e["event"], e["message"], e["level"]
    who = html.escape(e.get("worker") or e.get("account") or "dashboard")
    text = html.escape(msg)

    if event == "trade":
        if m := _TRADE_OPEN.match(msg):
            return "trades", f"🟢 <b>{who}</b> відкрив {html.escape(m[1])} · ${float(m[2]):,.0f}"
        if m := _TRADE_CLOSE_REASON.match(msg):
            return "alerts", f"⚠️ <b>{who}</b> {html.escape(m[1])}: {html.escape(m[2])} — закриваю"
        return None
    if event == "pnl" and (m := _PNL.match(msg)):
        return "trades", f"⚪ <b>{who}</b> закрив угоду · Δ {_usd(m[1])} · Total P/L {_usd(m[2])}"
    if event == "log" and level == "info" and msg.startswith("Combined ROI hit"):
        return "alerts", f"⚠️ <b>{who}</b> {text}"
    if event == "log" and msg.startswith("Market closed: holding"):
        return "alerts", f"⏸ <b>{who}</b> {text}"
    if event == "worker_crashed":
        return "errors", f"🔴 <b>{who}</b> {text}"
    if event == "worker_restart":
        return "errors", f"🔁 <b>{who}</b> {text}"
    if event in ("api_error", "network_error", "cloudflare") and msg.startswith("Cycle failed"):
        return "errors", f"🔴 <b>{who}</b> {text[:400]}"
    if event == "login_failure":
        return "errors", f"🔴 <b>{who}</b> вхід в Omni не вдався: {text[:300]}"
    if event in ("worker_started", "worker_stopped") and msg.startswith(
        ("Worker started", "Worker stopped")
    ):
        icon = "▶️" if event == "worker_started" else "⏹"
        return "workers", f"{icon} <b>{who}</b> {text}"
    if event == "update":
        return "workers", f"🔄 <b>{who}</b> {text}"
    if event in ("close", "emergency_close") and ("finished" in msg or "confirmed" in msg):
        return "actions", f"💵 {text}"
    if event == "rebalance" and level in ("success", "error", "warning"):
        return "actions", f"⚖️ <b>{who}</b> {text}"
    if event == "deposit" and level in ("success", "error", "warning"):
        return "actions", f"💵 <b>{who}</b> {text}"
    if event == "auth" and msg.startswith(("Login:", "Password changed")):
        return "security", f"🔐 {text}"
    return None


# a summary may hold several messages (main groups, then the strategy tests): sent one by one
MESSAGE_BREAK = "\n\x1e\n"


def split_messages(text: str) -> list[str]:
    return [p for p in (x.strip() for x in text.split(MESSAGE_BREAK)) if p]


class TelegramNotifier:
    def __init__(
        self, db: Database, bus: EventBus, summary: Callable[[], Awaitable[str]] | None = None
    ):
        self.db = db
        self.bus = bus
        self.summary = summary
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=MAX_QUEUE)
        self.last_error: str | None = None
        self.sent = 0
        self._tasks: list[asyncio.Task] = []
        self._loop: asyncio.AbstractEventLoop | None = None
        self._send: Callable[[str, str, str], Awaitable[None]] = self._send_http
        self._get_updates: Callable[[str, int | None], Awaitable[list[dict[str, Any]]]] = (
            self._get_updates_http
        )
        # name -> (help line, handler returning the reply); filled by the app. Read-only by
        # design: nothing that trades or moves money can be started from the chat.
        # handler() or handler(args, who) for commands with arguments
        self.commands: dict[str, tuple[str, Callable[..., Awaitable[str]]]] = {}
        self._ignored_chats: set[str] = set()
        self._replies: set[asyncio.Task] = set()
        self._set_commands: Callable[[str, list[dict[str, str]]], Awaitable[None]] = (
            self._set_commands_http
        )
        self._menu_sent: list[dict[str, str]] | None = None
        bus.add_listener(self.on_event)

    # MARK: Config

    def config(self) -> dict[str, Any]:
        cfg = self.db.get_setting("telegram", {}) or {}
        categories = list(cfg.get("categories", DEFAULT_CATEGORIES))
        seen = cfg.get("seen_categories", [])
        categories += [c for c in NEW_CATEGORIES if c not in seen and c not in categories]
        return {
            "configured": bool(cfg.get("token_enc") and cfg.get("chat_id")),
            "chat_id": cfg.get("chat_id", ""),
            "categories": categories,
            "summary_hours": cfg.get("summary_hours", 0),
            "enabled": cfg.get("enabled", True),
            "last_error": self.last_error,
            "sent": self.sent,
            "available": CATEGORIES,
        }

    def _token(self) -> str | None:
        cfg = self.db.get_setting("telegram", {}) or {}
        enc = cfg.get("token_enc")
        return decrypt(enc) if enc else None

    def update(
        self,
        *,
        token: str | None,
        chat_id: str,
        categories: list[str],
        summary_hours: int,
        enabled: bool,
        remove: bool = False,
    ) -> None:
        if remove:
            self.db.delete_setting("telegram")
            return
        cfg = self.db.get_setting("telegram", {}) or {}
        if token:
            token = token.strip()
            if not TOKEN_RE.match(token):
                raise StoreError("Невалідний bot token (формат 123456789:AA...)", field="token")
            cfg["token_enc"] = encrypt(token)
            self.bus.add_secret(token)
        if not cfg.get("token_enc"):
            raise StoreError("Потрібен bot token", field="token")
        chat_id = chat_id.strip()
        if not re.fullmatch(r"-?\d{3,20}|@[A-Za-z0-9_]{5,32}", chat_id):
            raise StoreError(
                "Невалідний chat_id (число, напр. -1001234567890, або @channel)", field="chat_id"
            )
        unknown = set(categories) - set(CATEGORIES)
        if unknown:
            raise StoreError(f"Невідомі категорії: {', '.join(sorted(unknown))}")
        if summary_hours not in (0, 1, 3, 6, 12, 24):
            raise StoreError("Зведення: 0 (вимкнено), 1, 3, 6, 12 або 24 години")
        cfg.update(
            chat_id=chat_id,
            categories=categories,
            summary_hours=summary_hours,
            enabled=enabled,
            seen_categories=list(CATEGORIES),  # from now on an unticked category stays off
        )
        self.db.set_setting("telegram", cfg)

    def load_secret(self) -> None:
        try:
            token = self._token()
        except Exception:
            return
        if token:
            self.bus.add_secret(token)

    # MARK: Events → queue

    def on_event(self, e: dict[str, Any]) -> None:
        cfg = self.config()
        if not cfg["configured"] or not cfg["enabled"]:
            return
        formatted = format_event(e)
        if not formatted or formatted[0] not in cfg["categories"]:
            return
        self.enqueue(formatted[1])

    def enqueue(self, text: str) -> None:
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            loop.call_soon_threadsafe(self._put, text)  # called from another thread
        else:
            self._put(text)

    def _put(self, text: str) -> None:
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            pass  # Telegram is a convenience channel; the activity log keeps everything

    # MARK: Sending

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.load_secret()
        if not self._tasks:
            self._tasks = [
                asyncio.create_task(self._sender(), name="telegram-sender"),
                asyncio.create_task(self._summary_loop(), name="telegram-summary"),
                asyncio.create_task(self._commands_loop(), name="telegram-commands"),
            ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def _send_http(self, token: str, chat_id: str, text: str) -> None:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram: {data.get('description', r.status_code)}")

    async def deliver(self, text: str) -> None:
        cfg = self.db.get_setting("telegram", {}) or {}
        token = self._token()
        if not token or not cfg.get("chat_id"):
            raise StoreError("Telegram не налаштовано")
        await self._send(token, cfg["chat_id"], text)
        self.sent += 1
        self.last_error = None

    async def _sender(self) -> None:
        while True:
            text = await self.queue.get()
            try:
                await self.deliver(text)
            except Exception as e:
                self.last_error = self.bus.clean(str(e))[:200]
            await asyncio.sleep(SEND_SPACING)

    # MARK: Commands

    async def _get_updates_http(self, token: str, offset: int | None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"timeout": POLL_TIMEOUT, "allowed_updates": '["message"]'}
        if offset is not None:
            params["offset"] = offset
        async with httpx.AsyncClient(timeout=POLL_TIMEOUT + 10) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params)
            data = r.json()
            if not data.get("ok"):
                raise RuntimeError(f"Telegram getUpdates: {data.get('description', r.status_code)}")
            return data.get("result", [])

    async def _set_commands_http(self, token: str, commands: list[dict[str, str]]) -> None:
        # the "/" menu, in private chats and groups alike: in a group Telegram then sends
        # /summary@bot, which reaches the bot even in privacy mode
        async with httpx.AsyncClient(timeout=15) as client:
            for scope in ({"type": "default"}, {"type": "all_group_chats"}):
                r = await client.post(
                    f"https://api.telegram.org/bot{token}/setMyCommands",
                    json={"commands": commands, "scope": scope},
                )
                if not r.json().get("ok"):
                    raise RuntimeError(f"Telegram setMyCommands: {r.json().get('description')}")

    def menu(self) -> list[dict[str, str]]:
        items = [{"command": n, "description": d[:256]} for n, (d, _) in self.commands.items()]
        return items + [{"command": "help", "description": "список команд"}]

    def _ours(self, chat: dict[str, Any], chat_id: str) -> bool:
        if chat_id.startswith("@"):
            return ("@" + str(chat.get("username") or "")).lower() == chat_id.lower()
        return str(chat.get("id")) == chat_id

    def help_text(self) -> str:
        lines = [f"/{name} — {html.escape(desc)}" for name, (desc, _) in self.commands.items()]
        return "\n".join(["<b>Команди</b> (нічого не торгують):", *lines, "/help — цей список"])

    async def reply_to(self, text: str, who: str = "") -> str | None:
        """The reply to a message in our chat; None when it is not a command. A handler that
        takes parameters gets the words after the command and the sender's name (/used m54)."""
        if not text.startswith("/"):
            return None
        name, *args = text.split()
        name = name[1:].split("@")[0].lower()
        if name in ("help", "start"):
            return self.help_text()
        command = self.commands.get(name)
        if command is None:
            return f"Невідома команда /{html.escape(name)}. /help — список."
        try:
            handler = command[1]
            if inspect.signature(handler).parameters:
                return await handler(args, who)
            return await handler()
        except Exception as e:
            return f"⚠️ /{name}: {html.escape(self.bus.clean(f'{type(e).__name__}: {e}')[:200])}"

    async def handle_update(self, update: dict[str, Any], chat_id: str) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat") or {}
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return
        if not self._ours(chat, chat_id):
            key = str(chat.get("id"))
            if key not in self._ignored_chats:  # once per chat: no log spam
                self._ignored_chats.add(key)
                self.bus.emit(
                    "security",
                    f"Telegram: command from another chat {key} ignored",
                    level="warning",
                )
            return
        sender = msg.get("from") or {}
        who = str(sender.get("first_name") or sender.get("username") or "")
        reply = await self.reply_to(text, who)
        for part in split_messages(reply or ""):
            await self.deliver(part)

    async def _commands_loop(self) -> None:
        offset: int | None = self.db.get_setting("telegram_update_offset")
        while True:
            cfg = self.db.get_setting("telegram", {}) or {}
            token = self._token()
            if not token or not cfg.get("chat_id") or not self.commands:
                await asyncio.sleep(POLL_RETRY_SEC)
                continue
            try:
                if self._menu_sent != self.menu():  # once per run (and when the list changes)
                    await self._set_commands(token, self.menu())
                    self._menu_sent = self.menu()
                if offset is None:  # first run: skip what was sent before the bot listened
                    last = await self._get_updates(token, -1)
                    offset = (last[-1]["update_id"] + 1) if last else 0
                    self.db.set_setting("telegram_update_offset", offset)
                    continue
                for update in await self._get_updates(token, offset):
                    offset = int(update["update_id"]) + 1
                    self.db.set_setting("telegram_update_offset", offset)
                    # answered aside: a slow reply never holds up the next commands
                    task = asyncio.create_task(self.handle_update(update, str(cfg["chat_id"])))
                    self._replies.add(task)
                    task.add_done_callback(self._replies.discard)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = self.bus.clean(f"commands: {e}")[:200]
                await asyncio.sleep(POLL_RETRY_SEC)

    async def test(self) -> None:
        await self.deliver("✅ <b>Omni dashboard</b>: Telegram підключено")

    async def _summary_loop(self) -> None:
        # the last send time is kept in the DB: a dashboard restart must not reset the timer
        # (several restarts a day meant a 3 h summary never came)
        if not self.db.get_setting("telegram_summary_at"):
            self.db.set_setting("telegram_summary_at", time.time())
        while True:
            await asyncio.sleep(60)
            cfg = self.config()
            hours = cfg["summary_hours"]
            if not cfg["configured"] or not cfg["enabled"] or not hours or not self.summary:
                self.db.set_setting("telegram_summary_at", time.time())
                continue
            last = float(self.db.get_setting("telegram_summary_at") or 0)
            if time.time() - last < hours * 3600:
                continue
            self.db.set_setting("telegram_summary_at", time.time())
            try:
                for part in split_messages(await self.summary()):
                    self.enqueue(part)
            except Exception as e:
                self.last_error = self.bus.clean(f"summary: {e}")[:200]

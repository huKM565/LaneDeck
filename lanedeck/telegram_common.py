"""Shared Telegram widgets and conversation states."""
from collections.abc import Sequence
from urllib.parse import urlsplit
from typing import TypeVar

from aiogram.exceptions import TelegramBadRequest
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from .models import Room, Traffic
from .service import human_bytes

PAGE_SIZE = 6
PLATFORMS = {"jitsi": "Jitsi", "telemost": "Телемост", "vkcalls": "VK Calls"}
PLATFORM_SHORT = {"jitsi": "Jitsi", "telemost": "Телемост", "vkcalls": "VK"}
COMMANDS = ("start", "rooms", "subs", "help", "cancel")
Item = TypeVar("Item")


class Action(CallbackData, prefix="ld"):
    name: str
    target: int = 0
    page: int = 0
    token: str = ""


class RoomSetup(StatesGroup):
    platform = State()
    count = State()
    vk_auth = State()
    vk_qr = State()
    vk_token = State()
    vk_link = State()
    telemost_cookie = State()
    telemost_link = State()
    name = State()
    review = State()
    creating = State()


class RoomRename(StatesGroup):
    waiting = State()


class KeySetup(StatesGroup):
    providers = State()
    details = State()
    rooms = State()
    name = State()
    review = State()


def clamp_bytes(value: str, limit: int) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    return raw[: limit - 3].decode("utf-8", "ignore") + "…"


def button(label: str, name: str, target: int = 0, page: int = 0, token: str = "") -> InlineKeyboardButton:
    label = clamp_bytes(label, 64)
    data = Action(name=name, target=target, page=page, token=token).pack()
    return InlineKeyboardButton(text=short(label, 64), callback_data=data)


def short(value: str, limit: int = 100) -> str:
    value = " ".join(value.split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def paginate(items: Sequence[Item], page: int) -> tuple[Sequence[Item], int, int]:
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * PAGE_SIZE
    return items[start:start + PAGE_SIZE], page, pages


def navigation(name: str, page: int, pages: int, target: int = 0, token: str = "") -> list[InlineKeyboardButton]:
    if pages <= 1:
        return []
    row = []
    if page:
        row.append(button("⬅️ Предыдущая", name, target, page - 1, token))
    row.append(button(f"{page + 1} / {pages}", "idle"))
    if page + 1 < pages:
        row.append(button("Следующая ➡️", name, target, page + 1, token))
    return row


def traffic_line(traffic: Traffic, today: bool = False) -> str:
    up, down = (traffic.today_up, traffic.today_down) if today else (traffic.up, traffic.down)
    return f"↑ {human_bytes(up)}  ↓ {human_bytes(down)}"


def room_state(room: Room) -> str:
    if room.deleted:
        return "🗑 Удалена"
    if not room.running:
        return "⚪ Остановлена"
    if room.last_link == "up":
        return "🟢 Работает"
    if room.last_error:
        return "🔴 Ошибка подключения"
    return "🟡 Подключается"


def origin_message(event: Message | CallbackQuery) -> Message:
    if isinstance(event, Message):
        return event
    assert isinstance(event.message, Message)
    return event.message


async def render(event: Message | CallbackQuery, text: str, rows: list[list[InlineKeyboardButton]]) -> None:
    message = origin_message(event)
    markup = InlineKeyboardMarkup(inline_keyboard=[row for row in rows if row])
    options = {"parse_mode": "HTML", "link_preview_options": LinkPreviewOptions(is_disabled=True), "reply_markup": markup}
    if isinstance(event, CallbackQuery) and message.text is not None:
        if message.text == text and message.reply_markup == markup:
            return
        try:
            await message.edit_text(text, **options)
            return
        except TelegramBadRequest as exc:
            reason = exc.message.lower()
            if "message is not modified" in reason:
                return
            if "message to edit not found" not in reason and "message can't be edited" not in reason:
                raise
    await message.answer(text, **options)


def instance_tag(reference: str) -> str:
    try:
        host = urlsplit(reference).hostname or ""
    except ValueError:
        return "Jitsi"
    for prefix in ("meet.", "jitsi.", "conf.", "web."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    parts = host.split(".")
    if len(parts) > 1:
        parts = parts[:-1]
    return (parts[0].title() if parts and parts[0] else "Jitsi")


def room_tag(room) -> str:
    return instance_tag(room.room_ref) if room.platform == "jitsi" else PLATFORM_SHORT.get(room.platform, room.platform)

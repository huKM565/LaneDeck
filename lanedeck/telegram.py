import logging
from collections.abc import Sequence
from contextlib import suppress
from secrets import token_hex
from typing import TypeVar

from aiogram import BaseMiddleware, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from .models import AccessKey, Room, Traffic
from .service import Service, clean_name, human_bytes, memory_warning


PAGE_SIZE = 8
PLATFORMS = {"jitsi": "Mamba / Jitsi", "vkcalls": "VK Calls", "salutejazz": "SaluteJazz"}
COMMANDS = ("start", "help", "rooms", "room_add", "keys", "subscriptions", "key_new", "key", "master", "status", "cancel")
LOG = logging.getLogger(__name__)
Item = TypeVar("Item")


class Action(CallbackData, prefix="ld"):
    name: str
    target: int = 0
    page: int = 0
    token: str = ""


class RoomSetup(StatesGroup):
    name = State()
    platform = State()
    count = State()
    vk_link = State()


class KeySetup(StatesGroup):
    name = State()
    rooms = State()


class Confirmation(StatesGroup):
    waiting = State()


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
    row = []
    if page:
        row.append(button("‹ Предыдущая", name, target, page - 1, token))
    row.append(button(f"{page + 1} / {pages}", "idle"))
    if page + 1 < pages:
        row.append(button("Следующая ›", name, target, page + 1, token))
    return row


def traffic_line(traffic: Traffic, today: bool = False) -> str:
    up, down = (traffic.today_up, traffic.today_down) if today else (traffic.up, traffic.down)
    return f"↑ {human_bytes(up)}  ↓ {human_bytes(down)}"


def room_state(room: Room) -> str:
    if room.deleted:
        return "удалена"
    if room.last_error and room.last_link != "up" and room.running:
        return "failed"
    return "active" if room.running else "inactive"


def origin_message(event: Message | CallbackQuery) -> Message:
    if isinstance(event, Message):
        return event
    assert isinstance(event.message, Message)
    return event.message


async def render(event: Message | CallbackQuery, text: str, rows: list[list[InlineKeyboardButton]]) -> None:
    message = origin_message(event)
    markup = InlineKeyboardMarkup(inline_keyboard=rows)
    options = {"parse_mode": None, "link_preview_options": LinkPreviewOptions(is_disabled=True), "reply_markup": markup}
    if isinstance(event, CallbackQuery):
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


class HandlerErrors(BaseMiddleware):
    async def __call__(self, handler, event, data):
        try:
            if isinstance(event, CallbackQuery):
                with suppress(TelegramBadRequest):
                    await event.answer()
            return await handler(event, data)
        except (ValueError, RuntimeError) as exc:
            message = short(str(exc), 900) or "Операция завершилась с ошибкой."
        except Exception as exc:
            LOG.error("Telegram handler failed (%s)", type(exc).__name__)
            message = "Операция завершилась с ошибкой. Подробности в журнале сервиса."

        with suppress(TelegramAPIError):
            await origin_message(event).answer(message, parse_mode=None)


class TelegramUI:
    def __init__(self, service: Service, owner_id: int, on_bind=None):
        self.service = service
        self.owner_id = owner_id
        self.on_bind = on_bind
        self.router = Router(name="lanedeck")

        async def owner_callback(event: CallbackQuery) -> bool:
            return (
                (self.owner_id == 0 or event.from_user.id == self.owner_id)
                and isinstance(event.message, Message)
                and event.message.chat.id == event.from_user.id
                and event.message.chat.type == ChatType.PRIVATE
            )

        async def owner_message(event: Message) -> bool:
            return (
                event.chat.type == ChatType.PRIVATE
                and event.chat.id == event.from_user.id
                and (self.owner_id == 0 or event.from_user.id == self.owner_id)
            )

        self.router.message.filter(owner_message)
        self.router.callback_query.filter(owner_callback)
        errors = HandlerErrors()
        self.router.message.middleware(errors)
        self.router.callback_query.middleware(errors)

        async def unbound(event, **kwargs):
            return self.owner_id == 0

        self.router.message.register(self.bind_owner, unbound)
        self.router.message.register(self.command, Command(*COMMANDS))
        plain_text = F.text & ~F.text.startswith("/")
        self.router.message.register(self.room_name, RoomSetup.name, plain_text)
        self.router.message.register(self.room_count, RoomSetup.count, plain_text)
        self.router.message.register(self.vk_link, RoomSetup.vk_link, plain_text)
        self.router.message.register(self.key_name, KeySetup.name, plain_text)

        actions = {
            self.main_action: ("home", "rooms", "keys", "subs", "status", "archive", "room_add", "key_new"),
            self.room_action: ("room", "check", "start", "stop", "delete"),
            self.key_action: ("key", "download", "edit", "revoke"),
            self.room_wizard_action: ("default", "platform", "jitsi", "instance"),
            self.key_wizard_action: ("select", "toggle", "select_all", "clear_all", "save"),
            self.confirm_action: ("confirm", "discard"),
            self.cancel: ("cancel",),
            self.idle: ("idle",),
        }
        for handler, names in actions.items():
            self.router.callback_query.register(handler, Action.filter(F.name.in_(names)))
        self.router.callback_query.register(self.stale_action)

    async def stale_action(self, event: CallbackQuery) -> None:
        await event.answer("Кнопка устарела.", show_alert=True)

    async def command(self, event: Message, command: CommandObject, state: FSMContext) -> None:
        await state.clear()
        name = command.command
        if name in ("start", "help", "cancel"):
            await self.home(event)
        elif name == "master":
            await self.send_file(event, self.service.master_subscription(), "lanedeck-master.txt")
        elif name == "key":
            key_name = (command.args or "").strip()
            if not key_name:
                await event.answer("Укажите имя ключа после /key.", parse_mode=None)
                return
            await self.key_card(event, self.service.get_key(key_name).id, 0)
        else:
            await self.open_main(event, state, "subs" if name == "subscriptions" else name, 0)

    async def main_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        await self.open_main(event, state, callback_data.name, callback_data.page)

    async def open_main(self, event: Message | CallbackQuery, state: FSMContext, name: str, page: int) -> None:
        if name == "home":
            await self.home(event)
        elif name == "rooms":
            await self.rooms(event, page)
        elif name in ("keys", "subs"):
            await self.keys(event, name, page)
        elif name == "status":
            await self.status(event, page)
        elif name == "archive":
            await self.send_file(event, self.service.subscriptions_archive(), "lanedeck-subscriptions.zip")
        elif name == "room_add":
            await self.start_room_wizard(event, state)
        elif name == "key_new":
            await self.start_key_wizard(event, state)

    async def home(self, event: Message | CallbackQuery) -> None:
        room_count = len(self.service.list_rooms())
        key_count = sum(key.revoked_at is None for key in self.service.list_keys())
        bonding = "включён" if self.service.settings.bonding else "выключен"
        text = (
            f"Lanedeck\nКомнат: {room_count} · Ключей: {key_count} · Бондинг {bonding}\n\n"
            "/rooms — комнаты\n/room_add — создать комнату\n"
            "/keys — ключи и архив\n/key_new — создать ключ\n/key <имя> — карточка ключа\n"
            "/subscriptions — персональные файлы\n/master — файл владельца\n/status — состояние сервисов"
        )
        await render(event, text, [
            [button("Комнаты", "rooms"), button("Ключи", "keys")],
            [button("Подписки", "subs"), button("Статус", "status")],
        ])

    async def rooms(self, event: Message | CallbackQuery, page: int) -> None:
        rooms, page, pages = paginate(self.service.list_rooms(), page)
        rows = [
            [button(f"{short(room.name, 32)} · {room_state(room)} · {short(room.last_link, 12)}", "room", room.id, page)]
            for room in rooms
        ]
        rows += [navigation("rooms", page, pages), [button("Добавить комнату", "room_add"), button("Меню", "home")]]
        await render(event, "Комнаты" if rooms else "Комнат пока нет.", rows)

    async def room_card(self, event: Message | CallbackQuery, room: Room, page: int = 0) -> None:
        reference = room.room_ref.partition(":")[0] if room.platform == "salutejazz" else room.room_ref
        lines = [
            short(room.name, 140),
            f"{PLATFORMS.get(room.platform, room.platform)} · {room.transport}",
            short(reference, 500),
            f"Релей: {room_state(room)} · link: {short(room.last_link, 30)}",
            f"Сегодня (UTC): {traffic_line(self.service.room_traffic(room.id), today=True)}",
        ]
        if room.last_error:
            lines += [short(room.last_error, 700), f"journalctl -u {room.unit}"]
        rows = [[button("К комнатам", "rooms", page=page)]]
        if not room.deleted:
            label, action = ("Стоп", "stop") if room.running else ("Старт", "start")
            rows[:0] = [
                [button("Проверить", "check", room.id, page), button(label, action, room.id, page)],
                [button("Удалить", "delete", room.id, page)],
            ]
        await render(event, "\n".join(lines), rows)

    async def room_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        action = callback_data.name
        room = self.service.get_room(callback_data.target)
        if action == "room":
            await self.room_card(event, room, callback_data.page)
        elif action == "check":
            room = await self.service.check_room(room.id)
            await self.room_card(event, room, callback_data.page)
        elif not room.deleted:
            verb = {"start": "Запустить", "stop": "Остановить", "delete": "Удалить"}[action]
            text = f"{verb} комнату «{short(room.name, 140)}»?"
            await self.ask_confirmation(event, state, callback_data, text)

    async def keys(self, event: Message | CallbackQuery, view: str, page: int) -> None:
        keys = self.service.list_keys()
        if view == "subs":
            keys = [key for key in keys if key.revoked_at is None]
        keys, page, pages = paginate(keys, page)
        lines = ["Персональные подписки" if view == "subs" else "Ключи"]
        rows = []
        for key in keys:
            traffic = self.service.key_traffic(key.id)
            status = self.key_state(key, self.service.key_pending(key.id))
            lines.append(
                f"{short(key.name, 80)} · {status}\n"
                f"  Всего {traffic_line(traffic)} · Сегодня (UTC) {traffic_line(traffic, today=True)}"
            )
            destination = "download" if view == "subs" else "key"
            rows.append([button(key.name, destination, key.id)])
        if not keys:
            lines.append("Пока пусто.")
        rows.append(navigation(view, page, pages))
        if view == "keys":
            rows += [[button("Создать ключ", "key_new"), button("Скачать все файлы (ZIP)", "archive")]]
        rows.append([button("Меню", "home")])
        await render(event, "\n\n".join(lines), rows)

    @staticmethod
    def key_state(key: AccessKey, pending: bool) -> str:
        if key.revoked_at is not None:
            return "отзывается" if pending else "отозван"
        return "обновляется" if pending else "действует"

    async def key_card(self, event: Message | CallbackQuery, key_id: int, page: int) -> None:
        key = self.service.get_key(key_id)
        pending = {room.id: room for room in self.service.key_pending(key.id)}
        all_rooms = {room.id: room for room in self.service.key_rooms(key.id)}
        rooms, page, pages = paginate(list((all_rooms | pending).values()), page)
        traffic = self.service.key_traffic(key.id)
        lines = [
            f"{short(key.name, 140)} · {self.key_state(key, bool(pending))}",
            f"Всего: {traffic_line(traffic)}",
            f"Сегодня (UTC): {traffic_line(traffic, today=True)}",
        ]
        if pending:
            lines.append(f"Ожидается подтверждение от релеев: {len(pending)}")
        lines.append(f"Комнат: {len(all_rooms)}")
        for room in rooms:
            status = []
            if room.deleted:
                status.append("комната удалена")
            elif room.id not in all_rooms:
                status.append("доступ убирается")
            if room.id in pending:
                status.append("ожидается подтверждение")
            label = short(room.name, 95)
            if status:
                label += f" ({', '.join(status)})"
            lines.append(f"{label}\n  {traffic_line(self.service.key_traffic(key.id, room.id))} за всё время")
        rows = [navigation("key", page, pages, key.id)]
        if key.revoked_at is None:
            if not pending and any(not room.deleted for room in all_rooms.values()):
                rows.append([button("Скачать файл", "download", key.id)])
            rows.append([button("Изменить комнаты", "edit", key.id), button("Отозвать", "revoke", key.id, page)])
        rows.append([button("К ключам", "keys")])
        await render(event, "\n".join(lines), rows)

    async def key_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        key_id = callback_data.target
        action = callback_data.name
        if action == "key":
            await self.key_card(event, key_id, callback_data.page)
        elif action == "download":
            await self.send_key(event, key_id)
        else:
            key = self.service.get_key(key_id)
            if key.revoked_at is not None:
                raise ValueError("Ключ отозван.")
            if action == "edit":
                room_ids = [room.id for room in self.service.key_rooms(key_id) if not room.deleted]
                await self.start_selection(event, state, key.name, key.id, room_ids)
            else:
                text = f"Отозвать ключ «{short(key.name, 140)}»?"
                await self.ask_confirmation(event, state, callback_data, text)

    async def status(self, event: Message | CallbackQuery, page: int) -> None:
        summary = await self.service.status()
        lines = [f"{short(name, 80)}: {short(value, 300)}" for name, value in summary.items()]
        lines.extend(
            f"{short(room.name, 90)} · {room_state(room)} · link: {short(room.last_link, 30)}"
            for room in self.service.list_rooms()
        )
        rows, page, pages = paginate(lines, page)
        body = "\n".join(rows) or "Сервисы пока не настроены."
        markup = [navigation("status", page, pages), [button("Комнаты", "rooms"), button("Меню", "home")]]
        await render(event, f"Состояние сервисов\n\n{body}", markup)

    async def send_key(self, event: Message | CallbackQuery, key_id: int) -> None:
        await self.send_file(event, self.service.key_subscription(key_id), f"lanedeck-key-{key_id}.txt")

    @staticmethod
    async def send_file(event: Message | CallbackQuery, content: bytes, filename: str) -> None:
        await origin_message(event).answer_document(BufferedInputFile(content, filename))

    async def start_room_wizard(self, event: Message | CallbackQuery, state: FSMContext) -> None:
        token = await self.begin(state, RoomSetup.name)
        await render(event, "Введите имя комнаты или используйте её будущий slug.", [
            [button("Имя по умолчанию", "default", token=token)],
            [button("Отмена", "cancel", token=token)],
        ])

    async def room_name(self, event: Message, state: FSMContext) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя комнаты.")
        await self.pick_platform(event, state, name)

    async def pick_platform(self, event: Message | CallbackQuery, state: FSMContext, name: str) -> None:
        data = await state.update_data(room_name=name)
        await state.set_state(RoomSetup.platform)
        token = data["token"]
        rows = [[button(label, "platform", target=index, token=token)] for index, label in enumerate(PLATFORMS.values())]
        rows.append([button("Отмена", "cancel", token=token)])
        await render(event, "Выберите платформу комнаты.", rows)

    async def room_wizard_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        action = callback_data.name
        if action in ("jitsi", "instance"):
            expected = RoomSetup.count
        else:
            expected = RoomSetup.name if action == "default" else RoomSetup.platform
        data = await self.wizard(state, callback_data.token, expected)
        token = data["token"]
        if action == "default":
            await self.pick_platform(event, state, "")
        elif action == "platform":
            platforms = tuple(PLATFORMS)
            target = callback_data.target
            if not 0 <= target < len(platforms):
                raise ValueError("Платформа недоступна.")
            platform = platforms[target]
            if platform == "jitsi":
                await self.ask_room_count(event, state, "jitsi", token)
            elif platform == "vkcalls":
                await state.set_state(RoomSetup.vk_link)
                await render(event, "Пришлите ссылку на звонок VK Calls.", [[button("Отмена", "cancel", token=token)]])
            else:
                await self.ask_room_count(event, state, platform, token)
        elif action == "jitsi":
            await self.pick_jitsi(event, callback_data.page, token)
        else:
            instances = self.service.settings.jitsi
            target = callback_data.target
            if not 0 <= target < len(instances):
                raise ValueError("Инстанс Jitsi недоступен.")
            await self.submit_room(event, state, data["room_name"], "jitsi", instances[target], data.get("room_count", 1))

    async def pick_jitsi(self, event: CallbackQuery, page: int, token: str) -> None:
        instances, page, pages = paginate(self.service.settings.jitsi, page)
        rows = [
            [button(instance, "instance", target=index, token=token)]
            for index, instance in enumerate(instances, page * PAGE_SIZE)
        ]
        rows += [navigation("jitsi", page, pages, token=token), [button("Отмена", "cancel", token=token)]]
        text = "Выберите инстанс Jitsi." if instances else "Инстансы Jitsi не настроены."
        await render(event, text, rows)

    async def vk_link(self, event: Message, state: FSMContext) -> None:
        data = await state.get_data()
        await self.submit_room(event, state, data["room_name"], "vkcalls", event.text.strip())

    async def ask_room_count(self, event: Message | CallbackQuery, state: FSMContext, platform: str, token: str) -> None:
        await state.update_data(room_platform=platform)
        await state.set_state(RoomSetup.count)
        await render(event, "Сколько комнат создать? Напишите число от 1 до 20.", [
            [button("Отмена", "cancel", token=token)],
        ])

    async def room_count(self, event: Message, state: FSMContext) -> None:
        try:
            count = int(event.text.strip())
        except ValueError:
            raise ValueError("Нужно целое число от 1 до 20.") from None
        if not 1 <= count <= 20:
            raise ValueError("Нужно число от 1 до 20.")
        data = await state.update_data(room_count=count)
        if data.get("room_platform") == "jitsi":
            await self.pick_jitsi(event, 0, data["token"])
        else:
            await self.submit_room(event, state, data["room_name"], data["room_platform"], None, count)

    async def submit_room(self, event: Message | CallbackQuery, state: FSMContext, name: str, platform: str, reference: str | None = None, count: int = 1) -> None:
        plural = f"комнаты: {count}. Релеи могут запускаться до 90 секунд." if count > 1 else "комнату. Релей может запускаться до 90 секунд."
        await origin_message(event).answer(f"Создаю {plural}", parse_mode=None)
        created = []
        try:
            for index in range(count):
                room_name = f"{name}-{index + 1}" if count > 1 and name else name
                created.append(await self.service.create_room(room_name, platform, reference))
        except Exception:
            if created:
                await origin_message(event).answer(
                    f"Создано комнат: {len(created)} из {count}. Остановка из-за ошибки.", parse_mode=None,
                )
            raise
        warning = memory_warning()
        if warning:
            await origin_message(event).answer(warning, parse_mode=None)
        await state.clear()
        if count == 1:
            await self.room_card(event, created[0])
        else:
            await self.rooms(event, 0)

    async def start_key_wizard(self, event: Message | CallbackQuery, state: FSMContext) -> None:
        token = await self.begin(state, KeySetup.name)
        await render(event, "Введите имя нового ключа.", [[button("Отмена", "cancel", token=token)]])

    async def key_name(self, event: Message, state: FSMContext) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя ключа.")
        await self.start_selection(event, state, name)

    async def start_selection(self, event: Message | CallbackQuery, state: FSMContext, name: str, key_id: int | None = None, room_ids: list[int] | None = None) -> None:
        token = await self.begin(state, KeySetup.rooms, key_id=key_id, key_name=name, selected=room_ids or [])
        rooms = self.service.list_rooms()
        await self.room_picker(event, rooms, set(room_ids or []), 0, token)

    async def room_picker(self, event: Message | CallbackQuery, rooms: list[Room], selected: set[int], page: int, token: str) -> None:
        page_rooms, page, pages = paginate(rooms, page)
        rows = [
            [button(f"{'✓' if room.id in selected else '○'} {short(room.name, 56)}", "toggle", room.id, page, token)]
            for room in page_rooms
        ]
        rows.append(navigation("select", page, pages, token=token))
        if rooms:
            rows.append([
                button("Выбрать все", "select_all", page=page, token=token),
                button("Снять выбор", "clear_all", page=page, token=token),
            ])
        rows.append([button("Сохранить", "save", token=token), button("Отмена", "cancel", token=token)])
        await render(event, f"Выберите комнаты для ключа. Выбрано {len(selected)} из {len(rooms)}.", rows)

    async def key_wizard_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token, KeySetup.rooms)
        rooms = self.service.list_rooms()
        available = {room.id for room in rooms}
        selected = available.intersection(data["selected"])
        action = callback_data.name
        if action == "save":
            if not selected:
                raise ValueError("Выберите хотя бы одну комнату.")
            if data["key_id"] is None:
                key = await self.service.create_key(data["key_name"], sorted(selected))
            else:
                key = await self.service.replace_key_rooms(data["key_id"], sorted(selected))
            await state.clear()
            await self.key_card(event, key.id, 0)
            if not self.service.key_pending(key.id):
                await self.send_key(event, key.id)
            return
        if action == "toggle" and callback_data.target in available:
            selected.symmetric_difference_update([callback_data.target])
        elif action == "select_all":
            selected = available
        elif action == "clear_all":
            selected.clear()
        await state.update_data(selected=sorted(selected))
        await self.room_picker(event, rooms, selected, callback_data.page, data["token"])

    async def ask_confirmation(self, event: CallbackQuery, state: FSMContext, action: Action, text: str) -> None:
        token = await self.begin(state, Confirmation.waiting, operation=action.name, target=action.target, page=action.page)
        await render(event, text, [[button("Подтвердить", "confirm", token=token), button("Отмена", "discard", token=token)]])

    async def confirm_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token, Confirmation.waiting)
        await state.clear()
        operation, target, page = data["operation"], data["target"], data["page"]
        if callback_data.name == "discard":
            if operation == "revoke":
                await self.key_card(event, target, page)
            else:
                await self.room_card(event, self.service.get_room(target), page)
        elif operation == "revoke":
            await self.service.revoke_key(target)
            await self.key_card(event, target, page)
        elif operation == "delete":
            await self.service.delete_room(target)
            await self.rooms(event, page)
        else:
            room = await self.service.change_room_state(target, running=operation == "start")
            await self.room_card(event, room, page)

    async def cancel(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        await render(event, "Действие отменено.", [[button("Меню", "home")]])

    async def idle(self, event: CallbackQuery) -> None:
        pass

    async def bind_owner(self, event: Message) -> None:
        if self.owner_id != 0:
            return
        if self.on_bind is not None:
            self.on_bind(event.from_user.id)
        self.owner_id = event.from_user.id
        LOG.info("Владелец привязан: %s", self.owner_id)
        await origin_message(event).answer(
            "Владелец привязан. Это сообщение и все будущие команды доступны только вам.",
            parse_mode=None,
        )
        await self.home(event)

    @staticmethod
    async def begin(state: FSMContext, step: State, **data) -> str:
        token = token_hex(5)
        await state.set_data({"token": token, **data})
        await state.set_state(step)
        return token

    @staticmethod
    async def wizard(state: FSMContext, token: str, step: State | None = None) -> dict:
        data = await state.get_data()
        if not token or data.get("token") != token or (step is not None and await state.get_state() != step.state):
            raise ValueError("Кнопка устарела. Откройте действие заново.")
        return data


def create_dispatcher(service: Service, owner_id: int, on_bind=None) -> Dispatcher:
    dispatcher = Dispatcher(storage=MemoryStorage(), events_isolation=SimpleEventIsolation())
    dispatcher.include_router(TelegramUI(service, owner_id, on_bind).router)
    return dispatcher

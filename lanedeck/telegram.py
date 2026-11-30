import logging
from collections.abc import Sequence
from contextlib import suppress
from html import escape
from secrets import token_hex
from typing import TypeVar

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LinkPreviewOptions,
    Message,
)

from .direct import PROTOCOLS, normalize_host
from .models import AccessKey, Room, Traffic
from .service import Service, clean_name, human_bytes, memory_warning

PAGE_SIZE = 8
PLATFORMS = {"jitsi": "Mamba / Jitsi", "vkcalls": "VK Calls", "salutejazz": "SaluteJazz"}
COMMANDS = ("start", "help", "cancel")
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
    jazz_link = State()


class KeySetup(StatesGroup):
    name = State()
    rooms = State()


class ServerSetup(StatesGroup):
    host = State()
    certificate = State()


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


class HandlerErrors(BaseMiddleware):
    async def __call__(self, handler, event, data):
        try:
            if isinstance(event, CallbackQuery):
                with suppress(TelegramBadRequest):
                    await event.answer()
            return await handler(event, data)
        except (ValueError, RuntimeError) as exc:
            message = short(str(exc), 900) or "Операция завершилась с ошибкой."
        except Exception as exc:  # noqa: BLE001 -- Telegram boundary hides unexpected errors and secrets from chat.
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
        self.router.message.register(self.jazz_link, RoomSetup.jazz_link, plain_text)
        self.router.message.register(self.key_name, KeySetup.name, plain_text)
        self.router.message.register(self.server_host, ServerSetup.host, plain_text)
        self.router.message.register(self.unrecognized)

        actions = {
            self.main_action: ("home", "rooms", "keys", "status", "archive", "room_add", "key_new", "direct_setup", "direct_retry"),
            self.room_action: ("room", "check", "start", "stop", "delete"),
            self.key_action: ("key", "download", "edit", "revoke"),
            self.room_wizard_action: ("default", "platform", "jitsi", "instance", "count"),
            self.key_wizard_action: ("select", "toggle", "select_all", "clear_all", "save", "proto"),
            self.certificate_action: ("cert_yes", "cert_skip"),
            self.suggested_host_action: ("host_use",),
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
        if command.command == "help":
            await render(event, "❔ <b>Как пользоваться LaneDeck</b>\n\n"
                         "1. В «Ключах» выберите комнаты, VLESS или Hysteria2.\n"
                         "2. Для комнат сначала добавьте их в разделе «Комнаты». Прямые подключения бот подготовит сам.\n"
                         "3. Скачайте файл ключа и импортируйте его в MultiLane.\n\n"
                         "📊 В разделе «Сервер» — состояние служб и трафик.\n"
                         "Все действия доступны кнопками ниже.", [[button("🏠 Меню", "home")]])
        else:
            await self.home(event)

    async def unrecognized(self, event: Message, state: FSMContext) -> None:
        await state.clear()
        await render(event, "💡 Управление доступно через кнопки. Откройте главное меню, чтобы продолжить.",
                     [[button("🏠 Меню", "home")]])

    async def main_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        await self.open_main(event, state, callback_data.name, callback_data.page)

    async def open_main(self, event: Message | CallbackQuery, state: FSMContext, name: str, page: int) -> None:
        if name == "direct_setup":
            await self.ask_server_host(event, state)
        elif name == "direct_retry":
            await self.service.retry_connections()
            await self.status(event, 0)
        elif name == "home":
            await self.home(event)
        elif name == "rooms":
            await self.rooms(event, page)
        elif name == "keys":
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
        text = (f"🎛 <b>LaneDeck</b>\nВаш сервер под рукой.\n\n"
                f"🚪 Комнаты: <b>{room_count}</b>\n🔑 Действующие ключи: <b>{key_count}</b>\n"
                f"🔗 Объединение комнат: {bonding}\n\n")
        text += "Комнат пока нет. Начните с раздела «Комнаты»." if not room_count else "Выберите раздел ниже."
        await render(event, text, [
            [button("🚪 Комнаты", "rooms"), button("🔑 Ключи", "keys")],
            [button("📊 Сервер", "status")],
        ])

    async def rooms(self, event: Message | CallbackQuery, page: int) -> None:
        rooms, page, pages = paginate(self.service.list_rooms(), page)
        rows = [
            [button(f"{room_state(room).split()[0]} {short(room.name, 80)}", "room", room.id, page)]
            for room in rooms
        ]
        rows += [navigation("rooms", page, pages),
                 [button("➕ Добавить комнату", "room_add"), button("🔄 Обновить", "rooms", page=page)],
                 [button("🏠 Меню", "home")]]
        text = "🚪 <b>Комнаты</b>\n\nВыберите комнату, чтобы посмотреть трафик или управлять подключением."
        if not rooms:
            text = "🚪 <b>Комнаты</b>\n\nЗдесь пока пусто. Добавьте первую комнату — бот поможет с настройкой."
        await render(event, text, rows)

    async def room_card(self, event: Message | CallbackQuery, room: Room, page: int = 0) -> None:
        traffic = self.service.room_traffic(room.id)
        lines = [
            f"🚪 <b>{escape(short(room.name, 140))}</b>",
            f"{room_state(room)}\n📍 {escape(PLATFORMS.get(room.platform, room.platform))}",
            f"📈 Сегодня · UTC\n{traffic_line(traffic, today=True)}",
            f"📦 За всё время\n{traffic_line(traffic)}",
        ]
        if room.last_error:
            lines.append(f"⚠️ {escape(short(room.last_error, 700))}")
        rows = [[button("⬅️ К комнатам", "rooms", page=page), button("🏠 Меню", "home")]]
        if not room.deleted:
            label, action = ("⏸ Остановить", "stop") if room.running else ("▶️ Запустить", "start")
            rows[:0] = [
                [button("🔄 Проверить", "check", room.id, page), button(label, action, room.id, page)],
                [button("🗑 Удалить", "delete", room.id, page)],
            ]
        await render(event, "\n\n".join(lines), rows)

    async def room_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        action = callback_data.name
        room = self.service.get_room(callback_data.target)
        if action == "room":
            await self.room_card(event, room, callback_data.page)
        elif action == "check":
            room = await self.service.check_room(room.id)
            await self.room_card(event, room, callback_data.page)
        elif not room.deleted:
            verb = {"start": "Запустить", "stop": "Остановить", "delete": "Удалить"}[action]
            text = f"❓ <b>{verb} комнату «{escape(short(room.name, 140))}»?</b>"
            if action == "delete":
                text += "\n\nОна исчезнет из новых файлов подписок."
            await self.ask_confirmation(event, state, callback_data, text)

    async def keys(self, event: Message | CallbackQuery, view: str, page: int) -> None:
        keys = self.service.list_keys()
        keys, page, pages = paginate(keys, page)
        lines = ["🔑 <b>Ключи доступа</b>\nОтдельный ключ для каждого пользователя. Файл подключения — внутри карточки."]
        rows = []
        for key in keys:
            traffic = self.service.key_traffic(key.id)
            status = self.key_state(key, bool(self.service.key_pending(key.id) or self.service.key_direct_pending(key.id)))
            lines.append(
                f"<b>{escape(short(key.name, 80))}</b> · {status}\n"
                f"📦 {traffic_line(traffic)}"
            )
            rows.append([button(f"{status.split()[0]} {key.name}", "key", key.id)])
        if not keys:
            lines.append("Ключей пока нет. Создайте первый и выберите комнаты, VLESS или Hysteria2.")
        rows.append(navigation(view, page, pages))
        rows.append([button("➕ Создать ключ", "key_new")])
        if keys:
            rows.append([button("📦 Скачать все файлы (ZIP)", "archive")])
        rows.append([button("🏠 Меню", "home")])
        await render(event, "\n\n".join(lines), rows)

    @staticmethod
    def key_state(key: AccessKey, pending: bool) -> str:
        if key.revoked_at is not None:
            return "🟡 Отзывается" if pending else "🚫 Отозван"
        return "🟡 Применяется" if pending else "🟢 Действует"

    async def key_card(self, event: Message | CallbackQuery, key_id: int, page: int) -> None:
        key = self.service.get_key(key_id)
        pending = {room.id: room for room in self.service.key_pending(key.id)}
        direct_pending = self.service.key_direct_pending(key.id)
        protocols = self.service.key_protocols(key.id)
        all_rooms = {room.id: room for room in self.service.key_rooms(key.id)}
        rooms, page, pages = paginate(list((all_rooms | pending).values()), page)
        traffic = self.service.key_traffic(key.id)
        lines = [
            f"🔑 <b>{escape(short(key.name, 140))}</b>\n{self.key_state(key, bool(pending or direct_pending))}",
            f"📈 Сегодня · UTC\n{traffic_line(traffic, today=True)}",
            f"📦 За всё время\n{traffic_line(traffic)}",
        ]
        if pending:
            lines.append(f"⏳ Изменения ещё применяются. Комнат в очереди: {len(pending)}")
        if protocols:
            lines.append("🌐 <b>Прямые подключения</b>\n" + ", ".join(PROTOCOLS[item] for item in protocols))
        for job in direct_pending:
            message = job["last_error"] or "Подготовка / применение; это может занять несколько минут."
            lines.append(f"⏳ {PROTOCOLS[job['protocol']]}: {escape(short(message, 400))}")
        lines.append(f"🚪 <b>Доступные комнаты: {len(all_rooms)}</b>")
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
            lines.append(f"{escape(label)}\n{traffic_line(self.service.key_traffic(key.id, room.id))}")
        rows = [navigation("key", page, pages, key.id)]
        if key.revoked_at is None:
            if not pending and not direct_pending and (all_rooms or protocols):
                rows.append([button("📄 Скачать файл", "download", key.id)])
            rows.append([button("🌐 Подключения", "edit", key.id), button("🚫 Отозвать", "revoke", key.id, page)])
        if pending or direct_pending:
            rows.append([button("🔄 Обновить", "key", key.id, page)])
        if direct_pending:
            rows.append([button("🛠 Проверить сервер", "direct_retry")])
        rows.append([button("⬅️ К ключам", "keys"), button("🏠 Меню", "home")])
        await render(event, "\n\n".join(lines), rows)

    async def key_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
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
                await self.start_selection(event, state, key.name, key.id, room_ids, self.service.key_protocols(key_id))
            else:
                text = (f"🚫 <b>Отозвать ключ «{escape(short(key.name, 140))}»?</b>\n\n"
                        "Этот ключ больше не сможет подключаться к серверу. Отменить отзыв нельзя.")
                await self.ask_confirmation(event, state, callback_data, text)

    async def status(self, event: Message | CallbackQuery, page: int) -> None:
        summary = await self.service.status()
        states = {"active": "🟢 Работает", "inactive": "⚪ Остановлен", "failed": "🔴 Ошибка", "missing": "⚪ Не установлен"}
        lines = [f"<b>{escape(short(name, 80))}</b>\n{escape(states.get(value, short(value, 300)))}" for name, value in summary.items()]
        rows, page, pages = paginate(lines, page)
        body = "\n\n".join(rows) or "Сервисы пока не настроены."
        markup = [navigation("status", page, pages), [button("🔄 Обновить", "status", page=page), button("🏠 Меню", "home")]]
        markup.insert(1, [button("🌐 Адрес / сертификат", "direct_setup"), button("🛠 Применить ещё раз", "direct_retry")])
        await render(event, f"📊 <b>Сервер</b>\n\n{body}\n\n<i>Статистика обновляется раз в минуту. Сутки считаются по UTC.</i>", markup)

    async def send_key(self, event: Message | CallbackQuery, key_id: int) -> None:
        await self.send_file(event, self.service.key_subscription(key_id), f"lanedeck-key-{key_id}.txt")

    @staticmethod
    async def send_file(event: Message | CallbackQuery, content: bytes, filename: str) -> None:
        await origin_message(event).answer_document(
            BufferedInputFile(content, filename),
            caption="📦 Персональные подписки для MultiLane." if filename.endswith(".zip") else "📄 Импортируйте этот файл в MultiLane, чтобы подключиться.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button("🔑 Ключи", "keys"), button("🏠 Меню", "home")]]),
        )

    async def start_room_wizard(self, event: Message | CallbackQuery, state: FSMContext) -> None:
        token = await self.begin(state, RoomSetup.name)
        await render(event, "➕ <b>Новая комната</b>\n\nКак её назвать? Напишите имя или оставьте автоматическое.", [
            [button("🎲 Имя по умолчанию", "default", token=token)],
            [button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")],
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
        rows = [[button(f"{icon} {label}", "platform", target=index, token=token)] for index, (icon, label) in enumerate(zip(("🌐", "💬", "🎷"), PLATFORMS.values()))]
        rows.append([button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")])
        await render(event, "📍 <b>Площадка</b>\n\nГде создать комнату?", rows)

    async def room_wizard_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        action = callback_data.name
        if action in ("jitsi", "instance", "count"):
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
                await self.ask_room_count(event, state, "vkcalls", token)
            else:
                await state.update_data(room_platform=platform)
                await state.set_state(RoomSetup.jazz_link)
                await render(event, "🎷 <b>SaluteJazz</b>\n\nSaluteJazz больше не создаёт встречи анонимно. Создайте встречу в приложении SaluteJazz и пришлите её код и пароль в формате <code>код:пароль</code>.",
                             [[button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")]])
        elif action == "count":
            await self.select_room_count(event, state, callback_data.target)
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
        rows += [navigation("jitsi", page, pages, token=token), [button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")]]
        text = "🌐 <b>Сервер Jitsi</b>\n\nВыберите площадку для комнат." if instances else "⚠️ Серверы Jitsi не настроены."
        await render(event, text, rows)

    async def vk_link(self, event: Message, state: FSMContext) -> None:
        data = await state.get_data()
        count = data.get("room_count", 1)
        links = [line.strip() for line in event.text.splitlines() if line.strip()]
        if len(links) != count:
            await origin_message(event).answer(
                f"Нужно ровно {count} {'ссылка' if count == 1 else 'ссылок'} — по одной на строку. Отправьте заново.",
                parse_mode=None,
            )
            return
        await self.submit_room(event, state, data["room_name"], "vkcalls", links[0] if count == 1 else links, count)

    async def jazz_link(self, event: Message, state: FSMContext) -> None:
        data = await state.get_data()
        await self.submit_room(event, state, data["room_name"], "salutejazz", event.text.strip())

    async def ask_room_count(self, event: Message | CallbackQuery, state: FSMContext, platform: str, token: str) -> None:
        await state.update_data(room_platform=platform)
        await state.set_state(RoomSetup.count)
        await render(event, "🔢 <b>Количество комнат</b>\n\nВыберите число кнопкой или напишите своё — от 1 до 20.", [
            [button(str(count), "count", target=count, token=token) for count in (1, 4, 8)],
            [button(str(count), "count", target=count, token=token) for count in (12, 16, 20)],
            [button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")],
        ])

    async def room_count(self, event: Message, state: FSMContext) -> None:
        try:
            count = int(event.text.strip())
        except ValueError:
            raise ValueError("Нужно целое число от 1 до 20.") from None
        await self.select_room_count(event, state, count)

    async def select_room_count(self, event: Message | CallbackQuery, state: FSMContext, count: int) -> None:
        if not 1 <= count <= 20:
            raise ValueError("Нужно число от 1 до 20.")
        data = await state.update_data(room_count=count)
        if data.get("room_platform") == "jitsi":
            await self.pick_jitsi(event, 0, data["token"])
            return
        await state.set_state(RoomSetup.vk_link)
        if count == 1:
            text = "💬 <b>VK Calls</b>\n\nСоздайте звонок в VK и пришлите ссылку для подключения."
        else:
            text = (f"💬 <b>VK Calls</b>\n\nПришлите {count} ссылок на звонки — по одной на строку, "
                    "в одном сообщении. Создайте их заранее в VK.")
        await render(event, text, [[button("✖️ Отмена", "cancel", token=data["token"]), button("🏠 Меню", "home")]])

    async def submit_room(self, event: Message | CallbackQuery, state: FSMContext, name: str, platform: str, reference: str | list[str] | None = None, count: int = 1) -> None:
        plural = f"комнаты: {count}. Релеи могут запускаться до 90 секунд." if count > 1 else "комнату. Релей может запускаться до 90 секунд."
        await origin_message(event).answer(f"⏳ Создаю {plural}", parse_mode=None)
        created = []
        try:
            for index in range(count):
                room_name = f"{name}-{index + 1}" if count > 1 and name else name
                reference_at = reference[index] if isinstance(reference, list) else reference
                created.append(await self.service.create_room(room_name, platform, reference_at))
        except Exception:
            if created:
                await origin_message(event).answer(
                    f"⚠️ Создано комнат: {len(created)} из {count}. Остановка из-за ошибки.", parse_mode=None,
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
        await render(event, "🔑 <b>Новый ключ</b>\n\nКому выдаём доступ? Напишите имя пользователя или устройства.",
                     [[button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")]])

    async def key_name(self, event: Message, state: FSMContext) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя ключа.")
        await self.start_selection(event, state, name)

    async def start_selection(self, event: Message | CallbackQuery, state: FSMContext, name: str, key_id: int | None = None,
                              room_ids: list[int] | None = None, protocols: list[str] | None = None) -> None:
        token = await self.begin(state, KeySetup.rooms, key_id=key_id, key_name=name, selected=room_ids or [], protocols=protocols or [])
        rooms = self.service.list_rooms()
        await self.room_picker(event, rooms, set(room_ids or []), 0, token, set(protocols or []))

    async def room_picker(self, event: Message | CallbackQuery, rooms: list[Room], selected: set[int], page: int, token: str,
                          protocols: set[str] | None = None) -> None:
        protocols = protocols or set()
        page_rooms, page, pages = paginate(rooms, page)
        rows = [
            [button(f"{'✅' if room.id in selected else '▫️'} {short(room.name, 80)}", "toggle", room.id, page, token)]
            for room in page_rooms
        ]
        rows.append(navigation("select", page, pages, token=token))
        if rooms:
            rows.append([
                button("☑️ Выбрать все", "select_all", page=page, token=token),
                button("▫️ Снять выбор", "clear_all", page=page, token=token),
            ])
        rows.append([button(f"{'✅' if protocol in protocols else '▫️'} {label}", "proto", target=index, page=page, token=token)
                     for index, (protocol, label) in enumerate(PROTOCOLS.items())])
        rows.append([button("💾 Сохранить", "save", token=token), button("✖️ Отмена", "cancel", token=token)])
        rows.append([button("🏠 Меню", "home")])
        await render(event, f"🌐 <b>Подключения для ключа</b>\n\nОтметьте комнаты и прямые протоколы. Можно выбрать только VLESS или Hysteria2.\n"
                           f"Комнат: <b>{len(selected)} из {len(rooms)}</b>. Прямых протоколов: <b>{len(protocols)}</b>.", rows)

    async def key_wizard_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token, KeySetup.rooms)
        rooms = self.service.list_rooms()
        available = {room.id for room in rooms}
        selected = available.intersection(data["selected"])
        protocols = set(data.get("protocols", []))
        action = callback_data.name
        if action == "save":
            if not selected and not protocols:
                raise ValueError("Выберите хотя бы одну комнату, VLESS или Hysteria2.")
            data.update(selected=sorted(selected), protocols=sorted(protocols))
            await state.update_data(**data)
            config = self.service.direct_settings()
            if protocols and not config["host"]:
                await self.ask_server_host(event, state, selection=data)
            elif "hysteria2" in protocols and not config["acme_accepted"]:
                await self.ask_certificate(event, state, selection=data)
            else:
                await self.save_selection(event, state, data)
            return
        if action == "toggle" and callback_data.target in available:
            selected.symmetric_difference_update([callback_data.target])
        elif action == "select_all":
            selected = available
        elif action == "clear_all":
            selected.clear()
        elif action == "proto" and 0 <= callback_data.target < len(PROTOCOLS):
            protocols.symmetric_difference_update([list(PROTOCOLS)[callback_data.target]])
        await state.update_data(selected=sorted(selected), protocols=sorted(protocols))
        await self.room_picker(event, rooms, selected, callback_data.page, data["token"], protocols)

    async def save_selection(self, event: Message | CallbackQuery, state: FSMContext, data: dict) -> None:
        protocols = data.get("protocols", [])
        if data["key_id"] is None:
            if protocols:
                key = await self.service.create_key(data["key_name"], data["selected"], protocols=protocols)
            else:
                key = await self.service.create_key(data["key_name"], data["selected"])
        else:
            key = await self.service.replace_key_access(data["key_id"], data["selected"], protocols)
        await state.clear()
        await self.key_card(event, key.id, 0)
        if not self.service.key_pending(key.id) and not self.service.key_direct_pending(key.id):
            await self.send_key(event, key.id)

    async def ask_server_host(self, event: Message | CallbackQuery, state: FSMContext, selection: dict | None = None) -> None:
        candidate = await self.service.suggest_public_host()
        token = await self.begin(state, ServerSetup.host, selection=selection, candidate=candidate)
        host = self.service.direct_settings()["host"]
        previous = (f"\nТекущий адрес: <code>{escape(host)}</code>\n"
                    "Смена адреса затронет все прямые подключения; файлы ключей потребуется скачать заново.") if host else ""
        rows = [[button(f"📍 Использовать {candidate}", "host_use", token=token)]] if candidate else []
        rows.append([button("✖️ Отмена", "cancel", token=token), button("🏠 Меню", "home")])
        await render(event, "🌐 <b>Публичный адрес сервера</b>\n\n"
                     "Пришлите IP вашего VDS или доменное имя без https:// и порта. Он попадёт в ссылки подключения. "
                     "Для Hysteria2 бот выпустит сертификат на этот адрес." + previous,
                     rows)

    async def server_host(self, event: Message, state: FSMContext) -> None:
        await self.finish_server_host(event, state, event.text)

    async def suggested_host_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token, ServerSetup.host)
        await self.finish_server_host(event, state, data["candidate"])

    async def finish_server_host(self, event: Message | CallbackQuery, state: FSMContext, host: str) -> None:
        data = await state.get_data()
        self.service.configure_direct(normalize_host(host))
        selection = data.get("selection")
        if (selection is None or "hysteria2" in selection.get("protocols", [])) and not self.service.direct_settings()["acme_accepted"]:
            await self.ask_certificate(event, state, selection)
        elif selection:
            await self.save_selection(event, state, selection)
        else:
            await state.clear()
            await self.status(event, 0)

    async def ask_certificate(self, event: Message | CallbackQuery, state: FSMContext, selection: dict | None = None) -> None:
        token = await self.begin(state, ServerSetup.certificate, selection=selection)
        rows = [[button("✅ Разрешить выпуск", "cert_yes", token=token)]]
        if selection is None:
            rows.append([button("Пока только VLESS", "cert_skip", token=token)])
        rows.append([button("✖️ Отмена", "cancel", token=token)])
        await render(event, "🔐 <b>Сертификат Hysteria2</b>\n\n"
                     "Разрешить боту бесплатно выпустить и автоматически продлевать сертификат Let’s Encrypt? "
                     "Сертификат будет на публичный IP или домен сервера; покупать домен не обязательно.\n\n"
                     "Потребуется доступный порт 80/TCP. Бот добавит необходимые правила активного UFW, "
                     "но firewall провайдера нужно настроить отдельно. Чужой сайт на порту 80 бот не остановит.\n\n"
                     "Нажимая «Разрешить выпуск», вы соглашаетесь с "
                     '<a href="https://letsencrypt.org/repository/">условиями Let’s Encrypt</a>.', rows)

    async def certificate_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token, ServerSetup.certificate)
        selection = data.get("selection")
        if callback_data.name == "cert_yes":
            self.service.configure_direct(self.service.direct_settings()["host"], acme_accepted=True)
        elif selection is not None:
            raise ValueError("Для выбранного Hysteria2 нужен сертификат.")
        if selection:
            await self.save_selection(event, state, selection)
        else:
            await state.clear()
            await self.status(event, 0)

    async def ask_confirmation(self, event: CallbackQuery, state: FSMContext, action: Action, text: str) -> None:
        token = await self.begin(state, Confirmation.waiting, operation=action.name, target=action.target, page=action.page)
        await render(event, text, [[button("✅ Подтвердить", "confirm", token=token), button("↩️ Назад", "discard", token=token)]])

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
        await self.wizard(state, callback_data.token)
        await state.clear()
        await self.home(event)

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
            "✅ Владелец привязан. Управление ботом доступно только вам, в этом личном чате.",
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


async def configure_menu(bot: Bot) -> None:
    await bot.set_my_commands([
        BotCommand(command="start", description="🏠 Главное меню"),
        BotCommand(command="help", description="❔ Как пользоваться ботом"),
        BotCommand(command="cancel", description="✖️ Отменить текущее действие"),
    ])

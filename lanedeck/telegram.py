import logging
import re
from collections import Counter
from contextlib import suppress
from html import escape
from secrets import token_hex

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardMarkup,
    Message,
)

from .direct import PROTOCOLS, normalize_host
from .models import AccessKey, Room
from .service import Service
from .telegram_common import (
    COMMANDS,
    PLATFORMS,
    Action,
    Confirmation,
    KeySetup,
    RoomSetup,
    ServerSetup,
    button,
    navigation,
    origin_message,
    paginate,
    render,
    room_state,
    short,
    traffic_line,
)

LOG = logging.getLogger(__name__)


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
        from .telegram_keys import KeyWizard
        self.key_wizard = KeyWizard(self)
        from .telegram_rooms import RoomWizard
        self.room_wizard = RoomWizard(self)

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
        self.router.message.register(self.room_wizard.name_input, RoomSetup.name, plain_text)
        self.router.message.register(self.room_wizard.count_input, RoomSetup.count, plain_text)
        self.router.message.register(self.room_wizard.vk_input, RoomSetup.vk_link, plain_text)
        self.router.message.register(self.room_wizard.jazz_input, RoomSetup.jazz_link, plain_text)
        self.router.message.register(self.key_wizard.name_input, KeySetup.name, plain_text)
        self.router.message.register(self.server_host, ServerSetup.host, plain_text)
        self.router.message.register(self.unrecognized)

        actions = {
            self.main_action: ("home", "rooms", "keys", "revoked", "keys_tools", "status", "server_more", "archive", "room_add", "key_new", "direct_setup", "direct_retry"),
            self.connection_action: ("connections", "platforms", "platform_rooms", "direct_card"),
            self.room_action: ("room", "room_more", "check", "start", "stop", "delete"),
            self.key_action: ("key", "key_more", "key_details", "key_retry", "download", "edit", "revoke"),
            self.certificate_action: ("cert_yes", "cert_skip"),
            self.suggested_host_action: ("host_use",),
            self.setup_back: ("setup_back",),
            self.confirm_action: ("confirm", "discard"),
            self.cancel: ("cancel",),
            self.idle: ("idle",),
        }
        for handler, names in actions.items():
            self.router.callback_query.register(handler, Action.filter(F.name.in_(names)))
        self.key_wizard.register(self.router)
        self.room_wizard.register(self.router)
        self.router.callback_query.register(self.stale_action)

    async def stale_action(self, event: CallbackQuery) -> None:
        await event.answer("Кнопка устарела.", show_alert=True)

    async def command(self, event: Message, command: CommandObject, state: FSMContext) -> None:
        await state.clear()
        if command.command == "help":
            await render(event, "❔ <b>Как пользоваться LaneDeck</b>\n\n"
                         "1. В «Ключах» выберите комнаты, VLESS или Hysteria2.\n"
                         "2. Для MeetPipe выберите площадки на следующем шаге. Прямые подключения бот подготовит сам.\n"
                         "3. Задайте имя, проверьте итог и нажмите «Создать ключ».\n"
                         "4. Получите файл подключения в карточке ключа и импортируйте его в MultiLane.\n\n"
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
        if callback_data.name == "direct_retry" and callback_data.target:
            protocol = list(PROTOCOLS)[callback_data.target - 1]
            await self.service.retry_connections(protocols=[protocol])
            await self.direct_card(event, protocol)
            return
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
            await self.platforms(event)
        elif name in ("keys", "revoked"):
            await self.keys(event, name, page)
        elif name == "keys_tools":
            await render(event, "🔑 <b>Управление ключами</b>", [
                [button("Отозванные ключи", "revoked")],
                [button("📦 Скачать все файлы (ZIP)", "archive")], [button("← Назад", "keys")]])
        elif name == "status":
            await self.status(event, page)
        elif name == "server_more":
            await self.server_more(event)
        elif name == "archive":
            await self.send_file(event, self.service.subscriptions_archive(), "lanedeck-subscriptions.zip")
        elif name == "room_add":
            await self.start_room_wizard(event, state)
        elif name == "key_new":
            await self.start_key_wizard(event, state)

    async def home(self, event: Message | CallbackQuery) -> None:
        room_count = len(self.service.list_rooms())
        key_count = sum(key.revoked_at is None for key in self.service.list_keys())
        text = (f"🎛 <b>LaneDeck</b>\n\nКлючей: <b>{key_count}</b> · Комнат: <b>{room_count}</b>\n\n"
                "Выдайте доступ или настройте подключения сервера.")
        await render(event, text, [
            [button("🔑 Ключи", "keys")],
            [button("🌐 Подключения", "connections")],
            [button("📊 Сервер", "status")],
        ])

    @staticmethod
    def room_label(room: Room) -> str:
        if re.fullmatch(r"Встреча [0-9a-f]{6}(?:-\d+)?", room.name):
            return f"Комната #{room.id}"
        return short(room.name, 60)

    async def connection_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        action = callback_data.name
        if action == "connections":
            await self.connections(event)
        elif action == "platforms":
            await self.platforms(event)
        elif action == "platform_rooms":
            if not 1 <= callback_data.target <= len(PLATFORMS):
                raise ValueError("Площадка недоступна.")
            await self.rooms(event, callback_data.page, list(PLATFORMS)[callback_data.target - 1])
        elif action == "direct_card":
            if not 1 <= callback_data.target <= len(PROTOCOLS):
                raise ValueError("Подключение недоступно.")
            await self.direct_card(event, list(PROTOCOLS)[callback_data.target - 1])

    async def connections(self, event) -> None:
        summary = await self.service.status()
        rows = []
        for index, (protocol, label) in enumerate(PROTOCOLS.items(), 1):
            value = summary.get(label, "Не настроен")
            icon = value.split()[0] if value.startswith(("🟢", "⚪", "⏳", "🔴", "⚠️")) else "⚪"
            rows.append([button(f"{icon} {label}", "direct_card", index)])
        rows.append([button(f"🎥 MeetPipe · комнат: {len(self.service.list_rooms())}", "platforms")])
        rows.append([button("← Главное меню", "home")])
        await render(event, "🌐 <b>Подключения</b>\n\nЗдесь настраивается сервер. Доступ пользователям выдаётся в «Ключах».", rows)

    async def direct_card(self, event, protocol: str) -> None:
        summary = await self.service.status()
        label = PROTOCOLS[protocol]
        value = summary.get(label, "Ещё не настроен. Выберите этот протокол при создании ключа — бот подготовит сервер.")
        text = f"🌐 <b>{label}</b>\n\n{escape(short(value, 650))}"
        if protocol == "vless":
            text += "\n\nREALITY · TCP. Собственный сертификат не нужен."
        else:
            text += "\n\nQUIC · UDP. Сертификат выпускается и продлевается автоматически."
        index = list(PROTOCOLS).index(protocol) + 1
        await render(event, text, [[button("🔑 Создать ключ", "key_new")],
                     [button("Настройка адреса", "direct_setup"), button("Повторить подготовку", "direct_retry", index)],
                     [button("← Подключения", "connections")]])

    async def platforms(self, event) -> None:
        rooms = self.service.list_rooms()
        rows = []
        for index, (platform, label) in enumerate(PLATFORMS.items(), 1):
            group = [room for room in rooms if room.platform == platform]
            if group:
                online = sum(room.running and room.last_link == "up" for room in group)
                rows.append([button(f"{label} · {online}/{len(group)} онлайн", "platform_rooms", index)])
        rows += [[button("➕ Добавить комнаты", "room_add")], [button("← Подключения", "connections")]]
        await render(event, "🎥 <b>Площадки MeetPipe</b>\n\n" + ("Выберите площадку." if rooms else "Комнат пока нет. Добавьте первую площадку."), rows)

    async def rooms(self, event: Message | CallbackQuery, page: int, platform: str | None = None) -> None:
        if platform is None:
            await self.platforms(event)
            return
        group = [room for room in self.service.list_rooms() if room.platform == platform]
        rooms, page, pages = paginate(group, page)
        target = list(PLATFORMS).index(platform) + 1
        rows = [
            [button(f"{room_state(room).split()[0]} {self.room_label(room)}", "room", room.id, page)]
            for room in rooms
        ]
        rows += [navigation("platform_rooms", page, pages, target), [button("➕ Добавить комнаты", "room_add")],
                 [button("← Назад", "platforms")]]
        text = f"🎥 <b>{escape(PLATFORMS[platform])}</b>\n\nВыберите комнату для управления."
        await render(event, text, rows)

    async def room_card(self, event: Message | CallbackQuery, room: Room, page: int = 0) -> None:
        traffic = self.service.room_traffic(room.id)
        lines = [
            f"🎥 <b>{escape(self.room_label(room))}</b>",
            f"{room_state(room)}\n📍 {escape(PLATFORMS.get(room.platform, room.platform))}",
            f"Сегодня · UTC\n{traffic_line(traffic, today=True)}",
            f"Всего\n{traffic_line(traffic)}",
        ]
        if room.last_error:
            lines.append(f"⚠️ {escape(short(room.last_error, 700))}")
        target = list(PLATFORMS).index(room.platform) + 1
        rows = [[button("← К комнатам", "platform_rooms", target, page)]]
        if not room.deleted:
            label, action = ("⏸ Остановить", "stop") if room.running else ("▶️ Запустить", "start")
            rows[:0] = [
                [button(label, action, room.id, page), button("Обновить", "check", room.id, page)],
                [button("Ещё", "room_more", room.id, page)],
            ]
        await render(event, "\n\n".join(lines), rows)

    async def room_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        action = callback_data.name
        room = self.service.get_room(callback_data.target)
        if action == "room":
            await self.room_card(event, room, callback_data.page)
        elif action == "room_more":
            await render(event, f"🎥 <b>{escape(self.room_label(room))}</b>\n\nДополнительные действия",
                         [[button("🗑 Удалить комнату", "delete", room.id, callback_data.page)],
                          [button("← К комнате", "room", room.id, callback_data.page)]])
        elif action == "check":
            room = await self.service.check_room(room.id)
            await self.room_card(event, room, callback_data.page)
        elif action in ("start", "stop"):
            running = action == "start"
            if room.running != running:
                room = await self.service.change_room_state(room.id, running=running)
            await self.room_card(event, room, callback_data.page)
        elif action == "delete" and not room.deleted:
            text = f"🗑 <b>Удалить комнату «{escape(self.room_label(room))}»?</b>\n\nОна исчезнет из подписок всех ключей."
            await self.ask_confirmation(event, state, callback_data, text)

    async def keys(self, event, view: str, page: int) -> None:
        all_keys = self.service.list_keys()
        revoked = view == "revoked"
        keys = [key for key in all_keys if ((key.revoked_at is not None and not self.service.key_pending(key.id)
                 and not self.service.key_direct_pending(key.id)) == revoked)]
        current, page, pages = paginate(keys, page)
        rows = []
        for key in current:
            pending = bool(self.service.key_pending(key.id) or self.service.key_direct_pending(key.id))
            status = self.key_state(key, pending)
            rows.append([button(f"{status.split()[0]} {key.name}", "key", key.id)])
        rows.append(navigation(view, page, pages))
        if not revoked:
            rows.append([button("➕ Создать ключ", "key_new")])
            if all_keys:
                rows.append([button("Ещё", "keys_tools")])
        rows.append([button("← К ключам" if revoked else "← Главное меню", "keys" if revoked else "home")])
        title = "Отозванные ключи" if revoked else "Ключи доступа"
        body = f"Всего: <b>{len(keys)}</b>. Выберите ключ." if keys else "Здесь пока пусто."
        await render(event, f"🔑 <b>{title}</b>\n\n{body}", rows)

    @staticmethod
    def key_state(key: AccessKey, pending: bool) -> str:
        if key.revoked_at is not None:
            return "🟡 Отзывается" if pending else "🚫 Отозван"
        return "🟡 Применяется" if pending else "🟢 Действует"

    async def key_card(self, event, key_id: int, page: int = 0) -> None:
        key = self.service.get_key(key_id)
        pending = self.service.key_pending(key.id)
        direct_pending = self.service.key_direct_pending(key.id)
        traffic = self.service.key_traffic(key.id)
        rooms = self.service.key_rooms(key.id)
        counts = Counter(room.platform for room in rooms)
        direct = [PROTOCOLS[item] for item in self.service.key_protocols(key.id)]
        labels = ([" · ".join(direct)] if direct else []) + [f"{PLATFORMS[platform]} · {count}" for platform, count in counts.items()]
        lines = [f"🔑 <b>{escape(short(key.name, 120))}</b>\n{self.key_state(key, bool(pending or direct_pending))}",
                 escape("\n".join(labels)) or "Подключений нет",
                 f"Сегодня · UTC\n{traffic_line(traffic, today=True)}\n\nВсего\n{traffic_line(traffic)}"]
        if pending or direct_pending:
            errors = [job["last_error"] for job in direct_pending if job["last_error"]]
            lines.append("⚠️ " + escape(short(errors[0], 240)) if errors else "⏳ Подготавливаю подключения. Когда всё будет готово, сообщу.")
        rows = []
        if key.revoked_at is None:
            if not pending and not direct_pending and labels:
                rows.append([button("📥 Получить подключение", "download", key.id)])
            rows.append([button("Изменить", "edit", key.id), button("Ещё", "key_more", key.id)])
        else:
            rows.append([button("Подробности", "key_details", key.id)])
        if pending or direct_pending:
            rows.append([button("Обновить", "key", key.id), button("Повторить", "key_retry", key.id)])
        rows.append([button("← К ключам", "keys")])
        await render(event, "\n\n".join(lines), rows)

    async def key_details(self, event, key_id: int, page: int) -> None:
        rooms, page, pages = paginate(self.service.key_rooms(key_id), page)
        lines = [f"<b>{escape(self.room_label(room))}</b> · {escape(PLATFORMS[room.platform])}\n"
                 f"{traffic_line(self.service.key_traffic(key_id, room.id))}" for room in rooms]
        rows = [navigation("key_details", page, pages, key_id), [button("← К ключу", "key", key_id)]]
        await render(event, "🎥 <b>Комнаты ключа</b>\n\n" + ("\n\n".join(lines) or "Комнаты не выбраны."), rows)

    async def key_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        key_id = callback_data.target
        action = callback_data.name
        if action == "key":
            await self.key_card(event, key_id, callback_data.page)
        elif action == "key_details":
            await self.key_details(event, key_id, callback_data.page)
        elif action == "key_more":
            key = self.service.get_key(key_id)
            rows = [[button("🎥 Комнаты и трафик", "key_details", key_id)]]
            if key.revoked_at is None:
                rows.append([button("🚫 Отозвать ключ", "revoke", key_id)])
            rows.append([button("← К ключу", "key", key_id)])
            await render(event, f"🔑 <b>{escape(short(key.name, 120))}</b>\n\nДополнительные действия", rows)
        elif action == "key_retry":
            await self.service.retry_key_connections(key_id)
            await self.key_card(event, key_id)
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
        lines = ["📊 <b>Сервер</b>"]
        for name, title in (("Трафик за сутки (UTC)", "Сегодня · UTC"), ("Трафик за всё время", "За всё время"), ("Комнаты", "Комнаты онлайн")):
            if name in summary:
                lines.append(f"<b>{title}</b>\n{escape(summary[name])}")
        if any(value == "failed" or "⚠️" in value or "🔴" in value for value in summary.values()):
            lines.append("⚠️ Есть подключения, которым нужно внимание. Подробности в состоянии служб.")
        if len(lines) == 1:
            lines.append("Подключения пока не настроены.")
        lines.append("<i>Статистика обновляется раз в минуту.</i>")
        await render(event, "\n\n".join(lines), [[button("Обновить", "status"), button("Настройки и службы", "server_more")],
                     [button("← Главное меню", "home")]])

    async def send_key(self, event: Message | CallbackQuery, key_id: int) -> None:
        await self.send_file(event, self.service.key_subscription(key_id), f"lanedeck-key-{key_id}.txt")

    @staticmethod
    async def send_file(event: Message | CallbackQuery, content: bytes, filename: str) -> None:
        await origin_message(event).answer_document(
            BufferedInputFile(content, filename),
            caption="📦 Персональные подписки для MultiLane." if filename.endswith(".zip") else "📄 Импортируйте этот файл в MultiLane, чтобы подключиться.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button("← К ключам", "keys")]]),
        )

    async def start_room_wizard(self, event, state: FSMContext, key_draft=None) -> None:
        await self.room_wizard.start(event, state, key_draft)

    async def start_key_wizard(self, event, state: FSMContext) -> None:
        await self.key_wizard.start(event, state)

    async def start_selection(self, event, state: FSMContext, name: str, key_id: int | None = None,
                              room_ids: list[int] | None = None, protocols: list[str] | None = None) -> None:
        await self.key_wizard.start(event, state, name, key_id, room_ids, protocols)

    async def save_selection(self, event, state: FSMContext, data: dict) -> None:
        await self.key_wizard.save(event, state, data)

    async def ask_server_host(self, event: Message | CallbackQuery, state: FSMContext, selection: dict | None = None) -> None:
        candidate = await self.service.suggest_public_host()
        token = await self.begin(state, ServerSetup.host, selection=selection, candidate=candidate)
        host = self.service.direct_settings()["host"]
        previous = (f"\nТекущий адрес: <code>{escape(host)}</code>\n"
                    "Смена адреса затронет все прямые подключения; файлы ключей потребуется скачать заново.") if host else ""
        rows = [[button(f"📍 Использовать {candidate}", "host_use", token=token)]] if candidate else []
        rows.append([button("← Назад", "setup_back", token=token), button("Отмена", "cancel", token=token)])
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
        rows.append([button("← Назад", "setup_back", token=token), button("Отмена", "cancel", token=token)])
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

    async def setup_back(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token)
        current = await state.get_state()
        if current not in (ServerSetup.host.state, ServerSetup.certificate.state):
            raise ValueError("Кнопка устарела.")
        if data.get("selection"):
            await self.key_wizard.resume(event, state, data["selection"])
        elif current == ServerSetup.certificate.state:
            await self.ask_server_host(event, state)
        else:
            await state.clear()
            await self.connections(event)

    async def server_more(self, event) -> None:
        summary = await self.service.status()
        states = {"active": "🟢 Работает", "inactive": "⚪ Остановлен", "failed": "🔴 Ошибка", "missing": "⚪ Не установлен"}
        hidden = ("Трафик за сутки (UTC)", "Трафик за всё время")
        text = "\n\n".join(f"<b>{escape(name)}</b>\n{escape(states.get(value, short(value, 350)))}"
                             for name, value in summary.items() if name not in hidden)
        await render(event, "🛠 <b>Состояние служб</b>\n\n" + (text or "Службы пока не настроены."),
                     [[button("Адрес и сертификат", "direct_setup")], [button("← Сервер", "status")]])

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
            room = self.service.get_room(target)
            await self.service.delete_room(target)
            await self.rooms(event, page, room.platform)
        else:
            room = await self.service.change_room_state(target, running=operation == "start")
            await self.room_card(event, room, page)

    async def cancel(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.wizard(state, callback_data.token)
        await state.clear()
        if data.get("selection"):
            await self.keys(event, "keys", 0)
        else:
            await self.connections(event)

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

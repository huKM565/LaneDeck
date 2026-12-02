import asyncio
import logging
import re
import time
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
    LinkPreviewOptions,
    Message,
)

from .models import AccessKey, Room
from .service import Service
from .telegram_common import (
    COMMANDS,
    PLATFORMS,
    PLATFORM_SHORT,
    instance_tag,
    room_tag,
    Action,
    KeySetup,
    RoomRename,
    RoomSetup,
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
        self.router.message.register(self.rename_input, RoomRename.waiting, plain_text)
        self.router.message.register(self.room_wizard.name_input, RoomSetup.name, plain_text)
        self.router.message.register(self.room_wizard.count_input, RoomSetup.count, plain_text)
        self.router.message.register(self.room_wizard.vk_qr_code_input, RoomSetup.vk_qr, plain_text)
        self.router.message.register(self.room_wizard.vk_token_input, RoomSetup.vk_token, plain_text)
        self.router.message.register(self.room_wizard.vk_input, RoomSetup.vk_link, plain_text)
        self.router.message.register(self.room_wizard.telemost_cookie_input, RoomSetup.telemost_cookie, plain_text)
        self.router.message.register(self.room_wizard.telemost_link_input, RoomSetup.telemost_link, plain_text)
        self.router.message.register(self.key_wizard.name_input, KeySetup.name, plain_text)
        self.router.message.register(self.unrecognized)

        actions = {
            self.main_action: ("home", "rooms", "keys", "revoked", "keys_tools", "status", "server_more", "archive", "room_add", "key_new"),
            self.room_action: ("room", "check", "start", "stop", "delete", "rooms_page", "room_filter", "rooms_back", "pick", "pick_mode",
                               "batch_start", "batch_stop", "batch_delete", "batch_rename", "rename_cancel"),
            self.key_action: ("key", "key_more", "key_details", "key_retry", "download", "edit", "revoke"),
            self.confirm_action: ("confirm", "discard"),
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
                         "1. Добавьте комнаты в разделе «Комнаты».\n"
                         "2. В «Ключах» выберите площадки или отдельные комнаты.\n"
                         "3. Задайте имя, проверьте итог и нажмите «Создать ключ».\n"
                         "4. Нажмите «Получить подключение» — ключ придёт сообщением, скопируйте его в MultiLane.\n\n"
                         "📊 В разделе «Сервер» — состояние служб и трафик.\n"
                         "Все действия доступны кнопками ниже.", [[button("🏠 Меню", "home")]])
        elif command.command == "rooms":
            await self.rooms(event, 0, None, state)
        elif command.command == "subs":
            await self.send_file(event, self.service.subscriptions_bundle(), "lanedeck-all-keys.txt")
        else:
            await self.home(event)

    async def unrecognized(self, event: Message, state: FSMContext) -> None:
        await state.clear()
        await render(event, "💡 Управление доступно через кнопки. Откройте главное меню, чтобы продолжить.",
                     [[button("🏠 Меню", "home")]])

    async def main_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        await state.clear()
        await self.open_main(event, state, callback_data.name, callback_data.page, callback_data.target)

    async def open_main(self, event: Message | CallbackQuery, state: FSMContext, name: str, page: int,
                        target: int = 0) -> None:
        if name == "home":
            await self.home(event)
        elif name == "rooms":
            await self.rooms(event, 0, None, state)
        elif name in ("keys", "revoked"):
            await self.keys(event, name, page)
        elif name == "keys_tools":
            await render(event, "🔑 <b>Управление ключами</b>", [
                [button("Отозванные ключи", "revoked")],
                [button("📦 Скачать все файлы (ZIP)", "archive")],
                [button("📄 Все ключи одним файлом", "bundle")],
                [button("← Назад", "keys")]])
        elif name == "status":
            await self.status(event, page)
        elif name == "server_more":
            await self.server_more(event)
        elif name == "archive":
            await self.send_file(event, self.service.subscriptions_archive(), "lanedeck-subscriptions.zip")
        elif name == "bundle":
            await self.send_file(event, self.service.subscriptions_bundle(), "lanedeck-all-keys.txt")
        elif name == "room_add":
            await self.start_room_wizard(event, state, platform_hint=self._platform_by_target(target))
        elif name == "key_new":
            await self.start_key_wizard(event, state)

    async def home(self, event: Message | CallbackQuery) -> None:
        room_count = len(self.service.list_rooms())
        key_count = sum(key.revoked_at is None for key in self.service.list_keys())
        text = (f"🎛 <b>LaneDeck</b>\n\nКлючей: <b>{key_count}</b> · Комнат: <b>{room_count}</b>\n\n"
                "Выдайте доступ или настройте подключения сервера.")
        await render(event, text, [
            [button("🔑 Ключи", "keys")],
            [button("🎥 Комнаты", "rooms")],
            [button("📊 Сервер", "status")],
        ])

    def room_place(self, room: Room) -> str:
        base = PLATFORMS.get(room.platform, room.platform)
        if room.platform == "jitsi":
            return f"{instance_tag(room.room_ref)} · {base}"
        return base

    @staticmethod
    def room_label(room: Room) -> str:
        if re.fullmatch(r"Встреча [0-9a-f]{6}(?:-\d+)?", room.name):
            return f"Комната #{room.id}"
        return short(room.name, 60)

    @staticmethod
    def _filter_target(platform: str | None) -> int:
        return list(PLATFORMS).index(platform) + 1 if platform in PLATFORMS else 0

    async def _picked(self, state: FSMContext) -> set[int]:
        return set((await state.get_data()).get("picked", []))

    async def _set_picked(self, state: FSMContext, picked: set[int]) -> None:
        await state.update_data(picked=sorted(picked))

    async def rooms(self, event: Message | CallbackQuery, page: int, platform: str | None = None, state: FSMContext | None = None) -> None:
        rooms = self.service.list_rooms()
        if platform not in (None, *PLATFORMS):
            raise ValueError("Площадка недоступна.")
        groups = [room for room in rooms if platform is None or room.platform == platform]
        current, page, pages = paginate(groups, page)
        picked = await self._picked(state)
        picked &= {room.id for room in rooms}
        picking = bool((await state.get_data()).get("pick_mode"))
        target = self._filter_target(platform)
        rows = []
        for room in current:
            place = instance_tag(room.room_ref) if room.platform == "jitsi" else PLATFORM_SHORT.get(room.platform, room.platform)
            if picking:
                rows.append([button(f"{'☑️' if room.id in picked else '▫️'} {place} · {self.room_label(room)}", "pick", room.id, page)])
            else:
                rows.append([button(f"{room_state(room).split()[0]} {place} · {self.room_label(room)}", "room", room.id, page)])
        rows.append(navigation("rooms_page", page, pages, target))
        await state.update_data(rooms_view=self._filter_target(platform))
        filters = [button((("✳️ " if platform == key else "") + f"{PLATFORM_SHORT[key]} · "
                           f"{sum(room.platform == key for room in rooms)}"), "room_filter", index + 1)
                   for index, key in enumerate(PLATFORMS) if key in {room.platform for room in rooms}]
        rows.append(filters)
        if picked:
            batch = [button(f"▶️ {len(picked)}", "batch_start", target),
                     button(f"⏸ {len(picked)}", "batch_stop", target),
                     button(f"🗑 {len(picked)}", "batch_delete", target)]
            if len(picked) == 1:
                batch.append(button("✏️ Переименовать", "batch_rename", target))
            rows.append(batch)
        mode = [[button("✖️ Готово", "pick_mode", target)]] if picking else ([[button("☑️ Выбрать", "pick_mode", target)]] if rooms else [])
        rows.extend(mode)
        rows.append([button("➕ Добавить комнаты", "room_add", self._filter_target(platform)), button("← Главное меню", "home")])
        body = "Выберите комнату, отметьте ☑️ — появятся действия для пачки." if rooms else "Комнат пока нет. Добавьте первую."
        await render(event, f"🎥 <b>Комнаты</b>\n\n{body}", rows)

    async def room_card(self, event: Message | CallbackQuery, room: Room, page: int = 0, back_target: int | None = None) -> None:
        traffic = self.service.room_traffic(room.id)
        lines = [
            f"🎥 <b>{escape(self.room_label(room))}</b>",
            f"{room_state(room)}\n📍 {escape(self.room_place(room))}",
            f"Сегодня · UTC\n{traffic_line(traffic, today=True)}",
            f"Всего\n{traffic_line(traffic)}",
        ]
        if room.last_error:
            lines.append(f"⚠️ {escape(short(room.last_error, 700))}")
        target = list(PLATFORMS).index(room.platform) + 1 if back_target is None else back_target
        rows = [[button("← К комнатам", "rooms_back", target, page)]]
        if not room.deleted:
            label, action = ("⏸ Остановить", "stop") if room.running else ("▶️ Запустить", "start")
            rows[:0] = [
                [button(label, action, room.id, page), button("Обновить", "check", room.id, page)],
                [button("🗑 Удалить комнату", "delete", room.id, page)],
            ]
        await render(event, "\n\n".join(lines), rows)

    async def room_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        action = callback_data.name
        if action in ("room_filter", "rooms_page", "rooms_back"):
            platform = self._platform_by_target(callback_data.target)
            if action == "room_filter" and platform is not None and callback_data.target == (await state.get_data()).get("rooms_view", 0):
                platform = None
            await self.rooms(event, callback_data.page, platform, state)
            return
        if action == "pick_mode":
            view = (await state.get_data()).get("rooms_view", 0)
            await state.update_data(pick_mode=not bool((await state.get_data()).get("pick_mode")))
            await self.rooms(event, callback_data.page, self._platform_by_target(view), state)
            return
        if action == "pick":
            room = self.service.get_room(callback_data.target)
            if room.deleted:
                raise ValueError("Комната уже удалена.")
            picked = await self._picked(state)
            picked &= {item.id for item in self.service.list_rooms()}
            picked ^= {room.id}
            await self._set_picked(state, picked)
            await self.rooms(event, callback_data.page, self._platform_by_target((await state.get_data()).get("rooms_view", 0)), state)
            return
        if action in ("batch_start", "batch_stop", "batch_delete", "batch_rename"):
            await self.room_batch(event, state, action, callback_data.target, callback_data.page)
            return
        if action == "rename_cancel":
            await state.clear()
            await self.rooms(event, 0, None, state)
            return
        picked = await self._picked(state)
        view = (await state.get_data()).get("rooms_view", 0)
        await state.clear()
        await self._set_picked(state, picked)
        await state.update_data(rooms_view=view)
        if action == "room":
            await self.room_card(event, self.service.get_room(callback_data.target), callback_data.page, view)
            return
        room = self.service.get_room(callback_data.target)
        if action == "room":
            await self.room_card(event, room, callback_data.page, view)
        elif action == "check":
            room = await self.service.check_room(room.id)
            await self.room_card(event, room, callback_data.page, view)
        elif action in ("start", "stop"):
            running = action == "start"
            if room.running != running:
                room = await self.service.change_room_state(room.id, running=running)
            await self.room_card(event, room, callback_data.page, view)
        elif action == "delete" and not room.deleted:
            text = f"🗑 <b>Удалить комнату «{escape(self.room_label(room))}»?</b>\n\nОна исчезнет из подписок всех ключей."
            await self.ask_confirmation(event, text, "delete", target=room.id, page=callback_data.page, view=view)

    @staticmethod
    def _platform_by_target(target: int) -> str | None:
        return list(PLATFORMS)[target - 1] if 1 <= target <= len(PLATFORMS) else None

    async def room_batch(self, event: CallbackQuery, state: FSMContext, action: str, target: int, page: int) -> None:
        picked = await self._picked(state)
        rooms = [room for room in self.service.list_rooms() if room.id in picked]
        if not rooms:
            raise ValueError("Сначала отметьте комнаты — ⬜️ слева от названия.")
        platform = self._platform_by_target(target)
        if action == "batch_rename":
            if len(rooms) != 1:
                raise ValueError("Переименовать можно одну отмеченную комнату.")
            await state.set_state(RoomRename.waiting)
            await state.update_data(rename_id=rooms[0].id)
            await render(event, f"✏️ <b>Новое имя комнаты</b>\n\n«{escape(self.room_label(rooms[0]))}» — пришли новое имя сообщением.",
                         [[button("↩️ Отмена", "rename_cancel")]])
            return
        if action == "batch_delete":
            names = ", ".join(self.room_label(room) for room in rooms)
            await self.ask_confirmation(event, f"🗑 <b>Удалить {len(rooms)} комнат?</b>\n\n{escape(short(names, 500))}",
                                        "batch_delete", extra=[room.id for room in rooms])
            return
        running = action == "batch_start"
        changed = 0
        for room in rooms:
            if room.running != running:
                await self.service.change_room_state(room.id, running=running)
                changed += 1
        await self.rooms(event, page, platform, state)
        await origin_message(event).answer(
            ("▶️ Запущено" if running else "⏸ Остановлено") + (f"комнат: {changed}." if changed else " — комнаты уже в нужном состоянии."),
            parse_mode=None,
        )

    async def rename_input(self, event: Message, state: FSMContext) -> None:
        data = await state.get_data()
        room = self.service.rename_room(data.get("rename_id", 0), event.text)
        await state.clear()
        await origin_message(event).answer(f"✏️ Комната переименована в «{escape(self.room_label(room))}».", parse_mode=None)
        await self.room_card(event, room)

    async def keys(self, event, view: str, page: int) -> None:
        all_keys = self.service.list_keys()
        revoked = view == "revoked"
        keys = [key for key in all_keys
                if (key.revoked_at is not None and not self.service.key_pending(key.id)) == revoked]
        current, page, pages = paginate(keys, page)
        rows = []
        for key in current:
            pending = bool(self.service.key_pending(key.id))
            status = self.key_state(key, pending, bool(self.service.key_rooms(key.id)))
            places = self.key_places(key.id)
            label = f"{status.split()[0]} {key.name}" + (f" · {places}" if places else "")
            rows.append([button(label, "key", key.id)])
        rows.append(navigation(view, page, pages))
        if not revoked:
            rows.append([button("➕ Создать ключ", "key_new")])
            if all_keys:
                rows.append([button("Ещё", "keys_tools")])
        rows.append([button("← К ключам" if revoked else "← Главное меню", "keys" if revoked else "home")])
        title = "Отозванные ключи" if revoked else "Ключи доступа"
        body = f"Всего: <b>{len(keys)}</b>. Выберите ключ." if keys else "Здесь пока пусто."
        await render(event, f"🔑 <b>{title}</b>\n\n{body}", rows)

    def key_places(self, key_id: int) -> str:
        tags: list[str] = []
        for room in self.service.key_rooms(key_id):
            tag = (instance_tag(room.room_ref) if room.platform == "jitsi"
                   else PLATFORM_SHORT.get(room.platform, room.platform))
            if tag not in tags:
                tags.append(tag)
        return " · ".join(tags)

    @staticmethod
    def key_state(key: AccessKey, pending: bool, has_rooms: bool = True) -> str:
        if key.revoked_at is not None:
            return "🟡 Отзывается" if pending else "🚫 Отозван"
        if not pending and not has_rooms:
            return "⚪ Нет комнат"
        return "🟡 Применяется" if pending else "🟢 Действует"

    async def key_card(self, event, key_id: int, page: int = 0) -> None:
        key = self.service.get_key(key_id)
        pending = self.service.key_pending(key.id)
        traffic = self.service.key_traffic(key.id)
        rooms = self.service.key_rooms(key.id)
        counts = Counter(room_tag(room) for room in rooms)
        labels = [f"{tag} · {count}" for tag, count in counts.items()]
        lines = [f"🔑 <b>{escape(short(key.name, 120))}</b>\n{self.key_state(key, bool(pending), bool(rooms))}",
                 escape("\n".join(labels)) or "Подключений нет",
                 f"Сегодня · UTC\n{traffic_line(traffic, today=True)}\n\nВсего\n{traffic_line(traffic)}"]
        if pending:
            lines.append("⏳ Применяю доступ к комнатам. Нажмите «Обновить», чтобы проверить состояние.")
        rows = []
        if key.revoked_at is None:
            if not pending and labels:
                rows.append([button("📥 Получить подключение", "download", key.id)])
            rows.append([button("Изменить", "edit", key.id), button("Ещё", "key_more", key.id)])
        else:
            rows.append([button("Подробности", "key_details", key.id)])
        if pending:
            rows.append([button("Обновить", "key", key.id), button("Повторить", "key_retry", key.id)])
        rows.append([button("← К ключам", "keys")])
        await render(event, "\n\n".join(lines), rows)

    async def key_details(self, event, key_id: int, page: int) -> None:
        rooms, page, pages = paginate(self.service.key_rooms(key_id), page)
        lines = [f"<b>{escape(self.room_label(room))}</b> · {escape(self.room_place(room))}\n"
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
                await self.start_selection(event, state, key.name, key.id, room_ids)
            else:
                text = (f"🚫 <b>Отозвать ключ «{escape(short(key.name, 140))}»?</b>\n\n"
                        "Этот ключ больше не сможет подключаться к серверу. Отменить отзыв нельзя.")
                await self.ask_confirmation(event, text, "revoke", target=key.id)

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
        await render(event, "\n\n".join(lines), [[button("Обновить", "status"), button("Состояние служб", "server_more")],
                     [button("← Главное меню", "home")]])

    async def send_key(self, event: Message | CallbackQuery, key_id: int) -> None:
        content = self.service.key_subscription(key_id).decode("utf-8", "strict")
        chunks, current = [], ""
        for line in content.splitlines():
            if len(current) + len(line) + 1 > 3800 and current:
                chunks.append(current)
                current = ""
            current += line + "\n"
        if current:
            chunks.append(current)
        message = origin_message(event)
        for index, chunk in enumerate(chunks):
            header = "🔑 <b>Подключение для MultiLane</b> — нажми на блок, чтобы скопировать." if index == 0 else "🔑 <b>Продолжение</b>"
            markup = InlineKeyboardMarkup(inline_keyboard=[[button("← К ключам", "keys")]]) if index == len(chunks) - 1 else None
            await message.answer(f"{header}\n\n<pre>{escape(chunk.strip())}</pre>", parse_mode="HTML",
                                 link_preview_options=LinkPreviewOptions(is_disabled=True), reply_markup=markup)

    @staticmethod
    async def send_file(event: Message | CallbackQuery, content: bytes, filename: str) -> None:
        await origin_message(event).answer_document(
            BufferedInputFile(content, filename),
            caption="📦 Персональные подписки для MultiLane." if filename.endswith(".zip") else "📄 Импортируйте этот файл в MultiLane, чтобы подключиться.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[button("← К ключам", "keys")]]),
        )

    async def start_room_wizard(self, event, state: FSMContext, key_draft=None, platform_hint: str | None = None) -> None:
        await self.room_wizard.start(event, state, key_draft, platform_hint)

    async def start_key_wizard(self, event, state: FSMContext) -> None:
        await self.key_wizard.start(event, state)

    async def start_selection(self, event, state: FSMContext, name: str, key_id: int | None = None,
                              room_ids: list[int] | None = None) -> None:
        await self.key_wizard.start(event, state, name, key_id, room_ids)

    async def save_selection(self, event, state: FSMContext, data: dict) -> None:
        await self.key_wizard.save(event, state, data)

    async def server_more(self, event) -> None:
        summary = await self.service.status()
        states = {"active": "🟢 Работает", "inactive": "⚪ Остановлен", "failed": "🔴 Ошибка", "missing": "⚪ Не установлен"}
        hidden = ("Трафик за сутки (UTC)", "Трафик за всё время")
        text = "\n\n".join(f"<b>{escape(name)}</b>\n{escape(states.get(value, short(value, 350)))}"
                             for name, value in summary.items() if name not in hidden)
        await render(event, "🛠 <b>Состояние служб</b>\n\n" + (text or "Службы пока не настроены."),
                     [[button("← Сервер", "status")]])

    async def ask_confirmation(self, event: CallbackQuery, text: str, operation: str,
                               target: int = 0, page: int = 0, extra: list[int] | None = None, view: int = 0) -> None:
        self.confirmations = {token: record for token, record in getattr(self, "confirmations", {}).items()
                              if record["expires"] > time.monotonic()}
        token = token_hex(5)
        self.confirmations[token] = {"operation": operation, "target": target, "page": page, "view": view,
                                     "extra": extra or [], "expires": time.monotonic() + 900}
        await render(event, text, [[button("✅ Подтвердить", "confirm", token=token), button("↩️ Назад", "discard", token=token)]])

    async def confirm_action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        record = getattr(self, "confirmations", {}).pop(callback_data.token, None)
        if record is None or record["expires"] <= time.monotonic():
            raise ValueError("Кнопка устарела. Откройте действие заново.")
        operation, target, page = record["operation"], record["target"], record["page"]
        if callback_data.name == "discard":
            if operation == "revoke":
                await self.key_card(event, target, page)
            else:
                await self.room_card(event, self.service.get_room(target), page, record.get("view"))
        elif operation == "revoke":
            await self.service.revoke_key(target)
            await self.key_card(event, target, page)
        elif operation == "delete":
            await self.service.delete_room(target)
            await self.rooms(event, page, self._platform_by_target(record.get("view", 0)), state)
        elif operation == "batch_delete":
            done, failed = 0, 0
            for room_id in record["extra"]:
                try:
                    await self.service.delete_room(room_id)
                    done += 1
                except (RuntimeError, ValueError):
                    failed += 1
            await self._set_picked(state, set())
            await self.rooms(event, 0, None, state)
            summary = f"🗑 Удалено комнат: {done}."
            if failed:
                summary += f" Не удалось: {failed} — подробности в журнале."
            await origin_message(event).answer(summary, parse_mode=None)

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
        BotCommand(command="rooms", description="🎥 Комнаты"),
        BotCommand(command="subs", description="📄 Все подписки одним файлом"),
        BotCommand(command="help", description="❔ Как пользоваться ботом"),
        BotCommand(command="cancel", description="✖️ Отменить текущее действие"),
    ])

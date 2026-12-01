"""Room creation asks only the questions relevant to the chosen platform."""

import asyncio
import logging
from contextlib import suppress
from html import escape
from urllib.parse import urlsplit

from aiogram import F
from aiogram.exceptions import TelegramAPIError

from .relay import JAZZ_ROOM, VK_PATH
from .service import clean_name, memory_warning
from .telegram_common import (
    PLATFORMS,
    Action,
    RoomSetup,
    button,
    navigation,
    origin_message,
    paginate,
    render,
    short,
)

LOG = logging.getLogger(__name__)

STEPS = (RoomSetup.platform, RoomSetup.count, RoomSetup.instance, RoomSetup.vk_link,
         RoomSetup.jazz_link, RoomSetup.name, RoomSetup.review)


class RoomWizard:
    def __init__(self, ui):
        self.ui = ui
        self.service = ui.service

    def register(self, router) -> None:
        router.callback_query.register(self.action, Action.filter(F.name.startswith("rw_")))

    async def start(self, event, state, key_draft=None, platform_hint: str | None = None) -> None:
        await self.ui.begin(state, RoomSetup.platform, key_draft=key_draft, name="", count=1, reference=None)
        if platform_hint in PLATFORMS:
            await self.after_platform(event, state, platform_hint)
        else:
            await self.platforms(event, state)

    async def after_platform(self, event, state, platform: str) -> None:
        await state.update_data(platform=platform, count=1, reference=None)
        if platform == "jitsi":
            await self.count(event, state)
        else:
            await self.links(event, state, platform)

    @staticmethod
    def controls(data, step):
        return [[button("← Назад", "rw_back", STEPS.index(step), token=data["token"]),
                 button("Отмена", "rw_cancel", token=data["token"])]]

    async def platforms(self, event, state) -> None:
        await state.set_state(RoomSetup.platform)
        data = await state.get_data()
        rows = [[button(label, "rw_platform", index, token=data["token"])]
                for index, label in enumerate(PLATFORMS.values())]
        await render(event, "🎥 <b>Новые комнаты</b>\n\nВыберите площадку.", rows + self.controls(data, RoomSetup.platform))

    async def count(self, event, state) -> None:
        await state.set_state(RoomSetup.count)
        data = await state.get_data()
        rows = [[button(str(count), "rw_count", count, token=data["token"]) for count in choices]
                for choices in ((1, 4, 8), (12, 16, 20))]
        await render(event, "🎥 <b>Mamba / Jitsi</b>\n\nСколько комнат создать? Выберите число или напишите своё — от 1 до 20.",
                     rows + self.controls(data, RoomSetup.count))

    async def count_input(self, event, state) -> None:
        try:
            count = int(event.text.strip())
        except ValueError:
            raise ValueError("Нужно целое число от 1 до 20.") from None
        await self.select_count(event, state, count)

    async def select_count(self, event, state, count: int) -> None:
        if not 1 <= count <= 20:
            raise ValueError("Нужно число от 1 до 20.")
        await state.update_data(count=count)
        instances = self.service.settings.jitsi
        if not instances:
            raise ValueError("В настройках сервера нет инстансов Jitsi.")
        if len(instances) == 1:
            await state.update_data(reference=instances[0])
            await self.name(event, state)
        else:
            await self.instances(event, state)

    async def instances(self, event, state, page: int = 0) -> None:
        await state.set_state(RoomSetup.instance)
        data = await state.get_data()
        from .telegram_common import PAGE_SIZE
        instances, page, pages = paginate(self.service.settings.jitsi, page)
        rows = [[button(instance, "rw_instance", page * PAGE_SIZE + index, token=data["token"])]
                for index, instance in enumerate(instances)]
        rows.append(navigation("rw_instances", page, pages, token=data["token"]))
        await render(event, "🎥 <b>Сервер Jitsi</b>\n\nНа каком сервере создать комнаты?", rows + self.controls(data, RoomSetup.instance))

    async def links(self, event, state, platform: str) -> None:
        step = RoomSetup.vk_link if platform == "vkcalls" else RoomSetup.jazz_link
        await state.set_state(step)
        data = await state.get_data()
        text = ("Пришлите ссылки на готовые звонки VK — по одной на строку. Можно добавить от 1 до 20 за раз."
                if platform == "vkcalls" else "Создайте встречу в приложении SaluteJazz и пришлите <b>код:пароль</b>.")
        await render(event, f"🎥 <b>{PLATFORMS[platform]}</b>\n\n{text}", self.controls(data, step))

    async def vk_input(self, event, state) -> None:
        links = [line.strip() for line in event.text.splitlines() if line.strip()]
        if not 1 <= len(links) <= 20:
            raise ValueError("Пришлите от 1 до 20 ссылок — по одной на строку.")
        for link in links:
            parsed = urlsplit(link)
            if (parsed.scheme != "https" or parsed.netloc not in ("vk.com", "vk.ru") or parsed.query or parsed.fragment
                    or not VK_PATH.fullmatch(parsed.path)):
                raise ValueError("Нужны ссылки вида https://vk.ru/call/join/…")
        if len(set(links)) != len(links):
            raise ValueError("Ссылки повторяются. Оставьте каждую встречу один раз.")
        await state.update_data(reference=links if len(links) > 1 else links[0], count=len(links))
        await self.name(event, state)

    async def jazz_input(self, event, state) -> None:
        reference = event.text.strip()
        if not JAZZ_ROOM.fullmatch(reference):
            raise ValueError("Пришлите код и пароль в формате код:пароль.")
        await state.update_data(reference=reference, count=1)
        await self.name(event, state)

    async def name(self, event, state) -> None:
        await state.set_state(RoomSetup.name)
        data = await state.get_data()
        rows = [[button("Имя по умолчанию", "rw_default", token=data["token"])]]
        await render(event, "✏️ <b>Название комнат</b>\n\nПришлите удобное имя или оставьте автоматическое. Для пачки добавятся номера.",
                     rows + self.controls(data, RoomSetup.name))

    async def name_input(self, event, state) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя или выберите автоматическое.")
        await state.update_data(name=name)
        await self.review(event, state)

    async def review(self, event, state) -> None:
        await state.set_state(RoomSetup.review)
        data = await state.get_data()
        text = (f"🎥 <b>Создать комнаты?</b>\n\n{PLATFORMS[data['platform']]} · <b>{data['count']} шт.</b>\n"
                f"Название: {escape(data['name']) if data['name'] else 'автоматическое'}")
        await render(event, text, [[button("Создать комнаты", "rw_create", token=data["token"])]] + self.controls(data, RoomSetup.review))

    async def leave(self, event, state, data) -> None:
        await state.clear()
        if data.get("key_draft"):
            await self.ui.key_wizard.resume(event, state, data["key_draft"], created=[])
        else:
            await self.ui.rooms(event, 0, None, state)

    async def create(self, event, state, data) -> None:
        await state.set_state(RoomSetup.creating)
        await render(event, f"⏳ <b>Создаю комнаты</b>\n\n{PLATFORMS[data['platform']]} · {data['count']} шт.", [])
        created = []
        last_update = asyncio.get_running_loop().time()
        try:
            for index in range(data["count"]):
                name = f"{data['name']}-{index + 1}" if data["name"] and data["count"] > 1 else data["name"]
                reference = data["reference"][index] if isinstance(data["reference"], list) else data["reference"]
                created.append(await self.service.create_room(name, data["platform"], reference))
                if asyncio.get_running_loop().time() - last_update >= 1:
                    with suppress(TelegramAPIError):
                        await render(event, f"⏳ <b>Создаю комнаты</b>\n\nГотово: {len(created)} из {data['count']}.", [])
                    last_update = asyncio.get_running_loop().time()
        except Exception as exc:  # noqa: BLE001 -- preserve partial server changes and the parent key draft.
            await state.clear()
            if data.get("key_draft"):
                await self.ui.key_wizard.resume(event, state, data["key_draft"], created=created)
            else:
                await self.ui.rooms(event, 0, data["platform"], state)
            reason = short(str(exc), 240) if isinstance(exc, (RuntimeError, ValueError)) else "Проверьте состояние сервера."
            await origin_message(event).answer(f"⚠️ Создано комнат: {len(created)} из {data['count']}.\n{reason}", parse_mode=None)
            LOG.warning("Room batch stopped (%s), created %s of %s", type(exc).__name__, len(created), data["count"])
            return
        await state.clear()
        warning = memory_warning()
        if warning:
            await origin_message(event).answer(warning, parse_mode=None)
        if data.get("key_draft"):
            await self.ui.key_wizard.resume(event, state, data["key_draft"], created=created)
        elif len(created) == 1:
            await self.ui.room_card(event, created[0])
        else:
            await self.ui.rooms(event, 0, data["platform"], state)

    async def action(self, event, callback_data: Action, state) -> None:
        data = await self.ui.wizard(state, callback_data.token)
        current, action = await state.get_state(), callback_data.name
        required = {"rw_platform": RoomSetup.platform, "rw_count": RoomSetup.count,
                    "rw_instance": RoomSetup.instance, "rw_instances": RoomSetup.instance,
                    "rw_default": RoomSetup.name, "rw_create": RoomSetup.review}
        if current == RoomSetup.creating.state or (action in required and current != required[action].state):
            raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
        if action == "rw_cancel":
            await self.leave(event, state, data)
        elif action == "rw_back":
            if not 0 <= callback_data.target < len(STEPS) or current != STEPS[callback_data.target].state:
                raise ValueError("Кнопка устарела.")
            if current == RoomSetup.platform.state:
                await self.leave(event, state, data)
            elif current == RoomSetup.review.state:
                await self.name(event, state)
            elif current == RoomSetup.instance.state or (current == RoomSetup.name.state and data["platform"] == "jitsi"):
                await self.count(event, state)
            elif current == RoomSetup.name.state:
                await self.links(event, state, data["platform"])
            else:
                await self.platforms(event, state)
        elif action == "rw_platform":
            if not 0 <= callback_data.target < len(PLATFORMS):
                raise ValueError("Площадка недоступна.")
            await self.after_platform(event, state, list(PLATFORMS)[callback_data.target])
        elif action == "rw_count":
            await self.select_count(event, state, callback_data.target)
        elif action == "rw_instances":
            await self.instances(event, state, callback_data.page)
        elif action == "rw_instance":
            instances = self.service.settings.jitsi
            if not 0 <= callback_data.target < len(instances):
                raise ValueError("Сервер недоступен.")
            await state.update_data(reference=instances[callback_data.target])
            await self.name(event, state)
        elif action == "rw_default":
            await state.update_data(name="")
            await self.review(event, state)
        elif action == "rw_create":
            await self.create(event, state, data)

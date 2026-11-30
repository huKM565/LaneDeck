"""The key editor: connection types, optional room groups, name, review."""

from html import escape

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .service import clean_name
from .telegram_common import (
    PLATFORMS,
    Action,
    KeySetup,
    button,
    navigation,
    paginate,
    render,
)

TYPES = ("vless", "hysteria2", "rooms")
LABELS = {"vless": "VLESS", "hysteria2": "Hysteria2", "rooms": "MeetPipe · комнаты"}
STEPS = (KeySetup.types, KeySetup.providers, KeySetup.details, KeySetup.rooms, KeySetup.name, KeySetup.review)


class KeyWizard:
    def __init__(self, ui):
        self.ui = ui
        self.service = ui.service

    def register(self, router) -> None:
        router.callback_query.register(self.action, Action.filter(F.name.startswith("kw_")))

    async def start(self, event, state: FSMContext, name: str = "", key_id: int | None = None,
                    selected: list[int] | None = None, protocols: list[str] | None = None) -> None:
        types = list(protocols or [])
        if selected:
            types.append("rooms")
        await self.ui.begin(state, KeySetup.types, key_id=key_id, key_name=name, selected=selected or [], types=types)
        await self.types(event, state)

    @staticmethod
    def controls(data: dict, step, *, next_button: bool = False) -> list:
        rows = []
        if next_button:
            rows.append([button("Далее →", "kw_next", token=data["token"])])
        rows.append([button("← Назад", "kw_back", target=STEPS.index(step), token=data["token"]),
                     button("Отмена", "kw_cancel", token=data["token"])])
        return rows

    async def types(self, event, state: FSMContext) -> None:
        await state.set_state(KeySetup.types)
        data = await state.get_data()
        rows = [[button(f"{'✅' if item in data['types'] else '▫️'} {LABELS[item]}", "kw_type", index, token=data["token"])]
                for index, item in enumerate(TYPES)]
        title = "Изменить подключения" if data["key_id"] is not None else "Новый ключ"
        await render(event, f"🔑 <b>{title}</b>\n\n<b>Какие подключения нужны?</b>\nМожно выбрать несколько.",
                     rows + self.controls(data, KeySetup.types, next_button=True))

    async def providers(self, event, state: FSMContext) -> None:
        await state.set_state(KeySetup.providers)
        data = await state.get_data()
        rooms = self.service.list_rooms()
        selected = set(data["selected"]) & {room.id for room in rooms}
        if selected != set(data["selected"]):
            await state.update_data(selected=sorted(selected))
        rows = []
        for index, (platform, label) in enumerate(PLATFORMS.items()):
            ids = {room.id for room in rooms if room.platform == platform}
            if not ids:
                continue
            count = len(ids & selected)
            icon = "✅" if count == len(ids) else "◐" if count else "▫️"
            rows.append([button(f"{icon} {label} · {count}/{len(ids)}", "kw_group", index, token=data["token"])])
        if rows:
            rows.append([button("Выбрать отдельные комнаты", "kw_details", token=data["token"])])
            text = "🎥 <b>Комнаты MeetPipe</b>\n\nВыберите площадки целиком или настройте отдельные комнаты."
        else:
            text = "🎥 <b>Комнаты MeetPipe</b>\n\nКомнат пока нет. Добавьте площадку, затем продолжим создание ключа."
            rows.append([button("➕ Добавить комнаты", "kw_add_rooms", token=data["token"])])
        await render(event, text, rows + self.controls(data, KeySetup.providers, next_button=bool(rooms)))

    async def details(self, event, state: FSMContext) -> None:
        await state.set_state(KeySetup.details)
        data = await state.get_data()
        existing = {room.platform for room in self.service.list_rooms()}
        rows = [[button(label, "kw_provider", index, token=data["token"])]
                for index, (platform, label) in enumerate(PLATFORMS.items()) if platform in existing]
        await render(event, "🎥 <b>Отдельные комнаты</b>\n\nКакую площадку настроить?",
                     rows + self.controls(data, KeySetup.details))

    async def rooms(self, event, state: FSMContext, page: int = 0) -> None:
        await state.set_state(KeySetup.rooms)
        data = await state.get_data()
        available = self.service.list_rooms()
        rooms = [room for room in available if room.platform == data["platform"]]
        selected = set(data["selected"]) & {room.id for room in available}
        if selected != set(data["selected"]):
            await state.update_data(selected=sorted(selected))
        current, page, pages = paginate(rooms, page)
        rows = [[button(f"{'✅' if room.id in selected else '▫️'} {self.ui.room_label(room)}", "kw_room", room.id,
                        page, data["token"])] for room in current]
        rows.append(navigation("kw_page", page, pages, token=data["token"]))
        rows.append([button("Выбрать все", "kw_all", page=page, token=data["token"]),
                     button("Снять выбор", "kw_none", page=page, token=data["token"])])
        rows.append([button("Готово", "kw_groups", token=data["token"])])
        rows += self.controls(data, KeySetup.rooms)
        count = sum(room.id in selected for room in rooms)
        await render(event, f"🎥 <b>{escape(PLATFORMS[data['platform']])}</b>\nВыбрано комнат: <b>{count} из {len(rooms)}</b>.", rows)

    async def advance(self, event, state: FSMContext) -> None:
        data = await state.get_data()
        if data["key_id"] is not None or data["key_name"]:
            await self.review(event, state)
        else:
            await self.name(event, state)

    async def name(self, event, state: FSMContext) -> None:
        await state.set_state(KeySetup.name)
        data = await state.get_data()
        current = f"\nТекущее имя: <b>{escape(data['key_name'])}</b>" if data["key_name"] else ""
        await render(event, "✏️ <b>Как назвать ключ?</b>\n\nНапример, «Телефон» или «Ноутбук». Пришлите имя сообщением." + current,
                     self.controls(data, KeySetup.name, next_button=bool(data["key_name"])))

    async def name_input(self, event: Message, state: FSMContext) -> None:
        name = clean_name(event.text)
        if not name:
            raise ValueError("Введите имя ключа.")
        await state.update_data(key_name=name)
        await self.review(event, state)

    @staticmethod
    def selection(data: dict) -> dict:
        return {**data, "selected": data["selected"] if "rooms" in data["types"] else [],
                "protocols": [item for item in TYPES[:2] if item in data["types"]]}

    async def review(self, event, state: FSMContext) -> None:
        await state.set_state(KeySetup.review)
        data = await state.get_data()
        selection = self.selection(data)
        lines = ["🔑 <b>Проверьте ключ</b>", f"Имя: <b>{escape(data['key_name'])}</b>"]
        lines.extend(f"✓ {LABELS[item]}" for item in TYPES[:2] if item in data["types"])
        if "rooms" in data["types"]:
            selected = set(selection["selected"])
            for platform, label in PLATFORMS.items():
                count = sum(room.platform == platform and room.id in selected for room in self.service.list_rooms())
                if count:
                    lines.append(f"✓ {label} · комнат: {count}")
        label = "Сохранить изменения" if data["key_id"] is not None else "Создать ключ"
        rows = [[button(label, "kw_confirm", token=data["token"])]] + self.controls(data, KeySetup.review)
        await render(event, "\n\n".join(lines), rows)

    async def resume(self, event, state: FSMContext, selection: dict, *, created: list | None = None) -> None:
        data = {key: value for key, value in selection.items() if key != "token"}
        if created:
            data["selected"] = sorted(set(data["selected"]) | {room.id for room in created})
        await self.ui.begin(state, KeySetup.providers, **data)
        if created is not None:
            await self.providers(event, state)
        else:
            await self.review(event, state)

    async def save(self, event, state: FSMContext, selection: dict) -> None:
        protocols = selection.get("protocols", [])
        available = {room.id for room in self.service.list_rooms()}
        selected = set(selection["selected"])
        if not selected <= available:
            raise ValueError("Состав комнат изменился. Вернитесь к выбору комнат.")
        if not selected and not protocols:
            raise ValueError("Выберите хотя бы одно подключение.")
        if selection["key_id"] is None:
            if protocols:
                key = await self.service.create_key(selection["key_name"], sorted(selected), protocols=protocols)
            else:
                key = await self.service.create_key(selection["key_name"], sorted(selected))
        else:
            key = await self.service.replace_key_access(selection["key_id"], sorted(selected), protocols)
        await state.clear()
        await self.ui.key_card(event, key.id, 0)

    async def action(self, event: CallbackQuery, callback_data: Action, state: FSMContext) -> None:
        data = await self.ui.wizard(state, callback_data.token)
        current = await state.get_state()
        action = callback_data.name
        required = {
            "kw_type": KeySetup.types, "kw_group": KeySetup.providers, "kw_details": KeySetup.providers,
            "kw_provider": KeySetup.details, "kw_room": KeySetup.rooms, "kw_all": KeySetup.rooms,
            "kw_none": KeySetup.rooms, "kw_page": KeySetup.rooms, "kw_groups": KeySetup.rooms,
            "kw_confirm": KeySetup.review, "kw_add_rooms": KeySetup.providers,
        }
        if action in required and current != required[action].state:
            raise ValueError("Кнопка устарела. Продолжите с текущего шага.")
        if action == "kw_cancel":
            await state.clear()
            await self.ui.keys(event, "keys", 0)
        elif action == "kw_type":
            if not 0 <= callback_data.target < len(TYPES):
                raise ValueError("Подключение недоступно.")
            types = set(data["types"])
            types.symmetric_difference_update([TYPES[callback_data.target]])
            await state.update_data(types=sorted(types))
            await self.types(event, state)
        elif action == "kw_back":
            if not 0 <= callback_data.target < len(STEPS) or current != STEPS[callback_data.target].state:
                raise ValueError("Кнопка устарела.")
            if current == KeySetup.types.state:
                await state.clear()
                if data["key_id"] is not None:
                    await self.ui.key_card(event, data["key_id"], 0)
                else:
                    await self.ui.keys(event, "keys", 0)
            elif current == KeySetup.rooms.state:
                await self.details(event, state)
            elif current == KeySetup.details.state:
                await self.providers(event, state)
            elif current == KeySetup.review.state and data["key_id"] is None:
                await self.name(event, state)
            elif current in (KeySetup.name.state, KeySetup.review.state) and "rooms" in data["types"]:
                await self.providers(event, state)
            else:
                await self.types(event, state)
        elif action == "kw_next":
            if current == KeySetup.types.state:
                if not data["types"]:
                    raise ValueError("Выберите подключения.")
                if "rooms" in data["types"]:
                    await self.providers(event, state)
                else:
                    await self.advance(event, state)
            elif current == KeySetup.providers.state:
                if not set(data["selected"]) & {room.id for room in self.service.list_rooms()}:
                    raise ValueError("Выберите хотя бы одну комнату.")
                await self.advance(event, state)
            elif current == KeySetup.name.state and data["key_name"]:
                await self.review(event, state)
            else:
                raise ValueError("Кнопка устарела.")
        elif action == "kw_confirm":
            selection = self.selection(data)
            config = self.service.direct_settings()
            if selection["protocols"] and not config["host"]:
                await self.ui.ask_server_host(event, state, selection=selection)
            elif "hysteria2" in selection["protocols"] and not config["acme_accepted"]:
                await self.ui.ask_certificate(event, state, selection=selection)
            else:
                await self.save(event, state, selection)
        elif action == "kw_details":
            await self.details(event, state)
        elif action == "kw_add_rooms":
            await self.ui.start_room_wizard(event, state, key_draft=data)
        elif action == "kw_groups":
            await self.providers(event, state)
        elif action == "kw_provider":
            if not 0 <= callback_data.target < len(PLATFORMS):
                raise ValueError("Площадка недоступна.")
            await state.update_data(platform=list(PLATFORMS)[callback_data.target])
            await self.rooms(event, state)
        elif action in ("kw_group", "kw_room", "kw_all", "kw_none", "kw_page"):
            selected = set(data["selected"])
            all_rooms = self.service.list_rooms()
            if action == "kw_group":
                if not 0 <= callback_data.target < len(PLATFORMS):
                    raise ValueError("Площадка недоступна.")
                ids = {room.id for room in all_rooms if room.platform == list(PLATFORMS)[callback_data.target]}
                selected = selected - ids if ids <= selected else selected | ids
            else:
                ids = {room.id for room in all_rooms if room.platform == data["platform"]}
                if action == "kw_room" and callback_data.target in ids:
                    selected.symmetric_difference_update([callback_data.target])
                elif action == "kw_all":
                    selected |= ids
                elif action == "kw_none":
                    selected -= ids
            await state.update_data(selected=sorted(selected))
            if action == "kw_group":
                await self.providers(event, state)
            else:
                await self.rooms(event, state, callback_data.page)

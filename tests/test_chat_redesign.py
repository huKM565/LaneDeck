import asyncio

import pytest
from test_service import Relay
from test_telegram import OwnerChat

from lanedeck.models import Settings
from lanedeck.service import Service
from lanedeck.store import Store


class MeetingRelay(Relay):
    async def room_reference(self, platform, reference):
        self.generated = getattr(self, "generated", 0) + 1
        return f"{reference}/meeting-{self.generated}" if platform == "jitsi" else reference


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / "bot.db")
    app = Service(Settings("token", 42, bonding=False, db_path=tmp_path / "bot.db", jitsi=("https://meet.mamba.group",)), store, MeetingRelay())
    yield app
    store.close()


async def add_rooms(service):
    rooms = []
    for platform, count in (("jitsi", 3), ("vkcalls", 2)):
        for number in range(count):
            rooms.append(await service.create_room(f"{platform} room {number + 1}", platform, f"https://meet.example/{platform}/{number}"))
    return rooms


def last(chat):
    return list(chat.session.messages.values())[-1]




def test_key_group_selection_survives_back_navigation(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        assert "Example" in " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" not in last(chat).text
        await chat.click("Example")
        await chat.click("Далее")
        await chat.message("Смешанный")
        await chat.click("Назад")
        await chat.click("Назад")
        assert any(button.text.startswith("✅") and "Example" in button.text
                   for row in last(chat).reply_markup.inline_keyboard for button in row)
        await chat.click("Далее")
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert {room.id for room in service.key_rooms(key.id)} == {room.id for room in rooms if room.platform == "jitsi"}
    asyncio.run(scenario())


def test_editing_an_existing_partial_selection_does_not_expand_to_whole_groups(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        chosen = [rooms[0].id, rooms[-1].id]
        key = await service.create_key("Старый ключ", chosen)
        await chat.open("Ключи")
        await chat.click("Старый ключ")
        await chat.click("Изменить")
        await chat.click("Далее")
        await chat.click("Сохранить")
        assert [room.id for room in service.key_rooms(key.id)] == chosen
    asyncio.run(scenario())


def test_room_list_shows_everything_and_filters_by_platform(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.open("Комнаты")
        assert "Комнаты" in last(chat).text
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" in labels and "vkcalls room" in labels
        assert "Все" not in " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        await chat.click("VK · 2")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "vkcalls room" in labels and "jitsi room" not in labels and "✳️" in labels
        await chat.click("VK · 2")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" in labels and "vkcalls room" in labels
    asyncio.run(scenario())


def test_key_card_is_short_and_revocation_is_in_secondary_actions(service):
    chat = OwnerChat(service)
    async def scenario():
        room = (await add_rooms(service))[0]
        key = await service.create_key("Телефон", [room.id])
        await chat.open("Ключи")
        await chat.click("Телефон")
        assert "Сегодня" in last(chat).text and "Всего" in last(chat).text
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "Получить подключение" in labels and "Отозвать" not in labels
        await chat.click("Ещё")
        await chat.click("Отозвать")
        assert service.get_key(key.id).revoked_at is None
        await chat.click("Подтвердить")
        assert service.get_key(key.id).revoked_at is not None
    asyncio.run(scenario())




def test_room_creation_starts_with_platform_and_waits_for_confirmation(service):
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        assert chat.button("Jitsi", last(chat))
        await chat.click("Jitsi")
        await chat.click("4")
        await chat.message("Пачка")
        assert service.list_rooms() == []
        await chat.click("Создать комнаты")
        assert [room.name for room in service.list_rooms()] == ["Пачка-1", "Пачка-2", "Пачка-3", "Пачка-4"]
    asyncio.run(scenario())


def test_room_can_be_added_inside_key_creation_without_losing_the_key_draft(service):
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("Добавить комнаты")
        await chat.click("Jitsi")
        await chat.click("1")
        await chat.click("Имя по умолчанию")
        await chat.click("Создать комнаты")
        assert "Комнаты MeetPipe" in last(chat).text
        await chat.click("Далее")
        await chat.message("Телефон")
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert len(service.key_rooms(key.id)) == 1
    asyncio.run(scenario())


def test_returning_to_groups_recovers_if_a_selected_room_was_deleted(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("Example")
        await chat.click("Далее")
        await chat.message("Телефон")
        review = last(chat)
        back = chat.button("Назад", review)
        service.store.set_room_state(rooms[0].id, "delete")
        await chat.click("Создать ключ")
        assert service.list_keys() == []
        await chat.callback(back, message=review)
        await chat.click("Назад")
        await chat.click("Далее")
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert {room.id for room in service.key_rooms(key.id)} == {rooms[1].id, rooms[2].id}
    asyncio.run(scenario())


def test_partial_room_batch_reports_one_error_and_does_not_replay_completed_rooms(service):
    from aiogram.methods import SendMessage
    chat = OwnerChat(service)
    async def scenario():
        await service.create_room("Существующая", "vkcalls", "https://vk.ru/call/join/bbb")
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("VK Calls")
        assert "случайными названиями" in last(chat).text
        await chat.click("🔗 Ссылки вручную")
        await chat.message("https://vk.ru/call/join/aaa\nhttps://vk.ru/call/join/bbb")
        await chat.message("Пачка")
        review = last(chat)
        create = chat.button("Создать комнаты", review)
        chat.session.requests.clear()
        await chat.callback(create, message=review)
        assert len(service.list_rooms()) == 2
        reports = [item for item in chat.session.requests if isinstance(item, SendMessage)]
        assert len(reports) == 1
        assert "1 из 2" in reports[0].text
        assert "уже добавлена" in reports[0].text
        await chat.callback(create, message=review)
        assert len(service.list_rooms()) == 2
    asyncio.run(scenario())


def test_rooms_command_opens_the_room_list(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.message("/rooms")
        assert "Комнаты" in last(chat).text
    asyncio.run(scenario())


def test_rooms_can_be_stopped_and_deleted_in_bulk(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        rooms = service.list_rooms()[:2]
        await chat.open("Комнаты")
        await chat.click("☑️ Выбрать")
        await chat.click("jitsi room 1")
        await chat.click("jitsi room 2")
        await chat.click("⏸ 2")
        assert not service.get_room(rooms[0].id).running and not service.get_room(rooms[1].id).running
        list_message = next(m for m in reversed(list(chat.session.messages.values())) if m.reply_markup)
        await chat.click("🗑 2", message=list_message)
        assert "Удалить 2 комнат" in last(chat).text
        await chat.click("Подтвердить")
        assert len(service.list_rooms()) == 3
    asyncio.run(scenario())


def test_renaming_a_single_picked_room(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        await chat.open("Комнаты")
        await chat.click("☑️ Выбрать")
        await chat.click("jitsi room 1")
        await chat.click("✏️")
        await chat.message("Вождь")
        assert service.get_room(rooms[0].id).name == "Вождь"
    asyncio.run(scenario())


def test_room_card_deletes_directly_after_confirmation(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        await chat.open("Комнаты")
        await chat.click("jitsi room 1")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "Удалить комнату" in labels and "Ещё" not in labels
        await chat.click("Удалить комнату")
        await chat.click("Подтвердить")
        assert rooms[0].id not in {room.id for room in service.list_rooms()}
    asyncio.run(scenario())


def test_room_wizard_skips_platform_when_filter_is_active(service):
    chat = OwnerChat(service)
    async def scenario():
        await service.create_room("Эталон", "vkcalls", "https://vk.ru/call/join/aaa")
        await chat.open("Комнаты")
        await chat.click("VK · 1")
        await chat.click("Добавить комнаты")
        assert "Выберите площадку" not in last(chat).text
        assert "случайными названиями" in last(chat).text
        await chat.click("🔗 Ссылки вручную")
        assert "звонки VK" in last(chat).text
        await chat.message("https://vk.ru/call/join/bbb")
        await chat.message("Дубль")
        await chat.click("Создать комнаты")
        assert [room.name for room in service.list_rooms()] == ["Эталон", "Дубль"]
    asyncio.run(scenario())


def test_back_from_room_card_returns_to_the_same_view(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.open("Комнаты")
        await chat.click("jitsi room 1")
        assert "📍" in last(chat).text
        await chat.click("← К комнатам")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" in labels and "vkcalls room" in labels and "Все" not in labels
        await chat.click("VK · 2")
        await chat.click("vkcalls room 1")
        await chat.click("← К комнатам")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "vkcalls room" in labels and "jitsi room" not in labels and "✳️ VK · 2" in labels
    asyncio.run(scenario())


def test_room_list_labels_show_the_platform(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.open("Комнаты")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "Example · jitsi room 1" in labels and "VK · vkcalls room 1" in labels
    asyncio.run(scenario())

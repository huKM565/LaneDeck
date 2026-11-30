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
    app = Service(Settings("token", 42, bonding=False, db_path=tmp_path / "bot.db"), store, MeetingRelay())
    app.configure_direct("8.8.8.8", acme_accepted=True)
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


def test_new_key_starts_with_protocols_and_never_shows_rooms_for_direct_only(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        labels = [button.text for row in last(chat).reply_markup.inline_keyboard for button in row]
        assert any("VLESS" in text for text in labels)
        assert any("Hysteria2" in text for text in labels)
        assert any("MeetPipe" in text for text in labels)
        assert not any("jitsi room" in text for text in labels)
        await chat.click("VLESS")
        await chat.click("Далее")
        await chat.message("Телефон")
        assert service.list_keys() == []
        assert "Телефон" in last(chat).text
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert service.key_protocols(key.id) == ["vless"]
        assert service.key_rooms(key.id) == []
    asyncio.run(scenario())


def test_groups_only_appear_after_meetpipe_and_back_preserves_selection(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("MeetPipe")
        await chat.click("Hysteria2")
        await chat.click("Далее")
        assert "Mamba / Jitsi" in " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" not in last(chat).text
        await chat.click("Mamba / Jitsi")
        await chat.click("Далее")
        await chat.message("Смешанный")
        await chat.click("Назад")
        await chat.click("Назад")
        assert any(button.text.startswith("✅") and "Mamba" in button.text
                   for row in last(chat).reply_markup.inline_keyboard for button in row)
        await chat.click("Далее")
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert {room.id for room in service.key_rooms(key.id)} == {room.id for room in rooms if room.platform == "jitsi"}
        assert service.key_protocols(key.id) == ["hysteria2"]
    asyncio.run(scenario())


def test_editing_an_existing_partial_selection_does_not_expand_to_whole_groups(service):
    chat = OwnerChat(service)
    async def scenario():
        rooms = await add_rooms(service)
        chosen = [rooms[0].id, rooms[-1].id]
        key = await service.create_key("Старый ключ", chosen, protocols=["vless"])
        await chat.open("Ключи")
        await chat.click("Старый ключ")
        await chat.click("Изменить")
        await chat.click("Далее")
        await chat.click("Далее")
        await chat.click("Сохранить")
        assert [room.id for room in service.key_rooms(key.id)] == chosen
        assert service.key_protocols(key.id) == ["vless"]
    asyncio.run(scenario())


def test_connections_first_show_types_then_platforms_then_only_that_platform(service):
    chat = OwnerChat(service)
    async def scenario():
        await add_rooms(service)
        await chat.open("Подключения")
        assert "jitsi room" not in last(chat).text
        await chat.click("MeetPipe")
        await chat.click("Mamba / Jitsi")
        labels = " ".join(button.text for row in last(chat).reply_markup.inline_keyboard for button in row)
        assert "jitsi room" in labels and "vkcalls room" not in labels
        await chat.click("Назад")
        assert "Площадки" in last(chat).text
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


def test_retry_of_one_key_does_not_restart_other_protocols(service):
    async def scenario():
        first = await service.create_key("VLESS", [], protocols=["vless"])
        await service.create_key("Hysteria", [], protocols=["hysteria2"])
        before = {entry["protocol"]: entry["revision"] for entry in service.store.direct_jobs()}
        await service.retry_key_connections(first.id)
        after = {entry["protocol"]: entry["revision"] for entry in service.store.direct_jobs()}
        assert after["hysteria2"] == before["hysteria2"]
        assert after["vless"] > before["vless"]
    asyncio.run(scenario())


def test_room_creation_starts_with_platform_and_waits_for_confirmation(service):
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Подключения")
        await chat.click("MeetPipe")
        await chat.click("Добавить комнаты")
        assert chat.button("Mamba / Jitsi", last(chat))
        await chat.click("Mamba / Jitsi")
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
        await chat.click("MeetPipe")
        await chat.click("Далее")
        await chat.click("Добавить комнаты")
        await chat.click("Mamba / Jitsi")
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
        await chat.click("MeetPipe")
        await chat.click("Далее")
        await chat.click("Mamba / Jitsi")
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
        await chat.open("Подключения")
        await chat.click("MeetPipe")
        await chat.click("Добавить комнаты")
        await chat.click("VK Calls")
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

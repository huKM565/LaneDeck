import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

pytest.importorskip("aiogram")

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import Chat, Document, Message, Update

OWNER = 42


class RecordingSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.requests = []
        self.messages = {}

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise AssertionError("Unexpected download")

    async def make_request(self, bot, method, timeout=None):
        self.requests.append(method)
        if isinstance(method, SendDocument):
            message = Message(
                message_id=len(self.requests) + 1000,
                date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"),
                document=Document(file_id="file", file_unique_id="file"),
                caption=method.caption,
                reply_markup=method.reply_markup,
            )
            self.messages[message.message_id] = message
            return message
        if isinstance(method, (SendMessage, EditMessageText)):
            message_id = getattr(method, "message_id", None) or len(self.requests) + 1000
            message = Message(
                message_id=message_id,
                date=datetime.now(UTC),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
                reply_markup=method.reply_markup,
            )
            # The last entry represents the latest updated view, including edits to an older message.
            self.messages.pop(message_id, None)
            self.messages[message_id] = message
            return message
        return True


class OwnerChat:
    def __init__(self, service, owner=OWNER, on_bind=None):
        from lanedeck.telegram import create_dispatcher
        self.service = service

        for name in ("list_rooms", "list_keys"):
            if not hasattr(service, name):
                setattr(service, name, list)
        for name in ("key_protocols", "key_direct_pending"):
            if not hasattr(service, name):
                setattr(service, name, lambda key_id: [])
        if not hasattr(service, "direct_settings"):
            service.direct_settings = lambda: {"host": "8.8.8.8", "acme_accepted": True}
        if not hasattr(service, "settings"):
            service.settings = SimpleNamespace(bonding=False)
        if not hasattr(service.settings, "bonding"):
            service.settings.bonding = False
        if not hasattr(service, "status"):
            async def status():
                return {}
            service.status = status
        self.dispatcher = create_dispatcher(service, owner, on_bind)
        self.session = RecordingSession()
        self.bot = Bot(token="123456:fake", session=self.session)
        self.update_id = 0

    async def open(self, section):
        await self.message("/start")
        if section == "Комнаты":
            from lanedeck.telegram_common import PLATFORMS
            await self.click("Подключения")
            await self.click("MeetPipe")
            rooms = self.service.list_rooms()
            if rooms:
                await self.click(PLATFORMS[rooms[0].platform])
        else:
            await self.click(section)

    async def message(self, text, actor=OWNER, chat_id=OWNER, chat_type="private"):
        await self.feed(
            message={
                "message_id": self.update_id + 1,
                "date": 1700000000,
                "chat": {"id": chat_id, "type": chat_type},
                "from": self.user(actor),
                "text": text,
            },
        )

    async def click(self, label):
        message = list(self.session.messages.values())[-1]
        await self.callback(self.button(label, message), message=message)

    @staticmethod
    def button(label, message):
        for row in message.reply_markup.inline_keyboard:
            for button in row:
                if label in button.text:
                    return button.callback_data
        raise AssertionError(f"Missing button {label!r}")

    async def callback(self, data, actor=OWNER, message=None, chat_type="private", chat_id=OWNER):
        if message is None:
            message = Message(
                message_id=105,
                date=datetime.now(UTC),
                chat=Chat(id=chat_id, type=chat_type),
            )
        await self.feed(
            callback_query={
                "id": str(self.update_id),
                "from": self.user(actor),
                "chat_instance": "instance",
                "message": message.model_dump(),
                "data": data,
            }
        )

    @staticmethod
    def user(actor):
        return {"id": actor, "is_bot": False, "first_name": "User"}

    async def feed(self, **event):
        self.update_id += 1
        update = Update.model_validate({"update_id": self.update_id, **event})
        await self.dispatcher.feed_update(self.bot, update)


def room(room_id, *, platform="jitsi", reference="https://meet.mamba.group/room"):
    return SimpleNamespace(
        id=room_id,
        slug=f"{platform}-{room_id}",
        name=f"Комната {room_id}",
        platform=platform,
        room_ref=reference,
        transport="datachannel",
        stats_port=20000 + room_id,
        running=True,
        deleted=False,
        last_link="up",
        last_error=None,
        unit=f"olcrtc-room-{platform}-{room_id}.service",
    )


def test_only_owner_private_updates_can_download_files():
    archive = b"secret archive"
    chat = OwnerChat(
        SimpleNamespace(
            list_keys=lambda: [SimpleNamespace(id=1, name="Пользователь", revoked_at=None)],
            key_traffic=lambda key_id: SimpleNamespace(up=0, down=0, today_up=0, today_down=0),
            key_pending=lambda key_id: [],
            subscriptions_archive=lambda: archive,
        )
    )

    async def scenario():
        await chat.open("Ключи")
        await chat.click("Ещё")
        keys_menu = list(chat.session.messages.values())[-1]
        archive_button = chat.button("Скачать все файлы", keys_menu)
        chat.session.requests.clear()

        await chat.message("/master", actor=99)
        await chat.message("/master", chat_id=-42, chat_type="group")
        await chat.callback(archive_button, actor=99, message=keys_menu)
        await chat.callback(archive_button, chat_type="supergroup", chat_id=-42)
        await chat.callback(archive_button, chat_id=99)
        assert chat.session.requests == []

        await chat.callback(archive_button, message=keys_menu)
        documents = [method for method in chat.session.requests if isinstance(method, SendDocument)]
        assert [method.document.data for method in documents] == [archive]
        assert all(method.chat_id == OWNER for method in documents)

    asyncio.run(scenario())


def test_key_room_selection_preserves_changes_across_pages():
    rooms = [room(number) for number in range(1, 1001)]
    submitted = []
    key = SimpleNamespace(id=19, name="Очень длинное имя", secret="secret", created_at=1, revoked_at=None)
    traffic = SimpleNamespace(up=1, down=2, today_up=1, today_down=2)

    async def create_key(name, room_ids):
        submitted.append((name, room_ids))
        return key

    chat = OwnerChat(
        SimpleNamespace(
            list_rooms=lambda: rooms,
            get_key=lambda key_id: key,
            key_rooms=lambda key_id: rooms,
            key_traffic=lambda key_id, room_id=None: traffic,
            key_pending=lambda key_id: [],
            create_key=create_key,
            key_subscription=lambda key_id: b"secret",
        )
    )

    async def scenario():
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("MeetPipe")
        await chat.click("Далее")
        await chat.click("Выбрать отдельные")
        await chat.click("Mamba / Jitsi")
        await chat.click("Выбрать все")
        await chat.click("Следующая")
        second_page = list(chat.session.messages.values())[-1]
        excluded = int(second_page.reply_markup.inline_keyboard[0][0].text.split()[-1])
        await chat.click(f"Комната {excluded}")
        await chat.click("Предыдущая")
        await chat.click("Комната 1")
        await chat.click("Готово")
        await chat.click("Далее")
        await chat.message(key.name)
        assert submitted == []
        await chat.click("Создать ключ")
        assert excluded > 1
        assert submitted == [(key.name, [i for i in range(1, 1001) if i not in {1, excluded}])]
        assert all("secret" not in (method.text or "") for method in chat.session.requests if isinstance(method, (SendMessage, EditMessageText)))
        await chat.click("Получить подключение")
        assert len([method for method in chat.session.requests if isinstance(method, SendDocument)]) == 1

    asyncio.run(scenario())


def test_room_wizard_uses_configured_jitsi_instance_and_default_name():
    instances = tuple(f"https://meet{number}.example" for number in range(12))
    created = []
    traffic = SimpleNamespace(up=0, down=0, today_up=0, today_down=0)

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(12, platform=platform, reference=f"{reference}/new")

    chat = OwnerChat(
        SimpleNamespace(
            settings=SimpleNamespace(jitsi=instances),
            create_room=create_room,
            room_traffic=lambda room_id: traffic,
            list_rooms=list,
        )
    )

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("Mamba")
        await chat.message("2")
        await chat.click("Следующая")
        await chat.click("meet11.example")
        await chat.click("Имя по умолчанию")
        assert created == []
        await chat.click("Создать комнаты")
        assert created == [("", "jitsi", "https://meet11.example")] * 2

    asyncio.run(scenario())


def test_room_batch_creates_named_rooms_for_jitsi():
    created = []
    counter = iter(range(1, 100))

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(next(counter), platform=platform, reference="ref")

    chat = OwnerChat(SimpleNamespace(
        create_room=create_room, list_rooms=list,
        settings=SimpleNamespace(bonding=False, jitsi=["https://meet99.example"]),
    ))

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("Mamba / Jitsi")
        await chat.message("3")
        await chat.message("Пачка")
        await chat.click("Создать комнаты")
        assert created == [("Пачка-1", "jitsi", "https://meet99.example"),
                           ("Пачка-2", "jitsi", "https://meet99.example"),
                           ("Пачка-3", "jitsi", "https://meet99.example")]

    asyncio.run(scenario())


def test_vkcalls_batch_takes_all_links_in_one_message():
    created = []
    counter = iter(range(1, 100))

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(next(counter), platform=platform, reference=reference)

    chat = OwnerChat(SimpleNamespace(create_room=create_room, list_rooms=list))

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("VK Calls")
        await chat.message("https://vk.ru/call/join/aaa\nhttps://vk.ru/call/join/bbb\nhttps://vk.ru/call/join/ccc")
        await chat.message("Звонки")
        await chat.click("Создать комнаты")
        assert created == [("Звонки-1", "vkcalls", "https://vk.ru/call/join/aaa"),
                           ("Звонки-2", "vkcalls", "https://vk.ru/call/join/bbb"),
                           ("Звонки-3", "vkcalls", "https://vk.ru/call/join/ccc")]

    asyncio.run(scenario())


def test_vkcalls_batch_rejects_invalid_links_and_stays_in_wizard():
    created = []

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(len(created) + 1, platform=platform, reference=reference)

    chat = OwnerChat(SimpleNamespace(create_room=create_room, list_rooms=list))

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("VK Calls")
        await chat.message("https://wrong.example/call/join/aaa")
        assert created == []
        assert "Нужны ссылки" in chat.session.requests[-1].text
        await chat.message("https://vk.ru/call/join/aaa\nhttps://vk.ru/call/join/bbb")
        await chat.message("Две")
        await chat.click("Создать комнаты")
        assert created == [("Две-1", "vkcalls", "https://vk.ru/call/join/aaa"),
                           ("Две-2", "vkcalls", "https://vk.ru/call/join/bbb")]

    asyncio.run(scenario())


def test_salutejazz_asks_for_existing_meeting_code_and_password():
    created = []

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(1, platform=platform, reference=reference)

    chat = OwnerChat(SimpleNamespace(create_room=create_room, list_rooms=list))

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Добавить комнаты")
        await chat.click("SaluteJazz")
        await chat.message("abcd:passw1")
        await chat.message("Jazz")
        await chat.click("Создать комнаты")
        assert created == [("Jazz", "salutejazz", "abcd:passw1")]

    asyncio.run(scenario())


def test_stale_callback_gets_alert_instead_of_spinner():
    from aiogram.methods import AnswerCallbackQuery

    chat = OwnerChat(SimpleNamespace(list_rooms=list))

    async def scenario():
        await chat.callback("ld:unknown-button")
        await chat.callback("ld:x")
        alerts = [method for method in chat.session.requests if isinstance(method, AnswerCallbackQuery)]
        assert len(alerts) >= 2

    asyncio.run(scenario())


def test_button_labels_are_capped_by_utf8_bytes():
    from lanedeck.telegram_common import clamp_bytes

    value = clamp_bytes("Комната " + "Й" * 80, 64)
    assert len(value.encode("utf-8")) <= 64
    assert value.endswith("…")
    assert clamp_bytes("short", 64) == "short"


def test_room_stop_is_immediate_and_repeated_stop_is_idempotent():
    existing = room(9, platform="salutejazz", reference="secretroom:secretpass")
    traffic = SimpleNamespace(up=1, down=2, today_up=1, today_down=2)
    changes = []

    async def change_room_state(room_id, running):
        changes.append((room_id, running))
        existing.running = running
        return existing

    chat = OwnerChat(
        SimpleNamespace(
            list_rooms=lambda: [existing],
            get_room=lambda room_id: existing,
            room_traffic=lambda room_id: traffic,
            change_room_state=change_room_state,
        )
    )

    async def scenario():
        await chat.open("Комнаты")
        await chat.click("Комната 9")
        room_message = list(chat.session.messages.values())[-1]
        assert "secretpass" not in room_message.text
        stop = chat.button("Остановить", room_message)
        await chat.callback(stop, message=room_message)
        assert changes == [(9, False)]
        await chat.callback(stop, message=room_message)
        assert changes == [(9, False)]

    asyncio.run(scenario())


def test_bind_owner_writes_config_atomically(tmp_path):
    from lanedeck.__main__ import bind_owner

    config = tmp_path / "config.toml"
    config.write_text('owner_id = 0\n', encoding="utf-8")
    config.chmod(0o644)
    bind_owner(config)(777)
    assert "owner_id = 777" in config.read_text(encoding="utf-8")
    assert config.stat().st_mode & 0o077 == 0
    config.write_text('owner_id = 777\n', encoding="utf-8")
    with pytest.raises(RuntimeError):
        bind_owner(config)(778)


def test_first_message_binds_owner_once(tmp_path):
    saved = []
    service = SimpleNamespace(list_rooms=list, list_keys=list, settings=SimpleNamespace(bonding=False))
    chat = OwnerChat(service, owner=0, on_bind=saved.append)

    asyncio.run(chat.message("привет", actor=777, chat_id=777))
    assert saved == [777]
    texts = [method.text for method in chat.session.requests if isinstance(method, SendMessage)]
    assert any("Владелец привязан" in text for text in texts)
    assert any("LaneDeck" in text for text in texts)

    before = len(chat.session.requests)
    asyncio.run(chat.message("привет", actor=999, chat_id=999))
    assert len(chat.session.requests) == before

    asyncio.run(chat.message("/start", actor=777, chat_id=777))
    assert len(chat.session.requests) > before


def test_settings_allow_zero_owner(tmp_path):
    from lanedeck.models import Settings

    config = tmp_path / "config.toml"
    config.write_text('token = "123456:abc"\nowner_id = 0\nbonding = false\n')
    assert Settings.load(config).owner_id == 0
    config.write_text('token = "123456:abc"\nowner_id = -1\n')
    with pytest.raises(ValueError):
        Settings.load(config)


def test_home_has_three_main_buttons_without_a_command_wall():
    from lanedeck.telegram import Action

    chat = OwnerChat(SimpleNamespace())

    async def scenario():
        await chat.message('/start')
        message = list(chat.session.messages.values())[-1]
        actions = [Action.unpack(button.callback_data).name for row in message.reply_markup.inline_keyboard for button in row]
        assert actions == ['keys', 'connections', 'status']
        assert '/master' not in message.text
        assert '/room_add' not in message.text
        assert 'LaneDeck' in message.text
        assert 'Начните с раздела' not in message.text

    asyncio.run(scenario())


def test_master_command_cannot_download_an_owner_subscription():
    chat = OwnerChat(SimpleNamespace(master_subscription=lambda: b'master-secret'))

    async def scenario():
        await chat.message('/master')
        assert not any(isinstance(method, SendDocument) for method in chat.session.requests)
        message = list(chat.session.messages.values())[-1]
        assert chat.button('Меню', message)

    asyncio.run(scenario())


def test_room_count_can_be_chosen_with_buttons_and_stale_choices_are_rejected():
    created = []

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(len(created), platform=platform, reference='room')

    chat = OwnerChat(SimpleNamespace(
        create_room=create_room,
        settings=SimpleNamespace(bonding=False, jitsi=['https://meet11.example']),
    ))

    async def scenario():
        await chat.open('Комнаты')
        await chat.click('Добавить комнаты')
        await chat.click('Mamba / Jitsi')
        count_message = list(chat.session.messages.values())[-1]
        four = chat.button('4', count_message)
        await chat.callback(four, message=count_message)
        await chat.message('Группа')
        await chat.click('Создать комнаты')
        assert created == [(f'Группа-{number}', 'jitsi', 'https://meet11.example') for number in range(1, 5)]
        await chat.callback(four, message=count_message)
        assert len(created) == 4

    asyncio.run(scenario())


def test_menu_navigation_cancels_room_creation():
    chat = OwnerChat(SimpleNamespace())

    async def scenario():
        await chat.open('Комнаты')
        await chat.click('Добавить комнаты')
        await chat.message('/start')
        await chat.message('Это уже не имя комнаты')
        message = list(chat.session.messages.values())[-1]
        assert 'имя' not in message.text.lower()
        assert chat.button('Меню', message)

    asyncio.run(scenario())


def test_room_names_are_escaped_in_formatted_cards():
    existing = room(1)
    existing.name = '<b>Чужая разметка</b> & друзья'
    traffic = SimpleNamespace(up=0, down=0, today_up=0, today_down=0)
    chat = OwnerChat(SimpleNamespace(list_rooms=lambda: [existing], get_room=lambda room_id: existing, room_traffic=lambda room_id: traffic))

    async def scenario():
        await chat.open('Комнаты')
        await chat.click('Чужая разметка')
        message = list(chat.session.messages.values())[-1]
        assert '&lt;b&gt;Чужая разметка&lt;/b&gt; &amp; друзья' in message.text
        method = next(method for method in reversed(chat.session.requests) if isinstance(method, (SendMessage, EditMessageText)))
        assert method.parse_mode == 'HTML'

    asyncio.run(scenario())


def test_telegram_command_menu_only_has_start_help_and_cancel():
    from aiogram.methods import SetMyCommands

    from lanedeck.telegram import configure_menu

    chat = OwnerChat(SimpleNamespace())

    async def scenario():
        await configure_menu(chat.bot)
        request = next(method for method in chat.session.requests if isinstance(method, SetMyCommands))
        assert [command.command for command in request.commands] == ['start', 'help', 'cancel']

    asyncio.run(scenario())


def test_downloaded_files_keep_navigation_buttons():
    chat = OwnerChat(SimpleNamespace(key_subscription=lambda key_id: b'personal-file'))

    async def scenario():
        from lanedeck.telegram import Action
        await chat.callback(Action(name='download', target=1).pack())
        document = next(method for method in chat.session.requests if isinstance(method, SendDocument))
        assert document.document.data == b'personal-file'
        assert document.caption
        actions = [Action.unpack(button.callback_data).name for row in document.reply_markup.inline_keyboard for button in row]
        assert actions == ['keys']
        await chat.click('К ключам')
        assert isinstance(chat.session.requests[-1], SendMessage)
        assert 'Ключи доступа' in chat.session.requests[-1].text

    asyncio.run(scenario())


def test_server_status_is_readable_and_refreshable():
    async def status():
        return {'BondMux': 'active', 'Xray': 'failed', 'Трафик за сутки (UTC)': '↑ 1 KiB ↓ 2 KiB'}

    chat = OwnerChat(SimpleNamespace(status=status))

    async def scenario():
        await chat.open('Сервер')
        message = list(chat.session.messages.values())[-1]
        assert 'Сегодня' in message.text
        assert 'Есть подключения' in message.text
        assert 'active' not in message.text
        await chat.click('Обновить')
        await chat.click('Настройки')
        assert '🟢 Работает' in list(chat.session.messages.values())[-1].text
        assert '🔴 Ошибка' in list(chat.session.messages.values())[-1].text

    asyncio.run(scenario())


def test_room_count_callback_enforces_limit():
    from lanedeck.telegram import Action

    chat = OwnerChat(SimpleNamespace())

    async def scenario():
        await chat.open('Комнаты')
        await chat.click('Добавить комнаты')
        await chat.click('Mamba / Jitsi')
        message = list(chat.session.messages.values())[-1]
        choice = Action.unpack(chat.button('4', message))
        choice.target = 21
        await chat.callback(choice.pack(), message=message)
        assert 'от 1 до 20' in chat.session.requests[-1].text

    asyncio.run(scenario())


def test_old_cancel_button_does_not_cancel_a_new_wizard():
    chat = OwnerChat(SimpleNamespace())

    async def scenario():
        await chat.open('Комнаты')
        await chat.click('Добавить комнаты')
        old_message = list(chat.session.messages.values())[-1]
        old_cancel = chat.button('Отмена', old_message)
        await chat.message('/start')
        await chat.click('Подключения')
        await chat.click('MeetPipe')
        await chat.click('Добавить комнаты')
        new_message = list(chat.session.messages.values())[-1]
        new_choice = chat.button('SaluteJazz', new_message)
        await chat.callback(old_cancel, message=old_message)
        await chat.callback(new_choice, message=new_message)
        assert 'код:пароль' in list(chat.session.messages.values())[-1].text

    asyncio.run(scenario())


def test_direct_only_key_can_be_created_without_rooms(tmp_path):
    from lanedeck.models import Settings
    from lanedeck.service import Service
    from lanedeck.store import Store
    store = Store(tmp_path / "bot.db")
    service = Service(Settings("token", OWNER, bonding=False), store, None)
    service.configure_direct("8.8.8.8", acme_accepted=True)
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("VLESS")
        await chat.click("Hysteria2")
        await chat.click("Далее")
        await chat.message("Телефон")
        await chat.click("Создать ключ")
        keys = service.list_keys()
        assert len(keys) == 1
        assert set(service.key_protocols(keys[0].id)) == {"vless", "hysteria2"}
        message = list(chat.session.messages.values())[-1]
        assert "Применяется" in message.text or "применяется" in message.text
        assert not any(isinstance(item, SendDocument) for item in chat.session.requests)
    try:
        asyncio.run(scenario())
    finally:
        store.close()


def test_hysteria_key_creation_collects_host_and_explicit_acme_acceptance(tmp_path):
    from lanedeck.models import Settings
    from lanedeck.service import Service
    from lanedeck.store import Store
    store = Store(tmp_path / "bot.db")
    service = Service(Settings("token", OWNER, bonding=False), store, None)
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        await chat.click("Hysteria2")
        await chat.click("Далее")
        await chat.message("Телефон")
        await chat.click("Создать ключ")
        assert service.list_keys() == []
        await chat.message("192.168.1.1")
        assert service.direct_settings()["host"] == ""
        await chat.message("8.8.8.8")
        assert not service.direct_settings()["acme_accepted"]
        assert service.list_keys() == []
        await chat.click("Разрешить выпуск")
        assert service.direct_settings()["acme_accepted"]
        assert len(service.list_keys()) == 1
    try:
        asyncio.run(scenario())
    finally:
        store.close()

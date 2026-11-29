import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("aiogram")

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageText, SendDocument, SendMessage
from aiogram.types import Chat, Message, Update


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
        if isinstance(method, (SendMessage, EditMessageText)):
            message_id = getattr(method, "message_id", None) or len(self.requests) + 1000
            message = Message(
                message_id=message_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=method.chat_id, type="private"),
                text=method.text,
                reply_markup=method.reply_markup,
            )
            self.messages[message_id] = message
            return message
        return True


class OwnerChat:
    def __init__(self, service, owner=OWNER, on_bind=None):
        from lanedeck.telegram import create_dispatcher

        self.dispatcher = create_dispatcher(service, owner, on_bind)
        self.session = RecordingSession()
        self.bot = Bot(token="123456:fake", session=self.session)
        self.update_id = 0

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
                date=datetime.now(timezone.utc),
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
            list_keys=lambda: [],
            master_subscription=lambda: b"master",
            subscriptions_archive=lambda: archive,
        )
    )

    async def scenario():
        await chat.message("/keys")
        keys_menu = list(chat.session.messages.values())[-1]
        archive_button = chat.button("Скачать все файлы", keys_menu)
        chat.session.requests.clear()

        await chat.message("/master", actor=99)
        await chat.message("/master", chat_id=-42, chat_type="group")
        await chat.callback(archive_button, actor=99, message=keys_menu)
        await chat.callback(archive_button, chat_type="supergroup", chat_id=-42)
        await chat.callback(archive_button, chat_id=99)
        assert chat.session.requests == []

        await chat.message("/master")
        await chat.callback(archive_button, message=keys_menu)
        documents = [method for method in chat.session.requests if isinstance(method, SendDocument)]
        assert [method.document.data for method in documents] == [b"master", archive]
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
        await chat.message("/key_new")
        await chat.message(key.name)
        await chat.click("Выбрать все")
        await chat.click("Следующая")
        second_page = list(chat.session.messages.values())[-1]
        excluded = int(second_page.reply_markup.inline_keyboard[0][0].text.split()[-1])
        await chat.click(f"Комната {excluded}")
        await chat.click("Предыдущая")
        await chat.click("Комната 1")
        await chat.click("Сохранить")

        assert excluded > 1
        assert submitted == [(key.name, [i for i in range(1, 1001) if i not in {1, excluded}])]
        assert all("secret" not in (method.text or "") for method in chat.session.requests if isinstance(method, (SendMessage, EditMessageText)))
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
            list_rooms=lambda: [],
        )
    )

    async def scenario():
        await chat.message("/room_add")
        await chat.click("Имя по умолчанию")
        await chat.click("Mamba")
        await chat.message("2")
        await chat.click("Следующая")
        await chat.click("meet11.example")
        assert created == [("", "jitsi", "https://meet11.example")] * 2

    asyncio.run(scenario())


def test_room_batch_creates_named_rooms_for_salutejazz():
    created = []
    counter = iter(range(1, 100))

    async def create_room(name, platform, reference):
        created.append((name, platform, reference))
        return room(next(counter), platform=platform, reference="ref")

    chat = OwnerChat(SimpleNamespace(create_room=create_room, list_rooms=lambda: []))

    async def scenario():
        await chat.message("/room_add")
        await chat.message("Пачка")
        await chat.click("SaluteJazz")
        await chat.message("abc")
        await chat.message("25")
        await chat.message("3")
        assert created == [("Пачка-1", "salutejazz", None), ("Пачка-2", "salutejazz", None), ("Пачка-3", "salutejazz", None)]

    asyncio.run(scenario())


def test_stale_callback_gets_alert_instead_of_spinner():
    from aiogram.methods import AnswerCallbackQuery

    chat = OwnerChat(SimpleNamespace(list_rooms=lambda: []))

    async def scenario():
        await chat.callback("ld:unknown-button")
        await chat.callback("ld:x")
        alerts = [method for method in chat.session.requests if isinstance(method, AnswerCallbackQuery)]
        assert len(alerts) >= 2

    asyncio.run(scenario())


def test_button_labels_are_capped_by_utf8_bytes():
    from lanedeck.telegram import clamp_bytes

    value = clamp_bytes("Комната " + "Й" * 80, 64)
    assert len(value.encode("utf-8")) <= 64
    assert value.endswith("…")
    assert clamp_bytes("short", 64) == "short"


def test_room_stop_requires_confirmation_and_cannot_be_replayed():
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
        await chat.message("/rooms")
        await chat.click("Комната 9")
        room_message = list(chat.session.messages.values())[-1]
        assert "secretpass" not in room_message.text

        await chat.click("Стоп")
        confirmation = list(chat.session.messages.values())[-1]
        confirm_data = confirmation.reply_markup.inline_keyboard[0][0].callback_data
        assert changes == []

        await chat.click("Подтвердить")
        await chat.callback(confirm_data, message=confirmation)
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
    service = SimpleNamespace(list_rooms=lambda: [], list_keys=lambda: [], settings=SimpleNamespace(bonding=False))
    chat = OwnerChat(service, owner=0, on_bind=saved.append)

    asyncio.run(chat.message("привет", actor=777, chat_id=777))
    assert saved == [777]
    texts = [method.text for method in chat.session.requests if isinstance(method, SendMessage)]
    assert any("Владелец привязан" in text for text in texts)
    assert any("Lanedeck" in text for text in texts)

    before = len(chat.session.requests)
    asyncio.run(chat.message("привет", actor=999, chat_id=999))
    assert len(chat.session.requests) == before

    asyncio.run(chat.message("/status", actor=777, chat_id=777))
    assert len(chat.session.requests) > before


def test_settings_allow_zero_owner(tmp_path):
    from lanedeck.models import Settings

    config = tmp_path / "config.toml"
    config.write_text('token = "123456:abc"\nowner_id = 0\nbonding = false\n')
    assert Settings.load(config).owner_id == 0
    config.write_text('token = "123456:abc"\nowner_id = -1\n')
    with pytest.raises(ValueError):
        Settings.load(config)

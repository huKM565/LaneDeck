import asyncio

from test_service import Relay
from test_telegram import OwnerChat

from lanedeck.models import Settings
from lanedeck.service import Service
from lanedeck.store import Store, utc_now


def test_new_key_goes_straight_to_rooms_and_cannot_offer_public_protocols(tmp_path):
    store = Store(tmp_path / "bot.db")
    service = Service(Settings("token", 42, bonding=False), store, Relay())
    chat = OwnerChat(service)
    async def scenario():
        room = await service.create_room("Встреча", "jitsi", "https://meet.example/room")
        await chat.open("Ключи")
        await chat.click("Создать ключ")
        message = list(chat.session.messages.values())[-1]
        labels = " ".join(button.text for row in message.reply_markup.inline_keyboard for button in row)
        assert "Mamba / Jitsi" in labels
        assert "VLESS" not in labels and "Hysteria2" not in labels
        await chat.click("Mamba / Jitsi")
        await chat.click("Далее")
        await chat.message("Телефон")
        await chat.click("Создать ключ")
        key = service.list_keys()[0]
        assert [item.id for item in service.key_rooms(key.id)] == [room.id]
        assert "olcrtc://" in service.key_subscription(key.id).decode()
    try:
        asyncio.run(scenario())
    finally:
        store.close()


def test_upgrade_discards_public_jobs_and_credentials_but_preserves_traffic(tmp_path):
    path = tmp_path / "bot.db"
    store = Store(path)
    key = store.create_key("Старый ключ", set())
    store.db.executescript("""
        CREATE TABLE IF NOT EXISTS direct_access (key_id INTEGER, protocol TEXT, credential TEXT,
            enabled INTEGER, changed_revision INTEGER);
        CREATE TABLE IF NOT EXISTS direct_state (protocol TEXT, revision INTEGER, applied INTEGER, last_error TEXT);
        CREATE TABLE IF NOT EXISTS direct_seen (protocol TEXT, key_id INTEGER, instance TEXT, up INTEGER, down INTEGER);
        CREATE TABLE IF NOT EXISTS direct_daily (protocol TEXT, key_id INTEGER, day TEXT, up INTEGER, down INTEGER);
    """)
    with store.db:
        store.db.execute("INSERT INTO direct_access VALUES (?, 'vless', 'old-secret', 1, 5)", (key.id,))
        store.db.execute("INSERT INTO direct_state VALUES ('vless', 5, 0, 'old error')")
        for protocol, up, down in (("vless", 100, 200), ("hysteria2", 300, 400)):
            store.db.execute("INSERT INTO direct_daily VALUES (?, ?, ?, ?, ?)",
                             (protocol, key.id, utc_now()[:10], up, down))
    store.close()
    for _ in range(2):
        store = Store(path)
        try:
            tables = {row[0] for row in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert not tables & {"direct_access", "direct_state", "direct_seen", "direct_daily"}
            service = Service(Settings("token", 42, bonding=False), store, Relay())
            asyncio.run(service.reconcile_pending())
            traffic = service.key_traffic(key.id)
            assert (traffic.up, traffic.down, traffic.today_up, traffic.today_down) == (400, 600, 400, 600)
            summary = asyncio.run(service.status())
            assert "VLESS" not in summary and "Hysteria2" not in summary
            assert "400 Б" in summary["Трафик за всё время"]
        finally:
            store.close()


def test_old_public_only_key_offers_room_selection_without_false_pending_state(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Бывший прямой", set())
    service = Service(Settings("token", 42, bonding=False), store, Relay())
    chat = OwnerChat(service)
    async def scenario():
        await chat.open("Ключи")
        await chat.click(key.name)
        message = list(chat.session.messages.values())[-1]
        assert "Нет комнат" in message.text
        assert "Применяется" not in message.text and "Действует" not in message.text
        labels = " ".join(button.text for row in message.reply_markup.inline_keyboard for button in row)
        assert "Получить подключение" not in labels and "Изменить" in labels
    try:
        asyncio.run(scenario())
    finally:
        store.close()


def test_legacy_config_options_do_not_break_startup(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('token = "token"\nowner_id = 42\nbonding = false\n'
                    'reality_target = "www.example.com"\nvless_port = 443\nhysteria2_port = 443\n'
                    'direct_dir = "/etc/lanedeck/direct"\ndirect_bin = "/opt/lanedeck/engines/xray"\n'
                    'direct_venv = "/opt/lanedeck/certbot"\ndirect_state = "/var/lib/lanedeck/acme"\n')
    assert Settings.load(path).owner_id == 42


def test_old_public_setup_buttons_are_stale(tmp_path):
    from aiogram.methods import AnswerCallbackQuery

    from lanedeck.telegram_common import Action

    store = Store(tmp_path / "bot.db")
    service = Service(Settings("token", 42, bonding=False), store, Relay())
    chat = OwnerChat(service)
    async def scenario():
        await chat.message("/start")
        for action in ("direct_setup", "direct_retry", "direct_card", "cert_yes", "host_use"):
            chat.session.requests.clear()
            await chat.callback(Action(name=action, target=1).pack())
            assert any(isinstance(item, AnswerCallbackQuery) and item.show_alert
                       and item.text == "Кнопка устарела." for item in chat.session.requests)
        assert service.list_keys() == []
    try:
        asyncio.run(scenario())
    finally:
        store.close()

import asyncio
import io
import zipfile
from functools import wraps

import pytest

from lanedeck.models import Settings
from lanedeck.service import Service
from lanedeck.store import Store


def asynchronous(test):
    @wraps(test)
    def execute(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))
    return execute


class PublicEngine:
    def __init__(self):
        self.users = {}
        self.fail = set()

    async def apply(self, protocol, users, host, acme_accepted):
        if protocol in self.fail:
            raise RuntimeError("Проблема службы")
        self.users[protocol] = {user.key_id for user in users}

    def metadata(self, protocol):
        return {"host": "8.8.8.8", "port": 443, "target": "www.example.com", "public_key": "public", "short_id": "0123"}

    async def stats(self, protocol):
        return "a" * 32, {}

    async def state(self, protocol):
        return "active" if self.users.get(protocol) else "inactive"


@pytest.fixture
def context(tmp_path):
    store = Store(tmp_path / "bot.db")
    engine = PublicEngine()
    service = Service(Settings("token", 1, bonding=False, db_path=tmp_path / "bot.db"), store, None, direct=engine)
    service.configure_direct("8.8.8.8", acme_accepted=True)
    yield service, store, engine
    store.close()


@asynchronous
async def test_direct_only_key_has_working_subscription_and_zip_after_application(context):
    service, _store, _engine = context
    key = await service.create_key("Прямой", [], protocols=["vless", "hysteria2"])
    with pytest.raises(ValueError):
        service.key_subscription(key.id)
    await service.reconcile_pending()
    text = service.key_subscription(key.id).decode()
    assert "vless://" in text and "hysteria2://" in text
    assert "olcrtc://" not in text
    archive = zipfile.ZipFile(io.BytesIO(service.subscriptions_archive()))
    assert len(archive.namelist()) == 1
    assert archive.read(archive.namelist()[0]).decode() == text


@asynchronous
async def test_partial_revocation_stays_pending_and_survives_restart(context):
    service, store, engine = context
    first = await service.create_key("Первый", [], protocols=["vless", "hysteria2"])
    second = await service.create_key("Второй", [], protocols=["vless", "hysteria2"])
    await service.reconcile_pending()
    engine.fail.add("hysteria2")
    await service.revoke_key(first.id)
    await service.reconcile_pending()
    assert first.id not in engine.users["vless"]
    assert second.id in engine.users["vless"]
    assert service.key_direct_pending(first.id)
    with pytest.raises(ValueError):
        service.key_subscription(first.id)
    restarted = Service(service.settings, store, None, direct=engine)
    engine.fail.clear()
    await restarted.reconcile_pending()
    assert not restarted.key_direct_pending(first.id)
    assert engine.users["hysteria2"] == {second.id}


def test_failed_combined_change_does_not_commit_new_room_membership(tmp_path, monkeypatch):
    store = Store(tmp_path / "bot.db")
    room = store.add_room("test", "Test", "jitsi", "https://meet.example/test", "datachannel", 20000)
    key = store.create_key("Test", {room.id})
    def fail(*args):
        raise RuntimeError("disk error")
    monkeypatch.setattr(store, "_replace_direct", fail)
    with pytest.raises(RuntimeError):
        store.replace_key_access(key.id, set(), {"vless"})
    assert [item.id for item in store.key_rooms(key.id)] == [room.id]
    store.close()


def test_protocol_counters_are_not_double_counted_and_reset_on_new_invocation(tmp_path):
    store = Store(tmp_path / "bot.db")
    key = store.create_key("Test", set(), protocols={"vless"})
    store.record_direct_stats("vless", "one", {key.id: (10, 20)})
    store.record_direct_stats("vless", "one", {key.id: (10, 20)})
    store.record_direct_stats("vless", "two", {key.id: (3, 4)})
    store.record_direct_stats("hysteria2", "one", {key.id: (2, 5)})
    traffic = store.direct_traffic(key.id)
    assert (traffic.up, traffic.down) == (15, 29)
    store.close()


@asynchronous
async def test_server_shows_both_lifetime_and_daily_traffic(context):
    service, store, _engine = context
    key = store.create_key("Test", set(), protocols={"vless"})
    store.record_direct_stats("vless", "one", {key.id: (1048576, 2097152)})
    summary = await service.status()
    assert "1.0 МиБ" in summary["Трафик за всё время"]
    assert "2.0 МиБ" in summary["Трафик за всё время"]
    assert "Трафик за сутки (UTC)" in summary

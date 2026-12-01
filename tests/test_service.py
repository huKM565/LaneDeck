import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from lanedeck.models import Settings
from lanedeck.service import Service, memory_warning
from lanedeck.store import Store

BOND_UUID = "11111111-1111-4111-8111-111111111111"


class Relay:
    def __init__(self):
        self.rings = {}
        self.failed_rooms = set()
        self.bonding_starts = 0

    def allocate_port(self, reserved):
        return max(reserved, default=20000) + 1

    async def room_reference(self, platform, reference):
        return reference

    async def start_bonding(self):
        self.bonding_starts += 1

    async def create_room(self, room, secrets):
        self.rings[room.id] = set(secrets)

    async def remove_room(self, room):
        raise RuntimeError("Юнит комнаты не удаляется.")

    async def stop_room(self, room):
        self.stopped = getattr(self, "stopped", set())
        self.stopped.add(room.id)

    async def apply_ring(self, room, secrets):
        if room.id in self.failed_rooms:
            raise RuntimeError("Перезагрузка релея не подтверждена.")
        self.rings[room.id] = set(secrets)

    async def stats(self, room):
        return {"link": "up"}


class ServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.settings = Settings("token", 1, bonding=False, db_path=Path(self.temp.name) / "bot.db")
        self.relay = Relay()
        self.store = Store(self.settings.db_path)
        self.addCleanup(lambda: self.store.close())
        self.service = Service(self.settings, self.store, self.relay)

    async def test_default_room_label_is_a_neutral_meeting_name(self):
        room = await self.service.create_room("", "jitsi", "https://meet.example/meeting")
        self.assertRegex(room.name, r"^Встреча [0-9a-f]{6}$")
        self.assertNotEqual(room.name, room.slug)

    async def test_same_key_name_allowed_for_different_rooms(self):
        first_room = await self.service.create_room("A", "jitsi", "https://meet.mamba.group/a")
        second_room = await self.service.create_room("B", "jitsi", "https://meet.mirox.chat/b")
        first = await self.service.create_key("Сбер", [first_room.id])
        second = await self.service.create_key("Сбер", [second_room.id])
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(self.store.key("Сбер").id, first.id)

    async def test_legacy_unique_name_schema_migrates_in_place(self):
        import sqlite3
        path = Path(self.temp.name) / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(
            "CREATE TABLE access_keys (id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,"
            " secret TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL, revoked_at TEXT);"
        )
        conn.execute("INSERT INTO access_keys VALUES (1, 'Сбер', 'x', 'now', NULL)")
        conn.commit()
        conn.close()
        store = Store(path)
        self.addCleanup(lambda: store.close())
        store.create_key("Сбер", set())
        self.assertEqual(len([key for key in store.keys() if key.name == "Сбер"]), 2)

    async def test_revoked_key_stops_relay_of_room_stuck_in_deletion(self):
        room = await self.service.create_room("Удаление", "jitsi", "https://meet.example/x")
        key = await self.service.create_key("Клиент", [room.id])
        with self.assertRaises(RuntimeError):
            await self.service.delete_room(room.id)
        await self.service.revoke_key(key.id)
        await self.service.reconcile_pending()
        self.assertIn(room.id, self.relay.stopped)

    async def test_replace_key_rooms_covers_room_stuck_in_deletion(self):
        room = await self.service.create_room("Удаление", "jitsi", "https://meet.example/x")
        key = await self.service.create_key("Клиент", [room.id])
        with self.assertRaises(RuntimeError):
            await self.service.delete_room(room.id)
        changed = self.store.replace_key_rooms(key.id, set())
        self.assertEqual({room.id}, changed)
        self.assertTrue(self.store.pending_operations(room.id))

    async def test_partial_revoke_survives_bot_restart(self):
        first = await self.service.create_room("Первая", "jitsi", "https://meet.example/one")
        second = await self.service.create_room("Вторая", "jitsi", "https://meet.example/two")
        key = await self.service.create_key("Клиент", [first.id, second.id])
        survivor = await self.service.create_key("Другой", [first.id, second.id])
        self.assertIn(key.secret.encode(), self.service.key_subscription(key.id))

        self.relay.failed_rooms.add(second.id)
        self.assertEqual([second.id], [r.id for r in await self.service.revoke_key(key.id)])
        self.assertNotIn(key.secret, self.relay.rings[first.id])
        self.assertIn(key.secret, self.relay.rings[second.id])

        self.store.close()
        self.store = Store(self.settings.db_path)
        restarted = Service(self.settings, self.store, self.relay)
        self.relay.failed_rooms.clear()
        await restarted.reconcile_pending()
        self.assertEqual([], restarted.key_pending(key.id))
        self.assertNotIn(key.secret, self.relay.rings[second.id])
        self.assertIn(survivor.secret, self.relay.rings[second.id])
        with self.assertRaises(ValueError):
            restarted.key_subscription(key.id)

    async def test_traffic_uses_counter_instance_on_restart(self):
        room = await self.service.create_room("Комната", "jitsi", "https://meet.example/one")
        key = await self.service.create_key("Клиент", [room.id])
        tag = key.tag
        for epoch, up, down in [("one", 3, 4), ("one", 10, 20), ("one", 10, 20), ("two", 15, 5)]:
            traffic = {"up": up, "down": down}
            self.store.record_stats(room.id, {
                "instance_id": epoch, "link": "up", "keys": {tag: traffic}, "total": traffic,
            })

        got = self.service.key_traffic(key.id)
        self.assertEqual((25, 25), (got.up, got.down))
        self.assertEqual((25, 25), (got.today_up, got.today_down))

    async def test_bonding_services_start_with_the_first_room_only(self):
        self.service.settings = replace(self.settings, bonding=True, bond_uuid=BOND_UUID)
        await self.service.create_room("Первая", "jitsi", "https://meet.example/one")
        await self.service.create_room("Вторая", "jitsi", "https://meet.example/two")
        self.assertEqual(1, self.relay.bonding_starts)

    async def test_key_file_waits_for_every_room_to_confirm_the_ring(self):
        room = await self.service.create_room("Комната", "jitsi", "https://meet.example/one")
        self.relay.failed_rooms.add(room.id)
        key = await self.service.create_key("Клиент", [room.id])

        self.assertEqual([room.id], [pending.id for pending in self.service.key_pending(key.id)])
        with self.assertRaises(ValueError):
            self.service.key_subscription(key.id)
        with self.assertRaises(ValueError):
            self.service.subscriptions_archive()

    async def test_bundle_merges_every_ready_key_into_one_file(self):
        room = await self.service.create_room("Комната", "jitsi", "https://meet.example/one")
        first = await self.service.create_key("Первый", [room.id])
        second = await self.service.create_key("Второй", [room.id])
        await self.service.revoke_key(second.id)

        bundle = self.service.subscriptions_bundle().decode()
        self.assertIn("olcrtc://jitsi", bundle)
        self.assertIn(f"#{first.secret}", bundle)
        self.assertNotIn(f"#{second.secret}", bundle)
        self.assertIn("#name: Первый", bundle)

    async def test_bundle_requires_ready_subscriptions(self):
        with self.assertRaises(ValueError):
            self.service.subscriptions_bundle()


class MemoryWarningTest(unittest.TestCase):
    def test_low_available_memory_warns_with_the_free_amount(self):
        with patch("lanedeck.service.Path.read_text", return_value="MemTotal: 1 kB\nMemAvailable: 10240 kB\n"):
            self.assertIn("10 МиБ", memory_warning())

    def test_enough_memory_is_silent(self):
        with patch("lanedeck.service.Path.read_text", return_value="MemAvailable: 1048576 kB\n"):
            self.assertEqual("", memory_warning())

    def test_unreadable_meminfo_is_silent(self):
        with patch("lanedeck.service.Path.read_text", side_effect=OSError):
            self.assertEqual("", memory_warning())

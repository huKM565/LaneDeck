import unittest

from lanedeck.models import Room
from lanedeck.subscriptions import render

SECRET = "ab" * 32
UUID = "11111111-1111-4111-8111-111111111111"


def room(number, platform="jitsi", transport="datachannel", running=True):
    ref = (
        f"https://meet.mamba.group/olcrtc-{number}" if platform == "jitsi"
        else f"https://vk.ru/call/join/vk-{number}" if platform == "vkcalls"
        else f"code{number}:pass{number}"
    )
    return Room(
        id=number, slug=f"{platform}-{number}", name=f"Комната {number}",
        platform=platform, room_ref=ref, transport=transport, stats_port=20000 + number,
        running=running, deleted=False, last_link="up", last_error="",
    )


def bond_entries(text):
    lines = text.splitlines()
    entries = []
    current = None
    for line in lines:
        if line.startswith("olcrtc://"):
            current = {"uri": line, "fields": []}
            entries.append(current)
        elif line.startswith("##") and current is not None:
            current["fields"].append(line)
    return entries


def field(entry, name):
    prefix = f"##{name}: "
    for line in entry["fields"]:
        if line.startswith(prefix):
            return line[len(prefix):]
    raise AssertionError(f"missing {name} in {entry}")


class SubscriptionTest(unittest.TestCase):
    def test_single_room_bond_ships_one_path(self):
        text = render("Один", SECRET, [room(1)], UUID).decode()

        self.assertTrue(text.startswith("#name: Один\n#update: "))
        entries = bond_entries(text)
        self.assertEqual(2, len(entries))
        self.assertEqual(f"olcrtc://jitsi?datachannel@https://meet.mamba.group/olcrtc-1#{SECRET}", entries[0]["uri"])
        self.assertEqual(UUID, field(entries[0], "bond-vless").split("@")[0].split("//")[1])
        self.assertEqual("1", field(entries[0], "bond-active"))
        self.assertNotIn("##rooms:", text)
        self.assertEqual("Комната 1", field(entries[1], "name"))
        self.assertNotIn("bond-vless", " ".join(entries[1]["fields"]))

    def test_five_rooms_share_one_bond_and_keep_every_path(self):
        rooms = [room(number) for number in range(1, 6)]
        text = render("Пять", SECRET, rooms, UUID).decode()
        entries = bond_entries(text)

        self.assertEqual(6, len(entries))
        self.assertEqual("5", field(entries[0], "bond-active"))
        self.assertEqual(
            ", ".join(item.room_ref for item in rooms[1:]),
            field(entries[0], "rooms"),
        )
        self.assertEqual("Пять — Jitsi 5x", field(entries[0], "name"))
        self.assertEqual([item.room_ref for item in rooms], [entry["uri"].split("@")[-1].split("#")[0] for entry in entries[1:]])

    def test_one_thousand_rooms_stay_in_the_bond(self):
        rooms = [room(number) for number in range(1, 1001)]
        text = render("Тысяча", SECRET, rooms, UUID).decode()
        entries = bond_entries(text)

        self.assertEqual(1001, len(entries))
        self.assertEqual("1000", field(entries[0], "bond-active"))
        listed = field(entries[0], "rooms").split(", ")
        self.assertEqual(999, len(listed))
        self.assertEqual(rooms[-1].room_ref, listed[-1])
        self.assertEqual(len(rooms), sum(line.startswith("olcrtc://") for line in text.splitlines()) - 1)

    def test_providers_are_bonded_separately(self):
        rooms = [room(1), room(2), room(3), room(4, "vkcalls", "vp8channel"), room(5, "vkcalls", "vp8channel")]
        entries = bond_entries(render("Смешанный", SECRET, rooms, UUID).decode())

        bonds = [entry for entry in entries if any(line.startswith("##bond-vless:") for line in entry["fields"])]
        self.assertEqual(2, len(bonds))
        self.assertTrue(bonds[0]["uri"].startswith("olcrtc://jitsi?datachannel@"))
        self.assertEqual("3", field(bonds[0], "bond-active"))
        self.assertEqual(f"{rooms[1].room_ref}, {rooms[2].room_ref}", field(bonds[0], "rooms"))
        self.assertTrue(bonds[1]["uri"].startswith("olcrtc://vkcalls?vp8channel@"))
        self.assertEqual("2", field(bonds[1], "bond-active"))
        self.assertEqual(rooms[4].room_ref, field(bonds[1], "rooms"))
        separate = [entry for entry in entries if "bond-vless" not in " ".join(entry["fields"])]
        self.assertEqual([item.room_ref for item in rooms], [entry["uri"].split("@")[-1].split("#")[0] for entry in separate])

    def test_salutejazz_codes_survive_the_round_trip(self):
        entries = bond_entries(render("Сбер", SECRET, [room(8, "salutejazz")], UUID).decode())
        self.assertEqual(f"olcrtc://salutejazz?datachannel@code8:pass8#{SECRET}", entries[0]["uri"])
        self.assertEqual("1", field(entries[0], "bond-active"))

    def test_stopped_rooms_are_still_delivered(self):
        rooms = [room(1), room(2, running=False)]
        text = render("Остановленная", SECRET, rooms, UUID).decode()
        self.assertIn(rooms[1].room_ref, text)

    def test_without_bonding_only_separate_servers_are_written(self):
        text = render("Без бондинга", SECRET, [room(1), room(2)], None).decode()
        entries = bond_entries(text)

        self.assertEqual(2, len(entries))
        self.assertNotIn("bond-vless", text)
        self.assertNotIn("bond-active", text)
        self.assertEqual([room(1).room_ref, room(2).room_ref], [entry["uri"].split("@")[-1].split("#")[0] for entry in entries])

    def test_every_line_carries_the_client_secret_and_valid_headers(self):
        rooms = [room(number) for number in range(1, 4)]
        text = render("Секрет", SECRET, rooms, UUID).decode()

        self.assertTrue(all(SECRET in line for line in text.splitlines() if line.startswith("olcrtc://")))
        update = next(line for line in text.splitlines() if line.startswith("#update: "))
        self.assertTrue(update.removeprefix("#update: ").isdigit())

    def test_empty_key_is_rejected(self):
        with self.assertRaises(ValueError):
            render("Пусто", SECRET, [], UUID)


if __name__ == "__main__":
    unittest.main()

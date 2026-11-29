import asyncio
import errno
import json
import os
import socket
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch


MASTER = "01" * 32
GUEST = "02" * 32
MASTER_REVISION = "fa1c5e7c03b494983c5f6c1d2f1eb88609432e9f935fb7ae351d677ab03e27b8"


class RelayManagerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from lanedeck.models import Room, Settings
        from lanedeck.relay import RelayManager

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.units = self.root / "units"
        self.rooms = self.root / "rooms"
        self.units.mkdir()
        self.rooms.mkdir()
        self.commands = self.root / "commands"
        self.states = self.root / "states"
        self.fail_signal = self.root / "fail-signal"
        self.states.write_text("{}")
        self.systemctl = self.root / "systemctl"
        self.systemctl.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            f"commands = Path({str(self.commands)!r})\n"
            f"states_file = Path({str(self.states)!r})\n"
            f"fail_signal = Path({str(self.fail_signal)!r})\n"
            "args = sys.argv[1:]\n"
            "with commands.open('a') as handle:\n"
            "    handle.write(json.dumps(args) + '\\n')\n"
            "states = json.loads(states_file.read_text())\n"
            "action, *params = args\n"
            "if action == 'is-active':\n"
            "    state = states.get(params[0], 'unknown')\n"
            "    print(state)\n"
            "    sys.exit({'active': 0, 'unknown': 4}.get(state, 3))\n"
            "if action == 'kill' and (fail_signal.exists() or states.get(params[-1]) != 'active'):\n"
            "    sys.exit(1)\n"
            "if action in ('enable', 'disable'):\n"
            "    for unit in params[1:]:\n"
            "        states[unit] = 'active' if action == 'enable' else 'inactive'\n"
            "    states_file.write_text(json.dumps(states))\n"
            "if action == 'stop':\n"
            "    states[params[0]] = 'inactive'\n"
            "    states_file.write_text(json.dumps(states))\n"
        )
        self.systemctl.chmod(0o755)
        self.olcrtc = self.root / "olcrtc"
        self.settings = Settings(
            token="test", owner_id=1, jitsi=("https://meet.example",),
            bonding=True, stats_interval=60, poll_concurrency=4,
            db_path=self.root / "bot.db", rooms_dir=self.rooms, unit_dir=self.units,
            olcrtc_bin=self.olcrtc, xray_bin=self.root / "xray",
        )
        self.manager = RelayManager(
            self.settings, systemctl=str(self.systemctl), relay_gid=os.getgid(),
            reload_timeout=0.3, reload_poll_interval=0.01,
        )
        self.loopback_available = True
        try:
            port = self.manager.allocate_port(set())
        except RuntimeError:
            self.loopback_available = False
            with self.assertRaises(PermissionError), socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))

            async def make_request(function, *args, **kwargs):
                return function(*args, **kwargs)

            self.enterContext(patch("lanedeck.relay.asyncio.to_thread", make_request))
            relay_socket = self.enterContext(patch("lanedeck.relay.socket"))
            relay_socket.socket.return_value.__enter__.return_value.getsockname.return_value = (
                "127.0.0.1", 32768,
            )
            port = self.manager.allocate_port(set())
        self.room = Room(
            id=1, slug="vkcalls-abcd", name="Room", platform="vkcalls",
            room_ref="https://vk.ru/call/join/abc-123", transport="vp8channel",
            stats_port=port, running=True, deleted=False,
            last_link="unknown", last_error="",
        )

    @property
    def keys(self):
        return self.rooms / f"{self.room.slug}.keys"

    def read_commands(self):
        return [json.loads(line) for line in self.commands.read_text().splitlines()]

    def stats_responses(self, revisions):
        transport = self.enterContext(patch("lanedeck.relay.HTTPConnection"))
        connection = transport.return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status = 200

        def reply():
            revision = revisions.pop(0) if len(revisions) > 1 else revisions[0]
            return json.dumps({
                "instance_id": "relay-process", "keyring_revision": revision,
                "link": "up", "keys": {}, "total": {"up": 0, "down": 0},
            }).encode()

        response.read.side_effect = reply
        return connection.request

    async def test_create_persists_relay_config_and_enables_unit(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        config = json.loads((self.rooms / f"{self.room.slug}.yaml").read_text())
        self.assertEqual(config, {
            "mode": "srv", "auth": {"provider": "vkcalls"},
            "room": {"id": self.room.room_ref}, "crypto": {"keys_file": str(self.keys)},
            "net": {"transport": "vp8channel", "dns": "1.1.1.1:53"},
            "stats": {"listen": f"127.0.0.1:{self.room.stats_port}"},
            "egress": {"allow": "127.0.0.1:10000"},
        })
        unit = (self.units / self.room.unit).read_text()
        self.assertIn("RestartSec=300s", unit)
        self.assertIn("User=olcrtc", unit)
        self.assertIn("ProtectSystem=strict", unit)
        self.assertNotIn(MASTER, unit)
        self.assertEqual(set(self.keys.read_text().splitlines()), {MASTER, GUEST})
        self.assertEqual(self.keys.stat().st_mode & 0o777, 0o640)
        self.assertEqual(await self.manager.unit_state(self.room.unit), "active")
        await self.manager.stop_room(self.room)
        self.assertEqual(await self.manager.unit_state(self.room.unit), "inactive")
        await self.manager.remove_room(self.room)
        await self.manager.remove_room(self.room)
        self.assertEqual(list(self.rooms.iterdir()), [])
        self.assertEqual(list(self.units.iterdir()), [])

    async def test_room_start_does_not_replace_ring_if_port_is_occupied(self):
        from lanedeck.relay import StatsPortConflict

        with patch("lanedeck.relay.socket") as relay_socket:
            listener = relay_socket.socket.return_value.__enter__.return_value
            listener.bind.side_effect = OSError(errno.EADDRINUSE, "address already in use")
            with self.assertRaises(StatsPortConflict):
                await self.manager.create_room(self.room, [MASTER])
        self.assertFalse(self.keys.exists())
        await self.manager.create_room(self.room, [MASTER])
        self.assertEqual(await self.manager.unit_state(self.room.unit), "active")

    async def test_revoke_waits_for_applied_revision(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        requests = self.stats_responses(["a" * 64, "", MASTER_REVISION])
        await self.manager.apply_ring(self.room, [MASTER])
        self.assertEqual(requests.call_count, 3)
        self.assertTrue(all(request.args == ("GET", "/stats") for request in requests.call_args_list))
        self.assertEqual(self.keys.read_text(), MASTER + "\n")
        self.assertTrue(any(command[0] == "kill" for command in self.read_commands()))

    async def test_revision_mismatch_retains_new_ring_and_reports_failure(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        self.stats_responses(["a" * 64])
        old_inode = self.keys.stat().st_ino
        with self.assertRaisesRegex(RuntimeError, "ревизи"):
            await self.manager.apply_ring(self.room, [MASTER])
        self.assertEqual(self.keys.read_text(), MASTER + "\n")
        self.assertNotEqual(self.keys.stat().st_ino, old_inode)

    async def test_active_room_signal_failure_keeps_ring_pending(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        self.fail_signal.touch()
        self.stats_responses([MASTER_REVISION])
        with self.assertRaisesRegex(RuntimeError, "systemctl kill"):
            await self.manager.apply_ring(self.room, [MASTER])
        self.assertEqual(self.keys.read_text(), MASTER + "\n")

    async def test_stopped_ring_is_persisted_and_invalid_ring_is_rejected(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        await self.manager.stop_room(self.room)
        await self.manager.apply_ring(replace(self.room, running=False), [MASTER])
        with self.assertRaises(RuntimeError) as raised:
            await self.manager.apply_ring(replace(self.room, running=False), ["bad-secret"])
        self.assertNotIn("bad-secret", str(raised.exception))
        self.assertEqual(self.keys.read_text(), MASTER + "\n")
        self.assertFalse(any(command[0] == "kill" for command in self.read_commands()))

    async def test_running_room_with_no_main_process_is_not_confirmed(self):
        await self.manager.create_room(self.room, [MASTER, GUEST])
        await self.manager.stop_room(self.room)
        with self.assertRaises(RuntimeError):
            await self.manager.apply_ring(self.room, [MASTER])
        self.assertEqual(self.keys.read_text(), MASTER + "\n")

    async def test_vk_links_accept_only_join_route_and_exact_origins(self):
        self.assertEqual(
            await self.manager.room_reference("vkcalls", " https://vk.com/call/join/eZ_a-12/ "),
            "https://vk.com/call/join/eZ_a-12",
        )
        for invalid in (
            "http://vk.ru/call/join/abc", "https://vk.ru.evil.test/call/join/abc",
            "https://evil.test@vk.ru/call/join/abc", "https://vk.ru:443/call/join/abc",
            "https://vk.ru/call/join/abc?x=1", "https://vk.ru/call/join/abc#secret",
            "https://vk.ru/call/join/x%2Fy", "https://vk.ru/call/join/a\nb",
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                await self.manager.room_reference("vkcalls", invalid)

    async def test_jitsi_uses_configured_base_after_successful_http_probe(self):
        with patch("lanedeck.relay.HTTPSConnection") as connection:
            connection.return_value.getresponse.return_value.__enter__.return_value.status = 200
            reference = await self.manager.room_reference("jitsi", None)
            self.assertRegex(reference, r"^https://meet\.example/meeting-[0-9a-f]{16}$")
            self.assertTrue(all(word not in reference.lower() for word in ("vpn", "olcrtc", "lanedeck", "multilane")))
            connection.return_value.request.assert_called_once_with("GET", "/")
            with self.assertRaises(ValueError):
                await self.manager.room_reference("jitsi", "https://wrong.example")
            connection.return_value.getresponse.return_value.__enter__.return_value.status = 403
            with self.assertRaisesRegex(RuntimeError, "403"):
                await self.manager.room_reference("jitsi", "https://meet.example")

    async def test_gen_executes_olcrtc_and_selects_the_single_valid_room(self):
        self.olcrtc.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "with open(sys.argv[1]) as f: config = json.load(f)\n"
            "assert config == {'mode': 'gen', 'auth': {'provider': 'salutejazz'}, "
            "'gen': {'amount': 1}, 'net': {'dns': '1.1.1.1:53'}}\n"
            "print('diagnostic: ignored')\n"
            "print('abc1:def2')\n"
        )
        self.olcrtc.chmod(0o755)
        self.assertEqual(await self.manager.room_reference("salutejazz", None), "abc1:def2")

    async def test_bonding_enables_both_configured_loopback_services(self):
        await self.manager.start_bonding()
        self.assertEqual(await self.manager.unit_state("olcrtc-xray.service"), "active")
        self.assertEqual(await self.manager.unit_state("olcrtc-bondmux.service"), "active")

    async def test_journal_diagnostic_returns_only_allowlisted_text(self):
        journalctl = self.root / "journalctl"
        journalctl.write_text(
            f"#!{sys.executable}\n"
            "print('vkcalls: HTTP 401 Refused a guest private-value')\n"
        )
        journalctl.chmod(0o755)
        self.manager.journalctl = str(journalctl)
        diagnostic = await self.manager.room_diagnostic(self.room)
        self.assertIn("HTTP 401", diagnostic)
        self.assertNotIn("private-value", diagnostic)

    async def test_allocated_stats_port_avoids_reserved_rooms(self):
        with patch("lanedeck.relay.socket") as relay_socket:
            listener = relay_socket.socket.return_value.__enter__.return_value
            listener.getsockname.side_effect = [("127.0.0.1", 15000), ("127.0.0.1", 15001)]
            self.assertEqual(self.manager.allocate_port({15000}), 15001)

    async def test_stats_over_loopback_http(self):
        requests = []

        async def handle(reader, writer):
            try:
                requests.append(await reader.readuntil(b"\r\n\r\n"))
                body = b'{"instance_id":"relay","keyring_revision":"","link":"connecting"}'
                writer.write(
                    b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode() + b"\r\n\r\n" + body
                )
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        if not self.loopback_available:
            self.skipTest("TCP sockets are unavailable in this environment")
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            snapshot = await self.manager.stats(replace(self.room, stats_port=port))
        self.assertEqual(snapshot["link"], "connecting")
        self.assertTrue(requests[0].startswith(b"GET /stats "))

    async def test_revision_uses_sorted_unique_key_ids(self):
        from lanedeck.relay import keyring_revision

        self.assertEqual(keyring_revision([MASTER]), MASTER_REVISION)
        first = keyring_revision([MASTER, GUEST])
        self.assertNotEqual(first, MASTER_REVISION)
        self.assertEqual(first, keyring_revision([GUEST, MASTER.upper(), GUEST]))


if __name__ == "__main__":
    unittest.main()

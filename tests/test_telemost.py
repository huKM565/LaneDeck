import asyncio
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from lanedeck.models import Settings
from lanedeck.relay import RelayError, RelayManager, normalize_telemost_cookie, parse_telemost_url
from lanedeck.service import Service
from lanedeck.store import Store
from lanedeck.subscriptions import render
from tests.test_telegram import OwnerChat


def make_settings(root: Path) -> Settings:
    return Settings(
        token="123:test",
        owner_id=100,
        jitsi=("https://meet.example",),
        bonding=True,
        db_path=root / "bot.db",
        rooms_dir=root / "rooms",
        unit_dir=root / "units",
        bond_uuid="11111111-2222-3333-4444-555555555555",
    )


class FakeTelemostServer:
    def __init__(self):
        self.requests: list[tuple[str, str, dict[str, str], bytes]] = []
        self.me_status = 200
        self.me_body: bytes = json.dumps({"uid": "777001"}).encode()
        self.create_status = 201
        self.counter = 0
        self.custom_create_body: bytes | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parent.requests.append(("GET", self.path, {k.lower(): v for k, v in self.headers.items()}, b""))
                self.send_response(parent.me_status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(parent.me_body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                parent.requests.append(("POST", self.path, {k.lower(): v for k, v in self.headers.items()}, body))
                self.send_response(parent.create_status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                if parent.custom_create_body is not None:
                    self.wfile.write(parent.custom_create_body)
                    return
                parent.counter += 1
                payload = {"uri": f"https://telemost.yandex.ru/j/100000{parent.counter}"}
                self.wfile.write(json.dumps(payload).encode())

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


class TelemostRelayTests(unittest.IsolatedAsyncioTestCase):
    def test_cookie_and_url_normalization(self):
        self.assertEqual(normalize_telemost_cookie("abc123"), "Session_id=abc123")
        self.assertEqual(normalize_telemost_cookie("Cookie: Session_id=abc123; sessionid2=zzz"), "Session_id=abc123; sessionid2=zzz")
        with self.assertRaises(ValueError):
            normalize_telemost_cookie("yandexuid=123")
        with self.assertRaises(ValueError):
            normalize_telemost_cookie("Session_id=abc\nfoo=bar")
        self.assertEqual(parse_telemost_url("https://telemost.yandex.com/j/424242/"), "https://telemost.yandex.ru/j/424242")
        with self.assertRaises(ValueError):
            parse_telemost_url("https://vk.ru/call/join/abc")

    async def test_relay_creates_telemost_room_and_handles_errors(self):
        with tempfile.TemporaryDirectory() as tmp, FakeTelemostServer() as srv:
            settings = make_settings(Path(tmp))
            manager = RelayManager(settings, telemost_host="127.0.0.1", telemost_port=srv.port, telemost_https=False)

            url = await manager.room_reference("telemost", None, telemost_cookie="raw_session_token")
            self.assertEqual(url, "https://telemost.yandex.ru/j/1000001")
            self.assertEqual(len(srv.requests), 2)
            get_req, post_req = srv.requests
            self.assertEqual(get_req[1], "/telemost_front/v2/telemost/users/me")
            self.assertEqual(get_req[2]["cookie"], "Session_id=raw_session_token")
            self.assertEqual(post_req[1], "/telemost_front/v2/telemost/conferences?next_gen_media_platform_allowed=true")
            self.assertEqual(post_req[2]["x-uid"], "777001")
            self.assertEqual(post_req[3], b"{}")

            manual = await manager.room_reference("telemost", "https://telemost.yandex.ru/j/999888")
            self.assertEqual(manual, "https://telemost.yandex.ru/j/999888")

            srv.me_status = 401
            with self.assertRaises(RelayError):
                await manager.telemost_uid("bad")

            srv.me_status = 200
            srv.create_status = 429
            with self.assertRaises(RelayError):
                await manager.room_reference("telemost", None, telemost_cookie="tok")

            srv.create_status = 200
            srv.custom_create_body = b"<html>captcha</html>"
            with self.assertRaises(RelayError):
                await manager.room_reference("telemost", None, telemost_cookie="tok")


class FakeServiceRelay:
    def __init__(self):
        self.counter = 0

    def allocate_port(self, reserved):
        port = 20000
        while port in reserved:
            port += 1
        return port

    async def telemost_uid(self, cookie: str) -> str:
        if "invalid" in cookie:
            raise RelayError("Яндекс отклонил куку (HTTP 401).")
        return "555"

    async def room_reference(self, platform: str, reference: str | None, *, telemost_cookie: str | None = None) -> str:
        if platform == "telemost":
            if reference:
                return parse_telemost_url(reference)
            assert telemost_cookie
            self.counter += 1
            return f"https://telemost.yandex.ru/j/5000{self.counter}"
        return f"https://meet.example/r-{self.counter}"

    async def start_bonding(self):
        return None

    async def create_room(self, room, secrets):
        return None

    async def apply_ring(self, room, secrets):
        return None

    async def unit_state(self, unit):
        return "active"


class TelemostServiceAndWizardTests(unittest.IsolatedAsyncioTestCase):
    async def test_service_and_subscription_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(Path(tmp))
            store = Store(settings.db_path)
            try:
                service = Service(settings, store, FakeServiceRelay())
                self.assertFalse(service.has_telemost_cookie())
                with self.assertRaises(ValueError):
                    await service.create_room("ТМ", "telemost", None)
                uid = await service.set_telemost_cookie("my_session_val")
                self.assertEqual(uid, "555")
                self.assertTrue(service.has_telemost_cookie())
                r1 = await service.create_room("ТМ-1", "telemost", None)
                r2 = await service.create_room("ТМ-2", "telemost", None)
                self.assertEqual(r1.transport, "vp8channel")
                self.assertEqual(r1.room_ref, "https://telemost.yandex.ru/j/50001")
                self.assertEqual(r2.room_ref, "https://telemost.yandex.ru/j/50002")
                sub = render("Нода", "a" * 64, [r1, r2], settings.bond_uuid).decode()
                self.assertIn("olcrtc://telemost?vp8channel@https://telemost.yandex.ru/j/50001#", sub)
                self.assertIn("##name: Нода — Телемост 2x", sub)
                self.assertIn("##rooms: https://telemost.yandex.ru/j/50002", sub)
            finally:
                store.close()

    async def test_telegram_wizard_telemost_cookie_and_manual_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = make_settings(Path(tmp))
            store = Store(settings.db_path)
            try:
                service = Service(settings, store, FakeServiceRelay())
                chat = OwnerChat(service)
                await chat.message("/rooms")
                await chat.click("➕ Добавить комнаты")
                await chat.click("Телемост")
                self.assertIn("Session_id", list(chat.session.messages.values())[-1].text)
                await chat.message("valid_cookie_value")
                self.assertTrue(service.has_telemost_cookie())
                self.assertIn("Сколько комнат сгенерировать", list(chat.session.messages.values())[-1].text)
                await chat.message("2")
                await chat.click("Имя по умолчанию")
                await chat.click("Создать комнаты")
                rooms = [r for r in service.list_rooms() if r.platform == "telemost"]
                self.assertEqual(len(rooms), 2)

                await chat.click("➕ Добавить комнаты")
                self.assertIn("Сколько комнат сгенерировать", list(chat.session.messages.values())[-1].text)
                await chat.click("🔗 Ссылки вручную")
                await chat.message("https://telemost.yandex.ru/j/777111\nhttps://telemost.yandex.ru/j/777222")
                await chat.click("Имя по умолчанию")
                await chat.click("Создать комнаты")
                refs = {r.room_ref for r in service.list_rooms() if r.platform == "telemost"}
                self.assertIn("https://telemost.yandex.ru/j/777111", refs)
                self.assertIn("https://telemost.yandex.ru/j/777222", refs)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

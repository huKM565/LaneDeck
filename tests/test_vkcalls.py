import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from aiogram.methods import DeleteMessage, SendPhoto
from aiohttp import web

from lanedeck.models import Room, Settings
from lanedeck.relay import RelayManager
from lanedeck.service import Service
from lanedeck.store import Store
from lanedeck.subscriptions import render
from lanedeck.vk_auth import VkClient
from tests.test_telegram import OwnerChat


def make_settings(root: Path) -> Settings:
    return Settings(
        token="123:test",
        owner_id=42,
        jitsi=("https://meet.example",),
        bonding=True,
        db_path=root / "bot.db",
        rooms_dir=root / "rooms",
        unit_dir=root / "units",
        bond_uuid="11111111-2222-3333-4444-555555555555",
    )


class FakeVkWorld:
    def __init__(self):
        self.user_id = 418779211
        self.user_name = ("Иван", "Технический")
        self.groups: list[dict] = []
        self.next_group_id = 900100
        self.next_call = 0
        self.qr_statuses = [1, 2]
        self.qr_poll_index = 0
        self.otp_validated = False
        self.require_otp = False
        self.expected_otp = "892510"
        self.calls_start_failures = 0
        self.expired_tokens: set[str] = set()
        self.active_access_token = "vk1.a.qr_initial_token"
        self.refreshed_access_token = "vk1.a.refreshed_token"
        self.api_calls: list[tuple[str, dict]] = []
        self.ok_calls: list[tuple[str, dict]] = []
        self.ws_peers: dict[str, list[web.WebSocketResponse]] = {}
        self.ws_queries: list[dict[str, str]] = []
        self.runner: web.AppRunner | None = None
        self.base_url = ""
        self.host_port = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/method/{method}", self._handle_api)
        app.router.add_post("/", self._handle_login)
        app.router.add_post("/fb.do", self._handle_ok)
        app.router.add_get("/ws/{link_id}", self._handle_ws)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.host_port = f"127.0.0.1:{port}"
        self.base_url = f"http://{self.host_port}"

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()

    def client(self) -> VkClient:
        return VkClient(
            api_base=self.base_url,
            login_base=self.base_url,
            ok_base=self.base_url,
            timeout=5.0,
            flip_timeout=3.0,
            retry_delay=0.01,
        )

    async def _handle_api(self, request: web.Request) -> web.Response:
        method = request.match_info["method"]
        form = dict(await request.post())
        self.api_calls.append((method, form))

        if method == "auth.getAnonymToken":
            return web.json_response({"response": {"token": "anon_tok_1"}})

        if method == "auth.getAuthCode":
            return web.json_response({
                "response": {
                    "auth_hash": "hash_123",
                    "auth_url": "https://qr.vk.ru/ca?q=test123",
                    "auth_id": "id_123",
                    "expires_in": 300,
                }
            })

        if method == "auth.checkAuthCode":
            if self.require_otp:
                if self.otp_validated:
                    return web.json_response({"response": {"status": 2, "super_app_token": "sat_123"}})
                return web.json_response({"response": {"status": 5}})
            idx = min(self.qr_poll_index, len(self.qr_statuses) - 1)
            status = self.qr_statuses[idx]
            self.qr_poll_index += 1
            if status == 2:
                return web.json_response({"response": {"status": 2, "super_app_token": "sat_123"}})
            return web.json_response({"response": {"status": status}})

        if method == "auth.validateAuthCode":
            if form.get("validation_code") == self.expected_otp:
                self.otp_validated = True
                return web.json_response({"response": {"status": 0}})
            return web.json_response({"response": {"status": 1}})

        token = form.get("access_token", "")
        if token in self.expired_tokens:
            return web.json_response({"error": {"error_code": 5, "error_msg": "User authorization failed: access_token has expired."}})

        if method == "users.get":
            return web.json_response({
                "response": [{"id": self.user_id, "first_name": self.user_name[0], "last_name": self.user_name[1]}],
            })

        if method == "groups.get":
            return web.json_response({"response": {"count": len(self.groups), "items": list(self.groups)}})

        if method == "groups.create":
            self.next_group_id += 1
            gid = self.next_group_id
            group = {"id": gid, "name": form.get("title", ""), "is_closed": 0, "type": form.get("type", "group")}
            self.groups.append(group)
            return web.json_response({"response": group})

        if method == "groups.edit":
            gid = int(form["group_id"])
            for group in self.groups:
                if group["id"] == gid:
                    group["is_closed"] = int(form.get("access", "0"))
            return web.json_response({"response": 1})

        if method == "messages.getCallToken":
            gid = int(form.get("group_id", "0"))
            suffix = f"g{abs(gid)}" if gid < 0 else "user"
            return web.json_response({
                "response": {
                    "token": f"$call_{suffix}_{token[-6:]}",
                    "api_base_url": self.base_url,
                }
            })

        if method == "calls.start":
            if self.calls_start_failures > 0:
                self.calls_start_failures -= 1
                return web.json_response({"error": {"error_code": 10, "error_msg": "Internal server error"}})
            self.next_call += 1
            return web.json_response({"response": {"join_link": f"https://vk.ru/call/join/room{self.next_call}"}})

        return web.json_response({"error": {"error_code": 3, "error_msg": f"Unknown method {method}"}})

    async def _handle_login(self, request: web.Request) -> web.Response:
        act = request.query.get("act", "")
        if act == "connect_code_auth":
            resp = web.json_response({
                "type": "okay",
                "data": {"response_type": "auth_token", "access_token": self.active_access_token},
            })
            resp.set_cookie("remixdsid", "dsid_val_1", path="/")
            resp.set_cookie("remixnsid", "nsid_val_1", path="/")
            return resp
        if act == "web_token":
            cookie_header = request.headers.get("Cookie", "")
            if "remixdsid=dsid_val_1" not in cookie_header:
                return web.json_response({"type": "error", "error_info": "unauthorized"})
            resp = web.json_response({
                "type": "okay",
                "data": {"access_token": self.refreshed_access_token},
            })
            resp.set_cookie("remixdsid", "dsid_val_1", path="/")
            return resp
        return web.json_response({"type": "error", "error_info": "bad_act"})

    async def _handle_ok(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        method = form.get("method", "")
        self.ok_calls.append((method, form))
        if method == "auth.anonymLogin":
            session_data = json.loads(form["session_data"])
            tok = session_data["auth_token"]
            return web.json_response({"session_key": f"sk:{tok}", "uid": f"ok_{tok}"})
        if method == "vchat.joinConversationByLink":
            link_id = form["joinLink"]
            return web.json_response({"endpoint": f"ws://{self.host_port}/ws/{link_id}"})
        return web.json_response({"error_code": 1, "error_msg": "bad ok method"})

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        link_id = request.match_info["link_id"]
        self.ws_queries.append(dict(request.query))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        peers = self.ws_peers.setdefault(link_id, [])
        peers.append(ws)
        if len(peers) >= 3:
            note = json.dumps({"type": "notification", "notification": "connection", "topology": "SERVER"})
            for peer in list(peers):
                if not peer.closed:
                    await peer.send_str(note)
        try:
            async for _ in ws:
                pass
        finally:
            if ws in peers:
                peers.remove(ws)
        return ws


class FakeUnitRelay(RelayManager):
    def __init__(self, settings: Settings, vk_client: VkClient):
        super().__init__(settings, vk_client=vk_client)
        self.configs_written: list[tuple[Room, str | None]] = []

    def allocate_port(self, reserved: set[int]) -> int:
        port = 21000
        while port in reserved:
            port += 1
        return port

    async def start_bonding(self) -> None:
        return None

    async def create_room(self, room: Room, secrets: list[str], *, auth_token: str | None = None) -> None:
        self.configs_written.append((room, auth_token))

    async def start_room(self, room: Room, secrets: list[str], *, auth_token: str | None = None) -> None:
        self.configs_written.append((room, auth_token))

    async def apply_ring(self, room: Room, secrets: list[str]) -> None:
        return None

    async def unit_state(self, unit: str) -> str:
        return "active"


class VkCallsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.world = FakeVkWorld()
        await self.world.start()

    async def asyncTearDown(self) -> None:
        await self.world.stop()

    async def test_qr_login_creates_closed_groups_then_reuses_and_flips_on_refresh(self) -> None:
        client = self.world.client()
        qr = await client.start_qr_auth()
        self.assertEqual(qr["auth_url"], "https://qr.vk.ru/ca?q=test123")
        self.assertTrue(qr["qr_png"].startswith(b"\x89PNG"))

        first_poll = await client.check_qr_auth(qr["anonymous_token"], qr["auth_hash"])
        self.assertEqual(first_poll["status"], 1)
        second_poll = await client.check_qr_auth(qr["anonymous_token"], qr["auth_hash"])
        self.assertEqual(second_poll["status"], 2)

        access_token, cookies = await client.exchange_super_app_token(second_poll["super_app_token"])
        self.assertEqual(access_token, self.world.active_access_token)
        self.assertEqual(cookies.get("remixdsid"), "dsid_val_1")

        auth = await client.setup_account(access_token, cookies)
        self.assertEqual(auth["server_group_id"], 900101)
        self.assertEqual(auth["helper_group_id"], 900102)
        titles = [g["title"] for g in auth["created_groups"]]
        self.assertEqual(len(titles), 2)
        self.assertNotEqual(titles[0], titles[1])
        self.assertTrue(all(title and "lanedeck" not in title.lower() and "relay" not in title.lower() for title in titles))
        self.assertEqual(auth["server_group_title"], titles[0])
        self.assertEqual(auth["helper_group_title"], titles[1])
        self.assertTrue(auth["server_token"].startswith("cuid:418779211:$call_g900101_"))

        create_calls = [params for method, params in self.world.api_calls if method == "groups.create"]
        self.assertEqual(len(create_calls), 2)
        self.assertTrue(all(call["type"] == "group" for call in create_calls))
        edit_calls = [params for method, params in self.world.api_calls if method == "groups.edit"]
        self.assertEqual(len(edit_calls), 2)
        self.assertTrue(all(call["access"] == "2" for call in edit_calls))
        call_token_gids = [params.get("group_id") for method, params in self.world.api_calls if method == "messages.getCallToken"]
        self.assertEqual(call_token_gids, [None, "-900101", "-900102"])

        reauth = await client.setup_account(access_token, cookies, existing_auth=auth)
        self.assertEqual(reauth["created_groups"], [])
        self.assertEqual(reauth["server_group_id"], 900101)
        self.assertEqual(reauth["helper_group_id"], 900102)
        self.assertEqual(len([m for m, _ in self.world.api_calls if m == "groups.create"]), 2)

        self.world.expired_tokens.add(self.world.active_access_token)
        join_link, updated_auth = await client.create_call_and_flip(auth)
        self.assertEqual(join_link, "https://vk.ru/call/join/room1")
        self.assertEqual(updated_auth["access_token"], self.world.refreshed_access_token)

        join_payloads = [params.get("payload") for method, params in self.world.ok_calls if method == "vchat.joinConversationByLink"]
        self.assertEqual(len(join_payloads), 3)
        self.assertEqual(join_payloads.count(json.dumps({"community_user_id": 418779211})), 2)
        self.assertEqual(join_payloads.count(None), 1)

    async def test_relay_config_stores_auth_token_and_subscriptions_omit_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            (root / "units").mkdir(parents=True)
            (root / "rooms").mkdir(parents=True)
            gid = os.getgid()

            called: list[list[str]] = []

            async def fake_exec(*args, **kwargs):
                called.append(list(args))
                class Proc:
                    returncode = 0
                    async def communicate(self):
                        return (b"inactive\n" if "is-active" in args else b"", b"")
                    def kill(self):
                        return None
                    async def wait(self):
                        return 0
                return Proc()

            orig_exec = asyncio.create_subprocess_exec
            asyncio.create_subprocess_exec = fake_exec
            try:
                manager = RelayManager(settings, relay_gid=gid)
                port = manager.allocate_port(set())
                room = Room(
                    id=1,
                    slug="vkcalls-test1",
                    name="VK Room",
                    platform="vkcalls",
                    room_ref="https://vk.ru/call/join/test1",
                    transport="vp8channel",
                    stats_port=port,
                )
                await manager.create_room(room, ["a" * 64], auth_token="cuid:418779211:$secret_tok")
                yaml_path = settings.rooms_dir / f"{room.slug}.yaml"
                self.assertEqual(yaml_path.stat().st_mode & 0o777, 0o640)
                parsed = json.loads(yaml_path.read_text(encoding="utf-8"))
                self.assertEqual(parsed["auth"], {"provider": "vkcalls", "token": "cuid:418779211:$secret_tok"})
                sub = render("Ключ", "a" * 64, [room], settings.bond_uuid).decode("utf-8")
                self.assertNotIn("cuid:418779211", sub)
                self.assertNotIn("secret_tok", sub)
            finally:
                asyncio.create_subprocess_exec = orig_exec

    async def test_telegram_qr_and_manual_token_wizards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store = Store(settings.db_path)
            try:
                relay = FakeUnitRelay(settings, self.world.client())
                service = Service(settings, store, relay)
                chat = OwnerChat(service)
                wizard = None
                from lanedeck.telegram_rooms import RoomWizard
                for handler in chat.dispatcher.sub_routers[0].callback_query.handlers:
                    bound = getattr(handler.callback, "__self__", None)
                    if isinstance(bound, RoomWizard):
                        wizard = bound
                        break
                assert wizard is not None
                wizard.qr_poll_interval = 0.01

                await chat.message("/rooms")
                await chat.click("➕ Добавить комнаты")
                await chat.click("VK Calls")
                auth_prompt = list(chat.session.messages.values())[-1].text
                self.assertIn("случайными названиями", auth_prompt)

                await chat.click("📱 Войти по QR-коду")
                self.assertTrue(any(isinstance(req, SendPhoto) for req in chat.session.requests))
                qr_photo = [m for m in chat.session.messages.values() if m.photo][-1]
                self.assertIn("https://qr.vk.ru/ca?q=test123", qr_photo.caption)

                for _ in range(100):
                    if service.can_auto_create_vk() and "Сколько комнат сгенерировать" in (list(chat.session.messages.values())[-1].text or ""):
                        break
                    await asyncio.sleep(0.02)

                self.assertTrue(service.can_auto_create_vk())
                self.assertTrue(any(isinstance(req, DeleteMessage) for req in chat.session.requests))
                info = service.vk_auth_info()
                self.assertIsNotNone(info)
                group_title = info["server_group_title"]
                self.assertTrue(group_title)
                self.assertNotIn("lanedeck", group_title.lower())
                self.assertNotIn("relay", group_title.lower())
                messages_text = "\n".join(m.text for m in chat.session.messages.values() if m.text)
                self.assertIn("Созданы закрытые технические сообщества", messages_text)
                self.assertIn(group_title, messages_text)
                self.assertIn("Сколько комнат сгенерировать", list(chat.session.messages.values())[-1].text)

                await chat.message("2")
                await chat.click("Имя по умолчанию")
                await chat.click("Создать комнаты")

                vk_rooms = [r for r in service.list_rooms() if r.platform == "vkcalls"]
                self.assertEqual(len(vk_rooms), 2)
                self.assertEqual([r.room_ref for r in vk_rooms], [
                    "https://vk.ru/call/join/room1",
                    "https://vk.ru/call/join/room2",
                ])
                self.assertEqual(len(relay.configs_written), 2)
                self.assertTrue(all(tok and tok.startswith("cuid:418779211:") for _, tok in relay.configs_written))

                service.clear_vk_auth()
                self.assertFalse(service.has_vk_auth())

                await chat.click("➕ Добавить комнаты")
                await chat.click("🔑 Вставить токен вручную")
                await chat.message("vk1.a.manual_token_123456")
                self.assertTrue(service.can_auto_create_vk())
                self.assertIn("Сколько комнат сгенерировать", list(chat.session.messages.values())[-1].text)
                await chat.click("🔗 Ссылки вручную")
                await chat.message("https://vk.ru/call/join/manual1")
                await chat.click("Имя по умолчанию")
                await chat.click("Создать комнаты")
                refs = {r.room_ref for r in service.list_rooms() if r.platform == "vkcalls"}
                self.assertIn("https://vk.ru/call/join/manual1", refs)
            finally:
                store.close()

    async def test_telegram_qr_otp_code_validation(self) -> None:
        self.world.require_otp = True
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = make_settings(root)
            store = Store(settings.db_path)
            try:
                relay = FakeUnitRelay(settings, self.world.client())
                service = Service(settings, store, relay)
                chat = OwnerChat(service)
                wizard = None
                from lanedeck.telegram_rooms import RoomWizard
                for handler in chat.dispatcher.sub_routers[0].callback_query.handlers:
                    bound = getattr(handler.callback, "__self__", None)
                    if isinstance(bound, RoomWizard):
                        wizard = bound
                        break
                assert wizard is not None
                wizard.qr_poll_interval = 0.01

                await chat.message("/rooms")
                await chat.click("➕ Добавить комнаты")
                await chat.click("VK Calls")
                await chat.click("📱 Войти по QR-коду")

                for _ in range(100):
                    captions = [m.caption or "" for m in chat.session.messages.values() if m.photo]
                    if captions and "Введите код подтверждения из приложения VK" in captions[-1]:
                        break
                    await asyncio.sleep(0.02)

                captions = [m.caption or "" for m in chat.session.messages.values() if m.photo]
                self.assertIn("Введите код подтверждения из приложения VK", captions[-1])

                await chat.message("111111")
                self.assertIn("Неверный код", list(chat.session.messages.values())[-1].text)
                self.assertFalse(service.can_auto_create_vk())

                await chat.message("892510")
                for _ in range(100):
                    if service.can_auto_create_vk() and "Сколько комнат сгенерировать" in (list(chat.session.messages.values())[-1].text or ""):
                        break
                    await asyncio.sleep(0.02)

                self.assertTrue(self.world.otp_validated)
                self.assertTrue(service.can_auto_create_vk())
                self.assertIn("Сколько комнат сгенерировать", list(chat.session.messages.values())[-1].text)
            finally:
                store.close()

    async def test_calls_start_retries_internal_server_error_and_sends_signaling_params(self) -> None:
        client = self.world.client()
        auth = await client.setup_account(self.world.active_access_token, {"remixdsid": "dsid_val_1"})
        self.world.calls_start_failures = 2
        join_link, _ = await client.create_call_and_flip(auth)
        self.assertEqual(join_link, "https://vk.ru/call/join/room1")
        self.assertEqual(self.world.calls_start_failures, 0)
        self.assertEqual(len(self.world.ws_queries), 3)
        for query in self.world.ws_queries:
            self.assertEqual(query.get("platform"), "WEB")
            self.assertEqual(query.get("tgt"), "join")
            self.assertEqual(query.get("capabilities"), "2F7F")
            self.assertEqual(query.get("clientType"), "VK")


if __name__ == "__main__":
    unittest.main()

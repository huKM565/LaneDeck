import asyncio
import io
import logging
import re
import secrets
import weakref
import zipfile
from pathlib import Path

from .models import AccessKey, Room, Settings, Traffic
from .relay import RelayError, StatsPortConflict, normalize_telemost_cookie
from .store import Store
from .subscriptions import PROVIDERS, render

LOG = logging.getLogger(__name__)


def clean_name(name: str) -> str:
    if any(ord(char) < 32 or ord(char) == 127 for char in name) or len(name.strip()) > 120:
        raise ValueError("Имя должно быть одной строкой длиной до 120 символов.")
    return name.strip()


def memory_warning() -> str:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                available = int(line.split()[1]) // 1024
                if available < 200:
                    return f"Свободно {available} МиБ ОЗУ: комнате может не хватить памяти."
                return ""
    except (OSError, ValueError, IndexError):
        return ""
    return ""


class Service:
    def __init__(self, settings: Settings, store: Store, relay):
        self.settings = settings
        self.store = store
        self.relay = relay
        self._room_locks = weakref.WeakValueDictionary()
        self._work = asyncio.Semaphore(settings.poll_concurrency)
        self._bonding_lock = asyncio.Lock()
        self._bonding_started = False

    def _room_lock(self, room_id: int) -> asyncio.Lock:
        lock = self._room_locks.get(room_id)
        if lock is None:
            lock = asyncio.Lock()
            self._room_locks[room_id] = lock
        return lock

    def list_rooms(self) -> list[Room]:
        return self.store.rooms()

    def get_room(self, room_id: int) -> Room:
        return self.store.room(room_id)

    def has_telemost_cookie(self) -> bool:
        return bool(self.store.telemost_cookie())

    async def set_telemost_cookie(self, raw: str) -> str:
        cookie = normalize_telemost_cookie(raw)
        uid = ""
        if hasattr(self.relay, "telemost_uid"):
            uid = await self.relay.telemost_uid(cookie)
        self.store.set_telemost_cookie(cookie)
        return uid

    def clear_telemost_cookie(self) -> None:
        self.store.set_telemost_cookie(None)

    def has_vk_auth(self) -> bool:
        return bool((self.store.vk_auth() or {}).get("server_token"))

    def can_auto_create_vk(self) -> bool:
        auth = self.store.vk_auth() or {}
        return bool(auth.get("server_token") and (auth.get("access_token") or auth.get("cookies")))

    def vk_auth_info(self) -> dict | None:
        auth = self.store.vk_auth()
        if not auth or not auth.get("server_token"):
            return None
        return {
            "user_id": int(auth.get("user_id") or 0),
            "user_name": str(auth.get("user_name") or ""),
            "server_group_id": int(auth.get("server_group_id") or 0),
            "server_group_title": str(auth.get("server_group_title") or ""),
            "helper_group_id": int(auth.get("helper_group_id") or 0),
            "helper_group_title": str(auth.get("helper_group_title") or ""),
            "can_auto_create": self.can_auto_create_vk(),
        }

    async def start_vk_qr(self) -> dict:
        return await self.relay.vk_client.start_qr_auth()

    async def poll_vk_qr(self, anonymous_token: str, auth_hash: str) -> dict:
        resp = await self.relay.vk_client.check_qr_auth(anonymous_token, auth_hash)
        status = int(resp.get("status", -1))
        if status == 0:
            return {"status": "waiting"}
        if status == 1:
            return {"status": "opened"}
        if status == 3:
            return {"status": "declined"}
        if status == 4:
            return {"status": "expired"}
        if status == 5:
            return {"status": "need_otp"}
        if status == 2:
            if resp.get("need_password"):
                return {"status": "need_password"}
            if resp.get("super_app_token"):
                access_token, cookies = await self.relay.vk_client.exchange_super_app_token(str(resp["super_app_token"]))
            elif resp.get("access_token"):
                access_token, cookies = str(resp["access_token"]), {}
            else:
                raise RuntimeError("VK не вернул токен после подтверждения QR.")
            auth = await self.relay.vk_client.setup_account(
                access_token,
                cookies,
                existing_auth=self.store.vk_auth(),
            )
            self.store.set_vk_auth(auth)
            await self._refresh_vk_rooms()
            return {"status": "approved", "auth": auth}
        return {"status": "waiting"}

    async def validate_vk_qr_code(self, anonymous_token: str, auth_hash: str, code: str) -> str:
        status = await self.relay.vk_client.validate_qr_code(anonymous_token, auth_hash, code)
        if status == 0:
            return "ok"
        if status == 1:
            return "incorrect"
        return "expired"

    async def set_vk_token(self, raw: str) -> dict:
        auth = await self.relay.vk_client.parse_manual_token(raw, existing_auth=self.store.vk_auth())
        self.store.set_vk_auth(auth)
        await self._refresh_vk_rooms()
        return auth

    def clear_vk_auth(self) -> None:
        self.store.set_vk_auth(None)

    async def _refresh_vk_rooms(self) -> None:
        for room in self.store.rooms():
            if room.platform == "vkcalls" and room.running and not room.deleted:
                self.store.set_room_state(room.id, "start")
                await self._reconcile_room(room.id)

    async def create_room(self, name: str, platform: str, reference: str | None) -> Room:
        name = clean_name(name)
        if platform not in PROVIDERS:
            raise ValueError("Провайдер не поддерживается.")
        if platform == "telemost" and not (reference or "").strip():
            cookie = self.store.telemost_cookie()
            if not cookie:
                raise ValueError("Сначала задайте куку Session_id для Телемоста.")
            room_ref = await self.relay.room_reference(platform, None, telemost_cookie=cookie)
        elif platform == "vkcalls" and not (reference or "").strip():
            auth = self.store.vk_auth()
            if not auth or not (auth.get("access_token") or auth.get("cookies")):
                raise ValueError("Сначала войдите в VK.")
            room_ref, updated_auth = await self.relay.create_vk_room(auth)
            if updated_auth != auth:
                self.store.set_vk_auth(updated_auth)
        else:
            room_ref = await self.relay.room_reference(platform, reference)
        slug = f"{platform}-{secrets.token_hex(16)}"
        transport = "vp8channel" if platform in ("vkcalls", "telemost") else "datachannel"
        port = self.relay.allocate_port(self.store.reserved_ports())
        room = self.store.add_room(slug, name or f"Встреча {secrets.token_hex(3)}", platform, room_ref, transport, port)
        await self._reconcile_room(room.id)
        return self.store.room(room.id)

    async def change_room_state(self, room_id: int, running: bool) -> Room:
        self.store.set_room_state(room_id, "start" if running else "stop")
        await self._reconcile_room(room_id)
        return self.store.room(room_id)

    def rename_room(self, room_id: int, name: str) -> Room:
        name = clean_name(name)
        if not name:
            raise ValueError("Введите новое имя комнаты.")
        if self.store.room(room_id).deleted:
            raise ValueError("Комната удалена.")
        return self.store.rename_room(room_id, name)

    async def delete_room(self, room_id: int) -> None:
        self.store.set_room_state(room_id, "delete")
        await self._reconcile_room(room_id)
        if self.store.room_job(room_id):
            raise RuntimeError("Комната скрыта из подписок. Удаление релея стоит в очереди на повтор.")

    async def _start_bonding(self) -> None:
        if not self.settings.bonding or self._bonding_started:
            return
        async with self._bonding_lock:
            if not self._bonding_started:
                await self.relay.start_bonding()
                self._bonding_started = True

    async def _apply_room_job(self, room: Room, action: str, ring: list[str]) -> None:
        if action == "delete":
            await self.relay.remove_room(room)
            return
        if action == "stop":
            await self.relay.stop_room(room)
            return
        await self._start_bonding()
        operation = self.relay.create_room if action == "create" else self.relay.start_room
        auth_token = (self.store.vk_auth() or {}).get("server_token") or None if room.platform == "vkcalls" else None
        try:
            if auth_token:
                await operation(room, ring, auth_token=auth_token)
            else:
                await operation(room, ring)
        except StatsPortConflict:
            room = self.store.update_port(room.id, self.relay.allocate_port(self.store.reserved_ports()))
            if auth_token:
                await operation(room, ring, auth_token=auth_token)
            else:
                await operation(room, ring)

    async def _reconcile_room(self, room_id: int) -> None:
        async with self._work, self._room_lock(room_id):
            room = self.store.room(room_id, include_deleted=True)
            job = self.store.room_job(room_id)
            pending = self.store.pending_operations(room_id)
            if pending and room.deleted:
                try:
                    await self.relay.stop_room(room)
                except RelayError:
                    pass
                self.store.settle(room_id, pending)
                pending = []
            if not job and not pending:
                return
            try:
                ring = self.store.room_secrets(room_id)
                if job:
                    action, version = job
                    await self._apply_room_job(room, action, ring)
                    if self.store.room_job(room_id) != job:
                        return
                    self.store.complete_room_job(room_id, version)
                    self.store.set_link(room_id, "connecting" if room.running else "down")
                    room = self.store.room(room_id, include_deleted=True)
                if pending:
                    await self.relay.apply_ring(room, ring)
                self.store.settle(room_id, pending)
                if pending:
                    self.store.set_link(room_id, self.store.room(room_id, include_deleted=True).last_link)
            except (OSError, RuntimeError, ValueError):
                error = "Релей не подтвердил изменение. Бот повторит операцию."
                self.store.set_link(room_id, "unknown", error)
                self.store.settle(room_id, pending, error)
                LOG.warning("Не удалось применить изменения комнаты %s", room.slug)

    async def reconcile_pending(self) -> None:
        await asyncio.gather(*(self._reconcile_room(room.id) for room in self.store.pending_rooms()))

    async def _check_room(self, room_id: int) -> Room:
        room = self.store.room(room_id, include_deleted=True)
        if room.deleted or self.store.room_job(room_id):
            return room
        try:
            state = await self.relay.unit_state(room.unit)
            if state == "active":
                stats = await self.relay.stats(room)
                if not stats.get("instance_id") or "keyring_revision" not in stats:
                    self.store.set_link(room_id, "unknown", "Требуется совместимая сборка olcRTC с keyring_revision и instance_id.")
                    return self.store.room(room_id, include_deleted=True)
                self.store.record_stats(room_id, stats)
                link = stats.get("link")
                self.store.set_link(room_id, link if link in ("up", "down", "connecting") else "unknown")
            elif state in ("failed", "missing") or (room.running and state == "inactive"):
                error = await self.relay.room_diagnostic(room)
                self.store.set_link(room_id, "down", error or "Релей не запущен.")
            elif state in ("activating", "reloading"):
                self.store.set_link(room_id, "connecting")
            else:
                self.store.set_link(room_id, "down")
        except (OSError, RuntimeError, ValueError):
            self.store.set_link(room_id, "unknown", "Статистика релея недоступна.")
        return self.store.room(room_id, include_deleted=True)

    async def check_room(self, room_id: int) -> Room:
        self.store.room(room_id)
        async with self._work, self._room_lock(room_id):
            return await self._check_room(room_id)

    async def _poll_room(self, room_id: int) -> None:
        async with self._work, self._room_lock(room_id):
            await self._check_room(room_id)

    async def maintain(self) -> None:
        async def poll():
            while True:
                loop = asyncio.get_running_loop()
                started = loop.time()
                await asyncio.gather(*(self._poll_room(room.id) for room in self.list_rooms() if room.running))
                await asyncio.sleep(max(1, self.settings.stats_interval - (loop.time() - started)))

        async def queue():
            while True:
                await self.reconcile_pending()
                await asyncio.sleep(5)

        async with asyncio.TaskGroup() as group:
            group.create_task(queue())
            group.create_task(poll())

    def room_traffic(self, room_id: int) -> Traffic:
        return self.store.traffic(room_id=room_id)

    async def status(self) -> dict[str, str]:
        rooms = self.list_rooms()
        traffic = combine_traffic(self.store.traffic(), self.store.legacy_traffic())
        summary = {
            "Комнаты": f"{sum(room.last_link == 'up' for room in rooms)} из {len(rooms)} онлайн",
            "Ожидают применения": str(len(self.store.pending_rooms())),
            "Трафик за сутки (UTC)": f"↑ {human_bytes(traffic.today_up)} ↓ {human_bytes(traffic.today_down)}",
            "Трафик за всё время": f"↑ {human_bytes(traffic.up)} ↓ {human_bytes(traffic.down)}",
        }
        unknown = {path.name for path in self.settings.unit_dir.glob("olcrtc-room-*.service")}
        known = {room.unit for room in rooms} | {room.unit for room in self.store.pending_rooms()}
        if unknown - known:
            summary["Юниты вне бота"] = str(len(unknown - known))
        if self.settings.bonding:
            states = await asyncio.gather(
                self.relay.unit_state("olcrtc-bondmux.service"), self.relay.unit_state("olcrtc-xray.service"),
                return_exceptions=True,
            )
            for name, state in zip(("BondMux", "Xray"), states):
                summary[name] = str(state) if state in ("active", "inactive", "failed", "missing") else "неизвестно"
        return summary

    def list_keys(self) -> list[AccessKey]:
        return self.store.keys()

    def get_key(self, reference: int | str) -> AccessKey:
        return self.store.key(reference)

    def key_rooms(self, key_id: int) -> list[Room]:
        return self.store.key_rooms(key_id)

    def key_pending(self, key_id: int) -> list[Room]:
        return self.store.pending_rooms(key_id)

    def key_traffic(self, key_id: int, room_id: int | None = None) -> Traffic:
        rooms = self.store.traffic(self.store.key(key_id).tag, room_id)
        return combine_traffic(rooms, self.store.legacy_traffic(key_id)) if room_id is None else rooms

    async def retry_key_connections(self, key_id: int) -> None:
        self.store.key(key_id)
        await self._apply_key_changes(key_id)

    def _select_rooms(self, room_ids: list[int]) -> set[int]:
        selected = set(room_ids)
        if not selected:
            raise ValueError("Выберите хотя бы одну комнату.")
        for room_id in selected:
            self.store.room(room_id)
        return selected

    async def _apply_key_changes(self, key_id: int) -> None:
        await asyncio.gather(*(self._reconcile_room(room.id) for room in self.key_pending(key_id)))

    async def create_key(self, name: str, room_ids: list[int]) -> AccessKey:
        name = clean_name(name)
        if not name:
            raise ValueError("Укажите имя ключа.")
        key = self.store.create_key(name, self._select_rooms(room_ids))
        await self._apply_key_changes(key.id)
        return key

    async def replace_key_rooms(self, key_id: int, room_ids: list[int]) -> AccessKey:
        self.store.replace_key_rooms(key_id, self._select_rooms(room_ids))
        await self._apply_key_changes(key_id)
        return self.store.key(key_id)

    async def revoke_key(self, key_id: int) -> list[Room]:
        self.store.revoke_key(key_id)
        await self._apply_key_changes(key_id)
        return self.key_pending(key_id)

    def key_subscription(self, key_id: int) -> bytes:
        key = self.store.key(key_id)
        if key.revoked_at is not None:
            raise ValueError("Ключ отозван.")
        if self.key_pending(key_id):
            raise ValueError("Ключ ещё применяется. Проверьте карточку ключа.")
        return render(key.name, key.secret, self.key_rooms(key_id), self._bond_uuid())

    def _bond_uuid(self) -> str | None:
        return self.settings.bond_uuid if self.settings.bonding else None

    def subscriptions_archive(self) -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for key in self.list_keys():
                if key.revoked_at is not None or self.key_pending(key.id) or not self.key_rooms(key.id):
                    continue
                safe_name = re.sub(r"[^\w.-]+", "-", key.name).strip(".-") or "key"
                archive.writestr(f"{key.id}-{safe_name}.txt", self.key_subscription(key.id))
            if not archive.namelist():
                raise ValueError("Готовых подписок пока нет.")
        return output.getvalue()

    def subscriptions_bundle(self) -> bytes:
        parts = []
        for key in self.list_keys():
            if key.revoked_at is not None or self.key_pending(key.id) or not self.key_rooms(key.id):
                continue
            parts.append(self.key_subscription(key.id))
        if not parts:
            raise ValueError("Готовых подписок пока нет.")
        return b"\n".join(parts)


def combine_traffic(first: Traffic, second: Traffic) -> Traffic:
    return Traffic(first.up + second.up, first.down + second.down,
                   first.today_up + second.today_up, first.today_down + second.today_down)


def human_bytes(count: int) -> str:
    value = float(count)
    for unit in ("Б", "КиБ", "МиБ", "ГиБ", "ТиБ"):
        if value < 1024 or unit == "ТиБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return str(count)

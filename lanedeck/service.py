import asyncio
import io
import logging
import re
import secrets
import time
import weakref
import zipfile
from pathlib import Path

from .direct import PROTOCOLS, DirectManager, connection_uri, normalize_host
from .models import AccessKey, Room, Settings, Traffic
from .relay import RelayError, StatsPortConflict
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
    def __init__(self, settings: Settings, store: Store, relay, *, direct=None, notify=None):
        self.settings = settings
        self.store = store
        self.relay = relay
        self._room_locks = weakref.WeakValueDictionary()
        self._work = asyncio.Semaphore(settings.poll_concurrency)
        self._bonding_lock = asyncio.Lock()
        self._bonding_started = False
        self.direct = direct if direct is not None else DirectManager(settings, before_restart=self._direct_stats)
        self.notify = notify
        self._direct_lock = asyncio.Lock()
        self._direct_started = False
        self._direct_retry: dict[str, float] = {}
        self._certificate_warning = ""

    async def suggest_public_host(self) -> str:
        return await self.direct.suggest_host()

    def configure_direct(self, host: str, *, acme_accepted: bool = False) -> None:
        host = normalize_host(host)
        previous = self.store.setting("public_host")
        self.store.set_setting("public_host", host)
        if acme_accepted:
            self.store.set_setting("acme_accepted", "yes")
        if previous != host:
            for entry in self.store.direct_states():
                self.store.retry_direct(entry["protocol"])
        self._direct_retry.clear()

    def direct_settings(self) -> dict:
        return {"host": self.store.setting("public_host"), "acme_accepted": self.store.setting("acme_accepted") == "yes"}

    def key_protocols(self, key_id: int) -> list[str]:
        return [item.protocol for item in self.store.direct_access(key_id)]

    def key_direct_pending(self, key_id: int) -> list[dict]:
        return self.store.direct_pending(key_id)

    def key_ready(self, key_id: int) -> bool:
        return not self.key_pending(key_id) and not self.key_direct_pending(key_id)

    async def retry_connections(self, protocols: list[str] | None = None) -> None:
        for entry in self.store.direct_states():
            if protocols is not None and entry["protocol"] not in protocols:
                continue
            self.store.retry_direct(entry["protocol"])
            self._direct_retry.pop(entry["protocol"], None)

    async def retry_key_connections(self, key_id: int) -> None:
        self.store.key(key_id)
        await self.retry_connections(protocols=[job["protocol"] for job in self.key_direct_pending(key_id)])
        await self._apply_key_changes(key_id)

    async def _direct_stats(self, protocol: str) -> None:
        try:
            instance, counters = await self.direct.stats(protocol)
            self.store.record_direct_stats(protocol, instance, counters)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            LOG.warning("Статистика %s временно недоступна", protocol)
        if protocol == "hysteria2":
            try:
                meta = self.direct.metadata(protocol)
                expiry = meta.get("certificate_expiry", 0)
                error_path = self.settings.direct_dir / "certificate.error"
                warning = error_path.read_text() if error_path.is_file() else ""
                if expiry and expiry < time.time() + 24 * 3600:
                    warning = warning or "Сертификат Hysteria2 истекает менее чем через сутки. Проверьте продление и 80/TCP."
                if warning and warning != self._certificate_warning and self.notify:
                    await self.notify("⚠️ " + warning)
                self._certificate_warning = warning
            except (OSError, RuntimeError, ValueError):
                pass

    async def _reconcile_direct(self) -> None:
        async with self._direct_lock:
            completed = []
            if not self._direct_started:
                self._direct_started = True
                for entry in self.store.direct_states():
                    if entry["revision"] == entry["applied"] and self.store.protocol_users(entry["protocol"]):
                        self.store.retry_direct(entry["protocol"])
            for job in self.store.direct_jobs():
                protocol = job["protocol"]
                if self._direct_retry.get(protocol, 0) > time.monotonic():
                    continue
                try:
                    settings = self.direct_settings()
                    users = self.store.protocol_users(protocol)
                    await self.direct.apply(protocol, users, settings["host"], settings["acme_accepted"])
                except (OSError, RuntimeError, ValueError) as exc:
                    error = str(exc) if isinstance(exc, RuntimeError) else "Не удалось подготовить подключение. Проверьте настройки сервера."
                    self.store.settle_direct(protocol, job["revision"], error)
                    self._direct_retry[protocol] = time.monotonic() + 60
                    if self.notify and error != job["last_error"]:
                        await self.notify(f"⚠️ {PROTOCOLS[protocol]}: {error}")
                    continue
                self.store.settle_direct(protocol, job["revision"])
                self._direct_retry.pop(protocol, None)
                if not any(item["protocol"] == protocol for item in self.store.direct_jobs()):
                    completed.append(PROTOCOLS[protocol])
            if self.notify and completed:
                await self.notify("✅ Подключения обновлены: " + ", ".join(completed) + ".\nОткройте ключ, чтобы получить файл подключения.")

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

    async def create_room(self, name: str, platform: str, reference: str | None) -> Room:
        name = clean_name(name)
        if platform not in PROVIDERS:
            raise ValueError("Провайдер не поддерживается.")
        room_ref = await self.relay.room_reference(platform, reference)
        slug = f"{platform}-{secrets.token_hex(16)}"
        transport = "vp8channel" if platform == "vkcalls" else "datachannel"
        port = self.relay.allocate_port(self.store.reserved_ports())
        room = self.store.add_room(slug, name or f"Встреча {secrets.token_hex(3)}", platform, room_ref, transport, port)
        await self._reconcile_room(room.id)
        return self.store.room(room.id)

    async def change_room_state(self, room_id: int, running: bool) -> Room:
        self.store.set_room_state(room_id, "start" if running else "stop")
        await self._reconcile_room(room_id)
        return self.store.room(room_id)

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
        try:
            await operation(room, ring)
        except StatsPortConflict:
            room = self.store.update_port(room.id, self.relay.allocate_port(self.store.reserved_ports()))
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
        await self._reconcile_direct()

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
                async with self._direct_lock:
                    for entry in self.store.direct_states():
                        if self.store.protocol_users(entry["protocol"]):
                            await self._direct_stats(entry["protocol"])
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
        traffic = combine_traffic(self.store.traffic(), self.store.direct_traffic())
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
        for entry in self.store.direct_states():
            protocol = entry["protocol"]
            if entry["last_error"]:
                value = "⚠️ " + entry["last_error"]
            elif entry["revision"] != entry["applied"]:
                value = "⏳ Подготовка / применение"
            else:
                try:
                    state = await self.direct.state(protocol)
                    value = {"active": "🟢 Работает", "inactive": "⚪ Остановлен", "failed": "🔴 Ошибка",
                             "activating": "⏳ Запускается", "missing": "⚪ Не установлен"}[state]
                except (OSError, RuntimeError, ValueError, KeyError):
                    value = "Состояние недоступно"
            try:
                meta = self.direct.metadata(protocol)
                value += f" · {meta['host']}:{meta['port']}"
                if protocol == "hysteria2" and meta.get("certificate_expiry"):
                    hours = max(0, int((meta["certificate_expiry"] - time.time()) / 3600))
                    value += f" · сертификат: {hours} ч"
                    error_path = self.settings.direct_dir / "certificate.error"
                    if error_path.is_file():
                        value += " · ⚠️ ошибка продления"
            except (OSError, RuntimeError, ValueError):
                pass
            summary[PROTOCOLS[protocol]] = value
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
        return combine_traffic(rooms, self.store.direct_traffic(key_id)) if room_id is None else rooms

    def _select_rooms(self, room_ids: list[int], *, allow_empty: bool = False) -> set[int]:
        selected = set(room_ids)
        if not selected and not allow_empty:
            raise ValueError("Выберите хотя бы одну комнату.")
        for room_id in selected:
            self.store.room(room_id)
        return selected

    async def _apply_key_changes(self, key_id: int) -> None:
        await asyncio.gather(*(self._reconcile_room(room.id) for room in self.key_pending(key_id)))

    async def create_key(self, name: str, room_ids: list[int], protocols: list[str] | None = None) -> AccessKey:
        name = clean_name(name)
        if not name:
            raise ValueError("Укажите имя ключа.")
        direct = set(protocols or [])
        self._validate_direct(direct)
        key = self.store.create_key(name, self._select_rooms(room_ids, allow_empty=bool(direct)), protocols=direct)
        await self._apply_key_changes(key.id)
        return key

    async def replace_key_rooms(self, key_id: int, room_ids: list[int]) -> AccessKey:
        self.store.replace_key_rooms(key_id, self._select_rooms(room_ids, allow_empty=bool(self.key_protocols(key_id))))
        await self._apply_key_changes(key_id)
        return self.store.key(key_id)

    def _validate_direct(self, protocols: set[str]) -> None:
        self.store._validate_protocols(protocols)
        if protocols and not self.direct_settings()["host"]:
            raise ValueError("Сначала укажите публичный адрес в разделе «Сервер».")
        if "hysteria2" in protocols and not self.direct_settings()["acme_accepted"]:
            raise ValueError("Подтвердите выпуск сертификата Hysteria2 в разделе «Сервер».")

    async def replace_key_access(self, key_id: int, room_ids: list[int], protocols: list[str]) -> AccessKey:
        direct = set(protocols)
        self._validate_direct(direct)
        rooms = self._select_rooms(room_ids, allow_empty=bool(direct))
        self.store.replace_key_access(key_id, rooms, direct)
        self._direct_retry.clear()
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
        if not self.key_ready(key_id):
            raise ValueError("Ключ ещё применяется. Проверьте карточку ключа.")
        links = [connection_uri(item, self.direct.metadata(item.protocol), key.name)
                 for item in self.store.direct_access(key_id)]
        return render(key.name, key.secret, self.key_rooms(key_id), self._bond_uuid(), direct_links=links)

    def _bond_uuid(self) -> str | None:
        return self.settings.bond_uuid if self.settings.bonding else None

    def subscriptions_archive(self) -> bytes:
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for key in self.list_keys():
                if (key.revoked_at is not None or not self.key_ready(key.id)
                        or not (self.key_rooms(key.id) or self.key_protocols(key.id))):
                    continue
                safe_name = re.sub(r"[^\w.-]+", "-", key.name).strip(".-") or "key"
                archive.writestr(f"{key.id}-{safe_name}.txt", self.key_subscription(key.id))
            if not archive.namelist():
                raise ValueError("Готовых подписок пока нет.")
        return output.getvalue()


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

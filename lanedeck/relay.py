import asyncio
import errno
import grp
import json
import os
import re
import secrets
import socket
import tempfile
from contextlib import closing, suppress
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import urlsplit

from .models import Room, Settings, key_tag


LOOPBACK = "127.0.0.1"
DNS = "1.1.1.1:53"
HTTP_TIMEOUT = 3
SECRET = re.compile(r"[A-Fa-f0-9]{64}")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]*")
VK_PATH = re.compile(r"/call/join/([A-Za-z0-9_-]+)/?")
JAZZ_ROOM = re.compile(r"[a-z0-9]{4,16}:[a-z0-9]{4,16}")
OFFLINE_STATES = {"inactive", "failed", "missing"}
RUNNING_STATES = {"active", "reloading"}


class RelayError(RuntimeError):
    pass


class StatsPortConflict(RelayError):
    pass


def _normalize_ring(ring: list[str]) -> list[str]:
    if not ring or any(not isinstance(key, str) or not SECRET.fullmatch(key) for key in ring):
        raise RelayError("Кольцо должно содержать хотя бы один действительный ключ.")
    return list(dict.fromkeys(key.lower() for key in ring))


def keyring_revision(secrets: list[str]) -> str:
    ids = sorted({key_tag(secret) for secret in _normalize_ring(secrets)})
    return sha256("\n".join(ids).encode("ascii")).hexdigest()


def _json_yaml(config: dict) -> str:
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"


def _atomic_write(path: Path, content: str, mode: int, group: int | None = None) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            if group is not None:
                os.fchown(handle.fileno(), os.geteuid(), group)
            os.fchmod(handle.fileno(), mode)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        with suppress(FileNotFoundError):
            os.unlink(temporary)


def _unit_argument(path: Path) -> str:
    return json.dumps(str(path).replace("%", "%%").replace("$", "$$"), ensure_ascii=False)


def _http_get(connection: HTTPConnection, route: str, *, read_body: bool = False) -> tuple[int, bytes]:
    with closing(connection):
        connection.request("GET", route)
        with connection.getresponse() as response:
            return response.status, response.read() if read_body and response.status == 200 else b""


async def _run_command(*args: str, timeout: float) -> tuple[int, str]:
    try:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        raise RelayError("Не удалось запустить системную команду.") from None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        with suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise RelayError("Системная команда не ответила вовремя.") from None
    return process.returncode, stdout.decode("utf-8", errors="replace")


class RelayManager:
    def __init__(
        self,
        settings: Settings,
        *,
        systemctl: str = "systemctl",
        journalctl: str = "journalctl",
        relay_gid: int | None = None,
        reload_timeout: float = 15,
        reload_poll_interval: float = 0.25,
    ):
        self.settings = settings
        self.systemctl = systemctl
        self.journalctl = journalctl
        self.relay_gid = relay_gid
        self.reload_timeout = reload_timeout
        self.reload_poll_interval = reload_poll_interval

    def allocate_port(self, reserved: set[int]) -> int:
        unavailable = reserved | ({10000, 10002} if self.settings.bonding else set())
        try:
            for _ in range(32):
                with socket.socket() as listener:
                    listener.bind((LOOPBACK, 0))
                    port = listener.getsockname()[1]
                if port not in unavailable:
                    return port
        except OSError:
            raise RelayError("ОС не смогла выделить порт для /stats.") from None
        raise RelayError("Не удалось выделить свободный порт для /stats.")

    @staticmethod
    def _check_port(port: int) -> None:
        try:
            with socket.socket() as listener:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((LOOPBACK, port))
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise StatsPortConflict("Порт /stats занят.") from None
            raise RelayError("Не удалось проверить порт /stats.") from None

    async def room_reference(self, platform: str, reference: str | None) -> str:
        if platform == "vkcalls":
            raw = (reference or "").strip()
            try:
                parsed = urlsplit(raw)
            except ValueError:
                raise ValueError("Укажите ссылку VK Calls вида https://vk.ru/call/join/…") from None
            match = VK_PATH.fullmatch(parsed.path)
            if (
                parsed.scheme == "https" and parsed.netloc in {"vk.ru", "vk.com"}
                and "?" not in raw and "#" not in raw and not any(char.isspace() for char in raw)
                and match
            ):
                return f"https://{parsed.netloc}/call/join/{match[1]}"
            raise ValueError("Укажите ссылку VK Calls вида https://vk.ru/call/join/…")
        if platform == "jitsi":
            return await self._jitsi_reference(reference)
        if platform == "salutejazz":
            return await self._generate_salutejazz()
        raise ValueError("Неизвестная платформа.")

    async def _jitsi_reference(self, reference: str | None) -> str:
        configured = tuple(base.strip().rstrip("/") for base in self.settings.jitsi)
        base = reference.strip().rstrip("/") if reference else next(iter(configured), "")
        if base not in configured:
            raise ValueError("Выберите Jitsi-инстанс из конфигурации.")
        try:
            parsed = urlsplit(base)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise ValueError("Проверьте HTTPS-адрес Jitsi в конфигурации.") from None
        if not host or (
            parsed.scheme != "https" or parsed.path or parsed.username is not None
            or "?" in base or "#" in base or any(char.isspace() for char in base)
        ):
            raise ValueError("Проверьте HTTPS-адрес Jitsi в конфигурации.")
        try:
            connection = HTTPSConnection(host, port, timeout=HTTP_TIMEOUT)
            status, _ = await asyncio.wait_for(
                asyncio.to_thread(_http_get, connection, "/"), HTTP_TIMEOUT,
            )
        except (OSError, HTTPException, ValueError):
            raise RelayError("Jitsi-инстанс не ответил на HTTPS-запрос.") from None
        if not 200 <= status < 300:
            raise RelayError(f"Jitsi-инстанс ответил HTTP {status}.")
        return f"{base}/meeting-{secrets.token_hex(8)}"

    async def _generate_salutejazz(self) -> str:
        config = {
            "mode": "gen", "auth": {"provider": "salutejazz"},
            "gen": {"amount": 1}, "net": {"dns": DNS},
        }
        try:
            with tempfile.TemporaryDirectory(prefix="lanedeck-gen-") as directory:
                path = Path(directory) / "gen.yaml"
                _atomic_write(path, _json_yaml(config), 0o600)
                for attempt in range(5):
                    try:
                        code, output = await _run_command(str(self.settings.olcrtc_bin), str(path), timeout=40)
                    except RelayError:
                        code, output = 1, ""
                    rooms = [line for line in output.splitlines() if JAZZ_ROOM.fullmatch(line)]
                    if code == 0 and len(rooms) == 1:
                        return rooms[0]
                    if attempt < 4:
                        await asyncio.sleep(2)
        except OSError:
            raise RelayError("Не удалось подготовить конфигурацию SaluteJazz.") from None
        raise RelayError("olcRTC не вернул действительную комнату SaluteJazz после пяти попыток.")

    def _paths(self, room: Room) -> tuple[Path, Path, Path]:
        if not SLUG.fullmatch(room.slug):
            raise RelayError("Недействительный идентификатор комнаты.")
        return (
            self.settings.rooms_dir / f"{room.slug}.yaml",
            self.settings.rooms_dir / f"{room.slug}.keys",
            self.settings.unit_dir / room.unit,
        )

    def _group(self) -> int:
        if self.relay_gid is not None:
            return self.relay_gid
        try:
            return grp.getgrnam("olcrtc").gr_gid
        except KeyError:
            raise RelayError("Системная группа olcrtc отсутствует.") from None

    def _config(self, room: Room, keys_path: Path) -> str:
        config = {
            "mode": "srv", "auth": {"provider": room.platform}, "room": {"id": room.room_ref},
            "crypto": {"keys_file": str(keys_path)}, "net": {"transport": room.transport, "dns": DNS},
            "stats": {"listen": f"{LOOPBACK}:{room.stats_port}"},
        }
        if self.settings.bonding:
            config["egress"] = {"allow": f"{LOOPBACK}:10000"}
        return _json_yaml(config)

    def _unit(self, room: Room, config_path: Path) -> str:
        restart_seconds = 300 if room.platform == "vkcalls" else 30
        return (
            "[Unit]\n"
            f"Description=olcRTC room {room.slug}\n"
            "Wants=network-online.target\n"
            "After=network-online.target\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            "User=olcrtc\n"
            "Group=olcrtc\n"
            "Environment=GOGC=200 GOMAXPROCS=1\n"
            f"ExecStart={_unit_argument(self.settings.olcrtc_bin)} {_unit_argument(config_path)}\n"
            "Restart=always\n"
            f"RestartSec={restart_seconds}s\n"
            "NoNewPrivileges=true\n"
            "PrivateTmp=true\n"
            "ProtectHome=true\n"
            "ProtectSystem=strict\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )

    async def _systemctl(self, *args: str) -> None:
        code, _ = await _run_command(self.systemctl, *args, timeout=30)
        if code:
            raise RelayError(f"systemctl {args[0]} завершился с кодом {code}.")

    async def create_room(self, room: Room, secrets: list[str]) -> None:
        ring = _normalize_ring(secrets)
        config_path, keys_path, unit_path = self._paths(room)
        config = self._config(room, keys_path)
        state = await self.unit_state(room.unit)
        try:
            old_config = config_path.read_text() if config_path.exists() else None
        except OSError:
            raise RelayError("Не удалось прочитать конфигурацию комнаты.") from None
        if state not in OFFLINE_STATES and old_config != config:
            await self._systemctl("stop", room.unit)
            state = "inactive"
        if state in OFFLINE_STATES:
            self._check_port(room.stats_port)
        group = self._group()
        try:
            _atomic_write(keys_path, "\n".join(ring) + "\n", 0o640, group)
            _atomic_write(config_path, config, 0o640, group)
            _atomic_write(unit_path, self._unit(room, config_path), 0o644)
        except OSError:
            raise RelayError("Не удалось сохранить конфигурацию комнаты.") from None
        await self._systemctl("daemon-reload")
        await self._systemctl("enable", "--now", room.unit)
        if state in RUNNING_STATES:
            await self._signal_reload(room)

    async def start_room(self, room: Room, secrets: list[str]) -> None:
        await self.create_room(room, secrets)

    async def stop_room(self, room: Room) -> None:
        _, _, unit_path = self._paths(room)
        if unit_path.exists():
            await self._systemctl("disable", "--now", room.unit)
        elif await self.unit_state(room.unit) not in OFFLINE_STATES:
            await self._systemctl("stop", room.unit)

    async def remove_room(self, room: Room) -> None:
        paths = self._paths(room)
        await self.stop_room(room)
        try:
            for path in paths:
                path.unlink(missing_ok=True)
        except OSError:
            raise RelayError("Не удалось удалить файлы комнаты.") from None
        await self._systemctl("daemon-reload")

    async def _signal_reload(self, room: Room) -> None:
        await self._systemctl("kill", "--kill-who=main", "--signal=HUP", room.unit)

    async def apply_ring(self, room: Room, secrets: list[str]) -> None:
        ring = _normalize_ring(secrets)
        expected = keyring_revision(ring)
        _, keys_path, _ = self._paths(room)
        try:
            _atomic_write(keys_path, "\n".join(ring) + "\n", 0o640, self._group())
        except OSError:
            raise RelayError("Не удалось сохранить кольцо комнаты.") from None
        if not room.running:
            await self.stop_room(room)
            return

        state = await self.unit_state(room.unit)
        signaled = False
        signal_error = ""
        try:
            async with asyncio.timeout(self.reload_timeout):
                while True:
                    if not signaled and state in RUNNING_STATES:
                        try:
                            await self._signal_reload(room)
                        except RelayError as error:
                            signal_error = str(error)
                        else:
                            signaled = True
                    if state not in OFFLINE_STATES:
                        try:
                            snapshot = await self.stats(room)
                        except RelayError:
                            pass
                        else:
                            if (
                                signaled
                                and snapshot.get("keyring_revision") == expected
                                and isinstance(snapshot.get("instance_id"), str)
                                and snapshot["instance_id"]
                                and await self.unit_state(room.unit) in RUNNING_STATES
                            ):
                                return
                    await asyncio.sleep(self.reload_poll_interval)
                    if not signaled:
                        state = await self.unit_state(room.unit)
        except TimeoutError:
            detail = f" {signal_error}" if signal_error else ""
            raise RelayError(f"Релей не подтвердил ревизию кольца.{detail}") from None

    async def stats(self, room: Room) -> dict:
        try:
            connection = HTTPConnection(LOOPBACK, room.stats_port, timeout=HTTP_TIMEOUT)
            status, body = await asyncio.wait_for(
                asyncio.to_thread(_http_get, connection, "/stats", read_body=True), HTTP_TIMEOUT,
            )
            if status != 200:
                raise RelayError(f"/stats ответил HTTP {status}.")
            snapshot = json.loads(body)
        except (OSError, HTTPException, ValueError):
            raise RelayError("Не удалось прочитать /stats релея.") from None
        if not isinstance(snapshot, dict):
            raise RelayError("/stats вернул некорректные данные.")
        return snapshot

    async def unit_state(self, unit: str) -> str:
        code, output = await _run_command(self.systemctl, "is-active", unit, timeout=10)
        state = output.strip()
        if code == 4:
            return "missing"
        if state in {"active", "inactive", "failed", "activating", "deactivating", "reloading", "maintenance"}:
            return state
        raise RelayError(f"Не удалось определить состояние юнита (код {code}).")

    async def start_bonding(self) -> None:
        if self.settings.bonding:
            await self._systemctl("enable", "--now", "olcrtc-xray.service", "olcrtc-bondmux.service")

    async def room_diagnostic(self, room: Room) -> str:
        try:
            self._paths(room)
            code, journal = await _run_command(
                self.journalctl, "--unit", room.unit, "--since=-2min", "--lines=40",
                "--no-pager", "--output=cat", timeout=5,
            )
        except RelayError:
            return ""
        if code:
            return ""
        log = journal.lower()
        if any(
            f"stats: server on {LOOPBACK}:{room.stats_port} stopped:" in line
            and "address already in use" in line for line in log.splitlines()
        ):
            return "Порт /stats занят."
        if room.platform == "vkcalls" and re.search(r"\b(http|status|error)[ =:]+401\b", log):
            return "VK отклонил гостевой вход (HTTP 401)."
        if room.platform == "jitsi" and (
            re.search(r"\b(http|status)[ =:]+(401|403)\b", log)
            or any(reason in log for reason in ("not-authorized", "registration-required", "login required"))
        ):
            return "Jitsi отклонил анонимный вход в комнату."
        return ""

"""Personal public connections, isolated from the room/BondMux services."""

import asyncio
import fcntl
import ipaddress
import json
import os
import re
import signal
import sys
import time
from contextlib import asynccontextmanager, suppress
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote, urlencode

from .models import DirectAccess, Settings
from .relay import RelayError, _atomic_write, _unit_argument

PROTOCOLS = {"vless": "VLESS", "hysteria2": "Hysteria2"}
XRAY_VERSION = "26.11.9"


def normalize_host(value: str) -> str:
    host = value.strip().strip("[]")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not host or len(host) > 253:
            raise ValueError("Укажите публичный IP или доменное имя сервера.") from None
        try:
            host = host.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            raise ValueError("Проверьте доменное имя сервера.") from None
        if ("." not in host or host.endswith((".localhost", ".local", ".invalid"))
                or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))):
            raise ValueError("Укажите публичный IP или доменное имя без https:// и порта.")
        return host
    if not address.is_global:
        raise ValueError("Нужен публичный IP сервера, не локальный адрес.")
    return str(address)


def connection_uri(access: DirectAccess, meta: dict, name: str) -> str:
    host = meta["host"]
    authority = f"[{host}]" if ":" in host else host
    if access.protocol == "vless":
        params = {"encryption": "none", "security": "reality", "type": "tcp", "flow": "xtls-rprx-vision",
                  "sni": meta["target"], "fp": "chrome", "pbk": meta["public_key"], "sid": meta["short_id"]}
    else:
        params = {"sni": host, "alpn": "h3"}
    return (f"{access.protocol}://{quote(access.credential, safe='')}@{authority}:{meta['port']}?"
            f"{urlencode(params)}#{quote(name + ' — ' + PROTOCOLS[access.protocol], safe='')}")


def server_config(protocol: str, users: list[DirectAccess], meta: dict) -> dict:
    if not users or protocol not in PROTOCOLS or any(user.protocol != protocol for user in users):
        raise ValueError("Для публичного входа нужен хотя бы один персональный доступ.")
    if protocol == "vless":
        settings = {"clients": [{"id": user.credential, "email": user.email, "flow": "xtls-rprx-vision", "level": 0}
                                for user in users], "decryption": "none"}
        stream = {"network": "raw", "security": "reality", "realitySettings": {
            "target": f"{meta['target']}:443", "serverNames": [meta["target"]],
            "privateKey": meta["private_key"], "shortIds": [meta["short_id"]]}}
    else:
        settings = {"version": 2, "users": [{"auth": user.credential, "email": user.email, "level": 0} for user in users]}
        stream = {"network": "hysteria", "security": "tls", "hysteriaSettings": {"version": 2},
                  "tlsSettings": {"alpn": ["h3"], "certificates": [{"certificateFile": meta["certificate"],
                                                                          "keyFile": meta["certificate_key"]}]}}
        if "certificate_data" in meta:
            stream["tlsSettings"]["certificates"] = [{"certificate": meta["certificate_data"],
                                                        "key": meta["certificate_key_data"]}]
    return {"log": {"loglevel": "warning"},
            "api": {"tag": "api", "listen": f"127.0.0.1:{meta['api_port']}", "services": ["StatsService"]},
            "stats": {}, "policy": {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}},
            "inbounds": [{"tag": "public", "listen": meta.get("listen", "0.0.0.0"), "port": meta["port"],
                          "protocol": "vless" if protocol == "vless" else "hysteria", "settings": settings,
                          "streamSettings": stream}],
            "outbounds": [{"protocol": "freedom", "tag": "direct"}]}


def parse_counters(output: str) -> dict[int, tuple[int, int]]:
    counters: dict[int, list[int]] = {}
    for stat in json.loads(output).get("stat", []):
        match = re.fullmatch(r"user>>>key-(\d+)@lanedeck\.invalid>>>traffic>>>(uplink|downlink)", stat.get("name", ""))
        if match:
            pair = counters.setdefault(int(match[1]), [0, 0])
            pair[0 if match[2] == "uplink" else 1] = int(stat.get("value", 0))
    return {key: tuple(pair) for key, pair in counters.items()}


async def command(*args: str, timeout: float = 30) -> tuple[int, str]:
    """Bound the entire helper process group, including pip/certbot children."""
    try:
        process = await asyncio.create_subprocess_exec(*map(str, args), stdout=asyncio.subprocess.PIPE,
                                                      stderr=asyncio.subprocess.STDOUT, start_new_session=True)
    except OSError:
        raise RelayError("Не удалось запустить подготовку прямых подключений.") from None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RelayError("Подготовка прямого подключения не ответила вовремя.") from None
    return process.returncode, output.decode("utf-8", errors="replace")


class DirectManager:
    def __init__(self, settings: Settings, *, lock_path: Path = Path("/run/lanedeck/install.lock"), before_restart=None):
        self.settings = settings
        self.lock_path = lock_path
        self.before_restart = before_restart

    @asynccontextmanager
    async def lease(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.lock_path.open("w") as lock:
            deadline = asyncio.get_running_loop().time() + 30
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise RelayError("Другая операция сервера ещё не завершилась; изменение будет повторено.") from None
                    await asyncio.sleep(0.25)
            yield

    async def state(self, protocol: str) -> str:
        _, output = await command("systemctl", "is-active", self.unit(protocol))
        state = output.strip()
        return state if state in ("active", "inactive", "failed", "activating") else "missing"

    async def suggest_host(self) -> str:
        try:
            code, value = await command("ip", "-j", "address", "show", "scope", "global", timeout=5)
            if code:
                return ""
            candidates = []
            for interface in json.loads(value):
                for entry in interface.get("addr_info", []):
                    try:
                        host = normalize_host(entry.get("local", ""))
                    except ValueError:
                        continue
                    if ":" not in host:
                        candidates.append(host)
            unique = list(dict.fromkeys(candidates))
            return unique[0] if len(unique) == 1 else ""
        except (OSError, RuntimeError, ValueError, TypeError):
            return ""

    @staticmethod
    def unit(protocol: str) -> str:
        if protocol not in PROTOCOLS:
            raise ValueError("Неизвестный протокол.")
        return f"lanedeck-{protocol}.service"

    def metadata(self, protocol: str) -> dict:
        self.unit(protocol)
        try:
            value = json.loads((self.settings.direct_dir / f"{protocol}.meta.json").read_text())
            if not isinstance(value, dict) or not isinstance(value.get("host"), str) or type(value.get("port")) is not int:
                raise ValueError("Invalid metadata")
            return value
        except (OSError, ValueError):
            raise RelayError("Подключение ещё не подготовлено.") from None

    def prepared(self, protocol: str, host: str, port: int) -> bool:
        try:
            meta = self.metadata(protocol)
            if (meta.get("host") != host or meta.get("requested_port") != port
                    or meta.get("engine_version") != XRAY_VERSION or not self.settings.direct_bin.is_file()):
                return False
            if protocol == "vless":
                return bool(meta.get("private_key") and meta.get("target") == self.settings.reality_target)
            return bool(Path(meta["certificate"]).is_file() and Path(meta["certificate_key"]).is_file()
                        and (self.settings.unit_dir / "lanedeck-cert-renew.timer").is_file())
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            return False

    async def apply(self, protocol: str, users: list[DirectAccess], host: str, acme_accepted: bool) -> None:
        unit = self.unit(protocol)
        if not users:
            async with self.lease():
                if self.before_restart:
                    await self.before_restart(protocol)
                await command("systemctl", "stop", unit)
                state, _ = await command("systemctl", "is-active", unit)
                if state not in (3, 4):
                    raise RelayError("Не удалось остановить публичную службу при отзыве доступа.")
                source = self.settings.direct_dir / f"{protocol}.json"
                if source.exists():
                    # A later manual restart must not resurrect the final revoked user.
                    _atomic_write(source, json.dumps({"inbounds": [], "outbounds": [{"protocol": "blackhole"}]}), 0o600)
                await command("systemctl", "disable", unit)
                if protocol == "hysteria2":
                    await command("systemctl", "disable", "--now", "lanedeck-cert-renew.timer")
            return
        host = normalize_host(host)
        if protocol == "hysteria2" and not acme_accepted:
            raise RelayError("Подтвердите выпуск сертификата Hysteria2 в настройках сервера.")
        self.settings.direct_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        request = self.settings.direct_dir / f"{protocol}.request.json"
        info = {"protocol": protocol, "host": host,
                "port": self.settings.vless_port if protocol == "vless" else self.settings.hysteria2_port,
                "target": self.settings.reality_target, "direct_dir": str(self.settings.direct_dir),
                "binary": str(self.settings.direct_bin), "venv": str(self.settings.direct_venv),
                "acme_state": str(self.settings.direct_state), "unit_dir": str(self.settings.unit_dir),
                "python": sys.executable, "acme_accepted": acme_accepted}
        info["db_path"] = str(self.settings.db_path)
        _atomic_write(request, json.dumps(info), 0o600)
        if not self.prepared(protocol, host, info["port"]):
            result, output = await command(sys.executable, "-m", "lanedeck.provision", "--request", str(request), timeout=1200)
            if result:
                # Only explicitly public helper errors are shown; other output may contain secrets.
                safe = next((line[10:] for line in output.splitlines() if line.startswith("LaneDeck: ")), "")
                raise RelayError(safe or "Не удалось подготовить движок или сертификат. Повторите проверку в карточке.")
        async with self.lease():
            await self._start_prepared(protocol, users, unit)
        if protocol == "hysteria2" and self.metadata(protocol).get("certificate_expiry", 0) <= time.time():
            # Apply removals first even with an expired cert; CA availability must not keep revoked users online.
            await command("systemctl", "start", "--no-block", "lanedeck-cert-renew.service")
            raise RelayError("Список пользователей обновлён. Сертификат Hysteria2 истёк; запущена попытка продления.")

    async def _start_prepared(self, protocol: str, users: list[DirectAccess], unit: str) -> None:
        meta = self.metadata(protocol)
        self.settings.direct_bin.parent.chmod(0o755)
        if protocol == "hysteria2":
            meta["certificate_data"] = Path(meta["certificate"]).read_text().splitlines()
            meta["certificate_key_data"] = Path(meta["certificate_key"]).read_text().splitlines()
        source = self.settings.direct_dir / f"{protocol}.json"
        candidate = source.with_suffix(".pending.json")
        _atomic_write(candidate, json.dumps(server_config(protocol, users, meta)), 0o600)
        result, _ = await command(str(self.settings.direct_bin), "run", "-test", "-config", str(candidate))
        if result:
            raise RelayError("Xray отклонил конфигурацию публичного подключения.")
        os.replace(candidate, source)
        credentials = [f"LoadCredential=config.json:{source}"]
        service = ("[Unit]\nDescription=LaneDeck " + PROTOCOLS[protocol] + "\nAfter=network-online.target\n"
                   "Wants=network-online.target\n[Service]\nType=exec\nUser=olcrtc\nGroup=olcrtc\n"
                   + "\n".join(credentials) + "\n"
                   f"ExecStart={_unit_argument(self.settings.direct_bin)} run -config %d/config.json\n"
                   "Restart=on-failure\nRestartSec=5s\nTimeoutStopSec=15s\nNoNewPrivileges=yes\n"
                   "PrivateTmp=yes\nProtectHome=yes\nProtectSystem=strict\n"
                   "AmbientCapabilities=CAP_NET_BIND_SERVICE\nCapabilityBoundingSet=CAP_NET_BIND_SERVICE\n"
                   "UMask=0077\n[Install]\nWantedBy=multi-user.target\n")
        _atomic_write(self.settings.unit_dir / unit, service, 0o644)
        if self.before_restart:
            await self.before_restart(protocol)
        for args in (("daemon-reload",), ("enable", unit), ("restart", unit), ("is-active", "--quiet", unit)):
            result, _ = await command("systemctl", *args)
            if result:
                details = [f"systemctl {args[0]}"]
                with suppress(RelayError):
                    code, status = await command("systemctl", "show", unit,
                                                 "--property=Result", "--property=ExecMainStatus")
                    if code == 0:
                        details.extend(line for line in status.splitlines()
                                       if re.fullmatch(r"(?:Result=[a-z-]{1,32}|ExecMainStatus=\d{1,3})", line))
                raise RelayError(f"Служба {PROTOCOLS[protocol]} не запущена ({'; '.join(details)}). "
                                 f"Изменение осталось в очереди. Журнал: journalctl -u {unit} -n 50 --no-pager")
        if protocol == "hysteria2":
            result, _ = await command("systemctl", "enable", "--now", "lanedeck-cert-renew.timer")
            if result:
                raise RelayError("Пользователи Hysteria2 обновлены, но таймер сертификата не включён. Требуется повтор.")
            meta.pop("certificate_data", None)
            meta.pop("certificate_key_data", None)
            meta["applied_certificate_sha256"] = sha256(Path(meta["certificate"]).read_bytes()).hexdigest()
            _atomic_write(self.settings.direct_dir / f"{protocol}.meta.json", json.dumps(meta), 0o600)

    async def stats(self, protocol: str) -> tuple[str, dict[int, tuple[int, int]]]:
        meta = self.metadata(protocol)
        result, invocation = await command("systemctl", "show", self.unit(protocol), "--property=InvocationID", "--value")
        if result or not re.fullmatch(r"[a-f0-9]{32}", invocation.strip()):
            raise RelayError("Статистика публичной службы недоступна.")
        result, output = await command(str(self.settings.direct_bin), "api", "statsquery",
                                       f"--server=127.0.0.1:{meta['api_port']}", "-pattern", "user>>>", timeout=10)
        if result:
            raise RelayError("Xray API статистики не ответил.")
        counters = parse_counters(output)
        # Do not attach post-restart counters to the previous invocation.
        code, after = await command("systemctl", "show", self.unit(protocol), "--property=InvocationID", "--value")
        if code or after != invocation:
            raise RelayError("Служба перезапустилась во время опроса статистики.")
        return invocation.strip(), counters

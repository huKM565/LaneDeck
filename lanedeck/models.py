import tomllib
from dataclasses import dataclass
from hashlib import sha256
from math import isfinite
from pathlib import Path
from uuid import UUID


def key_tag(secret: str) -> str:
    return sha256(bytes.fromhex(secret)).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class Settings:
    token: str
    owner_id: int
    jitsi: tuple[str, ...] = ("https://meet.mamba.group", "https://meet.ffmuc.net")
    bonding: bool = True
    stats_interval: float = 60
    poll_concurrency: int = 64
    db_path: Path = Path("/var/lib/lanedeck/bot.db")
    rooms_dir: Path = Path("/etc/olcrtc/rooms")
    unit_dir: Path = Path("/etc/systemd/system")
    olcrtc_bin: Path = Path("/usr/local/bin/olcrtc")
    xray_bin: Path = Path("/usr/local/bin/xray")
    bond_uuid: str | None = None

    @classmethod
    def load(cls, path: Path) -> "Settings":
        with path.open("rb") as handle:
            data = tomllib.load(handle)
        for name in ("direct_dir", "direct_bin", "direct_venv", "direct_state",
                     "vless_port", "hysteria2_port", "reality_target"):
            data.pop(name, None)
        if "jitsi" in data:
            if not isinstance(data["jitsi"], list) or not all(isinstance(url, str) for url in data["jitsi"]):
                raise ValueError("jitsi должен быть списком адресов.")
            data["jitsi"] = tuple(data["jitsi"])
        for name in ("db_path", "rooms_dir", "unit_dir", "olcrtc_bin", "xray_bin"):
            if name in data:
                data[name] = Path(data[name])
        settings = cls(**data)
        if not isinstance(settings.token, str) or not settings.token.strip():
            raise ValueError("Укажите токен Telegram.")
        if type(settings.owner_id) is not int or settings.owner_id < 0 or settings.owner_id >= 2**63:
            raise ValueError("owner_id должен быть числом от 0 (привязка первым сообщением) до 2^63.")
        if type(settings.bonding) is not bool:
            raise ValueError("bonding должен быть true или false.")
        if (type(settings.stats_interval) not in (int, float) or not isfinite(settings.stats_interval)
                or settings.stats_interval <= 0 or type(settings.poll_concurrency) is not int
                or settings.poll_concurrency < 1):
            raise ValueError("Интервал и число одновременных опросов должны быть положительными.")
        if settings.bonding:
            UUID(settings.bond_uuid or "")
        return settings


@dataclass(frozen=True, slots=True)
class Room:
    id: int
    slug: str
    name: str
    platform: str
    room_ref: str
    transport: str
    stats_port: int
    running: bool = True
    deleted: bool = False
    last_link: str = "unknown"
    last_error: str = ""

    @property
    def unit(self) -> str:
        return f"olcrtc-room-{self.slug}.service"


@dataclass(frozen=True, slots=True)
class AccessKey:
    id: int
    name: str
    secret: str
    created_at: str
    revoked_at: str | None

    @property
    def tag(self) -> str:
        return key_tag(self.secret)


@dataclass(frozen=True, slots=True)
class Traffic:
    up: int = 0
    down: int = 0
    today_up: int = 0
    today_down: int = 0

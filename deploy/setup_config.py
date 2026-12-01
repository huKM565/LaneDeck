import getpass
import json
import os
import re
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


TEMPLATES = Path(__file__).resolve().parent
DEFAULT_JITSI = ["https://meet.mamba.group", "https://meet.ffmuc.net"]


def credentials(config):
    token = config.get("token")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Проверьте токен Telegram-бота.")
    owner = config.get("owner_id")
    if type(owner) is not int or not 0 <= owner < 2**63:
        raise ValueError("ID владельца должен быть целым числом от 0.")
    return token, owner


def create_config(path, bonding):
    token = os.environ.get("LANEDECK_SETUP_TOKEN", "")
    owner = os.environ.get("LANEDECK_SETUP_OWNER", "")
    if not sys.stdin.isatty() and not token:
        raise ValueError("Для неинтерактивной установки передайте переменную окружения LANEDECK_SETUP_TOKEN.")
    token = token or getpass.getpass("Токен Telegram-бота: ").strip()
    if not owner and sys.stdin.isatty():
        owner = input("ID владельца в Telegram (Enter — владельцем станет тот, кто первый напишет боту): ").strip()
    owner = owner or "0"
    if not re.fullmatch(r"[0-9]+", owner):
        raise ValueError("ID владельца должен быть целым числом.")
    token, owner = credentials({"token": token, "owner_id": int(owner)})
    instances = os.environ.get("LANEDECK_SETUP_JITSI", "").splitlines() or DEFAULT_JITSI
    instances = list(dict.fromkeys(instance.rstrip("/") for instance in instances))
    for instance in instances:
        url = urllib.parse.urlsplit(instance)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or re.search(r"\s", instance):
            raise ValueError("Инстанс Jitsi должен быть HTTPS-адресом без учётных данных, параметров и фрагмента.")
        _ = url.port
    lines = [
        f"token = {json.dumps(token)}",
        f"owner_id = {owner}",
        f"jitsi = {json.dumps(instances, ensure_ascii=False)}",
        f"bonding = {'true' if bonding else 'false'}",
        "stats_interval = 60",
    ]
    if bonding:
        requested = os.environ.get("LANEDECK_SETUP_BOND_UUID", "").strip()
        try:
            bond_uuid = uuid.UUID(requested) if requested else uuid.uuid4()
        except ValueError:
            raise ValueError("Проверьте UUID для --bond-uuid.") from None
        lines.append(f'bond_uuid = "{bond_uuid}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def load_config(path):
    with path.open("rb") as stream:
        return tomllib.load(stream)


def inspect_config(path):
    config = load_config(path)
    credentials(config)
    bonding = config.get("bonding", True)
    if type(bonding) is not bool:
        raise ValueError("В конфигурации bonding должен быть true или false.")
    if bonding:
        raw_uuid = config.get("bond_uuid")
        if not isinstance(raw_uuid, str):
            raise ValueError("В конфигурации отсутствует bond_uuid.")
        print(uuid.UUID(raw_uuid))


def render_bonding(destination, bond_uuid):
    try:
        normalized = str(uuid.UUID(bond_uuid))
    except (TypeError, ValueError):
        raise ValueError("Требуется корректный UUID бондинга.") from None
    directory = Path(destination)
    for name in ("bondmux.yaml", "xray.json"):
        template = (TEMPLATES / f"{name}.in").read_text(encoding="utf-8")
        target = directory / name
        target.write_text(template.replace("@BOND_UUID@", normalized), encoding="utf-8")
        os.chmod(target, 0o600)


def check_elf(path, architecture):
    with path.open("rb") as stream:
        header = stream.read(64)
    try:
        machine = {"amd64": 62, "arm64": 183}[architecture]
    except KeyError:
        raise ValueError(f"Неизвестная архитектура {architecture!r}.") from None
    if (
        len(header) < 64
        or header[:7] != b"\x7fELF\x02\x01\x01"
        or int.from_bytes(header[16:18], "little") not in {2, 3}
        or int.from_bytes(header[18:20], "little") != machine
    ):
        raise ValueError(f"{path.name} должен быть Linux ELF-бинарником для {architecture}.")


def verify_telegram(path, method):
    if method not in ("getMe", "sendMessage"):
        raise ValueError("Разрешены проверки Telegram: getMe и sendMessage.")
    token, owner = credentials(load_config(path))
    if method == "sendMessage" and owner == 0:
        raise ValueError("Владелец ещё не привязан (owner_id = 0).")
    request = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}")
    if method == "sendMessage":
        request.data = urllib.parse.urlencode({"chat_id": owner, "text": "Lanedeck запущен. Откройте /start."}).encode()
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            value = json.load(response)
    except urllib.error.HTTPError as error:
        raise ValueError(f"Telegram {method} вернул HTTP {error.code}.") from None
    except (OSError, ValueError):
        raise ValueError(f"Не удалось проверить Telegram {method}.") from None
    if not isinstance(value, dict) or value.get("ok") is not True:
        raise ValueError(f"Telegram {method} отклонил запрос.")
    if method == "getMe":
        result = value.get("result")
        username = result.get("username") if isinstance(result, dict) else None
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]+", username):
            raise ValueError("Telegram getMe не вернул имя бота.")
        print(f"Telegram подтвердил бота @{username}.")


def main(action, path, *arguments):
    path = Path(path)
    if action != "inspect" and not arguments:
        sys.exit(f"Lanedeck: действию {action} нужен дополнительный аргумент.")
    try:
        match action:
            case "create":
                create_config(path, arguments[0] == "true")
            case "inspect":
                inspect_config(path)
            case "bonding":
                render_bonding(path, arguments[0])
            case "elf":
                check_elf(path, arguments[0])
            case "telegram":
                verify_telegram(path, arguments[0])
            case _:
                raise ValueError(f"Неизвестное действие {action!r}.")
    except (OSError, ValueError, EOFError) as error:
        sys.exit(f"Lanedeck: {error}")


if __name__ == "__main__":
    main(*sys.argv[1:])

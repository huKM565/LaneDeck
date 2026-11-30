import argparse
import asyncio
import logging
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path

from .models import Settings
from .relay import RelayManager
from .service import Service
from .store import Store


def bind_owner(config_path: Path):
    def save(owner_id: int) -> None:
        text = config_path.read_text(encoding="utf-8")
        updated, count = re.subn(r"(?m)^owner_id\s*=\s*0\b.*$", f"owner_id = {owner_id}", text)
        if count != 1:
            raise RuntimeError("Не удалось записать владельца: в конфиге нет одиночной строки owner_id = 0.")
        handle, temporary = tempfile.mkstemp(dir=str(config_path.parent), prefix=".config-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                stream.write(updated)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, config_path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary)

    return save


async def run(settings: Settings, config_path: Path) -> None:
    from aiogram import Bot
    from aiogram.exceptions import TelegramAPIError

    from .telegram import configure_menu, create_dispatcher

    store = Store(settings.db_path)
    try:
        service = Service(settings, store, RelayManager(settings))
        owner = [settings.owner_id]
        save_owner = bind_owner(config_path)

        def on_bind(owner_id: int) -> None:
            save_owner(owner_id)
            owner[0] = owner_id

        dispatcher = create_dispatcher(service, settings.owner_id, on_bind)
        async with Bot(settings.token).context() as bot, asyncio.TaskGroup() as tasks:
            async def notify(text: str) -> None:
                if owner[0]:
                    with suppress(TelegramAPIError):
                        await bot.send_message(owner[0], text, parse_mode=None)

            service.notify = notify
            await configure_menu(bot)
            maintainer = tasks.create_task(service.maintain())
            await dispatcher.start_polling(bot, close_bot_session=False)
            maintainer.cancel()
    finally:
        store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Lanedeck")
    parser.add_argument("--config", type=Path, default=Path("/etc/lanedeck/config.toml"))
    parser.add_argument("--check", action="store_true", help="Проверить конфигурацию и выйти.")
    args = parser.parse_args()
    try:
        settings = Settings.load(args.config)
    except (OSError, TypeError, ValueError):
        parser.exit(1, "Не удалось загрузить конфигурацию Lanedeck.\n")
    if args.check:
        print("Конфигурация Lanedeck корректна.")
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run(settings, args.config))


if __name__ == "__main__":
    main()

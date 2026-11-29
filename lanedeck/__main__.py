import argparse
import asyncio
import logging
import re
from pathlib import Path

from .models import Settings
from .relay import RelayManager
from .service import Service
from .store import Store


def bind_owner(config_path: Path):
    def save(owner_id: int) -> None:
        text = config_path.read_text(encoding="utf-8")
        updated = re.sub(r"(?m)^owner_id = 0$", f"owner_id = {owner_id}", text)
        config_path.write_text(updated, encoding="utf-8")

    return save


async def run(settings: Settings, config_path: Path) -> None:
    from aiogram import Bot

    from .telegram import create_dispatcher

    store = Store(settings.db_path)
    try:
        service = Service(settings, store, RelayManager(settings))
        dispatcher = create_dispatcher(service, settings.owner_id, bind_owner(config_path))
        async with Bot(settings.token).context() as bot, asyncio.TaskGroup() as tasks:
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

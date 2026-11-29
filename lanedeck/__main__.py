import argparse
import asyncio
import logging
from pathlib import Path

from .models import Settings
from .relay import RelayManager
from .service import Service
from .store import Store


async def run(settings: Settings) -> None:
    from aiogram import Bot

    from .telegram import create_dispatcher

    store = Store(settings.db_path)
    try:
        service = Service(settings, store, RelayManager(settings))
        dispatcher = create_dispatcher(service, settings.owner_id)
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
    asyncio.run(run(settings))


if __name__ == "__main__":
    main()

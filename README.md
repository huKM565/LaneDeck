# Lanedeck

Telegram-бот для self-hosted VDS: поднимает и ведёт релеи [olcRTC](https://github.com/ghostlane-project/MeetPipe), выдаёт персональные подписки для MultiLane и считает трафик по каждому ключу. Всё управление — в личном чате владельца, веб-панели нет.

## Установка

Одна команда на VDS (root, Debian 12+ / Ubuntu 24.04+):

```sh
curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/install.sh | bash
```

Скрипт спросит токен бота (от [@BotFather](https://t.me/BotFather)); ID владельца можно не вводить — владельцем станет тот, кто первый напишет боту. Код берётся из master, готовые olcRTC и Xray — из релизов `huKM565/MeetPipe` с проверкой SHA-256.

## Обновление и удаление

Тот же командный запуск повторяется для обновления — конфиг и база сохраняются.

```sh
curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/uninstall.sh | bash
```

## Команды

| Команда | Что делает |
|---|---|
| `/start`, `/help` | сводка и кнопки |
| `/rooms` | комнаты со статусами |
| `/room_add` | создать комнату (пачкой до 20): Mamba/Jitsi, VK Calls или SaluteJazz |
| `/keys` | ключи, трафик и ZIP со всеми файлами |
| `/key_new` | создать персональный ключ |
| `/key <имя>` | карточка ключа: комнаты, трафик, файл, отзыв |
| `/master` | файл владельца со всеми комнатами |
| `/status` | релеи, BondMux и Xray, трафик за сутки |

Файл подписки — текст с `olcrtc://`-строками: в MultiLane выбирается нужная запись. Бот работает под root: пишет юниты релеев и вызывает `systemctl`.

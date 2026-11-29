# Lanedeck

Telegram-бот для self-hosted VDS: поднимает и ведёт релеи [olcRTC](https://github.com/ghostlane-project/olcrtc), выдаёт персональные подписки для MultiLane и считает трафик по каждому ключу. Всё управление — командами в личном чате владельца, веб-панели нет.

Бот работает на той же машине, что и релеи, под systemd. Установка запускает только бота; BondMux и Xray включаются при добавлении первой комнаты.

## Что подготовить

- Debian 12+ или Ubuntu 24.04+ (нужен Python 3.11+, на Ubuntu 22.04 его нет), root, `amd64` или `arm64`, не меньше 512 МиБ свободной RAM и 1 ГиБ диска.
- Токен бота от [@BotFather](https://t.me/BotFather) и свой числовой Telegram ID.
- Бинарник olcRTC, совместимый с ботом: режимы `srv` и `gen`, `crypto.keys_file`, `/stats` с `instance_id` и `keyring_revision`. Готовые релизы такой сборки могут отставать — соберите из ветки `main` форка [huKM565/olcrtc](https://github.com/huKM565/olcrtc):
  ```sh
  git clone --branch main https://github.com/huKM565/olcrtc.git
  cd olcrtc && go build -o olcrtc ./cmd/olcrtc
  ```
- Для бондинга — бинарник Xray.

## Установка

На VDS — одна команда, скачает всё нужное сама (нужен root, Debian 12+ / Ubuntu 24.04+):

```sh
curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/deploy/install.sh | bash
```

Скрипт спросит токен бота и ID владельца (ID можно пропустить — владельцем станет тот, кто первый напишет боту), скачает код из master, а готовые olcRTC и Xray — с `https://hukm565.github.io/LaneDeck` с проверкой SHA-256, тот же самый скрипт из архива продолжит установку локально (он же ручной установщик для офлайн-режима). Движок (olcRTC) живёт в репозитории `huKM565/MeetPipe`; его релизный workflow `.github/workflows/release.yml` по тегу `v*` собирает olcRTC под amd64/arm64, скачивает официальный Xray (сверка с официальными SHA-256) и выкладывает всё в релиз с `SHA256SUMS.txt`. Установщик берёт артефакты из `releases/latest/download` этого репозитория. Повторный запуск обновляет бота, сохраняя конфиг и БД. Флаги: `--no-bonding`, `--arch`, `--check`.

Вручную из каталога проекта:

```sh
git clone https://github.com/huKM565/lanedeck.git
cd lanedeck
sudo ./deploy/install.sh --olcrtc-bin /root/olcrtc --xray-bin /root/xray
```

Можно одной командой с рабочей машины — `deploy/remote-install.sh` сам упакует проект, зальёт на сервер, скачает официальный Xray с проверкой SHA-256 и запустит установку:

```sh
BOT_TOKEN=... OWNER_ID=... LANEDECK_SSH_PASSWORD=... \
  ./deploy/remote-install.sh --olcrtc-bin /tmp/olcrtc-linux-amd64 root@<vds>
```

`--arch arm64`, `--no-bonding` и `--upgrade` работают и у установщика, и у удалённого скрипта. При `--xray-url`/`--olcrtc-url` подходит и официальный zip-архив релиза.

Установщик спросит токен и ID владельца. Неинтерактивный вариант — те же флаги плюс `--token` и `--owner`; инстансы Jitsi задаются `--jitsi` (флаг можно повторять), по умолчанию `https://meet.mamba.group`.

Без бондинга (в файлах только отдельные серверы):

```sh
sudo ./deploy/install.sh --olcrtc-bin /root/olcrtc --no-bonding
```

Если в `/etc/olcrtc` уже лежат `bondmux.yaml` или `xray.json` от прежней настройки, установка не станет их перезаписывать и попросит сохранить UUID:

```sh
sudo ./deploy/install.sh --olcrtc-bin /root/olcrtc --xray-bin /root/xray --bond-uuid <uuid из bondmux.yaml>
```

Скачиваемые по HTTPS бинарники проверяются по `--olcrtc-sha256` / `--xray-sha256`.

## Удаление

```sh
curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/deploy/uninstall.sh | bash
```

Снимает юниты бота (`lanedeck`, `olcrtc-bondmux`, `olcrtc-xray`, все `olcrtc-room-*`) и удаляет `/opt/lanedeck`, `/etc/lanedeck`, `/var/lib/lanedeck`, `/etc/olcrtc/rooms`. Бинарники olcRTC и Xray остаются, если на них ссылается другой юнит. С `--purge-olcrtc` удаляются ещё `bondmux.yaml`, `xray.json` и пустой каталог `/etc/olcrtc`. Без `--yes` скрипт спрашивает подтверждение.

## Обновление

```sh
sudo ./deploy/install.sh --upgrade
```

Код и юниты обновляются, конфиг и база остаются на месте, бот перезапускается.

## Команды

| Команда | Что делает |
|---|---|
| `/start`, `/help` | сводка и кнопки |
| `/rooms` | комнаты со статусами |
| `/room_add` | создать комнату: Mamba/Jitsi, VK Calls или SaluteJazz |
| `/keys` | ключи, трафик и ZIP со всеми файлами |
| `/key_new` | создать персональный ключ |
| `/key <имя>` | карточка ключа: комнаты, трафик, файл, отзыв |
| `/subscriptions` | персональные подписки |
| `/master` | файл владельца со всеми комнатами |
| `/status` | релеи, BondMux и Xray, трафик за сутки |

Файл подписки — обычный текст с `olcrtc://`-строками и `##`-полями. В нём лежат и общий бондинг, и отдельные серверы: в MultiLane выбирается нужная запись. Бондинг собирается по провайдеру и транспорту, в одном ключе может быть несколько профилей.

## Тесты

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
.venv/bin/python -m pytest tests
```

Тесты Telegram-слоя требуют `aiogram` и `pytest`; остальные идут на стандартной библиотеке.

## Что где лежит

| Путь | Что |
|---|---|
| `/opt/lanedeck/app`, `/opt/lanedeck/venv` | код и зависимости бота |
| `/etc/lanedeck/config.toml` | токен, владелец, Jitsi, бондинг |
| `/var/lib/lanedeck/bot.db` | комнаты, ключи, трафик |
| `/etc/olcrtc/rooms/*.yaml`, `*.keys` | конфиги релеев и кольца ключей |
| `/etc/systemd/system/olcrtc-room-*.service` | юниты релеев |

Бот работает под root: он пишет в `/etc/olcrtc` и вызывает `systemctl`. Доступ к командам есть только у владельца в личном чате.

Дизайн и решения — в [спеке](docs/superpowers/specs/2026-11-29-lanedeck-design.md).

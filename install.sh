#!/usr/bin/env bash
set -eu
umask 077

code_url=https://codeload.github.com/huKM565/lanedeck/tar.gz/refs/heads/master
asset_base=${LANEDECK_ASSET_BASE:-https://github.com/huKM565/MeetPipe/releases/latest/download}
check=false
bonding=true
bond_uuid_arg=
token_arg=
owner_arg=
jitsi_args=()

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Установка Lanedeck на VDS одной командой (запустить от root):

  curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/install.sh | bash

Код берётся из master этого репозитория, готовые бинарники olcRTC и Xray —
из свежего релиза https://github.com/huKM565/MeetPipe (собирается GitHub Actions,
Xray сверяется с официальными SHA-256), при установке SHA-256 сверяются.

Офлайн-режим (полная копия проекта уже на сервере):

  sudo ./install.sh --olcrtc-bin PATH --xray-bin PATH
  sudo ./install.sh --olcrtc-bin PATH --no-bonding
  sudo ./install.sh --upgrade

  --arch amd64|arm64     архитектура сервера (по умолчанию определяется сама)
  --check                только скачать и проверить артефакты, ничего не устанавливая
  --olcrtc-bin PATH      готовый бинарник olcRTC (офлайн-режим)
  --olcrtc-url HTTPS     ссылка на бинарник или zip olcRTC
  --olcrtc-sha256 HEX    SHA-256 для olcRTC-источника
  --xray-bin PATH        готовый бинарник Xray (офлайн-режим)
  --xray-url HTTPS       ссылка на бинарник или zip Xray
  --xray-sha256 HEX      SHA-256 для Xray-источника
  --token TOKEN          токен Telegram-бота (скрытый ввод или LANEDECK_INSTALL_TOKEN)
  --owner ID             Telegram ID владельца (Enter — первый написавший боту)
  --jitsi HTTPS          инстанс Jitsi (флаг можно повторить)
  --bond-uuid UUID       сохранить UUID уже настроенного бондинга (и при однострочной установке)
  --no-bonding           установить без BondMux и Xray
  --upgrade              обновить бота, сохранив конфиг и БД
EOF
}

bootstrap_main() {

arch=${LANEDECK_ARCH:-}
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --check) check=true ;;
        --no-bonding) bonding=false ;;
        --arch) [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для --arch требуется значение."; arch=$2; shift ;;
        --bond-uuid|--token|--owner)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для $1 требуется значение."
            case "$2" in --*) die "Для $1 требуется значение." ;; esac
            case "$1" in
                --bond-uuid) bond_uuid_arg=$2 ;;
                --token) token_arg=$2 ;;
                --owner) owner_arg=$2 ;;
            esac
            shift
            ;;
        --jitsi)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для --jitsi требуется значение."
            case "$2" in --*) die "Для --jitsi требуется значение." ;; esac
            jitsi_args+=(--jitsi "$2")
            shift
            ;;
        *) die "Неизвестный аргумент. См. --help." ;;
    esac
    shift
done

if [ -z "$arch" ]; then
    arch=$(dpkg --print-architecture 2>/dev/null || uname -m)
    case "$arch" in
        x86_64) arch=amd64 ;;
        aarch64) arch=arm64 ;;
    esac
fi
case "$arch" in amd64|arm64) ;; *) die "Поддерживаются amd64 и arm64." ;; esac

if [ "$check" = false ] && [ "$(id -u)" != 0 ]; then
    die "Запустите от root."
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' 0

down() {
    printf 'Скачиваю %s\n' "$3"
    curl -fSL --proto "=https" --proto-redir "=https" --progress-bar --retry 3 --connect-timeout 15 --max-time 600 -o "$2" -- "$1" \
        || die "Не удалось скачать $3."
}

if ! command -v curl >/dev/null; then
    command -v apt-get >/dev/null || die "Нужен curl или apt-get."
    printf '%s\n' 'apt: устанавливаю curl...'
    apt-get -o DPkg::Lock::Timeout=600 update -qq || die "Не удалось обновить индекс пакетов."
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq curl || die "Не удалось установить curl."
fi

mkdir -p "$work/src"
down "$code_url" "$work/src/lanedeck.tar.gz" "код Lanedeck (master)"
down "$asset_base/SHA256SUMS.txt" "$work/SHA256SUMS.txt" "список SHA-256"
tar xzf "$work/src/lanedeck.tar.gz" -C "$work/src" --strip-components=1

sum_for() {
    awk -v f="$1" '$2 == f { print $1; exit }' "$work/SHA256SUMS.txt"
}

verify() {
    expected=$(sum_for "$1")
    [ -n "$expected" ] || die "В SHA256SUMS нет $1."
    printf '%s  %s\n' "$expected" "$2" | sha256sum --check --status \
        || die "SHA-256 файла $1 не совпадает."
}

upgrade=false
upgrade_bonding=false
if [ -f /etc/lanedeck/config.toml ]; then
    upgrade=true
    grep -qE '^bond_uuid = "[0-9a-fA-F-]{36}"' /etc/lanedeck/config.toml && upgrade_bonding=true
fi

installer=("$work/src/install.sh")
olcrtc_sha=$(sum_for "olcrtc-linux-$arch")
[ -n "$olcrtc_sha" ] || die "В SHA256SUMS нет olcrtc-linux-$arch."
xray_zip=
xray_sha=
need_xray=true
[ "$upgrade" = false ] || [ "$upgrade_bonding" = true ] || need_xray=false
[ "$upgrade" = false ] && [ "$bonding" = false ] && need_xray=false
if [ "$need_xray" = true ]; then
    case "$arch" in amd64) xray_zip=Xray-linux-64.zip ;; arm64) xray_zip=Xray-linux-arm64-v8a.zip ;; esac
    xray_sha=$(sum_for "$xray_zip")
    [ -n "$xray_sha" ] || die "В SHA256SUMS нет $xray_zip."
fi
if [ "$check" = true ]; then
    down "$asset_base/olcrtc-linux-$arch" "$work/olcrtc" "olcRTC для $arch (~50 МБ)"
    verify "olcrtc-linux-$arch" "$work/olcrtc"
    if [ -n "$xray_zip" ]; then
        down "$asset_base/$xray_zip" "$work/xray.zip" "Xray для $arch"
        verify "$xray_zip" "$work/xray.zip"
    fi
    printf 'Lanedeck: артефакты для %s скачаны и проверены.\n' "$arch"
    exit 0
fi
installer+=(--olcrtc-url "$asset_base/olcrtc-linux-$arch" --olcrtc-sha256 "$olcrtc_sha")
if [ -n "$xray_zip" ]; then
    installer+=(--xray-url "$asset_base/$xray_zip" --xray-sha256 "$xray_sha")
elif [ "$upgrade" = false ]; then
    installer+=(--no-bonding)
fi
[ "$upgrade" = true ] && installer+=(--upgrade)
[ -n "$bond_uuid_arg" ] && installer+=(--bond-uuid "$bond_uuid_arg")
[ ${#jitsi_args[@]} -gt 0 ] && installer+=("${jitsi_args[@]}")

token=${BOT_TOKEN:-$token_arg}
owner=${OWNER_ID:-$owner_arg}
if [ "$upgrade" = false ]; then
    tty_in=/dev/stdin
    if [ ! -t 0 ] && [ -e /dev/tty ]; then
        tty_in=/dev/tty
    fi
    if [ -z "$token" ] && [ "$tty_in" = /dev/stdin ] && [ ! -t 0 ]; then
        die "Не передан BOT_TOKEN (переменная окружения или ввод с терминала)."
    fi
    if [ -z "$token" ]; then
        printf 'Токен Telegram-бота: '
        IFS= read -rs token < "$tty_in"
        printf '\n'
    fi
    if [ -z "$owner" ]; then
        printf 'ID владельца в Telegram (Enter — владельцем станет тот, кто первый напишет боту): '
        IFS= read -r owner < "$tty_in"
    fi
    owner=${owner:-0}
fi

printf '%s\n' 'Запускаю установщик: apt, Python venv и pip — это займёт пару минут, прогресс будет виден.'
if [ "$upgrade" = true ]; then
    bash "${installer[@]}"
else
    LANEDECK_INSTALL_TOKEN="$token" LANEDECK_INSTALL_OWNER="$owner" bash "${installer[@]}"
fi
if [ "$upgrade" = true ]; then
    printf 'Lanedeck обновлен.\n'
else
    printf 'Lanedeck установлен. Откройте личный чат с ботом и отправьте /start.\n'
fi
}

installer_main() {

root=
source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd -P)
deploy_dir="$source_dir/deploy"
app_home="$root/opt/lanedeck"
config_dir="$root/etc/lanedeck"
config_file="$config_dir/config.toml"
state_dir="$root/var/lib/lanedeck"
engine_dir="$root/usr/local/bin"
olcrtc_dir="$root/etc/olcrtc"
unit_dir="$root/etc/systemd/system"
run_dir="$root/run/lanedeck"

upgrade=false
bonding=true
token=
owner=
jitsi=
requested_bond_uuid=
olcrtc_bin=
olcrtc_url=
olcrtc_sha256=
xray_bin=
xray_url=
xray_sha256=

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --upgrade) upgrade=true ;;
        --no-bonding) bonding=false ;;
        --token|--owner|--jitsi|--bond-uuid|--olcrtc-bin|--olcrtc-url|--olcrtc-sha256|--xray-bin|--xray-url|--xray-sha256)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для $1 требуется значение."
            case "$2" in --*) die "Для $1 требуется значение." ;; esac
            case "$1" in
                --token) token=$2 ;;
                --owner) owner=$2 ;;
                --bond-uuid) requested_bond_uuid=$2 ;;
                --jitsi) jitsi="${jitsi:+$jitsi
}$2" ;;
                --olcrtc-bin) olcrtc_bin=$2 ;;
                --olcrtc-url) olcrtc_url=$2 ;;
                --olcrtc-sha256) olcrtc_sha256=$2 ;;
                --xray-bin) xray_bin=$2 ;;
                --xray-url) xray_url=$2 ;;
                --xray-sha256) xray_sha256=$2 ;;
            esac
            shift
            ;;
        *) die "Неизвестный аргумент. См. --help." ;;
    esac
    shift
done

[ -n "$token" ] || token=${LANEDECK_INSTALL_TOKEN:-}
[ -n "$owner" ] || owner=${LANEDECK_INSTALL_OWNER:-}

check_artifact_options() {
    name=$1
    local_bin=$2
    url=$3
    checksum=$4
    if [ -n "$url" ]; then
        [ -z "$local_bin" ] || die "Укажите один источник $name."
        case "$url" in https://?*) ;; *) die "Ссылка для $name должна использовать HTTPS." ;; esac
        [ -n "$checksum" ] || die "Для загрузки $name нужен --$name-sha256."
    fi
    if [ -n "$checksum" ]; then
        case "$checksum" in *[!0-9a-fA-F]*) die "Некорректный SHA-256 для $name." ;; esac
        [ "${#checksum}" -eq 64 ] || die "SHA-256 для $name должен содержать 64 шестнадцатеричных символа."
        [ -n "$local_bin$url" ] || die "Укажите источник $name для проверки SHA-256."
    fi
    if [ -n "$local_bin" ]; then
        [ -f "$local_bin" ] && [ -x "$local_bin" ] || die "Укажите исполняемый файл $name."
    fi
}

check_artifact_options olcrtc "$olcrtc_bin" "$olcrtc_url" "$olcrtc_sha256"
check_artifact_options xray "$xray_bin" "$xray_url" "$xray_sha256"

if [ "$upgrade" = true ]; then
    [ -z "$token$owner$jitsi$requested_bond_uuid" ] && [ "$bonding" = true ] || die "--upgrade сохраняет настройки из $config_file."
else
    [ -n "$olcrtc_bin$olcrtc_url" ] || die "Укажите --olcrtc-bin или --olcrtc-url."
fi

[ "$(id -u)" = 0 ] || die "Запустите установщик через sudo или от root."
[ "$(uname -s)" = Linux ] || die "Поддерживается Linux."
[ -r "$root/etc/os-release" ] || die "Не найден /etc/os-release."
. "$root/etc/os-release"
case "${ID:-}" in debian|ubuntu) ;; *) die "Поддерживаются Debian и Ubuntu." ;; esac
[ -d "$root/run/systemd/system" ] && command -v systemctl >/dev/null || die "Нужна система с запущенным systemd."
arch=$(dpkg --print-architecture)
case "$arch" in amd64|arm64) ;; *) die "Поддерживаются amd64 и arm64." ;; esac
awk '/^MemAvailable:/ {available = $2} END {exit !(available >= 524288)}' "$root/proc/meminfo" || die "Нужно не менее 512 МиБ свободной RAM."
df -Pk "$root/opt" | awk 'NR == 2 {available = $4} END {exit !(available >= 1048576)}' || die "Нужно не менее 1 ГиБ свободного места в /opt."
[ -f "$source_dir/lanedeck/__main__.py" ] && [ -f "$source_dir/requirements.txt" ] || die "Запустите install.sh из полной копии проекта."

install -d -m 0700 "$run_dir"
exec 9> "$run_dir/install.lock"
flock -n 9 || die "Уже выполняется другая установка Lanedeck."

if [ "$upgrade" = true ]; then
    [ -f "$config_file" ] || die "Сначала установите Lanedeck без --upgrade."
    if [ -z "$olcrtc_bin$olcrtc_url" ]; then
        [ -x "$engine_dir/olcrtc" ] || die "Укажите --olcrtc-bin или --olcrtc-url."
        olcrtc_bin="$engine_dir/olcrtc"
    fi
else
    [ ! -e "$config_file" ] || die "Lanedeck уже настроен. Запустите с --upgrade."
fi

find_python() {
    for candidate in python3 python3.11; do
        if command -v "$candidate" >/dev/null && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
            python=$candidate
            return 0
        fi
    done
    return 1
}

apt_updated=false
apt_install() {
    if [ "$apt_updated" = false ]; then
        printf '%s\n' 'apt: обновляю индекс пакетов...'
        apt-get -o DPkg::Lock::Timeout=600 update || die "Не удалось обновить индекс пакетов apt."
        apt_updated=true
    fi
    printf 'apt: устанавливаю %s...\n' "$*"
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y "$@"
}

if ! find_python; then
    apt_install python3 python3-venv || die "Не удалось установить Python."
    if ! find_python; then
        apt_install python3.11 python3.11-venv || die "Нужен Python 3.11+ с модулем venv."
        find_python || die "Нужен Python 3.11+ с модулем venv."
    fi
fi
if ! "$python" -c 'import venv, ensurepip' >/dev/null 2>&1; then
    apt_install "$python-venv" || die "Не удалось установить модуль venv для $python."
    "$python" -c 'import venv, ensurepip' >/dev/null 2>&1 || die "Модуль venv недоступен для $python."
fi
if [ ! -s "$root/etc/ssl/certs/ca-certificates.crt" ]; then
    apt_install ca-certificates || die "Не удалось установить сертификаты CA."
fi
if [ -n "$olcrtc_url$xray_url" ] && ! command -v curl >/dev/null; then
    apt_install curl || die "Не удалось установить curl."
fi

stage=$(mktemp -d "$run_dir/stage.XXXXXX")
release=
release_active=false

cleanup() {
    rm -rf -- "$stage"
    if [ -n "$release" ] && [ "$release_active" = false ]; then
        rm -rf -- "$release"
    fi
}

trap 'cleanup' 0
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

setup_config() {
    "$python" "$deploy_dir/setup_config.py" "$@"
}

bonding_file_uuid() {
    grep -oE '[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}' "$1" 2>/dev/null \
        | tr 'A-F' 'a-f' | sort -u
}

check_bonding_files() {
    strict=$1
    expected=$(printf '%s' "$bond_uuid" | tr 'A-F' 'a-f')
    for name in bondmux.yaml xray.json; do
        file="$olcrtc_dir/$name"
        [ -e "$file" ] || continue
        found=$(bonding_file_uuid "$file")
        if [ "$found" != "$expected" ]; then
            message="В $file используется другой UUID (${found:-не найден}). Сохраните его через --bond-uuid ${found:-<uuid>} или удалите файл."
            if [ "$strict" = true ]; then
                die "$message"
            fi
            printf 'Lanedeck: %s\n' "$message" >&2
        fi
    done
}

if [ "$upgrade" = false ] && [ "$bonding" = true ] && [ -z "$requested_bond_uuid" ] \
        && { [ -e "$olcrtc_dir/bondmux.yaml" ] || [ -e "$olcrtc_dir/xray.json" ]; }; then
    existing=
    for name in bondmux.yaml xray.json; do
        file="$olcrtc_dir/$name"
        [ -e "$file" ] || continue
        found=$(bonding_file_uuid "$file")
        if [ -z "$existing" ]; then
            existing=$found
        elif [ "$existing" != "$found" ]; then
            die "В $olcrtc_dir файлы бондинга содержат разные UUID. Удалите их или укажите --bond-uuid."
        fi
    done
    if [ -n "$existing" ] && [ "$(printf '%s\n' "$existing" | sed -n '$=')" -eq 1 ]; then
        requested_bond_uuid=$existing
        printf 'Lanedeck: переиспользую UUID бондинга %s из существующих файлов в %s.\n' "$existing" "$olcrtc_dir" >&2
    fi
fi

if [ "$upgrade" = true ]; then
    install -m 0600 "$config_file" "$stage/config.toml"
else
    LANEDECK_SETUP_TOKEN="$token" LANEDECK_SETUP_OWNER="$owner" LANEDECK_SETUP_JITSI="$jitsi" \
        LANEDECK_SETUP_BOND_UUID="$requested_bond_uuid" \
        setup_config create "$stage/config.toml" "$bonding"
    if [ "$upgrade" = false ] && [ -n "$owner" ] && [ "$owner" != 0 ]; then
        send_check=yes
    fi
    unset token owner
fi
bond_uuid=$(setup_config inspect "$stage/config.toml")
if [ -n "$bond_uuid" ]; then
    if [ "$upgrade" = true ]; then
        check_bonding_files false
    else
        check_bonding_files true
    fi
    if [ "$upgrade" = true ] && [ -z "$xray_bin$xray_url" ] && [ -x "$engine_dir/xray" ]; then
        xray_bin="$engine_dir/xray"
    fi
    [ -n "$xray_bin$xray_url" ] || die "Для бондинга укажите --xray-bin или --xray-url."
elif [ -n "$xray_bin$xray_url" ]; then
    die "Для установки без бондинга указывать Xray не нужно."
elif [ -n "$requested_bond_uuid" ]; then
    die "Для установки без бондинга указывать --bond-uuid не нужно."
fi

prepare_artifact() {
    name=$1
    local_bin=$2
    url=$3
    checksum=$4
    artifact="$stage/$name"
    if [ -n "$url" ]; then
        printf 'Скачиваю %s: %s\n' "$name" "$url"
        curl --proto '=https' --proto-redir '=https' --fail --show-error --location --progress-bar \
            --connect-timeout 15 --max-time 300 --output "$artifact" -- "$url" || die "Не удалось загрузить $name."
    else
        install -m 0755 -- "$local_bin" "$artifact"
    fi
    if [ -n "$checksum" ]; then
        expected=$(printf '%s' "$checksum" | tr 'A-F' 'a-f')
        printf '%s  %s\n' "$expected" "$artifact" | sha256sum --check --status || die "SHA-256 файла $name не совпадает."
    fi
    if [ -n "$url" ] && [ "$(head -c 2 "$artifact" 2>/dev/null)" = "PK" ]; then
        command -v unzip >/dev/null || apt_install unzip || die "Не удалось установить unzip."
        archive_dir="$stage/$name-archive"
        mkdir -p -- "$archive_dir"
        unzip -q -- "$artifact" -d "$archive_dir" || die "Не удалось распаковать архив $name."
        unpacked=$(find "$archive_dir" -type f -name "$name" -print -quit)
        [ -n "$unpacked" ] || die "В архиве $name нет файла $name."
        mv -f -- "$unpacked" "$artifact"
    fi
    setup_config elf "$artifact" "$arch"
    chmod 0755 "$artifact"
    case "$name" in
        olcrtc) version=$(timeout 15 "$artifact" -version 2>&1) || die "Не удалось запустить olcrtc -version." ;;
        xray) version=$(timeout 15 "$artifact" version 2>&1) || die "Не удалось запустить xray version." ;;
    esac
    case "$version" in
        'olcrtc '?*|'Xray '?*) printf '%s\n' "$(printf '%s\n' "$version" | sed -n '1p')" ;;
        *) die "Бинарник $name не сообщил версию." ;;
    esac
}

prepare_artifact olcrtc "$olcrtc_bin" "$olcrtc_url" "$olcrtc_sha256"
if [ -n "$bond_uuid" ]; then
    prepare_artifact xray "$xray_bin" "$xray_url" "$xray_sha256"
    setup_config bonding "$stage" "$bond_uuid"
    xray_config="$stage/xray.json"
    if [ -f "$olcrtc_dir/xray.json" ]; then
        xray_config="$olcrtc_dir/xray.json"
    fi
    timeout 15 "$stage/xray" run -test -config "$xray_config" >/dev/null || die "Xray не принял конфигурацию."
fi
printf '%s\n' 'Проверяю бота через Telegram API...'
setup_config telegram "$stage/config.toml" getMe

printf '%s\n' 'Создаю виртуальное окружение Python...'
install -d -m 0755 "$app_home" "$app_home/releases"
release=$(mktemp -d "$app_home/releases/release.XXXXXX")
install -d -m 0755 "$release/app"
cp -R -- "$source_dir/lanedeck" "$release/app/lanedeck"
"$python" -m venv "$release/venv" || die "Не удалось создать Python venv."
printf '%s\n' 'Ставлю Python-зависимости (aiogram и компания)...'
"$release/venv/bin/python" -m pip --disable-pip-version-check --timeout 30 --retries 3 install -r "$source_dir/requirements.txt" || die "Не удалось установить зависимости Python."
(cd "$release/app" && "$release/venv/bin/python" -m lanedeck --help >/dev/null) || die "Не удалось запустить Lanedeck."

if ! getent group olcrtc >/dev/null; then
    groupadd --system olcrtc
fi
if ! getent passwd olcrtc >/dev/null; then
    useradd --system --gid olcrtc --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin olcrtc
fi
install -d -m 0755 "$olcrtc_dir" "$engine_dir" "$unit_dir"
install -d -m 0750 -g olcrtc "$olcrtc_dir/rooms"
install -d -m 0700 "$config_dir" "$state_dir"

install_file() {
    mode=$1
    input=$2
    destination=$3
    temporary=$(mktemp "${destination}.XXXXXX")
    if ! install -m "$mode" -- "$input" "$temporary" || ! mv -fT -- "$temporary" "$destination"; then
        rm -f -- "$temporary"
        die "Не удалось записать $destination."
    fi
}

install_file 0755 "$stage/olcrtc" "$engine_dir/olcrtc"
if [ -n "$bond_uuid" ]; then
    install_file 0755 "$stage/xray" "$engine_dir/xray"
    if [ ! -e "$olcrtc_dir/bondmux.yaml" ]; then
        install_file 0600 "$stage/bondmux.yaml" "$olcrtc_dir/bondmux.yaml"
    fi
    if [ ! -e "$olcrtc_dir/xray.json" ]; then
        install_file 0600 "$stage/xray.json" "$olcrtc_dir/xray.json"
    fi
    install_file 0644 "$deploy_dir/olcrtc-xray.service" "$unit_dir/olcrtc-xray.service"
    install_file 0644 "$deploy_dir/olcrtc-bondmux.service" "$unit_dir/olcrtc-bondmux.service"
fi
if [ "$upgrade" = false ]; then
    install_file 0600 "$stage/config.toml" "$config_file"
fi
install_file 0644 "$deploy_dir/lanedeck.service" "$unit_dir/lanedeck.service"

previous_release=$(readlink "$app_home/current" || true)
ln -sfnT -- current/app "$app_home/app"
ln -sfnT -- current/venv "$app_home/venv"
switch_release() {
    ln -s -- "$1" "$release/current.new"
    mv -fT -- "$release/current.new" "$app_home/current"
}

systemctl daemon-reload
switch_release "$release"
release_active=true

start_bot() {
    if [ "$upgrade" = true ]; then
        systemctl enable lanedeck.service && systemctl restart lanedeck.service
    else
        systemctl enable --now lanedeck.service
    fi
}

printf '%s\n' 'Запускаю lanedeck.service...'
if ! start_bot || ! systemctl is-active --quiet lanedeck.service; then
    if [ -n "$previous_release" ]; then
        switch_release "$previous_release"
        release_active=false
        systemctl restart lanedeck.service || true
    fi
    die "Бот не запустился. Проверьте journalctl -u lanedeck.service."
fi

case "$previous_release" in
    "$app_home"/releases/release.??????) rm -rf -- "$previous_release" ;;
esac

if [ "${send_check:-}" = yes ] && ! setup_config telegram "$stage/config.toml" sendMessage; then
    printf '%s\n' 'Откройте личный чат с ботом и отправьте /start для проверки.' >&2
fi
printf '%s\n' 'Lanedeck запущен.'
}

mode=bootstrap
saw_upgrade=false
saw_offline=false
check_flag=false
for a in "$@"; do
    case "$a" in
        --token|--owner|--jitsi|--bond-uuid|--olcrtc-bin|--olcrtc-url|--olcrtc-sha256|--xray-bin|--xray-url|--xray-sha256) saw_offline=true ;;
        --check) check_flag=true ;;
        --upgrade) saw_upgrade=true ;;
    esac
done
if [ "$check_flag" = false ] \
        && [ -f "$(dirname -- "$0")/lanedeck/__main__.py" ] && [ -f "$(dirname -- "$0")/requirements.txt" ] \
        && { [ "$saw_upgrade" = true ] || [ "$saw_offline" = true ]; }; then
    mode=installer
fi

if [ "$mode" = installer ]; then
    installer_main "$@"
else
    bootstrap_main "$@"
fi

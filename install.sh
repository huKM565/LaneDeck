#!/bin/sh
set -eu
umask 077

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

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Установка Lanedeck из каталога проекта:

  sudo ./install.sh --olcrtc-bin PATH --xray-bin PATH
  sudo ./install.sh --olcrtc-bin PATH --no-bonding
  sudo ./install.sh --upgrade

  --olcrtc-bin PATH      Готовый исполняемый Linux-бинарник olcRTC
  --olcrtc-url HTTPS     Прямая HTTPS-ссылка на бинарник или zip-архив olcRTC
  --olcrtc-sha256 HEX    SHA-256 загружаемого или локального бинарника
  --xray-bin PATH        Готовый исполняемый Linux-бинарник Xray
  --xray-url HTTPS       Прямая HTTPS-ссылка на бинарник или zip-архив Xray
  --xray-sha256 HEX      SHA-256 загружаемого или локального бинарника
  --token TOKEN         Токен Telegram-бота (скрытый ввод или LANEDECK_INSTALL_TOKEN)
  --owner ID            Числовой Telegram ID владельца (или LANEDECK_INSTALL_OWNER)
  --jitsi HTTPS         Инстанс Jitsi (флаг можно повторить)
  --bond-uuid UUID      Сохранить UUID уже настроенного бондинга
  --no-bonding          Установить без BondMux и Xray
  --upgrade             Обновить бота, сохранив конфиг и БД
  -h, --help            Показать эту справку
EOF
}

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

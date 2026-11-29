#!/usr/bin/env bash
set -euo pipefail

base=https://github.com/huKM565/lanedeck/releases/latest/download

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Установка Lanedeck на VDS одной командой (запустить от root):

  curl -fsSL https://github.com/huKM565/lanedeck/releases/latest/download/vds-install.sh | bash

  --arch amd64|arm64   архитектура сервера (по умолчанию определяется сама)
  --no-bonding         установить без BondMux и Xray
  --check              только скачать и проверить артефакты, ничего не устанавливая
EOF
}

check=false
bonding=true
arch=${LANEDECK_ARCH:-}
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --check) check=true ;;
        --no-bonding) bonding=false ;;
        --arch) [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для --arch требуется значение."; arch=$2; shift ;;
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
    die "Запустите от root: curl ... | bash"
fi

work=$(mktemp -d)
trap 'rm -rf -- "$work"' 0

down() {
    printf 'Скачиваю %s\n' "$3"
    curl -fSL --progress-bar --retry 3 --connect-timeout 15 --max-time 600 -o "$2" -- "$1" \
        || die "Не удалось скачать $3."
}

if [ "$check" = false ] && ! command -v curl >/dev/null; then
    command -v apt-get >/dev/null || die "Нужен curl или apt-get."
    printf '%s\n' 'apt: устанавливаю curl...'
    apt-get -o DPkg::Lock::Timeout=600 update -qq || die "Не удалось обновить индекс пакетов."
    DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -qq curl || die "Не удалось установить curl."
fi

mkdir -p "$work/src"
down "$base/lanedeck.tar.gz" "$work/src/lanedeck.tar.gz" lanedeck.tar.gz
tar xzf "$work/src/lanedeck.tar.gz" -C "$work/src"

upgrade=false
[ -f /etc/lanedeck/config.toml ] && upgrade=true

installer=("$work/src/install.sh")
if [ "$upgrade" = true ]; then
    installer+=(--upgrade)
else
    down "$base/olcrtc-linux-$arch" "$work/olcrtc" "olcRTC для $arch (~50 МБ)"
    down "$base/SHA256SUMS.txt" "$work/SHA256SUMS.txt" SHA256SUMS.txt
    olcrtc_sha=$(awk -v f="olcrtc-linux-$arch" '$2 == f { print $1; exit }' "$work/SHA256SUMS.txt")
    [ -n "$olcrtc_sha" ] || die "В SHA256SUMS нет olcrtc-linux-$arch."
    printf '%s  %s\n' "$olcrtc_sha" "$work/olcrtc" | sha256sum --check --status \
        || die "SHA-256 бинарника olcRTC не совпадает."
    chmod 0755 "$work/olcrtc"
    installer+=(--olcrtc-bin "$work/olcrtc" --olcrtc-sha256 "$olcrtc_sha")

    if [ "$bonding" = true ]; then
        case "$arch" in amd64) zip=Xray-linux-64.zip ;; arm64) zip=Xray-linux-arm64-v8a.zip ;; esac
        xray_sha=$(curl -fsSL --retry 3 --connect-timeout 15 --max-time 60 \
            "https://github.com/XTLS/Xray-core/releases/latest/download/$zip.dgst" \
            | awk -F'= ' '/^SHA2-256=/ { print $2; exit }')
        [ -n "$xray_sha" ] || die "Не удалось получить SHA-256 Xray."
        installer+=(--xray-url "https://github.com/XTLS/Xray-core/releases/latest/download/$zip" --xray-sha256 "$xray_sha")
    else
        installer+=(--no-bonding)
    fi
fi

if [ "$check" = true ]; then
    printf 'Lanedeck: артефакты для %s скачаны и проверены.\n' "$arch"
    exit 0
fi

token=${BOT_TOKEN:-}
owner=${OWNER_ID:-}
if [ "$upgrade" = false ]; then
    if [ -z "$token$owner" ] && [ ! -t 0 ] && [ -e /dev/tty ]; then
        exec < /dev/tty
    fi
    if [ -z "$token" ]; then
        printf 'Токен Telegram-бота: '
        IFS= read -rs token
        printf '\n'
    fi
    if [ -z "$owner" ]; then
        printf 'ID владельца в Telegram (Enter — владельцем станет тот, кто первый напишет боту): '
        IFS= read -r owner
    fi
    owner=${owner:-0}
fi

printf '%s\n' 'Запускаю установщик: apt, Python venv и pip — это займёт 2-5 минут, прогресс будет виден.'
LANEDECK_INSTALL_TOKEN="$token" LANEDECK_INSTALL_OWNER="$owner" bash "${installer[@]}"
printf 'Lanedeck установлен. Откройте личный чат с ботом и отправьте /start.\n'

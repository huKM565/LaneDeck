#!/usr/bin/env bash
set -euo pipefail

code_url=https://codeload.github.com/huKM565/lanedeck/tar.gz/refs/heads/master
asset_base=${LANEDECK_ASSET_BASE:-https://hukm565.github.io/lanedeck}

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Установка Lanedeck на VDS одной командой (запустить от root):

  curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/deploy/vds-install.sh | bash

Код берётся из master репозитория, готовые бинарники olcRTC и Xray — со
страницы репозитория https://hukm565.github.io/lanedeck (публикуется GitHub Actions
с проверкой официальных SHA-256) с обязательной сверкой SHA-256 при установке.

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
    die "Запустите от root."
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
[ -f /etc/lanedeck/config.toml ] && upgrade=true

installer=("$work/src/install.sh")
olcrtc_sha=
xray_zip=
xray_sha=
if [ "$upgrade" = true ]; then
    installer+=(--upgrade)
else
    olcrtc_sha=$(sum_for "olcrtc-linux-$arch")
    [ -n "$olcrtc_sha" ] || die "В SHA256SUMS нет olcrtc-linux-$arch."
    if [ "$bonding" = true ]; then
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
    else
        installer+=(--no-bonding)
    fi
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
        printf 'ID владельца в Telegram: '
        IFS= read -r owner
    fi
fi

printf '%s\n' 'Запускаю установщик: apt, Python venv и pip — это займёт пару минут, прогресс будет виден.'
LANEDECK_INSTALL_TOKEN="$token" LANEDECK_INSTALL_OWNER="$owner" bash "${installer[@]}"
printf 'Lanedeck установлен. Откройте личный чат с ботом и отправьте /start.\n'

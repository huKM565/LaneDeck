#!/bin/sh
set -eu
umask 077

source_dir=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Установка Lanedeck на VDS одной командой с рабочей машины:

  LANEDECK_BOT_TOKEN=... LANEDECK_OWNER_ID=... \
    ./deploy/remote-install.sh --olcrtc-bin PATH root@HOST

  --olcrtc-bin PATH   бинарник olcRTC для архитектуры сервера (или LANEDECK_OLCRTC_BIN)
  --arch amd64|arm64  архитектура сервера (по умолчанию amd64)
  --no-bonding        установить без BondMux и Xray
  --upgrade           обновить бота на сервере, сохранив конфиг и БД
  -h, --help          показать справку

Переменные окружения:
  LANEDECK_BOT_TOKEN   токен Telegram-бота (не нужен с --upgrade)
  LANEDECK_OWNER_ID    числовой Telegram ID владельца (не нужен с --upgrade)
  LANEDECK_SSH_PASSWORD  пароль SSH; без неё используется ключ
EOF
}

upgrade=false
bonding=true
arch=amd64
olcrtc_bin=${LANEDECK_OLCRTC_BIN:-}
host=

while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --upgrade) upgrade=true ;;
        --no-bonding) bonding=false ;;
        --arch)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для --arch требуется значение."
            arch=$2
            shift
            ;;
        --olcrtc-bin)
            [ "$#" -ge 2 ] && [ -n "$2" ] || die "Для --olcrtc-bin требуется значение."
            olcrtc_bin=$2
            shift
            ;;
        --*) die "Неизвестный аргумент. См. --help." ;;
        *)
            [ -z "$host" ] || die "Укажите один хост."
            host=$1
            ;;
    esac
    shift
done

[ -n "$host" ] || { usage >&2; exit 1; }
case "$arch" in amd64|arm64) ;; *) die "Поддерживаются amd64 и arm64." ;; esac
if [ "$upgrade" = false ]; then
    [ -n "$olcrtc_bin" ] && [ -x "$olcrtc_bin" ] || die "Укажите --olcrtc-bin с бинарником olcRTC для $arch."
    [ -n "${LANEDECK_BOT_TOKEN:-}" ] || die "Нужна переменная LANEDECK_BOT_TOKEN."
    [ -n "${LANEDECK_OWNER_ID:-}" ] || die "Нужна переменная LANEDECK_OWNER_ID."
    case "$LANEDECK_OWNER_ID" in *[!0-9]*) die "LANEDECK_OWNER_ID должен быть числом." ;; esac
fi

askpass=
cleanup() { [ -n "$askpass" ] && rm -f -- "$askpass"; }
trap cleanup 0
if [ -n "${LANEDECK_SSH_PASSWORD:-}" ]; then
    askpass=$(mktemp)
    printf '#!/bin/sh\nprintf "%%s\\n" "$LANEDECK_SSH_PASSWORD"\n' > "$askpass"
    chmod 700 "$askpass"
fi

ssh_options="-o BatchMode=yes -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
if [ -n "${LANEDECK_SSH_PASSWORD:-}" ]; then
    ssh_options="-o BatchMode=no -o ConnectTimeout=15 -o StrictHostKeyChecking=accept-new"
fi

run_ssh() {
    if [ -n "${LANEDECK_SSH_PASSWORD:-}" ]; then
        SSH_ASKPASS="$askpass" SSH_ASKPASS_REQUIRE=force setsid ssh $ssh_options "$@"
    else
        ssh $ssh_options "$@"
    fi
}

run_scp() {
    if [ -n "${LANEDECK_SSH_PASSWORD:-}" ]; then
        SSH_ASKPASS="$askpass" SSH_ASKPASS_REQUIRE=force setsid scp $ssh_options -p "$@"
    else
        scp $ssh_options -p "$@"
    fi
}

run_ssh "$host" true || die "SSH к $host недоступен. Выключите VPN на роутере или проверьте доступ."

work=$(mktemp -d)
trap 'cleanup; rm -rf -- "$work"' 0
tar -czf "$work/lanedeck.tgz" -C "$source_dir" \
    --exclude .venv --exclude .git --exclude __pycache__ --exclude .pytest_cache .
run_ssh "$host" 'rm -rf /root/lanedeck-install && install -d -m 0700 /root/lanedeck-install'
run_scp "$work/lanedeck.tgz" "$host:/root/lanedeck-install/lanedeck.tgz"
if [ "$upgrade" = false ]; then
    run_scp "$olcrtc_bin" "$host:/root/lanedeck-install/olcrtc"
fi

remote_script=$(cat <<'REMOTE'
set -eu
IFS= read -r mode
cd /root/lanedeck-install
rm -rf src
install -d src
tar xzf lanedeck.tgz -C src
cd src
if [ "$mode" = upgrade ]; then
    sh ./install.sh --upgrade
else
    IFS= read -r bot_token
    IFS= read -r bot_owner
    if [ "$mode" = no-bonding ]; then
        LANEDECK_INSTALL_TOKEN="$bot_token" LANEDECK_INSTALL_OWNER="$bot_owner" \
            sh ./install.sh --olcrtc-bin /root/lanedeck-install/olcrtc --no-bonding
    else
        IFS= read -r xray_url
        IFS= read -r xray_sha
        LANEDECK_INSTALL_TOKEN="$bot_token" LANEDECK_INSTALL_OWNER="$bot_owner" \
            sh ./install.sh --olcrtc-bin /root/lanedeck-install/olcrtc \
            --xray-url "$xray_url" --xray-sha256 "$xray_sha"
    fi
fi
systemctl status lanedeck.service --no-pager -l | head -12
REMOTE
)

if [ "$upgrade" = true ]; then
    printf '%s\nupgrade\n' "$remote_script" | run_ssh "$host" 'bash -s'
elif [ "$bonding" = false ]; then
    printf '%s\nno-bonding\n%s\n%s\n' "$remote_script" "$LANEDECK_BOT_TOKEN" "$LANEDECK_OWNER_ID" \
        | run_ssh "$host" 'bash -s'
else
    case "$arch" in
        amd64) archive=Xray-linux-64.zip ;;
        arm64) archive=Xray-linux-arm64-v8a.zip ;;
    esac
    xray_sha=$(curl -fsSL --max-time 60 \
        "https://github.com/XTLS/Xray-core/releases/latest/download/$archive.dgst" \
        | awk -F'= ' '/^SHA2-256=/ {print $2; exit}')
    [ -n "$xray_sha" ] || die "Не удалось получить SHA-256 официального архива Xray."
    printf '%s\nbonding\n%s\n%s\n%s\n%s\n' "$remote_script" \
        "$LANEDECK_BOT_TOKEN" "$LANEDECK_OWNER_ID" \
        "https://github.com/XTLS/Xray-core/releases/latest/download/$archive" "$xray_sha" \
        | run_ssh "$host" 'bash -s'
fi

printf 'Lanedeck установлен. Откройте личный чат с ботом и отправьте /start.\n'

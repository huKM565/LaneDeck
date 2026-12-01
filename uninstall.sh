#!/usr/bin/env bash
set -euo pipefail

root=${LANEDECK_UNINSTALL_ROOT:-}

die() {
    printf 'Lanedeck: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<'EOF'
Полное удаление Lanedeck (запустить от root):

  curl -fsSL https://raw.githubusercontent.com/huKM565/lanedeck/refs/heads/master/uninstall.sh | bash

  --yes               не спрашивать подтверждение

Бот снимает свои systemd-юниты и все свои файлы: /opt/lanedeck, /etc/lanedeck,
/var/lib/lanedeck, /etc/olcrtc/rooms, конфиги бондинга /etc/olcrtc/bondmux.yaml
и xray.json (каталог /etc/olcrtc удаляется, если он опустел). Бинарники
/usr/local/bin/olcrtc и xray удаляются только если их больше не использует ни
один systemd-юнит — так установка не сносит чужие ретрансляторы olcRTC.
EOF
}

yes=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --yes) yes=true ;;
        *) die "Неизвестный аргумент. См. --help." ;;
    esac
    shift
done

if [ -z "$root" ] && [ "$(id -u)" != 0 ]; then
    die "Запустите от root."
fi

if command -v flock >/dev/null; then
    install -d -m 0700 "$root/run/lanedeck" 2>/dev/null || true
    exec 9> "$root/run/lanedeck/install.lock"
    flock -n 9 || die "Идёт установка или удаление Lanedeck — дождитесь её завершения."
fi

unit_dir="$root/etc/systemd/system"
app_home="$root/opt/lanedeck"
config_dir="$root/etc/lanedeck"
state_dir="$root/var/lib/lanedeck"
olcrtc_dir="$root/etc/olcrtc"
run_dir="$root/run/lanedeck"
engine_dir="$root/usr/local/bin"

units=()
[ -f "$unit_dir/lanedeck-cert-renew.timer" ] && units+=(lanedeck-cert-renew.timer)
[ -f "$unit_dir/lanedeck-cert-renew.service" ] && units+=(lanedeck-cert-renew.service)
[ -f "$unit_dir/lanedeck.service" ] && units+=(lanedeck.service)
[ -f "$unit_dir/lanedeck-vless.service" ] && units+=(lanedeck-vless.service)
[ -f "$unit_dir/lanedeck-hysteria2.service" ] && units+=(lanedeck-hysteria2.service)
[ -f "$unit_dir/olcrtc-bondmux.service" ] && units+=(olcrtc-bondmux.service)
[ -f "$unit_dir/olcrtc-xray.service" ] && units+=(olcrtc-xray.service)
for path in "$unit_dir"/olcrtc-room-*.service; do
    [ -f "$path" ] && units+=("$(basename "$path")")
done
installed=false
if [ ${#units[@]} -gt 0 ] || [ -d "$app_home" ] || [ -d "$config_dir" ] || [ -d "$state_dir" ]; then
    installed=true
fi
if [ "$installed" = false ]; then
    printf 'Lanedeck не установлен.\n'
    exit 0
fi

printf 'Будет удалено:\n'
for unit in "${units[@]}"; do printf '  юнит %s\n' "$unit"; done
for dir in "$app_home" "$config_dir" "$state_dir" "$olcrtc_dir/rooms"; do
    [ -e "$dir" ] && printf '  %s\n' "$dir"
done
for name in olcrtc xray; do
    [ -e "$engine_dir/$name" ] && printf '  %s/%s (если его больше никто не использует)\n' "$engine_dir" "$name"
done
for name in bondmux.yaml xray.json; do
    [ -e "$olcrtc_dir/$name" ] && printf '  %s/%s\n' "$olcrtc_dir" "$name"
done

if [ "$yes" = false ]; then
    tty_in=/dev/stdin
    if [ ! -t 0 ] && [ -e /dev/tty ]; then
        tty_in=/dev/tty
    fi
    printf 'Продолжить? [y/N]: '
    IFS= read -r answer < "$tty_in"
    case "$answer" in
        y|Y|yes|YES|д|Д|да|ДА) ;;
        *) die "Отменено." ;;
    esac
fi

stop_timeout=${LANEDECK_UNINSTALL_STOP_TIMEOUT:-15}
[[ "$stop_timeout" =~ ^[1-9][0-9]*$ ]] || die "Время ожидания остановки должно быть положительным целым числом секунд."
command -v timeout >/dev/null || die "Для ограничения ожидания служб нужна команда timeout (coreutils)."

index=0
for unit in "${units[@]}"; do
    index=$((index + 1))
    printf '[%s/%s] Останавливаю %s...\n' "$index" "${#units[@]}" "$unit"
    if ! timeout --kill-after=2s "${stop_timeout}s" systemctl stop "$unit"; then
        printf 'Служба %s не остановилась вовремя. Завершаю её принудительно...\n' "$unit"
        timeout --kill-after=2s 5s systemctl kill --kill-who=all --signal=KILL "$unit" || true
        if ! timeout --kill-after=2s 5s systemctl stop "$unit"; then
            state=0
            timeout --kill-after=2s 5s systemctl is-active --quiet "$unit" || state=$?
            case "$state" in
                3|4) ;;
                *) die "Не удалось остановить $unit. Файлы и настройки оставлены на месте." ;;
            esac
        fi
    fi
done

for unit in "${units[@]}"; do
    printf 'Удаляю службу %s...\n' "$unit"
    timeout --kill-after=2s 10s systemctl disable "$unit" || true
    rm -f -- "$unit_dir/$unit"
done
timeout --kill-after=2s 10s systemctl daemon-reload || die "Не удалось обновить состояние systemd. Настройки оставлены на месте."

cleanup_module=
if [ -f "$app_home/app/lanedeck/cleanup.py" ]; then
    cleanup_module=lanedeck.cleanup
elif [ -f "$app_home/app/lanedeck/provision.py" ]; then
    cleanup_module=lanedeck.provision
fi
if [ -z "$root" ] && [ -n "$cleanup_module" ]; then
    printf 'Удаляю правила firewall, добавленные LaneDeck...\n'
    cleanup_python="$app_home/venv/bin/python"
    [ -x "$cleanup_python" ] || cleanup_python=python3
    (cd "$app_home/app" && timeout --kill-after=2s 60s "$cleanup_python" -m "$cleanup_module" --cleanup-firewall) \
        || die "Не удалось удалить правила LaneDeck. Файлы оставлены для повторной попытки."
fi

printf 'Удаляю файлы и настройки Lanedeck...\n'
rm -rf -- "$app_home" "$config_dir" "$state_dir" "$olcrtc_dir/rooms" "$run_dir"

for name in olcrtc xray; do
    binary="$engine_dir/$name"
    [ -e "$binary" ] || continue
    if grep -Rhs -- "$name" "$unit_dir" "$root/run/systemd/system" "$root/usr/lib/systemd/system" 2>/dev/null \
        | grep -F "ExecStart" | grep -F "/$name" | grep . >/dev/null; then
        printf 'Lanedeck: %s оставлен — на него ссылается другой юнит.\n' "$binary"
    else
        rm -f -- "$binary"
    fi
done

rm -f -- "$olcrtc_dir/bondmux.yaml" "$olcrtc_dir/xray.json"
rmdir -- "$olcrtc_dir" 2>/dev/null || true

printf 'Lanedeck удалён.\n'

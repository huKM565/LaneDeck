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
  --purge-olcrtc      удалить также /etc/olcrtc/bondmux.yaml, xray.json и каталог /etc/olcrtc, если он опустеет

Бот снимает свои systemd-юниты и все свои файлы: /opt/lanedeck, /etc/lanedeck,
/var/lib/lanedeck, /etc/olcrtc/rooms. Бинарники /usr/local/bin/olcrtc и xray
удаляются только если их больше не использует ни один systemd-юнит.
Конфиги бондинга /etc/olcrtc/bondmux.yaml и xray.json удаляются только с
--purge-olcrtc.
EOF
}

yes=false
purge=false
while [ "$#" -gt 0 ]; do
    case "$1" in
        -h|--help) usage; exit 0 ;;
        --yes) yes=true ;;
        --purge-olcrtc) purge=true ;;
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
[ -f "$unit_dir/lanedeck.service" ] && units+=(lanedeck.service)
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
[ "$purge" = true ] && printf '  %s/bondmux.yaml, xray.json\n' "$olcrtc_dir"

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

for unit in "${units[@]}"; do
    systemctl disable --now "$unit" >/dev/null 2>&1 || true
    rm -f -- "$unit_dir/$unit"
done
systemctl daemon-reload

rm -rf -- "$app_home" "$config_dir" "$state_dir" "$olcrtc_dir/rooms" "$run_dir"

for name in olcrtc xray; do
    binary="$engine_dir/$name"
    [ -e "$binary" ] || continue
    if grep -Rhs -- "$name" "$unit_dir" "$root/run/systemd/system" "$root/usr/lib/systemd/system" 2>/dev/null \
        | grep -F "ExecStart" | grep -F "/$name" | grep -q .; then
        printf 'Lanedeck: %s оставлен — на него ссылается другой юнит.\n' "$binary"
    else
        rm -f -- "$binary"
    fi
done

if [ "$purge" = true ]; then
    rm -f -- "$olcrtc_dir/bondmux.yaml" "$olcrtc_dir/xray.json"
    rmdir -- "$olcrtc_dir" 2>/dev/null || true
fi

printf 'Lanedeck удалён.\n'

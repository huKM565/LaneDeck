from collections import defaultdict
from time import time

from .models import Room

PROVIDERS = {"jitsi": "Jitsi", "vkcalls": "VK Calls", "salutejazz": "SaluteJazz"}


def render(name: str, secret: str, rooms: list[Room], bond_uuid: str | None,
           direct_links: list[str] | None = None) -> bytes:
    if not rooms and not direct_links:
        raise ValueError("В этом ключе пока нет подключений.")
    lines = [f"#name: {name}", f"#update: {int(time())}", ""]
    if bond_uuid:
        grouped = defaultdict(list)
        for room in rooms:
            grouped[room.platform, room.transport].append(room)
        for (platform, _), group in grouped.items():
            lines.extend([
                room_uri(group[0], secret),
                f"##name: {name} — {PROVIDERS[platform]} {len(group)}x",
                f"##group: {name}",
            ])
            if len(group) > 1:
                lines.append("##rooms: " + ", ".join(room.room_ref for room in group[1:]))
            lines.extend([
                f"##bond-vless: vless://{bond_uuid}@127.0.0.1:10000?security=none&encryption=none#VLESS",
                f"##bond-active: {len(group)}",
                "",
            ])
    if not bond_uuid:
        for room in rooms:
            lines.extend([room_uri(room, secret), f"##name: {room.name}", f"##group: {name}", ""])
    for link in direct_links or []:
        if any(char in link for char in "\r\n") or not link.startswith(("vless://", "hysteria2://")):
            raise ValueError("Недействительная ссылка прямого подключения.")
        lines.extend([link, f"##group: {name}", ""])
    return "\n".join(lines).encode()


def room_uri(room: Room, secret: str) -> str:
    return f"olcrtc://{room.platform}?{room.transport}@{room.room_ref}#{secret}"

from collections import defaultdict
from time import time
from urllib.parse import urlsplit

from .models import Room

PROVIDERS = {"jitsi": "Jitsi", "telemost": "Телемост", "vkcalls": "VK Calls"}


def instance_tag(reference: str) -> str:
    try:
        host = urlsplit(reference).hostname or ""
    except ValueError:
        return "Jitsi"
    for prefix in ("meet.", "jitsi.", "conf.", "web."):
        if host.startswith(prefix):
            host = host[len(prefix):]
    parts = host.split(".")
    if len(parts) > 1:
        parts = parts[:-1]
    return parts[0].title() if parts and parts[0] else "Jitsi"


def group_label(platform: str, group: list) -> str:
    if platform != "jitsi":
        return PROVIDERS[platform]
    tags = sorted({instance_tag(room.room_ref) for room in group})
    return "/".join(tags) if tags else "Jitsi"


def render(name: str, secret: str, rooms: list[Room], bond_uuid: str | None) -> bytes:
    if not rooms:
        raise ValueError("В этом ключе пока нет комнат.")
    lines = [f"#name: {name}", f"#update: {int(time())}", ""]
    if bond_uuid:
        grouped = defaultdict(list)
        for room in rooms:
            grouped[room.platform, room.transport].append(room)
        for (platform, _), group in grouped.items():
            lines.extend([
                room_uri(group[0], secret),
                f"##name: {name} — {group_label(platform, group)} {len(group)}x",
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
    return "\n".join(lines).encode()


def room_uri(room: Room, secret: str) -> str:
    return f"olcrtc://{room.platform}?{room.transport}@{room.room_ref}#{secret}"

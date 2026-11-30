import os
import secrets
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .models import AccessKey, DirectAccess, Room, Traffic

SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
    platform TEXT NOT NULL, room_ref TEXT NOT NULL, transport TEXT NOT NULL, stats_port INTEGER NOT NULL,
    running INTEGER NOT NULL DEFAULT 1, deleted INTEGER NOT NULL DEFAULT 0,
    last_link TEXT NOT NULL DEFAULT 'unknown', last_error TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS live_room_reference ON rooms(platform, room_ref) WHERE deleted = 0;
CREATE TABLE IF NOT EXISTS room_jobs (
    room_id INTEGER PRIMARY KEY REFERENCES rooms(id), action TEXT NOT NULL, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS access_keys (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE, secret TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL, revoked_at TEXT
);
CREATE TABLE IF NOT EXISTS key_rooms (
    key_id INTEGER NOT NULL REFERENCES access_keys(id), room_id INTEGER NOT NULL REFERENCES rooms(id),
    PRIMARY KEY (key_id, room_id)
);
CREATE INDEX IF NOT EXISTS key_rooms_by_room ON key_rooms(room_id, key_id);
CREATE TABLE IF NOT EXISTS keyring_operations (
    id INTEGER PRIMARY KEY, key_id INTEGER NOT NULL REFERENCES access_keys(id), kind TEXT NOT NULL,
    created_at TEXT NOT NULL, completed_at TEXT
);
CREATE TABLE IF NOT EXISTS keyring_pending (
    operation_id INTEGER NOT NULL REFERENCES keyring_operations(id), room_id INTEGER NOT NULL REFERENCES rooms(id),
    last_error TEXT NOT NULL DEFAULT '', PRIMARY KEY (operation_id, room_id)
);
CREATE INDEX IF NOT EXISTS keyring_pending_by_room ON keyring_pending(room_id, operation_id);
CREATE TABLE IF NOT EXISTS stats_seen (
    room_id INTEGER NOT NULL REFERENCES rooms(id), tag TEXT NOT NULL, instance_id TEXT NOT NULL,
    up INTEGER NOT NULL, down INTEGER NOT NULL, PRIMARY KEY (room_id, tag)
);
CREATE TABLE IF NOT EXISTS traffic_daily (
    room_id INTEGER NOT NULL REFERENCES rooms(id), tag TEXT NOT NULL, day TEXT NOT NULL,
    up INTEGER NOT NULL, down INTEGER NOT NULL, PRIMARY KEY (room_id, tag, day)
);
CREATE INDEX IF NOT EXISTS traffic_by_key ON traffic_daily(tag, room_id, day);
CREATE TABLE IF NOT EXISTS direct_access (
    key_id INTEGER NOT NULL REFERENCES access_keys(id), protocol TEXT NOT NULL,
    credential TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1,
    changed_revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key_id, protocol), CHECK (protocol IN ('vless', 'hysteria2'))
);
CREATE TABLE IF NOT EXISTS direct_state (
    protocol TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0,
    applied INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS direct_seen (
    protocol TEXT NOT NULL, key_id INTEGER NOT NULL REFERENCES access_keys(id),
    instance TEXT NOT NULL, up INTEGER NOT NULL, down INTEGER NOT NULL,
    PRIMARY KEY (protocol, key_id)
);
CREATE TABLE IF NOT EXISTS direct_daily (
    protocol TEXT NOT NULL, key_id INTEGER NOT NULL REFERENCES access_keys(id),
    day TEXT NOT NULL, up INTEGER NOT NULL, down INTEGER NOT NULL,
    PRIMARY KEY (protocol, key_id, day)
);
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def to_room(row: sqlite3.Row) -> Room:
    fields = dict(row)
    fields["running"] = bool(fields["running"])
    fields["deleted"] = bool(fields["deleted"])
    return Room(**fields)


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        path.chmod(0o600)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(direct_access)")}
        if "changed_revision" not in columns:
            with self.db:
                self.db.execute("ALTER TABLE direct_access ADD COLUMN changed_revision INTEGER NOT NULL DEFAULT 0")
                self.db.execute("""UPDATE direct_access SET changed_revision = COALESCE(
                                (SELECT revision FROM direct_state WHERE direct_state.protocol = direct_access.protocol), 0)""")
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO meta VALUES ('master_secret', ?)", (secrets.token_hex(32),),
            )

    def close(self) -> None:
        self.db.close()

    @property
    def master_secret(self) -> str:
        return self.db.execute("SELECT value FROM meta WHERE name = 'master_secret'").fetchone()[0]

    def rooms(self) -> list[Room]:
        return [to_room(row) for row in self.db.execute("SELECT * FROM rooms WHERE deleted = 0 ORDER BY id")]

    def room(self, room_id: int, *, include_deleted: bool = False) -> Room:
        row = self.db.execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if row is None or (not include_deleted and row["deleted"]):
            raise ValueError("Комната не найдена.")
        return to_room(row)

    def reserved_ports(self) -> set[int]:
        return {row[0] for row in self.db.execute(
            "SELECT stats_port FROM rooms WHERE deleted = 0 OR id IN (SELECT room_id FROM room_jobs)",
        )}

    def update_port(self, room_id: int, port: int) -> Room:
        with self.db:
            self.db.execute("UPDATE rooms SET stats_port = ? WHERE id = ?", (port, room_id))
        return self.room(room_id)

    def add_room(self, slug: str, name: str, platform: str, reference: str, transport: str, port: int) -> Room:
        try:
            with self.db:
                cursor = self.db.execute(
                    "INSERT INTO rooms (slug, name, platform, room_ref, transport, stats_port) VALUES (?, ?, ?, ?, ?, ?)",
                    (slug, name, platform, reference, transport, port),
                )
                room_id = cursor.lastrowid
                self._set_room_job(room_id, "create")
        except sqlite3.IntegrityError as exc:
            raise ValueError("Такая комната уже добавлена.") from exc
        return self.room(room_id)

    def _set_room_job(self, room_id: int, action: str) -> None:
        self.db.execute(
            """INSERT INTO room_jobs VALUES (?, ?, 1) ON CONFLICT(room_id) DO UPDATE
            SET action = excluded.action, version = room_jobs.version + 1""",
            (room_id, action),
        )

    def set_room_state(self, room_id: int, action: str) -> None:
        self.room(room_id)
        with self.db:
            self.db.execute(
                "UPDATE rooms SET running = ?, deleted = ?, last_link = 'unknown', last_error = '' WHERE id = ?",
                (action == "start", action == "delete", room_id),
            )
            self._set_room_job(room_id, action)

    def room_job(self, room_id: int) -> tuple[str, int] | None:
        row = self.db.execute("SELECT action, version FROM room_jobs WHERE room_id = ?", (room_id,)).fetchone()
        return (row["action"], row["version"]) if row else None

    def complete_room_job(self, room_id: int, version: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM room_jobs WHERE room_id = ? AND version = ?", (room_id, version))

    def set_link(self, room_id: int, link: str, error: str = "") -> None:
        with self.db:
            self.db.execute("UPDATE rooms SET last_link = ?, last_error = ? WHERE id = ?", (link, error, room_id))

    def keys(self) -> list[AccessKey]:
        return [AccessKey(**row) for row in self.db.execute("SELECT * FROM access_keys ORDER BY id")]

    def key(self, reference: int | str) -> AccessKey:
        row = self.db.execute(
            "SELECT * FROM access_keys WHERE id = ?" if isinstance(reference, int)
            else "SELECT * FROM access_keys WHERE name = ?",
            (reference,),
        ).fetchone()
        if row is None:
            raise ValueError("Ключ не найден.")
        return AccessKey(**row)

    def key_rooms(self, key_id: int) -> list[Room]:
        rows = self.db.execute(
            """SELECT rooms.* FROM rooms JOIN key_rooms ON rooms.id = key_rooms.room_id
            WHERE key_rooms.key_id = ? AND rooms.deleted = 0 ORDER BY rooms.id""",
            (key_id,),
        )
        return [to_room(row) for row in rows]

    def room_secrets(self, room_id: int) -> list[str]:
        rows = self.db.execute(
            """SELECT secret FROM access_keys JOIN key_rooms ON access_keys.id = key_rooms.key_id
            WHERE key_rooms.room_id = ? AND access_keys.revoked_at IS NULL ORDER BY access_keys.id""",
            (room_id,),
        )
        return [self.master_secret, *(row[0] for row in rows)]

    def _set_membership(self, key_id: int, room_ids: set[int]) -> None:
        self.db.execute("DELETE FROM key_rooms WHERE key_id = ?", (key_id,))
        self.db.executemany("INSERT INTO key_rooms VALUES (?, ?)", ((key_id, ident) for ident in sorted(room_ids)))

    def _queue_key(self, key_id: int, kind: str, room_ids: set[int]) -> None:
        if not room_ids:
            return
        cursor = self.db.execute(
            "INSERT INTO keyring_operations (key_id, kind, created_at) VALUES (?, ?, ?)",
            (key_id, kind, utc_now()),
        )
        self.db.executemany(
            "INSERT INTO keyring_pending (operation_id, room_id) VALUES (?, ?)",
            ((cursor.lastrowid, ident) for ident in sorted(room_ids)),
        )

    def create_key(self, name: str, room_ids: set[int], protocols: set[str] | None = None) -> AccessKey:
        self._validate_protocols(protocols or set())
        try:
            with self.db:
                cursor = self.db.execute(
                    "INSERT INTO access_keys (name, secret, created_at) VALUES (?, ?, ?)",
                    (name, secrets.token_hex(32), utc_now()),
                )
                key_id = cursor.lastrowid
                self._set_membership(key_id, room_ids)
                self._queue_key(key_id, "create", room_ids)
                self._replace_direct(key_id, protocols or set())
        except sqlite3.IntegrityError as exc:
            raise ValueError("Ключ с таким именем уже существует.") from exc
        return self.key(key_id)

    def replace_key_rooms(self, key_id: int, room_ids: set[int]) -> set[int]:
        if self.key(key_id).revoked_at is not None:
            raise ValueError("Ключ уже отозван.")
        previous = {row[0] for row in self.db.execute(
            """SELECT id FROM rooms JOIN key_rooms ON rooms.id = key_rooms.room_id
            WHERE key_rooms.key_id = ? AND (deleted = 0 OR id IN (SELECT room_id FROM room_jobs))""",
            (key_id,),
        )}
        changed = previous ^ room_ids
        if changed:
            with self.db:
                self._set_membership(key_id, room_ids)
                self._queue_key(key_id, "replace", changed)
        return changed

    def revoke_key(self, key_id: int) -> None:
        if self.key(key_id).revoked_at is not None:
            return
        rooms = {row[0] for row in self.db.execute(
            """SELECT id FROM rooms JOIN key_rooms ON rooms.id = key_rooms.room_id
            WHERE key_rooms.key_id = ? AND (deleted = 0 OR id IN (SELECT room_id FROM room_jobs))""",
            (key_id,),
        )}
        with self.db:
            self.db.execute("UPDATE access_keys SET revoked_at = ? WHERE id = ?", (utc_now(), key_id))
            self._queue_key(key_id, "revoke", rooms)
            for item in self.direct_access(key_id):
                revision = self._queue_direct(item.protocol)
                self.db.execute("UPDATE direct_access SET changed_revision = ? WHERE key_id = ? AND protocol = ?",
                                (revision, key_id, item.protocol))

    @staticmethod
    def _validate_protocols(protocols: set[str]) -> None:
        if protocols - {"vless", "hysteria2"}:
            raise ValueError("Выберите VLESS или Hysteria2.")

    def setting(self, name: str, default: str = "") -> str:
        row = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return row[0] if row else default

    def set_setting(self, name: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO meta VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value",
                            (name, value))

    def direct_access(self, key_id: int) -> list[DirectAccess]:
        self.key(key_id)
        return [DirectAccess(row["key_id"], row["protocol"], row["credential"], bool(row["enabled"]))
                for row in self.db.execute("SELECT * FROM direct_access WHERE key_id = ? AND enabled = 1 ORDER BY protocol DESC",
                                           (key_id,))]

    def protocol_users(self, protocol: str) -> list[DirectAccess]:
        return [DirectAccess(row["key_id"], row["protocol"], row["credential"])
                for row in self.db.execute(
                    """SELECT d.* FROM direct_access d JOIN access_keys k ON d.key_id = k.id
                    WHERE d.protocol = ? AND d.enabled = 1 AND k.revoked_at IS NULL ORDER BY d.key_id""", (protocol,))]

    def _queue_direct(self, protocol: str) -> int:
        self.db.execute("""INSERT INTO direct_state (protocol, revision) VALUES (?, 1)
                        ON CONFLICT(protocol) DO UPDATE SET revision = revision + 1, last_error = ''""", (protocol,))
        return self.db.execute("SELECT revision FROM direct_state WHERE protocol = ?", (protocol,)).fetchone()[0]

    def _replace_direct(self, key_id: int, protocols: set[str]) -> None:
        current = {item.protocol for item in self.direct_access(key_id)}
        for protocol in current ^ protocols:
            if protocol in protocols:
                credential = str(uuid4()) if protocol == "vless" else secrets.token_urlsafe(32)
                self.db.execute("""INSERT INTO direct_access (key_id, protocol, credential, enabled) VALUES (?, ?, ?, 1)
                                ON CONFLICT(key_id, protocol) DO UPDATE SET enabled = 1""",
                                (key_id, protocol, credential))
            else:
                self.db.execute("UPDATE direct_access SET enabled = 0 WHERE key_id = ? AND protocol = ?", (key_id, protocol))
            revision = self._queue_direct(protocol)
            self.db.execute("UPDATE direct_access SET changed_revision = ? WHERE key_id = ? AND protocol = ?",
                            (revision, key_id, protocol))

    def replace_direct(self, key_id: int, protocols: set[str]) -> None:
        self._validate_protocols(protocols)
        if self.key(key_id).revoked_at is not None:
            raise ValueError("Ключ уже отозван.")
        with self.db:
            self._replace_direct(key_id, protocols)

    def replace_key_access(self, key_id: int, room_ids: set[int], protocols: set[str]) -> None:
        self._validate_protocols(protocols)
        if self.key(key_id).revoked_at is not None:
            raise ValueError("Ключ уже отозван.")
        previous = {row[0] for row in self.db.execute(
            """SELECT id FROM rooms JOIN key_rooms ON rooms.id = key_rooms.room_id
            WHERE key_rooms.key_id = ? AND (deleted = 0 OR id IN (SELECT room_id FROM room_jobs))""", (key_id,))}
        # One transaction: a crash cannot save new rooms without the direct access change.
        with self.db:
            if previous != room_ids:
                self._set_membership(key_id, room_ids)
                self._queue_key(key_id, "replace", previous ^ room_ids)
            self._replace_direct(key_id, protocols)

    def direct_jobs(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM direct_state WHERE revision != applied ORDER BY protocol DESC")]

    def direct_states(self) -> list[dict]:
        return [dict(row) for row in self.db.execute("SELECT * FROM direct_state ORDER BY protocol")]

    def direct_pending(self, key_id: int) -> list[dict]:
        return [dict(row) for row in self.db.execute(
            """SELECT s.* FROM direct_state s JOIN direct_access d ON s.protocol = d.protocol
            JOIN access_keys k ON k.id = d.key_id WHERE d.key_id = ? AND s.revision != s.applied
            AND ((d.enabled = 1 AND k.revoked_at IS NULL) OR d.changed_revision > s.applied)
            ORDER BY s.protocol""", (key_id,))]

    def settle_direct(self, protocol: str, revision: int, error: str = "") -> None:
        with self.db:
            if error:
                self.db.execute("UPDATE direct_state SET last_error = ? WHERE protocol = ? AND revision = ?",
                                (error, protocol, revision))
            else:
                self.db.execute("UPDATE direct_state SET applied = ?, last_error = '' WHERE protocol = ? AND revision = ?",
                                (revision, protocol, revision))

    def retry_direct(self, protocol: str) -> None:
        with self.db:
            self._queue_direct(protocol)

    def record_direct_stats(self, protocol: str, instance: str, counters: dict[int, tuple[int, int]]) -> None:
        if not instance:
            return
        day = utc_now()[:10]
        with self.db:
            for key_id, (up, down) in counters.items():
                if any(type(n) is not int or not 0 <= n < 2**63 for n in (up, down)):
                    continue
                previous = self.db.execute("SELECT * FROM direct_seen WHERE protocol = ? AND key_id = ?",
                                           (protocol, key_id)).fetchone()
                old_up, old_down = (previous["up"], previous["down"]) if previous and previous["instance"] == instance else (0, 0)
                up, down = max(up, old_up), max(down, old_down)
                self.db.execute("""INSERT INTO direct_seen VALUES (?, ?, ?, ?, ?) ON CONFLICT(protocol, key_id)
                                DO UPDATE SET instance = excluded.instance, up = excluded.up, down = excluded.down""",
                                (protocol, key_id, instance, up, down))
                self.db.execute("""INSERT INTO direct_daily VALUES (?, ?, ?, ?, ?) ON CONFLICT(protocol, key_id, day)
                                DO UPDATE SET up = up + excluded.up, down = down + excluded.down""",
                                (protocol, key_id, day, up - old_up, down - old_down))

    def direct_traffic(self, key_id: int | None = None) -> Traffic:
        day = utc_now()[:10]
        query = """SELECT COALESCE(SUM(up), 0), COALESCE(SUM(down), 0),
                COALESCE(SUM(CASE WHEN day = ? THEN up END), 0),
                COALESCE(SUM(CASE WHEN day = ? THEN down END), 0) FROM direct_daily"""
        args: tuple = (day, day)
        if key_id is not None:
            query += " WHERE key_id = ?"
            args += (key_id,)
        return Traffic(*self.db.execute(query, args).fetchone())

    def pending_rooms(self, key_id: int | None = None) -> list[Room]:
        if key_id is None:
            rows = self.db.execute(
                """SELECT * FROM rooms WHERE id IN
                (SELECT room_id FROM keyring_pending UNION SELECT room_id FROM room_jobs) ORDER BY id""",
            )
        else:
            rows = self.db.execute(
                """SELECT * FROM rooms WHERE id IN
                (SELECT room_id FROM keyring_pending JOIN keyring_operations
                ON keyring_pending.operation_id = keyring_operations.id WHERE key_id = ?) ORDER BY id""",
                (key_id,),
            )
        return [to_room(row) for row in rows]

    def pending_operations(self, room_id: int) -> list[int]:
        return [row[0] for row in self.db.execute(
            "SELECT operation_id FROM keyring_pending WHERE room_id = ?", (room_id,),
        )]

    def settle(self, room_id: int, operation_ids: list[int], error: str = "") -> None:
        with self.db:
            if error:
                self.db.executemany(
                    "UPDATE keyring_pending SET last_error = ? WHERE room_id = ? AND operation_id = ?",
                    ((error, room_id, operation_id) for operation_id in operation_ids),
                )
                return
            self.db.executemany(
                "DELETE FROM keyring_pending WHERE room_id = ? AND operation_id = ?",
                ((room_id, operation_id) for operation_id in operation_ids),
            )
            self.db.executemany(
                """UPDATE keyring_operations SET completed_at = ? WHERE id = ? AND completed_at IS NULL
                AND NOT EXISTS (SELECT 1 FROM keyring_pending WHERE operation_id = keyring_operations.id)""",
                ((utc_now(), operation_id) for operation_id in operation_ids),
            )

    def record_stats(self, room_id: int, stats: dict) -> None:
        instance = stats.get("instance_id")
        keys = stats.get("keys")
        if not isinstance(instance, str) or not instance or not isinstance(keys, dict):
            return
        today = utc_now()[:10]
        entries = {tag: value for tag, value in keys.items() if isinstance(tag, str) and len(tag) == 16
                   and all(char in "0123456789abcdef" for char in tag)}
        entries[""] = stats.get("total")
        with self.db:
            for tag, value in entries.items():
                if isinstance(value, dict):
                    self._record_counter(room_id, tag, instance, today, value.get("up"), value.get("down"))

    def _record_counter(self, room_id: int, tag: str, instance: str, day: str, up: int, down: int) -> None:
        if any(type(value) is not int or not 0 <= value < 2**63 for value in (up, down)):
            return
        previous = self.db.execute(
            "SELECT instance_id, up, down FROM stats_seen WHERE room_id = ? AND tag = ?", (room_id, tag),
        ).fetchone()
        prev_up, prev_down = (previous["up"], previous["down"]) if previous and previous["instance_id"] == instance else (0, 0)
        up, down = max(up, prev_up), max(down, prev_down)
        self.db.execute(
            """INSERT INTO stats_seen VALUES (?, ?, ?, ?, ?) ON CONFLICT(room_id, tag) DO UPDATE
            SET instance_id = excluded.instance_id, up = excluded.up, down = excluded.down""",
            (room_id, tag, instance, up, down),
        )
        if up != prev_up or down != prev_down:
            self.db.execute(
                """INSERT INTO traffic_daily VALUES (?, ?, ?, ?, ?) ON CONFLICT(room_id, tag, day) DO UPDATE
                SET up = traffic_daily.up + excluded.up, down = traffic_daily.down + excluded.down""",
                (room_id, tag, day, up - prev_up, down - prev_down),
            )

    def traffic(self, tag: str = "", room_id: int | None = None) -> Traffic:
        today = utc_now()[:10]
        query = """SELECT COALESCE(SUM(up), 0), COALESCE(SUM(down), 0),
        COALESCE(SUM(CASE WHEN day = ? THEN up END), 0), COALESCE(SUM(CASE WHEN day = ? THEN down END), 0)
        FROM traffic_daily WHERE tag = ?"""
        parameters: tuple = (today, today, tag)
        if room_id is not None:
            query += " AND room_id = ?"
            parameters += (room_id,)
        return Traffic(*self.db.execute(query, parameters).fetchone())

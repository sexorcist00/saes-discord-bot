"""
Хранилище каллаутов: запросы в суд, прокуратуру и другие фракции из
фракционных Discord в Telegram-беседы фракции-адресата.

Фракция — это роль фракции на главном сервере САЕС (faction_role_id).
  • Фракции-отправители (LSPD, LSSD…): их Discord-серверы привязываются после
    верификации кодом лидера; на них стоит форма запроса.
  • Фракции-получатели (суд, прокуратура…): Discord у них нет, к ним привязываются
    Telegram-беседы по коду, который лидер получает на главном сервере.

Работает поверх общего подключения DatabaseOperations, как и запросник ролей.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import aiosqlite

from bot.utils.logger import get_logger

logger = get_logger("database.callouts")

CODE_KIND_GUILD = "guild"  # код верификации сервера фракции-отправителя
CODE_KIND_TG = "tg"        # код привязки Telegram-беседы фракции-получателя


SCHEMA = [
    # Верифицированные фракционные серверы и созданные ботом каналы
    """
    CREATE TABLE IF NOT EXISTS callout_guilds (
        guild_id INTEGER PRIMARY KEY,
        faction_role_id INTEGER NOT NULL,
        faction_name TEXT NOT NULL,
        verified_by INTEGER NOT NULL,
        verified_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        category_id INTEGER,
        requests_channel_id INTEGER,
        lounge_channel_id INTEGER,
        entry_message_id INTEGER,
        sender_role_ids TEXT NOT NULL DEFAULT '[]'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_callout_guilds_faction ON callout_guilds(faction_role_id)",
    # Одноразовые коды (верификация сервера и привязка беседы)
    """
    CREATE TABLE IF NOT EXISTS callout_codes (
        code TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK(kind IN ('guild', 'tg')),
        faction_role_id INTEGER NOT NULL,
        faction_name TEXT NOT NULL,
        created_by INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        expires_at TIMESTAMP NOT NULL
    )
    """,
    # Telegram-беседы фракций. У фракции может быть несколько бесед.
    """
    CREATE TABLE IF NOT EXISTS callout_chats (
        chat_id INTEGER PRIMARY KEY,
        faction_role_id INTEGER NOT NULL,
        faction_name TEXT,
        title TEXT,
        linked_by_tg INTEGER,
        linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_callout_chats_faction ON callout_chats(faction_role_id)",
    # Журнал отправленных запросов (и для кулдауна)
    """
    CREATE TABLE IF NOT EXISTS callout_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        target_role_id INTEGER NOT NULL,
        target_name TEXT NOT NULL,
        requester TEXT NOT NULL,
        need TEXT NOT NULL,
        description TEXT NOT NULL,
        contact TEXT NOT NULL,
        delivered INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_callout_requests_user ON callout_requests(user_id, created_at)",
]


# Колонки, добавленные после первого выката (досоздаются через ALTER TABLE)
ADDED_COLUMNS = {
    # thread_id — тема форума (мультифорумная беседа), куда идут запросы; NULL — общий чат
    "callout_chats": {"faction_name": "TEXT", "thread_id": "INTEGER", "thread_title": "TEXT"},
    "callout_guilds": {"sender_role_ids": "TEXT NOT NULL DEFAULT '[]'"},
}


async def create_schema(db: aiosqlite.Connection) -> None:
    """Создать таблицы каллаутов и догнать схему (вызывается из initialize_database)."""
    for sql in SCHEMA:
        await db.execute(sql)
    for table, columns in ADDED_COLUMNS.items():
        async with db.execute(f"PRAGMA table_info({table})") as cursor:
            existing = {row[1] for row in await cursor.fetchall()}
        for column, ddl in columns.items():
            if column not in existing:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
                logger.info(f"{table}: добавлена колонка {column}")


def _ids(raw: Optional[str]) -> List[int]:
    if not raw:
        return []
    try:
        return [int(x) for x in json.loads(raw)]
    except (ValueError, TypeError, json.JSONDecodeError):
        return []


@dataclass
class CalloutGuild:
    guild_id: int
    faction_role_id: int
    faction_name: str
    verified_by: int
    category_id: Optional[int] = None
    requests_channel_id: Optional[int] = None
    lounge_channel_id: Optional[int] = None
    entry_message_id: Optional[int] = None
    # Роли этого сервера, с которыми можно отправлять запросы (пусто — никто)
    sender_role_ids: List[int] = field(default_factory=list)

    @classmethod
    def from_row(cls, row) -> "CalloutGuild":
        return cls(
            guild_id=row["guild_id"],
            faction_role_id=row["faction_role_id"],
            faction_name=row["faction_name"],
            verified_by=row["verified_by"],
            category_id=row["category_id"],
            requests_channel_id=row["requests_channel_id"],
            lounge_channel_id=row["lounge_channel_id"],
            entry_message_id=row["entry_message_id"],
            sender_role_ids=_ids(row["sender_role_ids"]),
        )


@dataclass
class CalloutCode:
    code: str
    kind: str
    faction_role_id: int
    faction_name: str
    created_by: int


GUILD_CHANNEL_FIELDS = {"category_id", "requests_channel_id", "lounge_channel_id", "entry_message_id"}


class CalloutsRepository:
    """CRUD каллаутов поверх DatabaseOperations (общее подключение и lock)."""

    def __init__(self, db_ops):
        self._ops = db_ops

    async def _execute(self, query: str, params: tuple = ()) -> aiosqlite.Cursor:
        return await self._ops._execute(query, params)

    async def _one(self, query: str, params: tuple = ()):
        return await self._ops._fetchone(query, params)

    async def _all(self, query: str, params: tuple = ()):
        return await self._ops._fetchall(query, params)

    # ───────────────────────────── Коды ─────────────────────────────

    async def create_code(self, *, code: str, kind: str, faction_role_id: int, faction_name: str,
                          created_by: int, ttl_seconds: int) -> None:
        """
        Сохранить новый код. Прежние неиспользованные коды того же вида для той
        же фракции гасятся — действует только последний выданный.
        """
        await self._execute(
            "DELETE FROM callout_codes WHERE expires_at <= datetime('now') "
            "OR (kind = ? AND faction_role_id = ?)",
            (kind, faction_role_id),
        )
        await self._execute(
            "INSERT INTO callout_codes (code, kind, faction_role_id, faction_name, created_by, expires_at) "
            "VALUES (?, ?, ?, ?, ?, datetime('now', ?))",
            (code, kind, faction_role_id, faction_name, created_by, f"{int(ttl_seconds):+d} seconds"),
        )

    async def consume_code(self, code: str, kind: str) -> Optional[CalloutCode]:
        """
        Погасить код и вернуть его данные. Неизвестный, просроченный или чужого
        вида код — None. Гашение атомарно: один код срабатывает один раз.
        """
        row = await self._one(
            "SELECT * FROM callout_codes WHERE code = ? AND kind = ? AND expires_at > datetime('now')",
            (code, kind),
        )
        if row is None:
            return None
        # Удаление решает гонку: код достаётся тому, чей DELETE его снял
        cursor = await self._execute("DELETE FROM callout_codes WHERE code = ?", (code,))
        if cursor.rowcount != 1:
            return None
        return CalloutCode(
            code=row["code"], kind=row["kind"], faction_role_id=row["faction_role_id"],
            faction_name=row["faction_name"], created_by=row["created_by"],
        )

    # ─────────────────────── Фракционные серверы ───────────────────────

    async def get_guild(self, guild_id: int) -> Optional[CalloutGuild]:
        row = await self._one("SELECT * FROM callout_guilds WHERE guild_id = ?", (guild_id,))
        return CalloutGuild.from_row(row) if row else None

    async def forget_guild(self, guild_id: int) -> bool:
        """Отвязать сервер фракции (бот вышел с него). Беседы Telegram адресатов не трогаются."""
        cursor = await self._execute("DELETE FROM callout_guilds WHERE guild_id = ?", (guild_id,))
        return cursor.rowcount > 0

    async def verify_guild(self, guild_id: int, faction_role_id: int, faction_name: str,
                           verified_by: int) -> CalloutGuild:
        """Привязать сервер к фракции. Повторная верификация меняет фракцию, каналы сохраняет."""
        await self._execute(
            """
            INSERT INTO callout_guilds (guild_id, faction_role_id, faction_name, verified_by)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                faction_role_id = excluded.faction_role_id,
                faction_name = excluded.faction_name,
                verified_by = excluded.verified_by,
                verified_at = CURRENT_TIMESTAMP
            """,
            (guild_id, faction_role_id, faction_name, verified_by),
        )
        return await self.get_guild(guild_id)

    async def update_guild_channels(self, guild_id: int, **fields: Any) -> None:
        unknown = set(fields) - GUILD_CHANNEL_FIELDS
        if unknown:
            raise ValueError(f"Неизвестные поля: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self._execute(
            f"UPDATE callout_guilds SET {assignments} WHERE guild_id = ?",
            (*fields.values(), guild_id),
        )

    async def set_sender_roles(self, guild_id: int, role_ids: List[int]) -> None:
        await self._execute(
            "UPDATE callout_guilds SET sender_role_ids = ? WHERE guild_id = ?",
            (json.dumps(sorted(set(int(r) for r in role_ids))), guild_id),
        )

    async def list_guilds(self) -> List[CalloutGuild]:
        rows = await self._all("SELECT * FROM callout_guilds")
        return [CalloutGuild.from_row(r) for r in rows]

    # ─────────────────────────── Беседы TG ───────────────────────────

    async def link_chat(self, chat_id: int, faction_role_id: int, faction_name: str,
                        title: Optional[str], linked_by_tg: Optional[int]) -> None:
        """Привязать беседу к фракции (перепривязка к другой фракции — замена)."""
        await self._execute(
            """
            INSERT INTO callout_chats (chat_id, faction_role_id, faction_name, title, linked_by_tg)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                faction_role_id = excluded.faction_role_id,
                faction_name = excluded.faction_name,
                title = excluded.title,
                linked_by_tg = excluded.linked_by_tg,
                linked_at = CURRENT_TIMESTAMP
            """,
            (chat_id, faction_role_id, faction_name, title, linked_by_tg),
        )

    async def set_chat_thread(self, chat_id: int, thread_id: Optional[int],
                              thread_title: Optional[str]) -> bool:
        """Тема форума для запросов беседы (None — общий чат / General)."""
        cursor = await self._execute(
            "UPDATE callout_chats SET thread_id = ?, thread_title = ? WHERE chat_id = ?",
            (thread_id, thread_title if thread_id else None, chat_id),
        )
        return cursor.rowcount > 0

    async def unlink_chat(self, chat_id: int) -> bool:
        cursor = await self._execute("DELETE FROM callout_chats WHERE chat_id = ?", (chat_id,))
        return cursor.rowcount > 0

    async def migrate_chat(self, old_chat_id: int, new_chat_id: int) -> None:
        """Группа стала супергруппой: у беседы новый chat_id."""
        await self._execute(
            "UPDATE OR REPLACE callout_chats SET chat_id = ? WHERE chat_id = ?",
            (new_chat_id, old_chat_id),
        )

    async def update_chat_title(self, chat_id: int, title: Optional[str]) -> None:
        await self._execute("UPDATE callout_chats SET title = ? WHERE chat_id = ?", (title, chat_id))

    async def get_chat(self, chat_id: int) -> Optional[Dict[str, Any]]:
        row = await self._one("SELECT * FROM callout_chats WHERE chat_id = ?", (chat_id,))
        return dict(row) if row else None

    async def list_chats(self, faction_role_id: int) -> List[Dict[str, Any]]:
        rows = await self._all(
            "SELECT * FROM callout_chats WHERE faction_role_id = ? ORDER BY linked_at", (faction_role_id,)
        )
        return [dict(r) for r in rows]

    async def list_chats_of(self, faction_role_ids: List[int]) -> List[Dict[str, Any]]:
        """Беседы нескольких фракций (для /callout chats у лидера или администратора)."""
        if not faction_role_ids:
            return []
        marks = ",".join("?" for _ in faction_role_ids)
        rows = await self._all(
            f"SELECT * FROM callout_chats WHERE faction_role_id IN ({marks}) "
            "ORDER BY faction_name, linked_at",
            tuple(faction_role_ids),
        )
        return [dict(r) for r in rows]

    async def list_targets(self) -> List[Dict[str, Any]]:
        """
        Фракции, которым можно отправить запрос: есть хотя бы одна беседа.
        Имя — из последней привязанной беседы (название роли на момент выдачи кода).
        """
        rows = await self._all(
            """
            SELECT c.faction_role_id AS faction_role_id,
                   COUNT(*) AS chats,
                   (SELECT c2.faction_name FROM callout_chats c2
                     WHERE c2.faction_role_id = c.faction_role_id AND c2.faction_name IS NOT NULL
                     ORDER BY c2.linked_at DESC LIMIT 1) AS faction_name
            FROM callout_chats c
            GROUP BY c.faction_role_id
            """
        )
        targets = [dict(r) for r in rows if r["faction_name"]]
        targets.sort(key=lambda t: t["faction_name"].lower())
        return targets

    # ─────────────────────────── Запросы ───────────────────────────

    async def record_request(self, *, guild_id: int, user_id: int, target_role_id: int,
                             target_name: str, requester: str, need: str, description: str,
                             contact: str) -> int:
        cursor = await self._execute(
            """
            INSERT INTO callout_requests
                (guild_id, user_id, target_role_id, target_name, requester, need, description, contact)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, target_role_id, target_name, requester, need, description, contact),
        )
        return cursor.lastrowid

    async def set_delivered(self, request_id: int, delivered: int) -> None:
        await self._execute(
            "UPDATE callout_requests SET delivered = ? WHERE id = ?", (delivered, request_id)
        )

    async def last_request_age_seconds(self, user_id: int) -> Optional[float]:
        """
        Сколько секунд прошло с последнего доставленного запроса игрока (с любого
        сервера). Недоставленный запрос кулдаун не запускает.
        """
        row = await self._one(
            "SELECT (julianday('now') - julianday(MAX(created_at))) * 86400 AS age "
            "FROM callout_requests WHERE user_id = ? AND delivered > 0",
            (user_id,),
        )
        if row is None or row["age"] is None:
            return None
        return float(row["age"])

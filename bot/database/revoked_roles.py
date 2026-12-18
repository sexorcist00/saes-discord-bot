"""
Роли, снятые на фракционных серверах, потому что игрока нет в Discord САЕС.

Хранятся, чтобы вернуть их автоматически, когда игрок (снова) зайдёт на САЕС.
Одна строка на пару (игрок, фракционный сервер).

  • выход с САЕС — запись живёт bot.role_restore_days (по умолчанию 30 дней);
  • массовая чистка (/saes_sweep) — запись бессрочная (permanent = 1).

notice_thread_id — приватная ветка с уведомлением, если ЛС не дошло;
бот удаляет её, когда возвращает роли.
"""

from __future__ import annotations

import json
from typing import Dict, List, Optional

import aiosqlite

CREATE_REVOKED_ROLES_TABLE = """
    CREATE TABLE IF NOT EXISTS saes_revoked_roles (
        user_id INTEGER NOT NULL,
        guild_id INTEGER NOT NULL,
        role_ids TEXT NOT NULL,
        revoked_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        permanent INTEGER NOT NULL DEFAULT 0,
        notice_thread_id INTEGER,
        PRIMARY KEY (user_id, guild_id)
    )
"""

# Колонки, добавленные после первой версии таблицы
ADDED_COLUMNS = {
    "permanent": "INTEGER NOT NULL DEFAULT 0",
    "notice_thread_id": "INTEGER",
}


async def create_schema(db: aiosqlite.Connection) -> None:
    await db.execute(CREATE_REVOKED_ROLES_TABLE)
    cursor = await db.execute("PRAGMA table_info(saes_revoked_roles)")
    existing = {row[1] for row in await cursor.fetchall()}
    for column, ddl in ADDED_COLUMNS.items():
        if column not in existing:
            await db.execute(f"ALTER TABLE saes_revoked_roles ADD COLUMN {column} {ddl}")


def _age(days: int) -> str:
    return f"-{int(days)} days"


class RevokedRolesRepository:
    def __init__(self, db_ops):
        self._ops = db_ops

    async def save(self, user_id: int, guild_id: int, role_ids: List[int], *,
                   keep_days: int, permanent: bool = False) -> None:
        """
        Запомнить снятые роли. Невозвращённые роли прошлого раза объединяются
        с новыми; бессрочная запись остаётся бессрочной, ветка сохраняется.
        """
        row = await self._ops._fetchone(
            "SELECT role_ids, permanent, notice_thread_id FROM saes_revoked_roles "
            "WHERE user_id = ? AND guild_id = ? AND (permanent = 1 OR revoked_at >= datetime('now', ?))",
            (user_id, guild_id, _age(keep_days)),
        )
        merged = sorted(set(json.loads(row["role_ids"]) if row else []) | {int(r) for r in role_ids})
        await self._ops._execute(
            "INSERT OR REPLACE INTO saes_revoked_roles "
            "(user_id, guild_id, role_ids, revoked_at, permanent, notice_thread_id) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP, ?, ?)",
            (user_id, guild_id, json.dumps(merged),
             1 if permanent or (row and row["permanent"]) else 0,
             row["notice_thread_id"] if row else None),
        )

    async def pending(self, user_id: int, *, keep_days: int) -> Dict[int, List[int]]:
        """Невозвращённые роли игрока по серверам (просроченные удаляются)."""
        await self.purge_expired(keep_days)
        rows = await self._ops._fetchall(
            "SELECT guild_id, role_ids FROM saes_revoked_roles WHERE user_id = ?", (user_id,)
        )
        return {r["guild_id"]: json.loads(r["role_ids"]) for r in rows}

    async def set_thread(self, user_id: int, guild_id: int, thread_id: int) -> None:
        await self._ops._execute(
            "UPDATE saes_revoked_roles SET notice_thread_id = ? WHERE user_id = ? AND guild_id = ?",
            (thread_id, user_id, guild_id),
        )

    async def get_thread(self, user_id: int, guild_id: int) -> Optional[int]:
        row = await self._ops._fetchone(
            "SELECT notice_thread_id FROM saes_revoked_roles WHERE user_id = ? AND guild_id = ?",
            (user_id, guild_id),
        )
        return row["notice_thread_id"] if row else None

    async def forget(self, user_id: int, guild_id: int) -> None:
        await self._ops._execute(
            "DELETE FROM saes_revoked_roles WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
        )

    async def forget_guild(self, guild_id: int) -> int:
        """Бот вышел с сервера: вернуть там роли уже нельзя — записи удаляются."""
        cursor = await self._ops._execute("DELETE FROM saes_revoked_roles WHERE guild_id = ?", (guild_id,))
        return getattr(cursor, "rowcount", 0) or 0

    async def purge_expired(self, keep_days: int) -> None:
        await self._ops._execute(
            "DELETE FROM saes_revoked_roles WHERE permanent = 0 AND revoked_at < datetime('now', ?)",
            (_age(keep_days),),
        )

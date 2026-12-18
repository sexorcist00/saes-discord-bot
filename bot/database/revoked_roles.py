"""
Роли, снятые на фракционных серверах из-за выхода игрока с Discord САЕС.

Хранятся, чтобы вернуть их автоматически, если игрок вернётся на САЕС
в пределах срока (bot.role_restore_days, по умолчанию 30 дней).
Одна строка на пару (игрок, фракционный сервер).
"""

from __future__ import annotations

import json
from typing import Dict, List

import aiosqlite

CREATE_REVOKED_ROLES_TABLE = """
    CREATE TABLE IF NOT EXISTS saes_revoked_roles (
        user_id INTEGER NOT NULL,
        guild_id INTEGER NOT NULL,
        role_ids TEXT NOT NULL,
        revoked_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, guild_id)
    )
"""


async def create_schema(db: aiosqlite.Connection) -> None:
    await db.execute(CREATE_REVOKED_ROLES_TABLE)


def _age(days: int) -> str:
    return f"-{int(days)} days"


class RevokedRolesRepository:
    def __init__(self, db_ops):
        self._ops = db_ops

    async def save(self, user_id: int, guild_id: int, role_ids: List[int], *, keep_days: int) -> None:
        """
        Запомнить снятые роли. Если игрок уже выходил недавно и роли ещё не
        вернулись — объединяем списки, чтобы ничего не потерять.
        """
        row = await self._ops._fetchone(
            "SELECT role_ids FROM saes_revoked_roles WHERE user_id = ? AND guild_id = ? "
            "AND revoked_at >= datetime('now', ?)",
            (user_id, guild_id, _age(keep_days)),
        )
        merged = sorted(set(json.loads(row["role_ids"]) if row else []) | {int(r) for r in role_ids})
        await self._ops._execute(
            "INSERT OR REPLACE INTO saes_revoked_roles (user_id, guild_id, role_ids, revoked_at) "
            "VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (user_id, guild_id, json.dumps(merged)),
        )

    async def pending(self, user_id: int, *, keep_days: int) -> Dict[int, List[int]]:
        """Невозвращённые роли игрока по серверам (просроченные удаляются)."""
        await self.purge_expired(keep_days)
        rows = await self._ops._fetchall(
            "SELECT guild_id, role_ids FROM saes_revoked_roles WHERE user_id = ?", (user_id,)
        )
        return {r["guild_id"]: json.loads(r["role_ids"]) for r in rows}

    async def forget(self, user_id: int, guild_id: int) -> None:
        await self._ops._execute(
            "DELETE FROM saes_revoked_roles WHERE user_id = ? AND guild_id = ?", (user_id, guild_id)
        )

    async def purge_expired(self, keep_days: int) -> None:
        await self._ops._execute(
            "DELETE FROM saes_revoked_roles WHERE revoked_at < datetime('now', ?)", (_age(keep_days),)
        )

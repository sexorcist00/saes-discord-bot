"""
Хранилище запросника ролей фракций (порт role-manager из lspdmanager2 на SQLite).

Каждый фракционный Discord — отдельный «тенант»: все таблицы несут guild_id,
поэтому пресеты, категории, причины отказа и настройки у фракций свои.

Работает поверх общего подключения DatabaseOperations (тот же файл SQLite,
та же блокировка записи), но держит свою схему и свой набор методов, чтобы не
раздувать operations.py.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import aiosqlite

from bot.utils.logger import get_logger

logger = get_logger("database.faction_requests")


# ─────────────────────────────── Схема ───────────────────────────────

SCHEMA = [
    # Настройки запросника на фракционном сервере (заполняются через /faction setup)
    """
    CREATE TABLE IF NOT EXISTS faction_settings (
        guild_id INTEGER PRIMARY KEY,
        enabled INTEGER NOT NULL DEFAULT 1,
        button_channel_id INTEGER,
        button_message_id INTEGER,
        review_channel_id INTEGER,
        reviewer_role_ids TEXT NOT NULL DEFAULT '[]',
        manager_role_ids TEXT NOT NULL DEFAULT '[]',
        base_role_id INTEGER,
        forum_label TEXT,
        cooldown_minutes INTEGER NOT NULL DEFAULT 10,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # Заявки. message_id — сообщение заявки в канале проверки.
    """
    CREATE TABLE IF NOT EXISTS role_requests (
        message_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        channel_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        ic_nickname TEXT,
        ooc_nickname TEXT,
        requested_roles TEXT,
        forum_account TEXT,
        category_id INTEGER,
        snapshot TEXT,
        embed TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'pending'
            CHECK(status IN ('pending', 'approved', 'rejected', 'deleted')),
        finished_by INTEGER,
        applied_preset_id INTEGER,
        reject_reason TEXT,
        nickname_changed INTEGER NOT NULL DEFAULT 0,
        applied_nickname TEXT,
        outcome_note TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP,
        last_reminder_at TIMESTAMP,
        reminder_count INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_role_requests_guild_status ON role_requests(guild_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_role_requests_user ON role_requests(guild_id, user_id, created_at)",
    # Категории пресетов: корневые = отделы (могут нести department_role_id), подкатегории
    """
    CREATE TABLE IF NOT EXISTS preset_categories (
        category_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        parent_id INTEGER,
        emoji TEXT,
        department_role_id INTEGER,
        created_by INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_preset_categories_guild ON preset_categories(guild_id, parent_id)",
    # Пресеты ролей
    """
    CREATE TABLE IF NOT EXISTS role_presets (
        preset_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        role_ids TEXT NOT NULL DEFAULT '[]',
        description TEXT,
        emoji TEXT,
        category_id INTEGER,
        group_role_id INTEGER,
        sort_order INTEGER,
        created_by INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_role_presets_guild ON role_presets(guild_id, category_id)",
    # Причины отказа (с необязательным текстом ЛС)
    """
    CREATE TABLE IF NOT EXISTS reject_reasons (
        reason_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        reason_text TEXT NOT NULL,
        dm_template TEXT,
        created_by INTEGER NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_reject_reasons_guild ON reject_reasons(guild_id)",
    # Журнал изменений пресетов
    """
    CREATE TABLE IF NOT EXISTS preset_audit (
        audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
        guild_id INTEGER NOT NULL,
        preset_id INTEGER,
        preset_name TEXT NOT NULL,
        action TEXT NOT NULL,
        performed_by INTEGER NOT NULL,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        old_value TEXT,
        new_value TEXT,
        details TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_preset_audit_guild ON preset_audit(guild_id, timestamp)",
]

DEFAULT_REJECT_REASONS = [
    "Никнейм не по формату",
    "Не указан Discord в профиле форума",
    "Профиль форума не найден",
    "Недостаточно информации",
]

DEFAULT_FORUM_LABEL = "Форумный аккаунт фракции"


# Колонки, добавленные после первой версии (карточки на Components V2).
# Для БД, созданных первой версией запросника, досоздаются через ALTER TABLE.
# Колонка embed осталась от первой версии и больше не используется.
ROLE_REQUESTS_ADDED_COLUMNS = {
    "category_id": "INTEGER",
    "snapshot": "TEXT",
    "applied_nickname": "TEXT",
    "outcome_note": "TEXT",
}


async def create_schema(db: aiosqlite.Connection) -> None:
    """Создать таблицы запросника и догнать схему (вызывается из initialize_database)."""
    for sql in SCHEMA:
        await db.execute(sql)
    async with db.execute("PRAGMA table_info(role_requests)") as cursor:
        existing = {row[1] for row in await cursor.fetchall()}
    for column, ddl in ROLE_REQUESTS_ADDED_COLUMNS.items():
        if column not in existing:
            await db.execute(f"ALTER TABLE role_requests ADD COLUMN {column} {ddl}")
            logger.info(f"role_requests: добавлена колонка {column}")


# ─────────────────────────────── Модели ───────────────────────────────


def _ids(raw: Optional[str]) -> List[int]:
    if not raw:
        return []
    try:
        return [int(x) for x in json.loads(raw)]
    except (ValueError, TypeError, json.JSONDecodeError):
        return []


@dataclass
class FactionSettings:
    guild_id: int
    enabled: bool = True
    button_channel_id: Optional[int] = None
    button_message_id: Optional[int] = None
    review_channel_id: Optional[int] = None
    reviewer_role_ids: List[int] = field(default_factory=list)
    manager_role_ids: List[int] = field(default_factory=list)
    base_role_id: Optional[int] = None
    forum_label: Optional[str] = None
    cooldown_minutes: int = 10

    @property
    def is_ready(self) -> bool:
        """Можно ли принимать заявки: включено и есть канал проверки."""
        return self.enabled and self.review_channel_id is not None

    @property
    def forum_label_text(self) -> str:
        return (self.forum_label or DEFAULT_FORUM_LABEL)[:45]

    @classmethod
    def from_row(cls, row) -> "FactionSettings":
        return cls(
            guild_id=row["guild_id"],
            enabled=bool(row["enabled"]),
            button_channel_id=row["button_channel_id"],
            button_message_id=row["button_message_id"],
            review_channel_id=row["review_channel_id"],
            reviewer_role_ids=_ids(row["reviewer_role_ids"]),
            manager_role_ids=_ids(row["manager_role_ids"]),
            base_role_id=row["base_role_id"],
            forum_label=row["forum_label"],
            cooldown_minutes=int(row["cooldown_minutes"]),
        )


def _request_dict(row) -> Dict[str, Any]:
    d = dict(row)
    try:
        d["snapshot"] = json.loads(d.get("snapshot") or "{}")
    except (TypeError, json.JSONDecodeError):
        d["snapshot"] = {}
    d.pop("embed", None)
    return d


def _preset_dict(row) -> Dict[str, Any]:
    d = dict(row)
    d["role_ids"] = _ids(d.get("role_ids"))
    return d


SETTINGS_FIELDS = {
    "enabled", "button_channel_id", "button_message_id", "review_channel_id",
    "reviewer_role_ids", "manager_role_ids", "base_role_id", "forum_label",
    "cooldown_minutes",
}


class FactionRequestsRepository:
    """CRUD запросника поверх DatabaseOperations (общее подключение и lock)."""

    def __init__(self, db_ops):
        self._ops = db_ops

    # Тонкие обёртки над общим подключением
    async def _execute(self, query: str, params: tuple = ()) -> aiosqlite.Cursor:
        return await self._ops._execute(query, params)

    async def _one(self, query: str, params: tuple = ()):
        return await self._ops._fetchone(query, params)

    async def _all(self, query: str, params: tuple = ()):
        return await self._ops._fetchall(query, params)

    # ───────────────────────── Настройки фракции ─────────────────────────

    async def get_settings(self, guild_id: int) -> Optional[FactionSettings]:
        row = await self._one("SELECT * FROM faction_settings WHERE guild_id = ?", (guild_id,))
        return FactionSettings.from_row(row) if row else None

    async def get_or_create_settings(self, guild_id: int) -> FactionSettings:
        settings = await self.get_settings(guild_id)
        if settings:
            return settings
        await self._execute(
            "INSERT OR IGNORE INTO faction_settings (guild_id) VALUES (?)", (guild_id,)
        )
        await self.seed_default_reasons(guild_id)
        return await self.get_settings(guild_id)

    async def update_settings(self, guild_id: int, **fields) -> FactionSettings:
        unknown = set(fields) - SETTINGS_FIELDS
        if unknown:
            raise ValueError(f"Неизвестные поля настроек: {unknown}")
        await self.get_or_create_settings(guild_id)
        if fields:
            values = []
            for key, value in fields.items():
                if key in ("reviewer_role_ids", "manager_role_ids"):
                    value = json.dumps([int(v) for v in (value or [])])
                elif key == "enabled":
                    value = 1 if value else 0
                values.append(value)
            assignments = ", ".join(f"{k} = ?" for k in fields)
            await self._execute(
                f"UPDATE faction_settings SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                f"WHERE guild_id = ?",
                (*values, guild_id),
            )
        return await self.get_settings(guild_id)

    async def list_settings(self) -> List[FactionSettings]:
        rows = await self._all("SELECT * FROM faction_settings")
        return [FactionSettings.from_row(r) for r in rows]

    # ───────────────────────────── Заявки ─────────────────────────────

    async def create_request(
        self,
        *,
        message_id: int,
        guild_id: int,
        channel_id: int,
        user_id: int,
        ic_nickname: str,
        ooc_nickname: str,
        requested_roles: str,
        forum_account: str,
        category_id: Optional[int] = None,
        snapshot: Optional[dict] = None,
    ) -> None:
        """
        snapshot — данные игрока на момент подачи (аватар, даты, роли), чтобы
        карточку можно было перерисовать в любой момент одинаково.
        """
        await self._execute(
            """
            INSERT INTO role_requests (
                message_id, guild_id, channel_id, user_id, ic_nickname, ooc_nickname,
                requested_roles, forum_account, category_id, snapshot, embed, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 'pending', CURRENT_TIMESTAMP)
            """,
            (message_id, guild_id, channel_id, user_id, ic_nickname, ooc_nickname,
             requested_roles, forum_account, category_id,
             json.dumps(snapshot or {}, ensure_ascii=False)),
        )

    async def get_request(self, message_id: int) -> Optional[Dict[str, Any]]:
        row = await self._one("SELECT * FROM role_requests WHERE message_id = ?", (message_id,))
        return _request_dict(row) if row else None

    async def finish_request(
        self,
        message_id: int,
        *,
        status: str,
        finished_by: int,
        reject_reason: Optional[str] = None,
        applied_preset_id: Optional[int] = None,
        outcome_note: Optional[str] = None,
    ) -> bool:
        """
        Атомарно закрыть заявку. Возвращает False, если заявка уже не pending
        (её успел обработать другой проверяющий) — тогда ничего делать нельзя.
        """
        if status not in ("approved", "rejected"):
            raise ValueError(f"Недопустимый статус закрытия: {status}")
        cursor = await self._execute(
            """
            UPDATE role_requests
            SET status = ?, finished_by = ?, finished_at = CURRENT_TIMESTAMP,
                reject_reason = ?, applied_preset_id = ?, outcome_note = ?
            WHERE message_id = ? AND status = 'pending'
            """,
            (status, finished_by, reject_reason, applied_preset_id, outcome_note, message_id),
        )
        return cursor.rowcount == 1

    async def reopen_request(self, message_id: int) -> None:
        """Вернуть заявку в pending (если выдача ролей сорвалась целиком)."""
        await self._execute(
            """
            UPDATE role_requests
            SET status = 'pending', finished_by = NULL, finished_at = NULL,
                applied_preset_id = NULL, reject_reason = NULL, outcome_note = NULL
            WHERE message_id = ?
            """,
            (message_id,),
        )

    async def mark_request_deleted(self, message_id: int) -> None:
        await self._execute(
            "UPDATE role_requests SET status = 'deleted' WHERE message_id = ? AND status = 'pending'",
            (message_id,),
        )

    async def mark_guild_requests_deleted(self, guild_id: int) -> int:
        """Бот вышел с сервера: все его открытые заявки закрываются как deleted."""
        cursor = await self._execute(
            "UPDATE role_requests SET status = 'deleted' WHERE guild_id = ? AND status = 'pending'",
            (guild_id,),
        )
        return cursor.rowcount

    async def mark_channel_requests_deleted(self, channel_id: int) -> int:
        """Канал проверки удалён: все его открытые заявки закрываются как deleted."""
        cursor = await self._execute(
            "UPDATE role_requests SET status = 'deleted' WHERE channel_id = ? AND status = 'pending'",
            (channel_id,),
        )
        return cursor.rowcount

    async def set_outcome_note(self, message_id: int, note: Optional[str]) -> None:
        await self._execute(
            "UPDATE role_requests SET outcome_note = ? WHERE message_id = ?", (note, message_id)
        )

    async def set_applied_nickname(self, message_id: int, nickname: str) -> None:
        await self._execute(
            "UPDATE role_requests SET nickname_changed = 1, applied_nickname = ? WHERE message_id = ?",
            (nickname, message_id),
        )

    async def get_last_request_age_seconds(self, guild_id: int, user_id: int) -> Optional[float]:
        row = await self._one(
            """
            SELECT (julianday('now') - julianday(created_at)) * 86400.0 AS age
            FROM role_requests WHERE guild_id = ? AND user_id = ?
            ORDER BY created_at DESC LIMIT 1
            """,
            (guild_id, user_id),
        )
        return float(row["age"]) if row and row["age"] is not None else None

    async def has_pending_request(self, guild_id: int, user_id: int) -> Optional[int]:
        row = await self._one(
            "SELECT message_id FROM role_requests WHERE guild_id = ? AND user_id = ? "
            "AND status = 'pending' ORDER BY created_at DESC LIMIT 1",
            (guild_id, user_id),
        )
        return row["message_id"] if row else None

    async def get_requests_by_user(self, guild_id: int, user_id: int, limit: int = 10) -> List[Dict]:
        rows = await self._all(
            "SELECT * FROM role_requests WHERE guild_id = ? AND user_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (guild_id, user_id, limit),
        )
        return [_request_dict(r) for r in rows]

    async def get_pending_for_reminder(self, min_age_hours: float) -> List[Dict]:
        rows = await self._all(
            """
            SELECT *, (julianday('now') - julianday(created_at)) * 24.0 AS age_hours
            FROM role_requests
            WHERE status = 'pending'
              AND (julianday('now') - julianday(created_at)) * 24.0 >= ?
            ORDER BY created_at
            """,
            (min_age_hours,),
        )
        return [_request_dict(r) for r in rows]

    async def mark_reminded(self, message_id: int) -> None:
        await self._execute(
            "UPDATE role_requests SET reminder_count = reminder_count + 1, "
            "last_reminder_at = CURRENT_TIMESTAMP WHERE message_id = ?",
            (message_id,),
        )

    async def get_request_stats(self, guild_id: int, days: int = 30) -> Dict[str, Any]:
        row = await self._one(
            """
            SELECT
                SUM(status = 'pending')  AS pending,
                SUM(status = 'approved') AS approved,
                SUM(status = 'rejected') AS rejected,
                COUNT(*) AS total
            FROM role_requests
            WHERE guild_id = ? AND created_at >= datetime('now', ?)
            """,
            (guild_id, f"-{int(days)} days"),
        )
        top = await self._all(
            """
            SELECT finished_by, COUNT(*) AS cnt FROM role_requests
            WHERE guild_id = ? AND finished_by IS NOT NULL
              AND created_at >= datetime('now', ?)
            GROUP BY finished_by ORDER BY cnt DESC LIMIT 5
            """,
            (guild_id, f"-{int(days)} days"),
        )
        return {
            "pending": row["pending"] or 0,
            "approved": row["approved"] or 0,
            "rejected": row["rejected"] or 0,
            "total": row["total"] or 0,
            "top_reviewers": [(r["finished_by"], r["cnt"]) for r in top],
        }

    # ─────────────────────────── Категории ───────────────────────────

    async def get_category(self, guild_id: int, category_id: int) -> Optional[Dict]:
        row = await self._one(
            "SELECT * FROM preset_categories WHERE guild_id = ? AND category_id = ?",
            (guild_id, category_id),
        )
        return dict(row) if row else None

    async def list_categories(self, guild_id: int, parent_id: Optional[int]) -> List[Dict]:
        if parent_id is None:
            rows = await self._all(
                "SELECT * FROM preset_categories WHERE guild_id = ? AND parent_id IS NULL "
                "ORDER BY name COLLATE NOCASE",
                (guild_id,),
            )
        else:
            rows = await self._all(
                "SELECT * FROM preset_categories WHERE guild_id = ? AND parent_id = ? "
                "ORDER BY name COLLATE NOCASE",
                (guild_id, parent_id),
            )
        return [dict(r) for r in rows]

    async def list_all_categories(self, guild_id: int) -> List[Dict]:
        rows = await self._all(
            "SELECT * FROM preset_categories WHERE guild_id = ? ORDER BY name COLLATE NOCASE",
            (guild_id,),
        )
        return [dict(r) for r in rows]

    async def create_category(
        self,
        guild_id: int,
        *,
        name: str,
        parent_id: Optional[int],
        emoji: Optional[str],
        department_role_id: Optional[int],
        created_by: int,
    ) -> int:
        if parent_id is not None:
            parent = await self.get_category(guild_id, parent_id)
            if parent is None:
                raise ValueError("Родительская категория не найдена")
            if parent["parent_id"] is not None:
                raise ValueError("Допускается только два уровня категорий")
        cursor = await self._execute(
            "INSERT INTO preset_categories (guild_id, name, parent_id, emoji, department_role_id, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (guild_id, name, parent_id, emoji, department_role_id, created_by),
        )
        return cursor.lastrowid

    async def update_category(self, guild_id: int, category_id: int, **fields) -> None:
        allowed = {"name", "emoji", "department_role_id"}
        if set(fields) - allowed:
            raise ValueError(f"Недопустимые поля категории: {set(fields) - allowed}")
        if not fields:
            return
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self._execute(
            f"UPDATE preset_categories SET {assignments} WHERE guild_id = ? AND category_id = ?",
            (*fields.values(), guild_id, category_id),
        )

    async def delete_category(self, guild_id: int, category_id: int) -> int:
        """
        Удалить категорию вместе с подкатегориями и их пресетами.
        Возвращает число удалённых пресетов.
        """
        ids = [category_id] + [c["category_id"] for c in await self.list_categories(guild_id, category_id)]
        placeholders = ",".join("?" * len(ids))
        count_row = await self._one(
            f"SELECT COUNT(*) AS n FROM role_presets WHERE guild_id = ? AND category_id IN ({placeholders})",
            (guild_id, *ids),
        )
        await self._ops.execute_transaction([
            (f"DELETE FROM role_presets WHERE guild_id = ? AND category_id IN ({placeholders})", (guild_id, *ids)),
            (f"DELETE FROM preset_categories WHERE guild_id = ? AND category_id IN ({placeholders})", (guild_id, *ids)),
        ])
        return count_row["n"] if count_row else 0

    async def get_department_role_id(self, guild_id: int, category_id: Optional[int]) -> Optional[int]:
        """Роль отдела: у корневой категории — своя, у подкатегории — родителя."""
        if category_id is None:
            return None
        cat = await self.get_category(guild_id, category_id)
        if cat is None:
            return None
        if cat["parent_id"] is not None:
            parent = await self.get_category(guild_id, cat["parent_id"])
            return parent["department_role_id"] if parent else None
        return cat["department_role_id"]

    async def category_path(self, guild_id: int, category_id: Optional[int]) -> str:
        if category_id is None:
            return ""
        cat = await self.get_category(guild_id, category_id)
        if cat is None:
            return ""
        if cat["parent_id"] is not None:
            parent = await self.get_category(guild_id, cat["parent_id"])
            if parent:
                return f"{parent['name']} → {cat['name']}"
        return cat["name"]

    # ──────────────────────────── Пресеты ────────────────────────────

    async def get_preset(self, guild_id: int, preset_id: int) -> Optional[Dict]:
        row = await self._one(
            "SELECT * FROM role_presets WHERE guild_id = ? AND preset_id = ?", (guild_id, preset_id)
        )
        return _preset_dict(row) if row else None

    async def find_preset_by_name(self, guild_id: int, name: str) -> List[Dict]:
        rows = await self._all(
            "SELECT * FROM role_presets WHERE guild_id = ? AND name = ? COLLATE NOCASE",
            (guild_id, name),
        )
        return [_preset_dict(r) for r in rows]

    async def list_presets(self, guild_id: int, category_id: Optional[int]) -> List[Dict]:
        if category_id is None:
            rows = await self._all(
                "SELECT * FROM role_presets WHERE guild_id = ? AND category_id IS NULL "
                "ORDER BY sort_order IS NULL, sort_order, name COLLATE NOCASE",
                (guild_id,),
            )
        else:
            rows = await self._all(
                "SELECT * FROM role_presets WHERE guild_id = ? AND category_id = ? "
                "ORDER BY sort_order IS NULL, sort_order, name COLLATE NOCASE",
                (guild_id, category_id),
            )
        return [_preset_dict(r) for r in rows]

    async def list_all_presets(self, guild_id: int) -> List[Dict]:
        rows = await self._all(
            "SELECT * FROM role_presets WHERE guild_id = ? ORDER BY name COLLATE NOCASE", (guild_id,)
        )
        return [_preset_dict(r) for r in rows]

    async def _preset_name_taken(
        self, guild_id: int, name: str, category_id: Optional[int], exclude_id: Optional[int] = None
    ) -> bool:
        row = await self._one(
            "SELECT preset_id FROM role_presets WHERE guild_id = ? AND name = ? COLLATE NOCASE "
            "AND category_id IS ? AND preset_id IS NOT ?",
            (guild_id, name, category_id, exclude_id),
        )
        return row is not None

    async def create_preset(
        self,
        guild_id: int,
        *,
        name: str,
        role_ids: List[int],
        created_by: int,
        description: Optional[str] = None,
        emoji: Optional[str] = None,
        category_id: Optional[int] = None,
        group_role_id: Optional[int] = None,
        sort_order: Optional[int] = None,
    ) -> int:
        if await self._preset_name_taken(guild_id, name, category_id):
            raise ValueError(f"Пресет «{name}» уже есть в этой категории")
        cursor = await self._execute(
            """
            INSERT INTO role_presets (guild_id, name, role_ids, description, emoji, category_id,
                                      group_role_id, sort_order, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, name, json.dumps([int(r) for r in role_ids]), description, emoji,
             category_id, group_role_id, sort_order, created_by),
        )
        preset_id = cursor.lastrowid
        await self.log_preset_action(
            guild_id, preset_id, name, "create", created_by,
            new_value={"role_ids": role_ids, "category_id": category_id,
                       "group_role_id": group_role_id, "description": description},
        )
        return preset_id

    async def update_preset(self, guild_id: int, preset_id: int, performed_by: int, **fields) -> None:
        allowed = {"name", "role_ids", "description", "emoji", "category_id", "group_role_id", "sort_order"}
        if set(fields) - allowed:
            raise ValueError(f"Недопустимые поля пресета: {set(fields) - allowed}")
        old = await self.get_preset(guild_id, preset_id)
        if old is None:
            raise ValueError("Пресет не найден")
        name = fields.get("name", old["name"])
        category_id = fields.get("category_id", old["category_id"])
        if ("name" in fields or "category_id" in fields) and await self._preset_name_taken(
            guild_id, name, category_id, exclude_id=preset_id
        ):
            raise ValueError(f"Пресет «{name}» уже есть в этой категории")
        if not fields:
            return
        values = [json.dumps([int(r) for r in v]) if k == "role_ids" else v for k, v in fields.items()]
        assignments = ", ".join(f"{k} = ?" for k in fields)
        await self._execute(
            f"UPDATE role_presets SET {assignments} WHERE guild_id = ? AND preset_id = ?",
            (*values, guild_id, preset_id),
        )
        await self.log_preset_action(
            guild_id, preset_id, name, "update", performed_by,
            old_value={k: old.get(k) for k in fields},
            new_value=dict(fields),
        )

    async def delete_preset(self, guild_id: int, preset_id: int, performed_by: int) -> Optional[Dict]:
        preset = await self.get_preset(guild_id, preset_id)
        if preset is None:
            return None
        await self._execute(
            "DELETE FROM role_presets WHERE guild_id = ? AND preset_id = ?", (guild_id, preset_id)
        )
        await self.log_preset_action(
            guild_id, preset_id, preset["name"], "delete", performed_by,
            old_value={"role_ids": preset["role_ids"], "category_id": preset["category_id"]},
        )
        return preset

    async def log_preset_action(
        self,
        guild_id: int,
        preset_id: Optional[int],
        preset_name: str,
        action: str,
        performed_by: int,
        *,
        old_value: Optional[dict] = None,
        new_value: Optional[dict] = None,
        details: Optional[str] = None,
    ) -> None:
        await self._execute(
            """
            INSERT INTO preset_audit (guild_id, preset_id, preset_name, action, performed_by,
                                      old_value, new_value, details)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (guild_id, preset_id, preset_name, action, performed_by,
             json.dumps(old_value, ensure_ascii=False) if old_value is not None else None,
             json.dumps(new_value, ensure_ascii=False) if new_value is not None else None,
             details),
        )

    async def get_preset_history(
        self, guild_id: int, preset_name: Optional[str] = None, limit: int = 15
    ) -> List[Dict]:
        if preset_name:
            rows = await self._all(
                "SELECT * FROM preset_audit WHERE guild_id = ? AND preset_name = ? COLLATE NOCASE "
                "ORDER BY audit_id DESC LIMIT ?",
                (guild_id, preset_name, limit),
            )
        else:
            rows = await self._all(
                "SELECT * FROM preset_audit WHERE guild_id = ? ORDER BY audit_id DESC LIMIT ?",
                (guild_id, limit),
            )
        return [dict(r) for r in rows]

    # ───────────────────────── Причины отказа ─────────────────────────

    async def seed_default_reasons(self, guild_id: int) -> None:
        row = await self._one("SELECT COUNT(*) AS n FROM reject_reasons WHERE guild_id = ?", (guild_id,))
        if row and row["n"]:
            return
        await self._ops.execute_transaction([
            ("INSERT INTO reject_reasons (guild_id, reason_text, created_by) VALUES (?, ?, 0)",
             (guild_id, text))
            for text in DEFAULT_REJECT_REASONS
        ])

    async def list_reasons(self, guild_id: int) -> List[Dict]:
        rows = await self._all(
            "SELECT * FROM reject_reasons WHERE guild_id = ? ORDER BY reason_id", (guild_id,)
        )
        return [dict(r) for r in rows]

    async def get_reason(self, guild_id: int, reason_id: int) -> Optional[Dict]:
        row = await self._one(
            "SELECT * FROM reject_reasons WHERE guild_id = ? AND reason_id = ?", (guild_id, reason_id)
        )
        return dict(row) if row else None

    async def create_reason(
        self, guild_id: int, *, reason_text: str, dm_template: Optional[str], created_by: int
    ) -> int:
        cursor = await self._execute(
            "INSERT INTO reject_reasons (guild_id, reason_text, dm_template, created_by) VALUES (?, ?, ?, ?)",
            (guild_id, reason_text, dm_template, created_by),
        )
        return cursor.lastrowid

    async def update_reason(
        self, guild_id: int, reason_id: int, *, reason_text: str, dm_template: Optional[str]
    ) -> None:
        await self._execute(
            "UPDATE reject_reasons SET reason_text = ?, dm_template = ? WHERE guild_id = ? AND reason_id = ?",
            (reason_text, dm_template, guild_id, reason_id),
        )

    async def delete_reason(self, guild_id: int, reason_id: int) -> None:
        await self._execute(
            "DELETE FROM reject_reasons WHERE guild_id = ? AND reason_id = ?", (guild_id, reason_id)
        )

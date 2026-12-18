"""
Чистая логика каллаутов (без Discord/Telegram I/O): коды, права лидера,
текст запроса для Telegram, разбор команд Telegram.
"""

from __future__ import annotations

import html
import re
import secrets
from dataclasses import dataclass
from typing import Iterable, List, Optional, Sequence

# Без похожих символов (0/O, 1/I/L), чтобы код легко переписать руками
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 8

# Лимиты полей формы (Discord ограничивает и сам, здесь — для текста в TG)
REQUESTER_MAX = 100
NEED_MAX = 200
DESCRIPTION_MAX = 1500
CONTACT_MAX = 100


def generate_code() -> str:
    """Код вида ABCD-EFGH."""
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return f"{raw[:4]}-{raw[4:]}"


def normalize_code(text: Optional[str]) -> Optional[str]:
    """
    Привести введённый код к виду ABCD-EFGH: регистр, пробелы и дефисы не важны.
    Не похожее на код — None.
    """
    raw = re.sub(r"[\s\-_]", "", (text or "")).upper()
    if len(raw) != CODE_LENGTH or any(ch not in CODE_ALPHABET for ch in raw):
        return None
    return f"{raw[:4]}-{raw[4:]}"


# ─────────────────────────── Лидеры фракций ───────────────────────────


@dataclass(frozen=True)
class FactionRole:
    role_id: int
    name: str


def leader_factions(member_role_ids: Iterable[int], *, is_admin: bool,
                    leader_role_ids: Sequence[int],
                    faction_roles: Sequence[FactionRole]) -> List[FactionRole]:
    """
    Фракции, на которые участник главного сервера может получить код верификации.

    Лидер (есть одна из leader_role_ids) — фракции, роли которых у него есть.
    Администратор главного сервера — любая настроенная фракция.
    """
    if is_admin:
        return list(faction_roles)
    have = set(member_role_ids)
    if not have.intersection(leader_role_ids):
        return []
    return [f for f in faction_roles if f.role_id in have]


# ─────────────────────────── Текст запроса ───────────────────────────


def _e(text: Optional[str]) -> str:
    return html.escape((text or "").strip(), quote=False)


def format_callout(*, discord_username: str, display_name: Optional[str], guild_name: str,
                   target_name: str, requester: str, need: str, description: str,
                   contact: str) -> str:
    """
    Сообщение для Telegram (parse_mode=HTML): «Discord-юз автора — текст формы».
    Юз в <code>, чтобы Telegram не превратил его в ссылку на чужой TG-аккаунт.
    """
    who = f"<code>{_e(discord_username)}</code>"
    if display_name and display_name.strip() and display_name.strip() != discord_username:
        who += f" ({_e(display_name)})"
    lines = [
        f"<b>Запрос в {_e(target_name)}</b>",
        f"{who} — Discord, сервер «{_e(guild_name)}»",
        "",
        f"<b>Я:</b> {_e(requester)}",
        f"<b>Требуется:</b> {_e(need)}",
        f"<b>Ситуация:</b>\n{_e(description)}",
        f"<b>Связь:</b> {_e(contact)}",
    ]
    return "\n".join(lines)


# ─────────────────────────── Команды Telegram ───────────────────────────


@dataclass(frozen=True)
class TgCommand:
    name: str
    args: str


_COMMAND_RE = re.compile(r"^/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]{3,64}))?(?:\s+(.*))?$", re.S)


def parse_tg_command(text: Optional[str], bot_username: Optional[str]) -> Optional[TgCommand]:
    """
    Разобрать «/cmd арг» или «/cmd@bot арг». Команда другому боту — None.
    """
    match = _COMMAND_RE.match((text or "").strip())
    if not match:
        return None
    name, mention, args = match.group(1), match.group(2), match.group(3)
    if mention and bot_username and mention.lower() != bot_username.lower():
        return None
    return TgCommand(name=name.lower(), args=(args or "").strip())

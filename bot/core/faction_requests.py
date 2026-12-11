"""
Доменная логика запросника ролей фракций: права, состав ролей пресета,
выдача ролей, эмодзи, карточка заявки.

Здесь нет UI — только чистые функции и операции над discord-объектами,
чтобы их можно было покрыть тестами без живого Discord.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable, List, Optional, Sequence, Union

import discord

from bot.core.permissions import can_manage_role
from bot.database.faction_requests import FactionSettings
from bot.utils.logger import get_logger

logger = get_logger("core.faction_requests")

# Названия полей карточки заявки (по ним же читаем данные обратно)
FIELD_IC = "Игровой никнейм"
FIELD_OOC = "OOC никнейм"
FIELD_FORUM = "Форумный аккаунт"
FIELD_ROLES = "Запрашиваемые роли"
FIELD_NICK = "📝 Никнейм"
FIELD_JOINED = "🚪 На сервере с"
FIELD_CREATED = "📅 Аккаунт создан"
FIELD_CURRENT_ROLES = "Текущие роли"

NICK_UNCHANGED = "Не изменялся"
NICK_CHANGED = "Изменён проверяющим"

MAX_NICK_LENGTH = 32  # лимит Discord на никнейм


# ─────────────────────────────── Права ───────────────────────────────


def _has_any_role(member: discord.Member, role_ids: Iterable[int]) -> bool:
    wanted = set(role_ids)
    return bool(wanted) and any(r.id in wanted for r in getattr(member, "roles", []))


def _is_admin(member: discord.Member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and perms.administrator:
        return True
    guild = getattr(member, "guild", None)
    return guild is not None and getattr(guild, "owner_id", None) == member.id


def is_manager(settings: Optional[FactionSettings], member: discord.Member) -> bool:
    """Управление настройками, пресетами, категориями и причинами отказа."""
    if _is_admin(member):
        return True
    return settings is not None and _has_any_role(member, settings.manager_role_ids)


def is_reviewer(settings: Optional[FactionSettings], member: discord.Member) -> bool:
    """Обработка заявок. Руководители запросника — тоже проверяющие."""
    if is_manager(settings, member):
        return True
    return settings is not None and _has_any_role(member, settings.reviewer_role_ids)


# ─────────────────────────── Состав ролей ───────────────────────────


def compose_preset_roles(
    *,
    base_role_id: Optional[int],
    department_role_id: Optional[int],
    group_role_id: Optional[int],
    preset_role_ids: Sequence[int],
) -> List[int]:
    """
    Итоговый список ролей для выдачи по пресету, без дублей, в порядке:
    базовая роль фракции → роль отдела → групповая роль → роли пресета.
    """
    ordered = [base_role_id, department_role_id, group_role_id, *preset_role_ids]
    seen = set()
    result = []
    for rid in ordered:
        if rid and rid not in seen:
            seen.add(rid)
            result.append(int(rid))
    return result


@dataclass
class GrantResult:
    granted: List[discord.Role] = field(default_factory=list)
    already_had: List[discord.Role] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)

    @property
    def any_success(self) -> bool:
        return bool(self.granted or self.already_had)


async def grant_roles(
    guild: discord.Guild,
    member: discord.Member,
    role_ids: Sequence[int],
    *,
    reason: str,
) -> GrantResult:
    """
    Выдать роли одним запросом к Discord. Роли, которые бот выдать не может
    (нет на сервере, выше роли бота, managed), заранее отсеиваются в failed.
    """
    result = GrantResult()
    bot_member = guild.me
    to_add: List[discord.Role] = []
    member_role_ids = {r.id for r in member.roles}

    for rid in role_ids:
        role = guild.get_role(rid)
        if role is None:
            result.failed.append(f"ID {rid} (роль не найдена)")
            continue
        if role.id in member_role_ids:
            result.already_had.append(role)
            continue
        if bot_member is None or not await can_manage_role(bot_member, role):
            result.failed.append(f"{role.name} (нет прав у бота)")
            continue
        to_add.append(role)

    if to_add:
        try:
            await member.add_roles(*to_add, reason=reason[:512])
            result.granted.extend(to_add)
        except discord.Forbidden:
            result.failed.extend(f"{r.name} (нет прав у бота)" for r in to_add)
        except discord.HTTPException as e:
            logger.error(f"Ошибка выдачи ролей {member.id} на {guild.id}: {e}")
            result.failed.extend(f"{r.name} (ошибка Discord)" for r in to_add)

    return result


# ─────────────────────────────── Эмодзи ───────────────────────────────

_CUSTOM_EMOJI_RE = re.compile(r"<(a)?:(\w+):(\d+)>")


def parse_emoji(
    emoji_str: Optional[str], guild: Optional[discord.Guild] = None
) -> Union[discord.PartialEmoji, str, None]:
    """
    Строка эмодзи из БД → объект для SelectOption/Button.
    Форматы: юникод «🚔», полный «<:name:id>»/«<a:name:id>», голый ID (ищется на сервере).
    """
    if not emoji_str or not emoji_str.strip():
        return None
    emoji_str = emoji_str.strip()
    m = _CUSTOM_EMOJI_RE.fullmatch(emoji_str)
    if m:
        return discord.PartialEmoji(name=m.group(2), id=int(m.group(3)), animated=m.group(1) == "a")
    if emoji_str.isdigit():
        if guild is not None:
            emoji = discord.utils.get(guild.emojis, id=int(emoji_str))
            if emoji:
                return discord.PartialEmoji(name=emoji.name, id=emoji.id, animated=emoji.animated)
        return None
    if len(emoji_str) <= 8 and not emoji_str.isascii():
        return emoji_str
    return None


def normalize_emoji(emoji_str: Optional[str], guild: Optional[discord.Guild]) -> Optional[str]:
    """
    Привести ввод к форме хранения. Возвращает None для пустого ввода.
    Бросает ValueError, если эмодзи распознать нельзя.
    """
    if not emoji_str or not emoji_str.strip():
        return None
    emoji_str = emoji_str.strip()
    parsed = parse_emoji(emoji_str, guild)
    if parsed is None:
        raise ValueError(
            "Эмодзи не распознан: укажите юникод-эмодзи, <:имя:id> или ID эмодзи этого сервера"
        )
    if isinstance(parsed, discord.PartialEmoji):
        prefix = "a" if parsed.animated else ""
        return f"<{prefix}:{parsed.name}:{parsed.id}>"
    return parsed


def parse_role_id(raw: Optional[str], guild: Optional[discord.Guild] = None) -> Optional[int]:
    """«<@&123>», «123» или пусто → ID роли. ValueError, если роли нет на сервере."""
    if raw is None or not raw.strip():
        return None
    m = re.fullmatch(r"<@&(\d+)>|(\d+)", raw.strip())
    if not m:
        raise ValueError(f"Не похоже на роль: {raw!r}")
    rid = int(m.group(1) or m.group(2))
    if guild is not None and guild.get_role(rid) is None:
        raise ValueError(f"Роль {rid} не найдена на сервере")
    return rid


# ─────────────────────────── Карточка заявки ───────────────────────────


def build_nickname(ic: str, ooc: str) -> str:
    """Никнейм вида «IC Nick (OOC)» с учётом лимита Discord в 32 символа."""
    ic, ooc = ic.strip(), ooc.strip()
    nick = f"{ic} ({ooc})"
    if len(nick) <= MAX_NICK_LENGTH:
        return nick
    # Сокращаем IC-часть, сохраняя OOC (он нужен для опознания игрока)
    room = MAX_NICK_LENGTH - len(ooc) - 3
    if room >= 4:
        return f"{ic[: room - 1]}… ({ooc})"
    return nick[:MAX_NICK_LENGTH]


def build_request_embed(
    *,
    user: Union[discord.Member, discord.User],
    member: Optional[discord.Member],
    ic_nickname: str,
    ooc_nickname: str,
    requested_roles: str,
    forum_account: str,
    forum_label: str,
) -> discord.Embed:
    embed = discord.Embed(
        title="Новый запрос ролей",
        description=f"**От {user.mention}** (ID: `{user.id}`)",
        color=discord.Color.blue(),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(
        name=user.display_name,
        icon_url=user.display_avatar.url,
        url=f"https://discord.com/users/{user.id}",
    )
    embed.add_field(name=FIELD_IC, value=ic_nickname[:1024], inline=True)
    embed.add_field(name=FIELD_OOC, value=ooc_nickname[:1024], inline=True)
    embed.add_field(name=f"🔗 {FIELD_FORUM} ({forum_label})"[:256], value=forum_account[:1024], inline=False)
    embed.add_field(name=FIELD_ROLES, value=requested_roles[:1024], inline=False)
    embed.add_field(name=FIELD_NICK, value=NICK_UNCHANGED, inline=False)

    joined = member.joined_at if member is not None else None
    embed.add_field(
        name=FIELD_JOINED,
        value=discord.utils.format_dt(joined, "f") if joined else "Неизвестно",
        inline=True,
    )
    embed.add_field(
        name=FIELD_CREATED,
        value=discord.utils.format_dt(user.created_at, "D") if user.created_at else "Неизвестно",
        inline=True,
    )
    if member is not None:
        roles = [r.mention for r in reversed(member.roles) if not r.is_default()]
        roles_text = ", ".join(roles) if roles else "Нет ролей"
    else:
        roles_text = "Неизвестно"
    if len(roles_text) > 1024:
        roles_text = roles_text[:1020] + " …"
    embed.add_field(name=FIELD_CURRENT_ROLES, value=roles_text, inline=False)
    return embed


def set_nick_status(embed: discord.Embed, text: str) -> None:
    for i, f in enumerate(embed.fields):
        if f.name == FIELD_NICK:
            embed.set_field_at(i, name=FIELD_NICK, value=text, inline=False)
            return
    embed.add_field(name=FIELD_NICK, value=text, inline=False)


def format_role_names(guild: discord.Guild, role_ids: Sequence[int]) -> List[str]:
    names = []
    for rid in role_ids:
        role = guild.get_role(rid)
        names.append(role.name if role else f"ID {rid} (не найдена)")
    return names


def cooldown_remaining_minutes(age_seconds: Optional[float], cooldown_minutes: int) -> int:
    """Сколько минут ждать до новой заявки (0 — можно подавать)."""
    if age_seconds is None or cooldown_minutes <= 0:
        return 0
    remaining = cooldown_minutes * 60 - age_seconds
    if remaining <= 0:
        return 0
    return int(-(-remaining // 60))  # округление вверх

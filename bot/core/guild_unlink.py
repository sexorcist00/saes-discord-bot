"""
Отвязка фракционного сервера от SAES: бот выходит с сервера и забывает его.

Порядок: сначала выход (если Discord откажет — ничего не меняется), потом
очистка: привязки ролей этого сервера, привязка каллаутов (верификация),
открытые заявки запросника, записи о снятых ролях (вернуть их там уже нельзя).
Настройки запросника (каналы, пресеты) остаются — пригодятся, если сервер
позовёт бота обратно. Роли SAES, уже выданные по привязкам, не снимаются.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional

import discord

from bot.utils.logger import get_logger

logger = get_logger("core.guild_unlink")


@dataclass
class GuildInfo:
    guild: discord.Guild
    members: int
    mappings: list = field(default_factory=list)
    requester: bool = False
    callout_faction: Optional[str] = None
    revoked: int = 0

    @property
    def linked(self) -> bool:
        return bool(self.mappings or self.requester or self.callout_faction)

    def summary(self) -> str:
        parts = [f"{self.members} чел."]
        if self.mappings:
            parts.append(f"привязок ролей: {len(self.mappings)}")
        if self.requester:
            parts.append("запросник")
        if self.callout_faction:
            parts.append(f"каллауты ({self.callout_faction})")
        if not self.linked:
            parts.append("ничего не привязано")
        return " · ".join(parts)


@dataclass
class UnlinkResult:
    left: bool
    error: Optional[str] = None
    mappings_removed: int = 0
    callouts_removed: bool = False
    requests_closed: int = 0
    revoked_forgotten: int = 0


def other_guilds(bot) -> List[discord.Guild]:
    """Все серверы бота, кроме главного SAES."""
    main_id = bot.config.get_main_server_id()
    return sorted((g for g in bot.guilds if g.id != main_id), key=lambda g: g.name.casefold())


async def guild_info(bot, guild: discord.Guild) -> GuildInfo:
    mappings = [m for m in bot.config.get_all_role_mappings() if int(m.source_server_id) == guild.id]
    info = GuildInfo(guild=guild, members=guild.member_count or len(guild.members), mappings=mappings)
    requests = getattr(bot, "faction_requests", None)
    if requests is not None:
        settings = await requests.get_settings(guild.id)
        info.requester = settings is not None and bool(settings.enabled)
    callouts = getattr(bot, "callouts", None)
    if callouts is not None:
        linked = await callouts.get_guild(guild.id)
        info.callout_faction = linked.faction_name if linked else None
    return info


async def unlink_and_leave(bot, guild: discord.Guild) -> UnlinkResult:
    if guild.id == bot.config.get_main_server_id():
        return UnlinkResult(left=False, error="С главного сервера SAES бот не выходит.")
    try:
        await guild.leave()
    except discord.HTTPException as e:
        logger.error(f"Не удалось выйти с {guild.name} ({guild.id}): {e}")
        return UnlinkResult(left=False, error=f"Discord не дал выйти: {e}")
    logger.info(f"Бот вышел с {guild.name} ({guild.id}) по команде из панели")

    result = UnlinkResult(left=True)
    for m in [m for m in bot.config.get_all_role_mappings() if int(m.source_server_id) == guild.id]:
        try:
            if await bot.role_mapper.remove_mapping(m.id):
                result.mappings_removed += 1
        except Exception as e:  # noqa: BLE001 — дочистить остальное
            logger.error(f"Не удалось удалить привязку {m.id}: {e}")
    cleanups = (
        ("callouts", "forget_guild", "callouts_removed"),
        ("faction_requests", "mark_guild_requests_deleted", "requests_closed"),
        ("revoked_roles", "forget_guild", "revoked_forgotten"),
    )
    for repo_name, method, attr in cleanups:
        repo = getattr(bot, repo_name, None)
        if repo is None:
            continue
        try:
            setattr(result, attr, await getattr(repo, method)(guild.id))
        except Exception as e:  # noqa: BLE001 — дочистить остальное
            logger.error(f"Очистка {repo_name} для {guild.id}: {e}")
    return result

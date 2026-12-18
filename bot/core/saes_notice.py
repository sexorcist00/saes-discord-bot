"""
Уведомление игрока о снятых ролях так, чтобы оно точно дошло.

1. ЛС.
2. Если ЛС закрыты — приватная ветка на каждом фракционном сервере: видят её
   только этот игрок и модераторы с «Управлять ветками». Ветка создаётся
   в канале, который игрок видит и без ролей (видим для @everyone):
   канал кнопки «Запросить роли» → «курилка» каллаутов → системный канал.
3. Не вышло и это — игрок попадает в отчёт как недоставленный.

Ветку бот удаляет, когда возвращает роли.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Tuple

import discord

from bot.utils.logger import get_logger

logger = get_logger("core.saes_notice")

THREAD_ARCHIVE_MINUTES = 10080  # неделя


@dataclass
class NoticeResult:
    dm: bool = False
    threads: List[discord.Thread] = field(default_factory=list)
    failed_guilds: List[discord.Guild] = field(default_factory=list)

    @property
    def delivered(self) -> bool:
        return self.dm or (bool(self.threads) and not self.failed_guilds)


async def send_dm(user: discord.abc.User, text: str) -> bool:
    try:
        await user.send(text[:2000])
        return True
    except discord.Forbidden:
        return False
    except discord.HTTPException as e:
        logger.warning(f"Ошибка ЛС {user.id}: {e}")
        return False


def _thread_ready(channel, guild: discord.Guild) -> Optional[str]:
    """None — в канале можно открыть ветку для игрока без ролей; иначе почему нельзя."""
    if not isinstance(channel, discord.TextChannel):
        return "не текстовый канал"
    if not channel.permissions_for(guild.default_role).view_channel:
        return "не виден игрокам без ролей"
    me = guild.me
    if me is None:
        return "бот не на сервере"
    perms = channel.permissions_for(me)
    if not (perms.view_channel and perms.create_private_threads and perms.send_messages_in_threads):
        return "у бота нет права создавать приватные ветки"
    return None


async def notice_channel(bot, guild: discord.Guild) -> Tuple[Optional[discord.TextChannel], str]:
    """Канал для приватных веток на сервере и пояснение (для предпросмотра)."""
    candidates = []
    fr = getattr(bot, "faction_requests", None)
    if fr is not None:
        settings = await fr.get_settings(guild.id)
        if settings and settings.button_channel_id:
            candidates.append(guild.get_channel(settings.button_channel_id))
    co = getattr(bot, "callouts", None)
    if co is not None:
        record = await co.get_guild(guild.id)
        if record and record.lounge_channel_id:
            candidates.append(guild.get_channel(record.lounge_channel_id))
    candidates.append(guild.system_channel)

    reasons = []
    for channel in candidates:
        if channel is None:
            continue
        problem = _thread_ready(channel, guild)
        if problem is None:
            return channel, f"#{channel.name}"
        reasons.append(f"#{channel.name}: {problem}")
    return None, "; ".join(reasons) or "нет канала кнопки, курилки и системного канала"


async def open_notice_thread(channel: discord.TextChannel, member: discord.Member,
                             text: str) -> Optional[discord.Thread]:
    try:
        thread = await channel.create_thread(
            name=f"Роли сняты — {member.display_name}"[:100],
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=THREAD_ARCHIVE_MINUTES,
            reason="Уведомление о снятых ролях (ЛС закрыты)",
        )
        await thread.add_user(member)
        await thread.send(
            f"{member.mention} {text}"[:2000],
            allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
        )
        return thread
    except discord.HTTPException as e:
        logger.warning(f"Не удалось открыть ветку для {member.id} в #{channel.name} ({channel.guild.name}): {e}")
        return None


async def post_in_thread(guild: discord.Guild, thread_id: Optional[int], member: discord.Member,
                         text: str) -> Optional[discord.Thread]:
    """Написать в уже открытую ветку игрока (архивная откроется сама). None — ветки нет."""
    if not thread_id:
        return None
    thread = guild.get_thread(thread_id)
    try:
        if thread is None:
            thread = await guild.fetch_channel(thread_id)
        await thread.send(
            f"{member.mention} {text}"[:2000],
            allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False),
        )
        return thread
    except discord.HTTPException:
        return None


async def delete_notice_thread(guild: discord.Guild, thread_id: Optional[int]) -> None:
    if not thread_id:
        return
    thread = guild.get_thread(thread_id) or guild.get_channel(thread_id)
    try:
        if thread is None:
            thread = await guild.fetch_channel(thread_id)
        await thread.delete(reason="Роли возвращены — уведомление больше не нужно")
    except discord.NotFound:
        pass
    except discord.HTTPException as e:
        logger.warning(f"Не удалось удалить ветку {thread_id} на {guild.name}: {e}")

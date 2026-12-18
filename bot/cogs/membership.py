"""
Cog членства на сервере САЕС:
  - выход игрока с главного сервера САЕС → на всех фракционных серверах снимаются
    все роли, которые бот может снять; снятое запоминается, игроку уходит ЛС
    с причиной;
  - возвращение на САЕС в пределах bot.role_restore_days → роли возвращаются
    сами (и при входе на фракционный сервер, если игрок уходил и оттуда);
  - хелпер проверки членства (gate перед подачей заявки на роли).
"""

from typing import List, Tuple

import discord
from discord.ext import commands

from bot.core.permissions import get_manageable_roles
from bot.database.revoked_roles import RevokedRolesRepository
from bot.utils.logger import get_logger

logger = get_logger("cogs.membership")


def _servers(guilds: List[discord.Guild]) -> str:
    return "\n".join(f"• **{g.name}**" for g in guilds)


def left_server_dm(guilds: List[discord.Guild], restore_days: int, invite: str = None) -> str:
    text = ("Вы покинули Discord-сервер сообщества **САЕС**. Состоять в нём обязательно, "
            "поэтому ваши роли сняты на серверах:\n" + _servers(guilds))
    if restore_days > 0:
        text += (f"\n\nВернитесь на сервер САЕС в течение {restore_days} дн. — "
                 "роли вернутся автоматически. Позже придётся подавать заявку заново.")
    else:
        text += "\n\nЧтобы вернуть роли — вступите обратно на сервер САЕС и подайте заявку заново."
    if invite:
        text += f"\n\nПриглашение на сервер САЕС: {invite}"
    return text


def restored_dm(guilds: List[discord.Guild]) -> str:
    return ("С возвращением в **САЕС**! Роли, снятые после вашего выхода, возвращены "
            "на серверах:\n" + _servers(guilds))


async def is_member_of_main(bot: discord.Client, user_id: int) -> bool:
    """
    Состоит ли пользователь на главном сервере САЕС.

    Сначала проверяет кеш (get_member), при промахе делает fetch_member.

    Args:
        bot: Объект бота (должен иметь .config)
        user_id: ID пользователя Discord

    Returns:
        True если пользователь на главном сервере, иначе False
    """
    main_server_id = bot.config.get_main_server_id()
    main_guild = bot.get_guild(main_server_id)
    if main_guild is None:
        logger.warning(f"Главный сервер {main_server_id} недоступен для проверки членства")
        return False

    if main_guild.get_member(user_id) is not None:
        return True

    try:
        await main_guild.fetch_member(user_id)
        return True
    except discord.NotFound:
        return False
    except discord.HTTPException as e:
        logger.warning(f"Ошибка проверки членства пользователя {user_id}: {e}")
        return False


class MembershipCog(commands.Cog):
    """Снятие ролей при выходе с САЕС и их возврат при возвращении."""

    def __init__(self, bot):
        self.bot = bot

    async def cog_load(self):
        if getattr(self.bot, "revoked_roles", None) is None:
            self.bot.revoked_roles = RevokedRolesRepository(self.bot.db)
        logger.info("MembershipCog загружен")

    @property
    def repo(self) -> RevokedRolesRepository:
        return self.bot.revoked_roles

    @property
    def restore_days(self) -> int:
        return self.bot.config.get_role_restore_days()

    def _get_fraction_guilds(self) -> List[discord.Guild]:
        """
        Фракционные серверы: явный fraction_server_ids из конфига
        или все сервера бота, кроме главного.
        """
        main_server_id = self.bot.config.get_main_server_id()
        configured = set(self.bot.config.get_fraction_server_ids())
        if configured:
            return [g for g in self.bot.guilds if g.id in configured]
        return [g for g in self.bot.guilds if g.id != main_server_id]

    def _is_fraction_guild(self, guild: discord.Guild) -> bool:
        return any(g.id == guild.id for g in self._get_fraction_guilds())

    @staticmethod
    async def _member(guild: discord.Guild, user_id: int):
        member = guild.get_member(user_id)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(user_id)
        except discord.NotFound:
            return None
        except discord.HTTPException as e:
            logger.warning(f"Не удалось получить участника {user_id} на {guild.name}: {e}")
            return None

    # ─────────────────────────── Выход с САЕС ───────────────────────────

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Реагируем только на выход (кик, бан) с ГЛАВНОГО сервера САЕС."""
        if member.bot or member.guild.id != self.bot.config.get_main_server_id():
            return
        logger.info(f"{member} ({member.id}) покинул сервер САЕС — снимаю роли на фракционных серверах")
        removed = await self.revoke_fraction_roles(member.id)
        if removed:
            await self._dm(member, left_server_dm(
                [g for g, _ in removed], self.restore_days, self.bot.config.get_main_invite_url()
            ))

    async def revoke_fraction_roles(self, user_id: int) -> List[Tuple[discord.Guild, List[discord.Role]]]:
        """
        Снять у игрока на фракционных серверах все роли, которые бот может снять,
        и запомнить их для возврата. Возвращает [(сервер, снятые роли)].
        """
        removed = []
        for guild in self._get_fraction_guilds():
            member = await self._member(guild, user_id)
            if member is None:
                continue
            role_ids = [r.id for r in member.roles if not r.is_default()]
            if not role_ids:
                continue
            manageable, unmanageable = await get_manageable_roles(guild, role_ids)
            if unmanageable:
                logger.info(f"На {guild.name} остаются {len(unmanageable)} ролей выше бота/managed: {unmanageable}")
            if not manageable:
                continue
            try:
                await member.remove_roles(*manageable, reason="Игрок покинул Discord-сервер САЕС")
            except discord.Forbidden:
                logger.error(f"Нет прав снять роли у {user_id} на сервере {guild.name}")
                continue
            except discord.HTTPException as e:
                logger.error(f"Ошибка снятия ролей у {user_id} на {guild.name}: {e}")
                continue
            removed.append((guild, manageable))
            logger.info(f"Сняты {len(manageable)} ролей у {user_id} на сервере {guild.name}")
            if self.restore_days > 0:
                await self.repo.save(user_id, guild.id, [r.id for r in manageable],
                                     keep_days=self.restore_days)
            for role in manageable:
                await self._log(user_id, guild.id, role.id, "role_removed")
        return removed

    # ─────────────────────────── Возвращение ───────────────────────────

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """
        Вернулся на САЕС — возвращаем роли на всех фракционных серверах.
        Зашёл на фракционный сервер (уходил и оттуда) — возвращаем там,
        если он уже снова на САЕС.
        """
        if member.bot or self.restore_days <= 0:
            return
        if member.guild.id == self.bot.config.get_main_server_id():
            restored = await self.restore_roles(member.id)
        elif self._is_fraction_guild(member.guild) and await is_member_of_main(self.bot, member.id):
            restored = await self.restore_roles(member.id, only_guild=member.guild)
        else:
            return
        if restored:
            await self._dm(member, restored_dm(restored))

    async def restore_roles(self, user_id: int, only_guild: discord.Guild = None) -> List[discord.Guild]:
        """Вернуть запомненные роли. Возвращает серверы, где что-то вернули."""
        pending = await self.repo.pending(user_id, keep_days=self.restore_days)
        restored = []
        for guild_id, role_ids in pending.items():
            if only_guild is not None and guild_id != only_guild.id:
                continue
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                continue
            member = await self._member(guild, user_id)
            if member is None:
                continue  # вернём, когда зайдёт на этот сервер
            have = {r.id for r in member.roles}
            manageable, unmanageable = await get_manageable_roles(
                guild, [r for r in role_ids if r not in have]
            )
            if unmanageable:
                logger.info(f"На {guild.name} не вернуть {len(unmanageable)} ролей (удалены/выше бота): {unmanageable}")
            if manageable:
                try:
                    await member.add_roles(*manageable, reason="Игрок вернулся на Discord-сервер САЕС")
                except discord.HTTPException as e:
                    logger.error(f"Не удалось вернуть роли {user_id} на {guild.name}: {e}")
                    continue  # запись остаётся — попробуем при следующем входе
                restored.append(guild)
                logger.info(f"Возвращены {len(manageable)} ролей {user_id} на сервере {guild.name}")
                for role in manageable:
                    await self._log(user_id, guild.id, role.id, "role_added")
            await self.repo.forget(user_id, guild_id)
        return restored

    # ─────────────────────────── Служебное ───────────────────────────

    async def _log(self, user_id: int, guild_id: int, role_id: int, action: str):
        try:
            await self.bot.db.log_sync_event(
                user_id=user_id, action_type=action, trigger_type="auto", success=True,
                target_server_id=guild_id, target_role_id=role_id,
            )
        except Exception as e:  # noqa: BLE001 — журнал не должен ломать снятие/возврат
            logger.error(f"Ошибка логирования {action}: {e}", exc_info=True)

    @staticmethod
    async def _dm(user: discord.abc.User, text: str):
        try:
            await user.send(text[:2000])
        except discord.Forbidden:
            logger.info(f"Не удалось отправить ЛС {user.id} (закрыты)")
        except discord.HTTPException as e:
            logger.warning(f"Ошибка отправки ЛС {user.id}: {e}")


async def setup(bot):
    await bot.add_cog(MembershipCog(bot))
    logger.info("MembershipCog добавлен в бота")

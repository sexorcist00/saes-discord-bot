"""
Cog членства на сервере САЕС. Состоять в Discord САЕС обязательно:

  - выход игрока с главного сервера САЕС → на всех фракционных серверах снимаются
    все роли, которые бот может снять; снятое запоминается на
    bot.role_restore_days (30 дней);
  - /saes_sweep (главный сервер, администраторы) — массовая чистка: роли снимаются
    у всех, кого нет в САЕС; запись бессрочная. Сначала предпросмотр, потом
    подтверждение;
  - роль выдали на фракционном сервере человеку не из САЕС (руками, в обход
    заявки) → через несколько секунд роль снимается, запись бессрочная;
  - уведомление — в ЛС, а если ЛС закрыты, в приватной ветке на фракционном
    сервере (bot/core/saes_notice.py); уже открытая ветка переиспользуется;
  - вход на САЕС (или на фракционный сервер, уже состоя в САЕС) → роли
    возвращаются, ветка с уведомлением удаляется;
  - хелпер проверки членства (gate перед подачей заявки на роли).
"""

import asyncio
import csv
import io
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from bot.core import saes_notice
from bot.core.permissions import get_manageable_roles
from bot.database.revoked_roles import RevokedRolesRepository
from bot.utils.logger import get_logger

logger = get_logger("cogs.membership")

SWEEP_DELAY_SECONDS = 1.2  # пауза между игроками: не выглядеть спамером для Discord
SWEEP_PROGRESS_EVERY = 10
GRANT_DEBOUNCE_SECONDS = 3  # роли часто выдают по одной подряд — снимаем разом, пишем один раз

Removed = List[Tuple[discord.Guild, List[discord.Role]]]


# ─────────────────────────────── Тексты ───────────────────────────────


def _servers(guilds: List[discord.Guild]) -> str:
    return "\n".join(f"• **{g.name}**" for g in guilds)


def _join(invite: Optional[str]) -> str:
    return f"Вступите в САЕС: {invite}" if invite else "Вступите в Discord-сервер САЕС"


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


def left_server_thread(restore_days: int, invite: str = None) -> str:
    text = ("вы покинули Discord-сервер сообщества **САЕС**, а состоять в нём обязательно, "
            "поэтому ваши роли на этом сервере сняты.")
    if restore_days > 0:
        text += f" Вернитесь в течение {restore_days} дн. — роли вернутся автоматически."
    if invite:
        text += f"\nПриглашение: {invite}"
    return text + "\n-# Эту ветку видите только вы и модераторы сервера."


def missing_dm(guilds: List[discord.Guild], invite: str = None) -> str:
    return ("Вас нет на Discord-сервере сообщества **САЕС**, а состоять в нём обязательно, "
            "поэтому ваши роли сняты на серверах:\n" + _servers(guilds)
            + f"\n\n{_join(invite)} — роли вернутся автоматически сразу после входа.")


def missing_thread(invite: str = None) -> str:
    return ("вас нет на Discord-сервере сообщества **САЕС**, а состоять в нём обязательно, "
            f"поэтому ваши роли на этом сервере сняты.\n{_join(invite)} — роли вернутся "
            "автоматически сразу после входа.\n-# Эту ветку видите только вы и модераторы сервера.")


def granted_dm(guild: discord.Guild, roles: List[discord.Role], invite: str = None) -> str:
    names = ", ".join(r.name for r in roles)
    return (f"На сервере **{guild.name}** вам выдали роли: {names}. Но вас нет на Discord-сервере "
            "сообщества **САЕС**, а состоять в нём обязательно, поэтому роли сняты.\n\n"
            f"{_join(invite)} — роли вернутся автоматически сразу после входа.")


def granted_thread(invite: str = None) -> str:
    return ("вам выдали роли на этом сервере, но вас нет на Discord-сервере сообщества **САЕС**, "
            f"а состоять в нём обязательно, поэтому роли сняты.\n{_join(invite)} — роли вернутся "
            "автоматически сразу после входа.\n-# Эту ветку видите только вы и модераторы сервера.")


def restored_dm(guilds: List[discord.Guild]) -> str:
    return ("Вы на сервере **САЕС** — снятые роли возвращены на серверах:\n" + _servers(guilds))


# ─────────────────────────────── Чистка ───────────────────────────────


class SweepError(Exception):
    pass


@dataclass
class SweepGuildPlan:
    guild: discord.Guild
    targets: List[Tuple[discord.Member, List[discord.Role]]] = field(default_factory=list)
    skipped_admins: int = 0
    channel: Optional[discord.TextChannel] = None
    channel_note: str = ""

    @property
    def roles_count(self) -> int:
        return sum(len(roles) for _, roles in self.targets)


@dataclass
class SweepPlan:
    guilds: List[SweepGuildPlan]

    @property
    def users(self) -> Dict[int, List[Tuple[discord.Guild, discord.Member]]]:
        result: Dict[int, List[Tuple[discord.Guild, discord.Member]]] = {}
        for gp in self.guilds:
            for member, _ in gp.targets:
                result.setdefault(member.id, []).append((gp.guild, member))
        return result

    def csv(self) -> str:
        """
        Список для администратора. Ники и названия ролей задают игроки — ячейку,
        которая начинается с = + - @, Excel выполнил бы как формулу, поэтому
        перед ней ставится апостроф; кавычки и запятые экранирует модуль csv.
        """
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(["user_id", "username", "server", "roles"])
        for gp in self.guilds:
            for member, roles in gp.targets:
                writer.writerow([member.id, _cell(str(member)), _cell(gp.guild.name),
                                 _cell("; ".join(r.name for r in roles))])
        return out.getvalue().rstrip("\n")

    def only_users(self, user_ids) -> "SweepPlan":
        """Тот же план, но только для этих людей (кого администратор видел в окне)."""
        keep = set(user_ids)
        return SweepPlan(guilds=[
            SweepGuildPlan(guild=gp.guild, targets=[t for t in gp.targets if t[0].id in keep],
                           skipped_admins=gp.skipped_admins, channel=gp.channel,
                           channel_note=gp.channel_note)
            for gp in self.guilds
        ])


def _cell(value: str) -> str:
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@dataclass
class SweepReport:
    users_total: int = 0
    users_done: int = 0
    joined_meanwhile: int = 0
    roles_removed: int = 0
    dm_ok: int = 0
    thread_ok: int = 0
    unreached: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)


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
    """Обязательное членство в САЕС: снятие ролей, уведомление, возврат."""

    def __init__(self, bot):
        self.bot = bot
        self.sweep_running = False
        self._pending_grants: Dict[Tuple[int, int], Set[int]] = {}
        self._tasks: Set[asyncio.Task] = set()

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

    @property
    def invite(self) -> Optional[str]:
        return self.bot.config.get_main_invite_url()

    def _get_fraction_guilds(self) -> List[discord.Guild]:
        """Фракционные серверы: fraction_server_ids из конфига или все, кроме главного."""
        main_server_id = self.bot.config.get_main_server_id()
        configured = set(self.bot.config.get_fraction_server_ids())
        if configured:
            return [g for g in self.bot.guilds if g.id in configured]
        return [g for g in self.bot.guilds if g.id != main_server_id]

    def _is_fraction_guild(self, guild: discord.Guild) -> bool:
        return any(g.id == guild.id for g in self._get_fraction_guilds())

    async def in_saes(self, user_id: int) -> Optional[bool]:
        """
        Строгая проверка членства для снятия ролей: True/False — точно известно,
        None — проверить не удалось (САЕС недоступен, ошибка Discord) — тогда
        ничего не снимаем.
        """
        main = self.bot.get_guild(self.bot.config.get_main_server_id())
        if main is None:
            return None
        if main.get_member(user_id) is not None:
            return True
        try:
            await main.fetch_member(user_id)
            return True
        except discord.NotFound:
            return False
        except discord.HTTPException as e:
            logger.warning(f"Не удалось проверить членство {user_id} в САЕС: {e}")
            return None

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

    async def _removable(self, guild: discord.Guild, member: discord.Member) -> List[discord.Role]:
        keep = set(self.bot.config.get_keep_role_ids())
        role_ids = [r.id for r in member.roles if not r.is_default() and r.id not in keep]
        if not role_ids:
            return []
        manageable, _ = await get_manageable_roles(guild, role_ids)
        return manageable

    async def _strip(self, guild: discord.Guild, member: discord.Member, *, reason: str,
                     permanent: bool) -> List[discord.Role]:
        """Снять у участника всё, что бот может снять, и запомнить. Возвращает снятое."""
        roles = await self._removable(guild, member)
        if not roles:
            return []
        try:
            await member.remove_roles(*roles, reason=reason)
        except discord.HTTPException as e:
            logger.error(f"Не удалось снять роли у {member.id} на {guild.name}: {e}")
            return []
        logger.info(f"Сняты {len(roles)} ролей у {member.id} на сервере {guild.name}")
        if permanent or self.restore_days > 0:
            await self.repo.save(member.id, guild.id, [r.id for r in roles],
                                 keep_days=self.restore_days, permanent=permanent)
        for role in roles:
            await self._log(member.id, guild.id, role.id, "role_removed")
        return roles

    async def notify(self, user: discord.abc.User, removed: Removed, dm_text: str,
                     thread_text: str) -> saes_notice.NoticeResult:
        """ЛС; если ЛС закрыты — приватная ветка на каждом сервере, где сняли роли."""
        result = saes_notice.NoticeResult(dm=await saes_notice.send_dm(user, dm_text))
        if result.dm:
            return result
        for guild, _ in removed:
            member = guild.get_member(user.id)
            channel, _ = await saes_notice.notice_channel(self.bot, guild)
            thread = None
            if member is not None:
                thread = await saes_notice.post_in_thread(
                    guild, await self.repo.get_thread(user.id, guild.id), member, thread_text
                )
            if thread is None and member is not None and channel is not None:
                thread = await saes_notice.open_notice_thread(channel, member, thread_text)
            if thread is None:
                result.failed_guilds.append(guild)
                continue
            result.threads.append(thread)
            await self.repo.set_thread(user.id, guild.id, thread.id)
        return result

    # ─────────────────────────── Выход с САЕС ───────────────────────────

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member):
        """Реагируем только на выход (кик, бан) с ГЛАВНОГО сервера САЕС."""
        if member.bot or member.guild.id != self.bot.config.get_main_server_id():
            return
        logger.info(f"{member} ({member.id}) покинул сервер САЕС — снимаю роли на фракционных серверах")
        removed = await self.revoke_fraction_roles(member.id)
        if removed:
            result = await self.notify(
                member, removed,
                left_server_dm([g for g, _ in removed], self.restore_days, self.invite),
                left_server_thread(self.restore_days, self.invite),
            )
            if not result.delivered:
                logger.warning(f"{member.id}: уведомление о снятии ролей не доставлено "
                               f"на {[g.name for g in result.failed_guilds]}")

    async def revoke_fraction_roles(self, user_id: int) -> Removed:
        """Снять у игрока роли на всех фракционных серверах. Возвращает [(сервер, роли)]."""
        removed = []
        for guild in self._get_fraction_guilds():
            member = await self._member(guild, user_id)
            if member is None:
                continue
            roles = await self._strip(guild, member, reason="Игрок покинул Discord-сервер САЕС",
                                      permanent=False)
            if roles:
                removed.append((guild, roles))
        return removed

    # ─────────────────────────── Массовая чистка ───────────────────────────

    async def plan_sweep(self, guild_ids: Optional[List[int]] = None) -> SweepPlan:
        """Кого и где снимет чистка. Ничего не меняет."""
        main = self.bot.get_guild(self.bot.config.get_main_server_id())
        if main is None:
            raise SweepError("Главный сервер САЕС недоступен боту.")
        if not main.chunked:
            await main.chunk(cache=True)
        if not main.chunked:
            raise SweepError("Не удалось загрузить список участников САЕС — чистка опасна, отменено.")

        plans = []
        for guild in self._get_fraction_guilds():
            if guild_ids is not None and guild.id not in guild_ids:
                continue
            if not guild.chunked:
                await guild.chunk(cache=True)
            gp = SweepGuildPlan(guild=guild)
            gp.channel, gp.channel_note = await saes_notice.notice_channel(self.bot, guild)
            for member in guild.members:
                if member.bot or main.get_member(member.id) is not None:
                    continue
                roles = await self._removable(guild, member)
                if not roles:
                    continue
                if member.id == guild.owner_id or member.guild_permissions.administrator:
                    gp.skipped_admins += 1
                    continue
                gp.targets.append((member, roles))
            plans.append(gp)
        return SweepPlan(guilds=plans)

    async def run_sweep(self, plan: SweepPlan,
                        progress: Optional[Callable[[SweepReport], Awaitable[None]]] = None) -> SweepReport:
        """Снять роли по плану, уведомить каждого. Перед снятием членство перепроверяется."""
        users = plan.users
        report = SweepReport(users_total=len(users))
        for index, (user_id, places) in enumerate(users.items(), 1):
            try:
                await self._sweep_one(report, user_id, places)
            except Exception as e:  # noqa: BLE001 — один игрок не должен остановить чистку
                logger.error(f"Чистка: ошибка на {user_id}: {e}", exc_info=True)
                report.errors.append(f"{user_id}: {e}")
            # Темп и ход — для каждого, в том числе пропущенного: иначе при сбоях
            # Discord запросы идут без паузы, а сообщение о ходе замирает
            if progress and index % SWEEP_PROGRESS_EVERY == 0:
                await progress(report)
            await asyncio.sleep(SWEEP_DELAY_SECONDS)
        return report

    async def _sweep_one(self, report: SweepReport, user_id: int,
                         places: List[Tuple[discord.Guild, discord.Member]]) -> None:
        status = await self.in_saes(user_id)
        if status is None:
            report.errors.append(f"{user_id}: не удалось проверить членство в САЕС — не тронут")
            return
        if status:
            report.joined_meanwhile += 1
            return
        removed: Removed = []
        for guild, _ in places:
            member = guild.get_member(user_id)
            if member is None or member.guild_permissions.administrator:
                continue
            roles = await self._strip(guild, member, permanent=True,
                                      reason="Игрока нет в Discord-сервере САЕС (чистка)")
            if roles:
                removed.append((guild, roles))
        if not removed:
            return
        main = self.bot.get_guild(self.bot.config.get_main_server_id())
        if main is not None and main.get_member(user_id) is not None:
            # Зашёл в САЕС, пока снимали: событие входа могло прийти раньше, чем
            # роли записались, — возвращаем сами и не пугаем уведомлением
            await self.restore_roles(user_id)
            report.joined_meanwhile += 1
            return
        report.users_done += 1
        report.roles_removed += sum(len(r) for _, r in removed)
        user = places[0][1]
        result = await self.notify(user, removed, missing_dm([g for g, _ in removed], self.invite),
                                   missing_thread(self.invite))
        if result.dm:
            report.dm_ok += 1
        elif result.threads and not result.failed_guilds:
            report.thread_ok += 1
        else:
            where = ", ".join(g.name for g in result.failed_guilds)
            report.unreached.append(f"{user_id} {user} — не дошло на: {where}")

    @app_commands.command(name="saes_sweep",
                          description="Снять роли на фракционных серверах у всех, кого нет в САЕС")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def saes_sweep(self, interaction: discord.Interaction):
        from bot.ui.saes_sweep import open_sweep_preview
        await open_sweep_preview(self, interaction)

    # ─────────────── Роли, выданные человеку не из САЕС ───────────────

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        """Роль выдали на фракционном сервере (руками, в обход заявки) — проверяем членство."""
        if after.bot or not self._is_fraction_guild(after.guild):
            return
        added = {r.id for r in after.roles} - {r.id for r in before.roles}
        if not added:
            return
        key = (after.guild.id, after.id)
        first = key not in self._pending_grants
        self._pending_grants.setdefault(key, set()).update(added)
        if first:
            task = asyncio.create_task(self._enforce_later(key))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _enforce_later(self, key: Tuple[int, int]) -> None:
        await asyncio.sleep(GRANT_DEBOUNCE_SECONDS)
        role_ids = self._pending_grants.pop(key, set())
        guild = self.bot.get_guild(key[0])
        if guild is None or not role_ids:
            return
        try:
            await self.enforce_grant(guild, key[1], role_ids)
        except Exception as e:  # noqa: BLE001 — слушатель не должен падать
            logger.error(f"Ошибка проверки выданных ролей {key}: {e}", exc_info=True)

    async def enforce_grant(self, guild: discord.Guild, user_id: int, role_ids) -> List[discord.Role]:
        """Снять только что выданные роли, если игрока нет в САЕС. Возвращает снятое."""
        member = guild.get_member(user_id)
        if member is None or member.bot or member.id == guild.owner_id \
                or member.guild_permissions.administrator:
            return []
        if await self.in_saes(user_id) is not False:
            return []
        keep = set(self.bot.config.get_keep_role_ids())
        current = {r.id for r in member.roles}
        ids = [r for r in role_ids if r in current and r not in keep]
        if not ids:
            return []
        roles, _ = await get_manageable_roles(guild, ids)
        if not roles:
            return []
        try:
            await member.remove_roles(*roles, reason="Роль выдана игроку не из Discord-сервера САЕС")
        except discord.HTTPException as e:
            logger.error(f"Не удалось снять выданные роли у {user_id} на {guild.name}: {e}")
            return []
        logger.info(f"{user_id} нет в САЕС — снято {len(roles)} выданных ролей на {guild.name}")
        await self.repo.save(user_id, guild.id, [r.id for r in roles],
                             keep_days=self.restore_days, permanent=True)
        for role in roles:
            await self._log(user_id, guild.id, role.id, "role_removed")
        await self.notify(member, [(guild, roles)], granted_dm(guild, roles, self.invite),
                          granted_thread(self.invite))
        return roles

    # ─────────────────────────── Возвращение ───────────────────────────

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """
        Зашёл на САЕС — возвращаем роли на всех фракционных серверах.
        Зашёл на фракционный сервер (уходил и оттуда) — возвращаем там,
        если он уже на САЕС.
        """
        if member.bot:
            return
        if member.guild.id == self.bot.config.get_main_server_id():
            restored = await self.restore_roles(member.id)
        elif self._is_fraction_guild(member.guild) and await is_member_of_main(self.bot, member.id):
            restored = await self.restore_roles(member.id, only_guild=member.guild)
        else:
            return
        if restored:
            await saes_notice.send_dm(member, restored_dm(restored))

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
                    await member.add_roles(*manageable, reason="Игрок на Discord-сервере САЕС")
                except discord.HTTPException as e:
                    logger.error(f"Не удалось вернуть роли {user_id} на {guild.name}: {e}")
                    continue  # запись остаётся — попробуем при следующем входе
                restored.append(guild)
                logger.info(f"Возвращены {len(manageable)} ролей {user_id} на сервере {guild.name}")
                for role in manageable:
                    await self._log(user_id, guild.id, role.id, "role_added")
            await saes_notice.delete_notice_thread(guild, await self.repo.get_thread(user_id, guild_id))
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


async def setup(bot):
    await bot.add_cog(MembershipCog(bot))
    logger.info("MembershipCog добавлен в бота")

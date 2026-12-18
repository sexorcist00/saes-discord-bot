"""
Cog запросника ролей фракций.

  • регистрирует постоянную кнопку и DynamicItem карточек (переживают рестарт);
  • регистрирует группу /faction на каждом фракционном сервере
    (главный сервер САЕС её не получает — роли САЕС запрашиваются на форуме);
  • напоминает проверяющим о долго висящих заявках;
  • помечает заявки, чьи карточки удалили руками.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional, Tuple

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot.core import faction_requests as core
from bot.database.faction_requests import FactionRequestsRepository
from bot.ui import v2
from bot.ui.faction_requests import DYNAMIC_ITEMS, entry_view
from bot.ui.faction_settings import FactionSetupPage, open_settings_menu, show
from bot.utils.logger import get_logger

logger = get_logger("cogs.faction_requests")

STATUS_LABEL = {
    "pending": "🟡 На рассмотрении",
    "approved": "🟢 Одобрена",
    "rejected": "🔴 Отклонена",
    "deleted": "⚫ Карточка удалена",
}


def faction_guilds(bot) -> List[discord.Guild]:
    """Фракционные серверы: явный список из конфига или все, кроме главного."""
    main_id = bot.config.get_main_server_id()
    configured = set(bot.config.get_fraction_server_ids())
    if configured:
        return [g for g in bot.guilds if g.id in configured]
    return [g for g in bot.guilds if g.id != main_id]


def is_faction_guild(bot, guild: Optional[discord.Guild]) -> bool:
    return guild is not None and any(g.id == guild.id for g in faction_guilds(bot))


async def place_entry_message(bot, guild: discord.Guild) -> Tuple[bool, str]:
    """
    Разместить (или обновить на месте) сообщение с кнопкой «Запросить роли»
    в канале кнопки фракции. Старое сообщение в другом канале не трогаем.
    """
    repo: FactionRequestsRepository = bot.faction_requests
    settings = await repo.get_or_create_settings(guild.id)
    if not settings.button_channel_id:
        return False, "Сначала выберите канал кнопки."
    channel = guild.get_channel(settings.button_channel_id)
    if not isinstance(channel, discord.TextChannel):
        return False, "Канал кнопки не найден."

    view = entry_view(guild, bot.config.get_main_invite_url())
    if settings.button_message_id:
        try:
            message = await channel.fetch_message(settings.button_message_id)
            if message.flags.components_v2:
                await message.edit(view=view)
                return True, f"Сообщение с кнопкой обновлено в {channel.mention}."
            # Сообщение старого формата (embed) нельзя перевести на V2 правкой —
            # удаляем и публикуем заново
            await message.delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as e:
            logger.warning(f"[{guild.id}] Не удалось обновить сообщение с кнопкой: {e}")
    try:
        message = await channel.send(view=view)
    except discord.Forbidden:
        return False, f"У бота нет прав писать в {channel.mention}."
    except discord.HTTPException as e:
        return False, f"Ошибка Discord: {e}"
    await repo.update_settings(guild.id, button_message_id=message.id)
    return True, f"Кнопка размещена в {channel.mention}."


# ═══════════════════════════════ /faction ═══════════════════════════════


class FactionCommands(app_commands.Group):
    """Команды запросника. Добавляются только на фракционные серверы."""

    def __init__(self, bot):
        super().__init__(
            name="faction",
            description="Запросник ролей фракции",
            guild_only=True,
        )
        self.bot = bot

    @property
    def repo(self) -> FactionRequestsRepository:
        return self.bot.faction_requests

    async def _guard(self, interaction: discord.Interaction, *, manager: bool) -> bool:
        settings = await self.repo.get_settings(interaction.guild.id)
        allowed = (core.is_manager if manager else core.is_reviewer)(settings, interaction.user)
        if not allowed:
            await interaction.response.send_message(
                "❌ Команда доступна " + ("руководству запросника." if manager else "проверяющим заявок."),
                ephemeral=True,
            )
        return allowed

    @app_commands.command(name="setup", description="Каналы, проверяющие, базовая роль, кнопка")
    async def setup_cmd(self, interaction: discord.Interaction):
        if not await self._guard(interaction, manager=True):
            return
        await show(interaction, FactionSetupPage(interaction.user.id, interaction.guild, standalone=True))

    @app_commands.command(name="settings", description="Категории, пресеты и причины отказа")
    async def settings_cmd(self, interaction: discord.Interaction):
        await open_settings_menu(interaction)

    @app_commands.command(name="saes", description="Какие роли этого сервера дают роли на SAES")
    async def saes_cmd(self, interaction: discord.Interaction):
        if not await self._guard(interaction, manager=True):
            return
        from bot.ui.role_links import server_view
        await interaction.response.send_message(view=server_view(self.bot, interaction.guild), ephemeral=True)

    @app_commands.command(name="button", description="Разместить или обновить кнопку «Запросить роли»")
    async def button_cmd(self, interaction: discord.Interaction):
        if not await self._guard(interaction, manager=True):
            return
        await interaction.response.defer(ephemeral=True)
        ok, text = await place_entry_message(self.bot, interaction.guild)
        await interaction.followup.send(("✅ " if ok else "❌ ") + text, ephemeral=True)

    @app_commands.command(name="search", description="История заявок игрока на этом сервере")
    @app_commands.describe(member="Игрок")
    async def search_cmd(self, interaction: discord.Interaction, member: discord.User):
        if not await self._guard(interaction, manager=False):
            return
        requests = await self.repo.get_requests_by_user(interaction.guild.id, member.id, limit=10)
        if not requests:
            await interaction.response.send_message(f"У {member.mention} нет заявок.", ephemeral=True)
            return
        blocks = [f"## 🔎 Заявки: {v2.esc(member.display_name)}\n-# Последние {len(requests)}, новые сверху"]
        for req in requests:
            created = core.discord_ts(core.sqlite_ts(req.get("created_at")), "f")
            link = f"https://discord.com/channels/{req['guild_id']}/{req['channel_id']}/{req['message_id']}"
            lines = [f"**{STATUS_LABEL.get(req['status'], req['status'])}** · {created} · [карточка]({link})"]
            if req.get("ic_nickname"):
                lines.append(f"Ник: {v2.esc(req['ic_nickname'])} ({v2.esc(req.get('ooc_nickname') or '—')})")
            if req.get("category_id"):
                path = await self.repo.category_path(interaction.guild.id, req["category_id"])
                if path:
                    lines.append(f"Отдел: {v2.esc(path)}")
            if req.get("applied_preset_id"):
                preset = await self.repo.get_preset(interaction.guild.id, req["applied_preset_id"])
                lines.append(f"Пресет: {v2.esc(preset['name']) if preset else '#' + str(req['applied_preset_id'])}")
            if req.get("finished_by"):
                lines.append(f"Обработал: <@{req['finished_by']}>")
            if req.get("reject_reason"):
                lines.append(f"Причина отказа: {v2.esc(req['reject_reason'])}")
            blocks += [v2.sep(), v2.clip("\n".join(lines), 600)]
        await interaction.response.send_message(
            view=v2.panel(*blocks, color=v2.COLOR_INFO), ephemeral=True
        )

    @app_commands.command(name="stats", description="Статистика заявок фракции")
    @app_commands.describe(days="За сколько дней (по умолчанию 30)")
    async def stats_cmd(self, interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30):
        if not await self._guard(interaction, manager=False):
            return
        stats = await self.repo.get_request_stats(interaction.guild.id, days)
        blocks = [
            f"## 📊 Заявки за {days} дн.",
            v2.sep(),
            f"**Всего:** {stats['total']}\n🟢 **Одобрено:** {stats['approved']}\n"
            f"🔴 **Отклонено:** {stats['rejected']}\n🟡 **Ожидают:** {stats['pending']}",
        ]
        if stats["top_reviewers"]:
            blocks += [v2.sep(), "**Активные проверяющие**\n" + "\n".join(
                f"{i}. <@{uid}> — {cnt}" for i, (uid, cnt) in enumerate(stats["top_reviewers"], 1)
            )]
        await interaction.response.send_message(
            view=v2.panel(*blocks, color=v2.COLOR_INFO), ephemeral=True
        )

    @app_commands.command(name="history", description="Журнал изменений пресетов")
    @app_commands.describe(preset="Название пресета (пусто — все изменения)")
    async def history_cmd(self, interaction: discord.Interaction, preset: Optional[str] = None):
        if not await self._guard(interaction, manager=True):
            return
        rows = await self.repo.get_preset_history(interaction.guild.id, preset, limit=15)
        if not rows:
            await interaction.response.send_message("Журнал пуст.", ephemeral=True)
            return
        action_label = {"create": "➕ создан", "update": "✏️ изменён", "delete": "🗑️ удалён"}
        lines = [
            f"{core.discord_ts(core.sqlite_ts(r['timestamp']), 'f')} **{v2.esc(r['preset_name'])}** "
            f"{action_label.get(r['action'], r['action'])} — <@{r['performed_by']}>"
            for r in rows
        ]
        title = "## 📜 Журнал пресетов" + (f": {v2.esc(preset)}" if preset else "")
        await interaction.response.send_message(
            view=v2.panel(title, v2.sep(), "\n".join(lines), color=v2.COLOR_SETTINGS), ephemeral=True
        )

    @history_cmd.autocomplete("preset")
    async def _preset_autocomplete(self, interaction: discord.Interaction, current: str):
        presets = await self.repo.list_all_presets(interaction.guild.id)
        current = current.lower()
        names = sorted({p["name"] for p in presets if current in p["name"].lower()})
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names[:25]]


# ═══════════════════════════════ Cog ═══════════════════════════════


class FactionRequestsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.commands_group = FactionCommands(bot)
        self._synced_guilds: set[int] = set()
        cfg = bot.config
        self.reminder_first_hours = cfg.get_request_reminder_first_hours()
        self.reminder_second_hours = cfg.get_request_reminder_second_hours()
        self.reminder_task.change_interval(minutes=cfg.get_request_reminder_check_minutes())

    async def cog_load(self):
        if getattr(self.bot, "faction_requests", None) is None:
            self.bot.faction_requests = FactionRequestsRepository(self.bot.db)
        self.bot.add_dynamic_items(*DYNAMIC_ITEMS)
        self.reminder_task.start()
        logger.info("FactionRequestsCog загружен (кнопка и карточки зарегистрированы)")

    async def cog_unload(self):
        self.reminder_task.cancel()
        self.bot.remove_dynamic_items(*DYNAMIC_ITEMS)

    # ─────────────── Регистрация /faction на фракционных серверах ───────────────

    async def sync_guild_commands(self, guild: discord.Guild) -> None:
        try:
            self.bot.tree.add_command(self.commands_group, guild=guild, override=True)
            await self.bot.sync_guild_tree(guild)
            self._synced_guilds.add(guild.id)
            logger.info(f"/faction зарегистрирована на {guild.name} ({guild.id})")
        except discord.HTTPException as e:
            logger.error(f"Не удалось зарегистрировать /faction на {guild.id}: {e}")

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in faction_guilds(self.bot):
            if guild.id not in self._synced_guilds:
                await self.sync_guild_commands(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        if is_faction_guild(self.bot, guild):
            await self.sync_guild_commands(guild)

    # ─────────────── Удалённые карточки ───────────────
    # Без этого игрок с удалённой карточкой не может подать новую заявку:
    # бот считает, что старая ещё на рассмотрении.

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent):
        if payload.guild_id is not None:
            await self.bot.faction_requests.mark_request_deleted(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: discord.RawBulkMessageDeleteEvent):
        if payload.guild_id is not None:
            for message_id in payload.message_ids:
                await self.bot.faction_requests.mark_request_deleted(message_id)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel):
        closed = await self.bot.faction_requests.mark_channel_requests_deleted(channel.id)
        if closed:
            logger.info(f"[{channel.guild.id}] Канал {channel.id} удалён — закрыто заявок: {closed}")

    # ─────────────────────────── Напоминания ───────────────────────────

    @tasks.loop(minutes=5)
    async def reminder_task(self):
        try:
            await self.process_reminders()
        except Exception as e:  # noqa: BLE001 — задача не должна умирать
            logger.error(f"Ошибка задачи напоминаний: {e}", exc_info=True)

    @reminder_task.before_loop
    async def _before_reminders(self):
        await self.bot.wait_until_ready()

    def reminder_due(self, age_hours: float, reminder_count: int) -> bool:
        if reminder_count == 0:
            return age_hours >= self.reminder_first_hours
        if reminder_count == 1:
            return age_hours >= self.reminder_second_hours
        return False

    async def process_reminders(self) -> None:
        repo: FactionRequestsRepository = self.bot.faction_requests
        rows = await repo.get_pending_for_reminder(min(self.reminder_first_hours, self.reminder_second_hours))
        settings_cache = {}
        for req in rows:
            if not self.reminder_due(req["age_hours"], req["reminder_count"]):
                continue
            guild = self.bot.get_guild(req["guild_id"])
            if guild is None:
                continue
            channel = guild.get_channel(req["channel_id"])
            if not isinstance(channel, discord.TextChannel):
                continue
            try:
                card = await channel.fetch_message(req["message_id"])
            except discord.NotFound:
                await repo.mark_request_deleted(req["message_id"])
                logger.info(f"[{guild.id}] Карточка {req['message_id']} удалена — заявка помечена deleted")
                continue
            except discord.HTTPException:
                continue

            if guild.id not in settings_cache:
                settings_cache[guild.id] = await repo.get_settings(guild.id)
            settings = settings_cache[guild.id]
            mentions = " ".join(f"<@&{r}>" for r in (settings.reviewer_role_ids if settings else []))
            hours = int(req["age_hours"])
            text = f"⏰ Заявка от <@{req['user_id']}> ждёт решения уже {hours} ч."
            if mentions:
                text = f"{mentions} {text}"
            try:
                await card.reply(
                    text,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
                )
                await repo.mark_reminded(req["message_id"])
            except discord.HTTPException as e:
                logger.warning(f"[{guild.id}] Не удалось напомнить о заявке {req['message_id']}: {e}")


async def setup(bot):
    await bot.add_cog(FactionRequestsCog(bot))

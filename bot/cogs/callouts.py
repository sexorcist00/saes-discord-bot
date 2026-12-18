"""
Cog каллаутов: запросы в суд, прокуратуру и другие фракции → Telegram-беседы.

  • на главном сервере САЕС (лидеры):
      /callout code  — код верификации сервера фракции-отправителя (LSPD, LSSD…);
      /callout link  — код привязки беседы Telegram фракции-получателя (суд, прокуратура…);
      /callout chats — беседы фракции-получателя и отвязка;
  • на остальных серверах (фракции-отправители): /callout verify | setup | roles;
  • постоянная кнопка «Подать запрос» (DynamicItem, переживает рестарт);
  • Telegram-бот (токен CALLOUT_TG_TOKEN) — запускается с повторами, если
    Telegram при старте недоступен.
"""

from __future__ import annotations

import asyncio
import os

import discord
from discord import app_commands
from discord.ext import commands

from bot.database.callouts import CalloutsRepository
from bot.services.telegram import CalloutTelegram, TelegramClient
from bot.ui import callouts as ui
from bot.ui import v2
from bot.utils.logger import get_logger

logger = get_logger("cogs.callouts")

TG_TOKEN_ENV = "CALLOUT_TG_TOKEN"
TG_RETRY_SECONDS = 60


class MainCalloutCommands(app_commands.Group):
    """Команды главного сервера САЕС."""

    def __init__(self):
        super().__init__(name="callout", description="Запросы между фракциями", guild_only=True)

    @app_commands.command(name="code", description="Код верификации Discord-сервера вашей фракции")
    async def code_cmd(self, interaction: discord.Interaction):
        await ui.run_code_command(interaction)

    @app_commands.command(name="link", description="Код привязки беседы Telegram, куда придут запросы вашей фракции")
    async def link_cmd(self, interaction: discord.Interaction):
        await ui.run_link_command(interaction)

    @app_commands.command(name="chats", description="Беседы Telegram вашей фракции: список и отвязка")
    async def chats_cmd(self, interaction: discord.Interaction):
        await ui.run_chats_command(interaction)


class FactionCalloutCommands(app_commands.Group):
    """Команды сервера фракции-отправителя."""

    def __init__(self, bot):
        super().__init__(name="callout", description="Запросы между фракциями", guild_only=True)
        self.bot = bot

    async def _guard(self, interaction: discord.Interaction, *, verified: bool = True):
        """Проверить права (и верификацию). Возвращает запись сервера или None/True."""
        if not await ui.can_manage(self.bot, interaction.user):
            await ui.reply(interaction, "❌ Команда доступна тем, кто управляет сервером.")
            return None
        if not verified:
            return True
        record = await self.bot.callouts.get_guild(interaction.guild.id)
        if record is None:
            await ui.reply(interaction, "❌ Сервер ещё не верифицирован. Выполните **/callout verify** "
                                        "с кодом лидера с главного сервера САЕС.")
            return None
        return record

    @app_commands.command(name="verify", description="Ввести код верификации с главного сервера САЕС")
    async def verify_cmd(self, interaction: discord.Interaction):
        if await self._guard(interaction, verified=False):
            await interaction.response.send_modal(ui.VerifyModal())

    @app_commands.command(name="setup", description="Создать каналы «запросы» и «курилка» (или обновить кнопку)")
    async def setup_cmd(self, interaction: discord.Interaction):
        record = await self._guard(interaction)
        if record is None:
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        ok, text = await ui.setup_channels(self.bot, interaction.guild, record)
        if not ok:
            await ui.reply(interaction, v2.fail(text))
            return
        record = await self.bot.callouts.get_guild(interaction.guild.id)
        await ui.reply(interaction, ui.roles_view(interaction.guild, record, lead=f"✅ {text}"))

    @app_commands.command(name="roles", description="Роли участников фракции, которые могут отправлять запросы")
    async def roles_cmd(self, interaction: discord.Interaction):
        record = await self._guard(interaction)
        if record is None:
            return
        await ui.reply(interaction, ui.roles_view(interaction.guild, record))


class CalloutsCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.main_group = MainCalloutCommands()
        self.faction_group = FactionCalloutCommands(bot)
        self._synced_guilds: set[int] = set()
        self._tg_task: asyncio.Task | None = None

    async def cog_load(self):
        if getattr(self.bot, "callouts", None) is None:
            self.bot.callouts = CalloutsRepository(self.bot.db)
        self.bot.add_dynamic_items(*ui.DYNAMIC_ITEMS)
        # Глобальная группа: main.on_ready копирует глобальные команды на главный сервер
        self.bot.tree.add_command(self.main_group, override=True)
        token = os.getenv(TG_TOKEN_ENV, "").strip()
        if token:
            self._tg_task = asyncio.create_task(self._start_telegram(token))
        else:
            logger.warning(f"{TG_TOKEN_ENV} не задан — запросы в Telegram отправляться не будут")
        logger.info("CalloutsCog загружен")

    async def cog_unload(self):
        self.bot.remove_dynamic_items(*ui.DYNAMIC_ITEMS)
        if self._tg_task:
            self._tg_task.cancel()
        if self.bot.callout_tg:
            await self.bot.callout_tg.close()
            self.bot.callout_tg = None

    async def _start_telegram(self, token: str) -> None:
        while True:
            tg = CalloutTelegram(TelegramClient(token), self.bot.callouts)
            try:
                await tg.start()
                self.bot.callout_tg = tg
                return
            except asyncio.CancelledError:
                await tg.close()
                raise
            except Exception as e:  # noqa: BLE001 — сеть или неверный токен
                logger.error(f"Telegram-бот не запустился: {e}; повтор через {TG_RETRY_SECONDS} с")
                await tg.close()
                await asyncio.sleep(TG_RETRY_SECONDS)

    # ─────────────── /callout на фракционных серверах ───────────────

    def _is_faction_guild(self, guild: discord.Guild) -> bool:
        return guild.id != self.bot.config.get_main_server_id()

    async def sync_guild_commands(self, guild: discord.Guild) -> None:
        try:
            self.bot.tree.add_command(self.faction_group, guild=guild, override=True)
            await self.bot.sync_guild_tree(guild)
            self._synced_guilds.add(guild.id)
            logger.info(f"/callout зарегистрирована на {guild.name} ({guild.id})")
        except discord.HTTPException as e:
            logger.error(f"Не удалось зарегистрировать /callout на {guild.id}: {e}")

    @commands.Cog.listener()
    async def on_ready(self):
        for guild in self.bot.guilds:
            if self._is_faction_guild(guild) and guild.id not in self._synced_guilds:
                await self.sync_guild_commands(guild)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        if self._is_faction_guild(guild):
            await self.sync_guild_commands(guild)


async def setup(bot):
    await bot.add_cog(CalloutsCog(bot))

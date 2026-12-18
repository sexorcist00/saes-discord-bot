"""
/role_links — привязки ролей фракционных серверов к ролям SAES (панель с кнопками).

Сама панель — bot/ui/role_links.py. Команда видна только на главном сервере
(глобальные команды копируются туда в main.on_ready) и только администраторам.
"""

import discord
from discord import app_commands
from discord.ext import commands

from bot.core.sync_engine import SyncEngine
from bot.ui import role_links
from bot.utils.logger import get_logger

logger = get_logger("cogs.role_links")


class RoleLinksCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sync_engine = None

    async def cog_load(self):
        self.sync_engine = SyncEngine(bot=self.bot, config=self.bot.config,
                                      db=self.bot.db, role_mapper=self.bot.role_mapper)
        logger.info("RoleLinksCog загружен")

    @app_commands.command(name="role_links",
                          description="Привязки ролей фракций к ролям SAES: список, привязать, изменить")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    async def role_links_cmd(self, interaction: discord.Interaction):
        await role_links.open_panel(self, interaction)


async def setup(bot):
    await bot.add_cog(RoleLinksCog(bot))

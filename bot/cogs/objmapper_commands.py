"""
Cog авторизации SAES Object Helper: выдача 6-значного токена привязки игрового скрипта.

Пользователь получает одноразовый токен (командой /objhelper link или кнопкой «Получить код»
в канале авторизации) и вводит его в скрипте. Скрипт обменивает токен на постоянный
auth_token через HTTP API (bot/api/server.py). Проверка членства в сервере и ролей
происходит на стороне API в момент обмена и при каждой валидации.

Канал авторизации: objmapper.auth_channel_id в конфиге — бот сам размещает там сообщение
с кнопкой при старте (если его там ещё нет). Вручную: /objhelper panel [канал].
"""

from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from bot.ui.objhelper_auth import (
    ObjHelperAuthView,
    build_panel_embed,
    message_has_auth_button,
    send_token,
)
from bot.utils.logger import get_logger

logger = get_logger("cogs.objmapper")

# Сколько последних сообщений канала смотреть, чтобы не дублировать кнопку при рестарте.
PANEL_SCAN_LIMIT = 50


class ObjMapperCog(commands.Cog):
    """Команды авторизации ObjMapper"""

    def __init__(self, bot):
        self.bot = bot
        self._ready_event_fired = False

    async def cog_load(self):
        # Постоянная кнопка «Получить код» (переживает рестарт).
        self.bot.add_view(ObjHelperAuthView(self.bot))
        logger.info("ObjMapperCog загружен (persistent view кнопки авторизации зарегистрирован)")

    @commands.Cog.listener()
    async def on_ready(self):
        if self._ready_event_fired:
            return
        self._ready_event_fired = True
        await self._ensure_panel()

    async def _find_panel(self, channel: discord.TextChannel) -> Optional[discord.Message]:
        """Уже размещённое ботом сообщение с кнопкой в канале (среди последних)."""
        me = self.bot.user
        async for message in channel.history(limit=PANEL_SCAN_LIMIT):
            if me and message.author.id == me.id and message_has_auth_button(message):
                return message
        return None

    async def _ensure_panel(self):
        """Разместить сообщение с кнопкой в канале из конфига, если его там ещё нет."""
        channel_id = self.bot.config.get_objmapper_auth_channel_id()
        if not channel_id:
            logger.info("Канал авторизации ObjHelper не настроен — автосоздание кнопки пропущено")
            return

        channel = self.bot.get_channel(channel_id)
        if not channel:
            logger.warning(f"Канал авторизации ObjHelper {channel_id} не найден")
            return

        try:
            if await self._find_panel(channel):
                logger.info(f"Кнопка авторизации ObjHelper уже есть в канале {channel.name}")
                return
            await channel.send(embed=build_panel_embed(), view=ObjHelperAuthView(self.bot))
            logger.info(f"Кнопка авторизации ObjHelper размещена в канале {channel.name}")
        except discord.Forbidden:
            logger.error(f"Нет прав читать/писать в канал авторизации ObjHelper {channel_id}")
        except Exception as e:  # noqa: BLE001
            logger.error(f"Ошибка размещения кнопки авторизации ObjHelper: {e}", exc_info=True)

    objmapper = app_commands.Group(
        name="objhelper", description="Авторизация скрипта SAES Object Helper"
    )

    @objmapper.command(name="link", description="Получить токен для входа в SAES Object Helper")
    async def link(self, interaction: discord.Interaction):
        """Выдать одноразовый 6-значный токен привязки."""
        await send_token(self.bot, interaction)

    @objmapper.command(
        name="panel", description="Разместить сообщение с кнопкой получения кода (админы)"
    )
    @app_commands.describe(channel="Канал для размещения (по умолчанию — текущий)")
    async def panel(
        self, interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None
    ):
        perms = getattr(interaction.user, "guild_permissions", None)
        if not (perms and perms.administrator):
            await interaction.response.send_message(
                "❌ Команда доступна только администраторам.", ephemeral=True
            )
            return

        target = channel or interaction.channel
        try:
            await target.send(embed=build_panel_embed(), view=ObjHelperAuthView(self.bot))
        except discord.Forbidden:
            await interaction.response.send_message(
                "❌ Нет прав для отправки в указанный канал.", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"✅ Кнопка авторизации размещена в {target.mention}", ephemeral=True
        )
        logger.info(f"Кнопка авторизации ObjHelper размещена в {target} ({interaction.user.id})")


async def setup(bot):
    await bot.add_cog(ObjMapperCog(bot))
    logger.info("ObjMapperCog добавлен в бота")

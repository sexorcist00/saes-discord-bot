"""
UI авторизации SAES Object Helper: выдача 6-значного токена привязки скрипта.

Токен выдаётся двумя путями с одинаковой логикой (issue_link_token):
  - слэш-команда /objhelper link;
  - постоянная кнопка «Получить код» в канале авторизации (ObjHelperAuthView).

Персистентность кнопки: timeout=None + фиксированный custom_id, view регистрируется
через bot.add_view() в cog_load, поэтому кнопка работает и после рестарта бота.
"""

import secrets
import time
from typing import Optional

import discord

from bot.ui.embeds import create_info_embed, create_error_embed
from bot.utils.logger import get_logger

logger = get_logger("ui.objhelper_auth")

AUTH_BUTTON_ID = "objhelper_get_token"

PANEL_TITLE = "🔑 Авторизация SAES Object Helper"
PANEL_TEXT = (
    "Нажмите кнопку ниже, чтобы получить код входа в скрипт **SAES Object Helper**.\n\n"
    "Код появится в сообщении, которое видите только вы. Введите его в окне "
    "авторизации скрипта — ник определится автоматически.\n"
    "Код одноразовый и действует ограниченное время. Никому его не передавайте."
)


def _generate_token() -> str:
    """6-значный числовой токен (как в callout)."""
    return "".join(secrets.choice("0123456789") for _ in range(6))


async def issue_link_token(bot, user_id: int) -> Optional[str]:
    """Создать и сохранить одноразовый токен привязки. None — не удалось.

    Исключения БД пробрасываются наверх (вызывающий показывает «внутренняя ошибка»).
    """
    ttl = bot.config.get_objmapper_token_ttl()
    expires_at = int(time.time()) + ttl

    # Уникальный токен (с запасом попыток на случай коллизии).
    for _ in range(10):
        candidate = _generate_token()
        if not await bot.db.get_objmapper_token(candidate):
            await bot.db.create_objmapper_token(str(user_id), candidate, str(expires_at))
            return candidate
    return None


def build_token_embed(token: str, ttl: int) -> discord.Embed:
    minutes = max(1, ttl // 60)
    return create_info_embed(
        message=(
            f"Ваш токен для входа в **SAES Object Helper**:\n\n"
            f"```\n{token}\n```\n"
            f"Введите его в окне авторизации скрипта (ник определится автоматически).\n"
            f"Токен действует **{minutes} мин** и работает один раз.\n\n"
            f"Никому не передавайте этот токен."
        ),
        title="🔑 SAES Object Helper — токен входа",
    )


def build_panel_embed() -> discord.Embed:
    return discord.Embed(title=PANEL_TITLE, description=PANEL_TEXT, color=discord.Color.blurple())


async def send_token(bot, interaction: discord.Interaction) -> None:
    """Общий обработчик: выдать токен пользователю interaction эфемерным сообщением."""
    await interaction.response.defer(ephemeral=True)
    try:
        token = await issue_link_token(bot, interaction.user.id)
    except Exception as e:  # noqa: BLE001
        logger.error(f"ObjMapper: ошибка сохранения токена: {e}", exc_info=True)
        await interaction.followup.send(
            embed=create_error_embed("Внутренняя ошибка. Попробуйте позже."), ephemeral=True
        )
        return

    if token is None:
        await interaction.followup.send(
            embed=create_error_embed("Не удалось сгенерировать токен. Попробуйте ещё раз."),
            ephemeral=True,
        )
        return

    ttl = bot.config.get_objmapper_token_ttl()
    await interaction.followup.send(embed=build_token_embed(token, ttl), ephemeral=True)
    logger.info(f"ObjMapper: выдан токен пользователю {interaction.user.id}")


class ObjHelperAuthView(discord.ui.View):
    """Постоянная кнопка «Получить код» для канала авторизации."""

    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(
        label="Получить код",
        emoji="🔑",
        custom_id=AUTH_BUTTON_ID,
        style=discord.ButtonStyle.green,
    )
    async def get_token(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_token(self.bot, interaction)


def message_has_auth_button(message: discord.Message) -> bool:
    """Есть ли в сообщении наша кнопка авторизации."""
    for row in getattr(message, "components", None) or []:
        for child in getattr(row, "children", None) or []:
            if getattr(child, "custom_id", None) == AUTH_BUTTON_ID:
                return True
    return False

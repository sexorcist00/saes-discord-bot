"""
UI запросника ролей фракций (порт role-manager из lspdmanager2).

Поток:
  1. Игрок жмёт «Запросить роли» в канале фракции (RequestEntryView, постоянная).
     Проверки: запросник настроен, игрок состоит в Discord САЕС, нет открытой
     заявки, не истёк кулдаун.
  2. Форма (RequestModal): IC-ник, OOC-ник, нужные роли, форумный аккаунт.
  3. Карточка заявки уходит в канал проверки фракции. На ней:
     «Выполнено» / «Отклонить» / «Изменить никнейм» / «Настройки» и
     каскадный выбор пресета (категории → подкатегории → пресеты, с листанием).
  4. Выбор пресета → подтверждение со списком ролей → бот выдаёт роли.

Все компоненты карточки — DynamicItem: состояние (категория, страница) зашито
в custom_id, а заявка находится в БД по ID сообщения. Поэтому после рестарта
ничего не нужно перевешивать на конкретные сообщения.
"""

from __future__ import annotations

from typing import List, Optional

import discord

from bot.cogs.membership import is_member_of_main
from bot.core import faction_requests as core
from bot.database.faction_requests import FactionRequestsRepository, FactionSettings
from bot.utils.logger import get_logger

logger = get_logger("ui.faction_requests")

MAX_SELECT_OPTIONS = 25


def repo_of(client) -> FactionRequestsRepository:
    return client.faction_requests


async def dm_user(user: Optional[discord.abc.User], text: str) -> bool:
    """Best-effort ЛС. Возвращает False, если ЛС закрыты/ошибка."""
    if user is None:
        return False
    try:
        await user.send(text[:2000])
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def resolve_user(client, user_id: int) -> Optional[discord.User]:
    user = client.get_user(user_id)
    if user is not None:
        return user
    try:
        return await client.fetch_user(user_id)
    except discord.HTTPException:
        return None


async def resolve_member(guild: discord.Guild, user_id: int) -> Optional[discord.Member]:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await guild.fetch_member(user_id)
    except discord.HTTPException:
        return None


async def reply(interaction: discord.Interaction, text: str, **kwargs) -> None:
    """Ответить эфемерно, независимо от того, был ли уже ответ на interaction."""
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True, **kwargs)
    else:
        await interaction.response.send_message(text, ephemeral=True, **kwargs)


# ═══════════════════════════ 1. Кнопка подачи ═══════════════════════════


def entry_embed(guild: discord.Guild) -> discord.Embed:
    return discord.Embed(
        title="Запрос ролей",
        description=(
            f"Нажмите кнопку ниже, чтобы запросить роли на сервере **{guild.name}**.\n\n"
            "• Укажите никнейм персонажа и OOC-никнейм — по ним вас найдут.\n"
            "• Перед подачей нужно состоять в Discord-сервере сообщества **САЕС**.\n"
            "• Решение придёт в личные сообщения."
        ),
        color=discord.Color.blurple(),
    )


class RequestEntryView(discord.ui.View):
    """Постоянная кнопка в канале фракции (один custom_id на все серверы)."""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Запросить роли", emoji="✉️", style=discord.ButtonStyle.green, custom_id="fr:open"
    )
    async def open_request(self, interaction: discord.Interaction, button: discord.ui.Button):
        client = interaction.client
        guild = interaction.guild
        if guild is None:
            return
        repo = repo_of(client)
        settings = await repo.get_settings(guild.id)
        if settings is None or not settings.is_ready:
            await reply(interaction, "❌ Приём заявок на этом сервере сейчас не работает. "
                                     "Сообщите руководству фракции.")
            return

        if not await is_member_of_main(client, interaction.user.id):
            await reply(
                interaction,
                "❌ Чтобы запросить роли, сначала вступите в Discord-сервер сообщества "
                "**САЕС**, затем повторите попытку.",
            )
            return

        pending_id = await repo.has_pending_request(guild.id, interaction.user.id)
        if pending_id:
            await reply(interaction, "⏳ У вас уже есть заявка на рассмотрении. Дождитесь решения.")
            return

        member = interaction.user if isinstance(interaction.user, discord.Member) else None
        if member is None or not core.is_reviewer(settings, member):
            age = await repo.get_last_request_age_seconds(guild.id, interaction.user.id)
            wait = core.cooldown_remaining_minutes(age, settings.cooldown_minutes)
            if wait:
                await reply(interaction, f"⏳ Подождите ещё {wait} мин. перед новой заявкой.")
                return

        await interaction.response.send_modal(RequestModal(settings))


# ═══════════════════════════ 2. Форма заявки ═══════════════════════════


class RequestModal(discord.ui.Modal, title="Запрос ролей"):
    ic_nickname = discord.ui.TextInput(
        label="Никнейм персонажа (IC)", placeholder="Например: John Doe", max_length=64
    )
    ooc_nickname = discord.ui.TextInput(
        label="Ваш OOC-никнейм", placeholder="Например: JohnPlayer", max_length=32
    )
    requested_roles = discord.ui.TextInput(
        label="Какие роли нужны",
        style=discord.TextStyle.long,
        placeholder="Например: Officer II, Patrol Division",
        max_length=300,
    )
    forum_account = discord.ui.TextInput(
        label="Форумный аккаунт",
        placeholder="Ссылка на профиль; в профиле должен быть указан Discord",
        max_length=200,
    )

    def __init__(self, settings: FactionSettings):
        super().__init__()
        self.settings = settings
        self.forum_account.label = settings.forum_label_text

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        client = interaction.client
        guild = interaction.guild
        repo = repo_of(client)

        # Настройки могли поменяться, пока игрок заполнял форму
        settings = await repo.get_settings(guild.id)
        if settings is None or not settings.is_ready:
            await interaction.followup.send("❌ Приём заявок сейчас выключен.", ephemeral=True)
            return
        channel = guild.get_channel(settings.review_channel_id)
        if not isinstance(channel, discord.TextChannel):
            logger.error(f"[{guild.id}] Канал проверки {settings.review_channel_id} не найден")
            await interaction.followup.send(
                "❌ Канал для заявок не найден. Сообщите руководству фракции.", ephemeral=True
            )
            return
        # Защита от двойной отправки формы
        if await repo.has_pending_request(guild.id, interaction.user.id):
            await interaction.followup.send("⏳ У вас уже есть заявка на рассмотрении.", ephemeral=True)
            return

        member = await resolve_member(guild, interaction.user.id)
        embed = core.build_request_embed(
            user=interaction.user,
            member=member,
            ic_nickname=self.ic_nickname.value,
            ooc_nickname=self.ooc_nickname.value,
            requested_roles=self.requested_roles.value,
            forum_account=self.forum_account.value,
            forum_label=settings.forum_label_text,
        )
        view = await build_review_view(repo, guild)
        try:
            message = await channel.send(embed=embed, view=view)
        except discord.HTTPException as e:
            logger.error(f"[{guild.id}] Не удалось отправить заявку в канал проверки: {e}")
            await interaction.followup.send(
                "❌ Не удалось отправить заявку (у бота нет доступа к каналу проверки). "
                "Сообщите руководству фракции.",
                ephemeral=True,
            )
            return

        try:
            await repo.create_request(
                message_id=message.id,
                guild_id=guild.id,
                channel_id=channel.id,
                user_id=interaction.user.id,
                ic_nickname=self.ic_nickname.value.strip(),
                ooc_nickname=self.ooc_nickname.value.strip(),
                requested_roles=self.requested_roles.value.strip(),
                forum_account=self.forum_account.value.strip(),
                embed=embed.to_dict(),
            )
        except Exception as e:  # noqa: BLE001 — без записи в БД карточка бесполезна
            logger.error(f"[{guild.id}] Ошибка сохранения заявки: {e}", exc_info=True)
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            await interaction.followup.send("❌ Ошибка сохранения заявки, попробуйте позже.", ephemeral=True)
            return

        logger.info(f"[{guild.id}] Новая заявка {message.id} от {interaction.user} ({interaction.user.id})")
        await interaction.followup.send(
            "✅ Заявка отправлена. Решение придёт в личные сообщения — не закрывайте их.",
            ephemeral=True,
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Ошибка формы заявки: {error}", exc_info=error)
        await reply(interaction, "Упс! Что-то пошло не так. Попробуйте ещё раз.")


# ═══════════════════════ 3. Карточка заявки (проверка) ═══════════════════════


async def build_review_view(
    repo: FactionRequestsRepository,
    guild: discord.Guild,
    category_id: Optional[int] = None,
    page: int = 0,
) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for action in ("done", "reject", "nick", "settings"):
        view.add_item(ReviewActionButton(action))
    select = PresetNavSelect(category_id, page)
    total_pages = await select.load(repo, guild)
    view.add_item(select)
    if total_pages > 1:
        view.add_item(PresetPageButton(category_id, page, "p", disabled=page <= 0))
        view.add_item(PresetPageButton(category_id, page, "n", disabled=page >= total_pages - 1))
    return view


async def load_request_context(interaction: discord.Interaction):
    """
    Общая проверка для всех действий с карточкой: заявка существует, pending,
    нажавший — проверяющий этой фракции. Возвращает (repo, settings, request) или None.
    """
    client = interaction.client
    guild = interaction.guild
    repo = repo_of(client)
    settings = await repo.get_settings(guild.id) if guild else None
    request = await repo.get_request(interaction.message.id) if interaction.message else None
    if request is None or guild is None or request["guild_id"] != guild.id:
        await reply(interaction, "❌ Заявка не найдена в базе.")
        return None
    if not core.is_reviewer(settings, interaction.user):
        await reply(interaction, "❌ У вас нет прав на обработку заявок.")
        return None
    if request["status"] != "pending":
        await reply(interaction, "ℹ️ Эта заявка уже обработана.")
        return None
    return repo, settings, request


async def close_card(
    message: discord.Message, *, color: discord.Color, footer: str
) -> Optional[discord.Embed]:
    """Перекрасить карточку, подписать и убрать компоненты."""
    embed = message.embeds[0] if message.embeds else discord.Embed(title="Заявка")
    embed.color = color
    embed.set_footer(text=footer[:2048])
    try:
        await message.edit(embed=embed, view=None)
    except discord.HTTPException as e:
        logger.warning(f"Не удалось обновить карточку заявки {message.id}: {e}")
    return embed


class ReviewActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fr:act:(?P<action>done|reject|nick|settings)",
):
    LOOK = {
        "done": ("Выполнено", discord.ButtonStyle.green, None),
        "reject": ("Отклонить", discord.ButtonStyle.red, None),
        "nick": ("Изменить никнейм", discord.ButtonStyle.blurple, None),
        "settings": ("Настройки", discord.ButtonStyle.gray, "⚙️"),
    }

    def __init__(self, action: str):
        label, style, emoji = self.LOOK[action]
        super().__init__(
            discord.ui.Button(label=label, style=style, emoji=emoji, custom_id=f"fr:act:{action}", row=0)
        )
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        if self.action == "settings":
            await self._open_settings(interaction)
            return
        ctx = await load_request_context(interaction)
        if ctx is None:
            return
        repo, settings, request = ctx
        if self.action == "done":
            await self._done(interaction, repo, request)
        elif self.action == "reject":
            await self._reject(interaction, repo, request)
        elif self.action == "nick":
            await self._nick(interaction, request)

    async def _open_settings(self, interaction: discord.Interaction):
        from bot.ui.faction_settings import open_settings_menu
        await open_settings_menu(interaction)

    async def _done(self, interaction, repo, request):
        """Закрыть заявку без выдачи ролей ботом (роли выданы вручную)."""
        if not await repo.finish_request(
            request["message_id"], status="approved", finished_by=interaction.user.id
        ):
            await reply(interaction, "ℹ️ Эта заявка уже обработана.")
            return
        await interaction.response.defer()
        await close_card(
            interaction.message,
            color=discord.Color.green(),
            footer=f"Выполнено: {interaction.user.display_name}",
        )
        user = await resolve_user(interaction.client, request["user_id"])
        delivered = await dm_user(
            user, f"✅ Ваш запрос ролей на сервере **{interaction.guild.name}** выполнен."
        )
        note = "" if delivered else "\n⚠️ ЛС игрока закрыты — уведомление не доставлено."
        await interaction.followup.send(f"✅ Заявка закрыта как выполненная.{note}", ephemeral=True)

    async def _reject(self, interaction, repo, request):
        reasons = await repo.list_reasons(interaction.guild.id)
        view = RejectReasonView(interaction.message, request, reasons)
        await interaction.response.send_message(
            "Выберите причину отказа:", view=view, ephemeral=True
        )

    async def _nick(self, interaction, request):
        member = await resolve_member(interaction.guild, request["user_id"])
        if member is None:
            await reply(interaction, "❌ Игрок больше не на сервере.")
            return
        new_nick = core.build_nickname(request["ic_nickname"] or "", request["ooc_nickname"] or "")
        view = ConfirmNicknameView(interaction.message, member, new_nick)
        await interaction.response.send_message(
            f"**Изменение никнейма**\nСейчас: `{member.display_name}`\nСтанет: `{new_nick}`",
            view=view,
            ephemeral=True,
        )


def _pack(category_id: Optional[int]) -> str:
    return "r" if category_id is None else str(category_id)


def _unpack(raw: str) -> Optional[int]:
    return None if raw == "r" else int(raw)


class PresetNavSelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"fr:nav:(?P<cat>r|\d+):(?P<page>\d+)",
):
    """Каскадный выбор пресета. Опции строятся при отрисовке карточки."""

    def __init__(self, category_id: Optional[int], page: int = 0):
        super().__init__(
            discord.ui.Select(
                custom_id=f"fr:nav:{_pack(category_id)}:{page}",
                placeholder="Выберите пресет ролей…",
                options=[discord.SelectOption(label="…", value="none")],
                row=1,
            )
        )
        self.category_id = category_id
        self.page = page

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(_unpack(match["cat"]), int(match["page"]))

    async def load(self, repo: FactionRequestsRepository, guild: discord.Guild) -> int:
        """Заполнить опции; вернуть число страниц пресетов на этом уровне."""
        categories = await repo.list_categories(guild.id, self.category_id)
        presets = await repo.list_presets(guild.id, self.category_id)
        options: List[discord.SelectOption] = []
        if self.category_id is not None:
            options.append(discord.SelectOption(label="Назад", value="back", emoji="↩️"))
        # Категории не листаются: на уровне их немного; если больше — обрежем
        for cat in categories[: MAX_SELECT_OPTIONS - len(options) - 1]:
            options.append(discord.SelectOption(
                label=cat["name"][:100],
                value=f"cat_{cat['category_id']}",
                emoji=core.parse_emoji(cat.get("emoji"), guild) or "📁",
            ))
        per_page = max(1, MAX_SELECT_OPTIONS - len(options))
        total_pages = max(1, -(-len(presets) // per_page))
        self.page = min(self.page, total_pages - 1)
        for preset in presets[self.page * per_page:(self.page + 1) * per_page]:
            desc = preset.get("description")
            options.append(discord.SelectOption(
                label=preset["name"][:100],
                value=f"preset_{preset['preset_id']}",
                description=(desc[:97] + "…") if desc and len(desc) > 100 else desc,
                emoji=core.parse_emoji(preset.get("emoji"), guild),
            ))
        if not options:
            options.append(discord.SelectOption(
                label="Пресетов нет", value="none",
                description="Создайте их через кнопку «Настройки»",
            ))

        path = await repo.category_path(guild.id, self.category_id)
        placeholder = path or "Выберите пресет ролей…"
        if total_pages > 1:
            placeholder += f" (стр. {self.page + 1}/{total_pages})"
        self.item.options = options
        self.item.placeholder = placeholder[:150]
        self.item.custom_id = f"fr:nav:{_pack(self.category_id)}:{self.page}"
        return total_pages

    async def callback(self, interaction: discord.Interaction):
        value = self.item.values[0] if self.item.values else "none"
        if value == "none":
            await interaction.response.defer()
            return
        ctx = await load_request_context(interaction)
        if ctx is None:
            return
        repo, settings, request = ctx
        guild = interaction.guild

        if value == "back" or value.startswith("cat_"):
            if value == "back":
                cat = await repo.get_category(guild.id, self.category_id) if self.category_id else None
                target = cat["parent_id"] if cat else None
            else:
                target = int(value[4:])
            view = await build_review_view(repo, guild, target, 0)
            await interaction.response.edit_message(view=view)
            return

        if value.startswith("preset_"):
            preset = await repo.get_preset(guild.id, int(value[7:]))
            if preset is None:
                await reply(interaction, "❌ Пресет не найден (возможно, удалён).")
                return
            department = await repo.get_department_role_id(guild.id, preset["category_id"])
            role_ids = core.compose_preset_roles(
                base_role_id=settings.base_role_id,
                department_role_id=department,
                group_role_id=preset.get("group_role_id"),
                preset_role_ids=preset["role_ids"],
            )
            names = core.format_role_names(guild, role_ids)
            roles_list = "\n".join(f"— {n}" for n in names) or "— (пусто)"
            view = ConfirmPresetView(interaction.message, request, preset, role_ids)
            await interaction.response.send_message(
                f"Пресет **{preset['name']}**. Игроку <@{request['user_id']}> будут выданы роли:\n"
                f"{roles_list}",
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class PresetPageButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fr:page:(?P<cat>r|\d+):(?P<page>\d+):(?P<dir>p|n)",
):
    def __init__(self, category_id: Optional[int], page: int, direction: str, disabled: bool = False):
        super().__init__(
            discord.ui.Button(
                label="◀ Пред" if direction == "p" else "След ▶",
                style=discord.ButtonStyle.gray,
                custom_id=f"fr:page:{_pack(category_id)}:{page}:{direction}",
                disabled=disabled,
                row=2,
            )
        )
        self.category_id = category_id
        self.page = page
        self.direction = direction

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(_unpack(match["cat"]), int(match["page"]), match["dir"])

    async def callback(self, interaction: discord.Interaction):
        ctx = await load_request_context(interaction)
        if ctx is None:
            return
        repo = ctx[0]
        target = self.page - 1 if self.direction == "p" else self.page + 1
        view = await build_review_view(repo, interaction.guild, self.category_id, max(0, target))
        await interaction.response.edit_message(view=view)


# ─────────────────────────── Подтверждение пресета ───────────────────────────


class ConfirmPresetView(discord.ui.View):
    def __init__(self, card: discord.Message, request: dict, preset: dict, role_ids: List[int]):
        super().__init__(timeout=120)
        self.card = card
        self.request = request
        self.preset = preset
        self.role_ids = role_ids

    @discord.ui.button(label="Выдать", style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        client = interaction.client
        guild = interaction.guild
        repo = repo_of(client)
        settings = await repo.get_settings(guild.id)
        if not core.is_reviewer(settings, interaction.user):
            await interaction.edit_original_response(content="❌ Нет прав.", view=None)
            return

        member = await resolve_member(guild, self.request["user_id"])
        if member is None:
            await interaction.edit_original_response(
                content="❌ Игрок больше не на сервере фракции. Отклоните заявку.", view=None
            )
            return
        if not await is_member_of_main(client, member.id):
            await interaction.edit_original_response(
                content="❌ Игрок не состоит в Discord САЕС — роли выдать нельзя. "
                        "Отклоните заявку или попросите игрока вступить.",
                view=None,
            )
            return

        # Захватываем заявку атомарно: второй проверяющий получит «уже обработана»
        if not await repo.finish_request(
            self.request["message_id"],
            status="approved",
            finished_by=interaction.user.id,
            applied_preset_id=self.preset["preset_id"],
        ):
            await interaction.edit_original_response(content="ℹ️ Заявку уже обработали.", view=None)
            return

        result = await core.grant_roles(
            guild, member, self.role_ids,
            reason=f"Заявка: пресет «{self.preset['name']}», выдал {interaction.user}",
        )
        if not result.any_success:
            # Ничего не выдано — возвращаем заявку в очередь, чтобы её не потерять
            await repo.reopen_request(self.request["message_id"])
            await interaction.edit_original_response(
                content="❌ Ни одна роль не выдана, заявка осталась открытой:\n"
                        + "\n".join(f"— {f}" for f in result.failed),
                view=None,
            )
            return

        granted = [r.name for r in result.granted]
        footer = f"Пресет «{self.preset['name']}» выдан: {interaction.user.display_name}"
        if result.failed:
            footer += f"\n⚠ Не выдано: {', '.join(result.failed)}"
        embed = await close_card(self.card, color=discord.Color.green(), footer=footer)
        if embed is not None:
            await repo.set_request_embed(self.card.id, embed.to_dict())

        dm = f"✅ Ваш запрос ролей на сервере **{guild.name}** одобрен."
        if granted:
            dm += f"\nВыданы роли: {', '.join(granted)}"
        if result.failed:
            dm += "\nЧасть ролей не выдана автоматически — обратитесь к руководству фракции."
        delivered = await dm_user(member, dm)

        lines = [f"✅ Выдано: {', '.join(granted) or '—'}"]
        if result.already_had:
            lines.append(f"Уже были: {', '.join(r.name for r in result.already_had)}")
        if result.failed:
            lines.append("⚠️ Не выдано:\n" + "\n".join(f"— {f}" for f in result.failed))
        if not delivered:
            lines.append("⚠️ ЛС игрока закрыты — уведомление не доставлено.")
        await interaction.edit_original_response(content="\n".join(lines), view=None)
        logger.info(
            f"[{guild.id}] Заявка {self.card.id}: пресет {self.preset['preset_id']} выдан "
            f"{member.id} проверяющим {interaction.user.id}; failed={len(result.failed)}"
        )

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.gray)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Отменено.", view=None)


# ─────────────────────────────── Отказ ───────────────────────────────


async def apply_rejection(
    interaction: discord.Interaction,
    card: discord.Message,
    request: dict,
    reason: str,
    dm_template: Optional[str] = None,
) -> None:
    """Закрыть заявку отказом. interaction должен быть ещё без ответа."""
    repo = repo_of(interaction.client)
    if not await repo.finish_request(
        request["message_id"], status="rejected",
        finished_by=interaction.user.id, reject_reason=reason,
    ):
        await reply(interaction, "ℹ️ Заявку уже обработали.")
        return
    await interaction.response.defer(ephemeral=True)
    embed = await close_card(
        card, color=discord.Color.red(),
        footer=f"Отклонено: {interaction.user.display_name}. Причина: {reason}",
    )
    if embed is not None:
        await repo.set_request_embed(card.id, embed.to_dict())
    user = await resolve_user(interaction.client, request["user_id"])
    text = dm_template or (
        f"❌ Ваш запрос ролей на сервере **{interaction.guild.name}** отклонён.\nПричина: {reason}"
    )
    delivered = await dm_user(user, text)
    note = "" if delivered else "\n⚠️ ЛС игрока закрыты — уведомление не доставлено."
    await interaction.followup.send(f"Заявка отклонена. Причина: {reason}{note}", ephemeral=True)


class RejectReasonView(discord.ui.View):
    def __init__(self, card: discord.Message, request: dict, reasons: List[dict]):
        super().__init__(timeout=300)
        self.card = card
        self.request = request
        self.reasons = {str(r["reason_id"]): r for r in reasons}
        options = [
            discord.SelectOption(label=r["reason_text"][:100], value=str(r["reason_id"]), emoji="📋")
            for r in reasons[: MAX_SELECT_OPTIONS - 1]
        ]
        options.append(discord.SelectOption(
            label="Свой текст…", value="custom", emoji="✏️", description="Написать причину вручную"
        ))
        select = discord.ui.Select(placeholder="Причина отказа…", options=options)
        select.callback = self._on_select
        self.add_item(select)
        self._select = select

    async def _on_select(self, interaction: discord.Interaction):
        value = self._select.values[0]
        if value == "custom":
            await interaction.response.send_modal(RejectModal(self.card, self.request))
            return
        reason = self.reasons.get(value)
        if reason is None:
            await reply(interaction, "❌ Причина не найдена.")
            return
        await apply_rejection(
            interaction, self.card, self.request, reason["reason_text"], reason.get("dm_template")
        )


class RejectModal(discord.ui.Modal, title="Причина отказа"):
    reason = discord.ui.TextInput(
        label="Причина отказа",
        style=discord.TextStyle.long,
        placeholder="Например: недостаточно информации",
        max_length=300,
    )

    def __init__(self, card: discord.Message, request: dict):
        super().__init__()
        self.card = card
        self.request = request

    async def on_submit(self, interaction: discord.Interaction):
        await apply_rejection(interaction, self.card, self.request, self.reason.value.strip())

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Ошибка формы отказа: {error}", exc_info=error)
        await reply(interaction, "Упс! Что-то пошло не так.")


# ─────────────────────────────── Никнейм ───────────────────────────────


class ConfirmNicknameView(discord.ui.View):
    def __init__(self, card: discord.Message, member: discord.Member, new_nick: str):
        super().__init__(timeout=180)
        self.card = card
        self.member = member
        self.new_nick = new_nick

    @discord.ui.button(label="Изменить", style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        try:
            await self.member.edit(nick=self.new_nick, reason=f"Заявка на роли, {interaction.user}")
        except discord.Forbidden:
            await interaction.response.edit_message(
                content="❌ У бота нет прав менять ник этому игроку (роль игрока выше роли бота?).",
                view=None,
            )
            return
        except discord.HTTPException as e:
            await interaction.response.edit_message(content=f"❌ Ошибка Discord: {e}", view=None)
            return

        repo = repo_of(interaction.client)
        await repo.mark_nickname_changed(self.card.id)
        if self.card.embeds:
            embed = self.card.embeds[0]
            core.set_nick_status(embed, f"{core.NICK_CHANGED}: `{self.new_nick}`")
            try:
                await self.card.edit(embed=embed)
                await repo.set_request_embed(self.card.id, embed.to_dict())
            except discord.HTTPException:
                pass
        await interaction.response.edit_message(
            content=f"✅ Никнейм изменён на `{self.new_nick}`", view=None
        )

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.gray)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Отменено.", view=None)


DYNAMIC_ITEMS = (ReviewActionButton, PresetNavSelect, PresetPageButton)

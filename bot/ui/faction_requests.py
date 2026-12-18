"""
UI запросника ролей фракций на Components V2 (порт role-manager из lspdmanager2).

Поток:
  1. Игрок жмёт «Запросить роли» в канале фракции (EntryButton, DynamicItem).
     Проверки: запросник настроен, игрок состоит в Discord САЕС, нет открытой
     заявки, не истёк кулдаун.
  2. Форма (RequestModal): IC-ник, OOC-ник, отдел (список), должность/роли,
     форумный аккаунт.
  3. Карточка заявки уходит в канал проверки фракции: контейнер с данными игрока,
     кнопки «Выполнено» / «Отклонить» / «Изменить никнейм» / «Настройки» и
     каскадный выбор пресета, который сразу открыт в отделе, выбранном игроком.
  4. Выбор пресета → подтверждение со списком ролей → бот выдаёт роли.

Карточка не хранит своё оформление: она целиком перерисовывается из строки
заявки в БД (render_card). Все интерактивные элементы — DynamicItem: состояние
(категория, страница) зашито в custom_id, заявка ищется по ID сообщения, так
что после рестарта ничего не нужно перевешивать.
"""

from __future__ import annotations

from typing import List, Optional

import discord

from bot.cogs.membership import is_member_of_main
from bot.core import faction_requests as core
from bot.database.faction_requests import FactionRequestsRepository, FactionSettings
from bot.ui import v2
from bot.utils.logger import get_logger

logger = get_logger("ui.faction_requests")

MAX_SELECT_OPTIONS = 25
_UNSET = object()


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


async def reply(interaction: discord.Interaction, text: str) -> None:
    """Короткий эфемерный ответ обычным текстом (не V2)."""
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


# ═══════════════════════════ 1. Кнопка подачи ═══════════════════════════


def invite_button(url: str, label: str = "Вступить в САЕС") -> discord.ui.Button:
    return discord.ui.Button(label=label, emoji="🔗", style=discord.ButtonStyle.link, url=url)


def entry_view(guild: discord.Guild, invite_url: Optional[str] = None) -> discord.ui.LayoutView:
    """Сообщение с кнопкой «Запросить роли» для канала фракции."""
    saes = f"[САЕС]({invite_url})" if invite_url else "**САЕС**"
    buttons: List[discord.ui.Item] = [EntryButton()]
    if invite_url:
        buttons.append(invite_button(invite_url, "Сервер САЕС"))
    return v2.panel(
        f"## ✉️ Запрос ролей\nЗапросите роли на сервере **{v2.esc(guild.name)}**.",
        v2.sep(),
        v2.bullet_list([
            "Укажите никнейм персонажа и OOC-никнейм — по ним вас найдут.",
            "Выберите отдел и напишите должность.",
            f"Нужно состоять в Discord-сервере сообщества {saes}.",
            "Решение придёт в личные сообщения — не закрывайте их.",
        ]),
        v2.row(*buttons),
        color=v2.COLOR_INFO,
    )


def membership_required_view(invite_url: Optional[str], *, rechecked: bool = False) -> discord.ui.LayoutView:
    """Эфемерное сообщение игроку без членства в САЕС: ссылка + повторная проверка."""
    body = ("Роли фракции выдаются только участникам Discord-сервера сообщества САЕС. "
            "Вступите и нажмите «Проверить снова».")
    if not invite_url:
        body = ("Роли фракции выдаются только участникам Discord-сервера сообщества САЕС. "
                "Приглашение можно получить у руководства фракции; после вступления "
                "нажмите «Проверить снова».")
    if rechecked:
        body += "\n-# ⚠️ Мы всё ещё не видим вас на сервере САЕС. Проверьте, что вступили этим же аккаунтом."
    buttons: List[discord.ui.Item] = []
    if invite_url:
        buttons.append(invite_button(invite_url))
    buttons.append(RecheckButton())
    return v2.panel(
        f"### Нужно вступить в САЕС\n{body}",
        v2.row(*buttons),
        color=v2.COLOR_PENDING,
    )


async def check_can_request(interaction: discord.Interaction, *, rechecked: bool = False):
    """
    Все проверки перед открытием формы. Если подать заявку нельзя — сам отвечает
    игроку и возвращает None; иначе возвращает настройки фракции.
    rechecked — вызов из «Проверить снова»: ответ правит то же эфемерное сообщение.
    """
    client = interaction.client
    guild = interaction.guild
    if guild is None:
        return None
    repo = repo_of(client)
    settings = await repo.get_settings(guild.id)
    if settings is None or not settings.is_ready:
        await _answer(interaction, rechecked, "❌ Приём заявок на этом сервере сейчас не работает. "
                                              "Сообщите руководству фракции.")
        return None

    if not await is_member_of_main(client, interaction.user.id):
        view = membership_required_view(client.config.get_main_invite_url(), rechecked=rechecked)
        if rechecked:
            await interaction.response.edit_message(view=view)
        else:
            await interaction.response.send_message(view=view, ephemeral=True)
        return None

    pending_id = await repo.has_pending_request(guild.id, interaction.user.id)
    if pending_id and not await card_exists(guild, await repo.get_request(pending_id)):
        # Карточку удалили (или весь канал проверки), пока бот не видел, —
        # иначе игрок навсегда застрял бы с «заявкой на рассмотрении»
        await repo.mark_request_deleted(pending_id)
        logger.info(f"[{guild.id}] Карточка {pending_id} не найдена — заявка помечена deleted")
        pending_id = None
    if pending_id:
        await _answer(interaction, rechecked, "⏳ У вас уже есть заявка на рассмотрении. Дождитесь решения.")
        return None

    member = interaction.user if isinstance(interaction.user, discord.Member) else None
    if member is None or not core.is_reviewer(settings, member):
        age = await repo.get_last_request_age_seconds(guild.id, interaction.user.id)
        wait = core.cooldown_remaining_minutes(age, settings.cooldown_minutes)
        if wait:
            await _answer(interaction, rechecked, f"⏳ Подождите ещё {wait} мин. перед новой заявкой.")
            return None
    return settings


async def card_exists(guild: discord.Guild, request: Optional[dict]) -> bool:
    """
    Есть ли ещё карточка заявки. False — только когда точно известно, что её нет
    (удалены сообщение или канал); при сбоях и нехватке прав считаем, что есть.
    """
    if request is None:
        return False
    channel = guild.get_channel(request["channel_id"])
    if channel is None:
        return False
    if not isinstance(channel, discord.TextChannel):
        return True
    try:
        await channel.fetch_message(request["message_id"])
    except discord.NotFound:
        return False
    except discord.HTTPException:
        return True
    return True


async def _answer(interaction: discord.Interaction, rechecked: bool, text: str) -> None:
    if rechecked:
        await interaction.response.edit_message(view=v2.notice(text))
    else:
        await reply(interaction, text)


async def open_request_form(interaction: discord.Interaction, settings: FactionSettings) -> None:
    departments = await repo_of(interaction.client).list_categories(interaction.guild.id, None)
    await interaction.response.send_modal(RequestModal(settings, departments, interaction.guild))


class EntryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fr:open"):
    """Кнопка подачи. Один custom_id на все серверы; сервер берётся из interaction."""

    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Запросить роли", emoji="✉️", style=discord.ButtonStyle.green, custom_id="fr:open"
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        settings = await check_can_request(interaction)
        if settings is not None:
            await open_request_form(interaction, settings)


class RecheckButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fr:recheck"):
    """«Проверить снова» после вступления в САЕС: при успехе сразу открывает форму."""

    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Проверить снова", emoji="🔄", style=discord.ButtonStyle.green, custom_id="fr:recheck"
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        settings = await check_can_request(interaction, rechecked=True)
        if settings is not None:
            await open_request_form(interaction, settings)


# ═══════════════════════════ 2. Форма заявки ═══════════════════════════

DEPARTMENT_NONE = "none"


class RequestModal(discord.ui.Modal):
    def __init__(self, settings: FactionSettings, departments: List[dict],
                 guild: Optional[discord.Guild] = None):
        super().__init__(title="Запрос ролей")
        self.settings = settings
        self.ic_nickname = discord.ui.TextInput(placeholder="Например: John Doe", max_length=64)
        self.ooc_nickname = discord.ui.TextInput(placeholder="Например: JohnPlayer", max_length=32)
        self.requested_roles = discord.ui.TextInput(
            style=discord.TextStyle.long,
            placeholder="Например: Police Officer II, патрульный",
            max_length=300,
        )
        self.forum_account = discord.ui.TextInput(
            placeholder="Ссылка на профиль; в профиле должен быть указан Discord", max_length=200
        )
        self.department: Optional[discord.ui.Select] = None

        self.add_item(discord.ui.Label(text="Никнейм персонажа (IC)", component=self.ic_nickname))
        self.add_item(discord.ui.Label(text="Ваш OOC-никнейм", component=self.ooc_nickname))
        if departments:
            options = [
                discord.SelectOption(
                    label=d["name"][:100], value=str(d["category_id"]),
                    emoji=core.parse_emoji(d.get("emoji"), guild),
                )
                for d in departments[: MAX_SELECT_OPTIONS - 1]
            ]
            options.append(discord.SelectOption(
                label="Другое / не знаю", value=DEPARTMENT_NONE, emoji="❔"
            ))
            self.department = discord.ui.Select(placeholder="Выберите отдел", options=options)
            self.add_item(discord.ui.Label(
                text="Отдел", description="Куда вы вступаете или переводитесь",
                component=self.department,
            ))
        self.add_item(discord.ui.Label(
            text="Должность и нужные роли", component=self.requested_roles
        ))
        self.add_item(discord.ui.Label(text=settings.forum_label_text, component=self.forum_account))

    @property
    def department_id(self) -> Optional[int]:
        if self.department is None or not self.department.values:
            return None
        value = self.department.values[0]
        return None if value == DEPARTMENT_NONE else int(value)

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

        department_id = self.department_id
        if department_id is not None and await repo.get_category(guild.id, department_id) is None:
            department_id = None  # отдел удалили, пока игрок заполнял форму

        member = await resolve_member(guild, interaction.user.id)
        request = {
            "message_id": 0,
            "guild_id": guild.id,
            "channel_id": channel.id,
            "user_id": interaction.user.id,
            "ic_nickname": self.ic_nickname.value.strip(),
            "ooc_nickname": self.ooc_nickname.value.strip(),
            "requested_roles": self.requested_roles.value.strip(),
            "forum_account": self.forum_account.value.strip(),
            "category_id": department_id,
            "snapshot": core.make_snapshot(interaction.user, member),
            "status": "pending",
            "created_at": discord.utils.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        }
        view = await render_card(repo, guild, request)
        try:
            # Пингуем только роли проверяющих; правки карточки потом никого не зовут
            ping = discord.AllowedMentions(
                everyone=False, users=False,
                roles=[discord.Object(id=r) for r in reviewer_ping_ids(settings)],
            )
            message = await channel.send(view=view, allowed_mentions=ping)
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
                ic_nickname=request["ic_nickname"],
                ooc_nickname=request["ooc_nickname"],
                requested_roles=request["requested_roles"],
                forum_account=request["forum_account"],
                category_id=department_id,
                snapshot=request["snapshot"],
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


def _forum_value(value: str) -> str:
    value = (value or "").strip()
    # Ссылку не экранируем — иначе она перестанет быть кликабельной
    if value.startswith(("http://", "https://")) and " " not in value:
        return v2.clip(value, 200)
    return v2.esc(v2.clip(value, 200))


async def _status_block(repo, guild: discord.Guild, request: dict) -> str:
    status = request.get("status", "pending")
    by = f"<@{request['finished_by']}>" if request.get("finished_by") else "—"
    when = core.discord_ts(core.sqlite_ts(request.get("finished_at")), "R")
    if status == "approved":
        if request.get("applied_preset_id"):
            preset = await repo.get_preset(guild.id, request["applied_preset_id"])
            name = preset["name"] if preset else f"#{request['applied_preset_id']}"
            line = f"🟢 **Выдан пресет «{v2.esc(name)}»** — {by}, {when}"
        else:
            line = f"🟢 **Выполнено** — {by}, {when}"
    elif status == "rejected":
        line = (f"🔴 **Отклонено** — {by}, {when}\n"
                f"**Причина:** {v2.esc(request.get('reject_reason') or '—')}")
    elif status == "deleted":
        line = "⚫ **Заявка закрыта** (карточка была удалена)"
    else:
        created = core.discord_ts(core.sqlite_ts(request.get("created_at")), "R")
        line = f"🟡 **На рассмотрении** · подана {created}" if request.get("created_at") \
            else "🟡 **На рассмотрении**"
        ping = reviewer_ping_ids(await repo.get_settings(guild.id))
        if ping:
            line += "\n-# 🔔 " + " ".join(f"<@&{r}>" for r in ping)
    if request.get("outcome_note"):
        line += f"\n-# ⚠️ {v2.esc(v2.clip(request['outcome_note'], 500))}"
    return line


def reviewer_ping_ids(settings: Optional[FactionSettings]) -> List[int]:
    """Кого звать на новую заявку: проверяющих, а если их не задали — руководителей."""
    if settings is None:
        return []
    return list(settings.reviewer_role_ids or settings.manager_role_ids)


STATUS_COLOR = {
    "pending": v2.COLOR_PENDING,
    "approved": v2.COLOR_OK,
    "rejected": v2.COLOR_ERROR,
}


async def render_card(
    repo: FactionRequestsRepository,
    guild: discord.Guild,
    request: dict,
    nav_category=_UNSET,
    page: int = 0,
) -> discord.ui.LayoutView:
    """
    Нарисовать карточку заявки целиком из строки БД.
    nav_category — уровень каскада пресетов; по умолчанию отдел, выбранный игроком.
    """
    snap = request.get("snapshot") or {}
    settings = await repo.get_settings(guild.id)
    forum_label = settings.forum_label_text if settings else "Форумный аккаунт"
    uid = request["user_id"]
    department = await repo.category_path(guild.id, request.get("category_id"))

    header = (f"## Запрос ролей\n**{v2.esc(snap.get('display_name') or 'Игрок')}** · "
              f"<@{uid}> · `{uid}`")
    header_item: discord.ui.Item
    if snap.get("avatar_url"):
        header_item = discord.ui.Section(
            v2.text(header), accessory=discord.ui.Thumbnail(snap["avatar_url"])
        )
    else:
        header_item = v2.text(header)

    body = "\n".join([
        f"**Персонаж:** {v2.esc(v2.clip(request.get('ic_nickname'), 64))}",
        f"**OOC:** {v2.esc(v2.clip(request.get('ooc_nickname'), 32))}",
        f"**Отдел:** {v2.esc(department) if department else 'не выбран'}",
        f"**Должность и роли:**\n>>> {v2.esc(v2.clip(request.get('requested_roles'), 300))}",
    ])
    forum = f"**{v2.esc(forum_label)}:** {_forum_value(request.get('forum_account'))}"

    role_ids = snap.get("role_ids")
    if role_ids is None:
        roles_line = "неизвестно"
    elif role_ids:
        roles_line = " ".join(f"<@&{r}>" for r in role_ids)
    else:
        roles_line = "нет"
    meta = [
        f"-# На сервере с {core.discord_ts(snap.get('joined_at'), 'f')} · "
        f"Discord с {core.discord_ts(snap.get('created_at'), 'D')}",
        f"-# Роли при подаче: {v2.clip(roles_line, 1200)}",
    ]
    if request.get("applied_nickname"):
        meta.append(f"-# 📝 Ник изменён на `{v2.esc(request['applied_nickname'])}`")

    status = request.get("status", "pending")
    blocks: List[v2.Block] = [
        header_item, v2.sep(), body, forum, "\n".join(meta), v2.sep(large=True),
        await _status_block(repo, guild, request),
    ]

    if status == "pending":
        if nav_category is _UNSET:
            nav_category = request.get("category_id")
            if nav_category is not None and await repo.get_category(guild.id, nav_category) is None:
                nav_category = None
        blocks.append(v2.row(*(ReviewActionButton(a) for a in ("done", "reject", "nick", "settings"))))
        select = PresetNavSelect(nav_category, page)
        total_pages = await select.load(repo, guild)
        blocks.append(v2.row(select))
        if total_pages > 1:
            blocks.append(v2.row(
                PresetPageButton(nav_category, select.page, "p", disabled=select.page <= 0),
                PresetPageButton(nav_category, select.page, "n", disabled=select.page >= total_pages - 1),
            ))

    return v2.panel(*blocks, color=STATUS_COLOR.get(status))


async def refresh_card(repo, guild: discord.Guild, card: discord.Message, **nav) -> None:
    """Перерисовать карточку по текущему состоянию заявки в БД."""
    request = await repo.get_request(card.id)
    if request is None:
        return
    try:
        await card.edit(view=await render_card(repo, guild, request, **nav),
                        allowed_mentions=v2.NO_MENTIONS)
    except discord.HTTPException as e:
        logger.warning(f"[{guild.id}] Не удалось обновить карточку {card.id}: {e}")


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


class ReviewActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"fr:act:(?P<action>done|reject|nick|settings)",
):
    LOOK = {
        "done": ("Выполнено", discord.ButtonStyle.green, "✅"),
        "reject": ("Отклонить", discord.ButtonStyle.red, "✖️"),
        "nick": ("Изменить никнейм", discord.ButtonStyle.blurple, "📝"),
        "settings": ("Настройки", discord.ButtonStyle.gray, "⚙️"),
    }

    def __init__(self, action: str):
        label, style, emoji = self.LOOK[action]
        super().__init__(
            discord.ui.Button(label=label, style=style, emoji=emoji, custom_id=f"fr:act:{action}")
        )
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction):
        if self.action == "settings":
            from bot.ui.faction_settings import open_settings_menu
            await open_settings_menu(interaction)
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

    async def _done(self, interaction, repo, request):
        """Закрыть заявку без выдачи ролей ботом (роли выданы вручную)."""
        if not await repo.finish_request(
            request["message_id"], status="approved", finished_by=interaction.user.id
        ):
            await reply(interaction, "ℹ️ Эта заявка уже обработана.")
            return
        await interaction.response.defer()
        await refresh_card(repo, interaction.guild, interaction.message)
        user = await resolve_user(interaction.client, request["user_id"])
        delivered = await dm_user(
            user, f"✅ Ваш запрос ролей на сервере **{interaction.guild.name}** выполнен."
        )
        note = "" if delivered else "\n⚠️ ЛС игрока закрыты — уведомление не доставлено."
        await interaction.followup.send(f"✅ Заявка закрыта как выполненная.{note}", ephemeral=True)

    async def _reject(self, interaction, repo, request):
        reasons = await repo.list_reasons(interaction.guild.id)
        view = RejectReasonView(interaction.message, request, reasons)
        await interaction.response.send_message(view=view, ephemeral=True)

    async def _nick(self, interaction, request):
        member = await resolve_member(interaction.guild, request["user_id"])
        if member is None:
            await reply(interaction, "❌ Игрок больше не на сервере.")
            return
        new_nick = core.build_nickname(request["ic_nickname"] or "", request["ooc_nickname"] or "")
        view = ConfirmNicknameView(interaction.message, member, new_nick)
        await interaction.response.send_message(view=view, ephemeral=True)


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
        placeholder = f"📂 {path}" if path else "Выберите пресет ролей…"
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
            view = await render_card(repo, guild, request, target, 0)
            await interaction.response.edit_message(view=view, allowed_mentions=v2.NO_MENTIONS)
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
            view = ConfirmPresetView(interaction.message, request, preset, role_ids)
            await interaction.response.send_message(view=view, ephemeral=True)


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
        repo, _, request = ctx
        target = self.page - 1 if self.direction == "p" else self.page + 1
        view = await render_card(repo, interaction.guild, request, self.category_id, max(0, target))
        await interaction.response.edit_message(view=view, allowed_mentions=v2.NO_MENTIONS)


# ─────────────────────────── Подтверждение пресета ───────────────────────────


class ConfirmPresetView(discord.ui.LayoutView):
    def __init__(self, card: discord.Message, request: dict, preset: dict, role_ids: List[int]):
        super().__init__(timeout=120)
        self.card = card
        self.request = request
        self.preset = preset
        self.role_ids = role_ids

        confirm = discord.ui.Button(label="Выдать", emoji="✅", style=discord.ButtonStyle.green)
        cancel = discord.ui.Button(label="Отмена", style=discord.ButtonStyle.gray)
        confirm.callback = self.confirm
        cancel.callback = self.cancel
        roles = v2.bullet_list(f"<@&{r}>" for r in role_ids)
        self.add_item(v2.container(
            f"### Выдать пресет «{v2.esc(preset['name'])}»?\n"
            f"Игроку <@{request['user_id']}> будут выданы роли:\n{roles}",
            v2.row(confirm, cancel),
            color=v2.COLOR_PENDING,
        ))

    async def confirm(self, interaction: discord.Interaction):
        await interaction.response.defer()
        client = interaction.client
        guild = interaction.guild
        repo = repo_of(client)
        settings = await repo.get_settings(guild.id)
        if not core.is_reviewer(settings, interaction.user):
            await interaction.edit_original_response(view=v2.fail("Нет прав на обработку заявок."))
            return

        member = await resolve_member(guild, self.request["user_id"])
        if member is None:
            await interaction.edit_original_response(
                view=v2.fail("Игрок больше не на сервере фракции. Отклоните заявку.")
            )
            return
        if not await is_member_of_main(client, member.id):
            await interaction.edit_original_response(view=v2.fail(
                "Игрок не состоит в Discord САЕС — роли выдать нельзя. "
                "Отклоните заявку или попросите игрока вступить."
            ))
            return

        # Захватываем заявку атомарно: второй проверяющий получит «уже обработана»
        if not await repo.finish_request(
            self.request["message_id"],
            status="approved",
            finished_by=interaction.user.id,
            applied_preset_id=self.preset["preset_id"],
        ):
            await interaction.edit_original_response(view=v2.notice("ℹ️ Заявку уже обработали."))
            return

        result = await core.grant_roles(
            guild, member, self.role_ids,
            reason=f"Заявка: пресет «{self.preset['name']}», выдал {interaction.user}",
        )
        if not result.any_success:
            # Ничего не выдано — возвращаем заявку в очередь, чтобы её не потерять
            await repo.reopen_request(self.request["message_id"])
            await interaction.edit_original_response(view=v2.fail(
                "Ни одна роль не выдана, заявка осталась открытой:\n" + v2.bullet_list(result.failed)
            ))
            return

        if result.failed:
            await repo.set_outcome_note(self.card.id, "Не выдано: " + ", ".join(result.failed))
        await refresh_card(repo, guild, self.card)

        granted = [r.name for r in result.granted]
        dm = f"✅ Ваш запрос ролей на сервере **{guild.name}** одобрен."
        if granted:
            dm += f"\nВыданы роли: {', '.join(granted)}"
        if result.failed:
            dm += "\nЧасть ролей не выдана автоматически — обратитесь к руководству фракции."
        delivered = await dm_user(member, dm)

        lines = [f"**Выдано:** {', '.join(r.mention for r in result.granted) or '—'}"]
        if result.already_had:
            lines.append(f"**Уже были:** {', '.join(r.mention for r in result.already_had)}")
        if result.failed:
            lines.append("**⚠️ Не выдано:**\n" + v2.bullet_list(result.failed))
        if not delivered:
            lines.append("-# ⚠️ ЛС игрока закрыты — уведомление не доставлено.")
        await interaction.edit_original_response(view=v2.ok("\n".join(lines), "Роли выданы"))
        logger.info(
            f"[{guild.id}] Заявка {self.card.id}: пресет {self.preset['preset_id']} выдан "
            f"{member.id} проверяющим {interaction.user.id}; failed={len(result.failed)}"
        )

    async def cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=v2.notice("Отменено."))


# ─────────────────────────────── Отказ ───────────────────────────────


async def apply_rejection(
    interaction: discord.Interaction,
    card: discord.Message,
    request: dict,
    reason: str,
    dm_template: Optional[str] = None,
) -> None:
    """
    Закрыть заявку отказом. interaction — из эфемерного окна выбора причины
    (выбор в списке или отправка формы), ещё без ответа: результат заменяет окно.
    """
    repo = repo_of(interaction.client)
    if not await repo.finish_request(
        request["message_id"], status="rejected",
        finished_by=interaction.user.id, reject_reason=reason,
    ):
        await interaction.response.edit_message(view=v2.notice("ℹ️ Заявку уже обработали."))
        return
    await interaction.response.defer()
    await refresh_card(repo, interaction.guild, card)
    user = await resolve_user(interaction.client, request["user_id"])
    text = dm_template or (
        f"❌ Ваш запрос ролей на сервере **{interaction.guild.name}** отклонён.\nПричина: {reason}"
    )
    delivered = await dm_user(user, text)
    body = f"**Причина:** {v2.esc(reason)}"
    if not delivered:
        body += "\n-# ⚠️ ЛС игрока закрыты — уведомление не доставлено."
    await interaction.edit_original_response(view=v2.notice(body, title="Заявка отклонена",
                                                            color=v2.COLOR_ERROR))


class RejectReasonView(discord.ui.LayoutView):
    def __init__(self, card: discord.Message, request: dict, reasons: List[dict]):
        super().__init__(timeout=300)
        self.card = card
        self.request = request
        self.reasons = {str(r["reason_id"]): r for r in reasons}
        options = [
            discord.SelectOption(
                label=r["reason_text"][:100], value=str(r["reason_id"]),
                emoji="✉️" if r.get("dm_template") else "📋",
            )
            for r in reasons[: MAX_SELECT_OPTIONS - 1]
        ]
        options.append(discord.SelectOption(
            label="Свой текст…", value="custom", emoji="✏️", description="Написать причину вручную"
        ))
        self.select = discord.ui.Select(placeholder="Причина отказа…", options=options)
        self.select.callback = self._on_select
        self.add_item(v2.container(
            f"### Отклонить заявку <@{request['user_id']}>\nВыберите причину — игрок получит её в ЛС.\n"
            "-# ✉️ — у причины свой текст сообщения.",
            v2.row(self.select),
            color=v2.COLOR_ERROR,
        ))

    async def _on_select(self, interaction: discord.Interaction):
        value = self.select.values[0]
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


class RejectModal(discord.ui.Modal):
    def __init__(self, card: discord.Message, request: dict):
        super().__init__(title="Причина отказа")
        self.card = card
        self.request = request
        self.reason = discord.ui.TextInput(
            style=discord.TextStyle.long, placeholder="Например: недостаточно информации",
            max_length=300,
        )
        self.add_item(discord.ui.Label(
            text="Причина отказа", description="Игрок получит её в личные сообщения",
            component=self.reason,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        reason = self.reason.value.strip()
        if not reason:
            await reply(interaction, "❌ Причина не может быть пустой.")
            return
        await apply_rejection(interaction, self.card, self.request, reason)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.error(f"Ошибка формы отказа: {error}", exc_info=error)
        await reply(interaction, "Упс! Что-то пошло не так.")


# ─────────────────────────────── Никнейм ───────────────────────────────


class ConfirmNicknameView(discord.ui.LayoutView):
    def __init__(self, card: discord.Message, member: discord.Member, new_nick: str):
        super().__init__(timeout=180)
        self.card = card
        self.member = member
        self.new_nick = new_nick
        confirm = discord.ui.Button(label="Изменить", emoji="📝", style=discord.ButtonStyle.green)
        cancel = discord.ui.Button(label="Отмена", style=discord.ButtonStyle.gray)
        confirm.callback = self.confirm
        cancel.callback = self.cancel
        self.add_item(v2.container(
            "### Изменить никнейм\n"
            f"**Сейчас:** `{v2.esc(member.display_name)}`\n**Станет:** `{v2.esc(new_nick)}`",
            v2.row(confirm, cancel),
            color=v2.COLOR_INFO,
        ))

    async def confirm(self, interaction: discord.Interaction):
        try:
            await self.member.edit(nick=self.new_nick, reason=f"Заявка на роли, {interaction.user}")
        except discord.Forbidden:
            await interaction.response.edit_message(view=v2.fail(
                "У бота нет прав менять ник этому игроку (роль игрока выше роли бота?)."
            ))
            return
        except discord.HTTPException as e:
            await interaction.response.edit_message(view=v2.fail(f"Ошибка Discord: {e}"))
            return

        await interaction.response.edit_message(view=v2.ok(f"Никнейм изменён на `{v2.esc(self.new_nick)}`"))
        repo = repo_of(interaction.client)
        await repo.set_applied_nickname(self.card.id, self.new_nick)
        await refresh_card(repo, interaction.guild, self.card)

    async def cancel(self, interaction: discord.Interaction):
        await interaction.response.edit_message(view=v2.notice("Отменено."))


DYNAMIC_ITEMS = (EntryButton, RecheckButton, ReviewActionButton, PresetNavSelect, PresetPageButton)

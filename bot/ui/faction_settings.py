"""
Меню настроек запросника фракции (эфемерное, только для руководства фракции).

Разделы:
  • Фракция    — каналы, проверяющие, базовая роль, форма, кулдаун, кнопка;
  • Категории  — отделы (с ролью отдела) и подкатегории;
  • Пресеты    — наборы ролей: роли, групповая роль, категория, описание, порядок;
  • Причины отказа — готовые причины и текст ЛС.

Каждый экран — Page (View) с render() → Embed. Переход между экранами
редактирует то же эфемерное сообщение. Экраном может пользоваться только тот,
кто его открыл.
"""

from __future__ import annotations

from typing import Awaitable, Callable, List, Optional

import discord

from bot.core import faction_requests as core
from bot.core.permissions import can_manage_role
from bot.database.faction_requests import FactionRequestsRepository, FactionSettings
from bot.utils.logger import get_logger

logger = get_logger("ui.faction_settings")

PAGE_SIZE = 25
TIMEOUT = 900


def _repo(interaction: discord.Interaction) -> FactionRequestsRepository:
    return interaction.client.faction_requests


async def _ephemeral(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


def _role_line(guild: discord.Guild, role_id: Optional[int]) -> str:
    if not role_id:
        return "—"
    role = guild.get_role(role_id)
    return role.mention if role else f"`{role_id}` (не найдена)"


async def _unmanageable(guild: discord.Guild, role_ids: List[int]) -> List[str]:
    """Роли, которые бот не сможет выдать (для предупреждений)."""
    bad = []
    me = guild.me
    for rid in role_ids:
        role = guild.get_role(rid)
        if role is None:
            bad.append(f"`{rid}` — нет на сервере")
        elif me is None or not await can_manage_role(me, role):
            bad.append(f"{role.mention} — выше роли бота или managed")
    return bad


# ═══════════════════════════════ База ═══════════════════════════════


class Page(discord.ui.View):
    def __init__(self, owner_id: int, guild: discord.Guild):
        super().__init__(timeout=TIMEOUT)
        self.owner_id = owner_id
        self.guild = guild

    async def render(self, repo: FactionRequestsRepository) -> discord.Embed:  # pragma: no cover
        raise NotImplementedError

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await _ephemeral(interaction, "Это меню открыто другим пользователем.")
            return False
        settings = await _repo(interaction).get_settings(self.guild.id)
        if not core.is_manager(settings, interaction.user):
            await _ephemeral(interaction, "❌ У вас больше нет прав на настройки запросника.")
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item) -> None:
        if isinstance(error, ValueError):
            await _ephemeral(interaction, f"❌ {error}")
            return
        logger.error(f"Ошибка в меню настроек: {error}", exc_info=error)
        await _ephemeral(interaction, "Упс! Что-то пошло не так.")


async def show(interaction: discord.Interaction, page: Page) -> None:
    """Показать экран в том же эфемерном сообщении (или новым, если ответа ещё нет)."""
    embed = await page.render(_repo(interaction))
    if interaction.response.is_done():
        await interaction.edit_original_response(embed=embed, view=page)
    elif interaction.message is not None and interaction.message.flags.ephemeral:
        await interaction.response.edit_message(embed=embed, view=page)
    else:
        await interaction.response.send_message(embed=embed, view=page, ephemeral=True)


def _nav_button(label: str, factory: Callable[[], Page], *, row: int = 4,
                style=discord.ButtonStyle.gray, emoji=None) -> discord.ui.Button:
    button = discord.ui.Button(label=label, style=style, row=row, emoji=emoji)

    async def callback(interaction: discord.Interaction):
        await show(interaction, factory())

    button.callback = callback
    return button


async def open_settings_menu(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    repo = _repo(interaction)
    settings = await repo.get_settings(guild.id)
    if not core.is_manager(settings, interaction.user):
        await _ephemeral(interaction, "❌ Настройки доступны руководству запросника фракции.")
        return
    await repo.get_or_create_settings(guild.id)
    page = HomePage(interaction.user.id, guild)
    embed = await page.render(repo)
    await interaction.response.send_message(embed=embed, view=page, ephemeral=True)


# ═══════════════════════════════ Главная ═══════════════════════════════


class HomePage(Page):
    def __init__(self, owner_id, guild):
        super().__init__(owner_id, guild)
        o, g = owner_id, guild
        self.add_item(_nav_button("Фракция", lambda: FactionSetupPage(o, g), row=0, emoji="⚙️"))
        self.add_item(_nav_button("Категории", lambda: CategoriesPage(o, g), row=0, emoji="📁"))
        self.add_item(_nav_button("Пресеты", lambda: PresetsPage(o, g), row=0, emoji="🎭"))
        self.add_item(_nav_button("Причины отказа", lambda: ReasonsPage(o, g), row=0, emoji="❌"))

    async def render(self, repo):
        cats = await repo.list_all_categories(self.guild.id)
        presets = await repo.list_all_presets(self.guild.id)
        reasons = await repo.list_reasons(self.guild.id)
        embed = discord.Embed(
            title=f"⚙️ Запросник ролей — {self.guild.name}",
            description="Выберите раздел.",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Категории", value=str(len(cats)))
        embed.add_field(name="Пресеты", value=str(len(presets)))
        embed.add_field(name="Причины отказа", value=str(len(reasons)))
        return embed


# ═══════════════════════════════ Фракция ═══════════════════════════════


class FactionFormModal(discord.ui.Modal, title="Форма и кулдаун"):
    forum_label = discord.ui.TextInput(
        label="Подпись поля форума в форме", max_length=45, required=False,
        placeholder="Форумный аккаунт фракции",
    )
    cooldown = discord.ui.TextInput(
        label="Кулдаун между заявками, минут", max_length=4, required=True,
    )

    def __init__(self, page: "FactionSetupPage", settings: FactionSettings):
        super().__init__()
        self.page = page
        self.forum_label.default = settings.forum_label or ""
        self.cooldown.default = str(settings.cooldown_minutes)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            cooldown = int(self.cooldown.value.strip())
            if not 0 <= cooldown <= 10080:
                raise ValueError
        except ValueError:
            await _ephemeral(interaction, "❌ Кулдаун — целое число минут от 0 до 10080.")
            return
        await _repo(interaction).update_settings(
            self.page.guild.id,
            forum_label=self.forum_label.value.strip() or None,
            cooldown_minutes=cooldown,
        )
        await show(interaction, FactionSetupPage(self.page.owner_id, self.page.guild))


class FactionSetupPage(Page):
    """Каналы, проверяющие, базовая роль, форма, вкл/выкл, размещение кнопки."""

    def __init__(self, owner_id, guild, *, standalone: bool = False):
        super().__init__(owner_id, guild)
        self.standalone = standalone
        self._built = False

    async def _build(self, settings: FactionSettings):
        if self._built:
            return
        self._built = True
        g = self.guild

        def _defaults(ids):
            return [discord.Object(id=i) for i in ids if i]

        button_ch = discord.ui.ChannelSelect(
            placeholder="Канал с кнопкой «Запросить роли»",
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1, row=0,
            default_values=_defaults([settings.button_channel_id]),
        )
        review_ch = discord.ui.ChannelSelect(
            placeholder="Канал проверки заявок (для руководства)",
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1, row=1,
            default_values=_defaults([settings.review_channel_id]),
        )
        reviewers = discord.ui.RoleSelect(
            placeholder="Роли проверяющих", min_values=0, max_values=25, row=2,
            default_values=_defaults(settings.reviewer_role_ids),
        )
        base_role = discord.ui.RoleSelect(
            placeholder="Базовая роль фракции (выдаётся с любым пресетом)",
            min_values=0, max_values=1, row=3,
            default_values=_defaults([settings.base_role_id]),
        )

        async def on_button_ch(interaction):
            await _repo(interaction).update_settings(
                g.id, button_channel_id=button_ch.values[0].id if button_ch.values else None
            )
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        async def on_review_ch(interaction):
            await _repo(interaction).update_settings(
                g.id, review_channel_id=review_ch.values[0].id if review_ch.values else None
            )
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        async def on_reviewers(interaction):
            await _repo(interaction).update_settings(
                g.id, reviewer_role_ids=[r.id for r in reviewers.values]
            )
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        async def on_base_role(interaction):
            await _repo(interaction).update_settings(
                g.id, base_role_id=base_role.values[0].id if base_role.values else None
            )
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        button_ch.callback = on_button_ch
        review_ch.callback = on_review_ch
        reviewers.callback = on_reviewers
        base_role.callback = on_base_role
        for item in (button_ch, review_ch, reviewers, base_role):
            self.add_item(item)

        form = discord.ui.Button(label="Форма и кулдаун", emoji="📝", row=4)

        async def on_form(interaction):
            current = await _repo(interaction).get_or_create_settings(g.id)
            await interaction.response.send_modal(FactionFormModal(self, current))

        form.callback = on_form
        self.add_item(form)

        toggle = discord.ui.Button(
            label="Выключить приём" if settings.enabled else "Включить приём",
            style=discord.ButtonStyle.red if settings.enabled else discord.ButtonStyle.green,
            row=4,
        )

        async def on_toggle(interaction):
            current = await _repo(interaction).get_or_create_settings(g.id)
            await _repo(interaction).update_settings(g.id, enabled=not current.enabled)
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        toggle.callback = on_toggle
        self.add_item(toggle)

        place = discord.ui.Button(label="Разместить кнопку", emoji="📌", style=discord.ButtonStyle.blurple, row=4)

        async def on_place(interaction):
            from bot.cogs.faction_requests import place_entry_message
            await interaction.response.defer()
            ok, text = await place_entry_message(interaction.client, g)
            await interaction.followup.send(("✅ " if ok else "❌ ") + text, ephemeral=True)
            await show(interaction, FactionSetupPage(self.owner_id, g, standalone=self.standalone))

        place.callback = on_place
        self.add_item(place)

        managers = discord.ui.Button(label="Руководители", emoji="👑", row=4)

        async def on_managers(interaction):
            perms = interaction.user.guild_permissions
            if not perms.administrator and interaction.user.id != g.owner_id:
                await _ephemeral(interaction, "❌ Роли руководителей меняет только администратор сервера.")
                return
            await show(interaction, ManagersPage(self.owner_id, g, standalone=self.standalone))

        managers.callback = on_managers
        self.add_item(managers)

        if not self.standalone:
            self.add_item(_nav_button("Назад", lambda: HomePage(self.owner_id, g), row=4))

    async def render(self, repo):
        settings = await repo.get_or_create_settings(self.guild.id)
        await self._build(settings)
        g = self.guild
        status = "🟢 Приём включён" if settings.enabled else "🔴 Приём выключен"
        if settings.enabled and not settings.review_channel_id:
            status = "🟡 Не задан канал проверки — заявки не принимаются"
        embed = discord.Embed(title="⚙️ Настройки фракции", description=status, color=discord.Color.blurple())

        def ch(cid):
            return f"<#{cid}>" if cid else "—"

        embed.add_field(name="Канал кнопки", value=ch(settings.button_channel_id))
        embed.add_field(name="Канал проверки", value=ch(settings.review_channel_id))
        embed.add_field(name="Базовая роль", value=_role_line(g, settings.base_role_id))
        embed.add_field(
            name="Проверяющие",
            value=", ".join(_role_line(g, r) for r in settings.reviewer_role_ids) or "только руководители и админы",
            inline=False,
        )
        embed.add_field(
            name="Руководители запросника",
            value=", ".join(_role_line(g, r) for r in settings.manager_role_ids) or "только администраторы",
            inline=False,
        )
        embed.add_field(name="Поле форума", value=settings.forum_label_text)
        embed.add_field(name="Кулдаун", value=f"{settings.cooldown_minutes} мин.")

        warnings = []
        if settings.base_role_id:
            warnings += await _unmanageable(g, [settings.base_role_id])
        me = g.me
        for cid, what in ((settings.button_channel_id, "кнопки"), (settings.review_channel_id, "проверки")):
            channel = g.get_channel(cid) if cid else None
            if cid and channel is None:
                warnings.append(f"Канал {what} не найден")
            elif channel is not None and me is not None:
                perms = channel.permissions_for(me)
                if not (perms.view_channel and perms.send_messages and perms.embed_links):
                    warnings.append(f"Нет прав писать в канал {what} {channel.mention}")
        if me is not None and not me.guild_permissions.manage_roles:
            warnings.append("У бота нет права «Управлять ролями»")
        if warnings:
            embed.add_field(name="⚠️ Проблемы", value="\n".join(warnings)[:1024], inline=False)
        return embed


class ManagersPage(Page):
    def __init__(self, owner_id, guild, *, standalone: bool = False):
        super().__init__(owner_id, guild)
        self.standalone = standalone
        self._built = False

    async def render(self, repo):
        settings = await repo.get_or_create_settings(self.guild.id)
        if not self._built:
            self._built = True
            select = discord.ui.RoleSelect(
                placeholder="Роли руководителей запросника", min_values=0, max_values=25,
                default_values=[discord.Object(id=r) for r in settings.manager_role_ids],
            )

            async def on_select(interaction):
                await _repo(interaction).update_settings(
                    self.guild.id, manager_role_ids=[r.id for r in select.values]
                )
                await show(interaction, ManagersPage(self.owner_id, self.guild, standalone=self.standalone))

            select.callback = on_select
            self.add_item(select)
            self.add_item(_nav_button(
                "Назад", lambda: FactionSetupPage(self.owner_id, self.guild, standalone=self.standalone)
            ))
        return discord.Embed(
            title="👑 Руководители запросника",
            description=(
                "Руководители управляют настройками, категориями, пресетами и причинами отказа, "
                "а также обрабатывают заявки.\n\nСейчас: "
                + (", ".join(_role_line(self.guild, r) for r in settings.manager_role_ids)
                   or "только администраторы сервера")
            ),
            color=discord.Color.gold(),
        )


# ═══════════════════════════════ Подтверждение ═══════════════════════════════


class ConfirmPage(Page):
    def __init__(self, owner_id, guild, *, text: str,
                 on_confirm: Callable[[discord.Interaction], Awaitable[Page]],
                 back: Callable[[], Page]):
        super().__init__(owner_id, guild)
        self.text = text
        yes = discord.ui.Button(label="Удалить", style=discord.ButtonStyle.red)

        async def on_yes(interaction):
            next_page = await on_confirm(interaction)
            await show(interaction, next_page)

        yes.callback = on_yes
        self.add_item(yes)
        self.add_item(_nav_button("Отмена", back, row=0))

    async def render(self, repo):
        return discord.Embed(title="Подтверждение", description=self.text, color=discord.Color.red())


# ═══════════════════════════════ Категории ═══════════════════════════════


class CategoryModal(discord.ui.Modal):
    name = discord.ui.TextInput(label="Название", max_length=100)
    emoji = discord.ui.TextInput(
        label="Эмодзи (необязательно)", required=False, max_length=64,
        placeholder="🚔, <:имя:id> или ID эмодзи сервера",
    )

    def __init__(self, page: Page, *, parent_id: Optional[int] = None,
                 category: Optional[dict] = None):
        super().__init__(title="Изменить категорию" if category else "Новая категория")
        self.page = page
        self.parent_id = parent_id
        self.category = category
        if category:
            self.name.default = category["name"]
            self.emoji.default = category.get("emoji") or ""

    async def on_submit(self, interaction: discord.Interaction):
        guild = self.page.guild
        repo = _repo(interaction)
        try:
            emoji = core.normalize_emoji(self.emoji.value, guild)
        except ValueError as e:
            await _ephemeral(interaction, f"❌ {e}")
            return
        name = self.name.value.strip()
        if self.category:
            await repo.update_category(guild.id, self.category["category_id"], name=name, emoji=emoji)
            cat_id = self.category["category_id"]
        else:
            try:
                cat_id = await repo.create_category(
                    guild.id, name=name, parent_id=self.parent_id, emoji=emoji,
                    department_role_id=None, created_by=interaction.user.id,
                )
            except ValueError as e:
                await _ephemeral(interaction, f"❌ {e}")
                return
        await show(interaction, CategoryPage(self.page.owner_id, guild, cat_id))


class CategoriesPage(Page):
    """Список категорий уровня: корневые (отделы) или подкатегории parent_id."""

    def __init__(self, owner_id, guild, parent_id: Optional[int] = None):
        super().__init__(owner_id, guild)
        self.parent_id = parent_id
        self._built = False

    async def render(self, repo):
        cats = await repo.list_categories(self.guild.id, self.parent_id)
        if not self._built:
            self._built = True
            if cats:
                select = discord.ui.Select(
                    placeholder="Открыть категорию…",
                    options=[
                        discord.SelectOption(
                            label=c["name"][:100], value=str(c["category_id"]),
                            emoji=core.parse_emoji(c.get("emoji"), self.guild) or "📁",
                        )
                        for c in cats[:PAGE_SIZE]
                    ],
                )

                async def on_select(interaction):
                    await show(interaction, CategoryPage(self.owner_id, self.guild, int(select.values[0])))

                select.callback = on_select
                self.add_item(select)

            new = discord.ui.Button(label="Новая категория", emoji="➕", style=discord.ButtonStyle.green, row=4)

            async def on_new(interaction):
                await interaction.response.send_modal(CategoryModal(self, parent_id=self.parent_id))

            new.callback = on_new
            self.add_item(new)
            if self.parent_id is None:
                self.add_item(_nav_button("Назад", lambda: HomePage(self.owner_id, self.guild)))
            else:
                pid = self.parent_id
                self.add_item(_nav_button("Назад", lambda: CategoryPage(self.owner_id, self.guild, pid)))

        if self.parent_id is None:
            title = "📁 Категории (отделы)"
            hint = ("Корневая категория — это отдел: у неё может быть **роль отдела**, "
                    "которая выдаётся с любым пресетом из неё и её подкатегорий.")
        else:
            parent = await repo.get_category(self.guild.id, self.parent_id)
            title = f"📁 Подкатегории: {parent['name'] if parent else '?'}"
            hint = "Подкатегории наследуют роль отдела от родительской категории."
        lines = [f"{c.get('emoji') or '📁'} {c['name']}" for c in cats]
        if len(cats) > PAGE_SIZE:
            hint += f"\n⚠️ В списке выбора показаны первые {PAGE_SIZE}."
        return discord.Embed(
            title=title,
            description=hint + "\n\n" + ("\n".join(lines) if lines else "_Пока пусто._"),
            color=discord.Color.blurple(),
        )


class CategoryPage(Page):
    def __init__(self, owner_id, guild, category_id: int):
        super().__init__(owner_id, guild)
        self.category_id = category_id
        self._built = False

    async def render(self, repo):
        g = self.guild
        cat = await repo.get_category(g.id, self.category_id)
        if cat is None:
            return discord.Embed(title="Категория не найдена", color=discord.Color.red())
        is_root = cat["parent_id"] is None
        subcats = await repo.list_categories(g.id, self.category_id) if is_root else []
        presets = await repo.list_presets(g.id, self.category_id)

        if not self._built:
            self._built = True
            edit = discord.ui.Button(label="Название и эмодзи", emoji="✏️", row=4)

            async def on_edit(interaction):
                fresh = await _repo(interaction).get_category(g.id, self.category_id)
                await interaction.response.send_modal(CategoryModal(self, category=fresh))

            edit.callback = on_edit
            self.add_item(edit)

            if is_root:
                dept = discord.ui.RoleSelect(
                    placeholder="Роль отдела (выдаётся со всеми пресетами отдела)",
                    min_values=0, max_values=1, row=0,
                    default_values=[discord.Object(id=cat["department_role_id"])] if cat["department_role_id"] else [],
                )

                async def on_dept(interaction):
                    await _repo(interaction).update_category(
                        g.id, self.category_id,
                        department_role_id=dept.values[0].id if dept.values else None,
                    )
                    await show(interaction, CategoryPage(self.owner_id, g, self.category_id))

                dept.callback = on_dept
                self.add_item(dept)
                self.add_item(_nav_button(
                    "Подкатегории", lambda: CategoriesPage(self.owner_id, g, self.category_id), emoji="📂"
                ))

            delete = discord.ui.Button(label="Удалить", emoji="🗑️", style=discord.ButtonStyle.red, row=4)

            async def on_delete(interaction):
                async def do_delete(i):
                    removed = await _repo(i).delete_category(g.id, self.category_id)
                    logger.info(f"[{g.id}] {i.user.id} удалил категорию {self.category_id} "
                                f"(пресетов удалено: {removed})")
                    return CategoriesPage(self.owner_id, g, cat["parent_id"])

                await show(interaction, ConfirmPage(
                    self.owner_id, g,
                    text=(f"Удалить категорию **{cat['name']}**"
                          + (" вместе с подкатегориями" if is_root else "")
                          + " и всеми пресетами в ней? Это необратимо."),
                    on_confirm=do_delete,
                    back=lambda: CategoryPage(self.owner_id, g, self.category_id),
                ))

            delete.callback = on_delete
            self.add_item(delete)
            parent = cat["parent_id"]
            self.add_item(_nav_button("Назад", lambda: CategoriesPage(self.owner_id, g, parent)))

        path = await repo.category_path(g.id, self.category_id)
        embed = discord.Embed(title=f"{cat.get('emoji') or '📁'} {path}", color=discord.Color.blurple())
        if is_root:
            embed.add_field(name="Роль отдела", value=_role_line(g, cat["department_role_id"]))
            embed.add_field(name="Подкатегории", value=str(len(subcats)))
            if cat["department_role_id"]:
                bad = await _unmanageable(g, [cat["department_role_id"]])
                if bad:
                    embed.add_field(name="⚠️ Бот не сможет выдать", value="\n".join(bad), inline=False)
        embed.add_field(
            name=f"Пресеты ({len(presets)})",
            value="\n".join(p["name"] for p in presets[:20]) or "—",
            inline=False,
        )
        return embed


# ═══════════════════════════════ Пресеты ═══════════════════════════════


async def _category_options(repo, guild, current: Optional[int]) -> List[discord.SelectOption]:
    options = [discord.SelectOption(label="Без категории", value="none", default=current is None)]
    roots = await repo.list_categories(guild.id, None)
    for root in roots:
        options.append(discord.SelectOption(
            label=root["name"][:100], value=str(root["category_id"]),
            default=current == root["category_id"],
        ))
        for sub in await repo.list_categories(guild.id, root["category_id"]):
            options.append(discord.SelectOption(
                label=f"{root['name']} → {sub['name']}"[:100], value=str(sub["category_id"]),
                default=current == sub["category_id"],
            ))
    return options[:PAGE_SIZE]


class PresetInfoModal(discord.ui.Modal):
    name = discord.ui.TextInput(label="Название", max_length=100)
    description = discord.ui.TextInput(
        label="Описание (необязательно)", style=discord.TextStyle.long, required=False, max_length=200
    )
    emoji = discord.ui.TextInput(label="Эмодзи (необязательно)", required=False, max_length=64)
    sort_order = discord.ui.TextInput(
        label="Порядок в списке (необязательно)", required=False, max_length=5,
        placeholder="Меньше — выше. Пусто — по алфавиту",
    )

    def __init__(self, page: Page, *, preset: Optional[dict] = None,
                 draft: Optional["NewPresetPage"] = None):
        super().__init__(title="Изменить пресет" if preset else "Новый пресет")
        self.page = page
        self.preset = preset
        self.draft = draft
        if preset:
            self.name.default = preset["name"]
            self.description.default = preset.get("description") or ""
            self.emoji.default = preset.get("emoji") or ""
            self.sort_order.default = "" if preset.get("sort_order") is None else str(preset["sort_order"])

    async def on_submit(self, interaction: discord.Interaction):
        guild = self.page.guild
        repo = _repo(interaction)
        try:
            emoji = core.normalize_emoji(self.emoji.value, guild)
            raw_sort = self.sort_order.value.strip()
            sort_order = int(raw_sort) if raw_sort else None
        except ValueError as e:
            msg = str(e) if "Эмодзи" in str(e) else "Порядок — целое число"
            await _ephemeral(interaction, f"❌ {msg}")
            return
        fields = dict(
            name=self.name.value.strip(),
            description=self.description.value.strip() or None,
            emoji=emoji,
            sort_order=sort_order,
        )
        try:
            if self.preset:
                await repo.update_preset(guild.id, self.preset["preset_id"], interaction.user.id, **fields)
                preset_id = self.preset["preset_id"]
            else:
                preset_id = await repo.create_preset(
                    guild.id,
                    role_ids=self.draft.role_ids,
                    category_id=self.draft.category_id,
                    group_role_id=self.draft.group_role_id,
                    created_by=interaction.user.id,
                    **fields,
                )
        except ValueError as e:
            await _ephemeral(interaction, f"❌ {e}")
            return
        await show(interaction, PresetPage(self.page.owner_id, guild, preset_id))


class PresetsPage(Page):
    def __init__(self, owner_id, guild, page: int = 0):
        super().__init__(owner_id, guild)
        self.page = page
        self._built = False

    async def render(self, repo):
        g = self.guild
        presets = await repo.list_all_presets(g.id)
        # Сортируем по пути категории, чтобы список читался по отделам
        paths = {}
        for p in presets:
            paths[p["preset_id"]] = await repo.category_path(g.id, p["category_id"])
        presets.sort(key=lambda p: (paths[p["preset_id"]].lower(), p["sort_order"] is None,
                                    p["sort_order"] or 0, p["name"].lower()))
        total_pages = max(1, -(-len(presets) // PAGE_SIZE))
        self.page = min(self.page, total_pages - 1)
        chunk = presets[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]

        if not self._built:
            self._built = True
            if chunk:
                select = discord.ui.Select(
                    placeholder="Открыть пресет…",
                    options=[
                        discord.SelectOption(
                            label=p["name"][:100], value=str(p["preset_id"]),
                            description=(paths[p["preset_id"]] or "Без категории")[:100],
                            emoji=core.parse_emoji(p.get("emoji"), g),
                        )
                        for p in chunk
                    ],
                )

                async def on_select(interaction):
                    await show(interaction, PresetPage(self.owner_id, g, int(select.values[0])))

                select.callback = on_select
                self.add_item(select)
            if total_pages > 1:
                prev = _nav_button("◀", lambda: PresetsPage(self.owner_id, g, self.page - 1), row=1)
                prev.disabled = self.page == 0
                nxt = _nav_button("▶", lambda: PresetsPage(self.owner_id, g, self.page + 1), row=1)
                nxt.disabled = self.page >= total_pages - 1
                self.add_item(prev)
                self.add_item(nxt)
            self.add_item(_nav_button(
                "Новый пресет", lambda: NewPresetPage(self.owner_id, g),
                emoji="➕", style=discord.ButtonStyle.green,
            ))
            self.add_item(_nav_button("Назад", lambda: HomePage(self.owner_id, g)))

        lines = [
            f"{p.get('emoji') or '•'} **{p['name']}** — {paths[p['preset_id']] or 'без категории'} "
            f"({len(p['role_ids'])} рол.)"
            for p in chunk
        ]
        embed = discord.Embed(
            title=f"🎭 Пресеты ({len(presets)})",
            description="\n".join(lines) or "_Пока нет ни одного пресета._",
            color=discord.Color.blurple(),
        )
        if total_pages > 1:
            embed.set_footer(text=f"Страница {self.page + 1}/{total_pages}")
        return embed


class NewPresetPage(Page):
    """Шаг 1: категория, роли, групповая роль. Шаг 2: форма с названием."""

    def __init__(self, owner_id, guild):
        super().__init__(owner_id, guild)
        self.category_id: Optional[int] = None
        self.role_ids: List[int] = []
        self.group_role_id: Optional[int] = None
        self._built = False

    async def render(self, repo):
        g = self.guild
        if not self._built:
            self._built = True
            cat = discord.ui.Select(placeholder="Категория", options=await _category_options(repo, g, None), row=0)

            async def on_cat(interaction):
                v = cat.values[0]
                self.category_id = None if v == "none" else int(v)
                for o in cat.options:
                    o.default = o.value == v
                await show(interaction, self)

            cat.callback = on_cat
            roles = discord.ui.RoleSelect(placeholder="Роли пресета", min_values=1, max_values=25, row=1)

            async def on_roles(interaction):
                self.role_ids = [r.id for r in roles.values]
                roles.default_values = [discord.Object(id=r) for r in self.role_ids]
                await show(interaction, self)

            roles.callback = on_roles
            group = discord.ui.RoleSelect(
                placeholder="Групповая роль (необязательно)", min_values=0, max_values=1, row=2
            )

            async def on_group(interaction):
                self.group_role_id = group.values[0].id if group.values else None
                group.default_values = [discord.Object(id=self.group_role_id)] if self.group_role_id else []
                await show(interaction, self)

            group.callback = on_group
            nxt = discord.ui.Button(label="Далее: название", emoji="📝", style=discord.ButtonStyle.green, row=4)

            async def on_next(interaction):
                if not self.role_ids:
                    await _ephemeral(interaction, "❌ Сначала выберите роли пресета.")
                    return
                await interaction.response.send_modal(PresetInfoModal(self, draft=self))

            nxt.callback = on_next
            for item in (cat, roles, group, nxt):
                self.add_item(item)
            self.add_item(_nav_button("Назад", lambda: PresetsPage(self.owner_id, g)))

        embed = discord.Embed(
            title="➕ Новый пресет",
            description="Выберите категорию и роли, затем нажмите «Далее».",
            color=discord.Color.green(),
        )
        embed.add_field(name="Категория", value=await repo.category_path(g.id, self.category_id) or "Без категории")
        embed.add_field(name="Групповая роль", value=_role_line(g, self.group_role_id))
        embed.add_field(
            name="Роли", value=", ".join(_role_line(g, r) for r in self.role_ids) or "—", inline=False
        )
        bad = await _unmanageable(g, self.role_ids + ([self.group_role_id] if self.group_role_id else []))
        if bad:
            embed.add_field(name="⚠️ Бот не сможет выдать", value="\n".join(bad)[:1024], inline=False)
        return embed


class PresetPage(Page):
    def __init__(self, owner_id, guild, preset_id: int):
        super().__init__(owner_id, guild)
        self.preset_id = preset_id
        self._built = False

    async def render(self, repo):
        g = self.guild
        preset = await repo.get_preset(g.id, self.preset_id)
        if preset is None:
            self.clear_items()
            self.add_item(_nav_button("К пресетам", lambda: PresetsPage(self.owner_id, g)))
            return discord.Embed(title="Пресет не найден", color=discord.Color.red())

        if not self._built:
            self._built = True
            roles = discord.ui.RoleSelect(
                placeholder="Роли пресета", min_values=1, max_values=25, row=0,
                default_values=[discord.Object(id=r) for r in preset["role_ids"]][:25],
            )

            async def on_roles(interaction):
                await _repo(interaction).update_preset(
                    g.id, self.preset_id, interaction.user.id, role_ids=[r.id for r in roles.values]
                )
                await show(interaction, PresetPage(self.owner_id, g, self.preset_id))

            roles.callback = on_roles
            group = discord.ui.RoleSelect(
                placeholder="Групповая роль (необязательно)", min_values=0, max_values=1, row=1,
                default_values=[discord.Object(id=preset["group_role_id"])] if preset.get("group_role_id") else [],
            )

            async def on_group(interaction):
                await _repo(interaction).update_preset(
                    g.id, self.preset_id, interaction.user.id,
                    group_role_id=group.values[0].id if group.values else None,
                )
                await show(interaction, PresetPage(self.owner_id, g, self.preset_id))

            group.callback = on_group
            cat = discord.ui.Select(
                placeholder="Категория", row=2,
                options=await _category_options(repo, g, preset["category_id"]),
            )

            async def on_cat(interaction):
                v = cat.values[0]
                await _repo(interaction).update_preset(
                    g.id, self.preset_id, interaction.user.id,
                    category_id=None if v == "none" else int(v),
                )
                await show(interaction, PresetPage(self.owner_id, g, self.preset_id))

            cat.callback = on_cat
            info = discord.ui.Button(label="Название и описание", emoji="✏️", row=4)

            async def on_info(interaction):
                fresh = await _repo(interaction).get_preset(g.id, self.preset_id)
                await interaction.response.send_modal(PresetInfoModal(self, preset=fresh))

            info.callback = on_info
            delete = discord.ui.Button(label="Удалить", emoji="🗑️", style=discord.ButtonStyle.red, row=4)

            async def on_delete(interaction):
                async def do_delete(i):
                    await _repo(i).delete_preset(g.id, self.preset_id, i.user.id)
                    return PresetsPage(self.owner_id, g)

                await show(interaction, ConfirmPage(
                    self.owner_id, g, text=f"Удалить пресет **{preset['name']}**?",
                    on_confirm=do_delete, back=lambda: PresetPage(self.owner_id, g, self.preset_id),
                ))

            delete.callback = on_delete
            for item in (roles, group, cat, info, delete):
                self.add_item(item)
            self.add_item(_nav_button("Назад", lambda: PresetsPage(self.owner_id, g)))

        settings = await repo.get_or_create_settings(g.id)
        department = await repo.get_department_role_id(g.id, preset["category_id"])
        full = core.compose_preset_roles(
            base_role_id=settings.base_role_id, department_role_id=department,
            group_role_id=preset.get("group_role_id"), preset_role_ids=preset["role_ids"],
        )
        embed = discord.Embed(
            title=f"{preset.get('emoji') or '🎭'} {preset['name']}",
            description=preset.get("description") or None,
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Категория", value=await repo.category_path(g.id, preset["category_id"]) or "Без категории")
        embed.add_field(name="Групповая роль", value=_role_line(g, preset.get("group_role_id")))
        embed.add_field(name="Порядок", value="—" if preset.get("sort_order") is None else str(preset["sort_order"]))
        embed.add_field(
            name="Будет выдано (база → отдел → группа → пресет)",
            value="\n".join(f"— {_role_line(g, r)}" for r in full)[:1024] or "—",
            inline=False,
        )
        bad = await _unmanageable(g, full)
        if bad:
            embed.add_field(name="⚠️ Бот не сможет выдать", value="\n".join(bad)[:1024], inline=False)
        return embed


# ═══════════════════════════════ Причины отказа ═══════════════════════════════


class ReasonModal(discord.ui.Modal):
    reason_text = discord.ui.TextInput(label="Причина (видна в карточке)", max_length=100)
    dm_template = discord.ui.TextInput(
        label="Текст ЛС игроку (необязательно)", style=discord.TextStyle.long,
        required=False, max_length=1500,
        placeholder="Пусто — стандартное «запрос отклонён, причина: …»",
    )

    def __init__(self, page: Page, reason: Optional[dict] = None):
        super().__init__(title="Изменить причину" if reason else "Новая причина отказа")
        self.page = page
        self.reason = reason
        if reason:
            self.reason_text.default = reason["reason_text"]
            self.dm_template.default = reason.get("dm_template") or ""

    async def on_submit(self, interaction: discord.Interaction):
        repo = _repo(interaction)
        g = self.page.guild
        text = self.reason_text.value.strip()
        dm = self.dm_template.value.strip() or None
        if self.reason:
            await repo.update_reason(g.id, self.reason["reason_id"], reason_text=text, dm_template=dm)
        else:
            await repo.create_reason(g.id, reason_text=text, dm_template=dm, created_by=interaction.user.id)
        await show(interaction, ReasonsPage(self.page.owner_id, g))


class ReasonsPage(Page):
    def __init__(self, owner_id, guild):
        super().__init__(owner_id, guild)
        self._built = False

    async def render(self, repo):
        g = self.guild
        reasons = await repo.list_reasons(g.id)
        if not self._built:
            self._built = True
            if reasons:
                select = discord.ui.Select(
                    placeholder="Открыть причину…",
                    options=[
                        discord.SelectOption(label=r["reason_text"][:100], value=str(r["reason_id"]))
                        for r in reasons[: PAGE_SIZE - 1]
                    ],
                )

                async def on_select(interaction):
                    await show(interaction, ReasonPage(self.owner_id, g, int(select.values[0])))

                select.callback = on_select
                self.add_item(select)
            add = discord.ui.Button(label="Добавить", emoji="➕", style=discord.ButtonStyle.green, row=4)

            async def on_add(interaction):
                await interaction.response.send_modal(ReasonModal(self))

            add.callback = on_add
            self.add_item(add)
            self.add_item(_nav_button("Назад", lambda: HomePage(self.owner_id, g)))

        lines = [f"📋 {r['reason_text']}" + (" ✉️" if r.get("dm_template") else "") for r in reasons]
        desc = "\n".join(lines) or "_Причин нет — останется только «Свой текст»._"
        if len(reasons) > PAGE_SIZE - 1:
            desc += f"\n\n⚠️ При отказе показываются первые {PAGE_SIZE - 1}."
        return discord.Embed(
            title="❌ Причины отказа",
            description=desc + "\n\n✉️ — задан свой текст ЛС.",
            color=discord.Color.blurple(),
        )


class ReasonPage(Page):
    def __init__(self, owner_id, guild, reason_id: int):
        super().__init__(owner_id, guild)
        self.reason_id = reason_id
        self._built = False

    async def render(self, repo):
        g = self.guild
        reason = await repo.get_reason(g.id, self.reason_id)
        if reason is None:
            self.clear_items()
            self.add_item(_nav_button("К причинам", lambda: ReasonsPage(self.owner_id, g)))
            return discord.Embed(title="Причина не найдена", color=discord.Color.red())
        if not self._built:
            self._built = True
            edit = discord.ui.Button(label="Изменить", emoji="✏️", row=4)

            async def on_edit(interaction):
                fresh = await _repo(interaction).get_reason(g.id, self.reason_id)
                await interaction.response.send_modal(ReasonModal(self, fresh))

            edit.callback = on_edit
            delete = discord.ui.Button(label="Удалить", emoji="🗑️", style=discord.ButtonStyle.red, row=4)

            async def on_delete(interaction):
                async def do_delete(i):
                    await _repo(i).delete_reason(g.id, self.reason_id)
                    return ReasonsPage(self.owner_id, g)

                await show(interaction, ConfirmPage(
                    self.owner_id, g, text=f"Удалить причину «{reason['reason_text']}»?",
                    on_confirm=do_delete, back=lambda: ReasonPage(self.owner_id, g, self.reason_id),
                ))

            delete.callback = on_delete
            self.add_item(edit)
            self.add_item(delete)
            self.add_item(_nav_button("Назад", lambda: ReasonsPage(self.owner_id, g)))
        embed = discord.Embed(title=f"📋 {reason['reason_text']}", color=discord.Color.blurple())
        embed.add_field(
            name="Текст ЛС",
            value=reason.get("dm_template") or "_стандартный: «запрос отклонён, причина: …»_",
            inline=False,
        )
        return embed

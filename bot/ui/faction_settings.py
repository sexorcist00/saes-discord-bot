"""
Меню настроек запросника фракции на Components V2 (эфемерное, для руководства).

Разделы:
  • Фракция    — каналы, проверяющие, базовая роль, форма, кулдаун, кнопка;
  • Категории  — отделы (с ролью отдела) и подкатегории;
  • Пресеты    — наборы ролей: роли, групповая роль, категория, описание, порядок;
  • Причины отказа — готовые причины и текст ЛС.

Каждый экран — Page (LayoutView). build() каждый раз собирает экран заново
из БД: текст и элементы управления живут в одном контейнере. Переход между
экранами редактирует то же эфемерное сообщение. Экраном может пользоваться
только тот, кто его открыл, и только пока у него есть права руководителя.
"""

from __future__ import annotations

from typing import Awaitable, Callable, List, Optional

import discord

from bot.core import faction_requests as core
from bot.core.permissions import can_manage_role
from bot.database.faction_requests import FactionRequestsRepository, FactionSettings
from bot.ui import v2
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


def _role(guild: discord.Guild, role_id: Optional[int]) -> str:
    if not role_id:
        return "—"
    return f"<@&{role_id}>" if guild.get_role(role_id) else f"`{role_id}` (не найдена)"


def _roles(guild: discord.Guild, role_ids: List[int], empty: str = "—") -> str:
    return ", ".join(_role(guild, r) for r in role_ids) or empty


async def _unmanageable(guild: discord.Guild, role_ids: List[int]) -> List[str]:
    """Роли, которые бот не сможет выдать (для предупреждений)."""
    bad = []
    me = guild.me
    for rid in role_ids:
        role = guild.get_role(rid)
        if role is None:
            bad.append(f"`{rid}` — нет на сервере")
        elif me is None or not await can_manage_role(me, role):
            bad.append(f"<@&{rid}> — выше роли бота или managed")
    return bad


def _warnings(lines: List[str]) -> Optional[str]:
    return "**⚠️ Проблемы**\n" + v2.bullet_list(lines) if lines else None


# ═══════════════════════════════ База ═══════════════════════════════


class Page(discord.ui.LayoutView):
    color: discord.Colour = v2.COLOR_SETTINGS

    def __init__(self, owner_id: int, guild: discord.Guild):
        super().__init__(timeout=TIMEOUT)
        self.owner_id = owner_id
        self.guild = guild

    async def build(self, repo: FactionRequestsRepository) -> None:  # pragma: no cover
        raise NotImplementedError

    def compose(self, *blocks: v2.Block) -> None:
        self.clear_items()
        self.add_item(v2.container(*blocks, color=self.color))

    def nav(self, label: str, factory: Callable[[], "Page"], *, emoji=None,
            style=discord.ButtonStyle.gray, disabled: bool = False) -> discord.ui.Button:
        button = discord.ui.Button(label=label, style=style, emoji=emoji, disabled=disabled)

        async def callback(interaction: discord.Interaction):
            await show(interaction, factory())

        button.callback = callback
        return button

    def action(self, label: str, callback, *, emoji=None,
               style=discord.ButtonStyle.gray) -> discord.ui.Button:
        button = discord.ui.Button(label=label, style=style, emoji=emoji)
        button.callback = callback
        return button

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
    """Показать экран в том же эфемерном сообщении (или новым, если его ещё нет)."""
    await page.build(_repo(interaction))
    if interaction.response.is_done():
        await interaction.edit_original_response(view=page)
    elif interaction.message is not None and interaction.message.flags.ephemeral:
        await interaction.response.edit_message(view=page)
    else:
        await interaction.response.send_message(view=page, ephemeral=True)


async def open_settings_menu(interaction: discord.Interaction) -> None:
    guild = interaction.guild
    repo = _repo(interaction)
    settings = await repo.get_settings(guild.id)
    if not core.is_manager(settings, interaction.user):
        await _ephemeral(interaction, "❌ Настройки доступны руководству запросника фракции.")
        return
    await repo.get_or_create_settings(guild.id)
    page = HomePage(interaction.user.id, guild)
    await page.build(repo)
    await interaction.response.send_message(view=page, ephemeral=True)


def _label_input(text: str, *, description: Optional[str] = None, **kwargs):
    """TextInput в обёртке Label (новый формат форм)."""
    field = discord.ui.TextInput(**kwargs)
    return field, discord.ui.Label(text=text, description=description, component=field)


# ═══════════════════════════════ Главная ═══════════════════════════════


class HomePage(Page):
    async def build(self, repo):
        cats = await repo.list_all_categories(self.guild.id)
        presets = await repo.list_all_presets(self.guild.id)
        reasons = await repo.list_reasons(self.guild.id)
        o, g = self.owner_id, self.guild
        self.compose(
            f"## ⚙️ Запросник ролей\n**{v2.esc(g.name)}** — выберите раздел.",
            v2.sep(),
            f"📁 Категорий: **{len(cats)}** · 🎭 Пресетов: **{len(presets)}** · "
            f"❌ Причин отказа: **{len(reasons)}**",
            v2.row(
                self.nav("Фракция", lambda: FactionSetupPage(o, g), emoji="⚙️"),
                self.nav("Категории", lambda: CategoriesPage(o, g), emoji="📁"),
                self.nav("Пресеты", lambda: PresetsPage(o, g), emoji="🎭"),
                self.nav("Причины отказа", lambda: ReasonsPage(o, g), emoji="❌"),
            ),
        )


# ═══════════════════════════════ Фракция ═══════════════════════════════


class FactionFormModal(discord.ui.Modal):
    def __init__(self, page: "FactionSetupPage", settings: FactionSettings):
        super().__init__(title="Форма и кулдаун")
        self.page = page
        self.forum_label, forum_lbl = _label_input(
            "Подпись поля форума", description="Как поле называется в форме заявки",
            max_length=45, required=False, default=settings.forum_label or "",
            placeholder="Форумный аккаунт фракции",
        )
        self.cooldown, cooldown_lbl = _label_input(
            "Кулдаун между заявками, минут", description="0 — без кулдауна",
            max_length=5, default=str(settings.cooldown_minutes),
        )
        self.add_item(forum_lbl)
        self.add_item(cooldown_lbl)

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
        await show(interaction, FactionSetupPage(self.page.owner_id, self.page.guild,
                                                 standalone=self.page.standalone))


class FactionSetupPage(Page):
    """Каналы, проверяющие, базовая роль, форма, вкл/выкл, размещение кнопки."""

    def __init__(self, owner_id, guild, *, standalone: bool = False):
        super().__init__(owner_id, guild)
        self.standalone = standalone

    def _again(self) -> "FactionSetupPage":
        return FactionSetupPage(self.owner_id, self.guild, standalone=self.standalone)

    def _saving(self, select, field: str, *, multi: bool = False):
        async def callback(interaction: discord.Interaction):
            if multi:
                value = [v.id for v in select.values]
            else:
                value = select.values[0].id if select.values else None
            await _repo(interaction).update_settings(self.guild.id, **{field: value})
            await show(interaction, self._again())
        return callback

    async def build(self, repo):
        settings = await repo.get_or_create_settings(self.guild.id)
        g = self.guild

        def defaults(ids):
            return [discord.Object(id=i) for i in ids if i]

        button_ch = discord.ui.ChannelSelect(
            placeholder="Канал с кнопкой «Запросить роли»",
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1,
            default_values=defaults([settings.button_channel_id]),
        )
        review_ch = discord.ui.ChannelSelect(
            placeholder="Канал проверки заявок",
            channel_types=[discord.ChannelType.text], min_values=0, max_values=1,
            default_values=defaults([settings.review_channel_id]),
        )
        reviewers = discord.ui.RoleSelect(
            placeholder="Роли проверяющих", min_values=0, max_values=25,
            default_values=defaults(settings.reviewer_role_ids),
        )
        base_role = discord.ui.RoleSelect(
            placeholder="Базовая роль фракции", min_values=0, max_values=1,
            default_values=defaults([settings.base_role_id]),
        )
        button_ch.callback = self._saving(button_ch, "button_channel_id")
        review_ch.callback = self._saving(review_ch, "review_channel_id")
        reviewers.callback = self._saving(reviewers, "reviewer_role_ids", multi=True)
        base_role.callback = self._saving(base_role, "base_role_id")

        async def on_form(interaction):
            current = await _repo(interaction).get_or_create_settings(g.id)
            await interaction.response.send_modal(FactionFormModal(self, current))

        async def on_toggle(interaction):
            current = await _repo(interaction).get_or_create_settings(g.id)
            await _repo(interaction).update_settings(g.id, enabled=not current.enabled)
            await show(interaction, self._again())

        async def on_place(interaction):
            from bot.cogs.faction_requests import place_entry_message
            await interaction.response.defer()
            ok, text = await place_entry_message(interaction.client, g)
            await interaction.followup.send(("✅ " if ok else "❌ ") + text, ephemeral=True)
            await show(interaction, self._again())

        async def on_managers(interaction):
            perms = interaction.user.guild_permissions
            if not perms.administrator and interaction.user.id != g.owner_id:
                await _ephemeral(interaction, "❌ Роли руководителей меняет только администратор сервера.")
                return
            await show(interaction, ManagersPage(self.owner_id, g, standalone=self.standalone))

        buttons = [
            self.action("Форма и кулдаун", on_form, emoji="📝"),
            self.action(
                "Выключить приём" if settings.enabled else "Включить приём", on_toggle,
                style=discord.ButtonStyle.red if settings.enabled else discord.ButtonStyle.green,
            ),
            self.action("Разместить кнопку", on_place, emoji="📌", style=discord.ButtonStyle.blurple),
            self.action("Руководители", on_managers, emoji="👑"),
        ]
        if not self.standalone:
            buttons.append(self.nav("Назад", lambda: HomePage(self.owner_id, g)))

        status = "🟢 Приём заявок включён" if settings.enabled else "🔴 Приём заявок выключен"
        if settings.enabled and not settings.review_channel_id:
            status = "🟡 Не задан канал проверки — заявки не принимаются"

        problems = []
        if settings.base_role_id:
            problems += await _unmanageable(g, [settings.base_role_id])
        me = g.me
        for cid, what in ((settings.button_channel_id, "кнопки"), (settings.review_channel_id, "проверки")):
            channel = g.get_channel(cid) if cid else None
            if cid and channel is None:
                problems.append(f"Канал {what} не найден")
            elif channel is not None and me is not None:
                perms = channel.permissions_for(me)
                if not (perms.view_channel and perms.send_messages):
                    problems.append(f"Нет прав писать в канал {what} <#{cid}>")
        if me is not None and not me.guild_permissions.manage_roles:
            problems.append("У бота нет права «Управлять ролями»")

        self.compose(
            f"## ⚙️ Настройки фракции\n{status}",
            v2.sep(),
            "**Канал с кнопкой «Запросить роли»**", v2.row(button_ch),
            "**Канал проверки заявок**\n-# Сюда приходят карточки; видеть его должно только руководство",
            v2.row(review_ch),
            "**Проверяющие**\n-# Обрабатывают заявки. Руководители и админы — всегда",
            v2.row(reviewers),
            "**Базовая роль фракции**\n-# Выдаётся вместе с любым пресетом",
            v2.row(base_role),
            v2.sep(),
            f"**Руководители запросника:** {_roles(g, settings.manager_role_ids, 'только администраторы')}\n"
            f"**Поле форума в форме:** {v2.esc(settings.forum_label_text)}\n"
            f"**Кулдаун:** {settings.cooldown_minutes} мин.",
            _warnings(problems),
            v2.row(*buttons),
        )


class ManagersPage(Page):
    color = discord.Colour.gold()

    def __init__(self, owner_id, guild, *, standalone: bool = False):
        super().__init__(owner_id, guild)
        self.standalone = standalone

    async def build(self, repo):
        settings = await repo.get_or_create_settings(self.guild.id)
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
        self.compose(
            "## 👑 Руководители запросника\n"
            "Управляют настройками, категориями, пресетами и причинами отказа, "
            "а также обрабатывают заявки. Меняет их только администратор сервера.",
            v2.row(select),
            v2.row(self.nav("Назад", lambda: FactionSetupPage(self.owner_id, self.guild,
                                                              standalone=self.standalone))),
        )


# ═══════════════════════════════ Подтверждение ═══════════════════════════════


class ConfirmPage(Page):
    color = v2.COLOR_ERROR

    def __init__(self, owner_id, guild, *, text: str,
                 on_confirm: Callable[[discord.Interaction], Awaitable[Page]],
                 back: Callable[[], Page]):
        super().__init__(owner_id, guild)
        self.text = text
        self.on_confirm = on_confirm
        self.back = back

    async def build(self, repo):
        async def on_yes(interaction):
            await show(interaction, await self.on_confirm(interaction))

        self.compose(
            f"### Подтверждение\n{self.text}",
            v2.row(
                self.action("Удалить", on_yes, emoji="🗑️", style=discord.ButtonStyle.red),
                self.nav("Отмена", self.back),
            ),
        )


# ═══════════════════════════════ Категории ═══════════════════════════════


class CategoryModal(discord.ui.Modal):
    def __init__(self, page: Page, *, parent_id: Optional[int] = None,
                 category: Optional[dict] = None):
        super().__init__(title="Изменить категорию" if category else
                         ("Новый отдел" if parent_id is None else "Новая подкатегория"))
        self.page = page
        self.parent_id = parent_id
        self.category = category
        self.name, name_lbl = _label_input(
            "Название", max_length=100, default=category["name"] if category else None
        )
        self.emoji, emoji_lbl = _label_input(
            "Эмодзи", description="🚔, <:имя:id> или ID эмодзи сервера", required=False,
            max_length=64, default=(category.get("emoji") or "") if category else None,
        )
        self.add_item(name_lbl)
        self.add_item(emoji_lbl)
        # Роль отдела задаётся сразу при создании корневой категории
        self.department: Optional[discord.ui.RoleSelect] = None
        if category is None and parent_id is None:
            self.department = discord.ui.RoleSelect(min_values=0, max_values=1, required=False)
            self.add_item(discord.ui.Label(
                text="Роль отдела", description="Выдаётся со всеми пресетами отдела (необязательно)",
                component=self.department,
            ))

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
            department = (self.department.values[0].id
                          if self.department is not None and self.department.values else None)
            try:
                cat_id = await repo.create_category(
                    guild.id, name=name, parent_id=self.parent_id, emoji=emoji,
                    department_role_id=department, created_by=interaction.user.id,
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

    async def build(self, repo):
        g = self.guild
        cats = await repo.list_categories(g.id, self.parent_id)
        blocks: List[v2.Block] = []
        if self.parent_id is None:
            blocks.append(
                "## 📁 Отделы\nКорневая категория — это **отдел**. Его роль выдаётся с любым "
                "пресетом из отдела и его подкатегорий; игроки выбирают отдел в форме заявки."
            )
        else:
            parent = await repo.get_category(g.id, self.parent_id)
            blocks.append(f"## 📂 Подкатегории: {v2.esc(parent['name'] if parent else '?')}\n"
                          "Подкатегории наследуют роль отдела.")
        blocks.append(v2.sep())
        blocks.append(v2.bullet_list(
            (f"{c.get('emoji') or '📁'} {v2.esc(c['name'])}" for c in cats), "_Пока пусто._"
        ))
        if cats:
            select = discord.ui.Select(
                placeholder="Открыть…",
                options=[
                    discord.SelectOption(
                        label=c["name"][:100], value=str(c["category_id"]),
                        emoji=core.parse_emoji(c.get("emoji"), g) or "📁",
                    )
                    for c in cats[:PAGE_SIZE]
                ],
            )

            async def on_select(interaction):
                await show(interaction, CategoryPage(self.owner_id, g, int(select.values[0])))

            select.callback = on_select
            blocks.append(v2.row(select))
            if len(cats) > PAGE_SIZE:
                blocks.append(f"-# ⚠️ В списке выбора показаны первые {PAGE_SIZE}.")

        async def on_new(interaction):
            await interaction.response.send_modal(CategoryModal(self, parent_id=self.parent_id))

        if self.parent_id is None:
            back = self.nav("Назад", lambda: HomePage(self.owner_id, g))
        else:
            pid = self.parent_id
            back = self.nav("Назад", lambda: CategoryPage(self.owner_id, g, pid))
        blocks.append(v2.row(
            self.action("Добавить", on_new, emoji="➕", style=discord.ButtonStyle.green), back
        ))
        self.compose(*blocks)


class CategoryPage(Page):
    def __init__(self, owner_id, guild, category_id: int):
        super().__init__(owner_id, guild)
        self.category_id = category_id

    async def build(self, repo):
        g = self.guild
        cat = await repo.get_category(g.id, self.category_id)
        if cat is None:
            self.compose("Категория не найдена.", v2.row(self.nav("К отделам", lambda: CategoriesPage(self.owner_id, g))))
            return
        is_root = cat["parent_id"] is None
        presets = await repo.list_presets(g.id, self.category_id)
        path = await repo.category_path(g.id, self.category_id)

        async def on_edit(interaction):
            fresh = await _repo(interaction).get_category(g.id, self.category_id)
            await interaction.response.send_modal(CategoryModal(self, category=fresh))

        async def on_delete(interaction):
            async def do_delete(i):
                removed = await _repo(i).delete_category(g.id, self.category_id)
                logger.info(f"[{g.id}] {i.user.id} удалил категорию {self.category_id} "
                            f"(пресетов удалено: {removed})")
                return CategoriesPage(self.owner_id, g, cat["parent_id"])

            await show(interaction, ConfirmPage(
                self.owner_id, g,
                text=(f"Удалить **{v2.esc(cat['name'])}**"
                      + (" вместе с подкатегориями" if is_root else "")
                      + " и всеми пресетами в ней? Это необратимо."),
                on_confirm=do_delete,
                back=lambda: CategoryPage(self.owner_id, g, self.category_id),
            ))

        blocks: List[v2.Block] = [
            f"## {cat.get('emoji') or '📁'} {v2.esc(path)}\n"
            + ("Отдел" if is_root else "Подкатегория отдела"),
            v2.sep(),
        ]
        buttons = [self.action("Название и эмодзи", on_edit, emoji="✏️")]
        if is_root:
            subcats = await repo.list_categories(g.id, self.category_id)
            dept = discord.ui.RoleSelect(
                placeholder="Роль отдела не задана", min_values=0, max_values=1,
                default_values=[discord.Object(id=cat["department_role_id"])] if cat["department_role_id"] else [],
            )

            async def on_dept(interaction):
                await _repo(interaction).update_category(
                    g.id, self.category_id,
                    department_role_id=dept.values[0].id if dept.values else None,
                )
                await show(interaction, CategoryPage(self.owner_id, g, self.category_id))

            dept.callback = on_dept
            blocks += ["**Роль отдела**\n-# Выдаётся со всеми пресетами отдела и его подкатегорий",
                       v2.row(dept)]
            if cat["department_role_id"]:
                blocks.append(_warnings(await _unmanageable(g, [cat["department_role_id"]])))
            blocks.append(f"**Подкатегории:** {len(subcats)}")
            buttons.append(self.nav("Подкатегории", lambda: CategoriesPage(self.owner_id, g, self.category_id),
                                    emoji="📂"))
        blocks.append(f"**Пресеты ({len(presets)}):**\n"
                      + v2.bullet_list((v2.esc(p["name"]) for p in presets[:20]), "—"))
        buttons.append(self.action("Удалить", on_delete, emoji="🗑️", style=discord.ButtonStyle.red))
        buttons.append(self.nav("Назад", lambda: CategoriesPage(self.owner_id, g, cat["parent_id"])))
        blocks.append(v2.row(*buttons))
        self.compose(*blocks)


# ═══════════════════════════════ Пресеты ═══════════════════════════════


async def _category_options(repo, guild, current: Optional[int]) -> List[discord.SelectOption]:
    options = [discord.SelectOption(label="Без категории", value="none", default=current is None)]
    for root in await repo.list_categories(guild.id, None):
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


def _parse_category(value: str) -> Optional[int]:
    return None if value == "none" else int(value)


class PresetCreateModal(discord.ui.Modal):
    """Новый пресет одной формой: название, категория, роли, групповая роль, описание."""

    def __init__(self, page: Page, category_options: List[discord.SelectOption]):
        super().__init__(title="Новый пресет")
        self.page = page
        self.name, name_lbl = _label_input("Название", max_length=100,
                                           placeholder="Например: Police Officer II")
        self.category = discord.ui.Select(options=category_options, placeholder="Категория")
        self.roles = discord.ui.RoleSelect(min_values=1, max_values=25, required=True)
        self.group = discord.ui.RoleSelect(min_values=0, max_values=1, required=False)
        self.description, desc_lbl = _label_input(
            "Описание", style=discord.TextStyle.short, required=False, max_length=100,
            placeholder="Видно в списке пресетов на карточке",
        )
        self.add_item(name_lbl)
        self.add_item(discord.ui.Label(text="Категория", component=self.category))
        self.add_item(discord.ui.Label(text="Роли пресета", description="Ранг/должность (до 25)",
                                       component=self.roles))
        self.add_item(discord.ui.Label(text="Групповая роль", description="Необязательно",
                                       component=self.group))
        self.add_item(desc_lbl)

    async def on_submit(self, interaction: discord.Interaction):
        g = self.page.guild
        try:
            preset_id = await _repo(interaction).create_preset(
                g.id,
                name=self.name.value.strip(),
                role_ids=[r.id for r in self.roles.values],
                group_role_id=self.group.values[0].id if self.group.values else None,
                category_id=_parse_category(self.category.values[0]) if self.category.values else None,
                description=self.description.value.strip() or None,
                created_by=interaction.user.id,
            )
        except ValueError as e:
            await _ephemeral(interaction, f"❌ {e}")
            return
        await show(interaction, PresetPage(self.page.owner_id, g, preset_id))


class PresetInfoModal(discord.ui.Modal):
    def __init__(self, page: Page, preset: dict):
        super().__init__(title="Изменить пресет")
        self.page = page
        self.preset = preset
        self.name, name_lbl = _label_input("Название", max_length=100, default=preset["name"])
        self.description, desc_lbl = _label_input(
            "Описание", required=False, max_length=100, default=preset.get("description") or "",
        )
        self.emoji, emoji_lbl = _label_input(
            "Эмодзи", description="🚔, <:имя:id> или ID эмодзи сервера", required=False,
            max_length=64, default=preset.get("emoji") or "",
        )
        self.sort_order, sort_lbl = _label_input(
            "Порядок в списке", description="Меньше — выше. Пусто — по алфавиту",
            required=False, max_length=5,
            default="" if preset.get("sort_order") is None else str(preset["sort_order"]),
        )
        for item in (name_lbl, desc_lbl, emoji_lbl, sort_lbl):
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction):
        g = self.page.guild
        try:
            emoji = core.normalize_emoji(self.emoji.value, g)
        except ValueError as e:
            await _ephemeral(interaction, f"❌ {e}")
            return
        raw_sort = self.sort_order.value.strip()
        try:
            sort_order = int(raw_sort) if raw_sort else None
        except ValueError:
            await _ephemeral(interaction, "❌ Порядок — целое число.")
            return
        try:
            await _repo(interaction).update_preset(
                g.id, self.preset["preset_id"], interaction.user.id,
                name=self.name.value.strip(),
                description=self.description.value.strip() or None,
                emoji=emoji, sort_order=sort_order,
            )
        except ValueError as e:
            await _ephemeral(interaction, f"❌ {e}")
            return
        await show(interaction, PresetPage(self.page.owner_id, g, self.preset["preset_id"]))


class PresetsPage(Page):
    def __init__(self, owner_id, guild, page: int = 0):
        super().__init__(owner_id, guild)
        self.page = page

    async def build(self, repo):
        g = self.guild
        presets = await repo.list_all_presets(g.id)
        # Сортируем по пути категории, чтобы список читался по отделам
        paths = {p["preset_id"]: await repo.category_path(g.id, p["category_id"]) for p in presets}
        presets.sort(key=lambda p: (paths[p["preset_id"]].lower(), p["sort_order"] is None,
                                    p["sort_order"] or 0, p["name"].lower()))
        total_pages = max(1, -(-len(presets) // PAGE_SIZE))
        self.page = min(self.page, total_pages - 1)
        chunk = presets[self.page * PAGE_SIZE:(self.page + 1) * PAGE_SIZE]

        title = f"## 🎭 Пресеты ({len(presets)})"
        if total_pages > 1:
            title += f"\n-# Страница {self.page + 1}/{total_pages}"
        blocks: List[v2.Block] = [title, v2.sep(), v2.bullet_list(
            (f"{p.get('emoji') or '🎭'} **{v2.esc(p['name'])}** — "
             f"{v2.esc(paths[p['preset_id']]) or 'без категории'} · {len(p['role_ids'])} рол."
             for p in chunk),
            "_Пока нет ни одного пресета._",
        )]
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
            blocks.append(v2.row(select))

        async def on_new(interaction):
            options = await _category_options(_repo(interaction), g, None)
            await interaction.response.send_modal(PresetCreateModal(self, options))

        buttons = [self.action("Новый пресет", on_new, emoji="➕", style=discord.ButtonStyle.green)]
        if total_pages > 1:
            buttons += [
                self.nav("◀", lambda: PresetsPage(self.owner_id, g, self.page - 1), disabled=self.page == 0),
                self.nav("▶", lambda: PresetsPage(self.owner_id, g, self.page + 1),
                         disabled=self.page >= total_pages - 1),
            ]
        buttons.append(self.nav("Назад", lambda: HomePage(self.owner_id, g)))
        blocks.append(v2.row(*buttons))
        self.compose(*blocks)


class PresetPage(Page):
    def __init__(self, owner_id, guild, preset_id: int):
        super().__init__(owner_id, guild)
        self.preset_id = preset_id

    def _again(self) -> "PresetPage":
        return PresetPage(self.owner_id, self.guild, self.preset_id)

    async def build(self, repo):
        g = self.guild
        preset = await repo.get_preset(g.id, self.preset_id)
        if preset is None:
            self.compose("Пресет не найден.", v2.row(self.nav("К пресетам", lambda: PresetsPage(self.owner_id, g))))
            return

        roles = discord.ui.RoleSelect(
            placeholder="Роли пресета", min_values=1, max_values=25,
            default_values=[discord.Object(id=r) for r in preset["role_ids"]][:25],
        )

        async def on_roles(interaction):
            await _repo(interaction).update_preset(
                g.id, self.preset_id, interaction.user.id, role_ids=[r.id for r in roles.values]
            )
            await show(interaction, self._again())

        roles.callback = on_roles
        group = discord.ui.RoleSelect(
            placeholder="Групповая роль не задана", min_values=0, max_values=1,
            default_values=[discord.Object(id=preset["group_role_id"])] if preset.get("group_role_id") else [],
        )

        async def on_group(interaction):
            await _repo(interaction).update_preset(
                g.id, self.preset_id, interaction.user.id,
                group_role_id=group.values[0].id if group.values else None,
            )
            await show(interaction, self._again())

        group.callback = on_group
        cat = discord.ui.Select(placeholder="Категория",
                                options=await _category_options(repo, g, preset["category_id"]))

        async def on_cat(interaction):
            await _repo(interaction).update_preset(
                g.id, self.preset_id, interaction.user.id, category_id=_parse_category(cat.values[0])
            )
            await show(interaction, self._again())

        cat.callback = on_cat

        async def on_info(interaction):
            fresh = await _repo(interaction).get_preset(g.id, self.preset_id)
            await interaction.response.send_modal(PresetInfoModal(self, fresh))

        async def on_delete(interaction):
            async def do_delete(i):
                await _repo(i).delete_preset(g.id, self.preset_id, i.user.id)
                return PresetsPage(self.owner_id, g)

            await show(interaction, ConfirmPage(
                self.owner_id, g, text=f"Удалить пресет **{v2.esc(preset['name'])}**?",
                on_confirm=do_delete, back=self._again,
            ))

        settings = await repo.get_or_create_settings(g.id)
        department = await repo.get_department_role_id(g.id, preset["category_id"])
        full = core.compose_preset_roles(
            base_role_id=settings.base_role_id, department_role_id=department,
            group_role_id=preset.get("group_role_id"), preset_role_ids=preset["role_ids"],
        )
        path = await repo.category_path(g.id, preset["category_id"])
        header = f"## {preset.get('emoji') or '🎭'} {v2.esc(preset['name'])}"
        if preset.get("description"):
            header += f"\n{v2.esc(preset['description'])}"
        header += (f"\n-# {v2.esc(path) or 'Без категории'} · порядок: "
                   f"{'—' if preset.get('sort_order') is None else preset['sort_order']}")
        self.compose(
            header,
            v2.sep(),
            "**Будет выдано** (база → отдел → группа → пресет):\n" + v2.bullet_list(_role(g, r) for r in full),
            _warnings(await _unmanageable(g, full)),
            v2.sep(),
            "**Роли пресета**", v2.row(roles),
            "**Групповая роль**", v2.row(group),
            "**Категория**", v2.row(cat),
            v2.row(
                self.action("Название, описание, эмодзи", on_info, emoji="✏️"),
                self.action("Удалить", on_delete, emoji="🗑️", style=discord.ButtonStyle.red),
                self.nav("Назад", lambda: PresetsPage(self.owner_id, g)),
            ),
        )


# ═══════════════════════════════ Причины отказа ═══════════════════════════════


class ReasonModal(discord.ui.Modal):
    def __init__(self, page: Page, reason: Optional[dict] = None):
        super().__init__(title="Изменить причину" if reason else "Новая причина отказа")
        self.page = page
        self.reason = reason
        self.reason_text, text_lbl = _label_input(
            "Причина", description="Видна в карточке и в списке при отказе", max_length=100,
            default=reason["reason_text"] if reason else None,
        )
        self.dm_template, dm_lbl = _label_input(
            "Текст ЛС игроку", description="Пусто — стандартное «запрос отклонён, причина: …»",
            style=discord.TextStyle.long, required=False, max_length=1500,
            default=(reason.get("dm_template") or "") if reason else None,
        )
        self.add_item(text_lbl)
        self.add_item(dm_lbl)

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
    async def build(self, repo):
        g = self.guild
        reasons = await repo.list_reasons(g.id)
        blocks: List[v2.Block] = [
            "## ❌ Причины отказа\n-# ✉️ — у причины свой текст сообщения игроку",
            v2.sep(),
            v2.bullet_list(
                (f"{'✉️' if r.get('dm_template') else '📋'} {v2.esc(r['reason_text'])}" for r in reasons),
                "_Причин нет — при отказе останется только «Свой текст»._",
            ),
        ]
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
            blocks.append(v2.row(select))
            if len(reasons) > PAGE_SIZE - 1:
                blocks.append(f"-# ⚠️ При отказе показываются первые {PAGE_SIZE - 1}.")

        async def on_add(interaction):
            await interaction.response.send_modal(ReasonModal(self))

        blocks.append(v2.row(
            self.action("Добавить", on_add, emoji="➕", style=discord.ButtonStyle.green),
            self.nav("Назад", lambda: HomePage(self.owner_id, g)),
        ))
        self.compose(*blocks)


class ReasonPage(Page):
    def __init__(self, owner_id, guild, reason_id: int):
        super().__init__(owner_id, guild)
        self.reason_id = reason_id

    async def build(self, repo):
        g = self.guild
        reason = await repo.get_reason(g.id, self.reason_id)
        if reason is None:
            self.compose("Причина не найдена.", v2.row(self.nav("К причинам", lambda: ReasonsPage(self.owner_id, g))))
            return

        async def on_edit(interaction):
            fresh = await _repo(interaction).get_reason(g.id, self.reason_id)
            await interaction.response.send_modal(ReasonModal(self, fresh))

        async def on_delete(interaction):
            async def do_delete(i):
                await _repo(i).delete_reason(g.id, self.reason_id)
                return ReasonsPage(self.owner_id, g)

            await show(interaction, ConfirmPage(
                self.owner_id, g, text=f"Удалить причину «{v2.esc(reason['reason_text'])}»?",
                on_confirm=do_delete, back=lambda: ReasonPage(self.owner_id, g, self.reason_id),
            ))

        self.compose(
            f"## 📋 {v2.esc(reason['reason_text'])}",
            v2.sep(),
            "**Текст ЛС игроку**\n" + (
                f">>> {v2.esc(reason['dm_template'])}" if reason.get("dm_template")
                else "-# стандартный: «запрос отклонён, причина: …»"
            ),
            v2.row(
                self.action("Изменить", on_edit, emoji="✏️"),
                self.action("Удалить", on_delete, emoji="🗑️", style=discord.ButtonStyle.red),
                self.nav("Назад", lambda: ReasonsPage(self.owner_id, g)),
            ),
        )

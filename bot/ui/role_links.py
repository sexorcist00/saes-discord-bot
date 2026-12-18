"""
Привязки ролей фракционных серверов к ролям SAES.

Привязка: роль на сервере фракции → роль на главном сервере SAES. У кого есть
роль слева, тот получает роль справа (синхронизация — bot/core/sync_engine.py,
хранение — config/role_mappings.json через RoleMapper).

Раньше привязки заводились командой /roleadmin add_mapping с ручным вводом ID.
Теперь:
  - /role_links на главном сервере (только администраторы) — все привязки по
    серверам и кнопки: «Привязать роль» (сервер → роль сервера фракции,
    страницами и поиском → роль SAES), «Изменить» (выключить/включить,
    удалить), «Выдать сейчас» тем, у кого роль уже есть;
  - «Серверы» — все серверы бота; «Отвязать и выйти» убирает привязки сервера
    и выводит с него бота (bot/core/guild_unlink.py);
  - /faction saes на сервере фракции — привязки этого сервера, только просмотр.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Callable, Dict, List, Optional, Tuple

import discord

from bot.core import guild_unlink
from bot.ui import v2
from bot.utils.logger import get_logger

logger = get_logger("ui.role_links")

PAGE_SIZE = 25
PROGRESS_EVERY = 15
OVERVIEW_LIMIT = 3300
DEFAULT_SOURCE = "fraction_discord"


# ═══════════════════════════════ Данные ═══════════════════════════════


def _is_admin(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _main_guild(bot) -> Optional[discord.Guild]:
    return bot.get_guild(bot.config.get_main_server_id())


def _faction_guilds(bot) -> List[discord.Guild]:
    from bot.cogs.faction_requests import faction_guilds
    return sorted(faction_guilds(bot), key=lambda g: g.name.casefold())


def all_mappings(bot) -> list:
    return list(bot.config.get_all_role_mappings())


def mappings_by_server(bot) -> Dict[int, list]:
    groups: Dict[int, list] = defaultdict(list)
    for m in all_mappings(bot):
        groups[int(m.source_server_id)].append(m)
    return groups


def find_mapping(bot, server_id: int, role_id: int) -> list:
    return [m for m in all_mappings(bot)
            if int(m.source_server_id) == server_id and int(m.source_role_id) == role_id]


def selectable_roles(guild: discord.Guild, query: str = "") -> List[discord.Role]:
    """Роли сервера фракции, которые имеет смысл привязывать: без @everyone и ролей ботов."""
    roles = [r for r in guild.roles if not r.is_default() and not r.managed]
    roles.sort(key=lambda r: r.position, reverse=True)
    q = query.casefold().strip()
    return [r for r in roles if q in r.name.casefold()] if q else roles


def page_of(items: list, page: int) -> Tuple[list, int, int]:
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, pages


def target_problem(role: discord.Role, main_id: int) -> Optional[str]:
    """Почему эту роль SAES нельзя сделать целью привязки (None — можно)."""
    if role.guild.id != main_id:
        return "Нужна роль с главного сервера SAES."
    if role.is_default() or role.managed:
        return "Эту роль нельзя выдавать (служебная роль)."
    if role.permissions.administrator:
        return "Роль с правами администратора привязывать нельзя."
    if not role.is_assignable():
        return (f"Бот не может выдавать «{role.name}»: она выше роли бота. "
                "Поднимите роль бота выше в настройках сервера SAES.")
    return None


def _source_text(bot, m, *, mention: bool) -> str:
    guild = bot.get_guild(int(m.source_server_id))
    role = guild.get_role(int(m.source_role_id)) if guild else None
    if role is None:
        return f"⚠️ роль удалена (`{m.source_role_id}`)"
    return role.mention if mention else f"`{v2.esc(role.name)}`"


def _target_text(bot, m, *, mention: bool) -> str:
    main = _main_guild(bot)
    role = main.get_role(int(m.target_role_id)) if main else None
    if role is None:
        return f"⚠️ роль SAES удалена (`{m.target_role_id}`)"
    return role.mention if mention else f"`{v2.esc(role.name)}`"


def mapping_line(bot, m, *, source_mention: bool = False, target_mention: bool = True) -> str:
    line = (f"{_source_text(bot, m, mention=source_mention)} → "
            f"{_target_text(bot, m, mention=target_mention)}")
    if not m.enabled:
        line = f"⏸ ~~{line}~~ · выключена"
    if getattr(m, "source_of_truth", DEFAULT_SOURCE) != DEFAULT_SOURCE:
        line += f" · источник: {m.source_of_truth}"
    return line


def mapping_label(bot, m) -> Tuple[str, str]:
    """Подпись и описание для выпадающего списка привязок."""
    guild = bot.get_guild(int(m.source_server_id))
    role = guild.get_role(int(m.source_role_id)) if guild else None
    main = _main_guild(bot)
    target = main.get_role(int(m.target_role_id)) if main else None
    label = f"{guild.name if guild else m.source_server_id}: {role.name if role else 'роль удалена'}"
    desc = f"→ {target.name if target else 'роль SAES удалена'}"
    if not m.enabled:
        desc += " · выключена"
    return label[:100], desc[:100]


def overview_text(bot) -> str:
    """Все привязки по серверам, включая серверы без привязок."""
    groups = mappings_by_server(bot)
    blocks = []
    for guild in _faction_guilds(bot):
        items = groups.pop(guild.id, [])
        if not items:
            blocks.append(f"**{v2.esc(guild.name)}** — нет привязок")
            continue
        lines = "\n".join(f"- {mapping_line(bot, m)}" for m in items)
        blocks.append(f"**{v2.esc(guild.name)}** · {len(items)}\n{lines}")
    for server_id, items in groups.items():
        lines = "\n".join(f"- {mapping_line(bot, m)}" for m in items)
        blocks.append(f"**Сервер `{server_id}`** (бота там нет) · {len(items)}\n{lines}")
    text = "\n\n".join(blocks) or "_Фракционных серверов нет._"
    if len(text) > OVERVIEW_LIMIT:
        text = text[:OVERVIEW_LIMIT].rsplit("\n", 1)[0] + "\n…полный список — в «Изменить»."
    return text


def server_view(bot, guild: discord.Guild) -> discord.ui.LayoutView:
    """/faction saes — привязки этого сервера, только просмотр."""
    items = mappings_by_server(bot).get(guild.id, [])
    lines = [mapping_line(bot, m, source_mention=True, target_mention=False) for m in items]
    body = ("## Роли этого сервера на SAES\n"
            "У кого есть роль слева, тот получает роль справа на Discord-сервере SAES.\n\n"
            + v2.bullet_list(lines, "_Привязок нет — роли на SAES отсюда не выдаются._")
            + "\n\n-# Менять привязки могут администраторы SAES: /role_links на главном сервере.")
    return v2.panel(body, color=v2.COLOR_SETTINGS)


# ═══════════════════════════════ Панель ═══════════════════════════════


class _SearchModal(discord.ui.Modal, title="Поиск роли"):
    query = discord.ui.TextInput(label="Часть названия роли", max_length=100, required=False)

    def __init__(self, panel: "RoleLinksPanel"):
        super().__init__()
        self.panel = panel
        self.query.default = panel.query

    async def on_submit(self, interaction: discord.Interaction):
        self.panel.query = str(self.query.value or "").strip()
        self.panel.page = 0
        await self.panel.refresh(interaction)


class RoleLinksPanel(discord.ui.LayoutView):
    """Эфемерная панель /role_links; экраны перерисовываются в том же сообщении."""

    def __init__(self, cog, owner_id: int):
        super().__init__(timeout=900)
        self.cog = cog
        self.bot = cog.bot
        self.owner_id = owner_id
        self.screen = "list"
        self.banner: Optional[str] = None
        self.page = 0
        self.query = ""
        self.guild_id: Optional[int] = None
        self.role_id: Optional[int] = None
        self.target_id: Optional[int] = None
        self.mapping_id: Optional[str] = None
        self.confirm_delete = False
        self.apply_for: Optional[Tuple[int, int]] = None
        self.infos: Dict[int, "guild_unlink.GuildInfo"] = {}
        self.server_id: Optional[int] = None
        self.confirm_leave = False
        self.busy = False
        self.render()

    # ─────────────────────────── Служебное ───────────────────────────

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "❌ Эту панель открыл другой администратор. Откройте свою: /role_links.", ephemeral=True)
            return False
        if not _is_admin(interaction.user):
            await interaction.response.send_message("❌ Только для администраторов SAES.", ephemeral=True)
            return False
        if self.busy:
            await interaction.response.send_message("⏳ Подождите, идёт выдача ролей.", ephemeral=True)
            return False
        return True

    async def refresh(self, interaction: discord.Interaction) -> None:
        self.render()
        if interaction.response.is_done():
            await interaction.edit_original_response(view=self)
        else:
            await interaction.response.edit_message(view=self)

    def _button(self, label: str, callback: Callable, *, style=discord.ButtonStyle.secondary,
                disabled: bool = False) -> discord.ui.Button:
        button = discord.ui.Button(label=label, style=style, disabled=disabled)

        async def handler(interaction: discord.Interaction):
            await callback(interaction)

        button.callback = handler
        return button

    def _go(self, screen: str, **state) -> Callable:
        async def callback(interaction: discord.Interaction):
            self.screen = screen
            self.page = 0
            for key, value in state.items():
                setattr(self, key, value)
            await self.refresh(interaction)
        return callback

    def _turn(self, delta: int) -> Callable:
        async def callback(interaction: discord.Interaction):
            self.page += delta
            await self.refresh(interaction)
        return callback

    def _nav(self, page: int, pages: int) -> List[discord.ui.Button]:
        if pages <= 1:
            return []
        return [self._button("◀", self._turn(-1), disabled=page == 0),
                self._button(f"{page + 1}/{pages}", self._turn(0), disabled=True),
                self._button("▶", self._turn(1), disabled=page >= pages - 1)]

    @property
    def guild(self) -> Optional[discord.Guild]:
        return self.bot.get_guild(self.guild_id) if self.guild_id else None

    @property
    def role(self) -> Optional[discord.Role]:
        return self.guild.get_role(self.role_id) if self.guild and self.role_id else None

    @property
    def target(self) -> Optional[discord.Role]:
        main = _main_guild(self.bot)
        return main.get_role(self.target_id) if main and self.target_id else None

    def _mapping(self):
        return next((m for m in all_mappings(self.bot) if m.id == self.mapping_id), None)

    # ─────────────────────────── Экраны ───────────────────────────

    def render(self) -> None:
        self.clear_items()
        screen = getattr(self, f"_screen_{self.screen}")
        blocks = screen()
        if self.banner:
            blocks.insert(0, self.banner)
        self.add_item(v2.container(*blocks, color=v2.COLOR_SETTINGS))

    def _screen_list(self) -> list:
        has_any = bool(all_mappings(self.bot))
        buttons = [self._button("➕ Привязать роль", self._go("guild", banner=None, apply_for=None),
                                style=discord.ButtonStyle.success),
                   self._button("✏️ Изменить", self._go("manage", banner=None, apply_for=None),
                                disabled=not has_any),
                   self._button("🔄 Обновить", self._go("list", banner=None, apply_for=None)),
                   self._button("🏢 Серверы", self._open_servers)]
        if self.apply_for:
            buttons.insert(1, self._button("👥 Выдать сейчас", self._apply_now,
                                           style=discord.ButtonStyle.primary))
        return ["## Привязки ролей к SAES\n"
                "У кого есть роль на сервере фракции (слева), тот получает роль на SAES (справа).",
                v2.sep(), overview_text(self.bot), v2.sep(), v2.row(*buttons)]

    def _screen_guild(self) -> list:
        guilds = _faction_guilds(self.bot)
        chunk, self.page, pages = page_of(guilds, self.page)
        counts = mappings_by_server(self.bot)
        blocks = ["### Шаг 1 из 3 — сервер фракции"]
        if chunk:
            select = discord.ui.Select(placeholder="Выберите сервер", options=[
                discord.SelectOption(label=g.name[:100], value=str(g.id),
                                     description=f"привязок: {len(counts.get(g.id, []))}")
                for g in chunk])

            async def picked(interaction: discord.Interaction):
                self.guild_id = int(select.values[0])
                self.screen, self.page, self.query = "role", 0, ""
                await self.refresh(interaction)

            select.callback = picked
            blocks.append(v2.row(select))
        else:
            blocks.append("_Бот не состоит ни на одном сервере фракции._")
        blocks.append(v2.row(*self._nav(self.page, pages), self._button("Отмена", self._go("list"))))
        return blocks

    def _screen_role(self) -> list:
        guild = self.guild
        if guild is None:
            self.screen = "guild"
            return ["⚠️ Сервер недоступен боту."] + self._screen_guild()
        roles = selectable_roles(guild, self.query)
        chunk, self.page, pages = page_of(roles, self.page)
        mapped = {int(m.source_role_id): m for m in mappings_by_server(self.bot).get(guild.id, [])}
        main = _main_guild(self.bot)
        head = f"### Шаг 2 из 3 — роль на **{v2.esc(guild.name)}**"
        if self.query:
            head += f"\nПоиск «{v2.esc(self.query)}»: найдено {len(roles)}."
        blocks = [head]
        if chunk:
            options = []
            for r in chunk:
                m = mapped.get(r.id)
                desc = None
                if m is not None:
                    t = main.get_role(int(m.target_role_id)) if main else None
                    desc = f"уже привязана → {t.name if t else 'роль удалена'}"[:100]
                options.append(discord.SelectOption(label=r.name[:100], value=str(r.id), description=desc))
            select = discord.ui.Select(placeholder="Выберите роль", options=options)

            async def picked(interaction: discord.Interaction):
                self.role_id = int(select.values[0])
                self.screen = "target"
                await self.refresh(interaction)

            select.callback = picked
            blocks.append(v2.row(select))
        else:
            blocks.append("_Ничего не найдено._")

        async def search(interaction: discord.Interaction):
            await interaction.response.send_modal(_SearchModal(self))

        async def reset(interaction: discord.Interaction):
            self.query, self.page = "", 0
            await self.refresh(interaction)

        tools = [self._button("🔎 Найти", search)]
        if self.query:
            tools.append(self._button("✖ Сбросить поиск", reset))
        tools.append(self._button("◀ Назад", self._go("guild")))
        nav = self._nav(self.page, pages)
        if nav:
            blocks.append(v2.row(*nav))
        blocks.append(v2.row(*tools))
        return blocks

    def _screen_target(self) -> list:
        role, guild = self.role, self.guild
        if role is None:
            self.screen = "role"
            return ["⚠️ Роль не найдена — выберите заново."] + self._screen_role()
        select = discord.ui.RoleSelect(placeholder="Роль на SAES — начните вводить название")

        async def picked(interaction: discord.Interaction):
            chosen = select.values[0]
            problem = target_problem(chosen, self.bot.config.get_main_server_id())
            if problem:
                self.banner = f"❌ {problem}"
            else:
                self.banner, self.target_id, self.screen = None, chosen.id, "confirm"
            await self.refresh(interaction)

        select.callback = picked
        return [f"### Шаг 3 из 3 — роль на SAES\nУ кого есть `{v2.esc(role.name)}` на "
                f"**{v2.esc(guild.name)}**, тот получит выбранную роль на SAES.",
                v2.row(select), v2.row(self._button("◀ Назад", self._go("role", banner=None)))]

    def _screen_confirm(self) -> list:
        role, guild, target = self.role, self.guild, self.target
        if role is None or target is None:
            self.screen = "list"
            return ["⚠️ Роль пропала, пока выбирали. Начните заново."] + self._screen_list()
        text = (f"### Проверьте привязку\n**{v2.esc(guild.name)}**: `{v2.esc(role.name)}` → "
                f"{target.mention}\n\nДальше бот выдаёт и снимает роль сам, когда роль на сервере "
                "фракции меняется. Тем, у кого роль уже есть, её выдаст кнопка «Выдать сейчас».")
        old = [m for m in find_mapping(self.bot, guild.id, role.id) if int(m.target_role_id) != target.id]
        if old:
            text += "\n\n⚠️ Сейчас эта роль привязана к " + ", ".join(
                _target_text(self.bot, m, mention=True) for m in old) + " — привязка будет заменена."
        return [text, v2.row(self._button("✅ Привязать", self._save, style=discord.ButtonStyle.success),
                             self._button("◀ Назад", self._go("target")),
                             self._button("Отмена", self._go("list")))]

    def _screen_manage(self) -> list:
        items = sorted(all_mappings(self.bot), key=lambda m: mapping_label(self.bot, m)[0].casefold())
        chunk, self.page, pages = page_of(items, self.page)
        blocks = ["### Какую привязку изменить?"]
        if chunk:
            options = []
            for m in chunk:
                label, desc = mapping_label(self.bot, m)
                options.append(discord.SelectOption(label=label, value=m.id[:100], description=desc))
            select = discord.ui.Select(placeholder="Выберите привязку", options=options)

            async def picked(interaction: discord.Interaction):
                self.mapping_id, self.confirm_delete = select.values[0], False
                self.screen = "mapping"
                await self.refresh(interaction)

            select.callback = picked
            blocks.append(v2.row(select))
        else:
            blocks.append("_Привязок нет._")
        blocks.append(v2.row(*self._nav(self.page, pages), self._button("◀ Назад", self._go("list"))))
        return blocks

    def _screen_mapping(self) -> list:
        m = self._mapping()
        if m is None:
            self.screen = "manage"
            return ["⚠️ Привязка уже удалена."] + self._screen_manage()
        guild = self.bot.get_guild(int(m.source_server_id))
        head = (f"### Привязка\n**{v2.esc(guild.name) if guild else m.source_server_id}**: "
                f"{mapping_line(self.bot, m)}")
        if self.confirm_delete:
            return [head + "\n\n**Удалить привязку?** Роли SAES, уже выданные по ней, бот сам не "
                    "снимет, если на ту же роль SAES не ведут другие привязки.",
                    v2.row(self._button("🗑 Да, удалить", self._delete, style=discord.ButtonStyle.danger),
                           self._button("Отмена", self._go("mapping", confirm_delete=False)))]
        toggle = ("⏸ Выключить", "▶ Включить")[not m.enabled]
        return [head + ("\n-# Выключенная привязка не выдаёт роль новым людям; выданное остаётся."
                        if m.enabled else ""),
                v2.row(self._button(toggle, self._toggle),
                       self._button("🗑 Удалить", self._go("mapping", confirm_delete=True),
                                    style=discord.ButtonStyle.danger),
                       self._button("◀ Назад", self._go("manage")))]

    def _screen_servers(self) -> list:
        guilds = [g for g in guild_unlink.other_guilds(self.bot) if g.id in self.infos]
        chunk, self.page, pages = page_of(guilds, self.page)
        blocks = ["### Серверы бота\nВыберите сервер, чтобы посмотреть привязки или отвязать его "
                  "и вывести бота.\n-# Главный сервер SAES здесь не показан."]
        if chunk:
            select = discord.ui.Select(placeholder="Выберите сервер", options=[
                discord.SelectOption(label=g.name[:100], value=str(g.id),
                                     description=self.infos[g.id].summary()[:100])
                for g in chunk])

            async def picked(interaction: discord.Interaction):
                self.server_id, self.confirm_leave = int(select.values[0]), False
                self.screen, self.banner = "server", None
                await self.refresh(interaction)

            select.callback = picked
            blocks.append(v2.row(select))
        else:
            blocks.append("_Кроме SAES, бот ни на одном сервере не состоит._")
        blocks.append(v2.row(*self._nav(self.page, pages), self._button("◀ Назад", self._go("list"))))
        return blocks

    def _screen_server(self) -> list:
        guild = self.bot.get_guild(self.server_id) if self.server_id else None
        info = self.infos.get(self.server_id)
        if guild is None or info is None:
            self.screen = "servers"
            return ["⚠️ Бота на этом сервере уже нет."] + self._screen_servers()
        lines = [mapping_line(self.bot, m) for m in info.mappings]
        head = (f"### {v2.esc(guild.name)}\n-# ID `{guild.id}`\n{info.summary()}"
                + ("\n\n**Привязки ролей:**\n" + v2.bullet_list(lines) if lines else ""))
        if self.confirm_leave:
            gone = ["привязки ролей этого сервера" + (f" ({len(info.mappings)})" if info.mappings else ""),
                    "привязка каллаутов" if info.callout_faction else None,
                    "открытые заявки запросника",
                    "записи о снятых там ролях"]
            return [head + f"\n\n**Отвязать сервер и вывести с него бота?**\nУдалится: "
                    + ", ".join(x for x in gone if x) + ". Роли SAES, уже выданные по привязкам, "
                    "останутся. Настройки запросника сохранятся. Вернуть бота сможет только "
                    "администратор этого сервера, пригласив его заново.",
                    v2.row(self._button("🚪 Да, отвязать и выйти", self._leave,
                                        style=discord.ButtonStyle.danger),
                           self._button("Отмена", self._go("server", confirm_leave=False)))]
        return [head, v2.row(self._button("🚪 Отвязать и выйти", self._go("server", confirm_leave=True),
                                          style=discord.ButtonStyle.danger),
                             self._button("◀ Назад", self._go("servers")))]

    # ─────────────────────────── Действия ───────────────────────────

    async def _load_infos(self) -> None:
        self.infos = {g.id: await guild_unlink.guild_info(self.bot, g)
                      for g in guild_unlink.other_guilds(self.bot)}

    async def _open_servers(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self._load_infos()
        self.screen, self.page, self.banner, self.apply_for = "servers", 0, None, None
        await self.refresh(interaction)

    async def _leave(self, interaction: discord.Interaction) -> None:
        guild = self.bot.get_guild(self.server_id) if self.server_id else None
        self.confirm_leave = False
        if guild is None:
            self.banner, self.screen = "⚠️ Бота на этом сервере уже нет.", "servers"
            return await self.refresh(interaction)
        name = guild.name
        await interaction.response.defer()
        result = await guild_unlink.unlink_and_leave(self.bot, guild)
        if not result.left:
            self.banner = f"❌ {result.error}"
            return await self.refresh(interaction)
        details = (f"удалено привязок ролей: {result.mappings_removed}"
                   + (", привязка каллаутов снята" if result.callouts_removed else "")
                   + (f", закрыто заявок: {result.requests_closed}" if result.requests_closed else "")
                   + (f", забыто записей о снятых ролях: {result.revoked_forgotten}"
                      if result.revoked_forgotten else ""))
        await self._audit(interaction.user, "сервер отвязан",
                          f"**{name}** (`{guild.id}`): бот вышел с сервера; {details}")
        self.infos.pop(guild.id, None)
        self.banner = f"🚪 Бот вышел с **{v2.esc(name)}**: {details}."
        self.screen, self.server_id = "servers", None
        await self.refresh(interaction)

    async def _audit(self, user, action: str, description: str) -> None:
        audit = getattr(self.bot, "audit", None)
        if audit is None:
            return
        try:
            await audit.mapping_changed(user, action, description)
        except Exception as e:  # noqa: BLE001 — аудит не должен ломать панель
            logger.warning(f"audit mapping_changed ({action}) failed: {e}")

    async def _save(self, interaction: discord.Interaction) -> None:
        role, guild, target = self.role, self.guild, self.target
        mapper = self.bot.role_mapper
        if role is None or target is None:
            self.banner, self.screen = "❌ Роль пропала, пока выбирали. Начните заново.", "list"
            return await self.refresh(interaction)
        problem = target_problem(target, self.bot.config.get_main_server_id())
        if problem:
            self.banner, self.screen = f"❌ {problem}", "target"
            return await self.refresh(interaction)
        try:
            for old in find_mapping(self.bot, guild.id, role.id):
                await mapper.remove_mapping(old.id)
            await mapper.add_mapping(
                mapping_id=f"{guild.id}-{role.id}",
                source_server_id=guild.id,
                source_role_id=role.id,
                target_server_id=self.bot.config.get_main_server_id(),
                target_role_id=target.id,
                description=f"{guild.name}: {role.name}"[:100],
                enabled=True,
            )
        except Exception as e:  # noqa: BLE001 — показать причину администратору
            logger.error(f"Не удалось сохранить привязку: {e}", exc_info=True)
            self.banner, self.screen = f"❌ Не удалось сохранить: {e}", "list"
            return await self.refresh(interaction)
        logger.info(f"Привязка {guild.id}/{role.id} → {target.id} создана {interaction.user}")
        await self._audit(interaction.user, "добавлен",
                          f"**{guild.name}**: `{role.name}` → {target.mention} (панель /role_links)")
        holders = sum(1 for mb in role.members if not mb.bot)
        self.banner = (f"✅ Привязано: **{v2.esc(guild.name)}** `{v2.esc(role.name)}` → {target.mention}."
                       + (f"\nРоль уже есть у {holders} чел. — «Выдать сейчас» выдаст им роль SAES."
                          if holders else ""))
        self.apply_for = (guild.id, role.id) if holders else None
        self.screen = "list"
        await self.refresh(interaction)

    async def _toggle(self, interaction: discord.Interaction) -> None:
        m = self._mapping()
        if m is not None:
            await self.bot.role_mapper.update_mapping(m.id, enabled=not m.enabled)
            state = "включён" if m.enabled else "выключен"  # m уже обновлён на месте
            await self._audit(interaction.user, state, f"`{m.id}`: {mapping_line(self.bot, m)}")
        await self.refresh(interaction)

    async def _delete(self, interaction: discord.Interaction) -> None:
        m = self._mapping()
        if m is not None:
            line = mapping_line(self.bot, m)
            await self.bot.role_mapper.remove_mapping(m.id)
            await self._audit(interaction.user, "удалён", f"`{m.id}`: {line}")
            self.banner = f"🗑 Привязка удалена: {line}"
        self.screen, self.confirm_delete = "list", False
        await self.refresh(interaction)

    async def _apply_now(self, interaction: discord.Interaction) -> None:
        """Выдать роль SAES тем, у кого исходная роль уже есть (новым бот выдаёт сам)."""
        guild_id, role_id = self.apply_for
        guild = self.bot.get_guild(guild_id)
        role = guild.get_role(role_id) if guild else None
        main = _main_guild(self.bot)
        if role is None or main is None:
            self.banner, self.apply_for = "❌ Роль или сервер SAES недоступны.", None
            return await self.refresh(interaction)
        holders = [mb for mb in role.members if not mb.bot]
        self.busy, self.apply_for = True, None
        await interaction.response.defer()
        stats = {"added": 0, "same": 0, "absent": 0, "failed": 0}
        try:
            for i, holder in enumerate(holders, 1):
                member = main.get_member(holder.id)
                if member is None:
                    stats["absent"] += 1
                else:
                    try:
                        result = await self.cog.sync_engine.sync_user_roles(
                            holder.id, "manual", member=member)
                        if result.has_errors:
                            stats["failed"] += 1
                        elif result.roles_added:
                            stats["added"] += 1
                        else:
                            stats["same"] += 1
                    except Exception as e:  # noqa: BLE001 — один человек не должен ронять всё
                        logger.error(f"Выдача по привязке {holder.id}: {e}", exc_info=True)
                        stats["failed"] += 1
                if i % PROGRESS_EVERY == 0 and i < len(holders):
                    self.banner = f"⏳ Выдаю роль SAES: {i} из {len(holders)}…"
                    await self.refresh(interaction)
        finally:
            self.busy = False
        self.banner = (f"👥 Готово, обработано {len(holders)} чел.: выдано {stats['added']}, "
                       f"уже была {stats['same']}, нет на сервере SAES {stats['absent']}"
                       + (f", ошибок {stats['failed']} (см. логи бота)" if stats["failed"] else "")
                       + ".")
        await self.refresh(interaction)


async def open_panel(cog, interaction: discord.Interaction) -> None:
    if interaction.guild is None or interaction.guild.id != cog.bot.config.get_main_server_id() \
            or not _is_admin(interaction.user):
        await interaction.response.send_message(
            "❌ Команда для администраторов главного сервера SAES.", ephemeral=True)
        return
    await interaction.response.send_message(view=RoleLinksPanel(cog, interaction.user.id), ephemeral=True)

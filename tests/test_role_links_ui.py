"""Панель привязок ролей /role_links и просмотр /faction saes."""

from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.config import RoleMapping
from bot.ui import role_links
from bot.ui.role_links import RoleLinksPanel

MAIN = 1000
LSPD = 2000
LSSD = 3000


def make_role(rid, name, guild, *, position=1, managed=False, default=False, admin=False,
              assignable=True, members=()):
    role = MagicMock()
    role.id, role.name, role.position, role.managed = rid, name, position, managed
    role.is_default.return_value = default
    role.is_assignable.return_value = assignable
    role.permissions.administrator = admin
    role.mention = f"<@&{rid}>"
    role.guild = guild
    role.members = list(members)
    return role


def make_guild(gid, name):
    guild = MagicMock()
    guild.id, guild.name = gid, name
    guild.roles = []
    guild.get_role.side_effect = lambda rid: next((r for r in guild.roles if r.id == rid), None)
    guild.members = {}
    guild.get_member.side_effect = lambda uid: guild.members.get(uid)
    return guild


class FakeMapper:
    def __init__(self, mappings):
        self.mappings = mappings

    async def add_mapping(self, mapping_id, source_server_id, source_role_id, target_server_id,
                          target_role_id, description="", enabled=True):
        self.mappings.append(RoleMapping(mapping_id, source_server_id, source_role_id,
                                         target_server_id, target_role_id, description, enabled))
        return True

    async def remove_mapping(self, mapping_id):
        self.mappings[:] = [m for m in self.mappings if m.id != mapping_id]
        return True

    async def update_mapping(self, mapping_id, enabled=None, description=None):
        for m in self.mappings:
            if m.id == mapping_id and enabled is not None:
                m.enabled = enabled
        return True


@pytest.fixture
def world():
    main, lspd, lssd = make_guild(MAIN, "SAES"), make_guild(LSPD, "LSPD"), make_guild(LSSD, "LSSD")
    main.roles = [make_role(1, "@everyone", main, default=True),
                  make_role(10, "LSPD", main, position=5),
                  make_role(11, "LSSD", main, position=4),
                  make_role(12, "Admin", main, position=9, admin=True),
                  make_role(13, "Owner", main, position=10, assignable=False)]
    holder = MagicMock(id=77, bot=False)
    lspd.roles = [make_role(2, "@everyone", lspd, default=True),
                  make_role(20, "Officer", lspd, position=3, members=[holder, MagicMock(id=78, bot=False)]),
                  make_role(21, "Cadet", lspd, position=2),
                  make_role(22, "Bot role", lspd, position=4, managed=True)]
    lssd.roles = [make_role(30, "Deputy", lssd)]
    mappings = [RoleMapping("old", LSPD, 21, MAIN, 11, "LSPD: Cadet")]
    mapper = FakeMapper(mappings)
    bot = MagicMock()
    guilds = {MAIN: main, LSPD: lspd, LSSD: lssd}
    bot.get_guild.side_effect = guilds.get
    bot.config.get_main_server_id.return_value = MAIN
    bot.config.get_all_role_mappings.side_effect = lambda: mapper.mappings
    bot.role_mapper = mapper
    bot.audit = None
    cog = MagicMock(bot=bot)
    with patch.object(role_links, "_faction_guilds", return_value=[lspd, lssd]):
        yield cog, bot, main, lspd, mapper


def interaction(user_id=5, admin=True):
    inter = MagicMock()
    inter.user.id = user_id
    inter.user.guild_permissions.administrator = admin
    inter.response.is_done.return_value = False
    inter.response.edit_message = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.edit_original_response = AsyncMock()
    return inter


def texts(view):
    return "\n".join(c.content for c in view.walk_children() if isinstance(c, discord.ui.TextDisplay))


def button(view, label):
    return next(c for c in view.walk_children()
                if isinstance(c, discord.ui.Button) and c.label and label in c.label)


def select(view, kind=discord.ui.Select):
    return next(c for c in view.walk_children() if isinstance(c, kind))


async def choose(view, value, kind=discord.ui.Select):
    item = select(view, kind)
    item._values = [value]
    await item.callback(interaction())
    view.to_components()  # экран собирается в валидное сообщение


def test_overview_lists_every_server_and_marks_state(world):
    cog, bot, main, lspd, mapper = world
    mapper.mappings.append(RoleMapping("off", LSPD, 20, MAIN, 10, "x", enabled=False))
    text = role_links.overview_text(bot)
    assert "**LSPD** · 2" in text and "`Cadet` → <@&11>" in text
    assert "⏸ ~~`Officer` → <@&10>~~ · выключена" in text
    assert "**LSSD** — нет привязок" in text


def test_role_list_skips_service_roles_and_searches(world):
    _, _, _, lspd, _ = world
    assert [r.name for r in role_links.selectable_roles(lspd)] == ["Officer", "Cadet"]
    assert [r.name for r in role_links.selectable_roles(lspd, "cad")] == ["Cadet"]


def test_target_checks(world):
    _, _, main, lspd, _ = world
    assert role_links.target_problem(main.get_role(10), MAIN) is None
    assert "администратора" in role_links.target_problem(main.get_role(12), MAIN)
    assert "выше роли бота" in role_links.target_problem(main.get_role(13), MAIN)
    assert "главного сервера" in role_links.target_problem(lspd.get_role(20), MAIN)


@pytest.mark.asyncio
async def test_link_role_step_by_step(world):
    cog, bot, main, lspd, mapper = world
    panel = RoleLinksPanel(cog, owner_id=5)
    await button(panel, "Привязать роль").callback(interaction())
    await choose(panel, str(LSPD))
    assert "Шаг 2 из 3" in texts(panel)
    await choose(panel, "20")
    await choose(panel, main.get_role(12), discord.ui.RoleSelect)      # админская — отказ
    assert "администратора" in texts(panel) and panel.screen == "target"
    await choose(panel, main.get_role(10), discord.ui.RoleSelect)
    assert "`Officer` → <@&10>" in texts(panel)
    await button(panel, "Привязать").callback(interaction())
    new = [m for m in mapper.mappings if m.source_role_id == 20]
    assert len(new) == 1 and new[0].target_role_id == 10 and new[0].id == f"{LSPD}-20"
    assert panel.screen == "list" and "Роль уже есть у 2 чел." in texts(panel)
    assert button(panel, "Выдать сейчас")


@pytest.mark.asyncio
async def test_relinking_replaces_old_target(world):
    cog, bot, main, lspd, mapper = world
    panel = RoleLinksPanel(cog, owner_id=5)
    panel.guild_id, panel.role_id, panel.target_id, panel.screen = LSPD, 21, 10, "confirm"
    panel.render()
    assert "привязка будет заменена" in texts(panel)
    await button(panel, "Привязать").callback(interaction())
    assert [(m.source_role_id, m.target_role_id) for m in mapper.mappings] == [(21, 10)]


@pytest.mark.asyncio
async def test_search_pages_and_reset(world):
    cog, bot, main, lspd, mapper = world
    lspd.roles += [make_role(100 + i, f"Rank {i}", lspd, position=50 + i) for i in range(30)]
    panel = RoleLinksPanel(cog, owner_id=5)
    panel.guild_id, panel.screen = LSPD, "role"
    panel.render()
    assert len(select(panel).options) == 25 and button(panel, "1/2")
    panel.to_components()
    await button(panel, "▶").callback(interaction())
    assert len(select(panel).options) == 7
    panel.query = "rank 2"
    panel.render()
    assert "найдено 11" in texts(panel) and button(panel, "Сбросить поиск")
    panel.query, panel.page = "cadet", 0
    panel.render()
    assert select(panel).options[0].description.startswith("уже привязана → LSSD")


@pytest.mark.asyncio
async def test_toggle_and_delete(world):
    cog, bot, main, lspd, mapper = world
    panel = RoleLinksPanel(cog, owner_id=5)
    await button(panel, "Изменить").callback(interaction())
    await choose(panel, "old")
    await button(panel, "Выключить").callback(interaction())
    assert mapper.mappings[0].enabled is False and button(panel, "Включить")
    await button(panel, "Удалить").callback(interaction())
    assert "Удалить привязку?" in texts(panel)
    await button(panel, "Да, удалить").callback(interaction())
    assert mapper.mappings == [] and "Привязка удалена" in texts(panel)


@pytest.mark.asyncio
async def test_apply_now_counts_people(world):
    cog, bot, main, lspd, mapper = world
    main.members = {77: MagicMock(id=77)}                 # 78 нет на SAES
    cog.sync_engine.sync_user_roles = AsyncMock(return_value=MagicMock(has_errors=False, roles_added=[1]))
    panel = RoleLinksPanel(cog, owner_id=5)
    panel.apply_for = (LSPD, 20)
    panel.render()
    inter = interaction()
    inter.response.is_done.return_value = True
    await button(panel, "Выдать сейчас").callback(inter)
    cog.sync_engine.sync_user_roles.assert_awaited_once()
    assert "выдано 1" in texts(panel) and "нет на сервере SAES 1" in texts(panel)
    assert not panel.busy


@pytest.mark.asyncio
async def test_only_owner_admin_can_click(world):
    cog, *_ = world
    panel = RoleLinksPanel(cog, owner_id=5)
    other = interaction(user_id=6)
    assert await panel.interaction_check(other) is False
    assert "другой администратор" in other.response.send_message.await_args.args[0]
    demoted = interaction(admin=False)
    assert await panel.interaction_check(demoted) is False
    assert await panel.interaction_check(interaction()) is True


@pytest.mark.asyncio
async def test_open_panel_only_on_main_for_admins(world):
    cog, bot, main, lspd, mapper = world
    inter = interaction()
    inter.guild = lspd
    await role_links.open_panel(cog, inter)
    assert "главного сервера" in inter.response.send_message.await_args.args[0]
    inter = interaction()
    inter.guild = main
    await role_links.open_panel(cog, inter)
    assert isinstance(inter.response.send_message.await_args.kwargs["view"], RoleLinksPanel)


def test_server_view_shows_only_that_server(world):
    cog, bot, main, lspd, mapper = world
    mapper.mappings.append(RoleMapping("lssd", LSSD, 30, MAIN, 11, "x"))
    text = texts(role_links.server_view(bot, lspd))
    assert "<@&21> → `LSSD`" in text and "Deputy" not in text and "<@&30>" not in text


def test_missing_mappings_file_is_created_empty(tmp_path):
    from bot.config import Config
    cfg = Config.__new__(Config)
    cfg.mappings_path = tmp_path / "config" / "role_mappings.json"
    cfg._role_mappings = ["stale"]
    cfg._load_mappings()
    import json
    assert cfg._role_mappings == []
    assert json.loads(cfg.mappings_path.read_text(encoding="utf-8")) == {"mappings": []}
    cfg._load_mappings()
    assert cfg._role_mappings == []


# ─────────────────────────── Серверы: отвязать и выйти ───────────────────────────


def server_world(world):
    cog, bot, main, lspd, mapper = world
    lssd = bot.get_guild(LSSD)
    for g, n in ((main, 500), (lspd, 375), (lssd, 40)):
        g.member_count = n
        g.leave = AsyncMock()
    bot.guilds = [main, lspd, lssd]
    bot.faction_requests.get_settings = AsyncMock(side_effect=lambda gid: MagicMock(enabled=1) if gid == LSPD else None)
    bot.faction_requests.mark_guild_requests_deleted = AsyncMock(return_value=2)
    bot.callouts.get_guild = AsyncMock(side_effect=lambda gid: MagicMock(faction_name="LSPD") if gid == LSPD else None)
    bot.callouts.forget_guild = AsyncMock(return_value=True)
    bot.revoked_roles.forget_guild = AsyncMock(return_value=3)
    return cog, bot, main, lspd, lssd, mapper


@pytest.mark.asyncio
async def test_servers_list_shows_what_is_linked(world):
    cog, bot, main, lspd, lssd, mapper = server_world(world)
    panel = RoleLinksPanel(cog, owner_id=5)
    inter = interaction()
    inter.response.is_done.return_value = True
    await button(panel, "Серверы").callback(inter)
    options = {o.label: o.description for o in select(panel).options}
    assert "SAES" not in options
    assert options["LSPD"] == "375 чел. · привязок ролей: 1 · запросник · каллауты (LSPD)"
    assert options["LSSD"] == "40 чел. · ничего не привязано"
    panel.to_components()


@pytest.mark.asyncio
async def test_unlink_and_leave_from_panel(world):
    cog, bot, main, lspd, lssd, mapper = server_world(world)
    panel = RoleLinksPanel(cog, owner_id=5)
    done = interaction()
    done.response.is_done.return_value = True
    await button(panel, "Серверы").callback(done)
    await choose(panel, str(LSPD))
    await button(panel, "Отвязать и выйти").callback(interaction())
    assert "Отвязать сервер и вывести с него бота?" in texts(panel)
    lspd.leave.assert_not_awaited()                                  # без подтверждения не выходит
    await button(panel, "Да, отвязать и выйти").callback(done)
    lspd.leave.assert_awaited_once()
    assert mapper.mappings == []
    bot.callouts.forget_guild.assert_awaited_once_with(LSPD)
    bot.faction_requests.mark_guild_requests_deleted.assert_awaited_once_with(LSPD)
    bot.revoked_roles.forget_guild.assert_awaited_once_with(LSPD)
    assert "Бот вышел с **LSPD**" in texts(panel) and panel.screen == "servers"
    assert [o.label for o in select(panel).options] == ["LSSD"]


@pytest.mark.asyncio
async def test_leave_refused_by_discord_changes_nothing(world):
    from bot.core import guild_unlink
    cog, bot, main, lspd, lssd, mapper = server_world(world)
    lspd.leave = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "boom"))
    result = await guild_unlink.unlink_and_leave(bot, lspd)
    assert not result.left and "не дал выйти" in result.error
    assert len(mapper.mappings) == 1
    bot.callouts.forget_guild.assert_not_awaited()


@pytest.mark.asyncio
async def test_never_leaves_main_server(world):
    from bot.core import guild_unlink
    cog, bot, main, lspd, lssd, mapper = server_world(world)
    result = await guild_unlink.unlink_and_leave(bot, main)
    assert not result.left
    main.leave.assert_not_awaited()

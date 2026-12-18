"""
Дымовые тесты меню настроек и cog запросника: каждый экран строится и
рендерится на настоящей БД; логика напоминаний и размещения кнопки.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot.ui.faction_settings as fs
from bot.cogs.faction_requests import FactionRequestsCog, faction_guilds, place_entry_message
from bot.database.faction_requests import FactionRequestsRepository
from bot.database.models import initialize_database
from bot.database.operations import DatabaseOperations

GID = 1001


@pytest.fixture
async def repo(tmp_path):
    path = str(tmp_path / "bot.db")
    await initialize_database(path)
    ops = DatabaseOperations(path)
    await ops.connect()
    yield FactionRequestsRepository(ops)
    await ops.close()


def fake_guild():
    g = MagicMock()
    g.id = GID
    g.name = "LSPD"
    g.emojis = []
    g.owner_id = 1
    roles = {}

    def get_role(rid):
        if rid not in roles:
            r = MagicMock(spec=discord.Role)
            r.id = rid
            r.name = f"role{rid}"
            r.mention = f"<@&{rid}>"
            roles[rid] = r
        return roles[rid]

    g.get_role.side_effect = get_role
    g.get_channel.return_value = None
    g.me = MagicMock()
    g.me.guild_permissions.manage_roles = True
    return g


@pytest.fixture
def no_role_checks():
    with patch.object(fs, "can_manage_role", AsyncMock(return_value=True)):
        yield


def texts(view) -> str:
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


async def test_all_pages_build(repo, no_role_checks):
    g = fake_guild()
    await repo.update_settings(GID, review_channel_id=10, reviewer_role_ids=[7],
                               manager_role_ids=[8], base_role_id=3)
    root = await repo.create_category(GID, name="Patrol", parent_id=None, emoji="🚔",
                                      department_role_id=4, created_by=1)
    sub = await repo.create_category(GID, name="Area", parent_id=root, emoji=None,
                                     department_role_id=None, created_by=1)
    pid = await repo.create_preset(GID, name="Officer", role_ids=[5, 6], created_by=1,
                                   category_id=sub, group_role_id=9)
    reason_id = (await repo.list_reasons(GID))[0]["reason_id"]

    async def noop(i):
        return fs.HomePage(1, g)

    pages = [
        fs.HomePage(1, g),
        fs.FactionSetupPage(1, g),
        fs.FactionSetupPage(1, g, standalone=True),
        fs.ManagersPage(1, g),
        fs.ConfirmPage(1, g, text="?", on_confirm=noop, back=lambda: fs.HomePage(1, g)),
        fs.CategoriesPage(1, g),
        fs.CategoriesPage(1, g, root),
        fs.CategoryPage(1, g, root),
        fs.CategoryPage(1, g, sub),
        fs.CategoryPage(1, g, 999999),
        fs.PresetsPage(1, g),
        fs.PresetPage(1, g, pid),
        fs.PresetPage(1, g, 999999),
        fs.ReasonsPage(1, g),
        fs.ReasonPage(1, g, reason_id),
        fs.ReasonPage(1, g, 999999),
    ]
    for page in pages:
        await page.build(repo)
        name = type(page).__name__
        assert isinstance(page, discord.ui.LayoutView), name
        assert page.total_children_count <= 40, name
        assert sum(len(t) for t in texts(page)) <= 4000, name
        n = page.total_children_count
        await page.build(repo)  # повторная сборка не дублирует компоненты
        assert page.total_children_count == n, name


async def test_preset_page_shows_full_role_chain(repo, no_role_checks):
    g = fake_guild()
    await repo.update_settings(GID, base_role_id=3)
    root = await repo.create_category(GID, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=4, created_by=1)
    pid = await repo.create_preset(GID, name="Officer", role_ids=[5], created_by=1,
                                   category_id=root, group_role_id=9)
    page = fs.PresetPage(1, g, pid)
    await page.build(repo)
    body = texts(page)
    chain = body[body.index("Будет выдано"):]
    assert chain.index("<@&3>") < chain.index("<@&4>") < chain.index("<@&9>") < chain.index("<@&5>")


async def test_setup_page_reports_problems(repo):
    g = fake_guild()
    g.me.guild_permissions.manage_roles = False
    await repo.update_settings(GID, review_channel_id=10, base_role_id=3)
    page = fs.FactionSetupPage(1, g)
    with patch.object(fs, "can_manage_role", AsyncMock(return_value=False)):
        await page.build(repo)
    body = texts(page)
    assert "Проблемы" in body and "Канал проверки не найден" in body
    assert "Управлять ролями" in body


async def test_preset_create_modal_fields(repo):
    options = await fs._category_options(repo, fake_guild(), None)
    modal = fs.PresetCreateModal(fs.PresetsPage(1, fake_guild()), options)
    assert [c.text for c in modal.children] == [
        "Название", "Категория", "Роли пресета", "Групповая роль", "Описание"
    ]
    assert modal.roles.required and not modal.group.required


async def test_new_root_category_modal_asks_department_role(repo):
    page = fs.CategoriesPage(1, fake_guild())
    assert len(fs.CategoryModal(page).children) == 3            # корень: + роль отдела
    assert len(fs.CategoryModal(page, parent_id=5).children) == 2  # подкатегория


async def test_page_rejects_other_users(repo):
    g = fake_guild()
    page = fs.HomePage(1, g)
    inter = MagicMock()
    inter.user.id = 2
    inter.response.is_done.return_value = False
    inter.response.send_message = AsyncMock()
    assert await page.interaction_check(inter) is False


async def test_page_rechecks_manager_rights(repo):
    g = fake_guild()
    await repo.update_settings(GID, manager_role_ids=[8])
    page = fs.HomePage(1, g)
    inter = MagicMock()
    inter.client.faction_requests = repo
    inter.user = MagicMock(spec=discord.Member)
    inter.user.id = 1
    inter.user.roles = []  # роль руководителя сняли
    inter.user.guild_permissions.administrator = False
    inter.user.guild.owner_id = 0
    inter.response.is_done.return_value = False
    inter.response.send_message = AsyncMock()
    assert await page.interaction_check(inter) is False


# ─────────────────────────────── Cog ───────────────────────────────


def make_bot(guild_ids, main_id=1, fraction_ids=()):
    bot = MagicMock()
    bot.config.get_main_server_id.return_value = main_id
    bot.config.get_fraction_server_ids.return_value = list(fraction_ids)
    bot.config.get_request_reminder_first_hours.return_value = 2
    bot.config.get_request_reminder_second_hours.return_value = 6
    bot.config.get_request_reminder_check_minutes.return_value = 5
    bot.guilds = [SimpleNamespace(id=i) for i in guild_ids]
    return bot


def test_faction_guilds_excludes_main_or_uses_list():
    assert [g.id for g in faction_guilds(make_bot([1, 2, 3]))] == [2, 3]
    assert [g.id for g in faction_guilds(make_bot([1, 2, 3], fraction_ids=[3]))] == [3]


def test_reminder_schedule():
    cog = FactionRequestsCog(make_bot([1]))
    assert not cog.reminder_due(1.5, 0)
    assert cog.reminder_due(2.0, 0)
    assert not cog.reminder_due(5.0, 1)
    assert cog.reminder_due(6.0, 1)
    assert not cog.reminder_due(100, 2)  # больше двух напоминаний не шлём


async def test_place_entry_message_creates_then_edits(repo):
    channel = MagicMock(spec=discord.TextChannel)
    channel.mention = "#roles"
    sent = MagicMock(id=4242)
    sent.edit = AsyncMock()
    channel.send = AsyncMock(return_value=sent)
    channel.fetch_message = AsyncMock(return_value=sent)
    guild = MagicMock()
    guild.id = GID
    guild.name = "LSPD"
    guild.get_channel.return_value = channel
    bot = MagicMock()
    bot.faction_requests = repo
    bot.config.get_main_invite_url.return_value = None

    ok, text = await place_entry_message(bot, guild)
    assert not ok and "канал" in text  # канал кнопки ещё не выбран

    await repo.update_settings(GID, button_channel_id=55)
    ok, _ = await place_entry_message(bot, guild)
    assert ok and channel.send.await_count == 1
    assert (await repo.get_settings(GID)).button_message_id == 4242

    ok, text = await place_entry_message(bot, guild)
    assert ok and "обновлено" in text
    assert channel.send.await_count == 1  # второй раз не дублирует
    sent.edit.assert_awaited_once()


async def test_place_entry_message_replaces_legacy_embed_message(repo):
    """Сообщение с кнопкой старого формата (embed) удаляется и публикуется заново на V2."""
    legacy = MagicMock(id=1)
    legacy.flags.components_v2 = False
    legacy.delete = AsyncMock()
    fresh = MagicMock(id=2)
    channel = MagicMock(spec=discord.TextChannel)
    channel.mention = "#roles"
    channel.fetch_message = AsyncMock(return_value=legacy)
    channel.send = AsyncMock(return_value=fresh)
    guild = MagicMock()
    guild.id = GID
    guild.name = "LSPD"
    guild.get_channel.return_value = channel
    bot = MagicMock()
    bot.faction_requests = repo
    bot.config.get_main_invite_url.return_value = None
    await repo.update_settings(GID, button_channel_id=55, button_message_id=1)

    ok, _ = await place_entry_message(bot, guild)
    assert ok
    legacy.delete.assert_awaited_once()
    view = channel.send.await_args.kwargs["view"]
    assert isinstance(view, discord.ui.LayoutView)
    assert (await repo.get_settings(GID)).button_message_id == 2


async def test_deleted_card_and_channel_close_pending_requests(repo):
    for mid, channel in ((900, 10), (901, 10), (902, 11)):
        await repo.create_request(
            message_id=mid, guild_id=1001, channel_id=channel, user_id=mid, ic_nickname="a",
            ooc_nickname="b", requested_roles="c", forum_account="d",
        )
    bot = make_bot([1])
    bot.faction_requests = repo
    cog = FactionRequestsCog(bot)

    await cog.on_raw_message_delete(SimpleNamespace(guild_id=1001, message_id=900))
    assert (await repo.get_request(900))["status"] == "deleted"
    assert (await repo.get_request(901))["status"] == "pending"

    await cog.on_guild_channel_delete(SimpleNamespace(id=10, guild=SimpleNamespace(id=1001)))
    assert (await repo.get_request(901))["status"] == "deleted"
    assert (await repo.get_request(902))["status"] == "pending"

    await cog.on_raw_bulk_message_delete(SimpleNamespace(guild_id=1001, message_ids={902}))
    assert (await repo.get_request(902))["status"] == "deleted"

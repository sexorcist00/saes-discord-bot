"""
Тесты членства на САЕС: при выходе снимаются все роли, которые бот может снять,
игроку уходит ЛС с причиной; при возвращении в пределах срока роли возвращаются.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.cogs import membership
from bot.cogs.membership import MembershipCog, is_member_of_main
from bot.database.models import initialize_database
from bot.database.operations import DatabaseOperations
from bot.database.revoked_roles import RevokedRolesRepository

MAIN_SERVER_ID = 1000
FRACTION_SERVER_ID = 2000
OTHER_FRACTION_ID = 3000


@pytest.fixture
async def repo(tmp_path):
    path = str(tmp_path / "bot.db")
    await initialize_database(path)
    ops = DatabaseOperations(path)
    await ops.connect()
    yield RevokedRolesRepository(ops)
    await ops.close()


def make_role(role_id: int, *, default=False, manageable=True):
    role = MagicMock()
    role.id = role_id
    role.name = f"role{role_id}"
    role.is_default.return_value = default
    role.manageable = manageable and not default
    return role


def make_guild(guild_id, name, roles):
    guild = MagicMock()
    guild.id = guild_id
    guild.name = name
    by_id = {r.id: r for r in roles}
    guild.get_role.side_effect = by_id.get
    guild.get_member.return_value = None
    guild.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
    return guild


def make_member(user_id, guild, roles):
    member = MagicMock()
    member.id = user_id
    member.bot = False
    member.guild = guild
    member.roles = list(roles)

    async def remove_roles(*rs, reason=None):
        member.roles = [r for r in member.roles if r not in rs]

    async def add_roles(*rs, reason=None):
        member.roles = member.roles + list(rs)

    member.remove_roles = AsyncMock(side_effect=remove_roles)
    member.add_roles = AsyncMock(side_effect=add_roles)
    member.send = AsyncMock()
    member.guild_permissions.administrator = False
    member.display_name = f"user{user_id}"
    guild.get_member.return_value = member
    return member


async def fake_manageable(guild, role_ids):
    ok, bad = [], []
    for rid in role_ids:
        role = guild.get_role(rid)
        (ok if role is not None and role.manageable else bad).append(role if role is not None and role.manageable else rid)
    return ok, bad


def make_cog(repo, guilds, *, restore_days=30, invite=None, keep=(), main=None):
    bot = MagicMock()
    bot.config.get_keep_role_ids.return_value = list(keep)
    bot.config.get_main_server_id.return_value = MAIN_SERVER_ID
    bot.config.get_fraction_server_ids.return_value = []
    bot.config.get_role_restore_days.return_value = restore_days
    bot.config.get_main_invite_url.return_value = invite
    bot.guilds = guilds
    lookup = {g.id: g for g in guilds}
    if main is not None:
        lookup[MAIN_SERVER_ID] = main
    bot.get_guild.side_effect = lookup.get
    bot.db.log_sync_event = AsyncMock()
    bot.revoked_roles = repo
    bot.faction_requests.get_settings = AsyncMock(return_value=None)
    bot.callouts.get_guild = AsyncMock(return_value=None)
    return MembershipCog(bot)


@pytest.fixture(autouse=True)
def _manageable():
    with patch.object(membership, "get_manageable_roles", side_effect=fake_manageable):
        yield


def main_member(user_id=777):
    main = MagicMock()
    main.id = MAIN_SERVER_ID
    m = MagicMock()
    m.id = user_id
    m.bot = False
    m.guild = main
    m.send = AsyncMock()
    return m


# ─────────────────────────────── Выход ───────────────────────────────


@pytest.mark.asyncio
async def test_leave_removes_every_manageable_role_and_explains_in_dm(repo):
    everyone, rank, dept, above_bot = (make_role(1, default=True), make_role(50),
                                       make_role(51), make_role(52, manageable=False))
    guild = make_guild(FRACTION_SERVER_ID, "LSPD", [everyone, rank, dept, above_bot])
    member = make_member(777, guild, [everyone, rank, dept, above_bot])
    cog = make_cog(repo, [guild], invite="https://discord.gg/saes")
    leaver = main_member()

    await cog.on_member_remove(leaver)

    assert member.roles == [everyone, above_bot]
    assert await repo.pending(777, keep_days=30) == {FRACTION_SERVER_ID: [50, 51]}
    dm = leaver.send.await_args.args[0]
    assert dm.startswith("Вас нет на Discord-сервере сообщества SAES, поэтому ваши роли были сняты на сервере:\n")
    assert "**LSPD**" in dm and "в течение 30 дн." in dm
    assert "Вступите на сервер SAES (https://discord.gg/saes), чтобы получать актуальные новости" in dm


@pytest.mark.asyncio
async def test_leave_ignores_fraction_server_and_silent_without_roles(repo):
    guild = make_guild(FRACTION_SERVER_ID, "LSPD", [])
    cog = make_cog(repo, [guild])
    cog.revoke_fraction_roles = AsyncMock(return_value=[])

    other = main_member()
    other.guild = guild
    await cog.on_member_remove(other)
    cog.revoke_fraction_roles.assert_not_awaited()

    leaver = main_member()
    await cog.on_member_remove(leaver)
    cog.revoke_fraction_roles.assert_awaited_once_with(777)
    leaver.send.assert_not_awaited()  # ничего не сняли — не пишем


# ─────────────────────────────── Возвращение ───────────────────────────────


@pytest.mark.asyncio
async def test_return_to_saes_restores_roles_and_dms(repo):
    everyone, rank, dept = make_role(1, default=True), make_role(50), make_role(51)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [everyone, rank, dept])
    member = make_member(777, lspd, [everyone, rank, dept])
    cog = make_cog(repo, [lspd])
    await cog.on_member_remove(main_member())
    assert member.roles == [everyone]

    returner = main_member()
    await cog.on_member_join(returner)

    assert {r.id for r in member.roles} == {1, 50, 51}
    assert await repo.pending(777, keep_days=30) == {}
    assert "возвращены" in returner.send.await_args.args[0] and "**LSPD**" in returner.send.await_args.args[0]


@pytest.mark.asyncio
async def test_restore_skips_deleted_roles_and_waits_for_absent_server(repo):
    rank = make_role(50)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [rank])           # роли 51 больше нет
    lssd = make_guild(OTHER_FRACTION_ID, "LSSD", [make_role(60)])  # игрок ушёл и отсюда
    member = make_member(777, lspd, [])
    await repo.save(777, FRACTION_SERVER_ID, [50, 51], keep_days=30)
    await repo.save(777, OTHER_FRACTION_ID, [60], keep_days=30)
    cog = make_cog(repo, [lspd, lssd])

    await cog.on_member_join(main_member())
    assert [r.id for r in member.roles] == [50]
    assert await repo.pending(777, keep_days=30) == {OTHER_FRACTION_ID: [60]}

    # Зашёл на LSSD, уже состоя в САЕС, — роли вернулись там
    lssd_member = make_member(777, lssd, [])
    with patch.object(membership, "is_member_of_main", AsyncMock(return_value=True)):
        await cog.on_member_join(lssd_member)
    assert [r.id for r in lssd_member.roles] == [60]
    assert await repo.pending(777, keep_days=30) == {}


@pytest.mark.asyncio
async def test_fraction_join_without_saes_restores_nothing(repo):
    lssd = make_guild(OTHER_FRACTION_ID, "LSSD", [make_role(60)])
    await repo.save(777, OTHER_FRACTION_ID, [60], keep_days=30)
    member = make_member(777, lssd, [])
    cog = make_cog(repo, [lssd])
    with patch.object(membership, "is_member_of_main", AsyncMock(return_value=False)):
        await cog.on_member_join(member)
    assert member.roles == []
    assert await repo.pending(777, keep_days=30) == {OTHER_FRACTION_ID: [60]}


@pytest.mark.asyncio
async def test_restore_window_expires(repo):
    await repo.save(777, FRACTION_SERVER_ID, [50], keep_days=30)
    await repo._ops._execute(
        "UPDATE saes_revoked_roles SET revoked_at = datetime('now', '-31 days')", ()
    )
    assert await repo.pending(777, keep_days=30) == {}


@pytest.mark.asyncio
async def test_repeated_leave_merges_remembered_roles(repo):
    await repo.save(777, FRACTION_SERVER_ID, [50], keep_days=30)
    await repo.save(777, FRACTION_SERVER_ID, [51, 50], keep_days=30)
    assert await repo.pending(777, keep_days=30) == {FRACTION_SERVER_ID: [50, 51]}


@pytest.mark.asyncio
async def test_restore_disabled_keeps_old_behaviour(repo):
    rank = make_role(50)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [rank])
    make_member(777, lspd, [rank])
    cog = make_cog(repo, [lspd], restore_days=0)
    leaver = main_member()
    await cog.on_member_remove(leaver)
    assert await repo.pending(777, keep_days=30) == {}
    assert "подайте заявку заново" in leaver.send.await_args.args[0]


# ─────────────────────────── Доставка и исключения ───────────────────────────


@pytest.mark.asyncio
async def test_keep_roles_are_never_removed(repo):
    everyone, liaison, rank = make_role(1, default=True), make_role(70), make_role(50)
    lspd = make_guild(FRACTION_SERVER_ID, "LSSD", [everyone, liaison, rank])
    member = make_member(777, lspd, [everyone, liaison, rank])
    cog = make_cog(repo, [lspd], keep=[70])
    await cog.on_member_remove(main_member())
    assert member.roles == [everyone, liaison]
    assert await repo.pending(777, keep_days=30) == {FRACTION_SERVER_ID: [50]}


@pytest.mark.asyncio
async def test_closed_dm_opens_private_thread_and_restore_deletes_it(repo):
    rank = make_role(50)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [rank])
    member = make_member(777, lspd, [rank])
    cog = make_cog(repo, [lspd], invite="https://discord.gg/saes")
    leaver = main_member()
    leaver.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "closed"))
    channel = MagicMock()
    thread = MagicMock(id=555)
    with patch.object(membership.saes_notice, "notice_channel", AsyncMock(return_value=(channel, "#roles"))), \
         patch.object(membership.saes_notice, "open_notice_thread", AsyncMock(return_value=thread)) as opened:
        await cog.on_member_remove(leaver)
    opened.assert_awaited_once()
    assert opened.await_args.args[1] is member
    assert "https://discord.gg/saes" in opened.await_args.args[2]
    assert await repo.get_thread(777, FRACTION_SERVER_ID) == 555

    with patch.object(membership.saes_notice, "delete_notice_thread", AsyncMock()) as deleted:
        await cog.on_member_join(main_member())
    deleted.assert_awaited_once_with(lspd, 555)
    assert await repo.pending(777, keep_days=30) == {}


# ─────────────────────────────── Чистка ───────────────────────────────


def sweep_world(repo):
    everyone = make_role(1, default=True)
    rank, liaison = make_role(50), make_role(70)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [everyone, rank, liaison])
    lspd.owner_id = 1
    lspd.chunked = True
    in_saes = make_member(10, lspd, [everyone, rank])
    absent = make_member(20, lspd, [everyone, rank, liaison])
    admin = make_member(30, lspd, [everyone, rank])
    admin.guild_permissions.administrator = True
    only_liaison = make_member(40, lspd, [everyone, liaison])
    bot_user = make_member(50, lspd, [everyone, rank])
    bot_user.bot = True
    lspd.members = [in_saes, absent, admin, only_liaison, bot_user]
    lspd.get_member.side_effect = {m.id: m for m in lspd.members}.get

    main = MagicMock()
    main.id = MAIN_SERVER_ID
    main.chunked = True
    main.get_member.side_effect = lambda uid: MagicMock() if uid == 10 else None
    cog = make_cog(repo, [lspd], keep=[70], main=main, invite="https://discord.gg/saes")
    return cog, lspd, absent


@pytest.mark.asyncio
async def test_sweep_plan_targets_only_absent_non_admins(repo):
    cog, lspd, absent = sweep_world(repo)
    plan = await cog.plan_sweep()
    gp = plan.guilds[0]
    assert [m.id for m, _ in gp.targets] == [20]
    assert [r.id for r in gp.targets[0][1]] == [50]   # liaison остаётся
    assert gp.skipped_admins == 1
    assert "20,user20" not in plan.csv() and plan.csv().startswith("user_id,")


@pytest.mark.asyncio
async def test_sweep_plan_refuses_without_member_list(repo):
    cog, _, _ = sweep_world(repo)
    main = cog.bot.get_guild(MAIN_SERVER_ID)
    main.chunked = False
    main.chunk = AsyncMock()
    with pytest.raises(membership.SweepError):
        await cog.plan_sweep()


@pytest.mark.asyncio
async def test_sweep_run_strips_notifies_and_remembers_forever(repo):
    cog, lspd, absent = sweep_world(repo)
    plan = await cog.plan_sweep()
    with patch.object(cog, "in_saes", AsyncMock(return_value=False)), \
         patch.object(membership, "SWEEP_DELAY_SECONDS", 0):
        report = await cog.run_sweep(plan)
    assert (report.users_done, report.dm_ok, report.unreached) == (1, 1, [])
    assert [r.id for r in absent.roles] == [1, 70]
    dm = absent.send.await_args.args[0]
    assert "Вас нет на Discord-сервере сообщества SAES" in dm and "https://discord.gg/saes" in dm
    await repo._ops._execute("UPDATE saes_revoked_roles SET revoked_at = datetime('now', '-400 days')", ())
    assert await repo.pending(20, keep_days=30) == {FRACTION_SERVER_ID: [50]}   # бессрочно


@pytest.mark.asyncio
async def test_sweep_skips_who_joined_meanwhile_and_reports_unreached(repo):
    cog, lspd, absent = sweep_world(repo)
    plan = await cog.plan_sweep()
    with patch.object(cog, "in_saes", AsyncMock(return_value=True)), \
         patch.object(membership, "SWEEP_DELAY_SECONDS", 0):
        report = await cog.run_sweep(plan)
    assert report.joined_meanwhile == 1 and report.users_done == 0
    assert [r.id for r in absent.roles] == [1, 50, 70]

    absent.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "closed"))
    with patch.object(cog, "in_saes", AsyncMock(return_value=False)), \
         patch.object(membership, "SWEEP_DELAY_SECONDS", 0), \
         patch.object(membership.saes_notice, "notice_channel", AsyncMock(return_value=(None, "нет"))):
        report = await cog.run_sweep(plan)
    assert report.dm_ok == 0 and len(report.unreached) == 1 and "LSPD" in report.unreached[0]


@pytest.mark.asyncio
async def test_sweep_leaves_alone_when_membership_unknown(repo):
    cog, lspd, absent = sweep_world(repo)
    plan = await cog.plan_sweep()
    with patch.object(cog, "in_saes", AsyncMock(return_value=None)), \
         patch.object(membership, "SWEEP_DELAY_SECONDS", 0):
        report = await cog.run_sweep(plan)
    assert report.users_done == 0 and len(report.errors) == 1
    assert [r.id for r in absent.roles] == [1, 50, 70]


# ─────────────── Роли, выданные человеку не из САЕС ───────────────


@pytest.mark.asyncio
async def test_role_granted_to_non_member_is_removed_once_and_remembered(repo):
    cog, lspd, absent = sweep_world(repo)
    lspd.get_member.side_effect = None
    lspd.get_member.return_value = absent
    with patch.object(cog, "in_saes", AsyncMock(return_value=False)):
        removed = await cog.enforce_grant(lspd, 20, {50, 70})
    assert [r.id for r in removed] == [50]                      # liaison не трогаем
    assert [r.id for r in absent.roles] == [1, 70]
    dm = absent.send.await_args.args[0]
    assert "**LSPD**" in dm and dm.endswith("Роли вернутся автоматически сразу после входа.")
    await repo._ops._execute("UPDATE saes_revoked_roles SET revoked_at = datetime('now', '-400 days')", ())
    assert await repo.pending(20, keep_days=30) == {FRACTION_SERVER_ID: [50]}


@pytest.mark.asyncio
async def test_role_grant_ignored_for_members_admins_and_unknown(repo):
    cog, lspd, absent = sweep_world(repo)
    lspd.get_member.side_effect = None
    lspd.get_member.return_value = absent
    for status in (True, None):
        with patch.object(cog, "in_saes", AsyncMock(return_value=status)):
            assert await cog.enforce_grant(lspd, 20, {50}) == []
    absent.guild_permissions.administrator = True
    with patch.object(cog, "in_saes", AsyncMock(return_value=False)):
        assert await cog.enforce_grant(lspd, 20, {50}) == []
    assert [r.id for r in absent.roles] == [1, 50, 70]
    absent.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_role_updates_are_batched_into_one_check(repo):
    cog, lspd, absent = sweep_world(repo)
    before = MagicMock(roles=[make_role(1, default=True)])
    step1 = MagicMock(bot=False, guild=lspd, id=20, roles=[make_role(1, default=True), make_role(50)])
    step2 = MagicMock(bot=False, guild=lspd, id=20, roles=[make_role(1, default=True), make_role(50), make_role(51)])
    with patch.object(membership, "GRANT_DEBOUNCE_SECONDS", 0), \
         patch.object(cog, "enforce_grant", AsyncMock()) as enforce:
        await cog.on_member_update(before, step1)
        await cog.on_member_update(step1, step2)
        await asyncio.gather(*cog._tasks)
    enforce.assert_awaited_once()
    assert enforce.await_args.args[2] == {50, 51}

    # снятие ролей (ничего не добавлено) не проверяется
    with patch.object(cog, "enforce_grant", AsyncMock()) as enforce:
        await cog.on_member_update(step2, before)
    assert not cog._tasks and not cog._pending_grants


@pytest.mark.asyncio
async def test_second_notice_goes_to_existing_thread(repo):
    rank = make_role(50)
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [rank])
    member = make_member(777, lspd, [rank])
    member.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "closed"))
    await repo.save(777, FRACTION_SERVER_ID, [49], keep_days=30, permanent=True)
    await repo.set_thread(777, FRACTION_SERVER_ID, 555)
    cog = make_cog(repo, [lspd])
    existing = MagicMock(id=555)
    with patch.object(membership.saes_notice, "post_in_thread", AsyncMock(return_value=existing)) as posted, \
         patch.object(membership.saes_notice, "open_notice_thread", AsyncMock()) as opened, \
         patch.object(membership.saes_notice, "notice_channel", AsyncMock(return_value=(MagicMock(), "#x"))):
        result = await cog.notify(member, [(lspd, [rank])], "dm", "thread")
    assert posted.await_args.args[1] == 555 and result.threads == [existing]
    opened.assert_not_awaited()


@pytest.mark.asyncio
async def test_in_saes_is_strict():
    import types
    main = MagicMock()
    main.get_member.return_value = None
    bot = MagicMock()
    bot.config.get_main_server_id.return_value = MAIN_SERVER_ID
    bot.get_guild.return_value = main
    cog = MembershipCog(bot)
    main.fetch_member = AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "x"))
    assert await cog.in_saes(1) is False
    main.fetch_member = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=500), "x"))
    assert await cog.in_saes(1) is None
    bot.get_guild.return_value = None
    assert await cog.in_saes(1) is None


# ─────────────────────────── Канал для веток ───────────────────────────


def text_channel(name, *, everyone_view=True, bot_threads=True):
    channel = MagicMock(spec=discord.TextChannel)
    channel.name = name

    def perms(target):
        p = MagicMock()
        if getattr(target, "is_default_role", False):
            p.view_channel = everyone_view
        else:
            p.view_channel = True
            p.create_private_threads = bot_threads
            p.send_messages_in_threads = bot_threads
        return p

    channel.permissions_for.side_effect = perms
    return channel


@pytest.mark.asyncio
async def test_notice_channel_prefers_visible_button_channel():
    from bot.core import saes_notice
    guild = MagicMock()
    guild.default_role = MagicMock(is_default_role=True)
    guild.me = MagicMock(is_default_role=False)
    hidden = text_channel("заявки", everyone_view=False)
    system = text_channel("general")
    guild.get_channel.side_effect = {11: hidden}.get
    guild.system_channel = system
    bot = MagicMock()
    bot.faction_requests.get_settings = AsyncMock(return_value=MagicMock(button_channel_id=11))
    bot.callouts.get_guild = AsyncMock(return_value=None)
    channel, note = await saes_notice.notice_channel(bot, guild)
    assert channel is system and note == "#general"

    guild.system_channel = text_channel("general", bot_threads=False)
    channel, note = await saes_notice.notice_channel(bot, guild)
    assert channel is None and "не виден" in note and "приватные ветки" in note


@pytest.mark.asyncio
async def test_is_member_of_main_cache_hit():
    """get_member вернул участника — членство подтверждено без fetch."""
    main_guild = MagicMock()
    main_guild.get_member.return_value = MagicMock()
    main_guild.fetch_member = AsyncMock()

    bot = MagicMock()
    bot.config.get_main_server_id.return_value = MAIN_SERVER_ID
    bot.get_guild.return_value = main_guild

    assert await is_member_of_main(bot, 777) is True
    main_guild.fetch_member.assert_not_awaited()


@pytest.mark.asyncio
async def test_is_member_of_main_not_found():
    """Участника нет ни в кеше, ни на сервере — членство не подтверждено."""
    import discord

    main_guild = MagicMock()
    main_guild.get_member.return_value = None
    main_guild.fetch_member = AsyncMock(
        side_effect=discord.NotFound(MagicMock(status=404), "not found")
    )

    bot = MagicMock()
    bot.config.get_main_server_id.return_value = MAIN_SERVER_ID
    bot.get_guild.return_value = main_guild

    assert await is_member_of_main(bot, 777) is False


@pytest.mark.asyncio
async def test_forget_guild_drops_only_that_server(repo):
    await repo.save(1, FRACTION_SERVER_ID, [5], keep_days=30, permanent=True)
    await repo.save(1, 999, [6], keep_days=30, permanent=True)
    assert await repo.forget_guild(FRACTION_SERVER_ID) == 1
    assert await repo.pending(1, keep_days=30) == {999: [6]}


def test_notice_texts_match_owner_wording():
    lspd = make_guild(FRACTION_SERVER_ID, "LSPD", [])
    invite = "https://discord.gg/saes"
    assert membership.missing_dm([lspd], invite) == (
        "Вас нет на Discord-сервере сообщества SAES, поэтому ваши роли были сняты на сервере:\n"
        "• **LSPD**\n\n"
        "Вступите на сервер SAES (https://discord.gg/saes), чтобы получать актуальные новости об игре "
        "в разделе государственных организаций, иметь удобную возможность межфракционной коммуникации.\n\n"
        "Роли вернутся автоматически сразу после входа.")
    thread = membership.missing_thread(invite)
    assert thread.startswith("Вас нет на Discord-сервере сообщества SAES, поэтому ваши роли на этом сервере были сняты.")
    assert thread.endswith("-# Эту ветку видите только вы и модераторы сервера.")
    assert membership.granted_dm(lspd, [], invite) == membership.missing_dm([lspd], invite)
    assert "в течение 30 дн." in membership.left_server_thread(30, invite)
    assert "Вступите на сервер SAES, чтобы" in membership.missing_dm([lspd], None)


def test_server_word_follows_count():
    one = [make_guild(1, "LSPD", [])]
    two = one + [make_guild(2, "LSSD", [])]
    assert "сняты на сервере:\n" in membership.missing_dm(one)
    assert "сняты на серверах:\n" in membership.missing_dm(two)
    assert "возвращены на сервере:" in membership.restored_dm(one)
    assert "возвращены на серверах:" in membership.restored_dm(two)

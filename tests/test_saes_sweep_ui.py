"""Окно /saes_sweep: доступ, предпросмотр, запуск только по кнопке, отчёт."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot.cogs.membership import SweepGuildPlan, SweepPlan, SweepReport
from bot.ui import saes_sweep as ui

MAIN = 1000


def guild(gid, name):
    g = MagicMock()
    g.id = gid
    g.name = name
    return g


def make_cog(guilds, plan):
    cog = MagicMock()
    cog.bot.config.get_main_server_id.return_value = MAIN
    cog.invite = "https://discord.gg/saes"
    cog.sweep_running = False
    cog._get_fraction_guilds.return_value = guilds
    cog.plan_sweep = AsyncMock(return_value=plan)
    cog.run_sweep = AsyncMock(return_value=SweepReport(users_total=1, users_done=1, dm_ok=1, roles_removed=2))
    return cog


def make_plan(g):
    member = MagicMock()
    member.id = 20
    member.__str__ = lambda self: "absent"
    role = SimpleNamespace(name="Officer")
    gp = SweepGuildPlan(guild=g, targets=[(member, [role, role])], skipped_admins=1,
                        channel=MagicMock(), channel_note="#roles")
    return SweepPlan(guilds=[gp])


def interaction(*, guild_id=MAIN, admin=True, user_id=5):
    inter = MagicMock()
    inter.guild.id = guild_id
    inter.user.id = user_id
    inter.user.guild_permissions.administrator = admin
    inter.response.send_message = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.followup.send = AsyncMock()
    inter.channel.send = AsyncMock(return_value=MagicMock(edit=AsyncMock()))
    return inter


def texts(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


@pytest.mark.asyncio
async def test_only_main_server_admins_can_open():
    g = guild(2000, "LSPD")
    cog = make_cog([g], make_plan(g))
    for inter in (interaction(admin=False), interaction(guild_id=2000)):
        await ui.open_sweep_preview(cog, inter)
        assert "администраторов главного сервера" in inter.response.send_message.await_args.args[0]
    cog.plan_sweep.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_shows_plan_and_changes_nothing():
    g = guild(2000, "LSPD")
    plan = make_plan(g)
    cog = make_cog([g], plan)
    inter = interaction()
    await ui.open_sweep_preview(cog, inter)

    kwargs = inter.followup.send.await_args.kwargs
    view = kwargs["view"]
    body = texts(view)
    assert "**1** чел." in body and "**LSPD** — 1 чел., 2 ролей" in body
    assert "админов пропущено: 1" in body and "#roles" in body and "https://discord.gg/saes" in body
    assert kwargs["file"].filename == ui.PLAN_FILE and kwargs["ephemeral"]
    assert view.total_children_count <= 40
    cog.run_sweep.assert_not_awaited()


@pytest.mark.asyncio
async def test_run_button_executes_and_reports_in_channel():
    g = guild(2000, "LSPD")
    plan = make_plan(g)
    cog = make_cog([g], plan)
    view = ui.SweepPreview(cog, 5, plan)
    inter = interaction()
    assert await view.interaction_check(inter)
    assert not await view.interaction_check(interaction(user_id=6))

    await view._on_run(inter)
    cog.run_sweep.assert_awaited_once()
    message = inter.channel.send.return_value
    final = message.edit.await_args.kwargs["view"]
    assert "Чистка завершена" in texts(final) and "в ЛС: **1**" in texts(final)
    assert cog.sweep_running is False


@pytest.mark.asyncio
async def test_run_refused_when_channel_is_closed_for_bot():
    g = guild(2000, "LSPD")
    plan = make_plan(g)
    cog = make_cog([g], plan)
    inter = interaction()
    inter.channel.send = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    await ui.SweepPreview(cog, 5, plan)._on_run(inter)
    cog.run_sweep.assert_not_awaited()
    assert cog.sweep_running is False

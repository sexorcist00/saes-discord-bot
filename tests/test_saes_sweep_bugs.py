"""Найденные баги /saes_sweep: каждый тест сначала воспроизводит ошибку."""

import csv
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from bot.cogs import membership
from bot.cogs.membership import SweepError, SweepGuildPlan, SweepPlan
from bot.ui import saes_sweep as ui
from tests.test_membership import MAIN_SERVER_ID, _manageable, repo, sweep_world  # noqa: F401 — фикстуры
from tests.test_saes_sweep_ui import guild, interaction, make_cog, make_plan, texts


def fake_member(uid, name="user"):
    m = MagicMock()
    m.id = uid
    m.__str__ = lambda self: name
    return m


@pytest.mark.asyncio
async def test_plan_crash_is_reported_instead_of_endless_thinking():
    g = guild(2000, "LSPD")
    cog = make_cog([g], make_plan(g))
    cog.plan_sweep = AsyncMock(side_effect=TimeoutError())
    inter = interaction()
    await ui.open_sweep_preview(cog, inter)
    assert "Не удалось составить список" in texts(inter.followup.send.await_args.kwargs["view"])


@pytest.mark.asyncio
async def test_run_tells_admin_when_fresh_plan_fails():
    g = guild(2000, "LSPD")
    plan = make_plan(g)
    cog = make_cog([g], plan)
    cog.plan_sweep = AsyncMock(side_effect=SweepError("Главный сервер САЕС недоступен боту."))
    inter = interaction()
    await ui.SweepPreview(cog, 5, plan)._on_run(inter)
    cog.run_sweep.assert_not_awaited()
    assert "недоступен" in texts(inter.followup.send.await_args.kwargs["view"])
    assert cog.sweep_running is False


@pytest.mark.asyncio
async def test_run_touches_only_people_from_the_preview():
    g = guild(2000, "LSPD")
    preview = make_plan(g)                                    # в окне — только 20
    fresh = make_plan(g)
    fresh.guilds[0].targets.append((fake_member(21, "newcomer"), [SimpleNamespace(name="Officer")]))
    cog = make_cog([g], fresh)
    await ui.SweepPreview(cog, 5, preview)._on_run(interaction())
    ran = cog.run_sweep.await_args.args[0]
    assert set(ran.users) == {20}


@pytest.mark.asyncio
async def test_final_report_survives_deleted_progress_message():
    g = guild(2000, "LSPD")
    plan = make_plan(g)
    cog = make_cog([g], plan)
    inter = interaction()
    message = MagicMock(edit=AsyncMock(side_effect=discord.NotFound(MagicMock(status=404), "gone")))
    inter.channel.send = AsyncMock(return_value=message)
    await ui.SweepPreview(cog, 5, plan)._on_run(inter)
    assert inter.channel.send.await_count == 2
    assert "Чистка завершена" in texts(inter.channel.send.await_args.kwargs["view"])


@pytest.mark.asyncio
async def test_skipped_people_still_paced_and_progress_reported(repo):  # noqa: F811
    cog, lspd, _ = sweep_world(repo)
    people = [(fake_member(100 + i), [SimpleNamespace(name="r")]) for i in range(10)]
    plan = SweepPlan(guilds=[SweepGuildPlan(guild=lspd, targets=people)])
    progress = AsyncMock()
    with patch.object(cog, "in_saes", AsyncMock(return_value=None)), \
         patch.object(membership.asyncio, "sleep", AsyncMock()) as sleep:
        report = await cog.run_sweep(plan, progress)
    assert len(report.errors) == 10
    assert sleep.await_count == 10
    progress.assert_awaited_once()


@pytest.mark.asyncio
async def test_joining_saes_during_strip_gets_roles_back(repo):  # noqa: F811
    cog, lspd, absent = sweep_world(repo)
    main = cog.bot.get_guild(MAIN_SERVER_ID)
    main.get_member.side_effect = (lambda uid: MagicMock()
                                   if uid == 10 or (uid == 20 and absent.remove_roles.await_count) else None)
    plan = await cog.plan_sweep()
    with patch.object(cog, "in_saes", AsyncMock(return_value=False)), \
         patch.object(cog, "restore_roles", AsyncMock(return_value=[])) as restore, \
         patch.object(membership, "SWEEP_DELAY_SECONDS", 0):
        await cog.run_sweep(plan)
    restore.assert_awaited_once()
    assert restore.await_args.args[0] == 20


def test_csv_is_safe_to_open_in_excel():
    g = guild(2000, 'LSPD "old", main')
    member = fake_member(20, "=HYPERLINK(evil)")
    role = SimpleNamespace(name="=cmd|' /C calc'!A0")
    plan = SweepPlan(guilds=[SweepGuildPlan(guild=g, targets=[(member, [role])])])
    rows = list(csv.reader(io.StringIO(plan.csv())))
    assert rows[1][0] == "20"
    assert rows[1][1].startswith("'=") and rows[1][2] == 'LSPD "old", main'
    assert rows[1][3].startswith("'=")

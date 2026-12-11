"""
Тесты UI запросника: проверки на кнопке подачи, карточка проверки
(DynamicItem, пагинация), выдача пресета с атомарным захватом, отказ, «Выполнено».
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot.ui.faction_requests as ui
from bot.core.faction_requests import GrantResult
from bot.database.faction_requests import FactionRequestsRepository, FactionSettings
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


def make_interaction(repo, *, user_id=500, roles=(), admin=False, message=None):
    inter = MagicMock()
    inter.client.faction_requests = repo
    inter.guild.id = GID
    inter.guild.name = "LSPD"
    inter.guild.get_role.return_value = None
    inter.user = MagicMock(spec=discord.Member)
    inter.user.id = user_id
    inter.user.roles = [SimpleNamespace(id=r) for r in roles]
    inter.user.guild_permissions.administrator = admin
    inter.user.guild.owner_id = 0
    inter.user.display_name = "Reviewer"
    inter.response.is_done.return_value = False
    inter.response.send_message = AsyncMock()
    inter.response.send_modal = AsyncMock()
    inter.response.defer = AsyncMock()
    inter.response.edit_message = AsyncMock()
    inter.followup.send = AsyncMock()
    inter.edit_original_response = AsyncMock()
    inter.message = message
    return inter


def sent_text(inter) -> str:
    call = inter.response.send_message.await_args or inter.followup.send.await_args
    return call.args[0] if call.args else call.kwargs.get("content", "")


async def ready(repo, **extra):
    return await repo.update_settings(GID, review_channel_id=10, reviewer_role_ids=[7], **extra)


async def make_request(repo, message_id=900, user_id=500):
    await repo.create_request(
        message_id=message_id, guild_id=GID, channel_id=10, user_id=user_id,
        ic_nickname="John Doe", ooc_nickname="jd", requested_roles="Officer",
        forum_account="f", embed={},
    )


# ───────────────────────────── Кнопка подачи ─────────────────────────────


async def press_entry(inter):
    view = ui.RequestEntryView()
    await view.open_request.callback(inter)


async def test_entry_rejects_when_not_configured(repo):
    inter = make_interaction(repo)
    await press_entry(inter)
    assert "не работает" in sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


async def test_entry_requires_saes_membership(repo):
    await ready(repo)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=False)):
        await press_entry(inter)
    assert "САЕС" in sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


async def test_entry_blocks_second_pending_request(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    assert "уже есть заявка" in sent_text(inter)


async def test_entry_cooldown_applies_to_players_not_reviewers(repo):
    await ready(repo, cooldown_minutes=10)
    await make_request(repo)
    await repo.finish_request(900, status="rejected", finished_by=1, reject_reason="x")

    player = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(player)
    assert "Подождите" in sent_text(player)

    reviewer = make_interaction(repo, roles=[7])
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(reviewer)
    reviewer.response.send_modal.assert_awaited_once()


async def test_entry_opens_modal_with_faction_forum_label(repo):
    await ready(repo, forum_label="Аккаунт на pd.ls-es.su")
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    modal = inter.response.send_modal.await_args.args[0]
    assert isinstance(modal, ui.RequestModal)
    assert modal.forum_account.label == "Аккаунт на pd.ls-es.su"


# ───────────────────────────── Карточка ─────────────────────────────


def fake_guild():
    g = MagicMock()
    g.id = GID
    g.emojis = []
    return g


async def test_review_view_layout_and_custom_ids(repo):
    view = await ui.build_review_view(repo, fake_guild())
    ids = [c.custom_id for c in view.children]
    assert ids[:4] == ["fr:act:done", "fr:act:reject", "fr:act:nick", "fr:act:settings"]
    assert ids[4] == "fr:nav:r:0"
    assert len(view.children) == 5  # без пагинации
    nav = view.children[4]
    assert [o.value for o in nav.item.options] == ["none"]  # пресетов нет


async def test_review_view_paginates_presets(repo):
    for i in range(30):
        await repo.create_preset(GID, name=f"P{i:02}", role_ids=[1], created_by=1)
    view = await ui.build_review_view(repo, fake_guild(), None, 1)
    nav = view.children[4]
    assert len(nav.item.options) == 5  # 30 - 25 на первой странице
    prev_btn, next_btn = view.children[5], view.children[6]
    assert not prev_btn.item.disabled and next_btn.item.disabled
    assert prev_btn.item.custom_id == "fr:page:r:1:p"


async def test_review_view_in_category_has_back_option(repo):
    root = await repo.create_category(GID, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=None, created_by=1)
    await repo.create_preset(GID, name="Officer", role_ids=[1], created_by=1, category_id=root)
    view = await ui.build_review_view(repo, fake_guild(), root, 0)
    nav = view.children[4]
    assert [o.value for o in nav.item.options][0] == "back"
    assert nav.item.custom_id == f"fr:nav:{root}:0"
    assert "Patrol" in nav.item.placeholder


async def test_dynamic_item_roundtrip_from_custom_id():
    import re
    match = re.fullmatch(ui.PresetNavSelect.__discord_ui_compiled_template__, "fr:nav:12:3")
    item = await ui.PresetNavSelect.from_custom_id(None, None, match)
    assert item.category_id == 12 and item.page == 3
    match = re.fullmatch(ui.PresetPageButton.__discord_ui_compiled_template__, "fr:page:r:0:n")
    btn = await ui.PresetPageButton.from_custom_id(None, None, match)
    assert btn.category_id is None and btn.direction == "n"


async def test_done_denied_for_non_reviewer(repo):
    await ready(repo)
    await make_request(repo)
    card = MagicMock(id=900)
    inter = make_interaction(repo, roles=[99], message=card)
    await ui.ReviewActionButton("done").callback(inter)
    assert "нет прав" in sent_text(inter)
    assert (await repo.get_request(900))["status"] == "pending"


async def test_done_closes_card_and_notifies(repo):
    await ready(repo)
    await make_request(repo)
    card = MagicMock(id=900)
    card.embeds = [discord.Embed(title="x")]
    card.edit = AsyncMock()
    inter = make_interaction(repo, roles=[7], message=card)
    with patch.object(ui, "resolve_user", AsyncMock(return_value=None)):
        await ui.ReviewActionButton("done").callback(inter)
    req = await repo.get_request(900)
    assert req["status"] == "approved" and req["finished_by"] == 500
    card.edit.assert_awaited_once()
    assert card.edit.await_args.kwargs["view"] is None


async def test_processed_request_is_not_touched_again(repo):
    await ready(repo)
    await make_request(repo)
    await repo.finish_request(900, status="rejected", finished_by=1, reject_reason="x")
    card = MagicMock(id=900)
    inter = make_interaction(repo, roles=[7], message=card)
    await ui.ReviewActionButton("done").callback(inter)
    assert "уже обработана" in sent_text(inter)


# ───────────────────────────── Выдача пресета ─────────────────────────────


def confirm_view(repo_request, role_ids=(1, 2)):
    card = MagicMock(id=900)
    card.embeds = [discord.Embed(title="x")]
    card.edit = AsyncMock()
    preset = {"preset_id": 5, "name": "Officer"}
    return ui.ConfirmPresetView(card, repo_request, preset, list(role_ids)), card


async def test_confirm_preset_grants_and_closes(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    view, card = confirm_view(request)
    inter = make_interaction(repo, roles=[7])
    target = MagicMock()
    target.id = 500
    target.send = AsyncMock()
    granted = GrantResult(granted=[SimpleNamespace(name="Officer")])
    with patch.object(ui, "resolve_member", AsyncMock(return_value=target)), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", AsyncMock(return_value=granted)):
        await view.confirm.callback(inter)
    req = await repo.get_request(900)
    assert req["status"] == "approved" and req["applied_preset_id"] == 5
    card.edit.assert_awaited_once()
    target.send.assert_awaited_once()
    assert "Выдано: Officer" in inter.edit_original_response.await_args.kwargs["content"]


async def test_confirm_preset_reopens_when_nothing_granted(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    view, card = confirm_view(request)
    inter = make_interaction(repo, roles=[7])
    target = MagicMock(id=500)
    failed = GrantResult(failed=["Officer (нет прав у бота)"])
    with patch.object(ui, "resolve_member", AsyncMock(return_value=target)), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", AsyncMock(return_value=failed)):
        await view.confirm.callback(inter)
    assert (await repo.get_request(900))["status"] == "pending"
    card.edit.assert_not_awaited()
    assert "осталась открытой" in inter.edit_original_response.await_args.kwargs["content"]


async def test_confirm_preset_blocked_if_player_left_saes(repo):
    await ready(repo)
    await make_request(repo)
    view, card = confirm_view(await repo.get_request(900))
    inter = make_interaction(repo, roles=[7])
    grant = AsyncMock()
    with patch.object(ui, "resolve_member", AsyncMock(return_value=MagicMock(id=500))), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=False)), \
         patch.object(ui.core, "grant_roles", grant):
        await view.confirm.callback(inter)
    grant.assert_not_awaited()
    assert (await repo.get_request(900))["status"] == "pending"


async def test_confirm_preset_race_second_reviewer_loses(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    await repo.finish_request(900, status="approved", finished_by=1)  # первый успел
    view, card = confirm_view(request)
    inter = make_interaction(repo, roles=[7])
    grant = AsyncMock()
    with patch.object(ui, "resolve_member", AsyncMock(return_value=MagicMock(id=500))), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", grant):
        await view.confirm.callback(inter)
    grant.assert_not_awaited()
    assert "уже обработали" in inter.edit_original_response.await_args.kwargs["content"]


# ─────────────────────────────── Отказ ───────────────────────────────


async def test_rejection_uses_dm_template(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    card = MagicMock(id=900)
    card.embeds = [discord.Embed(title="x")]
    card.edit = AsyncMock()
    inter = make_interaction(repo, roles=[7])
    user = MagicMock()
    user.send = AsyncMock()
    with patch.object(ui, "resolve_user", AsyncMock(return_value=user)):
        await ui.apply_rejection(inter, card, request, "Нет формы", "Свой текст ЛС")
    req = await repo.get_request(900)
    assert req["status"] == "rejected" and req["reject_reason"] == "Нет формы"
    user.send.assert_awaited_once_with("Свой текст ЛС")


async def test_rejection_after_approval_is_refused(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    await repo.finish_request(900, status="approved", finished_by=1)
    card = MagicMock(id=900)
    card.edit = AsyncMock()
    inter = make_interaction(repo, roles=[7])
    await ui.apply_rejection(inter, card, request, "x")
    card.edit.assert_not_awaited()
    assert (await repo.get_request(900))["status"] == "approved"

"""
Тесты UI запросника на Components V2: проверки на кнопке подачи, форма с
отделом, карточка (рендер из БД, DynamicItem, пагинация), выдача пресета с
атомарным захватом, отказ, «Выполнено».
"""

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot.ui.faction_requests as ui
from bot.core.faction_requests import GrantResult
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


# ─────────────────────────────── Хелперы ───────────────────────────────


def walk(view):
    """Все элементы раскладки; DynamicItem разворачиваем до вложенной кнопки/списка."""
    return [i.item if isinstance(i, discord.ui.DynamicItem) else i for i in view.walk_children()]


def texts(view) -> str:
    return "\n".join(i.content for i in walk(view) if isinstance(i, discord.ui.TextDisplay))


def by_custom_id(view, custom_id):
    for item in walk(view):
        if getattr(item, "custom_id", None) == custom_id:
            return item
    return None


def interactive_ids(view):
    return [i.custom_id for i in walk(view)
            if isinstance(i, (discord.ui.Button, discord.ui.Select)) and i.custom_id]


def fake_guild():
    g = MagicMock()
    g.id = GID
    g.name = "LSPD"
    g.emojis = []
    return g


def make_interaction(repo, *, user_id=500, roles=(), admin=False, message=None):
    inter = MagicMock()
    inter.client.faction_requests = repo
    inter.guild = fake_guild()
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
    return call.args[0] if call.args else ""


def make_card(message_id=900):
    card = MagicMock(id=message_id)
    card.edit = AsyncMock()
    return card


async def ready(repo, **extra):
    return await repo.update_settings(GID, review_channel_id=10, reviewer_role_ids=[7], **extra)


async def make_request(repo, message_id=900, user_id=500, category_id=None):
    await repo.create_request(
        message_id=message_id, guild_id=GID, channel_id=10, user_id=user_id,
        ic_nickname="John_Doe", ooc_nickname="jd", requested_roles="Officer **II**",
        forum_account="https://forum.example/u/john_doe", category_id=category_id,
        snapshot={"display_name": "John", "avatar_url": "https://cdn/a.png",
                  "joined_at": 100, "created_at": 50, "role_ids": [11, 12]},
    )


# ───────────────────────────── Кнопка подачи ─────────────────────────────


async def press_entry(inter):
    await ui.EntryButton().callback(inter)


def test_entry_view_is_v2_with_dynamic_button():
    view = ui.entry_view(fake_guild())
    assert isinstance(view, discord.ui.LayoutView) and view.is_persistent()
    assert "Запрос ролей" in texts(view)
    assert "fr:open" in interactive_ids(view)


async def test_entry_rejects_when_not_configured(repo):
    inter = make_interaction(repo)
    await press_entry(inter)
    assert "не работает" in sent_text(inter)
    inter.response.send_modal.assert_not_awaited()


INVITE = "https://discord.gg/saes"


def link_buttons(view):
    return [i for i in walk(view) if isinstance(i, discord.ui.Button) and i.url]


async def test_entry_requires_saes_membership_with_invite(repo):
    await ready(repo)
    inter = make_interaction(repo)
    inter.client.config.get_main_invite_url.return_value = INVITE
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=False)):
        await press_entry(inter)
    inter.response.send_modal.assert_not_awaited()
    kwargs = inter.response.send_message.await_args.kwargs
    view = kwargs["view"]
    assert kwargs["ephemeral"] is True
    assert "Нужно вступить в САЕС" in texts(view)
    assert [b.url for b in link_buttons(view)] == [INVITE]
    assert "fr:recheck" in interactive_ids(view)


async def test_membership_view_without_invite_still_offers_recheck():
    view = ui.membership_required_view(None)
    assert link_buttons(view) == []
    assert "fr:recheck" in interactive_ids(view)
    assert "руководства фракции" in texts(view)


async def test_recheck_still_not_member_updates_same_message(repo):
    await ready(repo)
    inter = make_interaction(repo)
    inter.client.config.get_main_invite_url.return_value = INVITE
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=False)):
        await ui.RecheckButton().callback(inter)
    inter.response.send_message.assert_not_awaited()
    view = inter.response.edit_message.await_args.kwargs["view"]
    assert "всё ещё не видим" in texts(view)


async def test_recheck_after_joining_opens_form(repo):
    await ready(repo)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await ui.RecheckButton().callback(inter)
    assert isinstance(inter.response.send_modal.await_args.args[0], ui.RequestModal)


async def test_recheck_other_blocks_edit_message(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await ui.RecheckButton().callback(inter)
    assert "уже есть заявка" in texts(inter.response.edit_message.await_args.kwargs["view"])


def test_entry_view_links_saes_when_invite_configured():
    view = ui.entry_view(fake_guild(), INVITE)
    assert f"[САЕС]({INVITE})" in texts(view)
    assert [b.url for b in link_buttons(view)] == [INVITE]
    assert link_buttons(ui.entry_view(fake_guild())) == []


async def test_entry_blocks_second_pending_request(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    assert "уже есть заявка" in sent_text(inter)


def review_channel(fetch_side_effect=None):
    channel = MagicMock(spec=discord.TextChannel)
    channel.fetch_message = AsyncMock(side_effect=fetch_side_effect)
    return channel


def http_error(cls, status):
    return cls(MagicMock(status=status, reason="x"), "x")


async def test_entry_frees_player_when_card_was_deleted(repo):
    await ready(repo, cooldown_minutes=0)
    await make_request(repo)
    inter = make_interaction(repo)
    inter.guild.get_channel.return_value = review_channel(http_error(discord.NotFound, 404))
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    inter.response.send_modal.assert_awaited_once()
    assert (await repo.get_request(900))["status"] == "deleted"


async def test_entry_frees_player_when_review_channel_is_gone(repo):
    await ready(repo, cooldown_minutes=0)
    await make_request(repo)
    inter = make_interaction(repo)
    inter.guild.get_channel.return_value = None
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    inter.response.send_modal.assert_awaited_once()
    assert (await repo.get_request(900))["status"] == "deleted"


async def test_entry_keeps_pending_when_card_cannot_be_checked(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo)
    inter.guild.get_channel.return_value = review_channel(http_error(discord.Forbidden, 403))
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    assert "уже есть заявка" in sent_text(inter)
    assert (await repo.get_request(900))["status"] == "pending"


async def test_reject_modal_refuses_blank_reason(repo):
    await ready(repo)
    await make_request(repo)
    modal = ui.RejectModal(make_card(), await repo.get_request(900))
    modal.reason._value = "   "
    inter = make_interaction(repo, roles=[7])
    await modal.on_submit(inter)
    assert "пустой" in sent_text(inter)
    assert (await repo.get_request(900))["status"] == "pending"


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


async def test_entry_modal_has_departments_and_forum_label(repo):
    await ready(repo, forum_label="Аккаунт на pd.ls-es.su")
    await repo.create_category(GID, name="Patrol", parent_id=None, emoji="🚔",
                               department_role_id=None, created_by=1)
    inter = make_interaction(repo)
    with patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)):
        await press_entry(inter)
    modal = inter.response.send_modal.await_args.args[0]
    assert isinstance(modal, ui.RequestModal)
    labels = [c.text for c in modal.children]
    assert labels == ["Никнейм персонажа (IC)", "Ваш OOC-никнейм", "Отдел",
                      "Должность и нужные роли", "Аккаунт на pd.ls-es.su"]
    values = [o.value for o in modal.department.options]
    assert values[-1] == ui.DEPARTMENT_NONE and len(values) == 2


async def test_modal_without_departments_has_four_fields(repo):
    settings = await ready(repo)
    modal = ui.RequestModal(settings, [])
    assert len(modal.children) == 4 and modal.department_id is None


async def test_modal_department_value_parsing(repo):
    settings = await ready(repo)
    modal = ui.RequestModal(settings, [{"category_id": 3, "name": "Patrol"}])
    modal.department._values = ["3"]
    assert modal.department_id == 3
    modal.department._values = [ui.DEPARTMENT_NONE]
    assert modal.department_id is None


# ───────────────────────────── Карточка ─────────────────────────────


async def test_card_renders_request_data(repo):
    await ready(repo, forum_label="Форум LSPD")
    await make_request(repo)
    view = await ui.render_card(repo, fake_guild(), await repo.get_request(900))
    body = texts(view)
    assert isinstance(view, discord.ui.LayoutView) and view.total_children_count <= 40
    assert "<@500>" in body and "John\\_Doe" in body  # ник экранирован
    assert "Officer \\*\\*II\\*\\*" in body           # markdown игрока не исполняется
    assert "https://forum.example/u/john_doe" in body  # ссылку не портим
    assert "**Форум LSPD:**" in body
    assert "<@&11> <@&12>" in body and "<t:100:f>" in body
    assert "На рассмотрении" in body
    assert any(isinstance(i, discord.ui.Thumbnail) for i in walk(view))
    ids = interactive_ids(view)
    assert ids[:4] == ["fr:act:done", "fr:act:reject", "fr:act:nick", "fr:act:settings"]
    assert ids[4] == "fr:nav:r:0"


async def test_new_card_pings_reviewers_once(repo):
    await ready(repo)
    settings = await repo.get_settings(GID)
    modal = ui.RequestModal(settings, [])
    for field, value in ((modal.ic_nickname, "John Doe"), (modal.ooc_nickname, "jd"),
                         (modal.requested_roles, "Officer"), (modal.forum_account, "https://f/u/1")):
        field._value = value
    inter = make_interaction(repo)
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = 10
    channel.send = AsyncMock(return_value=MagicMock(id=950))
    inter.guild.get_channel.return_value = channel
    with patch.object(ui.core, "make_snapshot", return_value={"role_ids": []}):
        await modal.on_submit(inter)

    kwargs = channel.send.await_args.kwargs
    assert "<@&7>" in texts(kwargs["view"])
    mentions = kwargs["allowed_mentions"]
    assert [r.id for r in mentions.roles] == [7] and not mentions.users and not mentions.everyone
    assert (await repo.get_request(950))["status"] == "pending"

    # После решения строки с пингом на карточке нет
    await repo.finish_request(950, status="rejected", finished_by=1, reject_reason="x")
    closed = await ui.render_card(repo, fake_guild(), await repo.get_request(950))
    assert "<@&7>" not in texts(closed)


async def test_ping_falls_back_to_managers(repo):
    await repo.update_settings(GID, manager_role_ids=[8])
    assert ui.reviewer_ping_ids(await repo.get_settings(GID)) == [8]
    await repo.update_settings(GID, reviewer_role_ids=[7])
    assert ui.reviewer_ping_ids(await repo.get_settings(GID)) == [7]
    assert ui.reviewer_ping_ids(None) == []


async def test_card_opens_nav_in_players_department(repo):
    await ready(repo)
    root = await repo.create_category(GID, name="Patrol", parent_id=None, emoji=None,
                                      department_role_id=None, created_by=1)
    await repo.create_preset(GID, name="Officer", role_ids=[1], created_by=1, category_id=root)
    await make_request(repo, category_id=root)
    view = await ui.render_card(repo, fake_guild(), await repo.get_request(900))
    nav = by_custom_id(view, f"fr:nav:{root}:0")
    assert nav is not None and "Patrol" in nav.placeholder
    assert [o.value for o in nav.options][0] == "back"
    assert "**Отдел:** Patrol" in texts(view)


async def test_card_paginates_presets(repo):
    await ready(repo)
    await make_request(repo)
    for i in range(30):
        await repo.create_preset(GID, name=f"P{i:02}", role_ids=[1], created_by=1)
    view = await ui.render_card(repo, fake_guild(), await repo.get_request(900), None, 1)
    nav = by_custom_id(view, "fr:nav:r:1")
    assert len(nav.options) == 5  # 30 - 25 на первой странице
    prev_btn = by_custom_id(view, "fr:page:r:1:p")
    next_btn = by_custom_id(view, "fr:page:r:1:n")
    assert not prev_btn.disabled and next_btn.disabled


async def test_closed_card_has_no_actions_and_shows_outcome(repo):
    await ready(repo)
    await make_request(repo)
    pid = await repo.create_preset(GID, name="Officer", role_ids=[1], created_by=1)
    await repo.finish_request(900, status="approved", finished_by=7, applied_preset_id=pid,
                              outcome_note="Не выдано: High")
    view = await ui.render_card(repo, fake_guild(), await repo.get_request(900))
    body = texts(view)
    assert "Выдан пресет «Officer»" in body and "<@7>" in body and "Не выдано: High" in body
    assert interactive_ids(view) == []


async def test_rejected_card_shows_reason(repo):
    await ready(repo)
    await make_request(repo)
    await repo.finish_request(900, status="rejected", finished_by=7, reject_reason="Нет формы")
    body = texts(await ui.render_card(repo, fake_guild(), await repo.get_request(900)))
    assert "Отклонено" in body and "Нет формы" in body


async def test_dynamic_item_roundtrip_from_custom_id():
    match = re.fullmatch(ui.PresetNavSelect.__discord_ui_compiled_template__, "fr:nav:12:3")
    item = await ui.PresetNavSelect.from_custom_id(None, None, match)
    assert item.category_id == 12 and item.page == 3
    match = re.fullmatch(ui.PresetPageButton.__discord_ui_compiled_template__, "fr:page:r:0:n")
    btn = await ui.PresetPageButton.from_custom_id(None, None, match)
    assert btn.category_id is None and btn.direction == "n"
    assert re.fullmatch(ui.EntryButton.__discord_ui_compiled_template__, "fr:open")
    assert re.fullmatch(ui.RecheckButton.__discord_ui_compiled_template__, "fr:recheck")


async def test_done_denied_for_non_reviewer(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo, roles=[99], message=make_card())
    await ui.ReviewActionButton("done").callback(inter)
    assert "нет прав" in sent_text(inter)
    assert (await repo.get_request(900))["status"] == "pending"


async def test_done_closes_card_and_rerenders(repo):
    await ready(repo)
    await make_request(repo)
    card = make_card()
    inter = make_interaction(repo, roles=[7], message=card)
    with patch.object(ui, "resolve_user", AsyncMock(return_value=None)):
        await ui.ReviewActionButton("done").callback(inter)
    req = await repo.get_request(900)
    assert req["status"] == "approved" and req["finished_by"] == 500
    new_view = card.edit.await_args.kwargs["view"]
    assert "Выполнено" in texts(new_view) and interactive_ids(new_view) == []
    mentions = card.edit.await_args.kwargs["allowed_mentions"]
    assert not (mentions.everyone or mentions.users or mentions.roles)


async def test_processed_request_is_not_touched_again(repo):
    await ready(repo)
    await make_request(repo)
    await repo.finish_request(900, status="rejected", finished_by=1, reject_reason="x")
    inter = make_interaction(repo, roles=[7], message=make_card())
    await ui.ReviewActionButton("done").callback(inter)
    assert "уже обработана" in sent_text(inter)


async def test_reject_button_opens_v2_reason_picker(repo):
    await ready(repo)
    await make_request(repo)
    inter = make_interaction(repo, roles=[7], message=make_card())
    await ui.ReviewActionButton("reject").callback(inter)
    view = inter.response.send_message.await_args.kwargs["view"]
    assert isinstance(view, ui.RejectReasonView)
    values = [o.value for o in view.select.options]
    assert values[-1] == "custom" and len(values) == 5  # 4 стандартные + свой текст


# ───────────────────────────── Выдача пресета ─────────────────────────────


def confirm_view(request, role_ids=(1, 2)):
    card = make_card()
    preset = {"preset_id": 5, "name": "Officer"}
    return ui.ConfirmPresetView(card, request, preset, list(role_ids)), card


async def test_confirm_view_lists_roles():
    view, _ = confirm_view({"user_id": 500, "message_id": 900}, (3, 4))
    body = texts(view)
    assert "«Officer»" in body and "<@&3>" in body and "<@&4>" in body


async def test_confirm_preset_grants_and_closes(repo):
    await ready(repo)
    await make_request(repo)
    pid = await repo.create_preset(GID, name="Officer", role_ids=[1], created_by=1)
    request = await repo.get_request(900)
    card = make_card()
    view = ui.ConfirmPresetView(card, request, {"preset_id": pid, "name": "Officer"}, [1])
    inter = make_interaction(repo, roles=[7])
    target = MagicMock(id=500)
    target.send = AsyncMock()
    officer = SimpleNamespace(name="Officer", mention="<@&1>")
    granted = GrantResult(granted=[officer])
    with patch.object(ui, "resolve_member", AsyncMock(return_value=target)), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", AsyncMock(return_value=granted)):
        await view.confirm(inter)
    req = await repo.get_request(900)
    assert req["status"] == "approved" and req["applied_preset_id"] == pid
    assert "Выдан пресет «Officer»" in texts(card.edit.await_args.kwargs["view"])
    target.send.assert_awaited_once()
    result_view = inter.edit_original_response.await_args.kwargs["view"]
    assert "<@&1>" in texts(result_view)


async def test_confirm_preset_partial_failure_noted_on_card(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    view, card = confirm_view(request)
    inter = make_interaction(repo, roles=[7])
    target = MagicMock(id=500)
    target.send = AsyncMock()
    result = GrantResult(granted=[SimpleNamespace(name="A", mention="<@&1>")], failed=["High (нет прав у бота)"])
    with patch.object(ui, "resolve_member", AsyncMock(return_value=target)), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", AsyncMock(return_value=result)):
        await view.confirm(inter)
    assert "High" in (await repo.get_request(900))["outcome_note"]


async def test_confirm_preset_reopens_when_nothing_granted(repo):
    await ready(repo)
    await make_request(repo)
    view, card = confirm_view(await repo.get_request(900))
    inter = make_interaction(repo, roles=[7])
    failed = GrantResult(failed=["Officer (нет прав у бота)"])
    with patch.object(ui, "resolve_member", AsyncMock(return_value=MagicMock(id=500))), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=True)), \
         patch.object(ui.core, "grant_roles", AsyncMock(return_value=failed)):
        await view.confirm(inter)
    assert (await repo.get_request(900))["status"] == "pending"
    card.edit.assert_not_awaited()
    assert "осталась открытой" in texts(inter.edit_original_response.await_args.kwargs["view"])


async def test_confirm_preset_blocked_if_player_left_saes(repo):
    await ready(repo)
    await make_request(repo)
    view, card = confirm_view(await repo.get_request(900))
    inter = make_interaction(repo, roles=[7])
    grant = AsyncMock()
    with patch.object(ui, "resolve_member", AsyncMock(return_value=MagicMock(id=500))), \
         patch.object(ui, "is_member_of_main", AsyncMock(return_value=False)), \
         patch.object(ui.core, "grant_roles", grant):
        await view.confirm(inter)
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
        await view.confirm(inter)
    grant.assert_not_awaited()
    assert "уже обработали" in texts(inter.edit_original_response.await_args.kwargs["view"])


# ─────────────────────────────── Отказ и ник ───────────────────────────────


async def test_rejection_uses_dm_template(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    card = make_card()
    inter = make_interaction(repo, roles=[7])
    user = MagicMock()
    user.send = AsyncMock()
    with patch.object(ui, "resolve_user", AsyncMock(return_value=user)):
        await ui.apply_rejection(inter, card, request, "Нет формы", "Свой текст ЛС")
    req = await repo.get_request(900)
    assert req["status"] == "rejected" and req["reject_reason"] == "Нет формы"
    user.send.assert_awaited_once_with("Свой текст ЛС")
    assert "Нет формы" in texts(card.edit.await_args.kwargs["view"])
    inter.response.defer.assert_awaited_once()
    assert "Заявка отклонена" in texts(inter.edit_original_response.await_args.kwargs["view"])


async def test_rejection_after_approval_is_refused(repo):
    await ready(repo)
    await make_request(repo)
    request = await repo.get_request(900)
    await repo.finish_request(900, status="approved", finished_by=1)
    card = make_card()
    inter = make_interaction(repo, roles=[7])
    await ui.apply_rejection(inter, card, request, "x")
    card.edit.assert_not_awaited()
    assert (await repo.get_request(900))["status"] == "approved"
    assert "уже обработали" in texts(inter.response.edit_message.await_args.kwargs["view"])


async def test_nickname_change_saved_and_shown_on_card(repo):
    await ready(repo)
    await make_request(repo)
    card = make_card()
    target = MagicMock()
    target.display_name = "old"
    target.edit = AsyncMock()
    view = ui.ConfirmNicknameView(card, target, "John Doe (jd)")
    inter = make_interaction(repo, roles=[7])
    await view.confirm(inter)
    target.edit.assert_awaited_once()
    assert (await repo.get_request(900))["applied_nickname"] == "John Doe (jd)"
    assert "Ник изменён на `John Doe (jd)`" in texts(card.edit.await_args.kwargs["view"])

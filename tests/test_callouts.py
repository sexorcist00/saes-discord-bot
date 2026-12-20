"""
Тесты каллаутов: чистая логика, хранилище на настоящей SQLite, Telegram-часть
с поддельным клиентом Bot API, форма запроса и выдача кода в Discord.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import discord
import pytest

import bot.ui.callouts as ui
from bot.core import callouts as core
from bot.database.callouts import CODE_KIND_GUILD, CODE_KIND_TG, CalloutsRepository
from bot.database.models import initialize_database
from bot.database.operations import DatabaseOperations
from bot.services.telegram import CalloutTelegram, TelegramError

LSPD = 111
COURT = 222
G1 = 1001


@pytest.fixture
async def repo(tmp_path):
    path = str(tmp_path / "bot.db")
    await initialize_database(path)
    ops = DatabaseOperations(path)
    await ops.connect()
    yield CalloutsRepository(ops)
    await ops.close()


async def add_code(repo, code, kind=CODE_KIND_TG, faction=COURT, name="Суд", ttl=600):
    await repo.create_code(code=code, kind=kind, faction_role_id=faction, faction_name=name,
                           created_by=1, ttl_seconds=ttl)


# ═══════════════════════════════ Логика ═══════════════════════════════


def test_generated_code_normalizes_to_itself():
    for _ in range(50):
        code = core.generate_code()
        assert len(code) == 9 and code[4] == "-"
        assert core.normalize_code(code) == code


def test_normalize_code_is_lenient_about_case_and_separators():
    assert core.normalize_code(" abcd efgh ") == "ABCD-EFGH"
    assert core.normalize_code("abcd-efgh") == "ABCD-EFGH"
    assert core.normalize_code("ABCDEFG") is None          # короче
    assert core.normalize_code("ABCD-EFG0") is None        # 0 нет в алфавите
    assert core.normalize_code(None) is None


def test_leader_factions():
    factions = [core.FactionRole(LSPD, "LSPD"), core.FactionRole(COURT, "Суд")]
    leader = 900
    # Лидер LSPD получает только LSPD
    assert core.leader_factions([leader, LSPD], is_admin=False, leader_role_ids=[leader],
                                faction_roles=factions) == [factions[0]]
    # Роль фракции без роли лидера — ничего
    assert core.leader_factions([LSPD], is_admin=False, leader_role_ids=[leader],
                                faction_roles=factions) == []
    # Администратор — любая фракция
    assert core.leader_factions([], is_admin=True, leader_role_ids=[leader],
                                faction_roles=factions) == factions


def test_format_callout_escapes_and_keeps_discord_name_in_code():
    text = core.format_callout(
        discord_username="john_doe", display_name="John <b>", guild_name="LSPD",
        target_name="Суд", requester="Det. Smith & Co", need="ордер",
        description="строка 1\nстрока 2", contact="t.me/john",
    )
    assert text.startswith("<b>Запрос в Суд</b>")
    assert "<code>john_doe</code> (John &lt;b&gt;) — Discord, сервер «LSPD»" in text
    assert "Det. Smith &amp; Co" in text
    assert "строка 1\nстрока 2" in text and "t.me/john" in text


def test_format_callout_skips_display_name_equal_to_username():
    text = core.format_callout(
        discord_username="john", display_name="john", guild_name="G", target_name="T",
        requester="r", need="n", description="d", contact="c",
    )
    assert "<code>john</code> — Discord" in text


@pytest.mark.parametrize("text,expected", [
    ("/link ABCD-EFGH", ("link", "ABCD-EFGH")),
    ("/link@CalloutBot abcd efgh", ("link", "abcd efgh")),
    ("/STATUS", ("status", "")),
    ("/link@OtherBot ABCD-EFGH", None),
    ("просто текст", None),
    ("", None),
])
def test_parse_tg_command(text, expected):
    cmd = core.parse_tg_command(text, "calloutbot")
    assert (None if cmd is None else (cmd.name, cmd.args)) == expected


# ═══════════════════════════════ Хранилище ═══════════════════════════════


async def test_code_is_single_use_and_kind_bound(repo):
    await add_code(repo, "AAAA-BBBB", kind=CODE_KIND_GUILD)
    assert await repo.consume_code("AAAA-BBBB", CODE_KIND_TG) is None  # чужой вид
    found = await repo.consume_code("AAAA-BBBB", CODE_KIND_GUILD)
    assert found.faction_role_id == COURT and found.faction_name == "Суд"
    assert await repo.consume_code("AAAA-BBBB", CODE_KIND_GUILD) is None  # второй раз


async def test_expired_code_rejected(repo):
    await add_code(repo, "AAAA-BBBB", ttl=-1)
    assert await repo.consume_code("AAAA-BBBB", CODE_KIND_TG) is None


async def test_new_code_voids_previous_of_same_faction_and_kind(repo):
    await add_code(repo, "AAAA-BBBB")
    await add_code(repo, "CCCC-DDDD")
    await add_code(repo, "EEEE-FFFF", faction=LSPD, name="LSPD")
    assert await repo.consume_code("AAAA-BBBB", CODE_KIND_TG) is None
    assert await repo.consume_code("CCCC-DDDD", CODE_KIND_TG) is not None
    assert await repo.consume_code("EEEE-FFFF", CODE_KIND_TG) is not None  # другая фракция не тронута


async def test_verify_guild_and_reverify_keeps_channels(repo):
    await repo.verify_guild(G1, LSPD, "LSPD", verified_by=5)
    await repo.update_guild_channels(G1, requests_channel_id=10, entry_message_id=20)
    rec = await repo.verify_guild(G1, COURT, "Суд", verified_by=6)
    assert rec.faction_role_id == COURT and rec.faction_name == "Суд" and rec.verified_by == 6
    assert rec.requests_channel_id == 10 and rec.entry_message_id == 20
    with pytest.raises(ValueError):
        await repo.update_guild_channels(G1, faction_role_id=1)


async def test_targets_are_factions_with_chats_no_discord_needed(repo):
    assert await repo.list_targets() == []
    await repo.link_chat(-100, COURT, "Суд", "Суд: дежурные", 7)
    await repo.link_chat(-101, COURT, "Суд", "Суд: судьи", 7)
    await repo.link_chat(-200, 333, "Прокуратура", "LSDAO", 7)
    targets = await repo.list_targets()
    assert [(t["faction_name"], t["chats"]) for t in targets] == [("Прокуратура", 1), ("Суд", 2)]
    chats = await repo.list_chats_of([COURT, 333])
    assert {c["chat_id"] for c in chats} == {-100, -101, -200}
    assert await repo.list_chats_of([]) == []


async def test_schema_upgrade_adds_faction_name_to_old_chats_table(tmp_path):
    import aiosqlite
    from bot.database.callouts import create_schema
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE callout_chats (chat_id INTEGER PRIMARY KEY, "
                         "faction_role_id INTEGER NOT NULL, title TEXT, linked_by_tg INTEGER, "
                         "linked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
        await create_schema(db)
        async with db.execute("PRAGMA table_info(callout_chats)") as cur:
            assert "faction_name" in {row[1] for row in await cur.fetchall()}


async def test_chat_relink_migrate_unlink(repo):
    await repo.link_chat(-100, COURT, "Суд", "A", 7)
    await repo.link_chat(-100, LSPD, "LSPD", "A", 8)  # перепривязка к другой фракции
    assert (await repo.get_chat(-100))["faction_name"] == "LSPD"
    assert [c["chat_id"] for c in await repo.list_chats(LSPD)] == [-100]
    assert await repo.list_chats(COURT) == []
    await repo.migrate_chat(-100, -1009)
    assert (await repo.get_chat(-1009))["faction_role_id"] == LSPD
    assert await repo.unlink_chat(-1009) is True
    assert await repo.unlink_chat(-1009) is False


async def test_cooldown_counts_only_delivered_requests(repo):
    assert await repo.last_request_age_seconds(5) is None
    rid = await repo.record_request(guild_id=G1, user_id=5, target_role_id=COURT, target_name="Суд",
                                    requester="r", need="n", description="d", contact="c")
    assert await repo.last_request_age_seconds(5) is None
    await repo.set_delivered(rid, 2)
    age = await repo.last_request_age_seconds(5)
    assert age is not None and 0 <= age < 60


# ═══════════════════════════════ Telegram ═══════════════════════════════


class FakeTgClient:
    def __init__(self):
        self.calls = []
        self.handlers = {}

    async def call(self, method, **params):
        self.calls.append((method, params))
        handler = self.handlers.get(method)
        if handler:
            return handler(**params)
        return {}

    async def close(self):
        pass

    def sent(self):
        return [(p["chat_id"], p["text"]) for m, p in self.calls if m == "sendMessage"]


def group_msg(text, chat_id=-100, user_id=42, title="Суд"):
    return {"message": {"message_id": 1, "text": text, "from": {"id": user_id},
                        "chat": {"id": chat_id, "type": "supergroup", "title": title}}}


@pytest.fixture
def tg(repo):
    t = CalloutTelegram(FakeTgClient(), repo)
    t.username = "CalloutBot"
    return t


async def test_tg_link_with_code(tg, repo):
    await add_code(repo, "AAAA-BBBB")
    await tg.handle_update(group_msg("/link@CalloutBot aaaa bbbb"))
    chat = await repo.get_chat(-100)
    assert chat["faction_role_id"] == COURT and chat["title"] == "Суд" and chat["linked_by_tg"] == 42
    assert "привязана к фракции Суд" in tg.client.sent()[-1][1]
    # Код одноразовый
    await tg.handle_update(group_msg("/link AAAA-BBBB", chat_id=-200))
    assert await repo.get_chat(-200) is None
    assert "не подошёл" in tg.client.sent()[-1][1]


async def test_tg_link_without_code_explains(tg, repo):
    await tg.handle_update(group_msg("/link"))
    assert "/link@CalloutBot ABCD-EFGH" in tg.client.sent()[-1][1]


async def test_tg_ignores_commands_for_other_bots_and_private_link(tg, repo):
    await add_code(repo, "AAAA-BBBB")
    await tg.handle_update(group_msg("/link@OtherBot AAAA-BBBB"))
    assert tg.client.sent() == []
    private = {"message": {"message_id": 1, "text": "/link AAAA-BBBB", "from": {"id": 1},
                           "chat": {"id": 1, "type": "private"}}}
    await tg.handle_update(private)
    assert await repo.get_chat(1) is None
    assert "Добавьте @CalloutBot в беседу" in tg.client.sent()[-1][1]


async def test_tg_unlink_requires_chat_admin(tg, repo):
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    tg.client.handlers["getChatMember"] = lambda **p: {"status": "member"}
    await tg.handle_update(group_msg("/unlink"))
    assert await repo.get_chat(-100) is not None
    tg.client.handlers["getChatMember"] = lambda **p: {"status": "administrator"}
    await tg.handle_update(group_msg("/unlink"))
    assert await repo.get_chat(-100) is None


async def test_tg_status_and_service_updates(tg, repo):
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    await tg.handle_update(group_msg("/status"))
    assert "привязана к фракции Суд" in tg.client.sent()[-1][1]
    # Переименование и переход в супергруппу
    await tg.handle_update({"message": {"message_id": 2, "new_chat_title": "Суд 2",
                                        "chat": {"id": -100, "type": "group"}}})
    assert (await repo.get_chat(-100))["title"] == "Суд 2"
    await tg.handle_update({"message": {"message_id": 3, "migrate_to_chat_id": -1009,
                                        "chat": {"id": -100, "type": "group"}}})
    assert await repo.get_chat(-1009) is not None
    # Бота удалили из беседы — привязка снята
    await tg.handle_update({"my_chat_member": {"chat": {"id": -1009},
                                               "new_chat_member": {"status": "kicked"}}})
    assert await repo.get_chat(-1009) is None


async def test_send_callout_handles_kicked_and_migrated_chats(tg, repo):
    await repo.link_chat(-1, COURT, "Суд", "ok", 1)
    await repo.link_chat(-2, COURT, "Суд", "kicked", 1)
    await repo.link_chat(-3, COURT, "Суд", "migrated", 1)
    await repo.link_chat(-4, LSPD, "LSPD", "другая фракция", 1)

    def send(chat_id, **p):
        if chat_id == -2:
            raise TelegramError(403, "Forbidden: bot was kicked from the supergroup chat")
        if chat_id == -3:
            raise TelegramError(400, "Bad Request: group chat was upgraded", {"migrate_to_chat_id": -33})
        return {}

    tg.client.handlers["sendMessage"] = send
    delivered = await tg.send_callout(COURT, "<b>текст</b>")
    assert delivered == 2
    sent_to = [chat for chat, _ in tg.client.sent()]
    assert -4 not in sent_to and -33 in sent_to
    assert all(p.get("parse_mode") == "HTML" for m, p in tg.client.calls if m == "sendMessage")
    assert await repo.get_chat(-2) is None             # кикнули — отвязана
    assert (await repo.get_chat(-33))["title"] == "migrated"


def topic_msg(text, thread_id=77, topic="Запросы", chat_id=-100, user_id=42):
    """Сообщение в теме беседы-форума."""
    return {"message": {"message_id": 5, "text": text, "from": {"id": user_id},
                        "message_thread_id": thread_id, "is_topic_message": True,
                        "reply_to_message": {"message_id": thread_id, "forum_topic_created": {"name": topic}},
                        "chat": {"id": chat_id, "type": "supergroup", "title": "Суд", "is_forum": True}}}


def general_msg(text, chat_id=-100, user_id=42):
    msg = group_msg(text, chat_id=chat_id, user_id=user_id)
    msg["message"]["chat"]["is_forum"] = True
    return msg


async def test_tg_here_routes_requests_to_topic(tg, repo):
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    tg.client.handlers["getChatMember"] = lambda **p: {"status": "member"}
    await tg.handle_update(topic_msg("/here"))
    assert (await repo.get_chat(-100))["thread_id"] is None          # не админ — отказ
    assert "только администраторы" in tg.client.sent()[-1][1]

    tg.client.handlers["getChatMember"] = lambda **p: {"status": "administrator"}
    await tg.handle_update(topic_msg("/here@CalloutBot"))
    chat = await repo.get_chat(-100)
    assert chat["thread_id"] == 77 and chat["thread_title"] == "Запросы"
    reply = [p for m, p in tg.client.calls if m == "sendMessage"][-1]
    assert reply["message_thread_id"] == 77 and "в эту тему" in reply["text"]

    await tg.handle_update(general_msg("/status"))
    assert "в тему «Запросы»" in tg.client.sent()[-1][1]

    await tg.send_callout(COURT, "<b>запрос</b>")
    sent = [p for m, p in tg.client.calls if m == "sendMessage"][-1]
    assert sent["chat_id"] == -100 and sent["message_thread_id"] == 77

    await tg.handle_update(general_msg("/here"))                       # из General — обратно в общий чат
    assert (await repo.get_chat(-100))["thread_id"] is None
    assert "общий чат" in tg.client.sent()[-1][1]


async def test_tg_link_inside_topic_remembers_it(tg, repo):
    await add_code(repo, "AAAA-BBBB")
    await tg.handle_update(topic_msg("/link AAAA-BBBB", thread_id=9, topic="Каллауты"))
    chat = await repo.get_chat(-100)
    assert chat["faction_role_id"] == COURT and chat["thread_id"] == 9 and chat["thread_title"] == "Каллауты"
    assert "в эту тему" in tg.client.sent()[-1][1]


async def test_tg_link_in_forum_general_hints_about_here(tg, repo):
    await add_code(repo, "AAAA-BBBB")
    await tg.handle_update(general_msg("/link AAAA-BBBB"))
    assert (await repo.get_chat(-100))["thread_id"] is None
    assert "/here@CalloutBot" in tg.client.sent()[-1][1]


async def test_tg_here_needs_link_and_forum(tg, repo):
    await tg.handle_update(topic_msg("/here"))
    assert "сначала /link" in tg.client.sent()[-1][1]
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    await tg.handle_update(group_msg("/here"))
    assert "нет тем" in tg.client.sent()[-1][1]


async def test_deleted_topic_falls_back_to_general(tg, repo):
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    await repo.set_chat_thread(-100, 77, "Запросы")

    def send(chat_id, message_thread_id=None, **p):
        if message_thread_id:
            raise TelegramError(400, "Bad Request: message thread not found")
        return {}

    tg.client.handlers["sendMessage"] = send
    assert await tg.send_callout(COURT, "<b>запрос</b>") == 1
    calls = [p for m, p in tg.client.calls if m == "sendMessage"]
    assert calls[0]["message_thread_id"] == 77 and calls[1].get("message_thread_id") is None
    assert (await repo.get_chat(-100))["thread_id"] is None


async def test_closed_topic_keeps_setting_but_delivers(tg, repo):
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    await repo.set_chat_thread(-100, 77, "Запросы")

    def send(chat_id, message_thread_id=None, **p):
        if message_thread_id:
            raise TelegramError(400, "Bad Request: TOPIC_CLOSED")
        return {}

    tg.client.handlers["sendMessage"] = send
    assert await tg.send_callout(COURT, "<b>запрос</b>") == 1
    assert (await repo.get_chat(-100))["thread_id"] == 77


# ═══════════════════════════════ Discord ═══════════════════════════════


LSSD = 333
MEMBER_ROLE = 777  # роль сотрудника на сервере фракции
NAMES = {LSPD: "LSPD", LSSD: "LSSD", COURT: "Суд"}


def make_client(repo, tg=None, *, main_id=1, leader_ids=(900,), source_ids=(LSPD, LSSD),
                target_ids=(COURT,)):
    config = SimpleNamespace(
        get_main_server_id=lambda: main_id,
        get_callout_leader_role_ids=lambda: list(leader_ids),
        get_callout_source_role_ids=lambda: list(source_ids),
        get_callout_target_role_ids=lambda: list(target_ids),
        get_callout_cooldown_minutes=lambda: 3,
        get_callout_code_ttl_minutes=lambda: 30,
    )
    return SimpleNamespace(callouts=repo, callout_tg=tg, config=config, faction_requests=None)


def make_interaction(client, *, guild_id=G1, user_roles=(MEMBER_ROLE,), admin=False):
    roles = [SimpleNamespace(id=r) for r in user_roles]
    user = SimpleNamespace(id=5, name="john_doe", display_name="John", roles=roles,
                           guild_permissions=SimpleNamespace(administrator=admin, manage_guild=False))
    guild = MagicMock()
    guild.id = guild_id
    guild.name = "LSPD Discord"
    guild.owner_id = 0
    user.guild = guild
    interaction = MagicMock()
    interaction.client = client
    interaction.guild = guild
    interaction.user = user
    state = {"done": False}
    interaction.response.is_done.side_effect = lambda: state["done"]
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.defer = AsyncMock(side_effect=lambda **kw: state.update(done=True))
    interaction.followup.send = AsyncMock()
    return interaction


def all_text(view):
    return "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))


async def test_code_command_issues_code_for_leaders_faction(repo):
    client = make_client(repo)
    inter = make_interaction(client, guild_id=1, user_roles=(900, LSPD))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_code_command(inter)
    view = inter.response.send_message.call_args.kwargs["view"]
    text = all_text(view)
    assert "Код верификации — LSPD" in text
    code = core.normalize_code(text.split("`")[1])
    found = await repo.consume_code(code, CODE_KIND_GUILD)
    assert found.faction_role_id == LSPD


async def test_code_command_refuses_non_leader_and_other_servers(repo):
    client = make_client(repo)
    inter = make_interaction(client, guild_id=1, user_roles=(LSPD,))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name="X")
    await ui.run_code_command(inter)
    assert "лидерам" in inter.response.send_message.call_args.kwargs["content"]
    inter = make_interaction(client, guild_id=G1, user_roles=(900, LSPD))
    await ui.run_code_command(inter)
    assert "главном сервере" in inter.response.send_message.call_args.kwargs["content"]
    # Лидер суда (получатель) не получает код верификации сервера
    inter = make_interaction(client, guild_id=1, user_roles=(900, COURT))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_code_command(inter)
    assert "лидерам фракций с Discord" in inter.response.send_message.call_args.kwargs["content"]


async def test_link_command_for_target_leader(repo, tg):
    client = make_client(repo, tg)
    inter = make_interaction(client, guild_id=1, user_roles=(900, COURT))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_link_command(inter)
    text = all_text(inter.response.send_message.call_args.kwargs["view"])
    assert "Привязка беседы Telegram — Суд" in text and "/link@CalloutBot " in text
    code = core.normalize_code(text.split("/link@CalloutBot ")[1].split()[0])
    # Код срабатывает в Telegram и привязывает беседу к суду с его именем
    await tg.handle_update(group_msg(f"/link@CalloutBot {code}", chat_id=-500, title="Судьи"))
    chat = await repo.get_chat(-500)
    assert chat["faction_role_id"] == COURT and chat["faction_name"] == "Суд"
    # Лидер LSPD (отправитель) код привязки не получает
    inter = make_interaction(client, guild_id=1, user_roles=(900, LSPD))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_link_command(inter)
    assert "принимающих запросы" in inter.response.send_message.call_args.kwargs["content"]


async def test_admin_picks_faction_and_chats_unlink(repo, tg):
    client = make_client(repo, tg, target_ids=(COURT, LSSD))
    inter = make_interaction(client, guild_id=1, admin=True)
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_link_command(inter)
    view = inter.response.send_message.call_args.kwargs["view"]
    pick = next(i for i in view.walk_children() if isinstance(i, ui.FactionPick))
    assert sorted(o.label for o in pick.options) == ["LSSD", "Суд"]

    await repo.link_chat(-1, COURT, "Суд", "Судьи", 1)
    await repo.link_chat(-2, LSPD, "LSPD", "Чужая", 1)
    inter = make_interaction(client, guild_id=1, user_roles=(900, COURT))
    inter.guild.get_role = lambda rid: SimpleNamespace(id=rid, name=NAMES[rid])
    await ui.run_chats_command(inter)
    view = inter.response.send_message.call_args.kwargs["view"]
    assert "Судьи — Суд" in all_text(view) and "Чужая" not in all_text(view)
    select = next(i for i in view.walk_children() if isinstance(i, ui.ChatUnlinkSelect))
    select._values = ["-1"]
    inter.response.edit_message = AsyncMock()
    await select.callback(inter)
    assert await repo.get_chat(-1) is None and await repo.get_chat(-2) is not None


async def test_verify_modal_binds_guild(repo):
    client = make_client(repo)
    await add_code(repo, "AAAA-BBBB", kind=CODE_KIND_GUILD, faction=COURT, name="Суд")
    modal = ui.VerifyModal()
    modal.code._value = "aaaa bbbb"
    inter = make_interaction(client)
    await modal.on_submit(inter)
    rec = await repo.get_guild(G1)
    assert rec.faction_role_id == COURT and rec.verified_by == 5
    assert "привязан к фракции Суд" in all_text(inter.response.send_message.call_args.kwargs["view"])


async def test_entry_button_checks(repo):
    tg = SimpleNamespace(send_callout=AsyncMock(return_value=1))
    client = make_client(repo, tg)
    inter = make_interaction(client)
    await ui.EntryButton().callback(inter)
    assert "не верифицирован" in inter.response.send_message.call_args.kwargs["content"]

    await repo.verify_guild(G1, LSPD, "LSPD", 5)
    await repo.set_sender_roles(G1, [MEMBER_ROLE])
    inter = make_interaction(client)
    await ui.EntryButton().callback(inter)
    assert "ни одна фракция" in inter.response.send_message.call_args.kwargs["content"]

    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    inter = make_interaction(client)
    await ui.EntryButton().callback(inter)
    modal = inter.response.send_modal.call_args.args[0]
    assert isinstance(modal, ui.CalloutModal)
    assert [o.label for o in modal.target.options] == ["Суд"]


def fill_modal(modal, target):
    modal.requester._value = "Det. John Smith, LSPD"
    modal.target._values = [str(target)]
    modal.need._value = "ордер на обыск"
    modal.description._value = "Подозреваемый скрывается"
    modal.contact._value = "t.me/john"


async def test_callout_modal_sends_and_starts_cooldown(repo):
    await repo.verify_guild(G1, LSPD, "LSPD", 5)
    await repo.set_sender_roles(G1, [MEMBER_ROLE])
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    tg = SimpleNamespace(send_callout=AsyncMock(return_value=1))
    client = make_client(repo, tg)

    modal = ui.CalloutModal(await repo.list_targets())
    fill_modal(modal, COURT)
    inter = make_interaction(client)
    await modal.on_submit(inter)

    faction_id, text = tg.send_callout.call_args.args
    assert faction_id == COURT
    assert "<b>Запрос в Суд</b>" in text and "<code>john_doe</code> (John)" in text
    assert "ордер на обыск" in text and "t.me/john" in text
    assert "Запрос отправлен" in all_text(inter.followup.send.call_args.kwargs["view"])

    # Повторный запрос сразу — кулдаун
    inter = make_interaction(client)
    await ui.EntryButton().callback(inter)
    assert "Подождите" in inter.response.send_message.call_args.kwargs["content"]


async def test_callout_modal_reports_failed_delivery_without_cooldown(repo):
    await repo.verify_guild(G1, LSPD, "LSPD", 5)
    await repo.set_sender_roles(G1, [MEMBER_ROLE])
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)
    tg = SimpleNamespace(send_callout=AsyncMock(return_value=0))
    client = make_client(repo, tg)
    modal = ui.CalloutModal(await repo.list_targets())
    fill_modal(modal, COURT)
    inter = make_interaction(client)
    await modal.on_submit(inter)
    assert "Не удалось доставить" in all_text(inter.followup.send.call_args.kwargs["view"])
    assert await repo.last_request_age_seconds(5) is None


async def test_can_manage(repo):
    client = make_client(repo)
    inter = make_interaction(client)
    assert not await ui.can_manage(client, inter.user)
    inter.user.guild_permissions.manage_guild = True
    assert await ui.can_manage(client, inter.user)


async def test_setup_channels_creates_once_with_open_permissions(repo):
    client = make_client(repo)
    rec = await repo.verify_guild(G1, LSPD, "LSPD", 5)

    category = MagicMock(spec=discord.CategoryChannel, id=10)
    category.name = ui.CATEGORY_NAME
    requests = MagicMock(spec=discord.TextChannel, id=11, mention="#запросы")
    lounge = MagicMock(spec=discord.TextChannel, id=12, mention="#курилка")
    message = MagicMock(id=13)
    message.edit = AsyncMock()
    requests.send = AsyncMock(return_value=message)
    requests.fetch_message = AsyncMock(return_value=message)

    guild = MagicMock()
    guild.id = G1
    guild.create_category = AsyncMock(return_value=category)
    guild.create_text_channel = AsyncMock(side_effect=[requests, lounge])
    guild.get_channel = lambda cid: {10: category, 11: requests, 12: lounge}.get(cid)

    ok, text = await ui.setup_channels(client, guild, rec)
    assert ok and "#запросы" in text and "#курилка" in text
    everyone = guild.default_role
    req_ow = guild.create_text_channel.call_args_list[0].kwargs["overwrites"][everyone]
    lounge_ow = guild.create_text_channel.call_args_list[1].kwargs["overwrites"][everyone]
    cat_ow = guild.create_category.call_args.kwargs["overwrites"][everyone]
    assert cat_ow.view_channel is True
    assert req_ow.view_channel is True and req_ow.send_messages is False
    assert lounge_ow.view_channel is True and lounge_ow.send_messages is True
    requests.send.assert_awaited_once()

    # Повторный запуск: ничего не создаёт, обновляет кнопку на месте
    rec = await repo.get_guild(G1)
    assert (rec.category_id, rec.requests_channel_id, rec.lounge_channel_id, rec.entry_message_id) == (10, 11, 12, 13)
    ok, _ = await ui.setup_channels(client, guild, rec)
    assert ok
    guild.create_category.assert_awaited_once()
    assert guild.create_text_channel.await_count == 2
    message.edit.assert_awaited_once()
    requests.send.assert_awaited_once()


async def test_setup_channels_reports_missing_permissions(repo):
    client = make_client(repo)
    rec = await repo.verify_guild(G1, LSPD, "LSPD", 5)
    guild = MagicMock()
    guild.id = G1
    guild.get_channel = lambda cid: None
    guild.create_category = AsyncMock(side_effect=discord.Forbidden(MagicMock(status=403), "no"))
    ok, text = await ui.setup_channels(client, guild, rec)
    assert not ok and "Управление каналами" in text


async def test_only_faction_members_can_send(repo):
    tg = SimpleNamespace(send_callout=AsyncMock(return_value=1))
    client = make_client(repo, tg)
    await repo.verify_guild(G1, LSPD, "LSPD", 5)
    await repo.link_chat(-100, COURT, "Суд", "Суд", 1)

    # Роли не выбраны — гость получает отказ
    guest = make_interaction(client, user_roles=())
    await ui.EntryButton().callback(guest)
    assert "только участники фракции LSPD" in guest.response.send_message.call_args.kwargs["content"]
    member = make_interaction(client)
    await ui.EntryButton().callback(member)
    assert "только участники" in member.response.send_message.call_args.kwargs["content"]
    # Руководство сервера может всегда
    boss = make_interaction(client, user_roles=())
    boss.user.guild_permissions.manage_guild = True
    await ui.EntryButton().callback(boss)
    boss.response.send_modal.assert_awaited_once()

    # Роль выбрана — сотрудник проходит, гость нет
    await repo.set_sender_roles(G1, [MEMBER_ROLE, MEMBER_ROLE])
    assert (await repo.get_guild(G1)).sender_role_ids == [MEMBER_ROLE]
    member = make_interaction(client)
    await ui.EntryButton().callback(member)
    member.response.send_modal.assert_awaited_once()

    # Форма тоже перепроверяет роль (роль могли снять, пока заполняли)
    modal = ui.CalloutModal(await repo.list_targets())
    fill_modal(modal, COURT)
    guest = make_interaction(client, user_roles=())
    await modal.on_submit(guest)
    assert "только участники" in all_text(guest.followup.send.call_args.kwargs["view"])
    tg.send_callout.assert_not_awaited()


async def test_roles_select_saves_and_needs_manager(repo):
    client = make_client(repo)
    rec = await repo.verify_guild(G1, LSPD, "LSPD", 5)
    guild = MagicMock()
    guild.id = G1
    guild.get_role = lambda rid: discord.Object(id=rid) if rid == MEMBER_ROLE else None
    view = ui.roles_view(guild, rec, lead="✅ Готово")
    assert "Роли не выбраны" in all_text(view)
    view.to_components()  # раскладка валидна для Discord

    select = next(i for i in view.walk_children() if isinstance(i, ui.SenderRolesSelect))
    inter = make_interaction(client, user_roles=())
    inter.guild = guild
    inter.response.edit_message = AsyncMock()
    chosen = PropertyMock(return_value=[SimpleNamespace(id=MEMBER_ROLE)])
    with patch.object(ui.SenderRolesSelect, "values", new_callable=lambda: chosen):
        await select.callback(inter)
        assert "Роли выбирают" in inter.response.send_message.call_args.kwargs["content"]
        assert (await repo.get_guild(G1)).sender_role_ids == []

        inter.user.guild_permissions.manage_guild = True
        await select.callback(inter)
    assert (await repo.get_guild(G1)).sender_role_ids == [MEMBER_ROLE]
    assert f"<@&{MEMBER_ROLE}>" in all_text(inter.response.edit_message.call_args.kwargs["view"])


async def test_schema_upgrade_adds_sender_roles_to_old_guilds_table(tmp_path):
    import aiosqlite
    from bot.database.callouts import create_schema
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as db:
        await db.execute("CREATE TABLE callout_guilds (guild_id INTEGER PRIMARY KEY, "
                         "faction_role_id INTEGER NOT NULL, faction_name TEXT NOT NULL, "
                         "verified_by INTEGER NOT NULL, verified_at TIMESTAMP, category_id INTEGER, "
                         "requests_channel_id INTEGER, lounge_channel_id INTEGER, entry_message_id INTEGER)")
        await db.execute("INSERT INTO callout_guilds (guild_id, faction_role_id, faction_name, verified_by) "
                         "VALUES (1, 2, 'LSPD', 3)")
        await create_schema(db)
        async with db.execute("SELECT sender_role_ids FROM callout_guilds") as cur:
            assert (await cur.fetchone())[0] == "[]"

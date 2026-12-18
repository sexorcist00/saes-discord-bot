"""
UI каллаутов на Components V2.

Поток:
  1. Лидер на главном сервере САЕС: /callout code → одноразовый код на свою фракцию
     (фракция определяется по ролям; у администратора — выбор из всех).
  2. На фракционном сервере: /callout verify → форма с кодом → сервер привязан к фракции.
  3. /callout setup → бот создаёт категорию с каналами «запросы» (только кнопка)
     и «курилка» (общение); оба видны всем участникам сервера, даже без ролей.
  4. /callout link → код для Telegram; в беседе: /link КОД.
  5. Игрок жмёт «Подать запрос» → форма (кто я, кому, что нужно, ситуация, связь)
     → бот рассылает запрос во все беседы фракции-адресата.
"""

from __future__ import annotations

from typing import List, Optional, Tuple

import discord

from bot.core import callouts as core
from bot.core.faction_requests import cooldown_remaining_minutes
from bot.database.callouts import CODE_KIND_GUILD, CODE_KIND_TG, CalloutGuild, CalloutsRepository
from bot.ui import v2
from bot.utils.logger import get_logger

logger = get_logger("ui.callouts")

MAX_SELECT_OPTIONS = 25
CATEGORY_NAME = "Запросы SAES"
REQUESTS_CHANNEL_NAME = "запросы"
LOUNGE_CHANNEL_NAME = "курилка"


def repo_of(client) -> CalloutsRepository:
    return client.callouts


async def reply(interaction: discord.Interaction, view_or_text) -> None:
    """Эфемерный ответ: строка — обычным текстом, LayoutView — как есть."""
    kwargs = {"ephemeral": True}
    if isinstance(view_or_text, str):
        kwargs["content"] = view_or_text
    else:
        kwargs["view"] = view_or_text
    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


def is_admin(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and perms.administrator:
        return True
    guild = getattr(member, "guild", None)
    return guild is not None and getattr(guild, "owner_id", None) == getattr(member, "id", None)


async def can_manage(client, member) -> bool:
    """Управлять каллаутами на сервере: «Управление сервером» или руководство запросника."""
    if is_admin(member):
        return True
    perms = getattr(member, "guild_permissions", None)
    if perms is not None and perms.manage_guild:
        return True
    fr_repo = getattr(client, "faction_requests", None)
    if fr_repo is not None and getattr(member, "guild", None) is not None:
        settings = await fr_repo.get_settings(member.guild.id)
        if settings is not None:
            have = {r.id for r in getattr(member, "roles", [])}
            return bool(have.intersection(settings.manager_role_ids))
    return False


def ttl_minutes(client) -> int:
    return client.config.get_callout_code_ttl_minutes()


# ═══════════════════════ 1. Код верификации (главный сервер) ═══════════════════════


def configured_factions(client, main_guild: discord.Guild) -> List[core.FactionRole]:
    """Фракции из конфига, чьи роли есть на главном сервере; имя — название роли."""
    result = []
    for role_id in client.config.get_callout_faction_role_ids():
        role = main_guild.get_role(role_id)
        if role is not None:
            result.append(core.FactionRole(role_id=role.id, name=role.name))
    return result


async def issue_guild_code(interaction: discord.Interaction, faction: core.FactionRole,
                           *, edit: bool = False) -> None:
    code = core.generate_code()
    minutes = ttl_minutes(interaction.client)
    await repo_of(interaction.client).create_code(
        code=code, kind=CODE_KIND_GUILD, faction_role_id=faction.role_id,
        faction_name=faction.name, created_by=interaction.user.id, ttl_seconds=minutes * 60,
    )
    logger.info(f"Код верификации для {faction.name} выдан {interaction.user} ({interaction.user.id})")
    view = v2.panel(
        f"### 🔑 Код для фракции {v2.esc(faction.name)}",
        f"# `{code}`",
        v2.sep(),
        v2.bullet_list([
            "На Discord-сервере фракции выполните **/callout verify** и введите этот код.",
            f"Код одноразовый и действует {minutes} мин. Новый код отменяет прежний.",
            "Никому не передавайте его: с ним любой сервер станет вашей фракцией.",
        ]),
        color=v2.COLOR_OK,
    )
    if edit:
        await interaction.response.edit_message(view=view)
    else:
        await reply(interaction, view)


class FactionPick(discord.ui.Select):
    def __init__(self, factions: List[core.FactionRole]):
        self.factions = {str(f.role_id): f for f in factions[:MAX_SELECT_OPTIONS]}
        super().__init__(
            placeholder="Выберите фракцию",
            options=[discord.SelectOption(label=f.name[:100], value=str(f.role_id))
                     for f in factions[:MAX_SELECT_OPTIONS]],
        )

    async def callback(self, interaction: discord.Interaction):
        await issue_guild_code(interaction, self.factions[self.values[0]], edit=True)


async def run_code_command(interaction: discord.Interaction) -> None:
    client = interaction.client
    main_id = client.config.get_main_server_id()
    if interaction.guild is None or interaction.guild.id != main_id:
        await reply(interaction, "❌ Код выдаётся только на главном сервере САЕС.")
        return
    member = interaction.user
    configured = configured_factions(client, interaction.guild)
    if not configured:
        await reply(interaction, "❌ Фракции для запросов не настроены: в конфиге бота пуст "
                                 "callouts.faction_role_ids. Сообщите администратору бота.")
        return
    factions = core.leader_factions(
        [r.id for r in getattr(member, "roles", [])],
        is_admin=is_admin(member),
        leader_role_ids=client.config.get_callout_leader_role_ids(),
        faction_roles=configured,
    )
    if not factions:
        await reply(interaction, "❌ Код выдаётся лидерам фракций: нужна роль лидера и роль фракции.")
        return
    if len(factions) == 1:
        await issue_guild_code(interaction, factions[0])
        return
    await reply(interaction, v2.panel(
        "### 🔑 Код верификации\nДля какой фракции выдать код?",
        v2.row(FactionPick(factions)),
        color=v2.COLOR_INFO,
        timeout=300,
    ))


# ═══════════════════════ 2. Верификация фракционного сервера ═══════════════════════


class VerifyModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="Верификация сервера")
        self.code = discord.ui.TextInput(placeholder="ABCD-EFGH", min_length=8, max_length=12)
        self.add_item(discord.ui.Label(
            text="Код с главного сервера САЕС",
            description="Лидер получает его там командой /callout code",
            component=self.code,
        ))

    async def on_submit(self, interaction: discord.Interaction):
        repo = repo_of(interaction.client)
        code = core.normalize_code(self.code.value)
        found = await repo.consume_code(code, CODE_KIND_GUILD) if code else None
        if found is None:
            await reply(interaction, v2.fail(
                "Код неверный, уже использован или просрочен. Получите новый на главном "
                "сервере САЕС: **/callout code**."
            ))
            return
        await repo.verify_guild(interaction.guild.id, found.faction_role_id, found.faction_name,
                                interaction.user.id)
        logger.info(f"[{interaction.guild.id}] Сервер верифицирован как {found.faction_name} "
                    f"({interaction.user} {interaction.user.id})")
        await reply(interaction, v2.ok(
            v2.bullet_list([
                "**/callout setup** — создать каналы «запросы» и «курилка».",
                "**/callout link** — привязать беседу Telegram, куда будут приходить запросы вашей фракции.",
            ]),
            title=f"✅ Сервер привязан к фракции {v2.esc(found.faction_name)}",
        ))


# ═══════════════════════ 3. Каналы на фракционном сервере ═══════════════════════


def entry_view(faction_name: str) -> discord.ui.LayoutView:
    return v2.panel(
        "## 📨 Запрос в другую фракцию\n"
        "Нужен суд, прокуратура или другая служба? Заполните форму — запрос уйдёт "
        "в беседы Telegram выбранной фракции.",
        v2.sep(),
        v2.bullet_list([
            "Укажите, кто вы и из какого ведомства.",
            "Опишите, что требуется и в какой ситуации.",
            "Оставьте Telegram или ВК — по нему с вами свяжутся.",
        ]),
        v2.row(EntryButton()),
        color=v2.COLOR_INFO,
    )


def _channel(guild: discord.Guild, channel_id: Optional[int], kind):
    channel = guild.get_channel(channel_id) if channel_id else None
    return channel if isinstance(channel, kind) else None


async def setup_channels(client, guild: discord.Guild, record: CalloutGuild) -> Tuple[bool, str]:
    """
    Создать (или найти созданные раньше) категорию и два канала и разместить
    сообщение с кнопкой. Права уже существующих каналов не трогаем — их могли
    подправить руками.
    """
    repo = repo_of(client)
    everyone = guild.default_role
    me = guild.me
    bot_perms = discord.PermissionOverwrite(
        view_channel=True, send_messages=True, embed_links=True, read_message_history=True,
    )
    try:
        category = _channel(guild, record.category_id, discord.CategoryChannel)
        if category is None:
            category = await guild.create_category(
                CATEGORY_NAME,
                overwrites={
                    everyone: discord.PermissionOverwrite(view_channel=True, read_message_history=True),
                    me: bot_perms,
                },
                reason="Каллауты: запросы в другие фракции",
            )
        requests = _channel(guild, record.requests_channel_id, discord.TextChannel)
        if requests is None:
            requests = await guild.create_text_channel(
                REQUESTS_CHANNEL_NAME, category=category,
                topic="Запросы в суд, прокуратуру и другие фракции — кнопкой ниже.",
                overwrites={
                    everyone: discord.PermissionOverwrite(
                        view_channel=True, read_message_history=True, send_messages=False,
                        add_reactions=False, create_public_threads=False,
                        create_private_threads=False, send_messages_in_threads=False,
                    ),
                    me: bot_perms,
                },
                reason="Каллауты: канал запросов",
            )
        lounge = _channel(guild, record.lounge_channel_id, discord.TextChannel)
        if lounge is None:
            lounge = await guild.create_text_channel(
                LOUNGE_CHANNEL_NAME, category=category,
                topic="Общение гостей и сотрудников фракции.",
                overwrites={
                    everyone: discord.PermissionOverwrite(
                        view_channel=True, read_message_history=True, send_messages=True,
                    ),
                    me: bot_perms,
                },
                reason="Каллауты: курилка",
            )
    except discord.Forbidden:
        return False, "У бота нет права «Управление каналами» (или он не может выдать права каналам)."
    except discord.HTTPException as e:
        return False, f"Ошибка Discord: {e}"

    await repo.update_guild_channels(
        guild.id, category_id=category.id, requests_channel_id=requests.id, lounge_channel_id=lounge.id,
    )

    view = entry_view(record.faction_name)
    message = None
    if record.entry_message_id:
        try:
            message = await requests.fetch_message(record.entry_message_id)
            await message.edit(view=view)
        except discord.NotFound:
            message = None
        except discord.HTTPException as e:
            logger.warning(f"[{guild.id}] Не удалось обновить сообщение с кнопкой: {e}")
            message = None
    if message is None:
        try:
            message = await requests.send(view=view)
        except discord.HTTPException as e:
            return False, f"Каналы созданы, но кнопку разместить не удалось: {e}"
        await repo.update_guild_channels(guild.id, entry_message_id=message.id)
    return True, f"Готово: {requests.mention} и {lounge.mention} в категории **{v2.esc(category.name)}**."


# ═══════════════════════ 4. Привязка бесед Telegram ═══════════════════════


async def issue_tg_code(interaction: discord.Interaction, record: CalloutGuild) -> None:
    client = interaction.client
    tg = client.callout_tg
    code = core.generate_code()
    minutes = ttl_minutes(client)
    await repo_of(client).create_code(
        code=code, kind=CODE_KIND_TG, faction_role_id=record.faction_role_id,
        faction_name=record.faction_name, created_by=interaction.user.id, ttl_seconds=minutes * 60,
    )
    bot_name = f"@{tg.username}" if tg is not None and tg.username else "бота каллаутов"
    mention = f"@{tg.username}" if tg is not None and tg.username else ""
    await reply(interaction, v2.panel(
        f"### 🔗 Привязка беседы Telegram — {v2.esc(record.faction_name)}",
        v2.bullet_list([
            f"Добавьте {bot_name} в беседу Telegram.",
            f"Напишите в беседе:\n```\n/link{mention} {code}\n```",
            f"Код одноразовый и действует {minutes} мин. Для каждой беседы нужен свой код.",
        ]),
        color=v2.COLOR_INFO,
    ))


class ChatUnlinkSelect(discord.ui.Select):
    def __init__(self, chats: List[dict]):
        super().__init__(
            placeholder="Отвязать беседу…",
            options=[
                discord.SelectOption(label=(c.get("title") or str(c["chat_id"]))[:100], value=str(c["chat_id"]))
                for c in chats[:MAX_SELECT_OPTIONS]
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        client = interaction.client
        record = await repo_of(client).get_guild(interaction.guild.id)
        chat_id = int(self.values[0])
        chat = await repo_of(client).get_chat(chat_id)
        # Отвязать можно только беседу своей фракции
        if record is None or chat is None or chat["faction_role_id"] != record.faction_role_id:
            await interaction.response.edit_message(view=v2.fail("Беседа уже отвязана."))
            return
        await repo_of(client).unlink_chat(chat_id)
        logger.info(f"[{interaction.guild.id}] Беседа {chat_id} отвязана ({interaction.user.id})")
        await interaction.response.edit_message(view=await chats_view(client, record))


async def chats_view(client, record: CalloutGuild) -> discord.ui.LayoutView:
    chats = await repo_of(client).list_chats(record.faction_role_id)
    lines = [v2.esc(c.get("title") or f"Беседа {c['chat_id']}") for c in chats]
    blocks = [
        f"### 💬 Беседы Telegram — {v2.esc(record.faction_name)}",
        v2.bullet_list(lines, empty="Бесед нет. Привяжите командой **/callout link**."),
    ]
    if chats:
        blocks.append(v2.row(ChatUnlinkSelect(chats)))
    return v2.panel(*blocks, color=v2.COLOR_SETTINGS, timeout=300)


# ═══════════════════════ 5. Форма запроса ═══════════════════════


class EntryButton(discord.ui.DynamicItem[discord.ui.Button], template=r"co:open"):
    """Кнопка «Подать запрос». Один custom_id на все серверы."""

    def __init__(self):
        super().__init__(discord.ui.Button(
            label="Подать запрос", emoji="📨", style=discord.ButtonStyle.green, custom_id="co:open"
        ))

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls()

    async def callback(self, interaction: discord.Interaction):
        targets = await check_can_send(interaction)
        if targets is not None:
            await interaction.response.send_modal(CalloutModal(targets))


async def check_can_send(interaction: discord.Interaction) -> Optional[List[dict]]:
    """Проверки перед формой. Нельзя — сам отвечает и возвращает None; иначе — адресаты."""
    client = interaction.client
    repo = repo_of(client)
    if interaction.guild is None or await repo.get_guild(interaction.guild.id) is None:
        await reply(interaction, "❌ Запросы на этом сервере не работают: сервер не верифицирован.")
        return None
    if client.callout_tg is None:
        await reply(interaction, "❌ Связь с Telegram сейчас недоступна. Попробуйте позже.")
        return None
    wait = cooldown_remaining_minutes(
        await repo.last_request_age_seconds(interaction.user.id), client.config.get_callout_cooldown_minutes()
    )
    if wait:
        await reply(interaction, f"⏳ Подождите ещё {wait} мин. перед новым запросом.")
        return None
    targets = await repo.list_targets()
    if not targets:
        await reply(interaction, "❌ Пока ни одна фракция не подключила беседу Telegram для запросов.")
        return None
    return targets


class CalloutModal(discord.ui.Modal):
    def __init__(self, targets: List[dict]):
        super().__init__(title="Запрос в другую фракцию")
        self.requester = discord.ui.TextInput(
            placeholder="Например: Det. John Smith, LSPD", max_length=core.REQUESTER_MAX
        )
        self.target = discord.ui.Select(
            placeholder="Кому направить запрос",
            options=[
                discord.SelectOption(label=t["faction_name"][:100], value=str(t["faction_role_id"]))
                for t in targets[:MAX_SELECT_OPTIONS]
            ],
        )
        self.need = discord.ui.TextInput(
            placeholder="Например: ордер на обыск, консультация прокурора", max_length=core.NEED_MAX
        )
        self.description = discord.ui.TextInput(
            style=discord.TextStyle.long, max_length=core.DESCRIPTION_MAX,
            placeholder="Что произошло, где, кто участвует",
        )
        self.contact = discord.ui.TextInput(
            placeholder="Например: t.me/john_smith или vk.com/john", max_length=core.CONTACT_MAX
        )
        self.add_item(discord.ui.Label(text="Я", description="Кто вы и из какого ведомства",
                                       component=self.requester))
        self.add_item(discord.ui.Label(text="Кому", component=self.target))
        self.add_item(discord.ui.Label(text="Что требуется", component=self.need))
        self.add_item(discord.ui.Label(text="Описание ситуации", component=self.description))
        self.add_item(discord.ui.Label(text="Средство связи", description="Ваш Telegram или ВК",
                                       component=self.contact))

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        client = interaction.client
        repo = repo_of(client)
        guild = interaction.guild
        user = interaction.user

        tg = client.callout_tg
        if tg is None or await repo.get_guild(guild.id) is None:
            await reply(interaction, v2.fail("Запросы сейчас не принимаются. Попробуйте позже."))
            return
        wait = cooldown_remaining_minutes(
            await repo.last_request_age_seconds(user.id), client.config.get_callout_cooldown_minutes()
        )
        if wait:
            await reply(interaction, v2.fail(f"Подождите ещё {wait} мин. перед новым запросом."))
            return
        target_id = int(self.target.values[0])
        target = next((t for t in await repo.list_targets() if t["faction_role_id"] == target_id), None)
        if target is None:
            await reply(interaction, v2.fail("Эта фракция больше не принимает запросы."))
            return

        fields = {
            "requester": self.requester.value.strip(),
            "need": self.need.value.strip(),
            "description": self.description.value.strip(),
            "contact": self.contact.value.strip(),
        }
        request_id = await repo.record_request(
            guild_id=guild.id, user_id=user.id, target_role_id=target_id,
            target_name=target["faction_name"], **fields,
        )
        text = core.format_callout(
            discord_username=user.name, display_name=user.display_name, guild_name=guild.name,
            target_name=target["faction_name"], **fields,
        )
        delivered = await tg.send_callout(target_id, text)
        await repo.set_delivered(request_id, delivered)
        logger.info(f"[{guild.id}] Запрос #{request_id} от {user} ({user.id}) → {target['faction_name']}: "
                    f"доставлено в {delivered} бесед")
        if not delivered:
            await reply(interaction, v2.fail(
                "Не удалось доставить запрос ни в одну беседу. Попробуйте позже или "
                "свяжитесь с фракцией напрямую."
            ))
            return
        await reply(interaction, v2.ok(
            f"Запрос доставлен фракции **{v2.esc(target['faction_name'])}**. "
            f"С вами свяжутся по указанным контактам: {v2.esc(fields['contact'])}",
            title="✅ Запрос отправлен",
        ))


DYNAMIC_ITEMS = (EntryButton,)

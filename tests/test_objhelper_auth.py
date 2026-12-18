"""
Тесты авторизации SAES Object Helper: выдача токена (команда и кнопка),
постоянная кнопка в канале авторизации и её размещение без дублей.
"""

from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import bot.ui.objhelper_auth as authmod
from bot.cogs.objmapper_commands import ObjMapperCog
from bot.ui.objhelper_auth import (
    AUTH_BUTTON_ID,
    ObjHelperAuthView,
    issue_link_token,
    message_has_auth_button,
    send_token,
)


def make_bot(existing=None, channel_id=None):
    bot = MagicMock()
    bot.config.get_objmapper_token_ttl.return_value = 600
    bot.config.get_objmapper_auth_channel_id.return_value = channel_id
    bot.db.get_objmapper_token = AsyncMock(side_effect=existing or (lambda t: None))
    bot.db.create_objmapper_token = AsyncMock()
    bot.user.id = 1
    return bot


def make_interaction(user_id=42, admin=False):
    it = MagicMock()
    it.user.id = user_id
    it.user.guild_permissions.administrator = admin
    it.response.defer = AsyncMock()
    it.response.send_message = AsyncMock()
    it.followup.send = AsyncMock()
    return it


def make_message(author_id, custom_ids):
    msg = MagicMock()
    msg.author.id = author_id
    row = MagicMock()
    row.children = [MagicMock(custom_id=c) for c in custom_ids]
    msg.components = [row]
    return msg


class FakeChannel:
    def __init__(self, messages):
        self.messages = messages
        self.name = "objhelper-auth"
        self.send = AsyncMock()

    def history(self, limit):
        async def gen():
            for m in self.messages[:limit]:
                yield m
        return gen()


# ─────────────────────────── выдача токена ───────────────────────────


async def test_issue_token_saves_six_digits():
    bot = make_bot()
    token = await issue_link_token(bot, 42)
    assert token is not None and len(token) == 6 and token.isdigit()
    args = bot.db.create_objmapper_token.await_args.args
    assert args[0] == "42" and args[1] == token


async def test_issue_token_retries_collision(monkeypatch):
    seq = iter(["111111", "222222"])
    monkeypatch.setattr(authmod, "_generate_token", lambda: next(seq))
    bot = make_bot(existing=lambda t: {"token": t} if t == "111111" else None)
    assert await issue_link_token(bot, 42) == "222222"


async def test_issue_token_gives_up_after_collisions():
    bot = make_bot(existing=lambda t: {"token": t})
    assert await issue_link_token(bot, 42) is None
    bot.db.create_objmapper_token.assert_not_awaited()


async def test_send_token_ephemeral_with_code():
    bot = make_bot()
    it = make_interaction()
    await send_token(bot, it)
    it.response.defer.assert_awaited_once_with(ephemeral=True)
    kwargs = it.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True
    token = bot.db.create_objmapper_token.await_args.args[1]
    assert token in kwargs["embed"].description


async def test_send_token_db_error_is_reported():
    bot = make_bot()
    bot.db.create_objmapper_token = AsyncMock(side_effect=RuntimeError("db down"))
    it = make_interaction()
    await send_token(bot, it)
    kwargs = it.followup.send.await_args.kwargs
    assert kwargs["ephemeral"] is True and "Внутренняя ошибка" in kwargs["embed"].description


# ─────────────────────────── кнопка ───────────────────────────


async def test_view_is_persistent_and_button_issues_token():
    bot = make_bot()
    view = ObjHelperAuthView(bot)
    assert view.timeout is None and view.is_persistent()
    button = next(c for c in view.children if c.custom_id == AUTH_BUTTON_ID)
    it = make_interaction()
    await button.callback(it)
    bot.db.create_objmapper_token.assert_awaited_once()
    assert it.followup.send.await_args.kwargs["ephemeral"] is True


def test_message_has_auth_button():
    assert message_has_auth_button(make_message(1, [AUTH_BUTTON_ID]))
    assert not message_has_auth_button(make_message(1, ["request_open"]))


# ─────────────────────────── размещение в канале ───────────────────────────


async def test_ensure_panel_posts_when_missing():
    channel = FakeChannel([make_message(1, ["request_open"])])
    bot = make_bot(channel_id=555)
    bot.get_channel.return_value = channel
    await ObjMapperCog(bot)._ensure_panel()
    channel.send.assert_awaited_once()
    assert isinstance(channel.send.await_args.kwargs["view"], ObjHelperAuthView)


async def test_ensure_panel_skips_when_already_posted():
    channel = FakeChannel([make_message(1, [AUTH_BUTTON_ID])])
    bot = make_bot(channel_id=555)
    bot.get_channel.return_value = channel
    await ObjMapperCog(bot)._ensure_panel()
    channel.send.assert_not_awaited()


async def test_ensure_panel_ignores_other_authors_button():
    channel = FakeChannel([make_message(999, [AUTH_BUTTON_ID])])
    bot = make_bot(channel_id=555)
    bot.get_channel.return_value = channel
    await ObjMapperCog(bot)._ensure_panel()
    channel.send.assert_awaited_once()


async def test_ensure_panel_noop_without_config():
    bot = make_bot(channel_id=None)
    await ObjMapperCog(bot)._ensure_panel()
    bot.get_channel.assert_not_called()


# ─────────────────────────── /objhelper panel ───────────────────────────


async def test_panel_command_requires_admin():
    bot = make_bot()
    cog = ObjMapperCog(bot)
    it = make_interaction(admin=False)
    channel = FakeChannel([])
    await cog.panel.callback(cog, it, channel)
    channel.send.assert_not_awaited()
    assert it.response.send_message.await_args.kwargs["ephemeral"] is True


async def test_panel_command_posts_for_admin():
    bot = make_bot()
    cog = ObjMapperCog(bot)
    it = make_interaction(admin=True)
    channel = FakeChannel([])
    channel.mention = "#objhelper-auth"
    await cog.panel.callback(cog, it, channel)
    channel.send.assert_awaited_once()
    assert "размещена" in it.response.send_message.await_args.args[0]
